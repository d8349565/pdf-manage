"""Independent document processing with checked, non-overwriting output."""
import hashlib
import math
import os
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from contextlib import ExitStack
from pathlib import Path

import pymupdf as p

from app.i18n import tr
from app.ocr.contracts import OCROptions, OCRJobResult, OCRError
from app.ocr.engine import OCREngine, acquire_engine, write_raw_image
from app.ocr.line_review import review_wide_lines
from app.ocr.model_manager import validate_runtime
from app.ocr.page_detector import has_effective_text
from app.ocr.pdf_export import add_text_layer
from app.ocr.recheck import recheck_small_text
from app.ocr.rule_fields import respect_column_rules
from app.ocr.spacing import refine_spacing, tighten_numeric_fields
from app.ocr.tiles import merge_tiles, tile_lines, tile_plan
from app.output import OperationCancelled, check_cancel, commit_file, output_mkstemp, stamp
from app.pdfstructure import document_signature, inspect_safety, signature_state
from app.storage import StorageError, TemporaryWorkspace

DPI = 200
MIN_WHOLE_PAGE_DPI = 160
MAX_PIXELS = 40_000_000


def _render_dpi(rect, requested):
    """Use the highest safe whole DPI for this page, before allocating a pixmap."""
    area = rect.get_area()
    if rect.is_infinite or not math.isfinite(area) or area <= 0:
        raise OCRError('页面尺寸无效，无法识别。')
    limit = min(requested, math.ceil(72 * math.sqrt(MAX_PIXELS / area)))
    for dpi in range(limit, 0, -1):
        # MuPDF rounds the two raster edges separately, even at the pixel limit.
        scale = dpi / 72
        bounds = (rect * p.Matrix(scale, scale)).irect
        if 0 < bounds.width * bounds.height <= MAX_PIXELS:
            return dpi
    raise OCRError('页面尺寸过大，请缩小页面后再识别。')


def _appearance_digest(page):
    pix = page.get_pixmap(dpi=_render_dpi(page.rect, 72))
    return hashlib.sha256(pix.samples_mv).digest()


def retry_sparse_lines(engine, image_path, lines, page_index, cancel=None):
    """Re-read abnormally sparse OCR output from its pixels, never a known answer."""
    from PIL import Image
    output=list(lines); attempts=0
    with Image.open(image_path) as image:
        for index,line in enumerate(lines):
            compact=''.join(line.text.split())
            x0,y0,x1,y1=line.bbox
            sparse=(len(compact)*2<len(line.text) or
                    (line.confidence<.9 and len(compact)*max(1,y1-y0)*2<x1-x0))
            if not compact or not sparse or attempts>=3:
                continue
            check_cancel(cancel); attempts+=1
            padding=max(10,(y1-y0)*.3)
            bounds=(max(0,int(x0-padding)),max(0,int(y0-padding)),min(image.width,int(x1+padding)),min(image.height,int(y1+padding)))
            retry=Path(image_path).with_name('line-retry.png')
            image.crop(bounds).save(retry)
            candidates=engine.recognize(retry,page_index,word_boxes=False)
            area=p.Rect(line.bbox)
            for candidate in candidates:
                box=p.Rect(candidate.bbox)+p.Rect(bounds[0],bounds[1],bounds[0],bounds[1])
                if (candidate.confidence<line.confidence+.05 or len(''.join(candidate.text.split()))<=len(compact)
                        or (box&area).get_area()<area.get_area()*.65):
                    continue
                polygon=tuple(v+bounds[i%2] for i,v in enumerate(candidate.polygon))
                output[index]=replace(candidate,bbox=tuple(box),polygon=polygon)
                break
    return output


def _can_parallelize():
    # Each offline worker uses four CPU threads and its own model buffers.
    if os.name != 'nt' or (os.cpu_count() or 1) < 8:
        return False
    import ctypes

    class MemoryStatus(ctypes.Structure):
        _fields_ = [('length', ctypes.c_uint32), ('load', ctypes.c_uint32),
                    ('total', ctypes.c_uint64), ('available', ctypes.c_uint64),
                    ('remaining', ctypes.c_uint64 * 5)]

    status = MemoryStatus()
    status.length = ctypes.sizeof(status)
    return bool(ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status))
                and status.available >= 4 * 1024**3)


def _save_render(pix, path, use_raw):
    if use_raw:
        write_raw_image(path, pix.width, pix.height, 3, pix.samples_mv)
    else:
        pix.save(path)


