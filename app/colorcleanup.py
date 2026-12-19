"""Local, conservative color cleanup. Edits replay only on private PDF pages."""
from __future__ import annotations

import base64
import colorsys
from collections import deque
from dataclasses import dataclass
from hashlib import sha256
from io import BytesIO
import math
import re
from statistics import median

from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageStat
import pymupdf as p

from app.output import check_cancel
from app.pdfedits import identified_annotations, iter_annotations
from app.workspace import PageEdit

MAX_PIXELS = 24_000_000
ANNOT_TYPES = {3: '直线', 4: '方框', 5: '圆圈', 6: '多边形', 7: '折线',
               8: '高亮', 9: '下划线', 10: '波浪线', 11: '删除线', 15: '墨迹'}
_NONZERO = [0] + [255] * 255
_GE_84 = [255 if i >= 84 else 0 for i in range(256)]
_UNIT_RING_24 = tuple((math.cos(a * math.tau / 24), math.sin(a * math.tau / 24)) for a in range(24))
_UNIT_ELLIPSE_128 = tuple((math.cos(a * math.tau / 128), math.sin(a * math.tau / 128)) for a in range(128))


def validate_color(color):
    if (not isinstance(color, (tuple, list)) or len(color) != 3
            or any(type(c) is not int or not 0 <= c <= 255 for c in color)
            or max(color) - min(color) < 12):
        raise ValueError('请选择红色、蓝色等有明显色彩的笔迹；暂不支持黑色或灰色。')


def _hue_distances(colors):
    targets = [colorsys.rgb_to_hsv(*(c / 255 for c in color))[0] * 255 for color in colors]
    return [min(min(abs(i - t), 255 - abs(i - t)) for t in targets) for i in range(256)]


@dataclass(frozen=True)
class CleanupSettings:
    color: tuple = (210, 25, 45)
    tolerance: int = 30
    faint: int = 45
    smooth_background: bool = False
    remove_fringe: bool = False
    erase_fill: str = 'paper'
    colors: tuple | None = None

    def target_colors(self):
        return (self.color,) if self.colors is None else tuple(self.colors)

    def validate(self):
        if self.colors is not None and not isinstance(self.colors, tuple):
            raise ValueError('笔迹颜色列表无效。')
        for color in self.target_colors():
            validate_color(color)
        if not 0 <= self.tolerance <= 100 or not 0 <= self.faint <= 100:
            raise ValueError('颜色容差和浅色笔迹强度须在 0～100 之间。')
        if self.erase_fill not in ('paper', 'white'):
            raise ValueError('请选择白色或匹配纸面的擦除填充。')


@dataclass(frozen=True)
class CleanupZones:
    # All coordinates refer to the displayed, rotated, cropped page, in [0, 1].
    region: tuple = (0., 0., 1., 1.)
    protected: tuple = ()
    strokes: tuple = ()  # (radius / min(display width, height), ((x, y), ...))
    erased: tuple = ()  # Explicit manual rectangles, never inferred from black ink.
    erased_strokes: tuple = ()
    erased_ellipses: tuple = ()
    protected_ellipses: tuple = ()

    def validate(self):
        for rect in (self.region, *self.protected, *self.erased, *self.erased_ellipses, *self.protected_ellipses):
            if (len(rect) != 4 or not all(math.isfinite(v) and 0 <= v <= 1 for v in rect)
                    or rect[0] >= rect[2] or rect[1] >= rect[3]):
                raise ValueError('框选范围无效，请重新选择。')
        for radius, points in (*self.strokes, *self.erased_strokes):
            if not math.isfinite(radius) or not 0 < radius <= .2 or not points:
                raise ValueError('保护画笔范围无效。')
            if any(len(pt) != 2 or not all(math.isfinite(v) and 0 <= v <= 1 for v in pt) for pt in points):
                raise ValueError('保护画笔坐标无效。')


def color_mask(image, settings, cancel=None):
    """Pillow LUTs run in C; hue distance wraps around red, with no dilation."""
    settings.validate()
    check_cancel(cancel)
    targets = settings.target_colors()
    if not targets:
        return Image.new('L', image.size)
    rgb = image.convert('RGB')
    hue, saturation, value = rgb.convert('HSV').split()
    radius = 5 + settings.tolerance * .27
    distances = _hue_distances(targets)
    hue = hue.point([255 if d <= radius else 0 for d in distances])
    saturation = saturation.point([255 if i >= max(10, 65 - settings.faint * .55) else 0 for i in range(256)])
    value = value.point([255 if i >= 48 else 0 for i in range(256)])
    r, g, b = rgb.split()
    chroma = ImageChops.subtract(ImageChops.lighter(ImageChops.lighter(r, g), b),
                                 ImageChops.darker(ImageChops.darker(r, g), b))
    chroma = chroma.point([255 if i >= max(9, 30 - settings.faint * .22) else 0 for i in range(256)])
    # Dark, color-tinted antialiasing at a black glyph is ambiguous. Leave it
    # rather than opening holes in numbers, brackets or fine printed strokes.
    readable = rgb.convert('L').point([255 if i >= 38 else 0 for i in range(256)])
    check_cancel(cancel)
    return ImageChops.multiply(ImageChops.multiply(hue, saturation),
        ImageChops.multiply(ImageChops.multiply(value, chroma), readable))


def _near_ink(seed, margin):
    # A nonzero box average expands a binary mask locally, without joining
    # unrelated marks on opposite sides of the sheet into a single rectangle.
    return seed.filter(ImageFilter.BoxBlur(margin)).point(_NONZERO)


def _expand_box(box, margin, size):
    w, h = size
    return (max(0, box[0] - margin), max(0, box[1] - margin),
            min(w, box[2] + margin), min(h, box[3] + margin))


def _diff_mask(first, second):
    diff = ImageChops.difference(first, second)
    r, g, b = diff.split()
    return ImageChops.lighter(ImageChops.lighter(r, g), b).point(_NONZERO)


def _paper_and_stroke(image, gray):
    """Estimate paper tint and stroke width without depending on page DPI or orientation."""
    w, h = image.size
    sample = image.resize((min(w, 192), min(h, 192)), Image.Resampling.NEAREST)
    paper = ImageStat.Stat(sample).median
    # Sample dark runs on both axes. Ignore long runs through a margin or
    # a shaded block so they don't set the scale of the text.
    threshold = round(.7 * median(paper))
    widths = []
    rows = gray.resize((w, min(h, 96)), Image.Resampling.NEAREST)
    columns = gray.resize((min(w, 96), h), Image.Resampling.NEAREST)
    for strip in (rows, columns.transpose(Image.Transpose.TRANSPOSE)):
        ink = strip.point(lambda v: 255 if v < threshold else 0)
        widths.extend(m.end() - m.start() for m in re.finditer(b'\xff+', ink.tobytes())
                      if m.end() - m.start() < strip.width / 10)
    stroke = max(1, round(median(widths))) if widths else max(1, round(min(w, h) / 400))
    return paper, stroke


