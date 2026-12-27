"""Source measurements for single-column editable Chinese scans."""
from __future__ import annotations

import re
from statistics import median
from xml.etree import ElementTree as ET

from app.ocr.word_export import W, SCAN_LINE_FACTOR, element

_NS = '{' + W + '}'


def mark_letterhead(page, items):
    """Confirm a broad red separator in the actual gap below the heading or reference number."""
    if not items or items[0].get('scan_style') != 'ScanTitle':
        return
    first = items[0]
    colour = (first.get('colour') or '').lstrip('#')
    if not re.fullmatch('[0-9a-fA-F]{6}', colour):
        return
    red, green, blue = bytes.fromhex(colour)
    if red - max(green, blue) < 45 or first['line_count'] != 1:
        return
    first['letterhead'] = True
    if len(items) < 2 or items[1]['kind'] != 'text':
        return  # The rule may already be preserved as a small picture.
    import pymupdf as fitz
    from PIL import Image, ImageChops, ImageFilter

    # A reference number is often centred between a red masthead and a rule.
    for item, following in zip(items[:2], items[1:3]):
        if item.get('line_count') != 1 or following['kind'] != 'text':
            break
        top, bottom = item['bbox'][3], following['bbox'][1]
        if bottom <= top:
            continue
        clip = fitz.Rect(0, top, page.rect.width, bottom)
        pix = page.get_pixmap(clip=clip, colorspace=fitz.csRGB, annots=False)
        if pix.width < 10 or pix.height < 2:
            continue
        r, g, b = Image.frombytes('RGB', (pix.width, pix.height), pix.samples).split()
        mask = ImageChops.subtract(r, ImageChops.lighter(g, b)).point(lambda x: 255 if x > 24 else 0)
        rows = mask.filter(ImageFilter.MaxFilter(5)).resize((1, pix.height), Image.Resampling.BOX).tobytes()
        if max(rows) > 140:
            item['rule_gap'] = min(24, max(2, rows.index(max(rows))))
            break


def body_pitch(layout, body_size):
    """Estimate line advance only where multiple lines of Chinese prose supply evidence."""
    if body_size < 12 or any(item['kind'] == 'table' or len(item.get('column_bounds', ())) > 1
                             or item.get('column_count', 1) > 1
                             or item['kind'] == 'image' and item['bbox'][3] - item['bbox'][1] > 3*body_size
                             for item in layout):
        return None
    pitches = []
    for item in layout:
        if item['kind'] != 'text' or not item.get('scanned') or item['line_count'] < 2:
            continue
        if len(re.findall(r'[\u4e00-\u9fff]', item['text'])) < .55 * len(item['text']):
            continue
        lines = item['line_count']
        height = item['bbox'][3] - item['bbox'][1]
        # The first and last OCR lines omit part of the inter-line whitespace.
        advance = (height - item['size'] * 1.35) / (lines - 1)
        if body_size * 1.5 < advance < body_size * 2.65:
            pitches.extend([advance] * lines)
    if len(pitches) >= 4:
        return median(pitches)


def format_scan_paragraph(node, item, style, size, pitch, line_multiple, available):
    """Keep the original runs editable. Only paragraph and run properties change."""
    props = node.find(_NS + 'pPr')
    if item.get('rule_gap'):
        border = props.find(_NS + 'pBdr')
        if border is None:
            border = ET.Element(_NS + 'pBdr')
            anchor = next(child for child in props if child.tag in (_NS+'shd', _NS+'tabs', _NS+'autoSpaceDE'))
            props.insert(list(props).index(anchor), border)
        bottom = border.find(_NS + 'bottom')
        if bottom is None:
            bottom = element(border, 'bottom')
        bottom.attrib.update({_NS+'val': 'single', _NS+'sz': '10', _NS+'color': 'B51F22',
                              _NS+'space': str(round(item['rule_gap']))})
    if item.get('letterhead'):
        text_width = item['bbox'][2] - item['bbox'][0]
        runs = node.findall(_NS + 'r')
        if len(runs) == 1 and text_width > size * len(item['text']) * 1.1:
            run = runs[0].find(_NS + 'rPr')
            element(run, 'fitText', val=round(min(available, text_width) * 20))
        return
    if not pitch or style != 'ScanBody' or item.get('tab_stops') or item.get('fill_colour'):
        return
    spacing = props.find(_NS + 'spacing')
    lines = item['line_count']
    if lines >= 3:
        block = (item['bbox'][3] - item['bbox'][1] - item['size'] * 1.35) / (lines - 1)
        # Different parts of a notice may use different line spacing.
        if pitch * .82 < block < pitch * 1.2:
            pitch = block
    advance = min(pitch, size * SCAN_LINE_FACTOR * line_multiple)
    spacing.set(_NS + 'lineRule', 'atLeast')
    spacing.set(_NS + 'line', str(round(advance * 20)))
    if lines >= 3 and item.get('last_line_box'):
        # Estimate the missing inter-character space from the measured full
        # lines and the shorter final line, leaving slack for punctuation.
        last = item['last_line_box']
        width = item['bbox'][2] - item['bbox'][0]
        extent = width * (lines - 1) + last[2] - last[0] - item.get('first_line_indent', 0)
        units = sum(1 if ord(c) > 127 else .55 for c in item['text'])
        extra = (extent - units * size) / max(1, len(item['text']))
        if 0 < extra < size * .25:
            for run in node.findall(_NS + 'r'):
                props = run.find(_NS + 'rPr')
                if props is not None:
                    element(props, 'spacing', val=round(extra * 14))
    if item['line_count'] == 1 and re.match(r'^(?:[一二三四五六七八九十]+、|[（(][一二三四五六七八九十]+[）)])', item['text']):
        for run in node.findall(_NS + 'r'):
            attrs = run.find(_NS + 'rPr')
            if attrs is not None:
                face = ET.Element(_NS + 'rFonts', {_NS + 'eastAsia': '黑体'})
                attrs.insert(0, face)
