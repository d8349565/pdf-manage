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
            if include_all_content:
                from app.documentlayout import page_layout
                raster_without_text = not page_analysis.text_length and page_analysis.image_count
                if editable_content and raster_without_text and page_idx not in annotated_scans and is_blank_raster(page):
                    layout, page_warnings = [], []
                elif page_idx in annotated_scans or raster_without_text:
                    scan_tables = []
                    page_warnings = []
                    if page_idx not in annotated_scans and not is_blank_raster(page):
                        scan_tables = detect_tables(page, [], [], [], warnings=page_warnings)
                        check_cancelled()
                    if scan_tables:
                        is_rectified = any(table.detection_strategy == 'rectified_raster_grid' for table in scan_tables)
                        notice = (
                            f"第 {page_idx + 1} 页为无文字层扫描件，已自动校正倾斜/透视并提取表格结构与合并单元格；如需填充可编辑文字，请先对该页执行 OCR。"
                            if is_rectified else
                            f"第 {page_idx + 1} 页为无文字层扫描件，已提取表格结构与合并单元格；如需填充可编辑文字，请先对该页执行 OCR。"
                        )
                        page_warnings.append(notice)
                        layout = [dict(kind='table',
                                       table=editable_table_grid(table) if editable_content else table,
                                       bbox=table.bbox)
                                  for table in scan_tables]
                        if not editable_content:
                            top_y = max(0.0, min(t.bbox[1] for t in scan_tables) - 18.0)
                            layout.insert(0, dict(
                                kind='text',
                                text=f"提示：{notice}",
                                bbox=(min(t.bbox[0] for t in scan_tables), top_y,
                                      max(t.bbox[2] for t in scan_tables), top_y + 14.0),
                                size=10,
                                bold=False,
                                italic=False,
                                color="595959",
                            ))
                    elif editable_content:
                        raise ValueError(f"第 {page_idx + 1} 页没有可编辑的扫描正文，且未检测到表格结构。请先完成该页 OCR，再导出文字和表格。")
                    else:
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
                    layout, page_warnings = page_layout(page, editable_text=True)
                else:
                    layout, page_warnings = page_layout(page, include_images=True, spatial=True, editable_text=True)
                    layout = [item for item in layout if not item.get('image_text')]
                check_cancelled()
                warnings.extend(page_warnings)
                tables = [item['table'] for item in layout if item['kind'] == 'table']
                if tables:
                    pages_with_tables += 1
                    all_tables.extend(tables)
                content_pages.append(dict(page_no=page_idx + 1, width=page.cropbox.width,
                                          height=page.cropbox.height, items=layout, structured=bool(tables)))
                continue

            if not page_analysis.is_electronic and not (page_analysis.text_length and page_has_ocr_text(page)):
                if not page_analysis.text_length and page_analysis.image_count and not is_blank_raster(page):
                    scan_tables = detect_tables(page, [], [], [], warnings=warnings)
                    check_cancelled()
                    if scan_tables:
                        pages_with_tables += 1
                        all_tables.extend(editable_table_grid(table) for table in scan_tables)
                        if any(table.detection_strategy == 'rectified_raster_grid' for table in scan_tables):
                            warnings.append(
                                f"第 {page_idx + 1} 页为无文字层扫描件，已自动校正倾斜/透视并提取表格结构与合并单元格；如需填充可编辑文字，请先对该页执行 OCR。"
                            )
                        else:
                            warnings.append(
                                f"第 {page_idx + 1} 页为无文字层扫描件，已提取表格结构与合并单元格；如需填充可编辑文字，请先对该页执行 OCR。"
                            )
                        continue
                pages_skipped += 1
                warnings.append(f"第 {page_idx + 1} 页可能是扫描件且未检测到清晰表格线，已跳过；如需识别文字或无框表格，请先对该页执行 OCR。")
                continue
                
            # 2. 提取信息
            spans = extract_spans(page)
            lines, fills = extract_drawings(page)
            
            # 3. 检测表格
            tables = detect_tables(page, spans, lines, fills, warnings=warnings)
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
                                editable_content=editable_content, cancel=cancel_check)
            temp_path = None
            try:
                check_cancelled()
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
