"""Page-relative layout evidence shared by text, OCR, direct reads and retries."""
from __future__ import annotations

from dataclasses import dataclass, field, replace
import re

from PIL import Image


@dataclass(frozen=True)
class Grid:
    """Each rule stores its axis position and the interval it actually spans."""
    vertical: tuple
    horizontal: tuple
    source: str

    def column(self, x, y):
        active = [u for u, a, b in self.vertical if a <= y <= b]
        left, right = [u for u in active if u < x], [u for u in active if u > x]
        if left and right:
            return max(left), min(right)

    def cell(self, line):
        col = self.column(line.x, line.y)
        if not col:
            return None
        left, right = col
        # Require both horizontal segments to cover this particular column.
        ys = [u for u, a, b in self.horizontal if a <= left+.004 and b >= right-.004]
        above, below = [u for u in ys if u < line.y], [u for u in ys if u > line.y]
        if above and below:
            return left, max(above), right, min(below)


def _coalesce(lines, tolerance):
    """Collapse stroke width and join contiguous segments, keeping separate tables apart."""
    merged = []
    for x, a, b in sorted(lines):
        if b-a < .008:
            continue
        joined = False
        for i in range(len(merged)-1, -1, -1):
            old, start, end = merged[i]
            if x-old > tolerance:
                break
            if a <= end+.004 and b >= start-.004:
                merged[i] = (old, min(a, start), max(b, end))
                joined = True
                break
        if not joined:
            merged.append((x, a, b))
    return tuple(merged)


def _connected(vertical, horizontal, source):
    # Isolated strokes in letters can be longer than a thin table rule.
    # Verify intersections in both directions before using any cell bounds.
    def connected(lines, across):
        for pos, a, b in lines:
            first = None
            for x, c, d in across:
                if x > b+.005:
                    break
                if x >= a-.005 and c-.005 <= pos <= d+.005:
                    if first is None:
                        first = x
                    elif x-first >= .012:
                        yield pos, a, b
                        break
    if len(vertical)*len(horizontal) > 2_000_000:
        return Grid((), (), source)
    vs = tuple(connected(vertical, horizontal))
    hs = tuple(connected(horizontal, vs))
    return Grid(tuple(connected(vs, hs)), hs, source)


def vector_grid(page, matrix, rect):
    """Read native line and rectangle edges in the same rotation as text."""
    import pymupdf as pdf
    vertical, horizontal = [], []
    def edge(a, b):
        first, last = pdf.Point(a)*matrix, pdf.Point(b)*matrix
        x, y = (first.x-rect.x0)/rect.width, (first.y-rect.y0)/rect.height
        u, v = (last.x-rect.x0)/rect.width, (last.y-rect.y0)/rect.height
        if abs(x-u) < .001:
            vertical.append(((x+u)/2, min(y,v), max(y,v)))
        elif abs(y-v) < .001:
            horizontal.append(((y+v)/2, min(x,u), max(x,u)))
    for path in page.get_cdrawings():
        for item in path['items']:
            if item[0] == 'l':
                edge(item[1], item[2])
            elif item[0] == 're':
                box = pdf.Rect(item[1])
                if path.get('type') == 'f' and min(box.width,box.height) > 2:
                    continue
                for start, end in ((box.tl,box.tr),(box.tr,box.br),(box.br,box.bl),(box.bl,box.tl)):
                    edge(start, end)
        if len(vertical)+len(horizontal) > 12000:
            return None
    if vertical and horizontal:
        grid = _connected(_coalesce(vertical, .002), _coalesce(horizontal, .002), 'vector')
        return grid if grid.vertical else None


