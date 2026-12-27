"""Write page content to one shared XY grid, retaining spatial rows and columns."""
from io import BytesIO
from math import ceil

from openpyxl.drawing.image import Image
from PIL import Image as RasterImage, ImageChops
from openpyxl.drawing.spreadsheet_drawing import OneCellAnchor, AnchorMarker
from openpyxl.drawing.xdr import XDRPositiveSize2D
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from app.pdf2excel.excel_builder import _write_cells
from app.pdf2excel.detector import EPSILON
from app.output import check_cancel


def _table_edges(table, vertical=False):
    start,end=(table.bbox[1],table.bbox[3]) if vertical else (table.bbox[0],table.bbox[2])
    count=table.row_count if vertical else table.col_count
    widths=table.row_heights if vertical else table.col_widths
    edges=[start]
    for width in widths or [(end-start)/count]*count:
        edges.append(edges[-1]+width)
    return edges


def _edges(values):
    groups=[]
    for value in sorted(values):
        if groups and value-groups[-1][0]<=EPSILON:
            groups[-1].append(value)
        else:
            groups.append([value])
    return [sum(group)/len(group) for group in groups]


def _grid(page, vertical=False):
    values=[] if vertical else [0.0,page['width']]
    for item in page['items']:
        if item['kind']=='table':
            values.extend(_table_edges(item['table'],vertical))
        else:
            values.extend(item['bbox'][1::2] if vertical else item['bbox'][::2])
    return _edges(values)


def _nearest(edges,value):
    return min(range(len(edges)),key=lambda index:abs(edges[index]-value))


def _backgrounds(page, cancel=None):
    """Transfer evidenced table tint to cells; residual paper must not cover text."""
    owners=[]
    for item in page['items']:
        check_cancel(cancel)
        if item['kind']=='text' and item.get('fill_colour'):
            owners.append((item['bbox'],item['fill_colour']))
        elif item['kind']=='table':
            owners.extend((cell.bbox,cell.style.fill_color) for cell in item['table'].cells if cell.style.fill_color)
    output=[]; fills=[]
    for item in page['items']:
        check_cancel(cancel)
        if item['kind']!='image' or item.get('image_role')!='background':
            output.append(item); continue
        image=RasterImage.open(BytesIO(item['data'])).convert('RGBA')
        width,height=image.size
        red,green,blue,_=image.split()
        left,top,right,bottom=item['bbox']; sx=(right-left)/width; sy=(bottom-top)/height
        for colour in {colour for _,colour in owners}:
            check_cancel(cancel)
            rgb=tuple(int(colour.lstrip('#')[offset:offset+2],16) for offset in (0,2,4))
            # Pillow applies these masks in native code. Keep byte-sized masks,
            # rather than a Python tuple and index list for every image pixel.
            mask=image.getchannel('A').point([0]+[255]*255)
            for channel,target in zip((red,green,blue),rgb):
                check_cancel(cancel)
                mask=ImageChops.multiply(mask,channel.point([255 if abs(value-target)<=16 else 0 for value in range(256)]))
            start=None; run_left=width; run_right=0
            for y in range(height+1):
                if y%32==0:
                    check_cancel(cancel)
                row=mask.crop((0,y,width,y+1)).tobytes() if y<height else b''
                if row.count(255)>=width*.3:
                    if start is None:start=y
                    run_left=min(run_left,row.find(b'\xff'))
                    run_right=max(run_right,row.rfind(b'\xff')+1)
                elif start is not None:
                    box=(left+run_left*sx,top+start*sy,left+run_right*sx,top+y*sy)
                    if any(value==colour and area[0]<box[2] and area[2]>box[0] and area[1]<box[3] and area[3]>box[1]
                           for area,value in owners):
                        fills.append(dict(kind='fill',bbox=box,colour=colour))
                        image.paste((0,0,0,0),(0,start,width,y),mask.crop((0,start,width,y)))
                    start=None; run_left=width; run_right=0
        white=red.point([255 if value>240 else 0 for value in range(256)])
        for channel in (green,blue):
            check_cancel(cancel)
            white=ImageChops.multiply(white,channel.point([255 if value>240 else 0 for value in range(256)]))
        image.paste((0,0,0,0),(0,0,width,height),white)
        check_cancel(cancel)
        stream=BytesIO(); image.save(stream,format='PNG')
        output.append(dict(item,data=stream.getvalue()))
    return dict(page,items=[*fills,*output])


def add_sheet_image(ws, data, row, column, width, height, *, offset_x=0, offset_y=0):
    image = Image(BytesIO(data))
    image.width, image.height = width * 4 / 3, height * 4 / 3
    image.anchor = OneCellAnchor(
        _from=AnchorMarker(col=column - 1, row=row - 1, colOff=round(offset_x * 12700), rowOff=round(offset_y * 12700)),
        ext=XDRPositiveSize2D(cx=round(width * 12700), cy=round(height * 12700)))
    ws.add_image(image)