def _print_and_pen(gray, chroma, seed, paper, stroke, cancel, *, span=None, full_min=None):
    """Separate tinted print from muted handwriting on unevenly lit paper."""
    # Ink compressed into a phone photo can have less than 20 levels of
    # chroma even in the middle of a stroke. Look for local agreement with
    # the selected hue instead of classifying all such pixels as print.
    radius = min(8, max(2, stroke))
    support = seed.filter(ImageFilter.BoxBlur(radius)).point(lambda v: 255 if v >= 255 / (2 * radius + 2) else 0)
    pen = _near_ink(support, min(8, radius + 2))
    del support

    # Some codecs preserve a constant paper tint even in near-black text.
    # Allow for that cast when looking for printed strokes.
    print_chroma = max(20, min(36, max(paper) - min(paper) + 4))
    weak = chroma.point(lambda v: 255 if v < print_chroma else 0)
    brightness = median(paper)
    neutral = chroma.point(lambda v: 255 if v <= 6 else 0)
    # Keep the existing illumination between strokes, particularly where
    # a photo's shadow changes appreciably across one fill tile.
    paper_tone = ImageChops.multiply(chroma.point(lambda v: 255 if v <= 2 else 0),
                                     gray.point(lambda v: 255 if v >= brightness * .75 else 0))
    paper_tone = ImageChops.subtract(paper_tone, _near_ink(seed, 1))
    pen = ImageChops.subtract(pen, paper_tone)
    del paper_tone
    # Adapt the black point to the paper's brightness. In low light, pen
    # strokes also look darker and must not all be treated as print.
    core = ImageChops.lighter(
        ImageChops.multiply(weak, gray.point(lambda v: 255 if v < brightness * .3 else 0)),
        ImageChops.multiply(neutral, gray.point(lambda v: 255 if v < brightness * .4 else 0)))
    # A single dark sample in colored handwriting is often a compression
    # artifact. Require adjacent dark pixels unless the ink is nearly black.
    core = ImageChops.multiply(core, core.filter(ImageFilter.BoxBlur(1)).point(lambda v: 255 if v >= 84 else 0))
    tinted = chroma.point(lambda v: 255 if v < max(32, print_chroma) else 0)
    core = ImageChops.lighter(core, ImageChops.multiply(tinted, gray.point(lambda v: 255 if v < brightness * .18 else 0)))
    check_cancel(cancel)
    # Allow gaps at colored crossings. Extend along the rule to protect
    # its ends without extending across the neighboring answers.
    dark = ImageChops.multiply(weak, gray.point(lambda v: 255 if v < brightness * .6 else 0))

    def along(axis):
        blur = ImageFilter.BoxBlur(axis)
        runs = dark.filter(blur).point([255 if v >= 210 else 0 for v in range(256)])
        return runs.filter(blur).point(_NONZERO)

    if span is None:
        span = max(8 * stroke, round(min(gray.size) / 36))
    if full_min is None:
        full_min = min(gray.size)
    rules = ImageChops.multiply(dark, ImageChops.lighter(along((span, 0)), along((0, span))))
    structure = ImageChops.multiply(_near_ink(ImageChops.lighter(core, rules), max(3, radius // 2)), tinted)
    del core, tinted, dark, rules, neutral
    # Keep the luminance in dark halftone cells. Filling them with the
    # surrounding paper color would punch light holes through the texture.
    shade_radius = 5 * radius
    shade_src = ImageChops.add(gray, chroma)
    shade_cut = brightness * .6
    if shade_radius >= 12 and full_min >= 256 and min(shade_src.size) >= 64:
        sw, sh = max(1, shade_src.width // 2), max(1, shade_src.height // 2)
        shade_blur = (shade_src.resize((sw, sh), Image.Resampling.BILINEAR)
                      .filter(ImageFilter.BoxBlur(shade_radius / 2)))
        shade = shade_blur.point([255 if v < shade_cut else 0 for v in range(256)]).resize(
            shade_src.size, Image.Resampling.NEAREST)
        very_dark = shade_blur.point([255 if v < 70 else 0 for v in range(256)]).resize(
            shade_src.size, Image.Resampling.NEAREST)
        del shade_blur
    else:
        shade_blur = shade_src.filter(ImageFilter.BoxBlur(shade_radius))
        shade = shade_blur.point([255 if v < shade_cut else 0 for v in range(256)])
        very_dark = shade_blur.point([255 if v < 70 else 0 for v in range(256)])
        del shade_blur
    del shade_src
    pen = ImageChops.subtract(pen, structure)
    printed = ImageChops.multiply(weak, gray.point([255 if v < 160 else 0 for v in range(256)]))
    preserve = ImageChops.subtract(ImageChops.subtract(printed, pen), shade)
    # Keep very dark cells (< 70, below adaptive paper sampling) and non-pen halftone
    # areas, while letting mid-dark shadowed pen strokes fill with local dark paper tone
    # instead of turning into dark-gray ghost text.
    fg_shade = ImageChops.lighter(ImageChops.subtract(shade, pen), very_dark)
    return preserve, pen, ImageChops.lighter(structure, fg_shade)


def _flood_foreground(anchors, candidate, cancel):
    """4-connected geodesic reconstruction from anchors inside candidate."""
    front = ImageChops.subtract(ImageChops.multiply(anchors.filter(ImageFilter.MaxFilter(3)), candidate), anchors)
    if not front.getbbox():
        return anchors
    kept = bytearray(anchors.tobytes())
    available = candidate.tobytes()
    width, length = anchors.width, len(available)
    queue = deque(match.start() for match in re.finditer(b'\xff', front.tobytes()))
    for pos in queue:
        kept[pos] = 255
    steps = 0
    last_col = width - 1
    while queue:
        if steps & 4095 == 0:
            check_cancel(cancel)
        pos = queue.popleft()
        x = pos % width
        if x:
            nxt = pos - 1
            if available[nxt] and not kept[nxt]:
                kept[nxt] = 255
                queue.append(nxt)
        if x < last_col:
            nxt = pos + 1
            if available[nxt] and not kept[nxt]:
                kept[nxt] = 255
                queue.append(nxt)
        nxt = pos - width
        if nxt >= 0 and available[nxt] and not kept[nxt]:
            kept[nxt] = 255
            queue.append(nxt)
        nxt = pos + width
        if nxt < length and available[nxt] and not kept[nxt]:
            kept[nxt] = 255
            queue.append(nxt)
        steps += 1
    return Image.frombytes('L', anchors.size, bytes(kept))


def _fringe_regions(image, settings, allowed, cancel):
    """White-paper cleanup: include codec fringes, retain connected printed ink.

    This is an explicit stronger mode, not text reconstruction. An opaque color
    stroke can already have destroyed a black line in the supplied image.
    """
    targets = settings.target_colors()
    if not targets:
        empty = Image.new('L', image.size)
        return empty, empty, empty
    gray = image.convert('L')
    paper, stroke = _paper_and_stroke(image, gray)
    brightness = median(paper)
    # Estimate hue relative to the paper under warm/cool lighting. Only
    # balance lightly tinted paper, and only for detection, never for output.
    if min(paper) >= 100 and 3 < max(paper) - min(paper) < 45:
        image = image.point([min(255, round(v * max(paper) / base)) for base in paper for v in range(256)])
    hue, saturation, maximum = image.convert('HSV').split()
    r, g, b = image.split()
    minimum = ImageChops.darker(ImageChops.darker(r, g), b)
    chroma = ImageChops.subtract(maximum, minimum)
    del minimum, r, g, b, image
    radius = 5 + settings.tolerance * .45
    distances = _hue_distances(targets)
    matching = hue.point([255 if d <= radius else 0 for d in distances])
    if allowed is not None:
        matching = ImageChops.multiply(matching, allowed)
    threshold = 15 - settings.faint * .11
    seed = ImageChops.multiply(matching, chroma.point([255 if v >= threshold else 0 for v in range(256)]))
    # JPEG subsampling can dilute the hue of thin strokes. Accept weak
    # evidence only when nearby pixels agree on the selected color.
    muted_cut = max(5, threshold / 2)
    muted = ImageChops.multiply(matching, chroma.point([255 if v >= muted_cut else 0 for v in range(256)]))
    supported = muted.filter(ImageFilter.BoxBlur(2)).point([255 if v >= 80 else 0 for v in range(256)])
    seed = ImageChops.lighter(seed, ImageChops.multiply(muted, supported))
    del matching, muted, supported
    if not seed.getbbox():
        return seed, seed, seed
    check_cancel(cancel)
    other_colors = ImageChops.multiply(hue.point([255 if d > radius + 20 else 0 for d in distances]),
        saturation.point([255 if i >= 80 else 0 for i in range(256)]))
    other_colors = ImageChops.multiply(other_colors, ImageChops.multiply(
        maximum.point([255 if i >= 100 else 0 for i in range(256)]),
        chroma.point([255 if i >= 40 else 0 for i in range(256)])))
    # Require minimal 3x3 contiguous support so isolated 1-2px JPEG ringing specks
    # on warm/shaded paper do not inflate into 17x17 protected blocks over target ink.
    if other_colors.getbbox():
        other_colors = ImageChops.multiply(other_colors, other_colors.filter(ImageFilter.BoxBlur(1)).point(_GE_84))
    # Reject complementary JPEG chroma-ringing halos hugging genuine target-color strokes
    # (e.g., yellow-olive ringing around blue text or cyan ringing around red text in dark
    # shadows), where local target seed density outweighs other_colors density.
    other_box = other_colors.getbbox()
    if other_box:
        ring_box = _expand_box(other_box, 16, seed.size)
        ob = other_colors.crop(ring_box).filter(ImageFilter.BoxBlur(8))
        sb = seed.crop(ring_box).filter(ImageFilter.BoxBlur(8))
        ringing = ImageChops.subtract(sb, ob).point(_NONZERO)
        if ringing.getbbox():
            filtered = ImageChops.subtract(other_colors.crop(ring_box), ringing)
            other_colors = Image.new('L', seed.size)
            other_colors.paste(filtered, ring_box[:2])
    # Chroma subsampling can give a blue letter a reddish fringe. Its whole
    # footprint must remain protected when the user selected red ink.
    if other_colors.getbbox():
        other_colors = _near_ink(other_colors, 8)
        seed = ImageChops.subtract(seed, other_colors)
    if not seed.getbbox():
        return seed, seed, seed
    check_cancel(cancel)
    # Eliminate false seeds before expanding, and keep the expansion out of
    # protected colors even where genuine red and blue strokes are close.
    mask = ImageChops.subtract(_near_ink(seed, 8), other_colors) if other_colors.getbbox() else _near_ink(seed, 8)
    del hue, saturation, other_colors

    # Restrict _print_and_pen to the expanded seed bbox when marks cover a subset
    # of the sheet, preserving exact boundary blur values inside mask.
    full_size = mask.size
    pp_radius = min(8, max(2, stroke))
    pp_span = max(8 * stroke, round(min(full_size) / 36))
    # along() applies BoxBlur(span) twice, so boundary context requires 2 * pp_span.
    pp_margin = max(2 * pp_span + 16, 5 * pp_radius + 16)
    seed_box = seed.getbbox()
    pp_box = _expand_box(seed_box, pp_margin, full_size)
    crop_pp = (pp_box[2] - pp_box[0]) * (pp_box[3] - pp_box[1]) < full_size[0] * full_size[1] * .78
    if crop_pp:
        dp_c, pen_c, st_c = _print_and_pen(
            gray.crop(pp_box), chroma.crop(pp_box), seed.crop(pp_box), paper, stroke, cancel,
            span=pp_span, full_min=min(full_size))
        dark_print = Image.new('L', full_size)
        dark_print.paste(dp_c, pp_box[:2])
        pen = Image.new('L', full_size)
        pen.paste(pen_c, pp_box[:2])
        structure = Image.new('L', full_size)
        structure.paste(st_c, pp_box[:2])
        del dp_c, pen_c, st_c
    else:
        dark_print, pen, structure = _print_and_pen(
            gray, chroma, seed, paper, stroke, cancel, span=pp_span, full_min=min(full_size))
    mask = ImageChops.subtract(mask, dark_print)
    del dark_print
    if allowed is not None:
        mask = ImageChops.multiply(mask, allowed)
    mask_box = mask.getbbox()
    if not mask_box:
        return mask, mask, seed
    check_cancel(cancel)

    # Preserve neutral black and its connected anti-aliased strokes. Adapt the
    # neutral ceiling to paper brightness so off-white / shaded scans never flood
    # the entire background sheet as foreground (still 245 on pure white paper).
    bfs_box = _expand_box(mask_box, max(24, 4 * stroke), full_size)
    chroma_b = chroma.crop(bfs_box)
    gray_b = gray.crop(bfs_box)
    max_b = maximum.crop(bfs_box)
    pen_b = pen.crop(bfs_box)
    del pen, maximum, gray
    neutral_limit = min(245, round(brightness) - 8)
    anchor_limit = min(200, neutral_limit)
    neutral = chroma_b.point([255 if i <= 6 else 0 for i in range(256)])
    anchors = ImageChops.multiply(neutral, gray_b.point([255 if i < anchor_limit else 0 for i in range(256)]))
    candidate = ImageChops.lighter(max_b.point([255 if i < 100 else 0 for i in range(256)]),
        ImageChops.multiply(neutral, gray_b.point([255 if i < neutral_limit else 0 for i in range(256)])))
    anchors = ImageChops.subtract(anchors, pen_b)
    candidate = ImageChops.subtract(candidate, pen_b)
    del pen_b, max_b, gray_b, neutral
    kept_b = _flood_foreground(anchors, candidate, cancel)
    del anchors, candidate
    foreground = Image.new('L', full_size)
    foreground.paste(kept_b, bfs_box[:2])
    del kept_b
    foreground = ImageChops.lighter(foreground, structure)
    del structure
    # Avoid tint shifts in nearly neutral paper and type outside the strokes.
    mask_b = ImageChops.subtract(
        mask.crop(bfs_box),
        ImageChops.multiply(foreground.crop(bfs_box), chroma_b.point([255 if v <= 2 else 0 for v in range(256)])))
    del chroma_b, chroma
    mask.paste(mask_b, bfs_box[:2])
    return mask, foreground, seed


def _region_mask(size, rectangles=(), ellipses=(), strokes=(), transform=None, display_size=None):
    """One geometry path for preview, protection, brush and final PDF pixels."""
    w, h = size
    dw, dh = display_size or size
    if transform is None:
        a, b, c, d, e, f = w / dw, 0., 0., h / dh, 0., 0.
    else:
        a, b, c, d, e, f = transform.a, transform.b, transform.c, transform.d, transform.e, transform.f

    def point(x, y):
        dx, dy = x * dw, y * dh
        return dx * a + dy * c + e, dx * b + dy * d + f

    mask = Image.new('L', size)
    draw = ImageDraw.Draw(mask)
    for x0, y0, x1, y1 in rectangles:
        draw.polygon([point(x0, y0), point(x1, y0), point(x1, y1), point(x0, y1)], fill=255)
    for x0, y0, x1, y1 in ellipses:
        cx, cy, rx, ry = (x0 + x1) / 2, (y0 + y1) / 2, (x1 - x0) / 2, (y1 - y0) / 2
        draw.polygon([point(cx + rx * ux, cy + ry * uy) for ux, uy in _UNIT_ELLIPSE_128], fill=255)
    min_dim = min(dw, dh)
    for radius, points in strokes:
        r_disp = radius * min_dim
        ring_offsets = [(ux * r_disp * a + uy * r_disp * c, ux * r_disp * b + uy * r_disp * d)
                        for ux, uy in _UNIT_RING_24]
        prev = None
        for x, y in points:
            dx, dy = x * dw, y * dh
            cx, cy = dx * a + dy * c + e, dx * b + dy * d + f
            draw.polygon([(cx + ox, cy + oy) for ox, oy in ring_offsets], fill=255)
            if prev is not None:
                px, py, pcx, pcy = prev
                vx, vy = dx - px, dy - py
                dist = math.hypot(vx, vy)
                if dist > 1e-6:
                    # Exact affine image of the swept stadium tangent rectangle.
                    nx, ny = -vy / dist * r_disp, vx / dist * r_disp
                    onx, ony = nx * a + ny * c, nx * b + ny * d
                    draw.polygon([
                        (pcx + onx, pcy + ony),
                        (cx + onx, cy + ony),
                        (cx - onx, cy - ony),
                        (pcx - onx, pcy - ony),
                    ], fill=255)
            prev = (dx, dy, cx, cy)
    return mask


def zone_masks(size, zones=CleanupZones(), transform=None, display_size=None):
    """Map displayed selections into source-image pixels, including crop/rotation."""
    zones.validate()
    if zones.region == (0., 0., 1., 1.) and transform is None:
        allowed = Image.new('L', size, 255)
    else:
        allowed = _region_mask(size, (zones.region,), transform=transform, display_size=display_size)
    if not (zones.protected or zones.protected_ellipses or zones.strokes):
        return allowed, Image.new('L', size)
    protected = _region_mask(size, zones.protected, zones.protected_ellipses, zones.strokes, transform, display_size)
    # Protect source-pixel footprints at selection boundaries, too.
    protected = protected.filter(ImageFilter.MaxFilter(3))
    return ImageChops.subtract(allowed, protected), protected


def erasure_mask(size, zones, transform=None, display_size=None):
    """Only explicit manual marks can override foreground protection."""
    zones.validate()
    erased = _region_mask(size, zones.erased, zones.erased_ellipses, zones.erased_strokes, transform, display_size)
    if (zones.region == (0., 0., 1., 1.) and transform is None
            and not (zones.protected or zones.protected_ellipses or zones.strokes)):
        return erased
    allowed, _ = zone_masks(size, zones, transform, display_size)
    return ImageChops.multiply(erased, allowed)


class _PaperEstimator:
    """Downsampled, active-tile paper background estimator reusable across manual erasures."""

    def __init__(self, image, seed, *, remove_fringe=False, smooth_background=False):
        self.size = image.size
        self.remove_fringe = remove_fringe
        self.smooth_background = smooth_background
        w, h = self.size
        self.tile = max(32, round(max(w, h) / 40))
        self.cols, self.rows = math.ceil(w / self.tile), math.ceil(h / self.tile)
        self.scale = 1 if max(w, h) <= 800 else max(1, min(self.tile // 16, 4))
        sw, sh = max(1, w // self.scale), max(1, h // self.scale)
        self.small = image if self.scale == 1 else image.resize((sw, sh), Image.Resampling.NEAREST)
        small_seed = seed if self.scale == 1 else seed.resize((sw, sh), Image.Resampling.NEAREST)
        _, sat, val = self.small.convert('HSV').split()
        strict = ImageChops.multiply(sat.point([255 if i < 42 else 0 for i in range(256)]),
                                     val.point([255 if i >= 125 else 0 for i in range(256)]))
        self.strict = ImageChops.subtract(strict, small_seed)
        # Adaptive relaxed paper mask for dim / warmly tinted photos where strict sampling is sparse.
        sample_sat = ImageStat.Stat(sat).median[0]
        soft = ImageChops.multiply(sat.point([255 if i < max(42, sample_sat + 24) else 0 for i in range(256)]),
                                   val.point([255 if i >= 65 else 0 for i in range(256)]))
        self.soft = ImageChops.subtract(soft, small_seed)
        if self.strict.getbbox():
            self.fallback = tuple(ImageStat.Stat(self.small, self.strict).median)
        elif self.soft.getbbox():
            self.fallback = tuple(ImageStat.Stat(self.small, self.soft).median)
        else:
            self.fallback = (255, 255, 255)
        self.colors = Image.new('RGB', (self.cols, self.rows), self.fallback)
        self.computed = bytearray(self.cols * self.rows)

    def _compute_tile(self, x, y):
        idx = y * self.cols + x
        if self.computed[idx]:
            return
        sw, sh = self.small.size
        st = self.tile / self.scale
        box = (max(0, round((x - 1) * st)), max(0, round((y - 1) * st)),
               min(sw, round((x + 2) * st)), min(sh, round((y + 2) * st)))
        if box[2] <= box[0] or box[3] <= box[1]:
            self.computed[idx] = 1
            return
        crop = self.small.crop(box)
        sample = ImageStat.Stat(crop, self.strict.crop(box))
        if sample.count[0] >= 16:
            color = tuple(sample.median)
        else:
            soft_sample = ImageStat.Stat(crop, self.soft.crop(box))
            if soft_sample.count[0]:
                color = tuple(soft_sample.median)
            elif sample.count[0]:
                color = tuple(sample.median)
            else:
                color = self.fallback
        if self.remove_fringe and min(color) >= 250 and max(color) - min(color) <= 4:
            color = (255, 255, 255)
        self.colors.putpixel((x, y), color)
        self.computed[idx] = 1

    def ensure_mask(self, mask, cancel=None):
        bbox = mask.getbbox()
        if not bbox:
            return
        w, h, tile = self.size[0], self.size[1], self.tile
        tx0, ty0 = max(0, bbox[0] // tile), max(0, bbox[1] // tile)
        tx1, ty1 = min(self.cols, math.ceil(bbox[2] / tile)), min(self.rows, math.ceil(bbox[3] / tile))
        active = set()
        for ty in range(ty0, ty1):
            check_cancel(cancel)
            y0, y1 = ty * tile, min(h, (ty + 1) * tile)
            for tx in range(tx0, tx1):
                if mask.crop((tx * tile, y0, min(w, (tx + 1) * tile), y1)).getbbox():
                    active.add((tx, ty))
        if not active:
            return
        if self.smooth_background:
            expanded = set()
            for tx, ty in active:
                for dy in (-1, 0, 1):
                    ny = ty + dy
                    if 0 <= ny < self.rows:
                        for dx in (-1, 0, 1):
                            nx = tx + dx
                            if 0 <= nx < self.cols:
                                expanded.add((nx, ny))
            active = expanded
        for tx, ty in sorted(active):
            check_cancel(cancel)
            self._compute_tile(tx, ty)

    def ensure_all(self, cancel=None):
        for y in range(self.rows):
            check_cancel(cancel)
            for x in range(self.cols):
                self._compute_tile(x, y)

    def fill_full(self):
        return self.colors.resize((self.cols * self.tile, self.rows * self.tile),
            Image.Resampling.BILINEAR if self.smooth_background else Image.Resampling.NEAREST).crop((0, 0, *self.size))

    def fill_preview(self, target_size):
        tw, th = target_size
        w, h = self.size
        full_w = max(tw, round(tw * (self.cols * self.tile) / w))
        full_h = max(th, round(th * (self.rows * self.tile) / h))
        return self.colors.resize((full_w, full_h),
            Image.Resampling.BILINEAR if self.smooth_background else Image.Resampling.NEAREST).crop((0, 0, tw, th))

    def fill_box(self, box, cancel=None):
        x0, y0, x1, y1 = box
        tx0 = max(0, x0 // self.tile - 1)
        ty0 = max(0, y0 // self.tile - 1)
        tx1 = min(self.cols, math.ceil(x1 / self.tile) + 1)
        ty1 = min(self.rows, math.ceil(y1 / self.tile) + 1)
        for ty in range(ty0, ty1):
            check_cancel(cancel)
            for tx in range(tx0, tx1):
                self._compute_tile(tx, ty)
        sub_colors = self.colors.crop((tx0, ty0, tx1, ty1))
        sub_fill = sub_colors.resize(((tx1 - tx0) * self.tile, (ty1 - ty0) * self.tile),
            Image.Resampling.BILINEAR if self.smooth_background else Image.Resampling.NEAREST)
        ox, oy = tx0 * self.tile, ty0 * self.tile
        return sub_fill.crop((x0 - ox, y0 - oy, x1 - ox, y1 - oy))


@dataclass
class CleanupBase:
    """Cached automatic color-cleanup result; manual erasures compose on top without re-analysis."""
    image: Image.Image
    settings: CleanupSettings
    allowed: Image.Image | None
    auto_cleaned: Image.Image
    auto_mask: Image.Image
    seed: Image.Image
    paper_estimator: _PaperEstimator | None = None

    def estimator(self):
        if self.paper_estimator is None:
            self.paper_estimator = _PaperEstimator(
                self.image, self.seed,
                remove_fringe=self.settings.remove_fringe,
                smooth_background=self.settings.smooth_background)
        return self.paper_estimator


def analyze_image(image, settings=CleanupSettings(), *, allowed=None, cancel=None):
    """Run automatic color detection and paper estimation without manual erasures."""
    image = image.convert('RGB')
    if image.width * image.height > MAX_PIXELS:
        raise ValueError('单张图片超过 2400 万像素，请先缩小图片或选择转图片处理。')
    if allowed is not None and allowed.size != image.size:
        raise ValueError('处理范围与图片尺寸不一致。')
    settings.validate()
    check_cancel(cancel)
    foreground = None
    if settings.remove_fringe:
        mask, foreground, seed = _fringe_regions(image, settings, allowed, cancel)
    else:
        mask = color_mask(image, settings, cancel)
        if allowed is not None:
            mask = ImageChops.multiply(mask, allowed)
        seed = mask
    if not mask.getbbox():
        return CleanupBase(image, settings, allowed, image.copy(), mask, seed, None)
    estimator = _PaperEstimator(image, seed, remove_fringe=settings.remove_fringe,
                                smooth_background=settings.smooth_background)
    estimator.ensure_mask(mask, cancel)
    fill = estimator.fill_full()
    if foreground is not None:
        fill.paste(image.convert('L').convert('RGB'), mask=foreground)
    check_cancel(cancel)
    result = Image.composite(fill, image, mask)
    final_mask = _diff_mask(image, result)
    return CleanupBase(image, settings, allowed, result, final_mask, seed, estimator)


def compose_cleanup(base, *, erase=None, erase_fill=None, cancel=None):
    """Apply explicit manual erasures onto a cached CleanupBase, bit-exact with full clean_image."""
    if erase is None:
        return base.auto_cleaned.copy(), base.auto_mask.copy()
    if erase.size != base.image.size:
        raise ValueError('擦除范围与图片尺寸不一致。')
    fill_mode = base.settings.erase_fill if erase_fill is None else erase_fill
    if fill_mode not in ('paper', 'white'):
        raise ValueError('请选择白色或匹配纸面的擦除填充。')
    check_cancel(cancel)
    erase = erase.convert('L').point(_NONZERO)
    if base.allowed is not None:
        erase = ImageChops.multiply(erase, base.allowed)
    ebox = erase.getbbox()
    if not ebox:
        return base.auto_cleaned.copy(), base.auto_mask.copy()
    result = base.auto_cleaned.copy()
    erase_crop = erase.crop(ebox)
    if fill_mode == 'white':
        result.paste((255, 255, 255), ebox[:2], mask=erase_crop)
    else:
        paper_crop = base.estimator().fill_box(ebox, cancel)
        result.paste(paper_crop, ebox[:2], mask=erase_crop)
    final_mask = base.auto_mask.copy()
    final_mask.paste(_diff_mask(base.image.crop(ebox), result.crop(ebox)), ebox[:2])
    return result, final_mask


def clean_image(image, settings=CleanupSettings(), *, allowed=None, erase=None, cancel=None):
    """Return result and final binary mask. Outside it, RGB bytes are identical."""
    if erase is not None and erase.size != image.size:
        raise ValueError('擦除范围与图片尺寸不一致。')
    base = analyze_image(image, settings, allowed=allowed, cancel=cancel)
    return compose_cleanup(base, erase=erase, erase_fill=settings.erase_fill, cancel=cancel)


def _picture(page, xref, *, allow_gray=False):
    doc = page.parent
    width = int(doc.xref_get_key(xref, 'Width')[1])
    height = int(doc.xref_get_key(xref, 'Height')[1])
    if width * height > MAX_PIXELS:
        raise ValueError('单张图片超过 2400 万像素。')
    pix = p.Pixmap(doc, xref)
    if pix.width * pix.height > MAX_PIXELS:
        raise ValueError('单张图片超过 2400 万像素。')
    gray = allow_gray and pix.colorspace is not None and pix.colorspace.n == 1
    bits = doc.xref_get_key(xref, 'BitsPerComponent')[1]
    if (pix.alpha or pix.colorspace is None or pix.colorspace.n != 3 and not gray
            or bits not in (('1', '8') if gray else ('8',))
            or any(doc.xref_get_key(xref, key)[0] != 'null' for key in ('SMask', 'Mask', 'Decode'))):
        raise ValueError('该页图片含透明蒙版、特殊色彩空间或解码设置，暂不能安全替换。')
    return Image.frombytes('L' if gray else 'RGB', (pix.width, pix.height), pix.samples)


def _png(image):
    stream = BytesIO()
    image.save(stream, format='PNG')
    return base64.b64encode(stream.getvalue()).decode('ascii')


def _render(page, width=1100):
    scale = min(width / page.rect.width, max(2000, width * 1.8) / page.rect.height,
                math.sqrt(12_000_000 / page.rect.get_area()))
    pix = page.get_pixmap(matrix=p.Matrix(scale, scale), colorspace=p.csRGB, alpha=False)
    return Image.frombytes('RGB', (pix.width, pix.height), pix.samples)


def _annotation_candidates(page, settings, zones):
    mask, _ = zone_masks((1000, max(1, round(1000 * page.rect.height / page.rect.width))), zones)
    result = []
    for token, annot in identified_annotations(page):
        color = annot.colors.get('stroke') or annot.colors.get('fill') or ()
        if annot.type[0] not in ANNOT_TYPES or len(color) != 3:
            continue
        if page.parent.xref_get_key(annot.xref, 'ZhiXuSeam')[0] != 'null':
            continue
        rgb = tuple(max(0, min(255, round(c * 255))) for c in color)
        if not color_mask(Image.new('RGB', (1, 1), rgb), settings).getbbox():
            continue
        rect = annot.rect * page.rotation_matrix
        normal = (rect.x0 / page.rect.width, rect.y0 / page.rect.height,
                  rect.x1 / page.rect.width, rect.y1 / page.rect.height)
        box = (math.floor(normal[0] * mask.width), math.floor(normal[1] * mask.height),
               math.ceil(normal[2] * mask.width), math.ceil(normal[3] * mask.height))
        # An annotation is indivisible: require its entire box inside the allowed area.
        if box[0] < 0 or box[1] < 0 or box[2] > mask.width or box[3] > mask.height or not mask.crop(box).getbbox():
            continue
        if ImageStat.Stat(mask.crop(box)).extrema[0] != (255, 255):
            continue
        result.append(dict(id=token, kind=ANNOT_TYPES[annot.type[0]], rect=normal,
                           content=annot.info.get('content', '')[:100]))
    return result


def _hidden_spans(page):
    traces = page.get_texttrace()
    images = [(seq, p.Rect(box)) for seq, (kind, box) in enumerate(page.get_bboxlog()) if kind == 'fill-image']
    def hidden(span):
        return (span['type'] == 3 or span.get('opacity', 1) == 0
                or span.get('font', '').split('+')[-1] == 'GlyphLessFont'
                or any(seq > span['seqno'] and box.contains(p.Rect(span['bbox'])) for seq, box in images))
    return ([span for span in traces if hidden(span)], [span for span in traces if not hidden(span)])


def _remove_hidden(page):
    hidden, visible = _hidden_spans(page)
    if not hidden:
        return
    if any(a.type[0] == p.PDF_ANNOT_REDACT for a in iter_annotations(page)):
        raise ValueError('该页有待应用的涂黑批注，不能同时移除文字层；请选择保留旧文字层。')
    boxes = [p.Rect(span['bbox']) for span in hidden]
    if any(box.intersects(p.Rect(span['bbox'])) for box in boxes for span in visible):
        raise ValueError('隐藏文字与可见正文交叠，无法安全单独移除；请选择保留旧文字层，或明确转图片。')
    if any(box.intersects(widget.rect) for box in boxes for widget in (page.widgets() or ())):
        raise ValueError('隐藏文字与表单交叠，不能安全移除；请选择保留旧文字层。')
    original = _render(page)
    links = {link['xref']: page.parent.xref_object(link['xref']) for link in page.get_links()}
    for box in boxes:
        if not box.is_empty:
            page.add_redact_annot(box, fill=False, cross_out=False)
    page.apply_redactions(images=p.PDF_REDACT_IMAGE_NONE, graphics=p.PDF_REDACT_LINE_ART_NONE, text=p.PDF_REDACT_TEXT_REMOVE)
    # MuPDF also drops links intersecting redactions. Restore the raw dictionaries
    # to retain rotated rectangles, named actions and cross-page destinations.
    remaining = {link['xref'] for link in page.get_links()}
    missing = [data for xref, data in links.items() if xref not in remaining]
    if missing:
        doc = page.parent
        kind, value = doc.xref_get_key(page.xref, 'Annots')
        value = doc.xref_object(int(value.split()[0])) if kind == 'xref' else value if kind == 'array' else '[]'
        references = value.strip()[1:-1]
        for data in missing:
            xref = doc.get_new_xref()
            doc.update_object(xref, data)
            references += f' {xref} 0 R'
        doc.xref_set_key(page.xref, 'Annots', f'[{references}]')
    if _hidden_spans(page)[0] or ImageChops.difference(original, _render(page)).getbbox():
        raise ValueError('该页文字层无法在保留画面的前提下完整移除；请选择保留旧文字层。')


def _private_resources(page):
    """Detach inherited/shared dictionaries before binding new image objects."""
    doc, owner = page.parent, page.xref
    seen = set()
    while owner not in seen:
        seen.add(owner)
        kind, value = doc.xref_get_key(owner, 'Resources')
        if kind != 'null':
            break
        kind, parent = doc.xref_get_key(owner, 'Parent')
        if kind != 'xref':
            value = '<<>>'
            break
        owner = int(parent.split()[0])
    resources = doc.get_new_xref()
    doc.update_object(resources, doc.xref_object(int(value.split()[0])) if kind == 'xref' and value != '<<>>' else value)
    doc.xref_set_key(page.xref, 'Resources', f'{resources} 0 R')
    kind, value = doc.xref_get_key(resources, 'XObject')
    objects = doc.get_new_xref()
    doc.update_object(objects, doc.xref_object(int(value.split()[0])) if kind == 'xref' else value if kind == 'dict' else '<<>>')
    doc.xref_set_key(resources, 'XObject', f'{objects} 0 R')
    return objects


def apply_cleanup(page, edit):
    """Called by the existing preview and subprocess save replay."""
    options = dict(edit.details)
    doc = page.parent
    mode = options['mode']
    if mode == 'annotations':
        wanted = set(options['annotations'])
        found = [a for a in iter_annotations(page) if a.info.get('id') in wanted]
        if len(found) != len(wanted) or any(a.type[0] not in ANNOT_TYPES for a in found):
            raise ValueError('所选批注已发生变化，请重新预览。')
        for annot in found:
            page.delete_annot(annot)
        return
    if mode not in ('images', 'raster'):
        raise ValueError('未知的彩色笔迹清理方式。')
    if mode == 'images':
        replacements = options['replacements']
        objects = _private_resources(page) if replacements else None
        for name, digest, data in replacements:
            candidates = [item for item in page.get_images(full=True) if item[7] == name and item[9] == 0]
            if len(candidates) != 1:
                raise ValueError('页面图片结构已改变，请重新预览。')
            old = candidates[0][0]
            original = _picture(page, old, allow_gray=True)
            if sha256(original.tobytes()).hexdigest() != digest:
                raise ValueError('页面图片已改变，请重新预览。')
            # Never replace_image(old): its replacement would affect every shared page.
            clone = doc.get_new_xref()
            doc.update_object(clone, doc.xref_object(old))
            with Image.open(BytesIO(base64.b64decode(data, validate=True))) as replacement:
                if replacement.mode != original.mode or replacement.size != original.size:
                    raise ValueError('替换图片的尺寸或颜色格式无效。')
                pixels = replacement.tobytes()
            if original.mode == 'L': doc.xref_set_key(clone, 'BitsPerComponent', '8')
            # Retain the original color profile, interpolation and placement. Only
            # the losslessly decoded pixel data changes; JPEG predictors do not carry over.
            doc.xref_set_key(clone, 'Filter', 'null')
            doc.xref_set_key(clone, 'DecodeParms', 'null')
            doc.update_stream(clone, pixels, compress=True)
            doc.xref_set_key(objects, name, f'{clone} 0 R')
        if options['ocr'] == 'remove':
            _remove_hidden(page)
    else:
        _private_resources(page)
        contents = doc.get_new_xref()
        doc.update_object(contents, '<<>>')
        doc.update_stream(contents, b'')
        doc.xref_set_key(page.xref, 'Contents', f'{contents} 0 R')
        rotation = page.rotation
        try:
            page.set_rotation(0)
            page.insert_image(page.rect, stream=base64.b64decode(options['image'], validate=True), keep_proportion=False)
        finally:
            page.set_rotation(rotation)
    page._image_info = None


def resolve_cleanup_mode(store, ref, mode='auto', cancel=None):
    if mode != 'auto':
        return mode
    with store._render_page(ref, cancel) as page:
        if page.get_image_info():
            return 'images'
        return 'annotations' if any(a.type[0] in ANNOT_TYPES for a in iter_annotations(page)) else 'images'


def plan_page(store, ref, settings=CleanupSettings(), zones=CleanupZones(), *, mode='images',
              selected=(), ocr='ask', preview=False, preview_width=1100, cancel=None):
    """Build a self-contained immutable edit, without changing the source or workspace."""
    settings.validate()
    zones.validate()
    mode = resolve_cleanup_mode(store, ref, mode, cancel)
    store.require_operation([ref], 'copy')
    store.require_operation([ref], 'annotate' if mode == 'annotations' else 'content_edit')
    if ocr not in ('ask', 'keep', 'remove'):
        raise ValueError('请选择旧文字层的处理方式。')
    with store._render_page(ref, cancel) as source, p.open() as draft:
        draft.insert_pdf(source.parent, from_page=source.number, to_page=source.number)
        page = draft[0]
        page.set_rotation((source.rotation + ref.rotation) % 360)
        check_cancel(cancel)
        before = _render(page, preview_width) if preview else None
        candidates = _annotation_candidates(page, settings, zones) if mode == 'annotations' else []
        hidden = bool(_hidden_spans(page)[0])
        replacements, changed_pixels = [], 0
        options = dict(mode=mode, ocr=ocr)
        message = ''
        if mode == 'annotations':
            allowed = {a['id'] for a in candidates}
            if set(selected) - allowed:
                raise ValueError('所选批注不在当前颜色、局部范围或保护区之外，请重新筛选。')
            options['annotations'] = tuple(selected)
            changed_pixels = len(selected)
            message = f'可选批注 {len(candidates)} 项，已选 {len(selected)} 项；正文、链接与表单保留。'
        elif mode == 'images':
            infos = page.get_image_info(xrefs=True)
            images = page.get_images(full=True)
            if not infos:
                raise ValueError('该页没有可独立替换的扫描图片。压平矢量笔迹请明确选择“选中页转图片”。')
            if any(not info['xref'] for info in infos) or any(item[9] != 0 for item in images):
                raise ValueError('该页含内联图片或嵌套图形，暂不能安全替换；可明确选择“选中页转图片”。')
            for info in infos:
                check_cancel(cancel)
                manual = bool(zones.erased or zones.erased_strokes or zones.erased_ellipses)
                if info['colorspace'] == 1 and not manual:
                    # A grayscale image cannot contain the selected chromatic ink.
                    continue
                xref = info['xref']
                names = [item[7] for item in images if item[0] == xref and item[9] == 0]
                if len(names) != 1 or sum(i['xref'] == xref for i in infos) != 1:
                    raise ValueError('同页重复使用了同一图片，暂不能单独映射清理范围；可明确选择转图片。')
                if not re.fullmatch(r'[A-Za-z0-9_.-]+', names[0]):
                    raise ValueError('该页使用了特殊图片资源名称，暂不能安全替换；可明确选择转图片。')
                image = _picture(page, xref, allow_gray=manual)
                placement = p.Matrix(info['transform'])
                if not all(math.isfinite(v) for v in placement) or abs(placement.a * placement.d - placement.b * placement.c) < 1e-8:
                    raise ValueError('图片放置坐标无效，不能安全映射清理范围。')
                transform = page.derotation_matrix * ~placement * p.Matrix(image.width, image.height)
                allowed, _ = zone_masks(image.size, zones, transform, (page.rect.width, page.rect.height))
                erased = erasure_mask(image.size, zones, transform, (page.rect.width, page.rect.height)) if (zones.erased or zones.erased_strokes or zones.erased_ellipses) else None
                cleaned, mask = clean_image(image, settings, allowed=allowed, erase=erased, cancel=cancel)
                if mask.getbbox():
                    if image.mode == 'L': cleaned = cleaned.convert('L')
                    replacements.append((names[0], sha256(image.tobytes()).hexdigest(), _png(cleaned)))
                    changed_pixels += mask.histogram()[255]
            options['replacements'] = tuple(replacements)
            if hidden and changed_pixels and ocr == 'ask' and not preview:
                raise ValueError('检测到 OCR / 隐藏文字层，请明确选择保留或移除；保留时旧答案仍可能被搜索和复制。')
            message = f'识别到 {changed_pixels:,} 个图片像素；原生文字与矢量内容保留。'
            if hidden:
                message += ' 检测到隐藏文字层：' + ('将移除处理页的整页隐藏文字。' if ocr == 'remove' else '旧答案可能仍可搜索或复制，请选择文字层处理方式。')
        elif mode == 'raster':
            if page.first_widget:
                raise ValueError('含表单的页暂不支持转图片清理；请使用原生批注或图片清理方式。')
            scale = min(300 / 72, 4200 / max(page.rect.width, page.rect.height))
            pix = page.get_pixmap(matrix=p.Matrix(scale, scale), colorspace=p.csRGB, alpha=False, annots=False)
            image = Image.frombytes('RGB', (pix.width, pix.height), pix.samples)
            allowed, _ = zone_masks(image.size, zones)
            erased = erasure_mask(image.size, zones) if (zones.erased or zones.erased_strokes or zones.erased_ellipses) else None
            cleaned, mask = clean_image(image, settings, allowed=allowed, erase=erased, cancel=cancel)
            changed_pixels = mask.histogram()[255]
            if page.rotation:
                cleaned = cleaned.rotate(page.rotation, expand=True)
            options['image'] = _png(cleaned)
            message = '仅选中页转为图片，原生文字、矢量及 OCR 文字层不保留；链接与独立批注保留。'
        else:
            raise ValueError('请选择清理方式。')
        edit = PageEdit('color_cleanup', details=tuple(options.items())) if changed_pixels else None
        after = before
        if preview and edit:
            from app.pdfedits import apply_edits
            apply_edits(page, (edit,))
            after = _render(page, preview_width)
        check_cancel(cancel)
        mask = None
        if preview:
            diff = ImageChops.difference(before, after)
            r, g, b = diff.split()
            mask = ImageChops.lighter(ImageChops.lighter(r, g), b).point(lambda v: 255 if v else 0)
        return dict(edit=edit, before=before, after=after, mask=mask, candidates=candidates,
                    hidden=hidden, changed=changed_pixels, message=message, mode=mode)


def _preview_dimensions(width, height, preview_width):
    scale = min(preview_width / width, max(2000, preview_width * 1.8) / height,
                math.sqrt(12_000_000 / (width * height)))
    return max(1, round(width * scale)), max(1, round(height * scale))


def _is_upright_full_scan(page, info, image, transform, visible_spans):
    if image.mode != 'RGB' or visible_spans or page.get_drawings() or page.first_widget:
        return False
    if any(True for _ in iter_annotations(page)):
        return False
    dw, dh = page.rect.width, page.rect.height
    bbox = p.Rect(info['bbox']) * page.rotation_matrix
    if (abs(bbox.x0) > 0.5 or abs(bbox.y0) > 0.5
            or abs(bbox.x1 - dw) > 0.5 or abs(bbox.y1 - dh) > 0.5):
        return False
    if not (abs(transform.b) < 1e-4 and abs(transform.c) < 1e-4
            and transform.a > 0 and transform.d > 0
            and abs(transform.e) < 2.0 and abs(transform.f) < 2.0
            and abs(transform.a * dw - image.width) < 3.0
            and abs(transform.d * dh - image.height) < 3.0):
        return False
    # Cheap 96px thumbnail parity check catches content-stream clipping, opacity,
    # blend modes, and non-sRGB ICC transforms uniformly.
    thumb = _render(page, 96)
    direct = image.resize(thumb.size, Image.Resampling.BILINEAR)
    diff = ImageChops.difference(thumb.filter(ImageFilter.BoxBlur(2)), direct.filter(ImageFilter.BoxBlur(2)))
    stat = ImageStat.Stat(diff)
    return max(hi for _, hi in stat.extrema) <= 24 and max(stat.mean) <= 6


class PreviewSession:
    """Two-layer per-page preview cache separating PDF decode & auto-cleanup from manual erasures."""

    def __init__(self):
        self.clear()

    def clear(self):
        self._auto_key = None
        self._auto_bases = None
        self._compose_key = None
        self._composed = None
        self._before_cache = {}
        self._ocr_remove_checked = None
        self._page_data = None
        self._page_key = None
        self.auto_recomputes = 0

    def has_auto_cache(self, ref, mode, settings, zones):
        if self._page_key != (ref, mode) or self._auto_bases is None:
            return False
        auto_key = (settings.target_colors(), settings.tolerance, settings.faint,
                    settings.smooth_background, settings.remove_fringe,
                    zones.region, zones.protected, zones.protected_ellipses, zones.strokes)
        return self._auto_key == auto_key

    def _load_page(self, store, ref, mode, cancel):
        with store._render_page(ref, cancel) as source, p.open() as draft:
            draft.insert_pdf(source.parent, from_page=source.number, to_page=source.number)
            page = draft[0]
            page.set_rotation((source.rotation + ref.rotation) % 360)
            check_cancel(cancel)
            hidden_spans, visible_spans = _hidden_spans(page)
            hidden = bool(hidden_spans)
            page_size = (page.rect.width, page.rect.height)
            rotation = page.rotation
            if mode == 'images':
                infos = page.get_image_info(xrefs=True)
                images = page.get_images(full=True)
                if not infos:
                    raise ValueError('该页没有可独立替换的扫描图片。压平矢量笔迹请明确选择“选中页转图片”。')
                if any(not info['xref'] for info in infos) or any(item[9] != 0 for item in images):
                    raise ValueError('该页含内联图片或嵌套图形，暂不能安全替换；可明确选择“选中页转图片”。')
                items = []
                for info in infos:
                    check_cancel(cancel)
                    xref = info['xref']
                    is_gray = info['colorspace'] == 1
                    names = [item[7] for item in images if item[0] == xref and item[9] == 0]
                    gray_error = None
                    name = names[0] if len(names) == 1 else ''
                    if len(names) != 1 or sum(i['xref'] == xref for i in infos) != 1:
                        err = '同页重复使用了同一图片，暂不能单独映射清理范围；可明确选择转图片。'
                        if not is_gray:
                            raise ValueError(err)
                        gray_error = err
                    elif not re.fullmatch(r'[A-Za-z0-9_.-]+', name):
                        err = '该页使用了特殊图片资源名称，暂不能安全替换；可明确选择转图片。'
                        if not is_gray:
                            raise ValueError(err)
                        gray_error = err
                    image = None
                    if not is_gray:
                        image = _picture(page, xref, allow_gray=False)
                    elif gray_error is None:
                        try:
                            image = _picture(page, xref, allow_gray=True)
                        except ValueError as exc:
                            gray_error = str(exc)
                    placement = p.Matrix(info['transform'])
                    if not all(math.isfinite(v) for v in placement) or abs(placement.a * placement.d - placement.b * placement.c) < 1e-8:
                        err = '图片放置坐标无效，不能安全映射清理范围。'
                        if not is_gray:
                            raise ValueError(err)
                        gray_error = gray_error or err
                        image = None
                    transform = (page.derotation_matrix * ~placement * p.Matrix(image.width, image.height)
                                 if image is not None else None)
                    items.append(dict(name=name, xref=xref, info=info, image=image,
                                      is_gray=is_gray, gray_error=gray_error, transform=transform))
                pure_scan = (len(items) == 1 and items[0]['image'] is not None
                             and _is_upright_full_scan(page, items[0]['info'], items[0]['image'],
                                                       items[0]['transform'], visible_spans))
            elif mode == 'raster':
                if page.first_widget:
                    raise ValueError('含表单的页暂不支持转图片清理；请使用原生批注或图片清理方式。')
                scale = min(300 / 72, 4200 / max(page.rect.width, page.rect.height))
                pix = page.get_pixmap(matrix=p.Matrix(scale, scale), colorspace=p.csRGB, alpha=False, annots=False)
                image = Image.frombytes('RGB', (pix.width, pix.height), pix.samples)
                items = [dict(name=None, xref=0, info=None, image=image, is_gray=False, gray_error=None, transform=None)]
                pure_scan = not any(True for _ in iter_annotations(page))
            else:
                raise ValueError('请选择清理方式。')
            # Reset derived caches before publishing the new page key.
            self._auto_key = None
            self._auto_bases = None
            self._compose_key = None
            self._composed = None
            self._before_cache = {}
            self._ocr_remove_checked = None
            self._page_data = dict(mode=mode, hidden=hidden, page_size=page_size, rotation=rotation,
                                   items=items, pure_scan=pure_scan)
            self._page_key = (ref, mode)

    def _validate_ocr_remove(self, store, ref, cancel):
        if self._ocr_remove_checked is None:
            try:
                with store._render_page(ref, cancel) as source, p.open() as draft:
                    draft.insert_pdf(source.parent, from_page=source.number, to_page=source.number)
                    page = draft[0]
                    page.set_rotation((source.rotation + ref.rotation) % 360)
                    _remove_hidden(page)
                self._ocr_remove_checked = ''
            except ValueError as exc:
                self._ocr_remove_checked = str(exc)
        if self._ocr_remove_checked:
            raise ValueError(self._ocr_remove_checked)

    def preview(self, store, ref, settings=CleanupSettings(), zones=CleanupZones(), *,
                mode='images', ocr='ask', preview_width=1100, cancel=None):
        """Render a live preview reusing cached PDF decoding and automatic color cleanup."""
        settings.validate()
        zones.validate()
        mode = resolve_cleanup_mode(store, ref, mode, cancel)
        if mode == 'annotations':
            return None
        store.require_operation([ref], 'copy')
        store.require_operation([ref], 'content_edit')
        if ocr not in ('ask', 'keep', 'remove'):
            raise ValueError('请选择旧文字层的处理方式。')
        if self._page_key != (ref, mode):
            self._load_page(store, ref, mode, cancel)
        data = self._page_data
        page_size = data['page_size']
        manual = bool(zones.erased or zones.erased_strokes or zones.erased_ellipses)
        if manual and mode == 'images':
            # Re-check deferred grayscale image errors only when manual erasing targets the page.
            for item in data['items']:
                if item['is_gray'] and item['gray_error']:
                    raise ValueError(item['gray_error'])

        auto_key = (settings.target_colors(), settings.tolerance, settings.faint,
                    settings.smooth_background, settings.remove_fringe,
                    zones.region, zones.protected, zones.protected_ellipses, zones.strokes)
        if self._auto_key != auto_key:
            protect_zones = CleanupZones(region=zones.region, protected=zones.protected,
                                         protected_ellipses=zones.protected_ellipses, strokes=zones.strokes)
            bases = []
            for item in data['items']:
                check_cancel(cancel)
                img = item['image']
                if img is None:
                    bases.append((item, None))
                    continue
                allowed, _ = zone_masks(img.size, protect_zones, item['transform'], page_size)
                if item['is_gray']:
                    empty = Image.new('L', img.size)
                    base = CleanupBase(img.convert('RGB'), settings, allowed, img.convert('RGB'), empty, empty, None)
                else:
                    base = analyze_image(img, settings, allowed=allowed, cancel=cancel)
                bases.append((item, base))
            self._compose_key = None
            self._composed = None
            self._auto_bases = bases
            self._auto_key = auto_key
            self.auto_recomputes += 1

        compose_key = (auto_key, settings.erase_fill, zones.erased, zones.erased_strokes, zones.erased_ellipses)
        if self._compose_key != compose_key:
            outputs, changed_pixels = [], 0
            paper_estimator = None
            for item, base in self._auto_bases:
                check_cancel(cancel)
                if base is None or (item['is_gray'] and not manual):
                    outputs.append((item, None, 0))
                    continue
                erased = (_region_mask(item['image'].size, zones.erased, zones.erased_ellipses,
                                       zones.erased_strokes, item['transform'], page_size)
                          if manual else None)
                cleaned, mask = compose_cleanup(base, erase=erased, erase_fill=settings.erase_fill, cancel=cancel)
                changed = mask.histogram()[255] if mask.getbbox() else 0
                if changed:
                    if item['image'].mode == 'L':
                        cleaned = cleaned.convert('L')
                    outputs.append((item, cleaned, changed))
                    changed_pixels += changed
                else:
                    outputs.append((item, None, 0))
                if paper_estimator is None and settings.erase_fill == 'paper' and data['pure_scan'] and not item['is_gray']:
                    est = base.estimator()
                    est.ensure_all(cancel)
                    paper_estimator = est
            self._composed = dict(outputs=outputs, changed=changed_pixels, paper_estimator=paper_estimator)
            self._compose_key = compose_key

        composed = self._composed
        changed_pixels = composed['changed']
        if mode == 'images' and ocr == 'remove' and data['hidden'] and changed_pixels:
            self._validate_ocr_remove(store, ref, cancel)
        pw, ph = _preview_dimensions(*page_size, preview_width)
        if data['pure_scan']:
            orig_img = data['items'][0]['image']
            before = self._before_cache.get(preview_width)
            if before is None:
                before = orig_img if orig_img.size == (pw, ph) else orig_img.resize((pw, ph), Image.Resampling.BILINEAR)
                self._before_cache[preview_width] = before
            cleaned_img = composed['outputs'][0][1]
            if cleaned_img is None:
                after = before
            else:
                after = cleaned_img if cleaned_img.size == (pw, ph) else cleaned_img.resize((pw, ph), Image.Resampling.BILINEAR)
        else:
            before = self._before_cache.get(preview_width)
            with store._render_page(ref, cancel) as source, p.open() as draft:
                draft.insert_pdf(source.parent, from_page=source.number, to_page=source.number)
                page = draft[0]
                page.set_rotation((source.rotation + ref.rotation) % 360)
                if before is None:
                    before = _render(page, preview_width)
                    self._before_cache[preview_width] = before
                if not changed_pixels:
                    after = before
                elif mode == 'raster':
                    cleaned = composed['outputs'][0][1]
                    if page.rotation:
                        cleaned = cleaned.rotate(page.rotation, expand=True)
                    stream = BytesIO()
                    cleaned.save(stream, format='PNG', compress_level=1)
                    _private_resources(page)
                    contents = draft.get_new_xref()
                    draft.update_object(contents, '<<>>')
                    draft.update_stream(contents, b'')
                    draft.xref_set_key(page.xref, 'Contents', f'{contents} 0 R')
                    rotation = page.rotation
                    try:
                        page.set_rotation(0)
                        page.insert_image(page.rect, stream=stream.getvalue(), keep_proportion=False)
                    finally:
                        page.set_rotation(rotation)
                    page._image_info = None
                    after = _render(page, preview_width)
                else:
                    objects = _private_resources(page)
                    for item, cleaned, changed in composed['outputs']:
                        if not changed or cleaned is None:
                            continue
                        candidates = [it for it in page.get_images(full=True) if it[7] == item['name'] and it[9] == 0]
                        if len(candidates) != 1:
                            raise ValueError('页面图片结构已改变，请重新预览。')
                        old = candidates[0][0]
                        clone = draft.get_new_xref()
                        draft.update_object(clone, draft.xref_object(old))
                        if item['image'].mode == 'L':
                            draft.xref_set_key(clone, 'BitsPerComponent', '8')
                        draft.xref_set_key(clone, 'Filter', 'null')
                        draft.xref_set_key(clone, 'DecodeParms', 'null')
                        # Uncompressed pixel stream in temporary preview draft skips PNG/zlib round-trip.
                        draft.update_stream(clone, cleaned.tobytes(), compress=False)
                        draft.xref_set_key(objects, item['name'], f'{clone} 0 R')
                    page._image_info = None
                    after = _render(page, preview_width)
        check_cancel(cancel)
        mask = _diff_mask(before, after) if changed_pixels else Image.new('L', before.size)
        if mode == 'raster':
            message = '仅选中页转为图片，原生文字、矢量及 OCR 文字层不保留；链接与独立批注保留。'
        else:
            message = f'识别到 {changed_pixels:,} 个图片像素；原生文字与矢量内容保留。'
            if data['hidden']:
                message += ' 检测到隐藏文字层：' + ('将移除处理页的整页隐藏文字。' if ocr == 'remove' else '旧答案可能仍可搜索或复制，请选择文字层处理方式。')
        paper_est = composed['paper_estimator']
        paper_preview = paper_est.fill_preview(before.size) if paper_est is not None else None
        return dict(edit=None, before=before, after=after, mask=mask, candidates=[],
                    hidden=data['hidden'], changed=changed_pixels, message=message, mode=mode,
                    paper_fill=paper_preview)


def prepare_cleanup(store, pages, indices, settings=CleanupSettings(), *, zones=None, mode='images',
                    selected=None, ocr='ask', progress=None, cancel=None):
    indices = list(dict.fromkeys(indices))
    if not indices or any(type(i) is not int or not 0 <= i < len(pages) for i in indices):
        raise ValueError('请选择有效的处理页码。')
    changes = {}
    for step, row in enumerate(indices):
        check_cancel(cancel)
        if progress:
            progress(step, len(indices), f'正在清理第 {row + 1} 页…')
        try:
            result = plan_page(store, pages[row], settings, (zones or {}).get(row, CleanupZones()),
                mode=mode, selected=(selected or {}).get(row, ()), ocr=ocr, cancel=cancel)
        except ValueError as exc:
            raise ValueError(f'第 {row + 1} 页：{exc}') from exc
        if result['edit']:
            # Rehearse every edit before returning any workspace changes.
            prepared = pages[row].edited(result['edit'])
            with store._render_page(prepared, cancel):
                pass
            changes[row] = prepared
    check_cancel(cancel)
    if progress:
        progress(len(indices), len(indices), '清理页面已准备好')
    return changes
