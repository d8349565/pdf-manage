"""Bounded local reading history; loading never probes document paths."""
import json
import math
import os
import sys
from uuid import uuid4

from PyQt6.QtCore import QObject, QSettings, QThreadPool, Qt, pyqtSignal

from app.runtime import settings_lock

HISTORY_KEY = 'reading/history'
HISTORY_ENABLED_KEY = 'reading/historyEnabled'


def path_key(path):
    return os.path.normcase(os.path.abspath(path))


class ReadingHistory(QObject):
    changed = pyqtSignal()
    enabled_changed = pyqtSignal(bool)
    checked = pyqtSignal(list)
    LIMIT = 50
    PIN_LIMIT = 9

    def __init__(self, settings, parent=None):
        super().__init__(parent)
        self.settings = settings
        self.entries = self._read_entries()
        self.enabled = self._is_enabled()
        self._checking = False
        self.checked.connect(self._remove_missing, Qt.ConnectionType.QueuedConnection)

    def _is_enabled(self):
        return self.settings.value(HISTORY_ENABLED_KEY, True, type=bool)

    def sync_enabled(self):
        # Native Windows settings read the registry directly. File-backed
        # settings need a sync to observe changes from a different process.
        if sys.platform != 'win32' or self.settings.format() != QSettings.Format.NativeFormat:
            self.settings.sync()
        enabled = self._is_enabled()
        if enabled != self.enabled:
            self._set_entries(self._read_entries() if enabled else [])
        return self.enabled

    def _read_entries(self):
        self.settings.sync()
        if not self._is_enabled():
            return []
        try:
            saved = json.loads(self.settings.value(HISTORY_KEY, '[]', type=str))
        except (ValueError, TypeError):
            saved = []
        entries = []
        seen = set()
        pinned = 0
        for entry in saved if isinstance(saved, list) else []:
            if not isinstance(entry, dict):
                continue
            path = entry.get('path')
            if (not isinstance(path, str) or not os.path.isabs(path)
                    or not path.lower().endswith(('.pdf', '.ofd')) or path_key(path) in seen):
                continue
            seen.add(path_key(path))
            state = self._state(entry)
            speech = entry.get('speech')
            if (isinstance(speech, list) and len(speech) in (4, 5)
                    and all(type(n) is int and n >= 0 for n in speech)):
                state['speech'] = speech
            if entry.get('pinned') is True and pinned < self.PIN_LIMIT:
                state['pinned'] = True
                pinned += 1
            opened = entry.get('opened')
            if isinstance(opened, str):
                state['opened'] = opened
            entries.append(dict(path=path, **state))
            if len(entries) == self.LIMIT:
                break
        return entries

    def _set_entries(self, entries):
        enabled = self._is_enabled()
        changed = entries != self.entries
        self.entries = entries
        if enabled != self.enabled:
            self.enabled = enabled
            self.enabled_changed.emit(enabled)
        if changed:
            self.changed.emit()

    def refresh(self):
        entries = self._read_entries()
        if self.settings.status() == QSettings.Status.NoError:
            self._set_entries(entries)

    @staticmethod
    def _state(entry):
        page = entry.get('page', 0)
        offset = entry.get('offset', 0)
        return dict(page=max(0, page) if type(page) is int else 0,
                    offset=max(0., min(1., offset)) if isinstance(offset, (int, float))
                    and math.isfinite(offset) else 0.)

    def find(self, path):
        self.refresh()
        key = path_key(path)
        return next((dict(entry) for entry in self.entries if path_key(entry['path']) == key), None)

    def touch(self, path, *, existing_only=False):
        if not path or not path.lower().endswith(('.pdf', '.ofd')):
            return
        key = path_key(path)

        def move_to_front(entries):
            entry = next((item for item in entries if path_key(item['path']) == key), None)
            if entry is None and existing_only:
                return entries
            if entry is None:
                entry = dict(path=os.path.abspath(path), page=0, offset=0.)
            latest = dict(entry, opened=uuid4().hex)
            updated = [latest, *(item for item in entries if path_key(item['path']) != key)]
            if len(updated) > self.LIMIT:
                last = next(i for i in range(len(updated)-1, 0, -1) if not updated[i].get('pinned'))
                updated.pop(last)
            return updated

        self._edit_entries(move_to_front)

    def remember(self, path, page, offset=0.):
        key = path_key(path)
        state = self._state(dict(page=page, offset=offset))
        self._edit_entries(lambda entries: [
            dict(entry, **state) if path_key(entry['path']) == key else entry for entry in entries
        ])

    def remember_speech(self, path, position):
        """Store page, sentence, file size, modification time and an optional character offset."""
        key = path_key(path)

        def update(entries):
            entries = [dict(entry) for entry in entries]
            for entry in entries:
                if path_key(entry['path']) == key:
                    if position is None:
                        entry.pop('speech', None)
                    else:
                        entry['speech'] = list(position)
                    break
            return entries

        self._edit_entries(update)

    def toggle_pin(self, path):
        key = path_key(path)
        def toggle(entries):
            result = [dict(entry) for entry in entries]
            for entry in result:
                if path_key(entry['path']) == key:
                    if not entry.pop('pinned', False) and sum(bool(e.get('pinned')) for e in result) < self.PIN_LIMIT:
                        entry['pinned'] = True
                    break
            return result
        return self._edit_entries(toggle)

    def remove(self, paths):
        keys = {path_key(path) for path in paths}
        return self._edit_entries(lambda entries: [entry for entry in entries if path_key(entry['path']) not in keys])

    def clear(self):
        return self._edit_entries(lambda _entries: [])

    def _edit_entries(self, edit):
        try:
            with settings_lock(self.settings, 'reading-history'):
                previous = self._read_entries()
                if self.settings.status() != QSettings.Status.NoError:
                    return False
                # A different window may have turned history off since the last refresh.
                entries = edit(previous) if self._is_enabled() else previous
                if entries != previous:
                    self.settings.setValue(HISTORY_KEY, json.dumps(entries, ensure_ascii=False))
                    self.settings.sync()
                    if self.settings.status() != QSettings.Status.NoError:
                        return False
        except OSError:
            return False
        self._set_entries(entries)
        return True

    def check_missing(self):
        if self._checking:
            return
        self.refresh()
        if not self.entries:
            return
        self._checking = True
        self._checked_entries = {path_key(entry['path']): entry for entry in self.entries}
        paths = [entry['path'] for entry in self.entries]

        def check():
            missing = []
            for path in paths:
                # Unreachable shares and unmounted removable drives are not stale records.
                if path.startswith(('\\\\', '//')):
                    continue
                root = os.path.splitdrive(path)[0] + os.sep
                try:
                    os.stat(path)
                except (FileNotFoundError, NotADirectoryError):
                    if os.path.isdir(root):
                        missing.append(path)
                except OSError:
                    pass
            try:
                self.checked.emit(missing)
            except RuntimeError:
                pass  # The owning window may already have closed.

        QThreadPool.globalInstance().start(check, -10)

    def _remove_missing(self, paths):
        self._checking = False
        if not paths:
            return
        missing = {path_key(path) for path in paths}
        # Keep records touched by another window while the background check ran.
        self._edit_entries(lambda entries: [
            entry for entry in entries if path_key(entry['path']) not in missing
            or self._checked_entries.get(path_key(entry['path'])) != entry
        ])
