from __future__ import annotations

import re
from bisect import bisect_right
from collections import Counter
from dataclasses import replace
from datetime import date
from itertools import accumulate, groupby
from math import ceil
from statistics import median
from unicodedata import east_asian_width
import openpyxl
from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
from openpyxl.utils import get_column_letter

from app.pdf2excel.models import TableModel, CellModel, CellStyle
from app.pdf2excel.table_structure import table_structure
from app.pdf2excel.type_parser import parse_value
from app.output import check_cancel

def build_workbook(tables: list[TableModel], *, pages: list[dict] | None = None,
                   editable_content=False, scan_sizes=None, source_tables=False, cancel=None) -> openpyxl.Workbook:
    """
    将 TableModel 列表转换为 openpyxl Workbook。
    默认每个表格一张工作表；提供 pages 时保留各页全部内容。
    """
    scan_sizes = scan_sizes or {}
    wb = openpyxl.Workbook()
    try:
        check_cancel(cancel)
        # 移除默认的 Sheet
        if wb.sheetnames:
            del wb[wb.sheetnames[0]]

        if pages is not None:
            from app.pdf2excel.page_builder import write_page
            for page in pages:
                check_cancel(cancel)
                if editable_content or page.get('structured'):
                    _write_editable_page(wb, page, scan_size=scan_sizes.get(page['page_no']), cancel=cancel)
                else:
                    write_page(wb, page, cancel=cancel, scanned=page['page_no'] in scan_sizes)
            if not pages:
                wb.create_sheet(title="Sheet1")
            return wb

        if not tables:
            wb.create_sheet(title="Sheet1")
            return wb

        page_table_counts: dict[int, int] = {}
        for table in tables:
            check_cancel(cancel)
            p_no = table.page_no
            page_table_counts[p_no] = page_table_counts.get(p_no, 0) + 1
            sub_idx = page_table_counts[p_no]
            sheet_name = _sheet_name(sub_idx, table, len(tables))
            _write_table(wb, table, sheet_name, cancel=cancel)
            if p_no in scan_sizes:
                from app.pdf2excel.scan_print import fit_scan_page, fit_scan_sheet
                single = source_tables and table.continuation_of is None
                if single:
                    fit_scan_page(wb[sheet_name], scan_sizes[p_no])
                fit_scan_sheet(wb[sheet_name], scan_sizes[p_no], [(1, table)], [], cancel,
                               source_page=single)
        return wb
    except Exception:
        wb.close()
        raise

def _editable_rows(items):
    from app.pdf2excel.analyzer import text_rows

    for kind, group in groupby(items, key=lambda item: 'positioned' if item.get('positioned') else item['kind']):
        if kind == 'positioned':
            # Unverified table regions contain individual fields with coordinates.
            yield from text_rows(group)
        elif kind == 'image':
            yield from text_rows(dict(item, text='image') for item in group)
        else:
            yield from ([item] for item in group)


