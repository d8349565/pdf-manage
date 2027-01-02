"""Place an editable stamp group or write its appearance into the page content."""
import base64
import io
import json
import math
from datetime import date
from functools import lru_cache

import pymupdf as p

from app.i18n import tr
from app.output import check_cancel
from app.pdfimages import validate_image
from app.workspace import PageEdit

SEAM_DATA = 'ZhiXuSeam'
SEAM_ASSET = 'ZhiXuSeamAsset'
DATE_FORMATS = ('cn', 'dash', 'dot')


def date_label(iso_date, style):
    """Always use the confirmed calendar day, including when replaying an old edit."""
    try:
        day = date.fromisoformat(iso_date)
    except (ValueError, TypeError):
        raise ValueError(tr('盖章日期无效。')) from None
    if day.isoformat() != iso_date or style not in DATE_FORMATS:
        raise ValueError(tr('盖章日期无效。'))
    if style == 'cn':
        return f'{day.year}年{day.month}月{day.day}日'
    return iso_date if style == 'dash' else iso_date.replace('-', '.')


def stamp_date(options):
    if 'date' not in options:
        return ''
    if options.get('mode') != 'per_page' or options.get('date_position') not in ('below', 'right'):
        raise ValueError(tr('盖章日期无效。'))
    return date_label(options['date'], options.get('date_format'))


@lru_cache(maxsize=16)
def date_strip(text):
    """Use one high-resolution transparent date for the preview and the PDF appearance."""
    from PIL import Image, ImageDraw, ImageFont
    from app.pdfedits import cjk_font_buffer
    from app.systemfonts import installed_font_buffer
    try:
        font = ImageFont.truetype(io.BytesIO(installed_font_buffer('SimSun') or cjk_font_buffer()), 128)
    except OSError:
        font = ImageFont.truetype(io.BytesIO(cjk_font_buffer()), 128)
    left, top, right, bottom = font.getbbox(text)
    image = Image.new('RGBA', (right - left + 4, bottom - top + 4))
    ImageDraw.Draw(image).text((2 - left, 2 - top), text, font=font, fill=(28, 28, 28, 255))
    stream = io.BytesIO()
    image.save(stream, 'PNG', compress_level=1)
    return stream.getvalue(), image.width / image.height


def stamp_layout(width, height, text='', position='below'):
    """Keep the original stamp size. Only the combined bounds include the date."""
    if not text:
        return width, height, None
    aspect = date_strip(text)[1]
    h = min(width * .115, height * .245, width * .94 / aspect)
    w, gap, inset = h * aspect, h * .55, h * .15
    if position == 'right':
        x, y = width + gap, (height - h) / 2
        return x + w + inset, height, p.Rect(x, y, x + w, y + h)
    x, y = (width - w) / 2, height + gap
    return width, y + h + inset, p.Rect(x, y, x + w, y + h)


def _unit(number):
    return isinstance(number, (int, float)) and math.isfinite(number) and -1e-6 <= number <= 1 + 1e-6


def settings(page, annot):
    kind, value = page.parent.xref_get_key(annot.xref, SEAM_DATA)
    if kind != 'string':
        return None
    value = json.loads(value)
    placement = value.get('placement', 'edge') if isinstance(value, dict) else None
    mode = value.get('mode', 'seam') if isinstance(value, dict) else None
    numbers = ('width', 'height', 'rotation') if placement == 'free' else ('width', 'height', 'position', 'rotation')
    if (not isinstance(value, dict) or value.get('version') != 1
            or not isinstance(value.get('group'), str) or not 1 <= len(value['group']) <= 128
            or not all(isinstance(value.get(key), (int, float)) and math.isfinite(value[key]) for key in numbers)
            or value['width'] <= 0 or value['height'] <= 0
            or placement not in ('edge', 'free')
            or mode not in ('seam', 'per_page')
            or not isinstance(value.get('remove_white', False), bool)
            or not isinstance(value.get('count'), int)
            or not (1 if mode == 'per_page' else 2) <= value['count'] <= 10000
            or not isinstance(value.get('ordinal'), int) or not 0 <= value['ordinal'] < value['count']
            or placement == 'edge' and (not _unit(value.get('position')) or value.get('edge') not in ('left', 'right', 'top', 'bottom'))
            or placement == 'free' and (mode != 'per_page' or not _unit(value.get('x')) or not _unit(value.get('y')))):
        raise ValueError('骑缝章信息无法读取，请先撤销当前操作或使用原文件。')
    stamp_date(value)
    return value


