from __future__ import annotations

import os
import math
import threading
from collections import Counter, OrderedDict
from contextlib import ExitStack, contextmanager, nullcontext
from dataclasses import dataclass, field, replace
from uuid import uuid4

from PyQt6.QtGui import QImage

from app.i18n import tr
from app.workspace import PageRef
from app.output import (
    OperationCancelled, OutputPermissionError, cancellable_lock, check_cancel, commit_file,
    output_mkstemp, require_writable_directory,
)
from app.startup import mark


def prepare_pdf_engine() -> None:
    """加载 PDF 引擎；普通 Python import 会协调预热和首次打开的并发。"""
    mark("pdf_import_started")
    import pymupdf
    mark("pdf_engine_ready")


def _default_encryption_algorithm() -> int:
    import pymupdf
    return pymupdf.PDF_ENCRYPT_AES_256


class PdfError(Exception):
    pass


class NeedPassword(PdfError):
    pass


class PdfRecoveryError(PdfError):
    """Recovery cannot safely finish by choosing a different destination."""


def _recovery_error(detail):
    return PdfRecoveryError(f"保存时检测到 PDF 内部索引有错误。{detail}为避免丢失内容，已停止保存。")


class _RepairDuringSave(PdfError):
    def __init__(self, expected):
        super().__init__("写入时触发了 PDF 索引修复。")
        self.expected = expected


class WriteNeedsConfirmation(PdfError):
    def __init__(self, message: str, kind: str) -> None:
        super().__init__(message)
        self.kind = kind


@dataclass(frozen=True)
class AnnotationEntry:
    page_number: int
    kind: int
    content: str
    rect: tuple[float, float, float, float]


@dataclass(frozen=True)
class WriteOptions:
    preserve_encryption: bool = True
    allow_structure_loss: bool = False
    operation: str = "modify"
    encryption: "EncryptionOptions | None" = None
    compression: str = ""
    compression_dpi: int = 300
    compression_quality: int = 92
    compression_grayscale: bool = False
    page_numbers: "PageNumberOptions | None" = None
    outline: tuple | None = None
    allow_tag_loss: bool = False
    compression_target_bytes: int = 0
    compression_lossless_checked: bool = False


# Colour/grayscale images only; keep monochrome scans at their original resolution.
COMPRESSION_PRESETS = {"high": (300, 92), "balanced": (200, 85),
                       "send": (150, 80), "small": (120, 72)}


@dataclass(frozen=True)
class EncryptionOptions:
    user_password: str = field(repr=False)
    owner_password: str = field(repr=False)
    permissions: int = 4095
    algorithm: int = field(default_factory=_default_encryption_algorithm)

    @property
    def label(self):
        import pymupdf
        return "AES-128（兼容模式）" if self.algorithm == pymupdf.PDF_ENCRYPT_AES_128 else "AES-256"

    def validate(self):
        import pymupdf
        if self.algorithm not in (pymupdf.PDF_ENCRYPT_AES_128, pymupdf.PDF_ENCRYPT_AES_256):
            raise PdfError("不支持的 PDF 加密格式。")
        if len(self.user_password) > 40 or len(self.owner_password) > 40:
            raise PdfError("打开密码和管理密码不能超过 40 个字符。")
        if not self.user_password and self.permissions == 4095:
            raise PdfError("请选择打开密码保护，或限制打印与复制权限。")
        if self.algorithm == pymupdf.PDF_ENCRYPT_AES_128:
            if any(len(value) > 32 or any(not 32 <= ord(char) <= 126 for char in value)
                   for value in (self.user_password, self.owner_password)):
                raise PdfError("兼容模式密码限 1～32 个字符，仅支持字母、数字、英文符号和空格；中文密码请选 AES-256。")
        if self.permissions != 4095 and (not self.owner_password or self.owner_password == self.user_password):
            raise PdfError("限制权限时须使用独立且不同于打开密码的管理密码。")


@dataclass(frozen=True)
class WriteResult:
    path: str
    pages: tuple[PageRef, ...] = ()
    warnings: tuple[str, ...] = ()


def _path_key(path):
    return os.path.normcase(os.path.realpath(os.path.abspath(path)))


def _file_stamp(path):
    stat = os.stat(path)
    return (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns)


def _open_shared_pdf(path, flags):
    import _winapi
    import msvcrt

    # Windows also requires FILE_SHARE_DELETE to allow renaming during the read.
    share = 0x01 | 0x02 | 0x04  # READ | WRITE | DELETE
    handle = _winapi.CreateFile(path, _winapi.GENERIC_READ, share, 0, _winapi.OPEN_EXISTING, 0, 0)
    try:
        return msvcrt.open_osfhandle(handle, flags | os.O_BINARY | os.O_NOINHERIT)
    except OSError:
        _winapi.CloseHandle(handle)
        raise


_PIXEL_FORMATS = {
    1: QImage.Format.Format_Grayscale8,
    3: QImage.Format.Format_RGB888,
}


# 单次送印渲染的像素上限。大幅面、高精度页面分带处理，内存不随纸张增大。
PRINT_BAND_PIXELS = 8_000_000

_PIL_IMAGE = None


def _pil_image():
    global _PIL_IMAGE
    if _PIL_IMAGE is None:
        from PIL import Image
        _PIL_IMAGE = Image
    return _PIL_IMAGE


def _to_qimage(pix: pymupdf.Pixmap) -> QImage:
    """把 pixmap 直接映射成 QImage，省掉一次 PNG 编解码（约占渲染耗时 90%）。"""
    import pymupdf
    fmt = _PIXEL_FORMATS.get(pix.n)
    if fmt is None:
        pix = pymupdf.Pixmap(pymupdf.csRGB, pix)
        fmt = QImage.Format.Format_RGB888
    # 借用像素内存后直接转为 Qt 原生显示格式，转换结果拥有内存。
    # 在渲染线程完成转换，避免主线程 QPixmap.fromImage 再转换数百万像素。
    return QImage(pix.samples_mv, pix.width, pix.height, pix.stride, fmt).convertToFormat(
        QImage.Format.Format_RGB32)


def _has_dense_thin_strokes(display):
    """Inspect a bounded sample of the page, independent of the visible tile."""
    from pymupdf import mupdf as m
    required = 128

    class StrokeSample(m.FzDevice2):
        def __init__(self):
            super().__init__()
            self.use_virtual_stroke_path()
            self.cookie = m.FzCookie()
            self.seen = self.thin = 0

        def stroke_path(self, ctx, path, stroke, ctm, *args):
            self.seen += 1
            if stroke.linewidth * m.ll_fz_matrix_expansion(ctm) <= 1:
                self.thin += 1
            if self.thin >= required or self.seen >= 512:
                self.cookie.set_abort()

    sample = StrokeSample()
    try:
        m.fz_run_display_list(display.this, sample, m.FzMatrix(), m.FzRect(m.FzRect.Fixed_INFINITE), sample.cookie)
    finally:
        m.fz_close_device(sample)
    return sample.thin >= required


def _reader_min_line_width(display, scale):
    # Skip ordinary paper sizes and thumbnails. Use the full sheet size even
    # for clipped tiles, fading the effect in with size and out at high zoom.
    rect = display.rect
    long_edge = max(rect.width, rect.height) * scale
    # Fade from the low-zoom cap near .65 px/pt to native rendering at 100% (96 dpi).
    minimum = min(.85, (long_edge - 600) / 200, 1.25 * (96 / 72 - scale))
    if minimum <= 0 or min(rect.width, rect.height) < 1000:
        return 0
    # All tiles of this immutable display list share the same sample. A new
    # list after editing starts fresh, without retaining the old page.
    dense = getattr(display, '_reader_dense_thin_strokes', None)
    if dense is None:
        dense = _has_dense_thin_strokes(display)
        display._reader_dense_thin_strokes = dense
    return minimum if dense else 0


def _draw_reader_paths(display, device, scissor, minimum):
    """Widen only path strokes in this replay. Never change MuPDF's shared graphics settings."""
    from pymupdf import mupdf as m

    class ReaderDevice(m.FzDevice2):
        def __init__(self, target):
            super().__init__()
            self.target = target
            self.use_virtual_stroke_path()
            # Forward the other drawing operations in order, including clips and masks.
            # The raw callbacks pass color pointers, not the tuples expected by ll_fz_fill_text.
            names = {'begin_tile': 'begin_tile_tid', 'end_mask': 'end_mask_tr'}
            for hook in dir(m.FzDevice2):
                if not hook.startswith('use_virtual_'):
                    continue
                op = hook.removeprefix('use_virtual_')
                if op in ('close_device', 'drop_device', 'stroke_path'):
                    continue
                send = getattr(m._mupdf, 'll_fz_' + names.get(op, op))
                setattr(self, op, lambda ctx, *args, send=send: send(target, *args))
                getattr(self, hook)()

        def stroke_path(self, ctx, path, stroke, ctm, *args):
            expansion = m.ll_fz_matrix_expansion(ctm)
            if expansion <= 0 or stroke.linewidth * expansion >= minimum:
                return m.ll_fz_stroke_path(self.target, path, stroke, ctm, *args)
            # The display list can also be used for printing. Its stroke state is borrowed.
            local = m.ll_fz_clone_stroke_state(stroke)
            try:
                local.linewidth = minimum / expansion
                m.ll_fz_stroke_path(self.target, path, local, ctm, *args)
            finally:
                m.ll_fz_drop_stroke_state(local)

    cookie = m.FzCookie()
    proxy = ReaderDevice(device.m_internal)
    try:
        m.fz_run_display_list(display.this, proxy, m.FzMatrix(), scissor, cookie)
    finally:
        m.fz_close_device(proxy)
    return not cookie.errors()


def _display_pixmap(display, matrix, *, reader, clip=None, supersample=1.0):
    if reader:
        from pymupdf import mupdf as m
        scale = math.hypot(matrix.a, matrix.b)
        try:
            minimum = _reader_min_line_width(display, scale / supersample) * supersample
            if minimum:
                pix = _reader_pixmap(display, matrix, clip, minimum, scale)
                if pix is not None:
                    return pix
        except (AttributeError, TypeError, ValueError, RuntimeError, m.FzErrorBase):
            # A binding or replay error must not prevent a readable page from opening.
            pass
    return display.get_pixmap(matrix=matrix, clip=clip, alpha=False)


def _reader_pixmap(display, matrix, clip, minimum, scale):
    import pymupdf as p
    m = p.mupdf
    # Match DisplayList.get_pixmap's device-space rounding, including rotated clips.
    transform = m.FzMatrix(*matrix)
    scissor = m.FzRect(*clip) if clip is not None else m.FzRect(m.FzRect.Fixed_INFINITE)
    bounds = m.fz_intersect_rect(m.fz_bound_display_list(display.this), scissor)
    bbox = m.fz_round_rect(m.fz_transform_rect(bounds, transform))
    # Rasterize one extra pixel around tiles so anti-aliasing can cross the edge.
    # Include strokes that reach the padded tile only after widening.
    area = bbox
    if clip is not None:
        area = m.fz_expand_irect(bbox, 1)
        scissor = m.fz_expand_rect(scissor, (2 + minimum / 2) / scale)
    pix = m.fz_new_pixmap_with_bbox(p.csRGB.this, area, m.FzSeparations(), 0)
    m.fz_clear_pixmap_with_value(pix, 255)
    device = m.fz_new_draw_device_with_bbox(transform, pix, area)
    try:
        if not _draw_reader_paths(display, device, scissor, minimum / scale):
            return None
    finally:
        m.fz_close_device(device)
    if clip is not None:
        # MuPDF 1.28.2's sub-pixmap view offsets RGB rows by bytes instead of pixels.
        tile = m.fz_new_pixmap_with_bbox(p.csRGB.this, bbox, m.FzSeparations(), 0)
        m.fz_copy_pixmap_rect(tile, pix, bbox, m.FzDefaultColorspaces(None))
        pix = tile
    return p.Pixmap('raw', pix)


def _print_pixmap(display, matrix, clip, minimum, scale):
    from pymupdf import mupdf as m
    try:
        pix = _reader_pixmap(display, matrix, clip, minimum, scale)
        if pix is not None:
            return pix
    except (AttributeError, TypeError, ValueError, RuntimeError, m.FzErrorBase):
        # 细线处理失败时仍按原线宽送印。
        pass
    return display.get_pixmap(matrix=matrix, clip=clip, alpha=False)


def _display_without_annotations(page, xrefs):
    # Keep the draft intact while Qt draws the selected artwork separately.
    import pymupdf as p
    m = p.mupdf
    display = p.DisplayList(m.fz_bound_page(page.this))
    device = m.fz_new_list_device(display.this)
    matrix = m.fz_make_matrix(1, 0, 0, 1, 0, 0)
    cookie = m.FzCookie()
    m.fz_run_page_contents(page.this, device, matrix, cookie)
    annot = m.pdf_first_annot(m.pdf_page_from_fz_page(page.this))
    while annot.m_internal:
        if m.pdf_to_num(m.pdf_annot_obj(annot)) not in xrefs:
            m.pdf_run_annot(annot, device, matrix, cookie)
        annot = m.pdf_next_annot(annot)
    m.fz_run_page_widgets(page.this, device, matrix, cookie)
    m.fz_close_device(device)
    return display


