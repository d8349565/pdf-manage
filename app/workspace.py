from __future__ import annotations

import os
from dataclasses import dataclass, field, replace
from itertools import count

from app.i18n import tr

_instances = count(1)
_revisions = count(1)
_copy_groups = count(1)


@dataclass(frozen=True)
class PageEdit:
    kind: str
    points: tuple = ()
    text: str = ""
    color: tuple = (1.0, 0.8, 0.0)
    width: float = 2.0
    annotation_id: str = ""
    details: tuple = ()

    @property
    def operation(self):
        if self.kind == 'color_cleanup':
            return 'annotate' if dict(self.details).get('mode') == 'annotations' else 'content_edit'
        return 'content_edit' if self.kind in ('replace', 'mosaic', 'page_geometry') or self.kind.startswith(('image', 'seam_')) else 'annotate'


@dataclass(frozen=True)
class OutlineEntry:
    level: int
    title: str
    target_id: int | None
    destination: tuple = ()

from PyQt6.QtGui import QUndoCommand, QUndoStack


@dataclass(frozen=True)
class PageRef:
    source_id: str
    source_path: str
    source_page: int
    rotation: int = 0
    page_id: int = field(default_factory=lambda: next(_instances), compare=False)
    edits: tuple[PageEdit, ...] = ()
    revision: int = field(default=0, compare=False)
    copy_group: int = 0

    def rotated(self, delta: int) -> PageRef:
        return replace(self, rotation=(self.rotation + delta) % 360)

    @property
    def render_key(self):
        sid = self.source_id if not self.edits else f"{self.source_id}:edit:{self.page_id}:{self.revision}"
        return (sid, self.source_page, self.rotation)

    def edited(self, edit):
        return replace(self, edits=(*self.edits, edit), revision=next(_revisions))


def preferred_scope(selected, count, default='all'):
    """Treat an explicit multi-selection as intent. A reading cursor is not a batch."""
    if count > 1 and len(selected) == count:
        return 'all'
    return 'selected' if len(selected) > 1 else default


def page_intervals(indices):
    """Compact, one-based labels for sorted workspace indices."""
    parts = []
    first = previous = None
    for row in indices:
        if previous is not None and row != previous + 1:
            parts.append(str(first + 1) if first == previous else f'{first + 1}–{previous + 1}')
            first = row
        if first is None:
            first = row
        previous = row
    if first is not None:
        parts.append(str(first + 1) if first == previous else f'{first + 1}–{previous + 1}')
    return ', '.join(parts)


def parse_page_range(spec: str, count: int) -> list[int]:
    """1-based workspace order, e.g. '1-3,5' -> [0, 1, 2, 4]."""
    return [i for seg in parse_range_segments(spec, count) for i in seg]


def drop_target(src: int, dest: int, count: int) -> int:
    """Drop onto item dest (-1 = after last). Result is move_page dst; never grows the list."""
    if count <= 0:
        return 0
    src = max(0, min(src, count - 1))
    if dest < 0 or dest >= count:
        dest = count - 1
    return max(0, min(dest, count - 1))


def parse_range_segments(spec: str, count: int) -> list[list[int]]:
    """Each comma-separated part is one group: '1-3,5' -> [[0, 1, 2], [4]]."""
    text = spec.translate(str.maketrans({"，": ",", "；": ",", ";": ",", "\u3000": " "})).strip()
    if not text:
        raise ValueError(tr("请输入页码范围，例如 1-3,5"))
    if count < 1:
        raise ValueError(tr("工作区没有页面"))
    segments: list[list[int]] = []
    for raw in text.split(","):
        part = raw.strip()
        if not part:
            continue
        try:
            if "-" in part:
                a, b = part.split("-", 1)
                start, stop = int(a.strip()), int(b.strip())
            else:
                start = stop = int(part)
        except ValueError as exc:
            raise ValueError(tr("无法识别页码「{p0}」", p0=part)) from exc
        if start < 1 or stop < 1 or start > count or stop > count:
            raise ValueError(tr("页码 {p0}-{p1} 超出当前 1–{p2} 页", p0=start, p1=stop, p2=count))
        if start > stop:
            raise ValueError(tr("页码范围 {p0}-{p1} 无效", p0=start, p1=stop))
        segments.append(list(range(start - 1, stop)))
    if not segments:
        raise ValueError(tr("请输入页码范围，例如 1-3,5"))
    return segments


