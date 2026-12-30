"""PDF work for one workflow run. Keep the reader's store and originals untouched."""
from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
import os
from pathlib import Path
import stat
from tempfile import TemporaryDirectory
from uuid import uuid4

from app.i18n import tr
from app.ocr.contracts import OCRError
from app.ocr.named_split import recognize_groups
from app.output import OperationCancelled, check_cancel, commit_file, stamp
from app.pdfio import NeedPassword, PdfError, PdfStore, WriteNeedsConfirmation, WriteOptions
from app.pdfworker import write_pdf_groups
from app.progress import FileProgress, file_report
from app.storage import TemporaryWorkspace, check_directory
from app.workflow import validate
from app.workflowcompute import RecognitionUnavailable, RecognitionWorker
from app.workflowmodules import MODULES, compile_pipeline
from app.workflowoutput import print_only


def source_message(path, exc):
    """Explain file-opening failures locally without leaking a library diagnostic."""
    if isinstance(exc, RecognitionUnavailable):
        return str(exc)
    cause = exc.__cause__ or exc
    name = Path(path).name
    if isinstance(cause, FileNotFoundError):
        return tr('找不到「{p0}」，请选择仍在原处的 PDF。', p0=name)
    if isinstance(cause, PermissionError):
        return tr('无法读取「{p0}」，请检查文件权限或关闭占用它的程序。', p0=name)
    if isinstance(cause, OSError) or str(exc).startswith('无法打开') or type(cause).__name__ in (
            'FileDataError', 'EmptyFileError'):
        return tr('无法打开「{p0}」。文件可能不完整或不是有效的 PDF，请重新下载或换一个文件。', p0=name)
    return str(exc)


def _plain_folder(path):
    # Refuse both POSIX symlinks and Windows directory junctions, including
    # unresolved links. Never mkdir(parents=True) through an unchecked segment.
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise ValueError(tr('输出目录不能经过链接或目录联接。'))
    return info.st_dev, info.st_ino


def _destination(root, row, *, create=False):
    root, target = Path(root), Path(row['dest'])
    if (not root.is_absolute() or not target.is_relative_to(root) or '..' in target.parts
            or target.name != row['name'] or target.suffix.lower() != '.pdf'):
        raise ValueError(tr('请检查输出文件名和目录。'))
    relative = target.relative_to(root)
    if (not relative.parts or any(part != part.rstrip(' .') or ':' in part for part in relative.parts)
            or 'folders' in row and relative.parts[:-1] != tuple(row['folders'])):
        raise ValueError(tr('请检查输出文件名和目录。'))
    check_directory('output', target.parent)
    # Capture directory identities too, so replacing a directory while the PDF
    # worker is preparing the result invalidates this output.
    identities = []
    for folder in reversed(target.parents):
        if create and not os.path.lexists(folder):
            folder.mkdir(exist_ok=True)
        identities.append(_plain_folder(folder))
    if os.path.lexists(target):
        raise FileExistsError(tr('该文件已存在，请选择新的文件名。'))
    return target, identities


class _SourceRun:
    """Work on one source. Page-local transforms can share one private PDF.

    The compiler computes which original pages are needed before doing OCR.
    A one-part preview never requests OCR for the other parts. Original indexes
    remain valid because searchable OCR preserves page count and order.
    """
    def __init__(self, batch, records, password, progress, cancel):
        self.batch, self.records = batch, records
        self.password, self.progress, self.cancel = password, progress, cancel

    @property
    def store(self):
        return self.batch.store

    def require_unchanged(self):
        self.batch._unchanged(self.records[0])

    def failure(self, exc):
        return source_message(self.records[0]['path'], exc)

    def new_pdf(self):
        if self.batch._scratch is None:
            self.batch._scratch = TemporaryWorkspace('workflow')
        return Path(self.batch._scratch.name) / (uuid4().hex + '.pdf')

    def search_layer(self, source, target, indices, options):
        return self.batch.recognition.run('ocr', (source, target, indices, options),
                                          file_report(self.progress, Path(source).name), self.cancel)

    def extract_fields(self, step):
        ready = [r for r in self.records if not r.get('error')]
        if ready:
            # On first unlock the verified password is still scoped to this
            # source. The retry cache is only populated after preparation.
            self.batch._recognize(ready, self.batch._profiles, {}, self.progress, self.cancel,
                                  password=self.password)