def _write_form_line(ws, row, fields, edges):
    """Place surrounding text using only the table's existing columns."""
    left, right = edges[0], edges[-1]
    count = len(edges) - 1
    fields = sorted(fields, key=lambda item: item['bbox'][0])
    if len(fields) > 1:
        prefix, title = fields[:2]
        if (prefix.get('heading') and title.get('heading')
                and re.fullmatch(r'[一二三四五六七八九十\d]+[、.]', prefix['text'].strip())
                and title['bbox'][0] - prefix['bbox'][2] <= title['size'] * 2):
            fields[:2] = [dict(title, text=f"{prefix['text']} {title['text']}",
                               bbox=(prefix['bbox'][0], min(prefix['bbox'][1], title['bbox'][1]),
                                     title['bbox'][2], max(prefix['bbox'][3], title['bbox'][3])))]
    occupied = 0
    for index, item in enumerate(fields):
        x0, _, x1, _ = item['bbox']
        center = (x0 + x1) / 2
        centered = (abs(center - (left + right) / 2) < (right - left) * .10
                    and x0 - left > (right - left) * .09)
        column = min(count, max(1, bisect_right(edges, x0), occupied + 1))
        end = column
        align = 'left'
        if centered:
            # Center across selection keeps each underlying cell independent.
            limit = (min(count, max(1, bisect_right(edges, fields[index + 1]['bbox'][0]) - 1))
                     if index + 1 < len(fields) else count)
            if occupied < limit and edges[limit] - edges[occupied] >= x1 - x0:
                column, end = occupied + 1, limit
                while column < end:
                    midpoint = (edges[column - 1] + edges[end]) / 2
                    a, b = (column + 1, end) if midpoint < center else (column, end - 1)
                    if (edges[b] - edges[a - 1] < x1 - x0 or
                            abs((edges[a - 1] + edges[b]) / 2 - center) >= abs(midpoint - center)):
                        break
                    column, end = a, b
                align = 'centerContinuous'
        elif x0 >= left + (right - left) * .60 and index == len(fields) - 1:
            column = end = min(count, max(column, bisect_right(edges, x1)))
            align = 'right'
        occupied = end
        cell = ws.cell(row, column)
        value = item['text'].replace('\t', '    ')
        text = f'{cell.value} {value}' if cell.value is not None else value
        parsed = parse_value(text)[0] if index and re.fullmatch(r'\d{4}[-/]\d{1,2}[-/]\d{1,2}', text) else None
        if isinstance(parsed, date):
            cell.value = parsed
            cell.number_format = 'yyyy/mm/dd' if '/' in text else 'yyyy-mm-dd'
        else:
            cell.value = text
            cell.data_type = 's'
        source_ink = next((run['colour'] for run in item.get('runs', ()) if run.get('colour') and not run.get('hidden')), '000000')
        cell.font = Font(name='微软雅黑', size=max(8, min(72, item['size'])), bold=item['bold'],
                         color=item.get('colour', source_ink).lstrip('#'))
        if item.get('fill_colour'):
            cell.fill = PatternFill(fill_type='solid', fgColor=item['fill_colour'].lstrip('#'))
        for col in range(column, end + 1):
            ws.cell(row, col).alignment = Alignment(horizontal=align, vertical='center')
    ws.row_dimensions[row].height = min(409, max(14, max(item['size'] * 1.5 for item in fields)))


def _write_editable_page(wb, page, *, scan_size=None, cancel=None):
    """Lay out each table by its own field indices. Page furniture adds no grid lines."""
    ws = wb.create_sheet(title=f"第{page['page_no']}页")
    ws.sheet_view.showGridLines = False
    tables = [item['table'] for item in page['items'] if item['kind'] == 'table']
    reference = max(tables, key=lambda t: t.bbox[2] - t.bbox[0], default=None)
    edges = list(accumulate(reference.col_widths, initial=reference.bbox[0])) if reference else []
    row = 1
    widths = {}
    for table in tables:
        for column, points in enumerate(table.col_widths, 1):
            widths[column] = max(widths.get(column, 0), pt_to_excel_width(points))
    for column, width in (widths or {1: 72}).items():
        ws.column_dimensions[get_column_letter(column)].width = min(255, width)
    table_rows, text_rows, gaps = [], [], []
    previous_bottom = None
    for fields in _editable_rows(page['items']):
        check_cancel(cancel)
        item = fields[0]
        top = min(field['bbox'][1] for field in fields)
        if edges and previous_bottom is not None and top - previous_bottom >= 12:
            gaps.append(row)
            ws.row_dimensions[row].height = min(42, top - previous_bottom)
            row += 1
        previous_bottom = max(field['bbox'][3] for field in fields)
        if item['kind'] == 'image':
            from app.pdf2excel.page_builder import add_sheet_image
            height = 0
            for figure in fields:
                x0, y0, x1, y1 = figure['bbox']
                column = min(len(edges)-1, max(1, bisect_right(edges, x0))) if edges else 1
                offset_x = min(max(0, x0 - edges[column - 1]), max(0, edges[column] - edges[column - 1] - 1)) if edges else 0
                width = min(x1 - x0, edges[-1] - edges[column - 1] - offset_x if edges else page['width'])
                figure_height = (y1 - y0) * width / (x1 - x0)
                height = max(height, figure_height + y0 - top)
                add_sheet_image(ws, figure['data'], row, column, width, figure_height, offset_x=offset_x, offset_y=y0-top)
            image_rows = max(1, ceil(height / 200))
            for image_row in range(row, row + image_rows):
                ws.row_dimensions[image_row].height = height / image_rows
            row += image_rows
            continue
        if item['kind'] == 'table':
            table = item['table']
            table_rows.append((row, table))
            _write_cells(ws, table, row_offset=row - 1, enable_filter=len(tables) == 1, cancel=cancel,
                         scan_grid=bool(scan_size) and table.detection_strategy == 'raster_grid')
            row += table.row_count
            continue
        if edges:
            text_rows.append(row)
            _write_form_line(ws, row, fields, edges)
            row += 1
            continue
        column = 0
        for item in fields:
            for field in item['text'].split('\t'):
                column += 1
                if not field:
                    continue
                cell = ws.cell(row, column, field)
                cell.data_type = 's'
                cell.font = Font(name='微软雅黑', size=max(8, min(72, item['size'])), bold=item['bold'],
                                 color=item.get('colour', '000000').lstrip('#'))
                if item.get('fill_colour'):
                    cell.fill = PatternFill(fill_type='solid', fgColor=item['fill_colour'].lstrip('#'))
                cell.alignment = Alignment(vertical='center', wrap_text=True)
        row += 1
    ws.page_setup.orientation = 'landscape' if page['width'] > page['height'] else 'portrait'
    ws.sheet_properties.pageSetUpPr.fitToPage = True
    ws.page_setup.fitToWidth, ws.page_setup.fitToHeight = 1, 0
    ws.print_area = f'A1:{get_column_letter(ws.max_column)}{max(ws.max_row, row - 1)}'
    if scan_size:
        from app.pdf2excel.scan_print import fit_scan_page, fit_scan_sheet
        fit_scan_page(ws, scan_size)
        if table_rows:
            fit_scan_sheet(ws, scan_size, table_rows, text_rows, cancel, gaps=gaps, source_page=True)