class _Source:
    """一个已打开的源文档。MuPDF 非线程安全，故每个文档单独加锁。"""

    __slots__ = ("path", "doc", "lock", "sizes", "rotations", "closed", "data",
                 "password", "safety", "disk_stamp", "label_rules", "label_starts",
                 "preview_doc", "preview_fonts", "import_warnings", "needs_encryption_choice",
                 "lost_structures", "safety_scan", "preview_revision", "geometry_limitations", "requires_copy",
                 "attachment_group")

    def __init__(self, path: str, doc: pymupdf.Document, data: bytes, password,
                  authentication: int, disk_stamp, progress_callback=None, *, defer_safety=False) -> None:
        from app.pdfstructure import inspect_safety, signature_steps
        self.path = path
        self.doc = doc
        self.preview_doc = None
        self.preview_fonts = set()
        self.preview_revision = 0
        self.safety_scan = signature_steps(doc) if defer_safety else None
        self.import_warnings = ()
        self.lock = threading.Lock()
        self.data = data
        self.password = password
        self.disk_stamp = disk_stamp
        self.needs_encryption_choice = False
        self.lost_structures = ()
        self.attachment_group = object()
        self.requires_copy = False
        if progress_callback:
            progress_callback(0, 0, "正在检查签名与文档结构")
        self.safety = inspect_safety(doc, authentication, signature='pending' if defer_safety else None)
        self.geometry_limitations = tuple(dict.fromkeys(label for key, label in (
            ('Names/Dests', '命名跳转定位'), ('Dests', '命名跳转定位'),
            ('OpenAction', '文档打开动作'), ('AA', '文档附加动作'))
            if doc.xref_get_key(doc.pdf_catalog(), key)[0] != 'null'))
        self.label_rules = tuple(doc.get_page_labels())
        self.label_starts = tuple(rule["startpage"] for rule in self.label_rules)
        self.sizes = []
        self.rotations = []
        for i in range(doc.page_count):
            page = doc.load_page(i)
            self.sizes.append(page.rect)
            self.rotations.append(page.rotation)
            if progress_callback:
                progress_callback(i + 1, doc.page_count, f"正在读取页面 · {os.path.basename(path)}")
        self.closed = False

    def close(self) -> None:
        with self.lock:
            self.closed = True
            self.safety_scan = None
            if self.preview_doc is not None:
                self.preview_doc.close()
                self.preview_doc = None
            self.preview_fonts.clear()
            if self.doc is not None:
                self.doc.close()
                self.doc = None
            self.data = b""
            self.password = None

    def doc_locked(self) -> pymupdf.Document:
        """调用方需已持有 self.lock。关闭与渲染可能交错，这里挡掉已关闭的文档。"""
        if self.closed:
            raise PdfError("源文档已关闭")
        if self.doc is None:
            # Outputs already validated in the worker need no second eager parse
            # in the GUI process. Open their native preview handle on first use.
            import pymupdf
            doc = pymupdf.open(stream=self.data, filetype="pdf")
            if doc.is_encrypted and doc.authenticate(self.password or "") <= 0:
                doc.close()
                raise PdfError("处理结果密码验证失败。")
            self.doc = doc
        return self.doc

    def preview_page_locked(self, index):
        from app.fontpreview import apply_font_maps, page_font_maps
        original = self.doc_locked()
        mappings = page_font_maps(original.load_page(index), self.preview_fonts)
        if mappings:
            self.preview_revision += 1
            if self.preview_doc is None:
                import pymupdf
                preview = pymupdf.open(stream=self.data, filetype="pdf")
                if preview.is_encrypted and preview.authenticate(self.password or "") <= 0:
                    preview.close()
                    raise PdfError("预览密码验证失败。")
                self.preview_doc = preview
            apply_font_maps(self.preview_doc, mappings)
        return (self.preview_doc if self.preview_doc is not None else original).load_page(index)

    def page_rotation(self, index: int) -> int:
        """源页面自带的 /Rotate。与尺寸一样在打开时算好，不需要加锁。"""
        try:
            return self.rotations[index]
        except IndexError:
            raise PdfError("页码超出范围") from None