class WorkflowBatch:
    """One isolated PdfStore, one record per part, one commit per successful row."""

    def __init__(self):
        self.store = PdfStore()
        self.recognition = RecognitionWorker()
        self.records = []
        self.passwords = {}
        self.duplicates = []
        self.warnings = {}
        self.output_sizes = {}
        self.oversized = {}
        self._written = {}
        self._sources = set()
        self._profiles = ()
        self._pipeline = None
        self._scratch = None
        self._order = {}
        self._read = None
        self._first_only = False
        self.preview_only = False
        self.paper_only = False
        self._beside = False

    def close(self):
        self.recognition.close()
        self.store.close_all()
        self.passwords.clear()
        self._profiles = ()
        if self._scratch is not None:
            self._scratch.cleanup()
            self._scratch = None
        self._order.clear()
        self._pipeline = None
        self._read = None
        self.records.clear()
        self.duplicates.clear()
        self.warnings.clear()
        self.output_sizes.clear()
        self.oversized.clear()
        self._written.clear()
        self._sources.clear()

    def prepare(self, paths, data, profiles, progress, cancel, *, first_only=False, preview_only=False):
        """Use task-owned intermediates only. Never publish a file during preview."""
        passwords = self.passwords.copy()
        self.close()
        self.passwords.update(passwords)
        self._first_only = first_only
        self.preview_only = preview_only or first_only
        self.paper_only = print_only(data)
        self._beside = data['output'].get('beside', False)
        self.printing = data['output'].get('action', 'save') != 'save'
        self._profiles = tuple(profiles)
        errors = validate(data, self._profiles)
        if errors:
            raise ValueError(next(iter(errors.values())))
        self._pipeline = compile_pipeline(deepcopy(data))
        self._read = self._pipeline.find('read')
        full_ocr = self._pipeline.find('ocr')
        if full_ocr and full_ocr['rotate'] and full_ocr.get('scope','all') == 'all' and self._read:
            # Pages skipped because they already have text still need a direction check.
            self._read = dict(self._read, rotate=True)
        files = set()
        for i, source in enumerate(paths):
            check_cancel(cancel)
            path = os.path.abspath(source)
            key = os.path.normcase(os.path.realpath(path))
            if key in self._sources:
                self.duplicates.append(path)
                continue
            self._sources.add(key)
            try:
                if Path(path).suffix.lower() != '.pdf' or not os.path.isfile(path):
                    raise PdfError(tr('拖入的 PDF 不存在或不是文件，请重新选择。'))
                info = os.stat(path)
                identity = info.st_dev, info.st_ino
                if identity[1] and identity in files:
                    self.duplicates.append(path)
                    continue
                files.add(identity)
                self._order[key] = len(self._order) + 1
                if progress:
                    progress(i, len(paths), FileProgress(tr('正在打开 PDF'), Path(path).name))
                expected = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)
            except OperationCancelled:
                raise
            except (OSError, PdfError) as exc:
                self.records.append(self._source_error(key, path, exc))
            else:
                self.records.extend(self._load_source(key, path, expected, self.passwords.get(path), progress, cancel))
            if first_only:
                break
        return self.records

    @staticmethod
    def _source_error(key, path, exc, *, locked_stamp=None):
        return dict(id=key, path=path, pages=[], group=[], omitted=[], item=None, turns={},
                    error=source_message(path, exc), signed=False, need_password=locked_stamp is not None,
                    locked_stamp=locked_stamp)

    def _load_source(self, key, path, expected, password, progress, cancel):
        check_cancel(cancel)
        try:
            if stamp(path) != expected:
                raise PdfError(tr('源 PDF 在检查后发生变化，请重新打开后再转换。'))
            pages = self.store.load(path, password, progress_callback=file_report(progress, Path(path).name), cancel=cancel)
            if self.printing:
                self.store.require_operation(pages, 'print')
            if not self.paper_only or self._read or self._pipeline.find('ocr'):
                self.store.require_operation(pages, 'copy')
                self.store.require_operation(pages, 'modify')
            parts, omitted = self._pipeline.partition(len(pages))
            signed = self.store.has_signed_pages(pages)
        except OperationCancelled:
            raise
        except (OSError, ValueError, PdfError, RuntimeError) as exc:
            # PdfStore distinguishes missing/wrong credentials from an authenticated
            # document whose copy or page permissions do not permit this operation.
            locked = isinstance(exc, NeedPassword) or isinstance(exc, PdfError) and exc.args == ('密码不正确',)
            return [self._source_error(key, path, exc, locked_stamp=expected if locked else None)]
        records = [dict(id=f'{key}|{g[0]}-{g[-1]}', path=path, pages=pages, group=g, part_number=position,
                        source_number=self._order[key], source_pages=len(pages),
                        omitted=omitted, turns={}, item=None, error='', signed=signed)
                   for position, g in enumerate(parts[:1] if self._first_only else parts, 1)]
        self._pipeline.prepare(_SourceRun(self, records, password, progress, cancel))
        return records

    def unlock(self, record_id, password, progress, cancel):
        """Replace only the locked source, preserving order and other recognition results."""
        for i, record in enumerate(self.records):
            if record['id'] == record_id and record.get('need_password'):
                parts = self._load_source(record_id, record['path'], record['locked_stamp'],
                                          password, progress, cancel)
                check_cancel(cancel)
                # A failed OCR part can be retried in this batch. Never put a
                # password on a record, in the web view or in a saved workflow.
                need_password = self._read or (self.preview_only and self.compression)
                if any(part.get('ocr_pending') or (part['group'] and need_password) for part in parts):
                    self.passwords[record['path']] = password
                self.records[i:i + 1] = parts
                return self.records
        raise ValueError(tr('请先选择页面'))

    def _recognize(self, records, profiles, manual, progress, cancel, profile_index=None, *, password):
        pages = records[0]['pages']
        try:
            groups = [r['group'] for r in records]
            # The searchable copy already contains these corrections. An explicit
            # zero protects them from a second turn, unless the user adjusts one.
            fixed = {i: 0 for r in records for i in r.get('ocr_oriented', ())} | manual
            if self._read.get('profile'):
                self._unchanged(records[0])
                original = records[0]['path']
                args = (pages[0].source_path, password, self._read, groups, fixed, profile_index)
                items = self.recognition.run('fields', args, file_report(progress, Path(original).name), cancel)
                self._unchanged(records[0])
            else:
                items = recognize_groups(self.store, pages, groups, profiles, progress, cancel,
                                         auto_rotate=self._read.get('rotate', True), manual_turns=fixed)
        except OperationCancelled:
            raise
        except RecognitionUnavailable as exc:
            # Retrying each individual page cannot repair a broken process.
            for record in records:
                record.update(item=None, turns=manual, error=str(exc), ocr_error=False)
            return
        except (OSError, ValueError, PdfError, RuntimeError) as exc:
            # An unreadable scan must not prevent independent native-text parts
            # of the same PDF from being archived.
            if len(records) > 1:
                for record in records:
                    check_cancel(cancel)
                    self._recognize([record], profiles, manual, progress, cancel, profile_index, password=password)
            else:
                records[0].update(item=None, turns=manual, error=str(exc), ocr_error=isinstance(exc, OCRError))
            return
        for record, item in zip(records, items, strict=True):
            if profile_index is not None:
                item = replace(item, profile_index=profile_index)
            turns = {i: angle for i, angle in item.turns if angle is not None}
            turns.update(manual)
            record.update(item=item, turns=turns, error='', ocr_error=False)

    def reread(self, record_id, profile_index, manual_turns, progress, cancel):
        record = self._record(record_id)
        self._unchanged(record)
        manual = dict(manual_turns or {})
        if any(i not in record['group'] or angle not in (0, 90, 180, 270) for i, angle in manual.items()):
            raise ValueError(tr('请先选择页面'))
        if record.get('ocr_pending'):
            attempt = _SourceRun(self, [record], self.passwords.get(record['path']), progress, cancel)
            MODULES['ocr'].prepare(attempt, self._pipeline.find('ocr'))
            if record.get('ocr_pending'):
                return record
        if self._read:
            profiles = self._profiles
            if profile_index is not None:
                # A manually selected profile need not match the cover keywords.
                if not 0 <= profile_index < len(profiles):
                    raise ValueError(tr('配置文件已变化，请刷新后重试。'))
                profiles = (replace(profiles[profile_index], keywords=()),)
            self._recognize([record], profiles, manual, progress, cancel, profile_index,
                            password=self.passwords.get(record['path']))
        else:
            record.update(turns=manual)
        return record

    def _record(self, record_id):
        for record in self.records:
            if record['id'] == record_id and record['group']:
                return record
        raise ValueError(tr('请先选择页面'))

    def _unchanged(self, record):
        if self.store.has_external_change(record['path']):
            raise PdfError(tr('源 PDF 在检查后发生变化，请重新打开后再转换。'))

    def changed_outputs(self):
        return [path for path, expected in self._written.values() if stamp(path) != expected]

    @property
    def compression(self):
        return self._pipeline and self._pipeline.find('compress')

    @property
    def size_limit(self):
        step = self.compression
        return step['limit_bytes'] if step and step.get('profile_mode','target') == 'target' else 0

    def _stage(self, pages, temp, options, progress, cancel):
        """Produce a private candidate. Only save() can publish it."""
        limit = self.size_limit
        step = self.compression
        original = None
        if step:
            # Preserve the original bytes only when the entire unmodified, plain
            # document is safe to copy. Never bypass a protection or signature choice.
            original = self.store.unchanged_pdf_source(pages) if options == WriteOptions() else None
            if original and 0 < len(original.data) < limit:
                check_cancel(cancel)
                with open(temp, 'xb') as stream:
                    stream.write(original.data)
                return ()
            if progress:
                # Group-writer events name the private copy.pdf and count 1/1.
                # Show the actual attachment name and batch count instead.
                progress(0, 0, tr('正在压缩 PDF'))
            mode = step.get('profile_mode', 'target')
            options = replace(options, compression=mode, compression_target_bytes=limit,
                              compression_dpi=step.get('dpi', 300), compression_quality=step.get('quality', 92),
                              compression_grayscale=mode == 'custom' and step.get('grayscale', False))
        result, = write_pdf_groups(self.store, pages, [list(range(len(pages)))], [temp],
                                   options=options, progress_callback=None if step else progress,
                                   cancel=cancel, create_only=True)
        if (step and not limit and original and not options.compression_grayscale
                and len(original.data) <= os.path.getsize(temp)):
            check_cancel(cancel)
            with open(temp, 'wb') as stream:
                stream.write(original.data)
            return ()
        return result.warnings

    def preview_compression(self, row, progress, cancel):
        """Use the same writer on the selected sample, with no destination or commit."""
        if not self.preview_only or not self.compression or row['status'] != 'ok':
            raise PdfError(tr('请先选择页面'))
        self._unchanged(row)
        pages = [row['pages'][i].rotated(row['turns'].get(i, 0)) for i in row['group']]
        if row['signed'] or self.store.has_signed_pages(pages):
            raise WriteNeedsConfirmation(tr('原件保留。副本保留签章外观，不含原数字签名。'), 'signature')
        if self._scratch is None:
            self._scratch = TemporaryWorkspace('workflow')
        temp = Path(self._scratch.name) / (uuid4().hex + '.pdf')
        self._stage(pages, str(temp), WriteOptions(), progress, cancel)
        self._unchanged(row)
        check_cancel(cancel)
        preview = self.store.load(str(temp), self.passwords.get(row['path']), cancel=cancel)
        return preview, temp.stat().st_size

    def save(self, row, root, progress, cancel, *, signature=False, options=None):
        """Write a single approved part. No cancellation point after final commit."""
        check_cancel(cancel)
        record = self._record(row['id'])
        self.oversized.pop(row['id'], None)
        if row['status'] != 'ok' or self.preview_only or self.paper_only or record['error']:
            raise PdfError(tr('导出未完成'))
        if record['id'] in self._written:
            raise FileExistsError(tr('该文件已存在，请选择新的文件名。'))
        self._unchanged(record)
        subset = [record['pages'][i].rotated(record['turns'].get(i, 0)) for i in record['group']]
        self.store.require_operation(subset, 'copy')
        self.store.require_operation(subset, 'modify')
        if not signature and (record.get('signed') or self.store.has_signed_pages(subset)):
            raise WriteNeedsConfirmation(tr('原件保留。副本保留签章外观，不含原数字签名。'), 'signature')
        dest = row['dest']
        if self._beside:
            # Only the original batch record can authorize the destination.
            # A stale review row must never redirect a copy or create folders.
            root = Path(record['path']).parent
            if row['path'] != record['path'] or Path(dest).parent != root or row.get('folders'):
                raise ValueError(tr('请检查输出文件名和目录。'))
        if os.path.normcase(os.path.realpath(dest)) in self._sources or self.store.is_source_destination(dest):
            raise PdfError(tr('不能覆盖来源'))
        target, identities = _destination(root, row, create=not self._beside)
        # The standard group writer validates page count, document structure,
        # output protection and signatures. Retain the validated bytes until
        # the source stamp, path and occupancy have been checked one last time.
        with TemporaryDirectory(dir=root, prefix='.wf-', ignore_cleanup_errors=True) as staging:
            temp = os.path.join(staging, 'copy.pdf')
            warnings = self._stage(subset, temp, options or WriteOptions(), progress, cancel)
            if _destination(root, row)[1] != identities:
                raise PdfError(tr('请检查输出文件名和目录。'))
            self._unchanged(record)
            expected = stamp(temp)
            if not expected or expected[2] <= 0:
                raise PdfError(tr('导出未完成'))
            if self.size_limit and expected[2] >= self.size_limit:
                from app.compression import size_text
                self.oversized[record['id']] = expected[2]
                raise PdfError(tr('压缩后仍有 {p0}，未保存。请精简原件后重试。', p0=size_text(expected[2])))
            commit_file(temp, target, None, cancel=cancel)
            self._written[record['id']] = (str(target), expected)
            if self.compression:
                self.output_sizes[record['id']] = expected[2]
            self.warnings[record['id']] = (*record.get('ocr_warnings', ()), *warnings)
        return str(target)
