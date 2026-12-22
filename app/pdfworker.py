"""Isolate expensive PDF writes/renders; only the parent commits user outputs."""
from __future__ import annotations

from dataclasses import asdict
from contextlib import ExitStack
import math
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
import hashlib
import uuid

from app.output import (
    OperationCancelled, OutputPermissionError, cancellable_lock, check_cancel, commit_file, output_tempdir, stamp,
)
from app.pdfio import PdfError, PdfRecoveryError, WriteNeedsConfirmation, WriteOptions, WriteResult
from app.storage import TemporaryWorkspace
from app.wordconvert import _read_json, _write_json


def _split_events(name):
    """Wake both sides of a batch write without changing the commit protocol."""
    if name and os.name == "nt":
        import win32event
        return (win32event.CreateEvent(None, False, False, name + "-ready"),
                win32event.CreateEvent(None, False, False, name + "-committed"))


def _worker(folder, request, progress, cancel, *, on_prepared=None):
    check_cancel(cancel)
    root = Path(folder)
    job = None
    events = _split_events(request.get("split_events"))
    if events:
        import win32event
    if request.get('operation') == 'content_compare' and os.name == 'nt':
        # Reuse the Windows job policy already used by Word conversion. OCR children
        # must also exit if a comparison is force-cancelled or the application exits.
        import win32job
        name = 'ZhiXuCompare-' + uuid.uuid4().hex
        job = win32job.CreateJobObject(None, name)
        try:
            info = win32job.QueryInformationJobObject(job, win32job.JobObjectExtendedLimitInformation)
            info['BasicLimitInformation']['LimitFlags'] |= win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            win32job.SetInformationJobObject(job, win32job.JobObjectExtendedLimitInformation, info)
        except Exception:
            job.Close()
            raise
        request = dict(request, process_job=name)
    command = ([sys.executable] if getattr(sys, "frozen", False)
               else [sys.executable, "-m", "app"])
    try:
        _write_json(root / 'request.json', request)
        process = subprocess.Popen([*command, "--pdf-worker", str(root)],
            cwd=str(Path(__file__).resolve().parent.parent), stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
    except Exception:
        if job is not None:
            job.Close()
        raise
    started = time.monotonic()
    previous = None
    acknowledged = -1
    try:
        while process.poll() is None:
            check_cancel(cancel)
            if time.monotonic() - started > 3600:
                raise PdfError("PDF 处理超过一小时，已停止；请减少页数后重试。")
            event = _read_json(root / "event.json")
            if event and event != previous:
                if progress:
                    progress(event["current"], event["total"], event["message"])
                previous = event
            if on_prepared is not None:
                prepared = _read_json(root / "prepared.json")
                if prepared and prepared["index"] > acknowledged:
                    on_prepared(prepared["index"], prepared["result"])
                    check_cancel(cancel)
                    acknowledged = prepared["index"]
                    _write_json(root / "ack.json", dict(index=acknowledged))
                    if events:
                        win32event.SetEvent(events[1])
            if events:
                win32event.WaitForSingleObject(events[0], 10)
            else:
                time.sleep(.01 if on_prepared is not None else .05)
        check_cancel(cancel)
        result = _read_json(root / "result.json")
        if not result:
            if request.get('operation') == 'print':
                raise PdfError('打印工作进程意外退出，请检查系统打印队列后再重试。')
            raise PdfError("PDF 工作进程意外退出，未提交输出，原文件保留。")
        if result.get("confirmation"):
            raise WriteNeedsConfirmation(result["error"], result["confirmation"])
        if result.get("error_kind") == "output_permission":
            raise OutputPermissionError()
        if result.get("error_kind") == "pdf_recovery":
            raise PdfRecoveryError(result["error"])
        if result.get("error"):
            raise PdfError(result["error"])
        return result
    except OperationCancelled:
        if request.get('operation') in ('print', 'content_compare') and process.poll() is None:
            # 让打印机有机会 abort；驱动无响应时仍由 finally 回收进程。
            _write_json(root / 'cancel.json', dict(cancelled=True))
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                pass
        raise
    finally:
        try:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
            process.wait()
        finally:
            if job is not None:
                job.Close()


def _snapshot_sources(store, pages, dests, folder, progress, cancel):
    from app.pdfio import _path_key
    sources = {}
    snapshot_ids = list(dict.fromkeys(page.source_id for page in pages))
    # Keep guards for opened destinations even if they contribute no pages.
    for sid, source in list(store._sources.items()):
        if sid in snapshot_ids:
            continue
        for dest in dests:
            same = _path_key(source.path) == _path_key(dest)
            if not same:
                try:
                    same = os.path.samefile(source.path, dest)
                except OSError:
                    pass
            if same:
                snapshot_ids.append(sid)
                break
    for index, sid in enumerate(snapshot_ids):
        check_cancel(cancel)
        source = store._source(sid)
        if progress:
            progress(0, 0, "正在等待页面处理完成，可取消任务")
        with cancellable_lock(source.lock, cancel):
            if source.closed:
                raise PdfError("源文档已关闭")
            data = source.data
            record = dict(path=source.path, password=source.password, stamp=source.disk_stamp,
                          needs_encryption_choice=source.needs_encryption_choice,
                          lost_structures=source.lost_structures, requires_copy=source.requires_copy)
        if progress:
            progress(0, 0, f"正在准备来源快照 · {os.path.basename(source.path)}")
        snapshot = Path(folder) / f"source-{index}.pdf"
        with snapshot.open("wb") as stream:
            view = memoryview(data)
            for offset in range(0, len(view), 4 * 1024 * 1024):
                check_cancel(cancel)
                stream.write(view[offset:offset + 4 * 1024 * 1024])
        sources[sid] = dict(record, snapshot=str(snapshot))
    return sources


def import_ofd(path, progress=None, cancel=None):
    """Only complete PDF bytes leave the cancellable, isolated import process."""
    with TemporaryWorkspace('ofd') as folder:
        result = _worker(folder, dict(operation='import_ofd', path=path), progress, cancel)
        check_cancel(cancel)
        data = (Path(folder) / 'imported.pdf').read_bytes()
        check_cancel(cancel)
        return data, result.get('warnings', [])


def _encode_pages(pages, cancel):
    payload, assets, asset_tokens = [], {}, {}
    for page in pages:
        check_cancel(cancel)
        item = asdict(page)
        for edit in item["edits"]:
            details = dict(edit["details"])
            image = details.pop("image", "")
            if image:
                token = asset_tokens.get(id(image))
                if token is None:
                    token = hashlib.sha256(image.encode("ascii")).hexdigest()
                    asset_tokens[id(image)] = token
                assets[token] = image
                details["image_asset"] = token
                edit["details"] = tuple(details.items())
        payload.append(item)
    return payload, assets


def write_pdf(store, pages, dest, *, options=None, progress_callback=None,
              register_result=False, cancel=None):
    """Use immutable source bytes so workspace edits and external-file guards survive."""
    from app.pdfio import _Source, _path_key
    dest = os.path.abspath(dest)
    if not pages:
        raise PdfError("没有可保存的页面")
    options = options or WriteOptions()
    check_cancel(cancel)
    store.require_signature_copy_target(dest, signed_pages=store.has_signed_pages(pages), operation=options.operation)
    if progress_callback:
        progress_callback(0, 0, "正在准备保存位置")
    candidate = None
    try:
        directory = os.path.dirname(dest) or "."
        with output_tempdir(directory, prefix=".zhixu-write-", cancel=cancel) as staging, TemporaryWorkspace(
                "pdfwrite") as folder:
            sources = _snapshot_sources(store, pages, [dest], folder, progress_callback, cancel)
            payload, assets = _encode_pages(pages, cancel)
            result = _worker(folder, dict(operation="write", sources=sources, assets=assets,
                pages=payload, options=asdict(options), dest=dest,
                staging=staging, written_stamps=dict(store._written_stamps)), progress_callback, cancel)
            output_stamp = stamp(result["temp"])
            if (not register_result and options.compression == 'target'
                    and output_stamp[2] >= options.compression_target_bytes):
                raise PdfError("压缩结果仍超过大小限制，未导出文件。")
            # A cancelled/killed child can only leave owned temporary files.
            # Build a lightweight preview handle from the child's validated metadata.
            if register_result:
                check_cancel(cancel)
                import pymupdf
                from app.pdfstructure import PdfSafety
                data = Path(result["temp"]).read_bytes()
                candidate = _Source.__new__(_Source)
                candidate.path, candidate.doc, candidate.data = dest, None, data
                candidate.preview_doc, candidate.preview_fonts = None, set()
                candidate.import_warnings = ()
                candidate.safety_scan = None
                candidate.preview_revision = 0
                candidate.password, candidate.lock = result["password"], threading.Lock()
                candidate.closed = False
                candidate.needs_encryption_choice = False
                candidate.requires_copy = False
                candidate.lost_structures = ()
                candidate.geometry_limitations = tuple(result.get('geometry_limitations', ()))
                safety = result["safety"]
                candidate.safety = PdfSafety(**dict(safety, special_structures=tuple(safety["special_structures"])))
                candidate.sizes = [pymupdf.Rect(rect) for rect in result["sizes"]]
                candidate.rotations = result["rotations"]
                candidate.label_rules = tuple(result["label_rules"])
                candidate.label_starts = tuple(result["label_starts"])
                candidate.disk_stamp = output_stamp
            expected = tuple(result["expected"]) if result["expected"] is not None else None
            refs = ()
            if candidate is not None:
                from app.workspace import PageRef
                store._n += 1
                sid = str(store._n)
                refs = tuple(PageRef(sid, dest, i, page_id=page.page_id) for i, page in enumerate(pages))
            commit_file(result["temp"], dest, expected, cancel=cancel)
            store._written_stamps[_path_key(dest)] = output_stamp
            if candidate is not None:
                store._sources[sid] = candidate
                candidate = None
            return WriteResult(dest, refs, tuple(result["warnings"]))
    except (PdfError, OperationCancelled):
        raise
    except Exception as exc:
        raise PdfError(str(exc)) from exc
    finally:
        if candidate is not None:
            candidate.close()


def write_pdf_groups(store, pages, groups, dests, *, options=None, progress_callback=None, cancel=None,
                     create_only=False):
    """Share source snapshots and one child; commit each verified output in the parent."""
    from app.pdfio import _path_key
    if len(groups) != len(dests):
        raise PdfError("拆分范围与输出文件数量不一致")
    if not groups:
        return ()
    dests = [os.path.abspath(dest) for dest in dests]
    results = []
    try:
        with ExitStack() as resources:
            staging = {}
            for dest in dests:
                check_cancel(cancel)
                directory = os.path.dirname(dest) or "."
                if directory not in staging:
                    staging[directory] = resources.enter_context(output_tempdir(
                        directory, prefix=".zhixu-write-", cancel=cancel))
            folder = resources.enter_context(TemporaryWorkspace("pdfsplit"))
            used_pages = [pages[index] for index in sorted({i for group in groups for i in group})
                          if 0 <= index < len(pages)]
            sources = _snapshot_sources(store, used_pages, dests, folder, progress_callback, cancel)
            payload, assets = _encode_pages(pages, cancel)
            def commit(index, prepared):
                if index != len(results) or index >= len(dests):
                    raise PdfError("拆分任务返回顺序异常，已停止提交。")
                dest = dests[index]
                expected = tuple(prepared["expected"]) if prepared["expected"] is not None else None
                output_stamp = stamp(prepared["temp"])
                commit_file(prepared["temp"], dest, None if create_only else expected, cancel=cancel)
                store._written_stamps[_path_key(dest)] = output_stamp
                results.append(WriteResult(dest, warnings=tuple(prepared["warnings"])))
            signals = "ZhiXuSplit-" + uuid.uuid4().hex if create_only and len(groups) > 1 else None
            _worker(folder, dict(operation="write_groups", sources=sources, assets=assets, split_events=signals,
                pages=payload, options=asdict(options or WriteOptions()), groups=groups,
                dests=dests, staging=staging, written_stamps=dict(store._written_stamps)),
                progress_callback, cancel, on_prepared=commit)
        return tuple(results)
    except OperationCancelled as exc:
        raise OperationCancelled(f"已取消，已完整写出 {len(results)} 个文件。") from exc
    except WriteNeedsConfirmation:
        raise
    except Exception as exc:
        # Keep the count for partial success without comparing localized text.
        if not results and isinstance(exc, OutputPermissionError):
            raise PdfError(str(exc)) from exc
        raise PdfError(f"已完整写出 {len(results)} 个文件。\n{exc}") from exc


def print_pdf(store, pages, options, *, progress_callback=None, cancel=None, output_path=None, doc_name=""):
    """Keep native PDF rendering and printer-driver calls outside the GUI process.

    output_path uses Qt's PDF print engine for verification without a physical printer.
    """
    check_cancel(cancel)
    store.require_operation(pages, 'print')
    with TemporaryWorkspace('pdfprint') as folder:
        sources = _snapshot_sources(store, pages, [], folder, progress_callback, cancel)
        # A quick submission can run before the first preview has rendered.
        # Don't keep decoded scans while the worker opens its own copies.
        store.trim_raster_cache(cancel)
        payload, assets = _encode_pages(pages, cancel)
        settings = asdict(options)
        settings['paper'] = options.paper.value if options.paper is not None else None
        _worker(folder, dict(operation='print', sources=sources, pages=payload, assets=assets,
                             options=settings, output_path=output_path, doc_name=doc_name), progress_callback, cancel)


def render_preview(refs, passwords, progress, cancel=None, *, width=1100, clip=None, scale=None):
    from PyQt6.QtGui import QImage
    payload = dict(operation="preview", pages=[asdict(ref) for ref in refs],
                   passwords=passwords, width=max(1, min(2400, int(width))))
    if clip is not None and scale is not None:
        payload["clip"] = [float(v) for v in clip]
        payload["scale"] = float(scale)
    with TemporaryWorkspace("pdfpreview") as folder:
        _worker(folder, payload, progress, cancel)
        images = [QImage(str(Path(folder) / f"preview-{index}.png")) for index in range(len(refs))]
        if any(image.isNull() for image in images):
            raise PdfError("无法加载页面预览，请重新计算。")
        return images


def _tuples(value):
    return tuple(_tuples(item) for item in value) if isinstance(value, list) else value


def render_watermark_asset(text, color, image="", align="center", line_spacing=1.0, cancel=None):
    """Generate only the watermark in a child process, never process a business page."""
    from PyQt6.QtGui import QImage
    with TemporaryWorkspace("watermark") as folder:
        result = _worker(folder, dict(operation="watermark_asset", text=text, color=color, image=image,
                                      align=align, line_spacing=line_spacing), None, cancel)
        asset = QImage(str(Path(folder) / "watermark.png"))
        if asset.isNull():
            raise PdfError("水印预览素材无法加载，请重试。")
        return asset, result["width"], result["height"]


def compare_pdf_versions(old_path, new_path, options, progress=None, cancel=None, *,
                         passwords=('', ''), summary=None, row=0, manual_pairs=()):
    """Each process owns its documents. Only metadata/current previews reach the UI."""
    with TemporaryWorkspace('pdfcompare') as folder:
        result = _worker(folder, dict(operation='compare', old_path=old_path, new_path=new_path,
            options=asdict(options), passwords=list(passwords), summary=summary, row=row,
            manual_pairs=manual_pairs), progress, cancel)
        check_cancel(cancel)
        if summary is None:
            return result['summary']
        from PIL import Image
        images = {}
        for name in ('old', 'new', 'old_marked', 'new_marked', 'overlay'):
            with Image.open(Path(folder) / f'{name}.png') as image:
                images[name] = image.convert('RGB')
        return result['row'], images


def compare_pdf_contents(old_path, new_path, progress=None, cancel=None, *, passwords=('', ''), use_ocr=True):
    runtime = None
    if use_ocr:
        from app.ocr.model_manager import default_runtime_dir
        candidate = default_runtime_dir()
        if (candidate / 'manifest.json').is_file():
            runtime = str(candidate)
    with TemporaryWorkspace('pdfcontentcompare') as folder:
        result = _worker(folder, dict(operation='content_compare', old_path=str(old_path), new_path=str(new_path),
            passwords=list(passwords), ocr_runtime=runtime), progress, cancel)
        check_cancel(cancel)
        result['summary']['ocr_enabled'] = bool(use_ocr)
        result['summary']['ocr_available'] = bool(runtime)
        return result['summary']


def render_content_change(summary, change, pages=None, progress=None, cancel=None, *, passwords=('', '')):
    from PIL import Image
    with TemporaryWorkspace('contentpreview') as folder:
        result = _worker(folder, dict(operation='content_preview', summary=summary, change=change,
            pages=pages, passwords=list(passwords)), progress, cancel)
        check_cancel(cancel)
        images = {}
        for side in ('old', 'new'):
            if result['metadata'][side]['available']:
                with Image.open(Path(folder) / f'{side}.png') as image:
                    images[side] = image.convert('RGB')
        return result['metadata'], images


def worker_main(folder):
    from app.pdfio import EncryptionOptions, PdfStore
    from app.workspace import OutlineEntry, PageEdit, PageRef
    root = Path(folder)
    request = _read_json(root / "request.json")
    store = PdfStore()
    last_report = 0.0
    last_event = None
    batch_write = request.get("operation") == "write_groups"
    def report(current, total, message):
        nonlocal last_report, last_event
        event = dict(current=current, total=total, message=message)
        if batch_write and event == last_event:
            return
        now = time.monotonic()
        if current not in (0, total) and now - last_report < .05:
            return
        last_report = now
        _write_json(root / "event.json", event)
        last_event = event
    try:
        if request.get('process_job') and os.name == 'nt':
            import win32api
            import win32con
            import win32job
            child_job = win32job.OpenJobObject(win32job.JOB_OBJECT_ALL_ACCESS, False, request['process_job'])
            handle = win32api.OpenProcess(win32con.PROCESS_SET_QUOTA | win32con.PROCESS_TERMINATE, False, os.getpid())
            try:
                win32job.AssignProcessToJobObject(child_job, handle)
            finally:
                handle.Close()
                child_job.Close()
        if request.get('operation') == 'content_compare':
            from app.pdfcontentcompare import compare_content_files
            passwords = request['passwords']
            summary = compare_content_files(request['old_path'], request['new_path'],
                ocr_runtime=request.get('ocr_runtime'), cache_dir=root / 'ocr', progress=report,
                cancel=lambda: (root / 'cancel.json').exists(),
                old_password=passwords[0], new_password=passwords[1])
            result = dict(summary=summary)
        elif request.get('operation') == 'content_preview':
            from app.pdfcontentcompare import preview_content_change
            metadata, images = preview_content_change(request['summary'], request.get('change'),
                request.get('pages'), passwords=request['passwords'])
            for side, image in images.items():
                image.save(root / f'{side}.png')
            result = dict(metadata=metadata)
        elif request.get("operation") == "compare":
            from app.pdfcompare import CompareOptions, compare_files, preview_pair
            passwords = request.get('passwords', ['', ''])
            if request.get('summary') is None:
                summary = compare_files(request['old_path'], request['new_path'],
                    CompareOptions(**request['options']), old_password=passwords[0],
                    new_password=passwords[1], progress=report, manual_pairs=request.get('manual_pairs', ()))
                result = dict(summary=summary)
            else:
                row, images = preview_pair(request['summary'], request['row'],
                    old_password=passwords[0], new_password=passwords[1])
                for name, image in images.items():
                    image.save(root / f'{name}.png')
                result = dict(row=row)
        elif request.get("operation") == "import_ofd":
            from app.ofd import convert_ofd
            data, warnings = convert_ofd(request['path'], report)
            (root / 'imported.pdf').write_bytes(data)
            result = dict(success=True, warnings=warnings)
        elif request.get("operation") == "watermark_asset":
            import pymupdf
            from app.pdfmarks import watermark_base
            data, width, height = watermark_base(
                request["text"], tuple(request["color"]), request.get("image", ""),
                request.get("align", "center"), request.get("line_spacing", 1.0),
            )
            with pymupdf.open(stream=data, filetype="pdf") as doc:
                scale = min(1600 / max(width, 1), 2048 / max(width, height, 1),
                            math.sqrt(4_000_000 / max(1, width * height)))
                doc[0].get_pixmap(matrix=pymupdf.Matrix(scale, scale), alpha=True).save(root / "watermark.png")
            result = dict(width=width, height=height)
        elif request.get("operation") == "preview":
            import pymupdf
            req_clip = request.get("clip")
            req_scale = request.get("scale")
            for index, item in enumerate(request["pages"]):
                report(index, len(request["pages"]), "正在渲染压缩前后预览")
                with pymupdf.open(item["source_path"]) as doc:
                    if doc.is_encrypted and doc.authenticate(request["passwords"][index] or "") <= 0:
                        raise PdfError("预览文件密码验证失败。")
                    page = doc[item["source_page"]]
                    clip_rect = None
                    if req_clip and len(req_clip) == 4 and req_scale:
                        u0, v0, u1, v1 = (max(0.0, min(1.0, float(v))) for v in req_clip)
                        if u1 > u0 + 1e-4 and v1 > v0 + 1e-4:
                            m_rot = pymupdf.Matrix(1, 1).prerotate(item["rotation"])
                            bounds = page.rect * m_rot
                            disp_clip = pymupdf.Rect(
                                bounds.x0 + u0 * bounds.width,
                                bounds.y0 + v0 * bounds.height,
                                bounds.x0 + u1 * bounds.width,
                                bounds.y0 + v1 * bounds.height,
                            )
                            candidate = (disp_clip * (~m_rot)).intersect(page.rect)
                            if not candidate.is_empty:
                                clip_rect = candidate
                                scale = min(
                                    max(0.1, float(req_scale)),
                                    2400 / max(1e-3, disp_clip.width),
                                    2400 / max(1e-3, disp_clip.height),
                                    math.sqrt(4_000_000 / max(1e-3, disp_clip.width * disp_clip.height)),
                                )
                    if clip_rect is None:
                        width = page.rect.height if item["rotation"] % 180 else page.rect.width
                        scale = min(request.get('width', 1100) / max(width, 1),
                                    math.sqrt(4_000_000 / max(1, page.rect.width * page.rect.height)),
                                    8190 / max(1, page.rect.width, page.rect.height))
                    matrix = pymupdf.Matrix(scale, scale).prerotate(item["rotation"])
                    if clip_rect is not None:
                        page.get_pixmap(matrix=matrix, clip=clip_rect, alpha=False).save(root / f"preview-{index}.png")
                    else:
                        page.get_pixmap(matrix=matrix, alpha=False).save(root / f"preview-{index}.png")
            result = dict(success=True)
        elif request.get("operation") in ("write", "write_groups", "print"):
            printing = request['operation'] == 'print'
            cancelled = (lambda: (root / 'cancel.json').exists()) if printing else None
            load_progress = (lambda current, total, message:
                             report(0, 0, f'正在准备打印来源 · {message}')) if printing else report
            loaded = {}
            for sid, record in request["sources"].items():
                refs = store.load(record["snapshot"], record["password"],
                                  progress_callback=load_progress, cancel=cancelled)
                source = store._sources.pop(refs[0].source_id)
                source.path, source.disk_stamp = record["path"], tuple(record["stamp"])
                source.needs_encryption_choice = record.get("needs_encryption_choice", False)
                source.lost_structures = tuple(record.get("lost_structures", ()))
                source.requires_copy = record.get("requires_copy", False)
                loaded[sid] = source
            store._sources = loaded
            store._written_stamps = {key: tuple(value) for key, value in request.get("written_stamps", {}).items()}
            pages = []
            for item in request["pages"]:
                for edit in item["edits"]:
                    details = dict(edit["details"])
                    asset = details.pop("image_asset", None)
                    if asset is not None:
                        details["image"] = request["assets"][asset]
                        edit["details"] = list(details.items())
                edits = tuple(PageEdit(**{key: _tuples(value) for key, value in edit.items()})
                              for edit in item.pop("edits"))
                pages.append(PageRef(**item, edits=edits))
            settings = request["options"]
            if printing:
                from app import APP_NAME
                from PyQt6.QtGui import QPageSize
                from PyQt6.QtPrintSupport import QPrinter, QPrinterInfo
                from PyQt6.QtWidgets import QApplication
                from app.printing import PrintOptions, render_pages_to_printer
                def print_progress(current, total, message):
                    # 每个耗时原生调用之前都留下最新阶段，由主进程按固定间隔读取。
                    _write_json(root / 'event.json', dict(current=current, total=total, message=message))
                print_progress(0, 0, '正在连接打印机')
                check_cancel(cancelled)
                application = QApplication.instance() or QApplication([])
                application.setApplicationName(APP_NAME)
                if request.get('output_path'):
                    printer = QPrinter(QPrinter.PrinterMode.HighResolution)
                    printer.setOutputFormat(QPrinter.OutputFormat.PdfFormat)
                    printer.setOutputFileName(request['output_path'])
                else:
                    info = QPrinterInfo.printerInfo(settings['printer_name'])
                    if info.isNull():
                        raise PdfError('没有可用的打印机，请先连接或安装打印机。')
                    printer = QPrinter(info, QPrinter.PrinterMode.HighResolution)
                    if not printer.isValid() or printer.printerName() != settings['printer_name']:
                        raise PdfError('没有可用的打印机，请先连接或安装打印机。')
                if settings['paper'] is not None:
                    settings['paper'] = QPageSize.PageSizeId(settings['paper'])
                if doc_name := request.get('doc_name'):
                    printer.setDocName(doc_name)
                render_pages_to_printer(printer, store, pages, PrintOptions(**settings),
                                        progress_callback=print_progress, cancel_check=cancelled)
                _write_json(root / 'result.json', dict(success=True))
                return
            if settings["encryption"]:
                settings["encryption"] = EncryptionOptions(**settings["encryption"])
            if settings["page_numbers"]:
                from app.pagenumbers import PageNumberOptions
                settings["page_numbers"] = PageNumberOptions(**settings["page_numbers"])
            if settings["outline"] is not None:
                settings["outline"] = tuple(OutlineEntry(**dict(entry, destination=_tuples(entry["destination"])))
                                            for entry in settings["outline"])
            if request["operation"] == "write":
                result = store.write(pages, request["dest"], options=WriteOptions(**settings),
                    progress_callback=report, _prepare_only=True, _staging_dir=request["staging"])
            else:
                from app.pdfio import _path_key
                events = _split_events(request.get("split_events"))
                if events:
                    import win32event
                completed = 0
                def prepare(subset, dest, **kwargs):
                    nonlocal completed
                    prepared = store.write(subset, dest, **kwargs, _prepare_only=True, _split_output=True,
                        _staging_dir=request["staging"][os.path.dirname(dest)])
                    _write_json(root / "prepared.json", dict(index=completed, result=prepared))
                    if events:
                        win32event.SetEvent(events[0])
                    # Do not prepare the next file until the parent has committed
                    # this one. A killed worker can only leave owned staging files.
                    deadline = time.monotonic() + 30
                    while _read_json(root / "ack.json") != dict(index=completed):
                        if time.monotonic() > deadline:
                            raise PdfError("主进程未确认拆分结果，后台任务已停止。")
                        if events:
                            win32event.WaitForSingleObject(events[1], 10)
                        else:
                            time.sleep(.01)
                    store._written_stamps[_path_key(dest)] = stamp(dest)
                    completed += 1
                    return WriteResult(dest, warnings=tuple(prepared["warnings"]))
                store.write_groups(pages, request["groups"], request["dests"],
                    options=WriteOptions(**settings), progress_callback=report, _writer=prepare)
                result = dict(success=True)
        else:
            raise PdfError("不支持的 PDF 工作任务。")
        _write_json(root / "result.json", result)
    except WriteNeedsConfirmation as exc:
        _write_json(root / "result.json", dict(error=str(exc), confirmation=exc.kind))
    except OutputPermissionError as exc:
        _write_json(root / "result.json", dict(error=str(exc), error_kind="output_permission"))
    except PdfRecoveryError as exc:
        _write_json(root / "result.json", dict(error=str(exc), error_kind="pdf_recovery"))
    except Exception as exc:
        _write_json(root / "result.json", dict(error=str(exc)))
    finally:
        store.close_all()