def edge_travel(edge, position):
    """Legacy edge placement as free travel fractions, identical on every page size."""
    if edge == 'left':
        return 0.0, float(position)
    if edge == 'right':
        return 1.0, float(position)
    if edge == 'top':
        return float(position), 0.0
    if edge == 'bottom':
        return float(position), 1.0
    raise ValueError(tr('盖章方式、尺寸、页数或位置无效；骑缝章至少选择两页，每页完整盖章至少选择一页。'))


def free_rect(width, height, x, y, page_width, page_height):
    """Top-left travel: 0 is flush to the top or left, 1 is flush to the bottom or right."""
    if (not all(math.isfinite(v) for v in (width, height, x, y, page_width, page_height))
            or width <= 0 or height <= 0 or page_width <= 0 or page_height <= 0
            or not _unit(x) or not _unit(y)):
        raise ValueError(tr('盖章方式、尺寸、页数或位置无效；骑缝章至少选择两页，每页完整盖章至少选择一页。'))
    if width > page_width + .001 or height > page_height + .001:
        raise ValueError(tr('印章超出所选页面，请缩小印章尺寸。'))
    x, y = min(1.0, max(0.0, float(x))), min(1.0, max(0.0, float(y)))
    left, top = (page_width - width) * x, (page_height - height) * y
    return p.Rect(left, top, left + width, top + height)


def page_delta(dx_px, dy_px, paper_width, paper_height, page_width, page_height):
    """Widget deltas and the paper rectangle share logical pixels, so display scale cancels out."""
    if paper_width <= 0 or paper_height <= 0:
        return 0.0, 0.0
    return dx_px / paper_width * page_width, dy_px / paper_height * page_height


def move_travel(x, y, dx_pt, dy_pt, page_width, page_height, width, height):
    span_x, span_y = page_width - width, page_height - height
    nx = x if span_x <= 1e-6 else min(1.0, max(0.0, x + dx_pt / span_x))
    ny = y if span_y <= 1e-6 else min(1.0, max(0.0, y + dy_pt / span_y))
    return nx, ny


def resize_delta(dx, dy, aspect):
    """Width change for a bottom-right drag that keeps the stamp's aspect ratio.

    With the top-left fixed, the corner can only travel along (1, aspect).
    Projecting the pointer movement onto that diagonal uses both axes, so a
    mostly downward drag still changes the size.
    """
    if not math.isfinite(aspect) or aspect <= 0 or not all(math.isfinite(v) for v in (dx, dy)):
        raise ValueError(tr('盖章方式、尺寸、页数或位置无效；骑缝章至少选择两页，每页完整盖章至少选择一页。'))
    return (dx + dy * aspect) / (1.0 + aspect * aspect)


def resize_travel(x, y, width, height, delta_pt, page_width, page_height, aspect, *, minimum, maximum):
    """Resize from the bottom-right and keep the top-left point of the stamp fixed."""
    if not math.isfinite(aspect) or aspect <= 0 or not math.isfinite(delta_pt) or minimum <= 0 or maximum < minimum:
        raise ValueError(tr('盖章方式、尺寸、页数或位置无效；骑缝章至少选择两页，每页完整盖章至少选择一页。'))
    new_width = min(max(width + delta_pt, minimum), maximum, page_width, page_height / aspect)
    new_height = new_width * aspect
    left = min(max(0.0, (page_width - width) * x), max(0.0, page_width - new_width))
    top = min(max(0.0, (page_height - height) * y), max(0.0, page_height - new_height))
    span_x, span_y = page_width - new_width, page_height - new_height
    return (0.0 if span_x <= 1e-6 else left / span_x,
            0.0 if span_y <= 1e-6 else top / span_y, new_width, new_height)


