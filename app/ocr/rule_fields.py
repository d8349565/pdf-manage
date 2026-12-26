"""Keep OCR padding and ambiguous glyph splits out of adjacent table cells."""
from dataclasses import replace
import re

import pymupdf as p
from PIL import Image, ImageChops

from app.ocr.spacing import _trim_field
from app.output import check_cancel


def _strokes(pix, line):
    """Vertical lines must continue beyond the ink of the current text band."""
    x, y, right, bottom = line.bbox
    height = bottom - y
    if not 12 <= height <= 190 or not height*.85 <= right-x <= 2600:
        return []
    q = line.polygon
    if (len(q) != 8 or abs(q[3]-q[1]) > height*.2 or q[2] <= q[0]
            or q[4] <= q[6] or q[1] >= q[7] or q[3] >= q[5]):
        return []
    tile = p.IRect(pix.irect)
    step = max(3, round(height*.1))
    area = p.Rect(x-step, y-height*.22, right+step, bottom+height*.22)
    clip = (area + (tile.x0,tile.y0,tile.x0,tile.y0)).irect & tile
    if clip.width < 2*step+2 or clip.height < height:
        return []
    gray = p.Pixmap(p.csGRAY, clip, 0)
    gray.copy(pix, clip)
    data = Image.frombytes('L', (clip.width,clip.height), gray.samples)
    # Require contrast on both sides. A tinted panel edge is not a rule.
    sides = ImageChops.darker(ImageChops.offset(data,step,0),ImageChops.offset(data,-step,0))
    dark = ImageChops.subtract(sides,data).point(lambda v: 255 if v>24 else 0)
    strength = dark.resize((clip.width,1),Image.Resampling.BOX)
    pixels = strength.point(lambda v: 1 if v>135 else 0).tobytes()
    origin = clip.x0-tile.x0
    values = strength.tobytes()
    return [((m.start()+m.end())/2+origin, max(values[m.start():m.end()]))
            for m in re.finditer(b'\x01+',pixels)
            if step <= m.start() and m.end() <= clip.width-step and m.end()-m.start() <= height*.18]


def _refine_inside(line, cuts, fine):
    """Borrow positions, never replacement digits, from a second reading."""
    x,y,r,b = line.bbox
    candidates = [f for f in fine if f.word_box and x <= (f.bbox[0]+f.bbox[2])/2 < r
                  and abs((f.bbox[1]+f.bbox[3]-y-b)/2) < (b-y)*.37]
    candidates.sort(key=lambda f: f.bbox[0])
    marked = [i for i,c in enumerate(line.text) if not c.isspace()]
    if ''.join(''.join(c.text.split()) for c in candidates) != ''.join(line.text.split()):
        return [line]
    parts = []
    offset = 0
    for left,right in zip([x,*cuts],[*cuts,r]):
        group = [q for q in candidates if left <= (q.bbox[0]+q.bbox[2])/2 < right]
        count = sum(len(''.join(q.text.split())) for q in group)
        if not count:
            return [line]
        start = marked[offset]
        offset += count
        text = line.text[start:marked[offset-1]+1]
        a = max(left,min(q.bbox[0] for q in group))
        z = min(right,max(q.bbox[2] for q in group))
        if z-a < .72*(b-y):
            return [line]
        parts.append(replace(_trim_field(line,a,z), text=text))
    return parts if offset == len(marked) else [line]


def respect_column_rules(pix, lines, read_fine, cancel=None):
    """Check the original pixels and share at most one fine reading per render."""
    if len(lines) > 2500:
        return lines
    rows = []
    for i,line in enumerate(lines):
        if i % 32 == 0:
            check_cancel(cancel)
        if line.word_box or len(line.text.strip()) < 2:
            continue
        xs = _strokes(pix, line)
        if xs:
            rows.append((i,xs))
    if not rows:
        return lines
    output = {}
    fine = None
    # A partial rule at the foot of a table needs support from a nearby
    # independent row. Never bridge a data-free gap to a different table.
    support = [(x,(lines[i].bbox[1]+lines[i].bbox[3])/2)
               for i,points in rows for x,energy in points if energy > 194]
    for i,points in rows:
        line = lines[i]
        x,y,r,b = line.bbox
        h = b-y
        xs = [cut for cut,energy in points if energy>194 or any(
              abs(cut-sx) < h*.08 and h*.55 < abs((y+b)/2-sy) < h*2.5 for sx,sy in support)]
        left = max([x]+[q+1 for q in xs if q-x <= h*.4])
        right = min([r]+[q-1 for q in xs if r-q <= h*.4])
        if right-left < h*.75:
            continue
        if left>x or right<r:
            line = _trim_field(line,left,right)
        output[i] = [line]
        cuts = [q for q in xs if left+h*.75 < q < right-h*.75]
        if cuts and any(c.isdigit() for c in line.text):
            if fine is None:
                check_cancel(cancel)
                fine = read_fine()
                check_cancel(cancel)
            output[i] = _refine_inside(line,cuts,fine)
    return [piece for i,line in enumerate(lines) for piece in output.get(i,[line])]
