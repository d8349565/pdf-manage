from __future__ import annotations
from typing import Callable
import os
from zipfile import ZipFile, ZIP_DEFLATED
import pymupdf
from openpyxl.writer.excel import ExcelWriter
from app.output import OperationCancelled, commit_file, output_mkstemp, require_writable_directory, stamp
from app.pdf2excel.models import TableModel, ConversionResult
from app.pdf2excel.analyzer import analyze_page, extract_spans, extract_drawings
from app.pdf2excel.detector import detect_tables, editable_table_grid
from app.ocr.export_input import page_has_ocr_text
from app.ocr.page_detector import has_large_image_area
from app.pdf2excel.page_merger import merge_cross_page_tables
from app.pdf2excel.preflight import is_blank_raster
from app.pdf2excel.excel_builder import build_workbook
from app.pdf2excel.quality import assess_conversion, QualityReport

ProgressCallback = Callable[[int, int, str], None]  # (current_page, total_pages, status_msg)
CancelCheck = Callable[[], bool]
_TARGET_UNCONFIRMED = object()


class _CancellableOutput:
    """Let ZIP writes observe cancellation without committing a partial workbook."""
    def __init__(self, stream, cancel):
        self.stream, self.cancel = stream, cancel
        self.cancelling = False

    def write(self, data):
        if not self.cancelling and self.cancel and self.cancel():
            # ZIP may still write its directory while unwinding. Let cleanup
            # finish; the cancelled temporary workbook will never be committed.
            self.cancelling = True
            raise OperationCancelled("任务已取消，未完成的临时文件已清理。")
        return self.stream.write(data)

    def __getattr__(self, name):
        return getattr(self.stream, name)

def _validate_merges(workbook, cancel_check):
    """Reject intersecting ranges in any output mode before saving a workbook."""
    for sheet in workbook:
        right_edges = {}
        for span in sorted(sheet.merged_cells.ranges, key=lambda area: area.min_col):
            if cancel_check and cancel_check():
                raise InterruptedError("转换过程已被用户取消。")
            for row in range(span.min_row, span.max_row + 1):
                if right_edges.get(row, 0) >= span.min_col:
                    raise ValueError(f'{sheet.title}的合并区域在 {span.coord} 处重叠，未保存 Excel。')
                right_edges[row] = span.max_col