def _write_table(wb: openpyxl.Workbook, table: TableModel, sheet_name: str, *, cancel=None) -> None:
    """
    将单个表格写入新工作表。
    步骤：
    1. 创建工作表
    2. 设置列宽：pt_to_excel_width()
    3. 按表头和数据区设置统一字号与行高
    4. 写入单元格值和数字格式
    5. 应用 merge_cells (当 col_span > 1 或 row_span > 1)
    6. 应用样式 (字体, 填充, 对齐, 边框)
    """
    ws = wb.create_sheet(title=sheet_name)
    
    # 2. 设置列宽
    if table.col_widths:
        for col_idx, width_pt in enumerate(table.col_widths, start=1):
            col_letter = get_column_letter(col_idx)
            ws.column_dimensions[col_letter].width = pt_to_excel_width(width_pt)
            
    _write_cells(ws, table, enable_filter=True, cancel=cancel)


def _write_cells(ws, table: TableModel, *, row_offset: int = 0, enable_filter=False, scan_grid=False,
                 columns: list[int] | None = None, rows: list[int] | None = None, cancel=None) -> None:
    """Write native table cells to their own sheet or a page's shared column grid."""
    # Check before openpyxl replaces covered cells with empty placeholders.
    occupied = set()
    
    # 支持扁平 CellModel 列表或二维列表
    cell_list: list[CellModel] = []
    if table.cells:
        if isinstance(table.cells[0], (list, tuple)):
            for r_i, r_list in enumerate(table.cells):
                for c_i, c_obj in enumerate(r_list):
                    if c_obj is not None:
                        cell_list.append(c_obj)
        else:
            cell_list = table.cells

    structure = table_structure(table, cell_list)
    header_rows = structure.header_rows
    if header_rows:
        header_colours = Counter((c.style.fill_color, c.style.font_color) for c in cell_list if c.row == 0 and c.text)
        header_fill, header_ink = header_colours.most_common(1)[0][0]
    sizes = [cell.style.font_size for cell in cell_list if cell.text and cell.style.font_size
             and cell.row >= header_rows]
    body_size = max(9, min(12, round(median(sizes) * 2) / 2)) if sizes else 10
    body_height = max(16, min(26, median(table.row_heights[header_rows:] or [16])), body_size * 1.5)
    header_height = max(body_height, (body_size + 1) * 1.5)
    row_heights = [header_height if i < header_rows else body_height for i in range(table.row_count)]
    for cell_model in cell_list:
        check_cancel(cancel)
        row_idx = rows[cell_model.row] if rows else cell_model.row + 1 + row_offset
        col_idx = columns[cell_model.col] if columns else cell_model.col + 1
        
        end_col = (columns[cell_model.col + cell_model.col_span] - 1 if columns
                   else col_idx + cell_model.col_span - 1)
        end_row = (rows[cell_model.row + cell_model.row_span] - 1 if rows
                   else row_idx + cell_model.row_span - 1)
        val = cell_model.value if cell_model.value is not None else cell_model.text
        if (row_idx, col_idx) in occupied and not cell_model.text and val == "" and (
                cell_model.row_span == cell_model.col_span == 1):
            continue  # Empty placeholder under a merged heading.
        if end_row < row_idx or end_col < col_idx:
            raise ValueError(f'{ws.title}的表格行列无法完整映射，未保存 Excel。')
        if end_col > col_idx or end_row > row_idx or val != "" or cell_model.text:
            for r in range(row_idx, end_row + 1):
                for c in range(col_idx, end_col + 1):
                    if (r, c) in occupied:
                        raise ValueError(f'{ws.title}的表格合并区域冲突，未保存 Excel。')
                    occupied.add((r, c))

        cell = ws.cell(row=row_idx, column=col_idx)
        # 4. 写入值和数字格式
        if val != "":
            cell.value = val
            if isinstance(val, str):
                # PDF 原文不是 Excel 公式（也包括 #N/A 等错误字面量）。
                cell.data_type = "s"
            
        if cell_model.number_format:
            cell.number_format = cell_model.number_format
            
        # 6. 应用样式
        header = cell_model.row < header_rows
        size = body_size + 1 if header else body_size
        style = replace(cell_model.style, font_name='微软雅黑', font_size=size,
                        bold=header or cell_model.row == structure.total_row, italic=False,
                        horizontal=structure.alignment(cell_model), vertical='center')
        if table.detection_strategy == 'period_grid':
            style = replace(style, horizontal=cell_model.style.horizontal)
        if table.detection_strategy == 'measured_grid' and not header:
            # Tall merged labels often start with their first record. A right-aligned
            # code beside a left-aligned date can also look like one long number.
            style = replace(style, horizontal=cell_model.style.horizontal or style.horizontal,
                            vertical=cell_model.style.vertical if cell_model.row_span > 1 else 'center')
        if header and not scan_grid:
            style = replace(style, fill_color=header_fill or '#E8EEF3', font_color=header_ink or '#253347')
        _apply_style(cell, style, rule_color='424242' if scan_grid else None)
        if cell_model.text:
            width = sum(table.col_widths[cell_model.col:cell_model.col + cell_model.col_span])
            lengths = [sum(1 if east_asian_width(ch) in 'WF' else .53 for ch in line)
                       for line in cell_model.text.splitlines()]
            if columns is None and cell_model.col_span == 1 and isinstance(val, (int, float, date)):
                dimension = ws.column_dimensions[get_column_letter(col_idx)]
                required_width = min(255, pt_to_excel_width(max(lengths) * size * 1.15 + 8))
                dimension.width = max(dimension.width, required_width)
                width = max(width, dimension.width * 5.625)
            if width:
                lines = sum(max(1, ceil(length * size / max(1, width - 4))) for length in lengths)
                required = (lines * size * 1.42 + 2) / cell_model.row_span
                for r in range(cell_model.row, min(table.row_count, cell_model.row + cell_model.row_span)):
                    row_heights[r] = max(row_heights[r], required)
            
        # 5. 处理合并单元格
        if end_row > row_idx or end_col > col_idx:
            ws.merge_cells(
                start_row=row_idx,
                start_column=col_idx,
                end_row=end_row,
                end_column=end_col
            )
            
    for index in range(table.row_count):
        height = row_heights[index]
        first = rows[index] if rows else row_offset + index + 1
        stop = rows[index + 1] if rows else first + 1
        for sheet_row in range(first, stop):
            ws.row_dimensions[sheet_row].height = min(409, ceil(height / (stop - first)))
    if enable_filter and structure.filterable:
        ws.auto_filter.ref = f'A{row_offset + 1}:{get_column_letter(table.col_count)}{row_offset + structure.last_record + 1}'
        if row_offset == 0:
            ws.freeze_panes = 'A2'