def _worker_healthy(worker, *, allow_busy=False):
    if worker is None:
        return False
    process = getattr(worker, 'process', None)
    if process is not None and process.poll() is not None:
        return False
    # OCREngine clears `reusable` while an IPC request is in flight and restores
    # it once the response is consumed; only an idle worker must report reusable=True.
    if not allow_busy and hasattr(worker, 'reusable') and not worker.reusable:
        return False
    return True


def _recognize_page(page, engine, image, preserve_lines, progress, cancel, get_helper):
    index = page.number
    dpi = _render_dpi(page.rect, DPI)
    use_raw = getattr(engine, 'supports_raw', False) and not preserve_lines
    primary_path = image.with_suffix('.zxraw') if use_raw else image

    def render(path, dpi, clip=None, *, raw=False):
        check_cancel(cancel)
        pix = page.get_pixmap(dpi=dpi, clip=clip, colorspace=p.csRGB, alpha=False, annots=False)
        _save_render(pix, path, raw)
        return pix

    def read(reader, path):
        check_cancel(cancel)
        if preserve_lines:
            return reader.recognize(path, index, word_boxes=False)
        return reader.recognize(path, index)

    writing = f'正在写入第 {index + 1} 页文字层'
    if dpi >= MIN_WHOLE_PAGE_DPI:
        pix = render(primary_path, dpi, raw=use_raw)
        origin = p.IRect(pix.irect).tl
        progress(f'正在识别第 {index + 1} 页文字')
        lines = read(engine, primary_path)
        lines = list(refine_spacing(pix, lines, cancel))
        if preserve_lines:
            lines = respect_column_rules(
                pix, lines, lambda: engine.recognize(primary_path, index, word_boxes=True), cancel)
            lines = tighten_numeric_fields(pix, lines, cancel)
        del pix
        if preserve_lines:
            lines = retry_sparse_lines(engine, primary_path, lines, index, cancel)
            lines = review_wide_lines(engine, primary_path, lines, cancel)
        lines = recheck_small_text(page, lines, dpi, engine, image, cancel)
        progress(writing)
        return lines, origin, dpi

    dpi, bounds, clips, overlap = tile_plan(page.rect, DPI, MAX_PIXELS)
    candidates = []
    readers = [(engine, primary_path, use_raw)]
    if len(clips) >= 6 and _can_parallelize():
        helper = get_helper()
        if helper is not None:
            helper_raw = getattr(helper, 'supports_raw', False) and not preserve_lines
            readers.append((helper, image.with_name('page-2.zxraw' if helper_raw else 'page-2.png'), helper_raw))

    def stage(number):
        message = tr('第 {p0} 页', p0=index + 1) + ' · ' + tr('识别段 {p0}', p0=f'{number}/{len(clips)}')
        progress(message, number - 1, len(clips))

    stage(1)
    pending = deque()

    def collect(number):
        reader, path, pix, task = pending.popleft()
        lines = task.result()
        check_cancel(cancel)
        if preserve_lines:
            lines = retry_sparse_lines(reader, path, lines, index, cancel)
            lines = review_wide_lines(reader, path, lines, cancel)
        lines = list(refine_spacing(pix, lines, cancel))
        if preserve_lines:
            lines = respect_column_rules(
                pix, lines, lambda: reader.recognize(path, index, word_boxes=True), cancel)
            lines = tighten_numeric_fields(pix, lines, cancel)
        candidates.extend(tile_lines(lines, p.IRect(pix.irect), bounds, overlap))
        if number < len(clips):
            stage(number + 1)

    # Only IPC runs on threads. Render, retry and merge in page order on the
    # owning thread. Each worker has one file and at most one pending request.
    with ThreadPoolExecutor(max_workers=len(readers)) as pool:
        for i, clip in enumerate(clips):
            if len(pending) == len(readers):
                collect(i - len(pending) + 1)
            reader, path, is_raw = readers[i % len(readers)]
            pix = render(path, dpi, clip, raw=is_raw)
            pending.append((reader, path, pix, pool.submit(read, reader, path)))
            del pix
        while pending:
            collect(len(clips) - len(pending) + 1)
    check_cancel(cancel)
    lines = recheck_small_text(page, merge_tiles(candidates), dpi, engine, image, cancel)
    progress(writing, len(clips), len(clips))
    return lines, p.Point(), dpi