def _merge_text_regions(ws, regions, tables, cancel):
    """Allocate only unoccupied grid space after all text anchors are known."""
    # Rightmost anchors first. For each shared row, the nearest anchor to
    # the right is a hard stop, even for a one-row overlap between lines.
    # Within one column, visit lower anchors first to stop vertical growth.
    next_column = {}
    for (column, row), (end_column, end_row) in sorted(regions.items(), reverse=True):
        check_cancel(cancel)
        for left, top, right, bottom in tables:
            if column > right or row > bottom or end_column < left or end_row < top:
                continue
            if column < left:
                end_column = left - 1
            else:
                end_row = top - 1
        for y in range(row, end_row + 1):
            limit = next_column.get(y)
            if limit == column:
                end_row = y - 1
                break
            if limit is not None:
                end_column = min(end_column, limit - 1)
            next_column[y] = column
        if end_column > column or end_row > row:
            ws.merge_cells(start_row=row, start_column=column,
                           end_row=end_row, end_column=end_column)


def _scan_directions(ws, directions):
    """Fit tilted scan labels after neighbouring anchors have limited their cells."""
    from math import cos, radians, sin
    from app.pdf2excel.scan_print import _advance

    tilted = {key: angle for key, angle in directions.items() if 3 <= abs(angle) <= 95}
    if not tilted:
        return
    bounds = {(r.min_col, r.min_row): (r.max_col, r.max_row) for r in ws.merged_cells.ranges}
    for (col, row), angle in directions.items():
        last, bottom = bounds.get((col, row), (col, row))
        cell = ws.cell(row, col)
        if cell.value is None or '\n' in cell.value:
            continue
        size = cell.font.sz
        length = sum(_advance(ch, size, cell.font.b) for ch in cell.value)
        columns = [ws.column_dimensions[get_column_letter(i)] for i in range(col, last + 1)]
        width = sum(c.width * 5.25 for c in columns)
        if (col, row) in tilted:
            # PDF Y increases downward. Excel stores clockwise 1..90 as 91..180.
            degrees = max(-90, min(90, round(angle)))
            rotation = -degrees if degrees < 0 else 90 + degrees
            min_width = size * 1.4 + 2 if abs(degrees) == 90 else 0
            theta = radians(abs(degrees))
            height = length * sin(theta) + size * 1.4 * cos(theta) + 4
            align = 'center' if abs(degrees) == 90 else 'left'
        else:
            if (abs(angle) >= 3 or width >= length / 2
                    or not any((last + 1, r) in tilted for r in range(row, bottom + 1))):
                continue
            rotation, align = 0, 'right'
            min_width, height = length + 5, size * 1.4 + 2
        if min_width > width:
            columns[-1].width += (min_width - width) / 5.25
        band = [ws.row_dimensions[r] for r in range(row, bottom + 1)]
        extra = ceil(height - sum(dim.height for dim in band))
        if extra > 0:
            band[-1].height = min(409, band[-1].height + extra)
        cell.alignment = Alignment(horizontal=align, vertical='center', textRotation=rotation,
                                   shrink_to_fit=False)