class PdfStore:
    def __init__(self) -> None:
        self._owned_workspaces = {}
        self._native_lock = threading.RLock()
        self._sources: dict[str, _Source] = {}
        self._n = 0
        self._written_stamps = {}
        self._draft_lock = threading.RLock()
        self._draft = None
        self._draft_key = None
        self._draft_link_targets = {}
        self._draft_transform = None
        self._text_cache = None
        self._text_cache_bytes = 0
        self._annotation_cache = OrderedDict()
        self._note_markers = OrderedDict()
        self._annotation_lock = threading.Lock()
        self._active_render_key = None

    def _source(self, sid: str) -> _Source:
        src = self._sources.get(sid)
        if src is None:
            raise PdfError("源文档已关闭")
        return src

    def has_external_change(self, path: str) -> bool:
        key = _path_key(path)
        sources = [source for source in self._sources.values() if _path_key(source.path) == key]
        expected = self._written_stamps.get(key, sources[-1].disk_stamp if sources else None)
        if expected is None:
            return False
        try:
            return _file_stamp(path) != expected
        except OSError:
            return True

    def close_all(self) -> None:
        self._clear_edit_caches()
        with self._annotation_lock:
            self._annotation_cache.clear()
            self._note_markers.clear()
        sources = list(self._sources.values())
        self._sources.clear()
        self._written_stamps.clear()
        for src in sources:
            src.close()
        for workspace in self._owned_workspaces.values():
            workspace.cleanup()
        self._owned_workspaces.clear()

    def close_except(self, keep: set[str]) -> None:
        display = getattr(self, '_display_key', None)
        if display is not None and display[0][0].split(':edit:', 1)[0] not in keep:
            self._clear_edit_caches()
        if self._draft_key is not None and self._draft_key[0] not in keep:
            self._clear_edit_caches()
        for sid in [s for s in self._sources if s not in keep]:
            src = self._sources.pop(sid)
            src.close()
            workspace = self._owned_workspaces.pop(sid, None)
            if workspace is not None:
                workspace.cleanup()
        with self._annotation_lock:
            for cache in (self._annotation_cache, self._note_markers):
                for key in list(cache):
                    if key[0].split(":edit:", 1)[0] not in keep:
                        cache.pop(key)

    def _register(self, path: str, doc: pymupdf.Document, data: bytes, password,
                  authentication, disk_stamp, progress_callback=None, *, defer_safety=False) -> str:
        source = _Source(os.path.abspath(path), doc, data, password, authentication,
                          disk_stamp, progress_callback, defer_safety=defer_safety)
        self._n += 1
        sid = str(self._n)
        self._sources[sid] = source
        return sid

    def load(self, path: str, password: str | None = None, *, progress_callback=None, cancel=None,
             defer_safety=False) -> list[PageRef]:
        with cancellable_lock(self._native_lock, cancel):
            return self._load(path, password, progress_callback=progress_callback, cancel=cancel,
                              defer_safety=defer_safety)

    def load_clipboard_image(self, image, *, progress_callback=None, cancel=None):
        from pathlib import Path
        from app.storage import TemporaryWorkspace
        if image.isNull() or image.width()*image.height()>64_000_000:
            raise PdfError('剪贴板图片无效或超过 6400 万像素。')
        check_cancel(cancel)
        workspace=TemporaryWorkspace('clipboard')
        try:
            path=str(Path(workspace.name)/'剪贴板图片.png')
            if progress_callback:
                progress_callback(0,0,'正在准备剪贴板图片…')
            if not image.save(path,'PNG'):
                raise PdfError('无法准备剪贴板图片，请检查缓存目录的可用空间。')
            pages=self.load(path,progress_callback=progress_callback,cancel=cancel)
            self._owned_workspaces[pages[0].source_id]=workspace
            return pages
        except Exception:
            workspace.cleanup()
            raise

    def _load(self, path, password=None, *, progress_callback=None, cancel=None, defer_safety=False):
        path = os.path.abspath(path)
        check_cancel(cancel)
        if cancel:
            original_progress = progress_callback
            def progress_callback(current, total, message):
                check_cancel(cancel)
                if original_progress:
                    original_progress(current, total, message)
        if progress_callback:
            progress_callback(0, 0, f"正在打开 · {os.path.basename(path)}")
        mark("pdf_open_started")
        try:
            prepare_pdf_engine()
            import pymupdf
        except Exception as exc:
            raise PdfError(f"无法加载 PDF 引擎：{exc}") from exc
        try:
            stamp = _file_stamp(path)
            warnings = ()
            is_image = False
            if path.lower().endswith('.ofd'):
                from app.pdfworker import import_ofd
                data, warnings = import_ofd(path, progress_callback, cancel)
            else:
                from app.imaging import IMAGE_SUFFIXES, image_pdf_data
                is_image = path.lower().endswith(IMAGE_SUFFIXES)
                if is_image:
                    try:
                        data = image_pdf_data([path], progress_callback, cancel)
                    except (OperationCancelled, PdfError):
                        raise
                    except Exception as exc:
                        # Qt slots must receive a handled import error, not an
                        # uncaught exception from the image/PDF encoder.
                        raise PdfError(tr('无法导入图片 {name}：{error}', name=os.path.basename(path), error=str(exc))) from exc
                else:
                    with open(path, "rb", opener=_open_shared_pdf if os.name == "nt" else None) as fh:
                        data = fh.read()
            if _file_stamp(path) != stamp:
                raise PdfError("读取期间文件被其他程序修改，请重新打开。")
        except OSError as exc:
            raise PdfError(f"无法打开：{exc}") from exc
        try:
            doc = pymupdf.open(stream=data, filetype="pdf")
        except Exception as exc:
            raise PdfError(f"无法打开：{exc}") from exc
        try:
            authentication = 0
            if doc.is_encrypted:
                if not password:
                    raise NeedPassword("需要密码")
            if doc.xref_get_key(-1, "Encrypt")[0] != "null":
                authentication = doc.authenticate(password or "")
                if authentication <= 0:
                    raise PdfError("密码不正确")
            if doc.page_count < 1:
                raise PdfError("PDF 没有页面")
            sid = self._register(path, doc, data, password, authentication, stamp, progress_callback,
                                 defer_safety=defer_safety)
            self._source(sid).import_warnings = tuple(warnings)
            self._source(sid).requires_copy = is_image
            if cancel and cancel():
                self._sources.pop(sid).close()
                check_cancel(cancel)
            self._written_stamps.pop(_path_key(path), None)
            pages = [PageRef(sid, path, i, 0) for i in range(doc.page_count)]
            # One bounded batch avoids a transient read-only/banner/layout change
            # for small PDFs; complex documents yield the rest to the reader queue.
            if defer_safety:
                self.prepare_safety_step(pages[0])
            mark("first_pdf_loaded")
            mark('document_loaded', request_id=int(sid))
            return pages
        except OperationCancelled:
            if not doc.is_closed:
                doc.close()
            raise
        except (NeedPassword, PdfError):
            doc.close()
            raise
        except Exception as exc:
            doc.close()
            raise PdfError(str(exc)) from exc

    def page_size(self, ref: PageRef) -> tuple[float, float]:
        """页尺寸在打开文档时已算好，这里只查表，不需要加锁（UI 线程可放心调用）。"""
        src = self._source(ref.source_id)
        try:
            rect = src.sizes[ref.source_page]
        except IndexError:
            raise PdfError("页码超出范围") from None
        for edit in reversed(ref.edits):
            if edit.kind == 'page_geometry':
                options = dict(edit.details)
                width, height = options['width'], options['height']
                if (src.page_rotation(ref.source_page) + ref.rotation) % 180:
                    return height, width
                return width, height
        if ref.rotation % 180:
            return (rect.height, rect.width)
        return (rect.width, rect.height)

    def split_page(self, ref: PageRef, direction: str, cuts: tuple[float, ...], *, fit_a4=False,
                   target_size: tuple[float, float] | None = None, auto_orient=False):
        from app.pagegeometry import SplitGrid

        if direction not in ("vertical", "horizontal") or len(cuts) not in (1, 2):
            raise ValueError(tr('请至少分成两页。'))
        grid = SplitGrid(x=cuts) if direction == "vertical" else SplitGrid(y=cuts)
        return self.split_grid(ref, grid, fit_a4=fit_a4, target_size=target_size, auto_orient=auto_orient)

    def split_grid(self, ref, grid, *, fit_a4=False, target_size=None, auto_orient=False, cancel=None):
        if fit_a4 and target_size is None:
            import pymupdf as p
            target_size, auto_orient = p.paper_size("a4"), True
        return self.split_grids([ref], {0: grid}, target_size=target_size,
                                auto_orient=auto_orient, cancel=cancel)[0]

    def split_grids(self, pages, plan, *, target_size=None, auto_orient=False, progress=None, cancel=None):
        """Build one derived document per source, indexed by original workspace row."""
        import pymupdf as p
        from app.pdfstructure import copy_document_properties

        check_cancel(cancel)
        if target_size is not None and (len(target_size) != 2 or any(
                not math.isfinite(v) or not 10 <= v <= 14400 for v in target_size)):
            raise ValueError("分割后的页面宽高须为 3.53～5080 mm。")
        groups = {}
        for row in plan:
            groups.setdefault(pages[row].source_id, []).append(row)
        changes = {}
        done = 0
        for source_id, rows in groups.items():
            check_cancel(cancel)
            origin = self._source(source_id)
            refs = [pages[row] for row in rows]
            self.require_operation(refs, "modify")
            self.require_operation(refs, "copy")
            offsets = {}
            with p.open() as result:
                with cancellable_lock(self._native_lock, cancel), cancellable_lock(origin.lock, cancel):
                    copy_document_properties(result, {source_id: origin.doc_locked()}, [])
                for row in rows:
                    check_cancel(cancel)
                    if progress:
                        progress(done, len(plan), tr('第 {p0} 页 · {p1}', p0=row + 1, p1=f'{done + 1} / {len(plan)}'))
                    try:
                        offsets[row] = result.page_count
                        data = self._split_sheet(pages[row], plan[row], target_size, auto_orient, cancel)
                        with p.open(stream=data, filetype='pdf') as sheet:
                            result.insert_pdf(sheet, links=False, annots=False, widgets=False)
                    except (ValueError, PdfError, RuntimeError, OSError) as exc:
                        raise ValueError(tr('第 {p0} 页：{p1}', p0=row + 1, p1=str(exc))) from exc
                    done += 1
                check_cancel(cancel)
                data = result.tobytes(garbage=1, deflate=True)
            check_cancel(cancel)
            doc = p.open(stream=data, filetype='pdf')
            try:
                sid = self._register(origin.path, doc, data, origin.password, 0, origin.disk_stamp)
            except Exception:
                doc.close()
                raise
            derived = self._source(sid)
            derived.attachment_group = origin.attachment_group
            derived.needs_encryption_choice = origin.safety.encrypted or origin.needs_encryption_choice
            derived.requires_copy = origin.requires_copy or origin.safety.signature == 'present'
            derived.lost_structures = tuple(dict.fromkeys(
                (*origin.lost_structures, *origin.safety.special_structures)))
            for row, offset in offsets.items():
                changes[row] = [PageRef(sid, pages[row].source_path, offset + i) for i in range(plan[row].count)]
        check_cancel(cancel)
        return changes

    def _split_sheet(self, ref, grid, target_size, auto_orient, cancel):
        """Deduplicate repeated images within one sheet before accumulating the batch."""
        import pymupdf as p
        with p.open() as source, p.open() as normalized, p.open() as result:
            with self._render_page(ref, cancel) as page:
                source.insert_pdf(page.parent, from_page=page.number, to_page=page.number,
                                  links=False, annots=True, widgets=True)
                rotation = (page.rotation + ref.rotation) % 360
            source[0].set_rotation(rotation)
            source.bake(annots=True, widgets=True)
            width, height = source[0].rect.width, source[0].rect.height
            source[0].set_rotation(0)
            visible = normalized.new_page(width=width, height=height)
            # Import the visible CropBox without changing its origin or extent.
            if source[0].get_contents():
                visible.show_pdf_page(visible.rect, source, 0, rotate=-rotation)
            for left, top, right, bottom in grid.cells():
                check_cancel(cancel)
                clip = p.Rect(left * width, top * height, right * width, bottom * height)
                with p.open() as cropped:
                    cropped.insert_pdf(normalized, from_page=0, to_page=0, links=False,
                                       annots=False, widgets=False)
                    cropped[0].clip_to_rect(clip)
                    page_width, page_height = clip.width, clip.height
                    if target_size is not None:
                        page_width, page_height = target_size
                        if auto_orient and (page_width > page_height) != (clip.width > clip.height):
                            page_width, page_height = page_height, page_width
                    target = result.new_page(width=page_width, height=page_height)
                    target.show_pdf_page(target.rect, cropped, 0, clip=clip)
            check_cancel(cancel)
            return result.tobytes(garbage=4, deflate=True)

    def source_rotation(self, ref: PageRef) -> int:
        """页面在源文件里自带的 /Rotate（0/90/180/270）。同样只查表，UI 线程可放心调用。"""
        return self._source(ref.source_id).page_rotation(ref.source_page)

    def page_label(self, ref):
        """Cached metadata only: never wait on a render lock in the UI."""
        from bisect import bisect_right
        source = self._source(ref.source_id)
        if not source.label_rules:
            return None
        index = bisect_right(source.label_starts, ref.source_page) - 1
        if index < 0:
            return None
        import pymupdf
        rule = source.label_rules[index]
        style = rule.get("style", "")
        number = ref.source_page - rule["startpage"] + rule.get("firstpagenum", 1) - int(style in ("a", "A"))
        return pymupdf.utils.construct_label(style, rule.get("prefix", ""), number)

    def authenticate_owner(self, sid: str, password: str) -> None:
        """仅在管理密码验证成功后，更新内存中的来源权限和后续写出凭证。"""
        import pymupdf
        source = self._source(sid)
        with self._native_lock, source.lock:
            if source.closed:
                raise PdfError("源文档已关闭")
            with pymupdf.open(stream=source.data, filetype="pdf") as doc:
                authentication = doc.authenticate(password)
                if authentication <= 0 or not authentication & 4:
                    raise PdfError("管理密码不正确，无法解除权限限制。")
            source.password = password
            source.safety = replace(source.safety, owner_authenticated=True)

    def operation_reason(self, pages: list[PageRef], operation: str) -> str:
        if not pages:
            return ""
        import pymupdf
        for sid in dict.fromkeys(page.source_id for page in pages):
            safety = self._source(sid).safety
            if safety.signature == 'pending':
                if operation not in ('copy', 'print'):
                    return safety.read_only_reason
            elif safety.signature == 'unknown' and operation not in ('print', 'editable_copy', 'raster_copy'):
                return safety.read_only_reason
            if operation == "decrypt" and safety.needs_owner_for_decryption:
                return "解除打印、复制等权限限制需要管理密码。"
            if operation == "editable_copy":
                if safety.signature != "present":
                    return "只有已识别的签名文件可以制作可编辑副本；无法判断的签名结构继续只读保护。"
                if not safety.allows(pymupdf.PDF_PERM_MODIFY) or not safety.allows(pymupdf.PDF_PERM_COPY):
                    return "当前密码不允许修改或导出内容，不能制作可编辑副本。"
            if operation in ("modify", "merge") and safety.read_only_reason:
                return safety.read_only_reason
            permission = {"print": pymupdf.PDF_PERM_PRINT, "copy": pymupdf.PDF_PERM_COPY,
                          "merge": pymupdf.PDF_PERM_COPY,
                          "raster_copy": pymupdf.PDF_PERM_COPY,
                          "annotate": pymupdf.PDF_PERM_ANNOTATE, "content_edit": pymupdf.PDF_PERM_MODIFY,
                          "outline": pymupdf.PDF_PERM_MODIFY}.get(operation)
            if permission is not None and not safety.allows(permission):
                return {"print": "当前密码不允许打印。", "copy": "当前密码不允许导出内容。",
                        "merge": "当前密码不允许导出内容。",
                        "raster_copy": "当前密码不允许导出影像副本，请使用管理密码重新打开。",
                        "annotate": "当前密码不允许添加或修改批注。", "content_edit": "当前密码不允许修改页面内容。",
                        "outline": "当前密码不允许修改大纲。"}[operation]
        return ""

    def has_signed_pages(self, pages: list[PageRef]) -> bool:
        return any(
            self._source(sid).safety.signature == 'present' for sid in {page.source_id for page in pages})

    def require_signature_copy_target(self, dest, *, signed_pages, operation):
        if self.is_source_destination(dest, signed_only=True) or (
                signed_pages and operation in ('merge', 'editable_copy') and self.is_source_destination(dest)):
            raise PdfError('签名文件只能另存副本，不能覆盖来源文件。')

    def require_operation(self, pages: list[PageRef], operation: str) -> None:
        reason = self.operation_reason(pages, operation)
        if reason:
            raise PdfError(reason)

    def list_annotations(self, pages, progress=None, cancel=None):
        """Read review annotations from the current page order, including unsaved edits."""
        import pymupdf

        entries = []
        title = tr('正在查找批注…')
        total = len(pages)
        for number, ref in enumerate(pages, 1):
            check_cancel(cancel)
            snapshot = self.cached_annotations(ref)
            if snapshot is None:
                annotations, matrix = self._read_page_annotations(ref, cancel)
            else:
                annotations = snapshot['annotations']
                matrix = pymupdf.Matrix(snapshot['matrix'])
            for item in annotations:
                check_cancel(cancel)
                if (not item['visible'] or item['watermark'] or item['image_settings']
                        or item['kind'] == pymupdf.PDF_ANNOT_FILE_ATTACHMENT):
                    continue
                rect = tuple(pymupdf.Rect(item['rect']) * matrix)
                entries.append(AnnotationEntry(number, item['kind'], item['content'] or '', rect))
            if progress and (number % 16 == 0 or number == total):
                progress(number, total, title)
        return entries

    def _read_page_annotations(self, ref, cancel):
        from app.pdfedits import annotation_summary

        def summarize(page):
            return annotation_summary(page), page.rotation_matrix * self._extra_rotation(page, ref)

        if ref.edits:
            with self._render_page(ref, cancel) as page:
                return summarize(page)
        # Skip unmarked source pages without loading fonts, text or a preview.
        with cancellable_lock(self._native_lock, cancel):
            source = self._source(ref.source_id)
            with cancellable_lock(source.lock, cancel):
                document = source.doc_locked()
                if document.xref_get_key(document.page_xref(ref.source_page), 'Annots')[0] == 'null':
                    return (), None
                return summarize(document.load_page(ref.source_page))

    def list_attachments(self, pages, progress=None, cancel=None):
        from app.i18n import tr
        from app.pdfattachments import PdfAttachment, attachment_name, file_attachment_annotations

        items = []
        visited = set()
        title = tr('正在查找附件…')
        for number, ref in enumerate(pages, 1):
            with cancellable_lock(self._native_lock, cancel):
                source = self._source(ref.source_id)
                with cancellable_lock(source.lock, cancel):
                    document = source.doc_locked()
                    if source.attachment_group not in visited:
                        visited.add(source.attachment_group)
                        for index in range(document.embfile_count()):
                            check_cancel(cancel)
                            items.append(PdfAttachment(ref, index, attachment_name(document.embfile_info(index))))
                    has_annotations = document.xref_get_key(document.page_xref(ref.source_page), 'Annots')[0] != 'null'
                    if has_annotations and not ref.edits:
                        page = document.load_page(ref.source_page)
                        items.extend(PdfAttachment(ref, key, attachment_name(annot.file_info), number)
                                     for key, annot in file_attachment_annotations(page))
                if has_annotations and ref.edits:
                    with self._render_page_locked(ref, cancel) as page:
                        items.extend(PdfAttachment(ref, key, attachment_name(annot.file_info), number)
                                     for key, annot in file_attachment_annotations(page))
            if progress and (number % 16 == 0 or number == len(pages)):
                progress(number, len(pages), title)
        return items

    def read_attachment(self, ref, key, cancel=None):
        from app.i18n import tr
        from app.pdfattachments import attachment_name, file_attachment_annotations

        self.require_operation([ref], 'copy')
        with cancellable_lock(self._native_lock, cancel):
            if isinstance(key, int):
                source = self._source(ref.source_id)
                with cancellable_lock(source.lock, cancel):
                    document = source.doc_locked()
                    return attachment_name(document.embfile_info(key)), document.embfile_get(key)
            with self._render_page_locked(ref, cancel) as page:
                for identifier, annot in file_attachment_annotations(page):
                    if identifier == key:
                        return attachment_name(annot.file_info), annot.get_file()
        raise PdfError(tr('找不到此附件。'))

    def read_linked_pdf(self, ref, link, pages, cancel=None):
        from app.i18n import tr
        from app.pdfattachments import catalogue_link_attachment, page_attachment_reference
        import pymupdf

        self.require_operation([ref], 'copy')
        with cancellable_lock(self._native_lock, cancel):
            source = self._source(ref.source_id)
            with cancellable_lock(source.lock, cancel):
                document = source.doc_locked()
                try:
                    if isinstance(link.attachment, int):
                        result = catalogue_link_attachment(document, link.attachment)
                        if result is not None:
                            return result
                        match = None
                    else:
                        match = page_attachment_reference(document, *link.attachment)
                except (pymupdf.mupdf.FzErrorBase, ValueError, RuntimeError):
                    match = None
            if match is not None:
                number, key = match
                candidates = [page for page in pages
                              if page.source_id == ref.source_id and page.source_page == number]
                if candidates:
                    target = next((page for page in candidates if page.copy_group == ref.copy_group), candidates[0])
                    return self.read_attachment(target, key, cancel)
        raise PdfError(tr('找不到此附件。'))

    def named_link_destination(self, ref, name):
        from app.pdfattachments import named_pdf_destination

        source = self._source(ref.source_id)
        with self._native_lock, source.lock:
            return named_pdf_destination(source.doc_locked(), name)

    def own_temporary_source(self, ref, workspace):
        self._source(ref.source_id).requires_copy = True
        self._owned_workspaces[ref.source_id] = workspace

    def is_temporary_source(self, path):
        if not path:
            return False
        key = _path_key(path)
        for sid in tuple(self._owned_workspaces):
            source = self._sources.get(sid)
            if source is not None and _path_key(source.path) == key:
                return True
        return False

    def protection_reports(self, pages, progress=None, cancel=None):
        from pathlib import Path
        from app.signatureinfo import collect_signature_info
        reports = []
        for ref in {page.source_id: page for page in pages}.values():
            check_cancel(cancel)
            while not self.prepare_safety_step(ref):
                check_cancel(cancel)
                if progress:
                    progress(0, 0, '正在完成原件保护检查')
            source = self._source(ref.source_id)
            with cancellable_lock(self._native_lock, cancel), cancellable_lock(source.lock, cancel):
                rows, issues = collect_signature_info(source.doc_locked(), progress, cancel)
                reports.append(dict(source_id=ref.source_id, name=Path(source.path).name,
                                    safety=source.safety, signatures=rows, issues=issues,
                                    ofd=any(page.source_id == ref.source_id and page.source_path.lower().endswith('.ofd')
                                            for page in pages)))
        return reports

    def is_source_destination(self, dest: str, *, signed_only=False) -> bool:
        target_key = _path_key(dest)
        for source in self._sources.values():
            if signed_only and source.safety.signature != 'present':
                continue
            if _path_key(source.path) == target_key:
                return True
            try:
                if os.path.samefile(source.path, dest):
                    return True
            except OSError:
                continue
        return False

    def _check_destination(self, dest):
        try:
            return self._inspect_destination(dest)
        except PdfError:
            raise
        except Exception as exc:
            raise PdfError(f"无法检查目标文件，请另存新文件：{exc}") from exc

    def _inspect_destination(self, dest):
        from app.storage import check_attachment_output_destination

        check_attachment_output_destination(dest)
        if os.fspath(dest).lower().endswith('.ofd'):
            raise PdfError('OFD 原文件受保护，请另存为 PDF。')
        for source in self._sources.values():
            if source.path.lower().endswith('.ofd'):
                same = _path_key(source.path) == _path_key(dest)
                try:
                    same = same or os.path.samefile(source.path, dest)
                except OSError:
                    pass
                if same:
                    raise PdfError('OFD 原文件受保护，请另存为 PDF。')
        if not os.path.exists(dest):
            return
        import pymupdf
        from app.pdfstructure import inspect_safety, signature_state
        stamp = _file_stamp(dest)
        key = _path_key(dest)
        matching = [source for source in self._sources.values() if _path_key(source.path) == key]
        if not matching:
            for source in self._sources.values():
                try:
                    if os.path.samefile(source.path, dest):
                        matching.append(source)
                except OSError:
                    continue
        password = matching[-1].password if matching else None
        if matching:
            expected = self._written_stamps.get(key, matching[-1].disk_stamp)
            if expected != stamp:
                raise PdfError("目标文件在打开后被其他程序修改，请另存新文件，避免覆盖新的内容。")
        with pymupdf.open(dest) as existing:
            authentication = 0
            if existing.xref_get_key(-1, "Encrypt")[0] != "null":
                authentication = existing.authenticate(password or "")
                if authentication <= 0:
                    raise PdfError("无法检查目标文件的签名状态，请另存到新文件。")
            if signature_state(existing) != "none":
                raise PdfError("目标文件含数字签名或无法确认签名状态，禁止覆盖，请另存新文件。")
            if inspect_safety(existing, authentication).read_only_reason:
                raise PdfError("目标文件的权限不允许覆盖，请另存新文件。")
        if _file_stamp(dest) != stamp:
            raise PdfError("检查期间目标文件被其他程序修改，请另存新文件。")
        return stamp

    def _output_layout(self, pages, sources, options, *, force_rebuild=False):
        warnings = []
        numbers = {sid: [p.source_page for p in pages if p.source_id == sid] for sid in sources}
        single = len(sources) == 1
        sid = next(iter(sources))
        preserve_structure = not force_rebuild and single and len(numbers[sid]) == len(set(numbers[sid]))
        for ordinal, (source_id, source) in enumerate(sources.items(), 1):
            special = source.safety.special_structures
            unchanged = single and numbers[source_id] == list(range(len(source.sizes)))
            risky = special if not preserve_structure else tuple(
                item for item in special if item not in ("可选内容图层", "无障碍标签结构") and not unchanged)
            risky = tuple(dict.fromkeys((*source.lost_structures, *risky)))
            if risky:
                tags_only = set(risky) == {'无障碍标签结构'}
                if not options.allow_structure_loss and not (tags_only and options.allow_tag_loss):
                    if tags_only:
                        raise WriteNeedsConfirmation(
                            '合并后，供屏幕阅读器使用的标题、段落和阅读顺序信息可能无法完整保留。', 'accessibility')
                    raise WriteNeedsConfirmation(
                        "当前页面重组无法保证以下信息完整保留：\n" + "、".join(risky) +
                        "\n原文件不会覆盖。可明确确认后另存副本。", "structure")
                warnings.append(f'来源 {ordinal} 的辅助阅读信息可能未保留。' if tags_only else
                                f"来源 {ordinal} 的特殊结构需在副本中核对：{'、'.join(risky)}。")
        if (options.preserve_encryption and not options.encryption
                and (any(s.needs_encryption_choice for s in sources.values())
                     or not preserve_structure and any(s.safety.encrypted for s in sources.values()))):
            raise WriteNeedsConfirmation("本次页面组合无法沿用各来源的原密码。\n"
                                         "请明确选择新的输出密码，或选择不加密。", "encryption")
        return numbers, preserve_structure, warnings

    def _repair_source_pages(self, doc, cancel):
        originals = []
        was_repaired = doc.is_repaired
        for number in range(doc.page_count):
            check_cancel(cancel)
            try:
                xref = doc.page_xref(number)
                definition = doc.xref_object(xref, compressed=True, ascii=True)
            except Exception as exc:
                raise _recovery_error(f"修复前无法读取第 {number + 1} 页的页面信息。") from exc
            if not definition.startswith('<<') or (doc.is_repaired and not was_repaired):
                raise _recovery_error(f"修复前无法确认第 {number + 1} 页的页面信息。")
            originals.append((xref, definition))
        try:
            doc.repair()
        except Exception as exc:
            raise _recovery_error("PDF 引擎未能重建内部索引。") from exc
        if doc.page_count != len(originals):
            raise _recovery_error(f"修复使页数从 {len(originals)} 页变为 {doc.page_count} 页。")
        # The rebuilt index can pick an older definition of the same page object.
        for number, (xref, definition) in enumerate(originals):
            check_cancel(cancel)
            if doc.page_xref(number) != xref:
                raise _recovery_error(f"修复后第 {number + 1} 页与原来的页面对应不上。")
            try:
                if doc.xref_object(xref, compressed=True, ascii=True) != definition:
                    doc.update_object(xref, definition)
            except Exception as exc:
                raise _recovery_error(f"无法恢复第 {number + 1} 页原有的页面信息。") from exc

    def _assemble(self, pages, sources, options, progress_callback, *, recover=False, cancel=None):
        import pymupdf
        from app.pdfattachments import select_pages_preserving_attachments, stabilize_page_attachment_links
        from app.pdfstructure import (
            capture_navigation, copy_document_properties, namespace_form_fields,
            inspect_safety, page_object_signature, restore_navigation,
        )
        documents = {}
        copy_documents = {}
        copy_signatures = {}
        out = None
        numbers, preserve_structure, warnings = self._output_layout(pages, sources, options)
        single = len(sources) == 1
        sid = next(iter(sources))

        def open_source(source):
            doc = pymupdf.open(stream=source.data, filetype="pdf")
            try:
                if doc.is_encrypted and doc.authenticate(source.password or "") <= 0:
                    raise PdfError("无法读取源文档的加密信息")
                if recover:
                    self._repair_source_pages(doc, cancel)
                    auth = doc.authenticate(source.password or "") if source.safety.encrypted else 0
                    if doc.page_count != len(source.sizes):
                        raise _recovery_error(f"修复后可读取 {doc.page_count} 页，当前文档有 {len(source.sizes)} 页。")
                    repaired_safety = inspect_safety(doc, auth)
                    if repaired_safety.signature != source.safety.signature:
                        raise _recovery_error("修复后文档的数字签名状态发生变化。")
                    if repaired_safety.special_structures != source.safety.special_structures:
                        structures = set(repaired_safety.special_structures) ^ set(source.safety.special_structures)
                        raise _recovery_error(f"修复后以下文档设置发生变化。{'、'.join(sorted(structures))}。")
                    if repaired_safety != source.safety:
                        raise _recovery_error("修复后文档的加密或权限设置发生变化。")
                return doc
            except Exception:
                doc.close()
                raise

        try:
            for source_id, source in sources.items():
                documents[source_id] = open_source(source)
            if (preserve_structure and documents[sid].is_form_pdf
                    and (numbers[sid] != list(range(len(sources[sid].sizes)))
                         or len({ref.copy_group for ref in pages}) > 1)):
                # Document.select removes the AcroForm catalog, even when widgets remain visible.
                numbers, preserve_structure, warnings = self._output_layout(
                    pages, sources, options, force_rebuild=True)
            snapshots = {}
            used_fields = set()
            for ordinal, (source_id, doc) in enumerate(documents.items(), 1):
                if not preserve_structure:
                    renamed = namespace_form_fields(doc, used_fields, ordinal, numbers[source_id])
                    if renamed:
                        warnings.append(f"来源 {ordinal} 的 {renamed} 个同名表单字段已增加来源编号。")
                try:
                    snapshots[source_id] = capture_navigation(
                        doc, numbers[source_id], allow_structure_loss=options.allow_structure_loss,
                        warnings=warnings)
                except ValueError as exc:
                    raise WriteNeedsConfirmation(f"来源 {ordinal}：{exc}\n"
                                                 "请明确确认后另存副本，原件不会覆盖。", "structure") from exc
            if not preserve_structure:
                groups = {}
                for ref in pages:
                    if ref.copy_group:
                        groups.setdefault((ref.source_id, ref.copy_group), []).append(ref.source_page)
                for ordinal, (key, selected) in enumerate(groups.items(), len(documents) + 1):
                    source = sources[key[0]]
                    doc = open_source(source)
                    copy_documents[key] = doc
                    namespace_form_fields(doc, used_fields, ordinal, selected)
                    copy_signatures[key] = {number: page_object_signature(doc[number]) for number in set(selected)}
            attachment_names = None
            if preserve_structure:
                out = documents.pop(sid)
                if numbers[sid] != list(range(out.page_count)):
                    select_pages_preserving_attachments(out, numbers[sid])
                for index, ref in enumerate(pages):
                    out[index].set_rotation((sources[sid].page_rotation(ref.source_page) + ref.rotation) % 360)
                    if progress_callback:
                        progress_callback(index + 1, len(pages), "正在保留文档结构并整理页面")
            else:
                out = pymupdf.open()
                keys = [(ref.source_id, ref.copy_group) if (ref.source_id, ref.copy_group) in copy_documents
                        else (ref.source_id, 0) for ref in pages]
                remaining = Counter(keys)
                form_data = {}
                for key, ref in zip(keys, pages):
                    doc = copy_documents.get(key, documents[ref.source_id])
                    if key not in form_data and doc.is_form_pdf:
                        form_data[key] = doc.tobytes()
                for index, ref in enumerate(pages):
                    key = keys[index]
                    remaining[key] -= 1
                    doc = copy_documents.get(key, documents[ref.source_id])
                    # MuPDF can drop sibling widgets when a form source handle is reused.
                    with (pymupdf.open(stream=form_data[key], filetype="pdf")
                          if key in form_data else nullcontext(doc)) as insert_source:
                        out.insert_pdf(insert_source, from_page=ref.source_page, to_page=ref.source_page,
                                       rotate=(sources[ref.source_id].page_rotation(ref.source_page) + ref.rotation) % 360,
                                       links=False, annots=True, widgets=True, join_duplicates=True,
                                       final=int(key in form_data or remaining[key] == 0))
                    if progress_callback:
                        progress_callback(index + 1, len(pages), "正在组装 PDF 并保留页面对象")
                attachment_names = copy_document_properties(out, documents, warnings,
                    source_paths={sid: _path_key(source.path) for sid, source in sources.items()})
            for index, ref in enumerate(pages):
                expected = copy_signatures.get((ref.source_id, ref.copy_group),
                                               snapshots[ref.source_id]["objects"])[ref.source_page]
                if page_object_signature(out[index]) != expected:
                    raise PdfError(f"第 {index + 1} 页的批注或表单未完整保留，已停止写入，原文件未改动。")
            # 全页原序的单一来源保留原始跳转定义；重排、抽取及合并才重新映射。
            if not preserve_structure or numbers[sid] != list(range(len(sources[sid].sizes))):
                restore_navigation(out, pages, snapshots, warnings, merged=not single, attachment_names=attachment_names)
            elif any(ref.edits for ref in pages):
                stabilize_page_attachment_links(out, (link for links in snapshots[sid]['embedded_links'].values()
                                                       for link in links))
            password = sources[sid].password if preserve_structure and options.preserve_encryption else None
            keep_encryption = preserve_structure and options.preserve_encryption
            return out, password, keep_encryption, warnings
        except Exception:
            if out is not None:
                out.close()
            raise
        finally:
            for doc in (*documents.values(), *copy_documents.values()):
                doc.close()

    def prepare_safety_step(self, ref):
        source = self._source(ref.source_id)
        with source.lock:
            source.doc_locked()
            scan = getattr(source, 'safety_scan', None)
            if scan is None:
                return True
            try:
                next(scan)
            except StopIteration as result:
                source.safety = replace(source.safety, signature=result.value)
                source.safety_scan = None
                mark('document_protection_ready', request_id=int(ref.source_id))
                return True
            return False

    def prepare_annotations(self, ref):
        with self._render_page(ref) as page:
            self._cache_annotations(ref, page)
        return self.cached_annotations(ref)

    def render_preview(self, ref, width):
        """阅读预览渲染：低倍率（如整页显示/大幅面图纸）采用 2× 或 1.5× 超采样 + Lanczos 缩小，提升小字、细线与扫描件清晰度。"""
        target_w = max(int(width), 1)
        base_w, base_h = self.page_size(ref)
        zoom = target_w / (base_w or 1)
        target_h = max(1, round(base_h * zoom))
        supersample_factor = 1.0
        if zoom < 1.5 and target_w >= 200:
            if target_w * target_h * 4 <= 8_000_000:
                supersample_factor = 2.0
            elif target_w * target_h * 2.25 <= 16_000_000:
                supersample_factor = 1.5
        render_w = max(target_w + 1, round(target_w * supersample_factor)) if supersample_factor > 1.0 else target_w
        image = self.render_qimage(ref, render_w, prepare_annotations=False, reader=True,
                                   reader_supersample=render_w / target_w)
        if supersample_factor > 1.0 and image.width() > target_w and image.height() > target_h:
            pil_image = _pil_image()
            rgb = image.convertToFormat(QImage.Format.Format_RGB888)
            raw_in = bytes(rgb.constBits().asstring(rgb.bytesPerLine() * rgb.height()))
            source = pil_image.frombytes("RGB", (rgb.width(), rgb.height()), raw_in, "raw", "RGB", rgb.bytesPerLine(), 1)
            down = source.resize((target_w, target_h), pil_image.Resampling.LANCZOS)
            raw_out = down.tobytes("raw", "RGB")
            image = QImage(raw_out, target_w, target_h, target_w * 3, QImage.Format.Format_RGB888).convertToFormat(
                QImage.Format.Format_RGB32
            )
        return image

    @staticmethod
    def _page_matrix(page, rotation, width):
        import pymupdf
        base = page.rect.height if rotation % 180 else page.rect.width
        zoom = max(int(width), 1) / (base or 1)
        return pymupdf.Matrix(zoom, zoom).prerotate(rotation)

    def render_qimage(self, ref: PageRef, width: int, *, prepare_annotations=True, reader=False,
                      for_print=False, reader_supersample=1.0) -> QImage:
        with self._render_page(ref) as page:
            matrix = self._page_matrix(page, ref.rotation, width)
            display = self._reader_display_for_page(ref, page) if reader else self._display_for_page(ref, page)
            pix = _display_pixmap(display, matrix, reader=reader and not for_print, supersample=reader_supersample)
            if for_print:
                # Annotations are already painted by the display list. Printing
                # needs no hit-test metadata. Trim before allocating RGB32.
                self.trim_raster_cache()
            elif prepare_annotations:
                try:
                    self._cache_annotations(ref, page)
                except Exception:
                    # A malformed annotation must not prevent the page image loading.
                    pass
        image = _to_qimage(pix)
        if image.isNull():
            raise PdfError("无法渲染页面")
        return image

    def trim_raster_cache(self, cancel=None) -> None:
        """Release decoded images after a one-pass scan or print render."""
        import pymupdf
        # MuPDF's store is shared across documents. Leave room for small
        # reusable resources such as fonts. Reader/thumbnail caches stay intact.
        with cancellable_lock(self._native_lock, cancel):
            pymupdf.TOOLS.store_shrink(90)

    def _display_for_page(self, ref, page):
        if self._active_render_key is not None and ref.render_key != self._active_render_key:
            return page.get_displaylist(annots=True)
        self._select_page_cache(ref)
        if self._display_list is None:
            self._display_list = page.get_displaylist(annots=True)
        return self._display_list

    def _reader_display_for_page(self, ref, page):
        from app.fontpreview import fixed_font_display
        from app.pdfedits import iter_annotations, note_marker_color
        import pymupdf as p
        active = self._active_render_key is None or ref.render_key == self._active_render_key
        if active:
            self._select_page_cache(ref)
            if self._reader_display_list is not None:
                return self._reader_display_list
        notes = []
        xrefs = set()
        note_kind = p.PDF_ANNOT_TEXT
        if any(kind == note_kind for _, kind, _ in page.annot_xrefs()):
            extra = p.Matrix(1, 1).prerotate(ref.rotation)
            bounds = page.rect * extra
            matrix = page.rotation_matrix * extra * p.Matrix(1, 0, 0, 1, -bounds.x0, -bounds.y0)
            for annot in iter_annotations(page):
                if annot.type[0] != note_kind:
                    continue
                color = note_marker_color(annot)
                if color:
                    rect = annot.rect
                    if not rect.is_empty:
                        xrefs.add(annot.xref)
                        notes.append((tuple(rect * matrix), color))

        def draw(target):
            return _display_without_annotations(target, xrefs) if xrefs else target.get_displaylist(annots=True)

        display = fixed_font_display(page, self._source(ref.source_id), draw)
        if display is None:
            display = draw(page) if xrefs else self._display_for_page(ref, page)
        if notes:
            with self._annotation_lock:
                self._cache_note_markers(ref.render_key, tuple(notes))
        if active:
            self._reader_display_list = display
        return display

    def _cache_note_markers(self, key, markers):
        self._note_markers[key] = markers
        self._note_markers.move_to_end(key)
        if len(self._note_markers) > 128:
            self._note_markers.popitem(last=False)

    def cached_note_markers(self, ref):
        with self._annotation_lock:
            if ref.render_key in self._note_markers:
                self._note_markers.move_to_end(ref.render_key)
                return self._note_markers[ref.render_key]
            return self._annotation_cache.get(ref.render_key, {}).get('note_rects', ())

    def _select_page_cache(self, ref):
        key = (ref.render_key, getattr(self._source(ref.source_id), 'preview_revision', 0))
        if getattr(self, '_display_key', None) != key:
            self._display_key = key
            self._display_list = None
            self._reader_display_list = None
            self._textpages = OrderedDict()

    def _textpage_for_page(self, ref, page, flags):
        # TextPage excludes annotation text, matching Page.get_text's semantics.
        if self._active_render_key is not None and ref.render_key != self._active_render_key:
            return page.get_textpage(flags=flags)
        self._select_page_cache(ref)
        cached = self._textpages.get(flags)
        if cached is None:
            text = page.get_textpage(flags=flags)
            # PyMuPDF's TextPage.parent is weak; keep its Page alive too.
            self._textpages[flags] = (page, text)
            while len(self._textpages) > 2:
                self._textpages.popitem(last=False)
        else:
            text = cached[1]
        self._textpages.move_to_end(flags)
        return text

    @staticmethod
    def _extra_rotation(page, ref):
        import pymupdf

        rotation = pymupdf.Matrix(1, 1).prerotate(ref.rotation)
        bounds = page.rect * rotation
        return rotation * pymupdf.Matrix(1, 0, 0, 1, -bounds.x0, -bounds.y0)

    def _cache_annotations(self, ref, page):
        from app.pdfattachments import embedded_pdf_links
        from app.pdfedits import annotation_summary
        from app.pdfstructure import _destination, page_pdf_matrix
        import pymupdf
        with self._annotation_lock:
            if ref.render_key in self._annotation_cache:
                return
        extra = self._extra_rotation(page, ref)
        matrix = page.rotation_matrix * extra
        # Prepared off the GUI thread. Mouse hover never builds text/table snapshots.
        boxes = tuple(tuple(pymupdf.Rect(word[:4]) * matrix)
                       for word in self._textpage_for_page(ref, page, pymupdf.TEXTFLAGS_WORDS).extractWORDS()
                      if str(word[4]).strip())
        annotations = annotation_summary(page)
        source_matrix = page_pdf_matrix(page) * extra
        draft = page.parent is self._draft
        links = []
        if not draft:
            links.extend({'embedded_pdf': target, 'from': tuple(rect * source_matrix)}
                         for rect, target in embedded_pdf_links(page))
        for link in page.get_links():
            destination = self._draft_link_targets.get(link.get('uri')) if draft else None
            if destination is None:
                try:
                    destination = _destination(page.parent, link)
                except ValueError:
                    destination = link
            item = dict(destination)
            item['from'] = tuple(pymupdf.Rect(link['from']) * extra)
            if isinstance(item.get('to'), pymupdf.Point):
                item['to'] = tuple(item['to'])
            links.append(item)
        if draft:
            source_matrix = self._draft_transform * source_matrix
        summary = dict(annotations=annotations, text_boxes=boxes, matrix=tuple(matrix),
                       links=tuple(links), source_pdf_matrix=tuple(source_matrix),
                       file_attachments=tuple(dict(attachment_id=item['id'],
                           **{'from': tuple(pymupdf.Rect(item['rect']) * matrix)})
                           for item in annotations if item.get('attachment_visible')),
                       note_rects=tuple((tuple(pymupdf.Rect(item['rect']) * matrix), item['note_marker_color'])
                           for item in annotations if item.get('note_marker_color')))
        with self._annotation_lock:
            self._annotation_cache[ref.render_key] = summary
            while len(self._annotation_cache) > 128:
                self._annotation_cache.popitem(last=False)

    def cached_annotations(self, ref):
        """GUI-safe metadata lookup: no native PDF access or document lock."""
        with self._annotation_lock:
            hit = self._annotation_cache.get(ref.render_key)
            if hit is not None:
                self._annotation_cache.move_to_end(ref.render_key)
            return hit

    def image_editor_preview(self, ref, identifier, width, *, background=None):
        """Prepare a bounded source preview and a backdrop once per selection."""
        import pymupdf as p
        from PyQt6.QtCore import Qt
        from app.pdfedits import identified_annotations
        from app.pdfimages import IMAGE_SOURCE, MAX_IMAGE_PIXELS, image_settings
        self.require_operation([ref], 'content_edit')
        with self._render_page(ref) as page:
            annot = next((a for token, a in identified_annotations(page) if token == identifier), None)
            if annot is None or image_settings(page, annot) is None:
                raise PdfError('要编辑的图片已不存在。')
            source = int(page.parent.xref_get_key(annot.xref, IMAGE_SOURCE)[1].split()[0])
            w = int(page.parent.xref_get_key(source, 'Width')[1])
            h = int(page.parent.xref_get_key(source, 'Height')[1])
            if w <= 0 or h <= 0 or w * h > MAX_IMAGE_PIXELS:
                raise PdfError('图片像素过多，无法编辑。')
            pix = p.Pixmap(page.parent, source)
            mask_kind, mask = page.parent.xref_get_key(source, 'SMask')
            if mask_kind == 'xref':
                pix = p.Pixmap(pix, p.Pixmap(page.parent, int(mask.split()[0])))
            if pix.colorspace and pix.colorspace.n not in (1, 3):
                pix = p.Pixmap(p.csRGB, pix)
            if pix.colorspace and pix.colorspace.n == 1:
                pix = p.Pixmap(p.csRGB, pix)
            fmt = QImage.Format.Format_RGBA8888_Premultiplied if pix.alpha else QImage.Format.Format_RGB888
            image = QImage(pix.samples_mv, pix.width, pix.height, pix.stride, fmt).scaled(
                1024, 1024, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation).copy()
            if background is None or background.width() != width:
                display = _display_without_annotations(page, {annot.xref})
                background = _to_qimage(display.get_pixmap(
                    matrix=self._page_matrix(page, ref.rotation, width), alpha=False))
        return image, background

    def _annotation_backdrop_in_page(self, page, annot, area, scale, extra):
        """Render the page behind an annotation without touching other overlapping items."""
        import pymupdf as p
        from app.pdfedits import iter_annotations
        clipped = area & (page.rect * extra)
        if clipped.is_empty:
            return None, clipped
        # Annotation and widget rectangles use the unrotated source page.
        check_rect = annot.rect | (clipped * ~extra * page.derotation_matrix)
        overlapping = any(a.xref != annot.xref and not (a.rect & check_rect).is_empty
                          for a in iter_annotations(page))
        if not overlapping:
            overlapping = any(check_rect.intersects(widget.rect) for widget in page.widgets())
        if not overlapping and page.first_link:
            overlapping = any(check_rect.intersects(link['from'] * page.derotation_matrix)
                              for link in page.get_links())
        if overlapping:
            return None, clipped
        bg_scale = min(scale, math.sqrt(16_000_000 / (clipped.width * clipped.height)),
                       8190 / max(clipped.width, clipped.height))
        bg_pix = page.get_pixmap(matrix=extra * p.Matrix(bg_scale, bg_scale),
                                 clip=clipped * ~extra, alpha=False, annots=False)
        return (_to_qimage(bg_pix), (bg_pix.x / bg_scale, bg_pix.y / bg_scale), bg_scale), clipped

    def annotation_backdrop(self, ref, identifier, region, scale):
        """Render the clean page backdrop behind an annotation while it is edited in place."""
        import pymupdf as p
        from app.pdfedits import identified_annotations
        from app.workspace import PageEdit
        area = p.Rect(region)
        if area.is_empty or not math.isfinite(scale) or scale <= 0:
            return None
        with self._render_page(ref) as page:
            annot = next((a for token, a in identified_annotations(page)
                          if token == identifier and a.type[0] in (p.PDF_ANNOT_FREE_TEXT, p.PDF_ANNOT_LINE)), None)
            if annot is None:
                return None
            extra = p.Matrix(1, 1).prerotate(ref.rotation)
            rotated = page.rect * extra
            extra *= p.Matrix(1, 0, 0, 1, -rotated.x0, -rotated.y0)
            backdrop, clipped = self._annotation_backdrop_in_page(page, annot, area, scale, extra)
            if clipped.is_empty:
                return None
        if backdrop is None:
            hidden = ref.edited(PageEdit('delete', annotation_id=identifier))
            backdrop = self.render_region(hidden, tuple(clipped), scale, reader=True)
        return backdrop

    def annotation_move_preview(self, ref, identifier, region, scale):
        """Render the backdrop and transparent artwork once for the entire drag."""
        import pymupdf as p
        from app.pdfedits import identified_annotations
        from app.workspace import PageEdit
        area = p.Rect(region)
        scale = min(scale, 4096 / max(area.width, area.height),
                    math.sqrt(4_000_000 / (area.width * area.height)))
        with self._render_page(ref) as page:
            annot = next((a for token, a in identified_annotations(page)
                          if token == identifier and a.type[0] in (p.PDF_ANNOT_FREE_TEXT, p.PDF_ANNOT_LINE)), None)
            if annot is None:
                raise PdfError('要移动的批注已不存在。')
            extra = p.Matrix(1, 1).prerotate(ref.rotation)
            rotated = page.rect * extra
            extra *= p.Matrix(1, 0, 0, 1, -rotated.x0, -rotated.y0)
            pix = annot.get_pixmap(matrix=extra * p.Matrix(scale, scale), alpha=True)
            artwork = QImage(pix.samples_mv, pix.width, pix.height, pix.stride,
                          QImage.Format.Format_RGBA8888_Premultiplied).copy()
            origin = (pix.x / scale, pix.y / scale)
            backdrop, _ = self._annotation_backdrop_in_page(page, annot, area, scale, extra)
        if backdrop is None:
            hidden = ref.edited(PageEdit('delete', annotation_id=identifier))
            backdrop = self.render_region(hidden, region, scale)
        return backdrop, (artwork, origin, scale)

    def remap_annotations(self, mapping):
        # A saved document has new page numbers and PDF coordinate systems.
        # Rebuild its metadata instead of carrying over stale link destinations.
        with self._annotation_lock:
            for before, after in mapping.items():
                markers = self._note_markers.get(before)
                if markers is None:
                    markers = self._annotation_cache.get(before, {}).get('note_rects')
                self._annotation_cache.pop(after, None)
                if markers is not None:
                    self._cache_note_markers(after, markers)

    def render_region(self, ref: PageRef, region: tuple[float, float, float, float], scale: float, *, reader=False):
        """按屏幕像素密度重绘可见区域，坐标为最终旋转后的 PDF 点坐标。"""
        import pymupdf
        if not math.isfinite(scale) or scale <= 0 or not all(math.isfinite(v) for v in region):
            raise PdfError("无效的预览范围")
        with self._render_page(ref) as page:
            rotation = pymupdf.Matrix(1, 1).prerotate(ref.rotation)
            rotated = page.rect * rotation
            rotation *= pymupdf.Matrix(1, 0, 0, 1, -rotated.x0, -rotated.y0)
            area = pymupdf.Rect(region) & (page.rect * rotation)
            if area.is_empty:
                raise PdfError("预览范围不在页面内")
            # 即使非常大的屏幕或异常请求也不生成无界图片。正常屏幕以原生像素绘制。
            scale = min(scale, math.sqrt(16_000_000 / (area.width * area.height)),
                        8190 / max(area.width, area.height))
            matrix = rotation * pymupdf.Matrix(scale, scale)
            display = self._reader_display_for_page(ref, page) if reader else self._display_for_page(ref, page)
            pix = _display_pixmap(display, matrix, reader=reader, clip=area * ~rotation)
        return _to_qimage(pix), (pix.x / scale, pix.y / scale), scale

    def print_source(self, ref, cancel=None):
        """取出送印所需的绘制列表、旋转矩阵和页面尺寸，并判断本页是否只有图片。"""
        import pymupdf
        with self._render_page(ref, cancel) as page:
            rotation = pymupdf.Matrix(1, 1).prerotate(ref.rotation)
            bounds = page.rect * rotation
            rotation *= pymupdf.Matrix(1, 0, 0, 1, -bounds.x0, -bounds.y0)
            images_only = {item[0] for item in page.get_bboxlog()} == {'fill-image'}
            return self._display_for_page(ref, page), rotation, (bounds.width, bounds.height), images_only

    def render_print_bands(self, source, size, region, min_line_width, overlap=0, cancel=None):
        """把页面按 size 像素逐带渲染，产出 (图像, 左, 上, 本带起始行, 结束行)。

        region 为需要的像素范围，空白带跳过。图像上下各多出 overlap 行，供放大插值使用。
        """
        import pymupdf
        display, rotation, page_size, _images_only = source
        scale_x, scale_y = size[0] / page_size[0], size[1] / page_size[1]
        matrix = rotation * pymupdf.Matrix(scale_x, scale_y)
        left, top = max(0, region[0]), max(0, region[1])
        right, bottom = min(math.ceil(size[0]), region[2]), min(math.ceil(size[1]), region[3])
        if right <= left or bottom <= top:
            return
        # 均分行数，不留很窄的末带。GDI 放大过小的图像时会改用另一种插值。
        count = math.ceil((right - left) * (bottom - top) / PRINT_BAND_PIXELS)
        rows = math.ceil((bottom - top) / count)
        try:
            for start in range(top, bottom, rows):
                check_cancel(cancel)
                end = min(start + rows, bottom)
                # 略向内收，避免浮点取整多出一行，使相邻条带重叠。
                clip = pymupdf.Rect(left + .01, max(top, start - overlap) + .01,
                                    right - .01, min(bottom, end + overlap) - .01) * ~matrix
                # 每带只占用一次渲染锁，不长时间挡住阅读窗口。
                with cancellable_lock(self._native_lock, cancel):
                    pix = _print_pixmap(display, matrix, clip, min_line_width, min(scale_x, scale_y))
                    # Pixmap.is_unicolor 逐像素循环，整页要几十秒。直接比较内存。
                    if pix.samples_mv == b'\xff' * len(pix.samples_mv):
                        continue
                    x, y, image = pix.x, pix.y, _to_qimage(pix)
                    del pix
                if image.isNull():
                    raise PdfError("无法渲染页面")
                yield image, x, y, start, end
        finally:
            self.trim_raster_cache()

    def _clear_edit_caches(self):
        with self._native_lock, self._draft_lock:
            self._display_key = self._display_list = None
            self._reader_display_list = None
            self._textpages = OrderedDict()
            if self._draft is not None:
                self._draft.close()
            self._draft = self._draft_key = None
            self._draft_link_targets = {}
            self._draft_transform = None
            self._text_cache = None
            self._text_cache_bytes = 0

    @contextmanager
    def _render_page(self, ref, cancel=None):
        with cancellable_lock(self._native_lock, cancel):
            with self._render_page_locked(ref, cancel) as page:
                yield page

    @contextmanager
    def _render_page_locked(self, ref, cancel=None):
        src = self._source(ref.source_id)
        if not ref.edits:
            with cancellable_lock(src.lock, cancel):
                yield src.preview_page_locked(ref.source_page)
            return
        import pymupdf
        from app.pdfattachments import embedded_pdf_links
        from app.pdfedits import apply_edits
        from app.pdfstructure import _destination, page_pdf_matrix
        key = (ref.source_id, ref.source_page, ref.page_id, ref.revision, ref.edits)
        with cancellable_lock(self._draft_lock, cancel):
            # Only extend the exact private draft. Undo, a different branch or
            # another page must start from the source, even at the same depth.
            if (key != self._draft_key and self._draft_key is not None and key[:3] == self._draft_key[:3]
                    and ref.edits[-1].kind in ('mosaic', 'image', 'image_update', 'image_delete')
                    and ref.edits[:-1] == self._draft_key[4]):
                try:
                    if ref.edits[-1].kind == 'mosaic':
                        # Don't let a downsampled reader image change the next
                        # patch's pixels compared with a fresh export replay.
                        pymupdf.mupdf.pdf_empty_store(pymupdf._as_pdf_document(self._draft))
                    apply_edits(self._draft[0], ref.edits[-1:])
                    self._draft_key = key
                except Exception as exc:
                    # A failed native mutation may have changed part of the page.
                    self._clear_edit_caches()
                    if isinstance(exc, (ValueError, PdfError)):
                        raise
                    raise PdfError(tr('无法应用页面修改：{error}', error=str(exc))) from exc
            elif key != self._draft_key:
                if self._draft is not None:
                    self._draft.close()
                self._draft = self._draft_key = None
                self._draft_link_targets = {}
                self._draft_transform = None
                draft = pymupdf.open()
                try:
                    with cancellable_lock(src.lock, cancel):
                        original_page = src.preview_page_locked(ref.source_page)
                        original = original_page.parent
                        draft.insert_pdf(original, from_page=ref.source_page, to_page=ref.source_page)
                        internal = []
                        for link in original_page.get_links():
                            if link.get('kind') in (pymupdf.LINK_GOTO, pymupdf.LINK_NAMED):
                                try:
                                    target = _destination(original, link)
                                except ValueError:
                                    target = dict(link)
                                internal.append((link, target))
                        source_matrix = page_pdf_matrix(original_page)
                        internal.extend(({'from': rect * source_matrix}, {'embedded_pdf': target})
                                        for rect, target in embedded_pdf_links(original_page))
                        # One-page drafts cannot hold cross-page destinations. Keep
                        # inert rectangles plus their original targets. Use unique URIs:
                        # get_links omits xrefs when some actions cannot be parsed.
                        for xref, kind, _ in draft[0].annot_xrefs():
                            if kind == pymupdf.PDF_ANNOT_LINK and (
                                    draft.xref_get_key(xref, 'Dest')[0] != 'null'
                                    or draft.xref_get_key(xref, 'A/S')[1] in ('/GoTo', '/Named', '/GoToE')):
                                draft[0].delete_link({'xref': xref})
                        targets = {}
                        nonce = uuid4().hex
                        for number, (link, target) in enumerate(internal):
                            uri = f'about:blank#zhixupdf-{nonce}-{number}'
                            draft[0].insert_link(dict(kind=pymupdf.LINK_URI, uri=uri,
                                **{'from': pymupdf.Rect(link['from']) * original_page.derotation_matrix}))
                            targets[uri] = target
                    transforms = []
                    apply_edits(draft[0], ref.edits, transforms=transforms)
                    transform = pymupdf.Matrix(1, 1)
                    for matrix in transforms:
                        transform *= matrix
                    self._draft, self._draft_key = draft, key
                    self._draft_link_targets, self._draft_transform = targets, transform
                except Exception as exc:
                    draft.close()
                    if isinstance(exc, (ValueError, PdfError)):
                        raise
                    raise PdfError(tr('无法应用页面修改：{error}', error=str(exc))) from exc
            yield self._draft[0]

    def cached_text_snapshot(self, ref, *, include_tables=True, infer_aligned_tables=False):
        """GUI-safe lookup: never wait for native rendering or parse a page."""
        if ref is None or self._text_cache is None:
            return None
        if not self._native_lock.acquire(blocking=False):
            return None
        try:
            if include_tables:
                candidates = (((ref.render_key, True, True),)
                              if infer_aligned_tables
                              else ((ref.render_key, True, False), (ref.render_key, True, True)))
            else:
                candidates = ((ref.render_key, False, False),
                              (ref.render_key, True, False),
                              (ref.render_key, True, True))
            for key in candidates:
                hit = self._text_cache.get(key)
                if hit is not None:
                    self._text_cache.move_to_end(key)
                    return hit[0]
            return None
        finally:
            self._native_lock.release()

    def text_snapshot(self, ref, *, include_tables=True, infer_aligned_tables=False):
        from collections import OrderedDict
        import pymupdf
        import sys
        with self._native_lock, self._draft_lock:
            if self._text_cache is None:
                self._text_cache = OrderedDict()
            aligned = bool(include_tables and infer_aligned_tables)
            key = (ref.render_key, include_tables, aligned)
            hit = self._text_cache.get(key)
            if hit is not None:
                self._text_cache.move_to_end(key)
                return hit[0]
            with self._render_page(ref) as page:
                from app.pdfedits import annotation_summary
                flags = pymupdf.TEXTFLAGS_RAWDICT & ~pymupdf.TEXT_PRESERVE_IMAGES
                if not include_tables:
                    flags |= pymupdf.TEXT_COLLECT_VECTORS
                raw = self._textpage_for_page(ref, page, flags).extractRAWDICT()
                if not include_tables:
                    # Keep just the thin horizontal rules for drag selection.
                    # Other consumers expect text blocks only, even on drawings.
                    raw['selection_rules'] = [b['bbox'] for b in raw['blocks']
                                              if b['type'] == 3 and b.get('isrect')
                                              and b['bbox'][3] - b['bbox'][1] <= 3]
                    raw['blocks'] = [b for b in raw['blocks'] if b['type'] != 3]
                snapshot = dict(raw=raw, annotations=annotation_summary(page))
                if include_tables:
                    from app.documentlayout import page_layout, table_has_column_gutters
                    layout, _ = (page_layout(page, infer_aligned_tables=True)
                                 if aligned else page_layout(page))
                    snapshot['aligned_tables_checked'] = aligned
                    # Text alignment alone can draw column cuts through prose. Only
                    # expose inferred cells to selection/translation if the source
                    # actually has repeated whitespace between their columns.
                    snapshot['tables'] = [item['table'] for item in layout if item['kind'] == 'table'
                                          and (item['table'].detection_strategy != 'text'
                                               or table_has_column_gutters(snapshot['raw'], item['table']))]
                extra = pymupdf.Matrix(1, 1).prerotate(ref.rotation)
                rotated = page.rect * extra
                extra *= pymupdf.Matrix(1, 0, 0, 1, -rotated.x0, -rotated.y0)
                snapshot["matrix"] = tuple(page.rotation_matrix * extra)
            seen = set()
            def size(value):
                identity = id(value)
                if identity in seen:
                    return 0
                seen.add(identity)
                total = sys.getsizeof(value)
                if isinstance(value, dict):
                    total += sum(size(k) + size(v) for k, v in value.items())
                elif isinstance(value, (tuple, list)):
                    total += sum(size(v) for v in value)
                return total
            cost = size(snapshot)
            if cost <= 8 * 1024 * 1024:
                self._text_cache[key] = snapshot, cost
                self._text_cache_bytes += cost
                while self._text_cache_bytes > 8 * 1024 * 1024:
                    _, (_, removed) = self._text_cache.popitem(last=False)
                    self._text_cache_bytes -= removed
            return snapshot

    def search_page(self, ref, query):
        """Search displayed PDF points, including unsaved text corrections."""
        import pymupdf
        if not query.strip():
            return [], False
        with self._render_page(ref) as page:
            text = self._textpage_for_page(ref, page, pymupdf.TEXT_DEHYPHENATE |
                pymupdf.TEXT_PRESERVE_WHITESPACE | pymupdf.TEXT_PRESERVE_LIGATURES |
                pymupdf.TEXT_MEDIABOX_CLIP)
            extra = pymupdf.Matrix(1, 1).prerotate(ref.rotation)
            rotated = page.rect * extra
            extra *= pymupdf.Matrix(1, 0, 0, 1, -rotated.x0, -rotated.y0)
            matrix = page.rotation_matrix * extra
            matches = []
            for quad in text.search(query, quads=True):
                points = [point * matrix for point in (quad.ul, quad.ur, quad.lr, quad.ll)]
                matches.append(tuple((point.x, point.y) for point in points))
            return matches, bool(text.extractText().strip())

    def check_replacement_source(self, ref, rectangle, raw):
        from app.pdfedits import replacement_source
        self.require_operation([ref], 'content_edit')
        with self._render_page(ref) as page:
            replacement_source(page, rectangle, raw)

    def prepare_replacement(self, ref, rectangle, text, *, style=None):
        from app.pdfedits import prepare_replacement
        self.require_operation([ref], "content_edit")
        with self._render_page(ref) as page:
            return prepare_replacement(page, rectangle, text, style=style)

    def number_preview(self, pages, index, options, width):
        import pymupdf
        from app.pagenumbers import stamp_number
        options.validate(len(pages))
        ref = pages[index]
        draft = pymupdf.open()
        try:
            with self._render_page(ref) as original:
                draft.insert_pdf(original.parent, from_page=original.number, to_page=original.number)
                draft[0].set_rotation((original.rotation + ref.rotation) % 360)
            page = draft[0]
            if index >= options.skip and options.mode == "visible":
                stamp_number(page, options.text(options.start + index - options.skip, len(pages) - options.skip), options, index)
            zoom = width / page.rect.width
            return _to_qimage(page.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom), alpha=False))
        finally:
            draft.close()

    def outline_entries(self, pages, *, group_sources=None):
        from pathlib import Path
        from app.workspace import OutlineEntry
        from app.pdfstructure import _destination
        import pymupdf
        by_source = {}
        for page in pages:
            by_source.setdefault(page.source_id, {}).setdefault(page.source_page, page.page_id)
        merged = len(by_source) > 1 if group_sources is None else group_sources
        entries = []
        for sid, targets in by_source.items():
            source = self._source(sid)
            if merged:
                entries.append(OutlineEntry(1, Path(source.path).stem, next(iter(targets.values()))))
            with source.lock:
                doc = source.doc_locked()
                for level, title, target, destination in doc.get_toc(False):
                    try:
                        destination = _destination(doc, destination)
                    except ValueError:
                        destination = dict(destination, kind=pymupdf.LINK_NONE)
                    destination.pop("xref", None)
                    destination.pop("id", None)
                    if "to" in destination:
                        destination["to"] = tuple(destination["to"])
                    entries.append(OutlineEntry(level + int(merged), title,
                        targets.get(destination.get("page", target - 1)), tuple(destination.items())))
        return tuple(entries)

    def write_operation(self, pages, options):
        if options.operation != "modify" or options.outline is not None or options.page_numbers is not None:
            return options.operation
        if pages and any(page.edits for page in pages) and not any(e.operation == 'content_edit' for page in pages for e in page.edits):
            sid = pages[0].source_id
            if all(page.source_id == sid and page.source_page == i and page.rotation == 0 for i, page in enumerate(pages)) and len(pages) == len(self._source(sid).sizes):
                return "annotate"
        return options.operation

    def unchanged_pdf_source(self, pages):
        """Return an immutable plain PDF snapshot only for an unmodified, complete page sequence."""
        if not pages:
            return None
        sid = pages[0].source_id
        source = self._source(sid)
        if (source.path.lower().endswith('.pdf') and source.safety.signature == 'none'
                and not source.safety.encrypted and not source.requires_copy
                and not source.needs_encryption_choice and not source.lost_structures
                and len(source.sizes) == len(pages)
                and all(p.source_id == sid and p.source_page == i and not p.edits and not p.rotation
                        for i, p in enumerate(pages))):
            return source
        return None

    def export_compression(self, preview: WriteResult, dest: str, *, limit=0, cancel=None):
        """Copy the validated preview bytes, including its original protection and structure."""
        dest = os.path.abspath(dest)
        self.require_operation(preview.pages, 'copy')
        if self.is_source_destination(dest):
            raise PdfError(tr('此操作只能另存副本，不能覆盖来源文件。'))
        source = self._source(preview.pages[0].source_id)
        with cancellable_lock(source.lock, cancel):
            data = source.data
            if source.closed or not data or source.path != preview.path:
                raise PdfError(tr('请重新生成压缩预览。'))
        if limit and len(data) >= limit:
            raise PdfError(tr('压缩结果仍超过大小限制，未导出文件。'))
        with cancellable_lock(self._native_lock, cancel):
            expected = self._check_destination(dest)
        fd, tmp = output_mkstemp(os.path.dirname(dest), prefix='.pdfasm-', suffix='.pdf', cancel=cancel)
        try:
            with os.fdopen(fd, 'wb') as stream:
                view = memoryview(data)
                for offset in range(0, len(view), 4 * 1024 * 1024):
                    check_cancel(cancel)
                    stream.write(view[offset:offset + 4 * 1024 * 1024])
            output_stamp = _file_stamp(tmp)
            if output_stamp[2] != len(data):
                raise PdfError(tr('请重新生成压缩预览。'))
            commit_file(tmp, dest, expected, cancel=cancel)
            tmp = None
            self._written_stamps[_path_key(dest)] = output_stamp
        finally:
            if tmp and os.path.exists(tmp):
                os.unlink(tmp)

    def write(self, pages: list[PageRef], dest: str, *, progress_callback=None,
              options: WriteOptions | None = None, register_result: bool = False, cancel=None,
              _prepare_only=False, _staging_dir=None, _split_output=False) -> WriteResult | dict:
        def attempt(recovery_signature=None):
            return self._write_once(pages, dest, progress_callback=progress_callback, options=options,
                                    register_result=register_result, cancel=cancel, _prepare_only=_prepare_only,
                                    _staging_dir=_staging_dir, _split_output=_split_output,
                                    recovery_signature=recovery_signature)

        try:
            return attempt()
        except _RepairDuringSave as exc:
            expected = exc.expected
        check_cancel(cancel)
        if progress_callback:
            progress_callback(0, 0, "正在检查原始 PDF 索引并恢复本次编辑")
        return attempt(expected)

    def _write_once(self, pages, dest, *, progress_callback, options, register_result, cancel,
                    _prepare_only, _staging_dir, _split_output, recovery_signature):
        if not pages:
            raise PdfError("没有可保存的页面")
        import pymupdf
        from app.pdfstructure import document_signature, document_signature_difference, inspect_safety, signature_state
        dest = os.path.abspath(dest)
        options = options or WriteOptions()
        check_cancel(cancel)
        if options.encryption:
            options.encryption.validate()
        self.require_operation(pages, self.write_operation(pages, options))
        signature_copy = self.has_signed_pages(pages)
        for ref in pages:
            for edit in ref.edits:
                self.require_operation([ref], edit.operation)
        if options.outline is not None:
            # The merge outline is generated for the new document; it does not edit the signed source.
            outline_sources = [ref for ref in pages if self._source(ref.source_id).safety.signature != 'present'] if (
                signature_copy and options.operation == 'merge') else pages
            self.require_operation(outline_sources, "outline")
        if options.page_numbers is not None:
            self.require_operation(pages, "content_edit" if options.page_numbers.mode == "visible" else "outline")
        if cancel:
            original_progress = progress_callback
            def guarded_progress(current, total, message):
                check_cancel(cancel)
                if original_progress:
                    original_progress(current, total, message)
            progress_callback = guarded_progress
        sources = {sid: self._source(sid) for sid in dict.fromkeys(p.source_id for p in pages)}
        for source in sources.values():
            if source.safety.signature not in ('none', 'present'):
                raise PdfError(source.safety.read_only_reason)
        self.require_signature_copy_target(dest, signed_pages=signature_copy, operation=options.operation)
        if any(source.requires_copy for source in sources.values()) and self.is_source_destination(dest):
            raise PdfError('图片导入或扫描件增强后请另存副本，不能覆盖来源文件。')
        if (any(edit.kind in ('page_geometry', 'seam_stamp', 'seam_remove', 'color_cleanup') for ref in pages for edit in ref.edits)
                and self.is_source_destination(dest)):
            raise PdfError('页面工具处理后请另存副本，不能覆盖来源文件。')
        for ref in pages:
            if not 0 <= ref.source_page < len(sources[ref.source_id].sizes) or ref.rotation % 90:
                raise PdfError("页面引用或旋转角度无效，已停止写入。")
        target_stamp = self._check_destination(dest)
        if recovery_signature is not None and (target_stamp is not None or self.is_source_destination(dest)):
            raise PdfError("PDF 的内部索引有错误，恢复副本需要尚未使用的新文件名。")
        if (options.encryption or options.compression or options.page_numbers) and self.is_source_destination(dest):
            raise PdfError("此操作只能另存副本，不能覆盖来源文件。")
        if options.allow_structure_loss and self.is_source_destination(dest):
            raise PdfError("特殊结构只能另存副本，不能覆盖已打开的来源文件。")
        if (not options.preserve_encryption
                and any(s.safety.encrypted or s.needs_encryption_choice for s in sources.values())
                and self.is_source_destination(dest)):
            raise PdfError("未加密输出只能另存副本，不能覆盖加密原件。")
        folder = os.path.dirname(dest) or "."
        out = None
        tmp = None
        candidate = None
        result_sid = None
        try:
            # Reject an unwritable folder before assembly. The staging directory
            # is already on a writable volume; the parent checked the real destination.
            require_writable_directory(_staging_dir or folder, cancel=cancel)
            with ExitStack() as locks:
                for source in sources.values():
                    locks.enter_context(cancellable_lock(source.lock, cancel))
                    source.doc_locked()
                out, password, keep_encryption, warnings = self._assemble(
                    pages, sources, options, progress_callback, recover=recovery_signature is not None, cancel=cancel)
            check_cancel(cancel)
            if signature_copy:
                from app.pdfsecurity import freeze_signatures
                freeze_signatures(out, progress_callback, cancel)
            if options.compression in (*COMPRESSION_PRESETS, "custom"):
                dpi, quality = COMPRESSION_PRESETS.get(options.compression,
                    (options.compression_dpi, options.compression_quality))
                if not 72 <= dpi <= 600 or not 40 <= quality <= 100:
                    raise PdfError("图片分辨率须为 72～600 DPI，图片质量须为 40～100。")
                if progress_callback:
                    progress_callback(0, 0, f"正在优化图片 · {dpi} DPI / 质量 {quality}")
                from app.pdfcompress import optimize_images
                if options.compression_grayscale:
                    out.recolor(1)
                optimize_images(out, dpi=dpi, quality=quality, preserve_lossless=options.compression == 'high',
                                lossless_checked=options.compression_lossless_checked,
                                progress=progress_callback, cancel=cancel)
            elif options.compression == 'quality':
                from app.pdfcompress import optimize_images
                optimize_images(out, progress=progress_callback, cancel=cancel)
            elif options.compression == 'target':
                # The dialog supplies its already optimized, lossless snapshot.
                if options.compression_target_bytes <= 0:
                    raise PdfError("请输入有效的文件大小。")
            elif options.compression:
                raise PdfError("未知压缩档位")
            check_cancel(cancel)
            subset = False
            geometry_snapshot = None
            geometry_matrices = {}
            if any(edit.kind == 'page_geometry' for ref in pages for edit in ref.edits):
                from app.pdfstructure import capture_navigation
                geometry_snapshot = capture_navigation(out, range(len(pages)),
                    allow_structure_loss=options.allow_structure_loss, warnings=warnings)
            if any(ref.edits for ref in pages):
                from app.pdfedits import apply_edits
                for index, ref in enumerate(pages):
                    check_cancel(cancel)
                    if ref.edits:
                        transforms = []
                        subset |= apply_edits(out[index], ref.edits, transforms=transforms)
                        if transforms:
                            matrix = pymupdf.Matrix(1, 1)
                            for transform in transforms:
                                matrix *= transform
                            geometry_matrices[index] = matrix
            if geometry_snapshot is not None:
                from app.pagegeometry import restore_geometry_navigation
                restore_geometry_navigation(out, geometry_snapshot, geometry_matrices)
            if options.outline is not None:
                from app.pdfedits import apply_outline
                apply_outline(out, pages, options.outline, warnings, transforms=geometry_matrices)
            if options.page_numbers is not None:
                from app.pagenumbers import apply_page_numbers
                subset |= apply_page_numbers(out, options.page_numbers, progress_callback, cancel)
            if subset or (options.compression and not out.is_form_pdf and not out.has_annots()):
                out.subset_fonts()
            annotation_pages = range(len(pages))
            expected = document_signature(out, annotation_pages=annotation_pages)
            if recovery_signature is not None:
                difference = document_signature_difference(recovery_signature, expected)
                if difference:
                    raise _recovery_error(f"重建索引后，{difference}")
            fd, tmp = output_mkstemp(_staging_dir or folder, prefix=".pdfasm-", suffix=".pdf", cancel=cancel)
            os.close(fd)
            if progress_callback:
                progress_callback(0, 0, f"正在压缩并写入 · {os.path.basename(dest)}")
            encryption_args = dict(encryption=pymupdf.PDF_ENCRYPT_KEEP if keep_encryption else pymupdf.PDF_ENCRYPT_NONE)
            if options.encryption:
                setting = options.encryption
                password = setting.user_password
                encryption_args = dict(encryption=setting.algorithm,
                                       user_pw=password, owner_pw=setting.owner_password or password,
                                       permissions=setting.permissions)
            # A random replacement trailer ID can grow a repeated lossless
            # export by several bytes even when every page is unchanged.
            keep_id = (options.compression == 'quality' and options.encryption is None
                       and options.outline is None and options.page_numbers is None
                       and recovery_signature is None and self.unchanged_pdf_source(pages) is not None)
            light_split_save = (
                _split_output and len(sources) == 1 and recovery_signature is None
                and not (signature_copy or out.is_repaired or out.is_form_pdf or options.compression
                         or options.encryption or options.allow_structure_loss)
                and not any(source.safety.encrypted or source.safety.special_structures or source.requires_copy
                            or source.needs_encryption_choice or source.lost_structures for source in sources.values())
            )
            # Collect unreferenced objects and compact the index without comparing large streams for deduplication.
            try:
                out.save(tmp, garbage=2 if light_split_save else 4, deflate=True,
                         deflate_images=bool(options.compression),
                         deflate_fonts=bool(options.compression), use_objstms=int(bool(options.compression)),
                         no_new_id=keep_id, raise_on_repair=True, **encryption_args)
            except Exception as exc:
                if str(exc) != "Document save did a repair" or not out.is_repaired:
                    raise
                if recovery_signature is not None:
                    raise _recovery_error("写入恢复副本时，PDF 引擎仍需重建索引。") from exc
                if target_stamp is not None or self.is_source_destination(dest):
                    raise PdfError("PDF 的内部索引有错误。请另存为新文件名，程序会尝试修复并核对本次编辑。") from exc
                raise _RepairDuringSave(expected) from exc
            out.close()
            out = None
            if options.compression == 'target':
                from app.pdfcompress import fit_to_size
                fit_to_size(tmp, password, options.compression_target_bytes, progress_callback, cancel)
                if not (_prepare_only or register_result) and os.path.getsize(tmp) >= options.compression_target_bytes:
                    raise PdfError("压缩结果仍超过大小限制，未导出文件。")
            if progress_callback:
                progress_callback(0, 0, "正在重新打开并核对待保存文件")
            split_commit_only = _prepare_only and light_split_save
            if split_commit_only:
                check = pymupdf.open(tmp)
            else:
                with open(tmp, "rb") as fh:
                    data = fh.read()
                check = pymupdf.open(stream=data, filetype="pdf")
            try:
                authentication = 0
                if check.xref_get_key(-1, "Encrypt")[0] != "null":
                    authentication = check.authenticate(password or "")
                    if authentication <= 0:
                        raise PdfError("待保存文件的加密校验失败，原文件未改动。")
                if recovery_signature is not None:
                    protection = next(iter(sources.values())).safety
                    keep_permissions = keep_encryption and protection.encrypted and not options.encryption
                    if (options.encryption or keep_permissions) and not authentication:
                        raise _recovery_error("副本缺少应保留的密码保护。")
                    if keep_permissions and check.permissions != protection.permissions:
                        raise _recovery_error("副本的文档权限发生变化。")
                    try:
                        check.repair()  # Also check objects that reopening alone would not load.
                    except Exception as exc:
                        raise _recovery_error("重新打开副本后，无法完成内部索引检查。") from exc
                actual = document_signature(check, annotation_pages=annotation_pages)
                difference = document_signature_difference(expected, actual)
                if check.is_repaired and not difference:
                    difference = "文件的内部索引仍需修复。"
                if difference:
                    if recovery_signature is not None:
                        raise _recovery_error(f"核对副本时发现{difference}")
                    raise PdfError(f"核对待保存文件时发现{difference}已停止保存，原文件未改动。")
                if signature_copy and signature_state(check) != "none":
                    raise PdfError("签名验证结构未完整移除，已停止输出。")
                if recovery_signature is not None:
                    warnings.append("源 PDF 的内部索引有错误。副本已重建索引，并核对了页面、批注和书签。")
                if split_commit_only:
                    inspect_safety(check, authentication)
                else:
                    candidate = _Source(dest, check, data, password, authentication, _file_stamp(tmp))
                    check = None
            finally:
                if check is not None:
                    check.close()
            # 保存过程中其他软件改写目标，或者出现新的同名文件时，不覆盖它。
            current_stamp = _file_stamp(dest) if os.path.exists(dest) else None
            if current_stamp != target_stamp:
                raise PdfError("保存过程中目标文件已改变，原文件未覆盖，请另存新文件。")
            if _prepare_only:
                prepared = dict(temp=tmp, expected=target_stamp, warnings=warnings)
                if candidate is not None:
                    from dataclasses import asdict
                    prepared.update(password=password, safety=asdict(candidate.safety),
                        geometry_limitations=candidate.geometry_limitations,
                        sizes=[tuple(rect) for rect in candidate.sizes], rotations=candidate.rotations,
                        label_rules=candidate.label_rules, label_starts=candidate.label_starts)
                tmp = None
                return prepared
            result_pages = ()
            if register_result:
                self._n += 1
                result_sid = str(self._n)
                result_pages = tuple(PageRef(result_sid, dest, i, 0, page_id=old.page_id) for i, old in enumerate(pages))
                self._sources[result_sid] = candidate
            result = WriteResult(dest, result_pages, tuple(warnings))
            commit_file(tmp, dest, target_stamp, cancel=cancel)
            tmp = None
            self._written_stamps[_path_key(dest)] = candidate.disk_stamp
            if register_result:
                candidate = None
                result_sid = None
            return result
        except (PdfError, OperationCancelled):
            raise
        except OutputPermissionError as exc:
            if _prepare_only:
                raise
            raise PdfError(str(exc)) from exc
        except Exception as exc:
            raise PdfError(str(exc)) from exc
        finally:
            if result_sid is not None:
                self._sources.pop(result_sid, None)
            if candidate is not None:
                candidate.close()
            if out is not None:
                out.close()
            if tmp and os.path.exists(tmp):
                try:
                    os.remove(tmp)
                except OSError:
                    pass

    def write_groups(self, pages: list[PageRef], groups: list[list[int]], dests: list[str], *,
                     progress_callback=None, options: WriteOptions | None = None, cancel=None,
                     _writer=None) -> tuple[WriteResult, ...]:
        from app.pdfstructure import capture_navigation
        if len(groups) != len(dests):
            raise PdfError("拆分范围与输出文件数量不一致")
        if len({_path_key(dest) for dest in dests}) != len(dests):
            raise PdfError("拆分的输出文件名重复，请分别命名。")
        if any(not group or any(i < 0 or i >= len(pages) for i in group) for group in groups):
            raise PdfError("拆分范围包含无效页码")
        results = []
        options = options or WriteOptions()
        # 所有输出先检查保护边界与需要确认的内容，再开始落盘，避免确认时重跑已完成输出。
        for dest, group in zip(dests, groups):
            check_cancel(cancel)
            subset = [pages[i] for i in group]
            self.require_operation(subset, options.operation)
            self._check_destination(dest)
            sources = {sid: self._source(sid) for sid in dict.fromkeys(p.source_id for p in subset)}
            self._output_layout(subset, sources, options)
        # 只读取一次所需导航信息，预先发现需要确认的链接；不重复组装整批页面。
        all_pages = [pages[i] for group in groups for i in group]
        for sid in dict.fromkeys(page.source_id for page in all_pages):
            source = self._source(sid)
            numbers = {page.source_page for page in all_pages if page.source_id == sid}
            try:
                with cancellable_lock(source.lock, cancel):
                    capture_navigation(source.doc_locked(), numbers,
                                       allow_structure_loss=options.allow_structure_loss)
            except ValueError as exc:
                raise WriteNeedsConfirmation(f"{exc}\n请明确确认后另存副本，原件不会覆盖。", "structure") from exc
        for index, (dest, group) in enumerate(zip(dests, groups)):
            subset = [pages[i] for i in group]
            def report(current, total, message):
                if progress_callback:
                    progress_callback(index, len(dests), f"文件 {index + 1} / {len(dests)} · {message}")
            try:
                result = (_writer or self.write)(subset, dest, progress_callback=report, options=options, cancel=cancel)
            except OperationCancelled as exc:
                raise OperationCancelled(f"已取消，已完整写出 {len(results)} 个文件。") from exc
            except WriteNeedsConfirmation:
                raise
            except PdfError as exc:
                raise PdfError(f"已完整写出 {len(results)} 个文件。\n未完成：{os.path.basename(dest)}\n{exc}") from exc
            results.append(result)
            if progress_callback:
                progress_callback(index + 1, len(dests), f"已写出 · {os.path.basename(dest)}")
        return tuple(results)

    def commit_pdf_replacement(self, staged, dest, expected, page_count, *, cancel=None):
        """Load and validate the new pages before replacing the file backing an open tab."""
        key = _path_key(dest)
        with cancellable_lock(self._native_lock, cancel):
            pages = self._load(staged, cancel=cancel)
            sid = pages[0].source_id
            source = self._source(sid)
            try:
                if len(pages) != page_count or source.doc.is_repaired:
                    raise PdfError("待保存文件校验失败，原文件未改动。")
                pages = [replace(page, source_path=dest) for page in pages]
                commit_file(staged, dest, expected, cancel=cancel)
            except Exception:
                self._sources.pop(sid).close()
                raise
            source.path = dest
            self._written_stamps[key] = source.disk_stamp
            return pages


def is_encrypted_file(path: str) -> bool:
    if not path or not os.path.exists(path):
        return False
    import pymupdf
    try:
        doc = pymupdf.open(path)
    except Exception:
        return False
    try:
        return bool(doc.is_encrypted)
    finally:
        doc.close()


def apply_output_conflicts(
    groups: list[list[int]], dests: list[str], mode: str
) -> tuple[list[list[int]], list[str]] | None:
    if mode == "cancel":
        return None
    if mode == "overwrite":
        return groups, dests
    kept_g: list[list[int]] = []
    kept_d: list[str] = []
    for group, dest in zip(groups, dests):
        if not os.path.exists(dest):
            kept_g.append(group)
            kept_d.append(dest)
    if not kept_d:
        return None
    return kept_g, kept_d