def _verify_search_layer(page, written, cancel):
    # Match Page.search_for's defaults, including ligatures and hyphenation.
    flags = (p.TEXT_DEHYPHENATE | p.TEXT_PRESERVE_WHITESPACE |
             p.TEXT_PRESERVE_LIGATURES | p.TEXT_MEDIABOX_CLIP)
    textpage = page.get_textpage(flags=flags)
    searches = {}
    for text, box in written:
        check_cancel(cancel)
        if text not in searches:
            searches[text] = page.search_for(text, textpage=textpage)
        if not any(hit.intersects(box) and (hit & box).get_area() >= box.get_area() * .4
                   for hit in searches[text]):
            raise OCRError(f'第 {page.number + 1} 页文字搜索或位置校验失败，未提交结果。')


def run_ocr(source_path, destination_path, page_indices, options=None,
            progress_callback=None, cancel_check=None):
    options = options or OCROptions()
    source, destination = Path(source_path).resolve(), Path(destination_path).resolve()
    if source == destination or (source.exists() and destination.exists() and os.path.samefile(source, destination)):
        raise OCRError('OCR 必须保存为新文件，不能覆盖原 PDF。')
    if destination.exists():
        raise OCRError('输出文件已存在，请选择新的文件名。')
    if destination.suffix.lower() != '.pdf' or not destination.parent.is_dir():
        raise OCRError('请选择已有文件夹中的 PDF 输出路径。')
    indices = tuple(dict.fromkeys(page_indices))
    if not indices:
        raise OCRError('请至少选择一页进行识别。')
    source_stamp = stamp(source)
    engine = None
    temp = None
    processed, skipped, failures = [], [], []
    checks = {}
    appearances = {}
    def report(current, total, message):
        check_cancel(cancel_check)
        if progress_callback:
            progress_callback(current, total, message)
    try:
        report(0, 0, '正在检查 PDF 和 OCR 环境')
        with p.open(source) as doc:
            authentication = doc.authenticate(options.password or '') if doc.needs_pass else 0
            if doc.is_encrypted:
                raise OCRError('PDF 需要密码，请通过原有打开文件流程验证后再识别。')
            safety = inspect_safety(doc, authentication)
            if safety.signature == 'unknown':
                raise OCRError('无法确认数字签名结构，暂不能生成 OCR 副本。')
            if not safety.allows(p.PDF_PERM_MODIFY) or not safety.allows(p.PDF_PERM_COPY):
                raise OCRError('当前密码不允许修改或复制 PDF 内容，不能执行 OCR。')
            if not doc.is_pdf or doc.is_repaired:
                raise OCRError('PDF 无法可靠解析，请先修复或另存文档。')
            if any(type(i) is not int or not 0 <= i < doc.page_count for i in indices):
                raise OCRError('识别页码超出文档范围。')
            structure = document_signature(doc)
            root, _ = validate_runtime(options.runtime_dir, cancel=cancel_check)
            with TemporaryWorkspace('ocr') as scratch, ExitStack() as resources:
                image = Path(scratch) / 'page.png'
                helper = None
                page_pool = None
                page_pending = deque()
                page_slot = 0

                def get_engine():
                    nonlocal engine, helper
                    if engine is None:
                        if helper is not None and not page_pending and _worker_healthy(helper):
                            engine = helper
                            helper = None
                        else:
                            engine = resources.enter_context(
                                acquire_engine(options.runtime_dir, lambda: root, cancel_check, engine_cls=OCREngine))
                    return engine

                def get_helper():
                    nonlocal helper
                    if helper is None:
                        try:
                            helper = resources.enter_context(
                                acquire_engine(options.runtime_dir, lambda: root, cancel_check, engine_cls=OCREngine))
                        except (OCRError, OSError, MemoryError):
                            return None
                    return helper

                def retire_if_unhealthy(worker):
                    nonlocal engine, helper, parallel_pages
                    if worker is None or _worker_healthy(worker):
                        return
                    try:
                        worker.close()
                    except Exception:
                        pass
                    if worker is helper:
                        helper = None
                        parallel_pages = False
                    elif worker is engine:
                        engine = None
                        parallel_pages = False

                def drain_one():
                    slot_current, slot_index, slot_page, slot_rotation, slot_origin, slot_dpi, slot_pix, slot_reader, slot_task = page_pending.popleft()
                    try:
                        lines = slot_task.result()
                        check_cancel(cancel_check)
                        lines = list(refine_spacing(slot_pix, lines, cancel_check))
                        del slot_pix
                        slot_page.set_rotation(0)
                        try:
                            lines = recheck_small_text(slot_page, lines, slot_dpi, slot_reader, image, cancel_check)
                            check_cancel(cancel_check)
                            written = add_text_layer(slot_page, lines, slot_origin, slot_dpi,
                                                     protect_existing=options.skip_existing_text)
                        finally:
                            slot_page.set_rotation(slot_rotation)
                        if not written:
                            raise OCRError('未找到可新增的文字，请检查清晰度或已有文字层。')
                        checks[slot_index] = written
                        processed.append(slot_index)
                    except OperationCancelled:
                        raise
                    except Exception as exc:
                        retire_if_unhealthy(slot_reader)
                        failures.append((slot_index, str(exc) if isinstance(exc, OCRError) else '页面内容或文字层异常，该页未识别。'))
                    report(slot_current + 1, len(indices), f'已处理第 {slot_index + 1} 页')

                def drain_all():
                    while page_pending:
                        drain_one()

                parallel_pages = len(indices) >= 2 and not options.preserve_line_text and _can_parallelize()

                for current, index in enumerate(indices):
                    def page_progress(message, done=0, total=1):
                        # In multi-page jobs the main counter always counts pages.
                        if len(indices) == 1:
                            report(done, total, message)
                        else:
                            report(current, len(indices), message)

                    if not page_pending:
                        page_progress(f'正在识别第 {index + 1} 页')
                    try:
                        page = doc[index]
                        skip_page = options.skip_existing_text and has_effective_text(page)
                    except Exception:
                        drain_all()
                        failures.append((index, '该页无法读取或解析，已跳过识别。'))
                        report(current + 1, len(indices), f'第 {index + 1} 页无法解析')
                        continue
                    if skip_page:
                        drain_all()
                        skipped.append(index)
                        report(current + 1, len(indices), f'已处理第 {index + 1} 页')
                        continue

                    if len(page_pending) == 2:
                        drain_one()

                    if engine is None and not page_pending:
                        report(current, len(indices), '正在加载本地 CPU 模型')
                        get_engine()

                    # Overlap MuPDF rendering with two native CPU OCR workers on multi-page jobs.
                    busy_workers = {slot[7] for slot in page_pending}
                    can_pipeline = (
                        parallel_pages
                        and engine is not None
                        and _worker_healthy(engine, allow_busy=(engine in busy_workers))
                        and getattr(engine, 'supports_raw', False)
                        and _render_dpi(page.rect, DPI) >= MIN_WHOLE_PAGE_DPI
                    )
                    if can_pipeline:
                        second = get_helper()
                        if (second is not None
                                and _worker_healthy(second, allow_busy=(second in busy_workers))
                                and getattr(second, 'supports_raw', False)):
                            readers = ((engine, Path(scratch) / 'page-0.zxraw'),
                                       (second, Path(scratch) / 'page-1.zxraw'))
                            reader, raw_path = readers[page_slot % 2]
                            if reader not in busy_workers and _worker_healthy(reader, allow_busy=False):
                                if page_pool is None:
                                    page_pool = resources.enter_context(ThreadPoolExecutor(max_workers=2))
                                try:
                                    appearances[index] = _appearance_digest(page)
                                    rotation = page.rotation
                                    dpi = _render_dpi(page.rect, DPI)
                                    page.set_rotation(0)
                                    try:
                                        check_cancel(cancel_check)
                                        pix = page.get_pixmap(dpi=dpi, colorspace=p.csRGB, alpha=False, annots=False)
                                    finally:
                                        page.set_rotation(rotation)
                                    page_slot += 1
                                    write_raw_image(raw_path, pix.width, pix.height, 3, pix.samples_mv)
                                    origin = p.IRect(pix.irect).tl
                                    fut = page_pool.submit(reader.recognize, raw_path, index)
                                    page_pending.append((current, index, page, rotation, origin, dpi, pix, reader, fut))
                                    del pix
                                except OperationCancelled:
                                    raise
                                except Exception as exc:
                                    drain_all()
                                    failures.append((index, str(exc) if isinstance(exc, OCRError) else '页面内容或文字层异常，该页未识别。'))
                                    report(current + 1, len(indices), f'已处理第 {index + 1} 页')
                                continue

                    drain_all()
                    # A worker can exit after its last successful reply. Only check
                    # idle workers here, before giving the next page to either one.
                    retire_if_unhealthy(engine)
                    retire_if_unhealthy(helper)
                    if engine is None:
                        report(current, len(indices), '正在加载本地 CPU 模型')
                        get_engine()
                    try:
                        appearances[index] = _appearance_digest(page)
                        # Normalize /Rotate for recognition; restore it before writing/saving.
                        rotation = page.rotation
                        page.set_rotation(0)
                        try:
                            page_progress(f'正在渲染第 {index + 1} 页')
                            lines, origin, dpi = _recognize_page(
                                page, engine, image, options.preserve_line_text, page_progress, cancel_check, get_helper)
                            check_cancel(cancel_check)
                            written = add_text_layer(page, lines, origin, dpi,
                                                     protect_existing=options.skip_existing_text)
                        finally:
                            page.set_rotation(rotation)
                        if not written:
                            raise OCRError('未找到可新增的文字，请检查清晰度或已有文字层。')
                        checks[index] = written
                        processed.append(index)
                    except OperationCancelled:
                        raise
                    except Exception as exc:
                        retire_if_unhealthy(engine)
                        retire_if_unhealthy(helper)
                        failures.append((index, str(exc) if isinstance(exc, OCRError) else '页面内容或文字层异常，该页未识别。'))
                    report(current + 1, len(indices), f'已处理第 {index + 1} 页')
                drain_all()
                if failures and not processed:
                    raise OCRError('未生成识别结果：' + '；'.join(f'第 {i + 1} 页：{why}' for i, why in failures))
                # Count verified pages only, including skipped and unselected pages.
                pages_to_verify = doc.page_count
                report(0, pages_to_verify, tr('正在整理搜索文字层'))
                if safety.signature == 'present':
                    from app.pdfsecurity import freeze_signatures
                    freeze_signatures(doc, cancel=cancel_check)
                    structure = document_signature(doc)
                fd, temp = output_mkstemp(
                    destination.parent, prefix='.zhixu-ocr-', suffix='.pdf', cancel=cancel_check)
                os.close(fd)
                doc.subset_fonts()
                report(0, pages_to_verify, tr('正在保存 PDF 副本'))
                doc.save(temp, garbage=4, deflate=True, encryption=p.PDF_ENCRYPT_KEEP, raise_on_repair=True)
                check_cancel(cancel_check)
                with p.open(temp) as check:
                    if check.needs_pass and not check.authenticate(options.password or ''):
                        raise OCRError('输出 PDF 密码验证失败，未提交结果。')
                    if check.is_repaired or document_signature(check) != structure:
                        raise OCRError('输出 PDF 页面或导航结构校验失败，未提交结果。')
                    if safety.signature == 'present' and signature_state(check) != 'none':
                        raise OCRError('输出 PDF 未能移除原数字签名，未提交结果。')
                    # Font subsetting can touch shared resources: also verify skipped/unselected pages.
                    with p.open(source) as original:
                        if original.needs_pass and not original.authenticate(options.password or ''):
                            raise OCRError('原文档在校验期间无法授权，未提交结果。')
                        for index in range(doc.page_count):
                            report(index, pages_to_verify, tr('正在校验第 {p0} 页', p0=index + 1))
                            check_cancel(cancel_check)
                            page = check[index]
                            if index in checks:
                                _verify_search_layer(page, checks[index], cancel_check)
                                if _appearance_digest(page) != appearances[index]:
                                    raise OCRError('输出页面显示校验失败，未提交结果。')
                            elif _appearance_digest(original[index]) != _appearance_digest(page):
                                raise OCRError('未识别页面的可见内容校验失败，未提交结果。')
                report(pages_to_verify, pages_to_verify, tr('已完成校验'))
            if stamp(source) != source_stamp:
                raise OCRError('识别期间原文件发生变化，未提交过期结果。')
            commit_file(temp, destination, None, cancel=cancel_check)
            temp = None
        warnings = ('扫描页判定使用启发式；复杂混合版面请核对搜索结果及金额、编号。',)
        return OCRJobResult(str(destination), tuple(processed), tuple(skipped), tuple(failures), warnings)
    except (OperationCancelled, OCRError):
        raise
    except StorageError as exc:
        raise OCRError(str(exc)) from None
    except Exception:
        raise OCRError('OCR 未完成：文件无法读写、磁盘空间不足或 PDF 内容异常。原文件未改动。') from None
    finally:
        if temp:
            Path(temp).unlink(missing_ok=True)