def convert_pdf_to_excel(
    pdf_path: str,
    output_xlsx_path: str,
    page_indices: list[int] | None = None,
    progress_callback: ProgressCallback | None = None,
    cancel_check: CancelCheck | None = None,
    *,
    merge_tables: bool = False,
    include_all_content: bool = False,
    content_mode: str | None = None,
    expected_target=_TARGET_UNCONFIRMED,
    expected_source=None,
    scan_indices=(),
    ocr_runtime=None,
    recheck_existing=True,
) -> tuple[ConversionResult, QualityReport]:
    """
    转换电子版 PDF 为 Excel (XLSX) 格式的主入口。
    editable 按实际行列导出文字和表格，layout 保留整页图文，tables 仅提取表格。
    未指定 content_mode 时沿用原调用者的 include_all_content 选项。
    """
    def check_cancelled():
        if cancel_check and cancel_check():
            raise InterruptedError("转换过程已被用户取消。")

    if content_mode is None:
        content_mode = 'layout' if include_all_content else 'tables'
    if content_mode not in ('editable', 'layout', 'tables'):
        raise ValueError('不支持的 Excel 导出内容。')
    editable_content = content_mode == 'editable'
    include_all_content = content_mode != 'tables'
    check_cancelled()
    output_path = os.path.abspath(output_xlsx_path)
    target_at_start = stamp(output_path)
    if expected_target is _TARGET_UNCONFIRMED:
        expected_target = target_at_start
    elif target_at_start != expected_target:
        raise OSError('目标文件在处理期间发生变化，未覆盖，请重新选择输出文件。')
    original_source = stamp(pdf_path)
    if expected_source is not None and original_source != expected_source:
        raise OSError('源 PDF 在检查后发生变化，请重新打开后再转换。')
    require_writable_directory(os.path.dirname(output_path) or '.', cancel=cancel_check)
    doc = pymupdf.open(pdf_path)
    total_pages = doc.page_count
    
    if page_indices is None:
        page_indices = list(range(total_pages))
        
    pages_analyzed = 0
    pages_skipped = 0
    pages_with_tables = 0
    warnings: list[str] = []
    
    all_tables: list[TableModel] = []
    content_pages: list[dict] = []
    scan_sizes: dict[int, tuple[float, float]] = {}

    def recheck_scan_cells(page, tables):
        if not tables or page.number + 1 not in scan_sizes:
            return
        from app.ocr.scan_digits import (fill_bilingual_labels, fill_missing_digits, recheck_wrapped_labels,
                                         restore_slashes)
        # Same-table ink evidence needs no OCR worker, even on a saved searchable PDF.
        restore_slashes(page, tables, cancel_check)
        if not recheck_existing and page.number not in (scan_indices or ()):
            return
        runtime = ocr_runtime
        if runtime is None:
            from app.ocr.contracts import OCRError
            from app.ocr.model_manager import default_runtime_dir
            try:
                runtime = default_runtime_dir()
                if not (runtime / 'manifest.json').is_file():
                    return
            except (OSError, OCRError):
                return
        fill_missing_digits(page, tables, runtime, cancel_check)
        fill_bilingual_labels(page, tables, runtime, cancel_check)
        recheck_wrapped_labels(page, tables, runtime, cancel_check)
    
    try:
        annotated_scans = set()
        if include_all_content:
            for page_idx in page_indices:
                check_cancelled()
                if 0 <= page_idx < total_pages:
                    page = doc[page_idx]
                    if (page.first_annot and not page.get_text().strip() and page.get_images()
                            and (not editable_content or not is_blank_raster(page))):
                        annotated_scans.add(page_idx)
            # This document is private to the conversion. Make visible text-box
            # appearances extractable, while keeping the source PDF untouched.
            page = None  # Release the cached annotation page before baking it.
            doc.bake(annots=True, widgets=False)
            check_cancelled()
        for idx, page_idx in enumerate(page_indices):
            check_cancelled()
                
            if progress_callback:
                progress_callback(idx + 1, len(page_indices), f"正在分析第 {page_idx + 1} 页...")
                
            if page_idx < 0 or page_idx >= total_pages:
                warnings.append(f"无效的页码索引: {page_idx}")
                continue
                
            page = doc[page_idx]
            from app.documentlayout import prepare_export_page
            prepare_export_page(page)
            pages_analyzed += 1
            
            # 1. 分析页面，检查是否为电子版
            page_analysis = analyze_page(page)
            # A native page with an image and hidden watermark is not a scan.
            if (page_analysis.image_count and has_large_image_area(page) and page_has_ocr_text(page)
                    and not any(s['type'] != 3 and any(chr(c[0]).isalnum() for c in s['chars'])
                                for s in page.get_texttrace())):
                scan_sizes[page_idx + 1] = (page.cropbox.width, page.cropbox.height)
            if include_all_content:
                from app.documentlayout import page_layout
                scan_sheet = page_idx + 1 in scan_sizes
                raster_without_text = not page_analysis.text_length and page_analysis.image_count
                if editable_content and raster_without_text and page_idx not in annotated_scans and is_blank_raster(page):
                    layout, page_warnings = [], []
                elif page_idx in annotated_scans or raster_without_text:
                    if editable_content:
                        raise ValueError(f"第 {page_idx + 1} 页没有可编辑的扫描正文。请先完成该页 OCR，再导出文字和表格。")
                    # Unrecognized scans still retain their appearance, with no invented OCR text.
                    from app.documentimages import export_image_scale
                    scale = export_image_scale(page.rect.width, page.rect.height, 1.25)
                    matrix = pymupdf.Matrix(scale, scale).prerotate(-page.rotation)
                    image = page.get_pixmap(matrix=matrix, alpha=False, annots=False)
                    layout = [dict(kind='image', bbox=(0, 0, page.cropbox.width, page.cropbox.height),
                                   data=image.tobytes('png'))]
                    page_warnings = [f"第 {page_idx + 1} 页扫描正文没有可用文本层，已保留整页图片与可见批注；需要可编辑正文时请先 OCR。"]
                    if scale < 1.25:
                        page_warnings.append(f"第 {page_idx + 1} 页尺寸较大，图片已按像素预算降低分辨率，页面范围完整保留。")
                elif editable_content:
                    layout, page_warnings = page_layout(page, editable_text=True, scan_sheet=scan_sheet)
                else:
                    layout, page_warnings = page_layout(page, include_images=True, spatial=True, editable_text=True,
                                                        scan_sheet=scan_sheet)
                    layout = [item for item in layout if not item.get('image_text')]
                check_cancelled()
                warnings.extend(page_warnings)
                if scan_sheet:
                    from app.pdf2excel.scan_records import recover_records
                    layout = recover_records(page, layout)
                tables = [item['table'] for item in layout if item['kind'] == 'table']
                recheck_scan_cells(page, tables)
                if tables:
                    pages_with_tables += 1
                    all_tables.extend(tables)
                content_pages.append(dict(page_no=page_idx + 1, width=page.cropbox.width,
                                          height=page.cropbox.height, items=layout, structured=bool(tables)))
                continue

            if not page_analysis.is_electronic and not (page_analysis.text_length and page_has_ocr_text(page)):
                pages_skipped += 1
                warnings.append(f"第 {page_idx + 1} 页可能是扫描件，已跳过。")
                continue
                
            # 2. 提取信息
            spans = extract_spans(page)
            lines, fills = extract_drawings(page)
            
            # 3. 检测表格
            tables = detect_tables(page, spans, lines, fills, warnings=warnings, scan_sheet=page_idx + 1 in scan_sizes)
            recheck_scan_cells(page, tables)
            check_cancelled()
            if tables:
                pages_with_tables += 1
                all_tables.extend(editable_table_grid(table) for table in tables)
            else:
                warnings.append(f"第 {page_idx + 1} 页未检测到表格。")
                
        # 4. 跨页表格合并
        if progress_callback:
            progress_callback(0, 0, "正在整理表格...")
        check_cancelled()
        merged_tables = merge_cross_page_tables(all_tables) if merge_tables and not include_all_content else all_tables
        if merge_tables and include_all_content:
            warnings.append("已逐页导出正文与表格，未合并跨页表格。")
        
        result = ConversionResult(
            tables=merged_tables,
            pages_analyzed=pages_analyzed,
            pages_with_tables=pages_with_tables,
            pages_skipped=pages_skipped,
            warnings=warnings,
            include_all_content=include_all_content,
            editable_content=editable_content,
            pages_exported=len(content_pages) if include_all_content else pages_with_tables,
            text_blocks_exported=sum(item['kind'] == 'text' for page in content_pages for item in page['items']),
            images_exported=sum(item['kind'] == 'image' for page in content_pages for item in page['items']),
        )
        
        # 6. 生成质量报告
        report = assess_conversion(result)

        # 无结果不创建空文件，也不覆盖已有文件。
        if merged_tables or content_pages:
            if progress_callback:
                progress_callback(0, 0, "正在生成 Excel 文件...")
            check_cancelled()
            wb = build_workbook(merged_tables, pages=content_pages if include_all_content else None,
                                editable_content=editable_content, scan_sizes=scan_sizes,
                                source_tables=not include_all_content, cancel=cancel_check)
            temp_path = None
            try:
                check_cancelled()
                _validate_merges(wb, cancel_check)
                fd, temp_path = output_mkstemp(
                    os.path.dirname(output_path) or '.', prefix=".pdf2excel-", suffix=".xlsx",
                    cancel=cancel_check,
                )
                os.close(fd)
                with open(temp_path, 'w+b') as stream:
                    with ZipFile(_CancellableOutput(stream, cancel_check), 'w', ZIP_DEFLATED,
                                 allowZip64=True) as archive:
                        ExcelWriter(wb, archive).write_data()
                check_cancelled()
                if stamp(pdf_path) != original_source:
                    raise OSError("源 PDF 在转换期间发生变化，未提交结果。")
                commit_file(temp_path, output_path, expected_target, cancel=cancel_check)
                temp_path = None
            finally:
                wb.close()
                if temp_path and os.path.exists(temp_path):
                    os.remove(temp_path)
        
        if progress_callback:
            progress_callback(len(page_indices), len(page_indices), "转换完成。")
            
        return result, report
        
    finally:
        doc.close()