def write_page(wb,page, *, cancel=None, scanned=False):
    """Use geometry for placement; item iteration never determines the next row."""
    page=_backgrounds(page,cancel)
    xs=_grid(page); ys=_grid(page,True)
    last_column=max(1,len(xs)-1)
    ws=wb.create_sheet(title=f"第{page['page_no']}页")
    ws.sheet_view.showGridLines=False
    for column,(left,right) in enumerate(zip(xs,xs[1:]),start=1):
        ws.column_dimensions[get_column_letter(column)].width=max(.1,(right-left)/5.625)
    ws.merge_cells(start_row=1,start_column=1,end_row=1,end_column=last_column)
    header=ws.cell(1,1,f"PDF 第 {page['page_no']} 页")
    header.font=Font(name='微软雅黑',size=10,bold=True,color='5A6571')
    header.fill=PatternFill(fill_type='solid',fgColor='EEF1F4')
    header.alignment=Alignment(vertical='center')
    ws.row_dimensions[1].height=24
    ws.freeze_panes='A2'

    # Native table boundaries and all other objects share these row intervals.
    # Split only Excel's oversized rows; compress empty gaps, never content.
    rows=[2]
    for top,bottom in zip(ys,ys[1:]):
        check_cancel(cancel)
        occupied=any(item['bbox'][1]<bottom and item['bbox'][3]>top for item in page['items'])
        height=max(1,bottom-top) if occupied else min(24,max(1,bottom-top))
        count=max(1,ceil(height/200))
        for row in range(rows[-1],rows[-1]+count):
            ws.row_dimensions[row].height=height/count
        rows.append(rows[-1]+count)

    table_regions = []
    text_regions = {}
    directions = {}
    priority={'table':0,'fill':1,'text':2,'image':3}
    for item in sorted(page['items'],key=lambda item:(priority[item['kind']],item['bbox'][1],item['bbox'][0])):
        check_cancel(cancel)
        left,top,right,bottom=item['bbox']
        column=_nearest(xs,left)+1; end_column=max(column,_nearest(xs,right))
        start_y=_nearest(ys,top); end_y=max(start_y+1,_nearest(ys,bottom))
        end_y=min(len(rows)-1,end_y)
        row=rows[start_y]; end_row=max(row,rows[end_y]-1)
        if item['kind']=='table':
            table=item['table']
            columns=[_nearest(xs,edge)+1 for edge in _table_edges(table)]
            table_rows=[rows[_nearest(ys,edge)] for edge in _table_edges(table,True)]
            if any(columns[0] <= x1 and columns[-1] > x0 and
                   table_rows[0] <= y1 and table_rows[-1] > y0
                   for x0, y0, x1, y1 in table_regions):
                raise ValueError(f'{ws.title}的表格位置重叠，未保存 Excel。')
            table_regions.append((columns[0], table_rows[0], columns[-1]-1, table_rows[-1]-1))
            _write_cells(ws,table,columns=columns,rows=table_rows,cancel=cancel)
        elif item['kind']=='fill':
            fill=PatternFill(fill_type='solid',fgColor=item['colour'].lstrip('#'))
            for cell_row in ws.iter_rows(min_row=row,max_row=end_row,min_col=column,max_col=end_column):
                check_cancel(cancel)
                for cell in cell_row:cell.fill=fill
        elif item['kind']=='text':
            if any(x0 <= column <= x1 and y0 <= row <= y1
                   for x0, y0, x1, y1 in table_regions):
                raise ValueError(f'{ws.title}的文字与表格位置冲突，未保存 Excel。')
            # Glyph bounds are not a text container: allow the whitespace up
            # to the next field, while retaining the field's X/Y anchor.
            neighbours=[other['bbox'][0] for other in page['items'] if other is not item and other['kind'] in ('text','table')
                        and other['bbox'][0]>left+EPSILON and min(bottom,other['bbox'][3])-max(top,other['bbox'][1])>=min(bottom-top,other['bbox'][3]-other['bbox'][1])*.5]
            available=min(neighbours,default=page['width'])
            bands=[other['bbox'][2] for other in page['items'] if other['kind']=='fill'
                   and other['bbox'][0]<=left and other['bbox'][1]<=(top+bottom)/2<=other['bbox'][3]]
            if bands:
                available=min(available,min(bands))
            end_column=max(column,_nearest(xs,available))
            # OCR glyph boxes can overlap the following baseline. Containers
            # stop at the next field or table, so merges never consume its anchor.
            following=[other['bbox'][1] for other in page['items'] if other is not item and other['kind'] in ('text','table')
                       and other['bbox'][1]>top+EPSILON and min(available,other['bbox'][2])>max(left,other['bbox'][0])]
            if following:
                end_y=max(start_y+1,_nearest(ys,min(bottom,min(following))))
                end_row=max(row,rows[min(len(rows)-1,end_y)]-1)
            cell=ws.cell(row,column)
            text=item['text'].replace('\t','    ')
            # Retain both texts if a PDF genuinely overlays text in one grid
            # slot; do not overwrite earlier content while resolving overlaps.
            cell.value=(str(cell.value)+'\n'+text) if cell.value is not None else text
            cell.data_type='s'
            if scanned:
                directions[column, row] = item.get('angle', 0)
            cell.font=Font(name='微软雅黑',size=max(6,min(72,item.get('size',11))),bold=item.get('bold',False),
                           color=item.get('colour','000000').lstrip('#'))
            if item.get('fill_colour'):
                cell.fill=PatternFill(fill_type='solid',fgColor=item['fill_colour'].lstrip('#'))
            multiline='\n' in str(cell.value)
            cell.alignment=Alignment(wrap_text=multiline,shrink_to_fit=not multiline,vertical='center')
            # Combining text at the same anchor must produce only one merge.
            rightmost, lowest = text_regions.get((column, row), (column, row))
            text_regions[column, row] = max(end_column, rightmost), max(end_row, lowest)
        elif item['kind']=='image':
            add_sheet_image(ws, item['data'], row, column, right-left, bottom-top,
                            offset_x=max(0,left-xs[column-1]), offset_y=max(0,top-ys[start_y]))

    _merge_text_regions(ws, text_regions, table_regions, cancel)
    if directions:
        _scan_directions(ws, directions)
    # The first row identifies the worksheet in Excel. Keep it off the source print.
    first = 2 if scanned and rows[-1] > 2 else 1
    ws.print_area=f'A{first}:{get_column_letter(last_column)}{max(1,rows[-1]-1)}'
    ws.page_setup.orientation='landscape' if page['width']>page['height'] else 'portrait'
    if scanned:
        from app.pdf2excel.scan_print import fit_scan_page
        fit_scan_page(ws, (page['width'], page['height']))
    else:
        ws.print_title_rows='1:1'
        ws.page_setup.fitToWidth=1; ws.page_setup.fitToHeight=0
        ws.sheet_properties.pageSetUpPr.fitToPage=True
        ws.oddFooter.center.text=f"原 PDF 第 {page['page_no']} 页"