def remove_white_background(image):
    """Fade near-white paper while preserving ink colors and existing transparency."""
    from PIL import ImageChops

    rgba = image.convert('RGBA')
    # All three channels must be light. Saturated red and blue stay opaque.
    lightness = ImageChops.darker(rgba.getchannel('R'), rgba.getchannel('G'))
    lightness = ImageChops.darker(lightness, rgba.getchannel('B'))
    coverage = lightness.point(lambda level: (245 - level) * 255 / 50)
    alpha = ImageChops.multiply(rgba.getchannel('A'), coverage)
    if alpha.getbbox() is None:
        raise ValueError(tr('去白底后印章为空，请取消勾选。'))
    rgba.putalpha(alpha)
    return rgba


@lru_cache(maxsize=2)
def image_pdf(encoded, remove_white=False, text='', position='below'):
    data = base64.b64decode(encoded, validate=True)
    width, height = validate_image(data)
    if remove_white:
        from PIL import Image

        # The PDF appearance uses the full resolution. SEAM_ASSET keeps the
        # original so the user can turn the effect off after reopening the PDF.
        png = io.BytesIO()
        with Image.open(io.BytesIO(data)) as source:
            remove_white_background(source).save(png, format='PNG', compress_level=1)
        data = png.getvalue()
    with p.open() as doc:
        full_w, full_h, date_box = stamp_layout(width, height, text, position)
        page = doc.new_page(width=full_w, height=full_h)
        page.insert_image(p.Rect(0, 0, width, height), stream=data)
        if date_box is not None:
            page.insert_image(date_box, stream=date_strip(text)[0])
        return doc.tobytes(), full_w, full_h


def slice_rect(width, height, count, ordinal, edge, position, page_width, page_height, *, mode='seam',
               placement='edge', x=None, y=None):
    if (not all(math.isfinite(v) for v in (width, height, position, page_width, page_height))
            or width <= 0 or height <= 0 or page_width <= 0 or page_height <= 0 or not _unit(position)
            or mode not in ('seam', 'per_page') or placement not in ('edge', 'free')
            or not isinstance(count, int) or not (1 if mode == 'per_page' else 2) <= count <= 10000
            or not isinstance(ordinal, int) or not 0 <= ordinal < count
            or placement == 'edge' and edge not in ('left', 'right', 'top', 'bottom')
            or placement == 'free' and (mode != 'per_page' or not _unit(x) or not _unit(y))):
        raise ValueError(tr('盖章方式、尺寸、页数或位置无效；骑缝章至少选择两页，每页完整盖章至少选择一页。'))
    if placement == 'free':
        return free_rect(width, height, x, y, page_width, page_height), (0, 0, 1, 1)
    if mode == 'per_page':
        count, ordinal = 1, 0
    vertical = edge in ('left', 'right')
    w, h = (width / count, height) if vertical else (width, height / count)
    if w > page_width + .001 or h > page_height + .001:
        raise ValueError(tr('印章超出所选页面，请缩小印章尺寸。'))
    x = (page_width - w if edge == 'right' else 0) if vertical else (page_width - w) * position
    y = (page_height - h) * position if vertical else (page_height - h if edge == 'bottom' else 0)
    clip = (ordinal / count, 0, (ordinal + 1) / count, 1) if vertical else (0, ordinal / count, 1, (ordinal + 1) / count)
    return p.Rect(x, y, x + w, y + h), clip