def _strokes(image):
    # Average along short strips. Continuous ink survives while isolated
    # characters do not. The two axes use the same normalized coordinates.
    w, h = image.size
    bands = max(1, h//7)
    pixels = image.resize((w, bands), Image.Resampling.BOX).transpose(Image.Transpose.TRANSPOSE)
    raw = pixels.tobytes()
    runs = re.compile(rb'[\x78-\xff]{4,}')
    positions = []
    for x in range(w):
        for m in runs.finditer(raw[x*bands:(x+1)*bands]):
            positions.append(((x+.5)/w, m.start()/bands, m.end()/bands))
    return _coalesce(positions, max(.002, 3/w))


def raster_grid(image):
    gray = image if image.mode == 'L' else image.convert('L')
    scale = max(1, max(gray.size)//2200)
    if scale > 1:
        gray = gray.reduce(scale)
    ink = gray.point(lambda c: min(255, (255-c)*2))
    vertical = tuple(line for line in _strokes(ink) if line[2]-line[1] >= .035)
    horizontal = tuple(line for line in _strokes(ink.transpose(Image.Transpose.TRANSPOSE)) if line[2]-line[1] >= .03)
    return _connected(vertical, horizontal, 'raster')


@dataclass(frozen=True)
class Line:
    text: str
    left: float
    top: float
    right: float
    bottom: float
    score: float = 1.0
    page: int = 1
    full_page: bool = False
    dividers: tuple = ()
    grid: Grid | None = field(default=None, compare=False, repr=False)
    source: str = 'text'
    # Native PDF words can contain both a label and its value. Only region
    # rules consume the clipped fragments. Other rules see the intact line.
    clips: dict | None = field(default=None, compare=False, repr=False)

    @property
    def x(self):
        return (self.left + self.right) / 2

    @property
    def y(self):
        return (self.top + self.bottom) / 2


def _same_row(a, b):
    return a.page == b.page and abs(a.y-b.y) <= .5 * max(a.bottom-a.top, b.bottom-b.top)


def rows(lines):
    """Group by physical baseline, independent of PDF stream or OCR return order."""
    row = []
    for line in sorted(lines, key=lambda v: (v.page, v.y, v.left)):
        if row and not _same_row(row[0], line):
            yield sorted(row, key=lambda v: v.left)
            row = []
        row.append(line)
    if row:
        yield sorted(row, key=lambda v: v.left)


def _vertical_rules(image, header, left, right):
    """Find continuous vertical strokes in the space between two header labels."""
    w, h = image.size
    height = (header.bottom-header.top)*h
    x0, x1 = round(left*w), round(right*w)
    top = max(0, round(header.top*h))
    bottom = min(h, round(header.bottom*h+2*height))
    if x1-x0 < 3 or bottom-top < 6:
        return ()
    strip = image.crop((x0, top, x1, bottom)).convert('L')
    # Require ink through the header and the space below. A horizontal rule
    # or an isolated glyph cannot supply the full divider.
    bands = strip.resize((strip.width, 3), Image.Resampling.BOX)
    positions = []
    start = None
    for x in range(strip.width+1):
        if x < strip.width and all(bands.getpixel((x, y)) < 180 for y in range(3)):
            if start is None:
                start = x
        elif start is not None:
            if x-start <= max(3, height*.35):
                positions.append((x0+(start+x)/2)/w)
            start = None
    return tuple(positions)


def _with_dividers(lines, profile, render):
    """Attach layout evidence only to configured headers. Never retain a page bitmap in a Line."""
    if not profile:
        return lines
    if lines and any(f.needs_grid for f in profile.fields) and not any(v.grid for v in lines):
        try:
            grid = raster_grid(render())
        except (ValueError, RuntimeError, OSError):
            grid = None
        if grid and grid.vertical:
            lines = [replace(v, grid=grid) for v in lines]
    anchors = {}
    for f in profile.fields:
        if f.legacy and f.bound_column:
            for a in f.anchors:
                anchors.setdefault(a.rstrip(' :：'), []).append(f)
    if not anchors or not any(v.text.rstrip(' :：') in anchors for v in lines):
        return lines
    image = None
    headers = {}
    for row in rows(lines):
        if len(row) < 2:
            continue
        for i, header in enumerate(row):
            fields = [f for f in anchors.get(header.text.rstrip(' :：'), ()) if f.contains_header(header)]
            if not fields:
                continue
            rules = []
            for j in range(max(0, i-1), min(len(row)-1, i+1)):
                a, b = row[j], row[j+1]
                # No data in the header gap means the midpoint already
                # separates the columns. Most text PDFs need no rendering.
                if not any(v.page == header.page and v.y > header.y and a.right < v.x < b.left
                           and any(f.contains(v) for f in fields) for v in lines):
                    continue
                if image is None:
                    try:
                        image = render()
                    except (ValueError, RuntimeError, OSError):
                        # Optional geometry must not make a readable text page fail.
                        return lines
                rules.extend(_vertical_rules(image, header, a.right, b.left))
            if rules:
                headers[id(header)] = replace(header, dividers=tuple(rules))
    return [headers.get(id(v), v) for v in lines] if headers else lines