def pt_to_excel_width(pt: float) -> float:
    """
    将 PDF 磅值转换为 Excel 列宽单位。
    Excel 宽度 = 默认字体 (Calibri 11pt) 下 '0' 字符的个数。
    经验值: 96 DPI 下 1 Excel 单位 ≈ 5.625 pt。
    """
    return max(1.0, pt / 5.625)

def _clean_sheet_name(name: str) -> str:
    """清理 Excel 工作表名称（最大 31 个字符，不允许特殊字符）"""
    return re.sub(r'[\[\]:*?/\\]', '_', name)[:31]

def _sheet_name(index: int, table: TableModel, total: int) -> str:
    """
    生成唯一的工作表名称。
    如果 total == 1: 返回 'Sheet1'
    否则: 返回 'Page{page_no}_Table{n}' (兼容 Excel 最大长度 31)
    """
    if total == 1:
        return "Sheet1"
    
    page_no = getattr(table, 'page_no', None) or getattr(table, 'page_number', None) or 1
    name = f"Page{page_no}_Table{index}"
    return _clean_sheet_name(name)

def _color_hex_to_excel(hex_color: str | None) -> str | None:
    """转换颜色：从 '#FF0000' 到 openpyxl 的 'FF0000'"""
    if not hex_color:
        return None
    return hex_color.lstrip('#')