def apply_seam(page, edit):
    from app.pdfmarks import set_appearance
    group = edit.annotation_id
    existing = [annot for annot in page.annots() or () if (settings(page, annot) or {}).get('group') == group]
    for annot in existing:
        page.delete_annot(annot)
    if edit.kind == 'seam_remove':
        return
    options = dict(edit.details)
    text, position = stamp_date(options), options.get('date_position', 'below')
    data, iw, ih = image_pdf(options['image'], options.get('remove_white', False), text, position)
    width, height, _ = stamp_layout(options['width'], options['height'], text, position)
    rotation = page.rotation
    try:
        page.set_rotation(options['rotation'])
        area, clip = slice_rect(width, height, options['count'],
            options['ordinal'], options.get('edge', 'right'), options.get('position', .5),
            page.rect.width, page.rect.height, mode=options.get('mode', 'seam'),
            placement=options.get('placement', 'edge'), x=options.get('x'), y=options.get('y'))
        area *= page.derotation_matrix
        clip = p.Rect(clip)
        clip = p.Rect(clip.x0 * iw, clip.y0 * ih, clip.x1 * iw, clip.y1 * ih)
        with p.open(stream=data, filetype='pdf') as source, p.open() as appearance:
            if options.get('fixed'):
                # Only this group becomes page content. Do not retain an editable
                # annotation or a second copy of the original stamp asset.
                page.set_rotation(0)
                page.show_pdf_page(area, source, 0, clip=clip, rotate=options['rotation'])
                return
            target = appearance.new_page(width=area.width, height=area.height)
            target.show_pdf_page(target.rect, source, 0, clip=clip, rotate=page.rotation)
            annot = page.add_stamp_annot(area)
            if annot.set_rect(area) is False:
                raise ValueError('无法放置骑缝章，本次未修改页面。')
            if options.get('mode') == 'per_page':
                if options.get('count') == 1:
                    annot.set_info(title='纸序 PDF 盖章', content='单页盖章')
                else:
                    annot.set_info(title='纸序 PDF 每页盖章',
                                   content=f'每页完整盖章 · 第 {options["ordinal"] + 1}/{options["count"]} 页')
            else:
                annot.set_info(title='纸序 PDF 骑缝章', content=f'骑缝章 · 第 {options["ordinal"] + 1}/{options["count"]} 片')
            doc = page.parent
            doc.xref_set_key(annot.xref, 'NM', p.get_pdf_str(f'{group}-{options["ordinal"]}'))
            metadata = {key: value for key, value in options.items() if key != 'image'}
            metadata.update(version=1, group=group)
            doc.xref_set_key(annot.xref, SEAM_DATA, p.get_pdf_str(json.dumps(metadata)))
            # Keep the imported PNG/JPEG asset, including its alpha channel,
            # available for editing after saving without the original file path.
            assets = getattr(doc, '_zhixu_seam_assets', None)
            if assets is None:
                assets = doc._zhixu_seam_assets = {}
            asset = assets.get(options['image'])
            if asset is None:
                asset = doc.get_new_xref()
                doc.update_object(asset, '<<>>')
                doc.update_stream(asset, base64.b64decode(options['image'], validate=True))
                assets[options['image']] = asset
            doc.xref_set_key(annot.xref, SEAM_ASSET, f'{asset} 0 R')
            set_appearance(page, annot, appearance)
    finally:
        page.set_rotation(rotation)


def list_groups(store, pages, progress=None, cancel=None):
    groups = {}
    for index, ref in enumerate(pages):
        check_cancel(cancel)
        with store._render_page(ref, cancel) as page:
            for annot in page.annots() or ():
                value = settings(page, annot)
                if value is None:
                    continue
                group = value['group']
                if group not in groups:
                    kind, asset = page.parent.xref_get_key(annot.xref, SEAM_ASSET)
                    if kind != 'xref':
                        raise ValueError('骑缝章图片缺失，无法调整。')
                    data = page.parent.xref_stream(int(asset.split()[0]))
                    validate_image(data)
                    groups[group] = dict(value, image=base64.b64encode(data).decode('ascii'), members=[])
                groups[group]['members'].append(index)
        if progress:
            progress(index + 1, len(pages), '正在查找已有印章')
    return groups


def prepare_group(store, pages, indices, options, group, *, previous=(), remove=False, progress=None, cancel=None):
    indices = sorted(set(indices))
    ordinals = {row: index for index, row in enumerate(indices)}
    if not remove:
        if not indices:
            raise ValueError('至少选择一页。')
        if options.get('mode', 'seam') != 'per_page' and len(indices) < 2:
            raise ValueError('骑缝章需要至少两页；单页请使用“单页盖章”。')
    changes = {}
    targets = sorted(set(previous) | set(indices))
    for step, row in enumerate(targets):
        check_cancel(cancel)
        ref = pages[row]
        store.require_operation([ref], 'content_edit')
        if row in ordinals and not remove:
            details = dict(options, count=len(indices), ordinal=ordinals[row],
                           rotation=(store.source_rotation(ref) + ref.rotation) % 360)
            edit = PageEdit('seam_stamp', annotation_id=group, details=tuple(details.items()))
        else:
            edit = PageEdit('seam_remove', annotation_id=group)
        candidate = ref.edited(edit)
        with store._render_page(candidate, cancel):
            pass
        changes[row] = candidate
        if progress:
            progress(step + 1, len(targets), f'已准备 {step + 1} / {len(targets)} 页')
    check_cancel(cancel)
    return changes