class _StateCommand(QUndoCommand):
    def __init__(
        self,
        workspace: Workspace,
        before: tuple[tuple[PageRef, ...], str | None],
        after: tuple[tuple[PageRef, ...], str | None],
        text: str,
    ) -> None:
        super().__init__(text)
        self._ws = workspace
        self._before = before
        self._after = after

    def redo(self) -> None:
        self._ws._restore(*self._after)

    def undo(self) -> None:
        self._ws._restore(*self._before)

    def sources(self) -> set[str]:
        return {p.source_id for p in self._before[0]} | {
            p.source_id for p in self._after[0]
        }


class Workspace:
    def __init__(self) -> None:
        self.pages: list[PageRef] = []
        self.outline: tuple[OutlineEntry, ...] | None = None
        self.path: str | None = None
        # A successful save owns its destination even when undo restores an older path.
        self.last_saved_path: str | None = None
        self.select_all = False
        self.selected_index: int | None = None
        self.selected: set[int] = set()
        self.last_preview_index: int | None = None
        self.last_error: str | None = None
        self.undo_stack = QUndoStack()
        self._saved = ((), None, None)
        self.protected_paths: set[str] = set()
        self._dirty_pages = None
        self._dirty_saved = None
        self._dirty_path = None
        self._dirty_value = False
        self._dirty_outline = None

    def _fingerprint(self) -> tuple[tuple[PageRef, ...], str | None, tuple[OutlineEntry, ...] | None]:
        return (tuple(self.pages), self.path, self.outline)

    @property
    def dirty(self) -> bool:
        # 页面操作始终替换列表，选择和翻页不会改变内容。只在内容或保存状态变化后比较。
        if self.pages is not self._dirty_pages or self._saved is not self._dirty_saved or self.path != self._dirty_path or self.outline is not self._dirty_outline:
            self._dirty_value = self._fingerprint() != self._saved
            self._dirty_pages = self.pages
            self._dirty_saved = self._saved
            self._dirty_path = self.path
            self._dirty_outline = self.outline
        return self._dirty_value

    def can_save(self) -> bool:
        return len(self.pages) >= 1

    def preview_index(self) -> int | None:
        if not self.pages:
            return None
        if self.last_preview_index is not None and 0 <= self.last_preview_index < len(self.pages):
            return self.last_preview_index
        return 0

    def target_indices(self) -> list[int]:
        if not self.pages:
            return []
        if self.select_all:
            return list(range(len(self.pages)))
        return sorted(i for i in self.selected if 0 <= i < len(self.pages))

    def extract_indices(self, range_text: str) -> list[int]:
        text = range_text.strip()
        if text:
            return parse_page_range(text, len(self.pages))
        chosen = self.target_indices()
        if chosen:
            return chosen
        raise ValueError("请先选择一页、加选多页、全选，或输入页码范围")

    def mark_saved(self, path: str | None = None) -> None:
        if path is not None:
            self.path = path
        self._saved = self._fingerprint()
        self.last_error = None

    def rebase_to_saved_file(self, path: str, pages: list[PageRef]) -> None:
        self.last_saved_path = path
        self.pages = list(pages)
        self.path = path
        self.protected_paths = set()
        self._clamp_selection()
        self._saved = self._fingerprint()
        self.last_error = None

    def record_saved_snapshot(self, path: str, pages: list[PageRef], outline: tuple[OutlineEntry, ...] | None) -> None:
        """Record a successful write while keeping edits made during that write."""
        self.last_saved_path = path
        self._restore(tuple(self.pages), path, self.outline)
        self._saved = (tuple(pages), path, outline)
        self.last_error = None

    def reset(self) -> None:
        self.pages = []
        self.outline = None
        self.path = None
        self.last_saved_path = None
        self.select_all = False
        self.selected_index = None
        self.selected = set()
        self.last_preview_index = None
        self.last_error = None
        self.undo_stack.clear()
        self._saved = ((), None, None)
        self.protected_paths = set()
        # Drop the memoized fingerprint too: the old pages may contain edit payloads.
        self._dirty_pages = self._dirty_saved = self._dirty_path = self._dirty_outline = None
        self._dirty_value = False

    def open_replace(self, pages: list[PageRef], path: str) -> None:
        self.pages = self._unique_pages(pages)
        self.outline = None
        self.path = path
        self.last_saved_path = None
        self.select_all = False
        self.selected_index = 0 if pages else None
        self.selected = {0} if pages else set()
        self.last_preview_index = self.selected_index
        self.last_error = None
        self.undo_stack.clear()
        self._saved = self._fingerprint()
        self.protected_paths = set()

    def blocks_save_to(self, dest: str) -> bool:
        if not dest:
            return False
        return os.path.normcase(os.path.abspath(dest)) in self.protected_paths

    def blocks_export_to(self, dest: str) -> bool:
        """抽取和拆分写出的是另外的文件，落到当前文档或源文件上就是毁原件。"""
        if not dest:
            return False
        target = os.path.normcase(os.path.abspath(dest))
        if self.path and os.path.normcase(os.path.abspath(self.path)) == target:
            return True
        return target in self.protected_paths

    def live_sources(self) -> set[str]:
        """保留当前页、保存基线和撤销栈引用的源文档。"""
        ids = {p.source_id for p in self.pages}
        ids.update(p.source_id for p in self._saved[0])
        for i in range(self.undo_stack.count()):
            command = self.undo_stack.command(i)
            if isinstance(command, _StateCommand):
                ids |= command.sources()
        return ids

    def select_index(self, index: int) -> None:
        if not self.pages:
            return
        index = max(0, min(index, len(self.pages) - 1))
        self.select_all = False
        self.selected_index = index
        self.selected = {index}
        self.last_preview_index = index

    def set_selection(self, rows: list[int] | set[int], current: int | None = None) -> None:
        n = len(self.pages)
        self.selected = {r for r in rows if 0 <= r < n}
        self.select_all = n > 0 and len(self.selected) == n
        if current is not None and current in self.selected:
            self.selected_index = current
            self.last_preview_index = current
        elif self.selected:
            self.selected_index = min(self.selected)
            self.last_preview_index = self.selected_index
        else:
            self.selected_index = None

    def select_every_page(self) -> None:
        if not self.pages:
            return
        self.select_all = True
        self.selected = set(range(len(self.pages)))
        if self.last_preview_index is None:
            self.last_preview_index = 0
        if self.selected_index is None:
            self.selected_index = self.last_preview_index

    def _restore(self, pages: tuple[PageRef, ...], path: str | None, outline=None) -> None:
        self.pages = list(pages)
        self.path = self.last_saved_path or path
        self.outline = outline
        # Inserting B edits A; only the other sources remain protected.
        owner = os.path.normcase(os.path.abspath(self.path)) if self.path else None
        # A reorder can reference the same source thousands of times.
        sources = {page.source_path for page in self.pages if page.source_path}
        self.protected_paths = {os.path.normcase(os.path.abspath(path)) for path in sources}
        self.protected_paths.discard(owner)
        self._clamp_selection()

    def _clamp_selection(self) -> None:
        n = len(self.pages)
        if n == 0:
            self.select_all = False
            self.selected_index = None
            self.selected = set()
            self.last_preview_index = None
            return
        self.selected = {i for i in self.selected if 0 <= i < n}
        if self.selected_index is not None:
            self.selected_index = min(self.selected_index, n - 1)
            self.selected.add(self.selected_index)
        elif self.selected:
            self.selected_index = min(self.selected)
        if self.last_preview_index is not None:
            self.last_preview_index = min(self.last_preview_index, n - 1)
        elif self.selected_index is not None:
            self.last_preview_index = self.selected_index
        self.select_all = len(self.selected) == n

    def _push(self, after_pages: list[PageRef], after_path: str | None, text: str, *, outline=...):
        before = self._fingerprint()
        after = (tuple(after_pages), after_path, self.outline if outline is ... else outline)
        if before == after:
            return
        self.undo_stack.push(_StateCommand(self, before, after, text))

    @staticmethod
    def _unique_pages(pages, existing=()):
        seen = {p.page_id for p in existing}
        result = []
        groups = {}
        for page in pages:
            if page.page_id in seen:
                key = (page.source_id, page.copy_group)
                if key not in groups:
                    groups[key] = next(_copy_groups)
                page = replace(page, page_id=next(_instances), copy_group=groups[key])
            seen.add(page.page_id)
            result.append(page)
        return result

    def edit_page(self, index, edit, text="修改批注", *, prepared=None):
        if not 0 <= index < len(self.pages):
            raise ValueError("页面已不在工作区。")
        pages = list(self.pages)
        pages[index] = prepared if prepared is not None else pages[index].edited(edit)
        self._push(pages, self.path, text)

    def edit_pages(self, changes, text, *, as_copy=False, outline=...):
        pages = list(self.pages)
        for index, ref in changes.items():
            if not 0 <= index < len(pages) or ref.page_id != pages[index].page_id:
                raise ValueError("页面已不在工作区。")
            pages[index] = ref
        self._push(pages, None if as_copy else self.path, text, outline=outline)

    def replace_page_with(self, index, incoming, *, outline=None):
        self.replace_pages_with({index: incoming}, outline=outline)

    def replace_pages_with(self, replacements, *, outline=None):
        """Replace any set of original rows in document order with one undo command."""
        if not replacements or any(not 0 <= row < len(self.pages) or not parts
                                   for row, parts in replacements.items()):
            raise ValueError("请先选择一页进行分割。")
        pages, first, selected = [], {}, set()
        for row, page in enumerate(self.pages):
            if row not in replacements:
                pages.append(page)
                continue
            parts = replacements[row]
            first[page.page_id] = len(pages)
            selected.update(range(len(pages), len(pages) + len(parts)))
            pages.extend(parts)
        pages = self._unique_pages(pages)
        entries = self.outline if outline is None else outline
        if entries is not None:
            entries = tuple(replace(entry, target_id=pages[first[entry.target_id]].page_id)
                            if entry.target_id in first else entry for entry in entries)
        self._push(pages, self.path, "分割页面", outline=entries)
        self.set_selection(selected, min(selected))

    def set_outline(self, entries):
        previous = 0
        for entry in entries:
            if not entry.title.strip() or not 1 <= entry.level <= previous + 1:
                raise ValueError("书签标题不能为空，层级不能跳级。")
            previous = entry.level
        self._push(self.pages, self.path, "修改大纲书签", outline=tuple(entries))

    def rotate(self, delta: int) -> None:
        targets = set(self.target_indices())
        if not targets:
            return
        after = [
            page.rotated(delta) if i in targets else page
            for i, page in enumerate(self.pages)
        ]
        self._push(after, self.path, "旋转")

    def delete_selected(self) -> None:
        targets = set(self.target_indices())
        if not targets:
            return
        after = [page for i, page in enumerate(self.pages) if i not in targets]
        keep = min(targets)
        self._push(after, self.path, "删除页面")
        if after:
            nxt = min(keep, len(after) - 1)
            self.selected = {nxt}
            self.selected_index = nxt
            self.last_preview_index = nxt
            self.select_all = False
        else:
            self.selected = set()
            self.selected_index = None
            self.last_preview_index = None
            self.select_all = False

    def move_page(self, src: int, dst: int) -> None:
        self.move_pages([src], dst)

    def move_pages(self, sources: list[int], dst: int, *, at_gap: bool = False) -> None:
        """拖到页间时 dst 已是插入位置。拖到页面时，向前放在该页前，向后放在该页后。"""
        n = len(self.pages)
        rows = sorted(set(sources))
        if not rows or any(row < 0 or row >= n for row in rows):
            return
        if not at_gap and dst in rows:
            return
        boundary = n if dst < 0 or dst >= n else dst + (not at_gap and dst > rows[0])
        start = boundary - sum(row < boundary for row in rows)
        chosen = set(rows)
        moving = [self.pages[row] for row in rows]
        after = [page for row, page in enumerate(self.pages) if row not in chosen]
        after[start:start] = moving
        if after == self.pages:
            return
        current = start + (rows.index(self.selected_index) if self.selected_index in chosen else 0)
        self._push(after, self.path, "重排")
        self.set_selection(set(range(start, start + len(rows))), current)

    def insert_pages(self, incoming: list[PageRef], at_index: int | None = None, outline=None) -> None:
        if not incoming:
            return
        incoming = self._unique_pages(incoming, self.pages)
        if at_index is None or at_index >= len(self.pages):
            after = list(self.pages) + incoming
        elif at_index <= 0:
            after = incoming + list(self.pages)
        else:
            after = list(self.pages[:at_index]) + incoming + list(self.pages[at_index:])
        combined = self.outline
        if combined is not None:
            if outline is None:
                from pathlib import Path
                seen = set()
                roots = []
                for page in incoming:
                    if page.source_id not in seen:
                        roots.append(OutlineEntry(1, Path(page.source_path).stem, page.page_id))
                        seen.add(page.source_id)
                outline = roots
            combined = (*combined, *outline)
        action_text = "合并" if at_index is None else "插入"
        self._push(after, self.path, action_text, outline=combined)

    def merge_pages(self, incoming: list[PageRef], outline=None) -> None:
        self.insert_pages(incoming, at_index=None, outline=outline)

    def load_first_or_merge(self, incoming: list[PageRef], path: str, *, outline=None) -> None:
        if not self.pages:
            self.open_replace(incoming, path)
        else:
            self.merge_pages(incoming, outline=outline)