def _apply_style(cell, style: CellStyle, *, rule_color=None) -> None:
    """
    将 CellStyle 应用于 openpyxl 单元格。
    映射:
    - font_name/size/bold/italic/color → Font()
    - fill_color → PatternFill(start_color=..., fill_type='solid')
    - horizontal/vertical → Alignment()
    - border_* → Border(Side(...))
    """
    if not style:
        return
        
    # 字体
    font_kwargs = {}
    if style.font_name:
        font_kwargs['name'] = style.font_name
    if style.font_size:
        font_kwargs['size'] = style.font_size
    if style.bold is not None:
        font_kwargs['bold'] = style.bold
    if style.italic is not None:
        font_kwargs['italic'] = style.italic
    if style.font_color:
        color = _color_hex_to_excel(style.font_color)
        if color:
            font_kwargs['color'] = color
            
    if font_kwargs:
        cell.font = Font(**font_kwargs)
        
    # 填充
    if style.fill_color:
        color = _color_hex_to_excel(style.fill_color)
        if color:
            cell.fill = PatternFill(start_color=color, end_color=color, fill_type='solid')
            
    # 对齐方式
    align_kwargs = {}
    if style.horizontal_alignment:
        align_kwargs['horizontal'] = style.horizontal_alignment
    if style.vertical_alignment:
        align_kwargs['vertical'] = style.vertical_alignment
    if align_kwargs:
        cell.alignment = Alignment(wrap_text=True, **align_kwargs)
        
    # 边框
    border_kwargs = {}
    if style.border_left:
        border_kwargs['left'] = _side(style.border_left, rule_color)
    if style.border_right:
        border_kwargs['right'] = _side(style.border_right, rule_color)
    if style.border_top:
        border_kwargs['top'] = _side(style.border_top, rule_color)
    if style.border_bottom:
        border_kwargs['bottom'] = _side(style.border_bottom, rule_color)
        
    if border_kwargs:
        cell.border = Border(**border_kwargs)

def _side(style: str | None, color: str | None = None) -> Side:
    """将边框样式字符串转换为 openpyxl Side。"""
    if not style:
        return Side(style=None)
        
    color_val = _color_hex_to_excel(color or ('A5B4C3' if style == 'thin' else None))
    side_kwargs = {'style': style}
    if color_val:
        side_kwargs['color'] = color_val
        
    return Side(**side_kwargs)
