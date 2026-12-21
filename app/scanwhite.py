"""Paper proposals and local illumination correction using the shipped Pillow."""
from dataclasses import dataclass
from io import BytesIO
from math import hypot, isfinite, sqrt
import re
from statistics import median

from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageMath, ImageOps, ImageStat
import pymupdf as p

from app.output import check_cancel, cancellable_lock
from app.workspace import PageRef

FULL_PAGE = ((0., 0.), (1., 0.), (1., 1.), (0., 1.))
SHOW_THROUGH_THRESHOLD = 60
# ImageMath promotes each channel to 32 bits. Keep the temporary planes
# bounded independently of the scan's resolution.
_CORRECTION_PIXELS = 256 * 1024


@dataclass(frozen=True)
class PaperProposal:
    quad: tuple = FULL_PAGE
    confidence: float = 0.
    message: str = '未找到可靠纸边，暂时保留整页；可框选或拖动四角。'


def _cross(a, b, c):
    return (b[0]-a[0])*(c[1]-a[1]) - (b[1]-a[1])*(c[0]-a[0])


def _area(points):
    return abs(sum(a[0]*b[1]-b[0]*a[1] for a,b in zip(points, (*points[1:],points[0])))) / 2


def valid_quad(quad):
    return (len(quad) == 4 and all(len(point) == 2 and all(isfinite(v) and 0 <= v <= 1 for v in point) for point in quad)
            and all(_cross(quad[i-1],quad[i],quad[(i+1)%4]) > .0001 for i in range(4))
            and _area(quad) >= .025)


def inset_region(quad,margin=.01):
    """Small, visible inner margin for scanner borders and neighboring paper edges."""
    if not valid_quad(quad) or not 0<=margin<=.1:
        raise ValueError('向内裁边的范围无效。')
    def point(u,v):
        return tuple((1-u)*(1-v)*quad[0][axis]+u*(1-v)*quad[1][axis]
            +u*v*quad[2][axis]+(1-u)*v*quad[3][axis] for axis in (0,1))
    result=tuple(point(u,v) for u,v in ((margin,margin),(1-margin,margin),
                                     (1-margin,1-margin),(margin,1-margin)))
    if not valid_quad(result):
        raise ValueError('区域已经很小，请拖动四角调整。')
    return result


def _hull(points):
    points = sorted(set(points))
    def half(values):
        result = []
        for point in values:
            while len(result)>1 and _cross(result[-2],result[-1],point)<=0:
                result.pop()
            result.append(point)
        return result
    return half(points)[:-1] + half(reversed(points))[:-1]


def _boundary_line(points):
    """Fit the dominant straight boundary, ignoring small attached paper/backgrounds."""
    probes=points[::max(1,len(points)//20)]
    best=[]
    for i,(x,y) in enumerate(probes):
        for u,v in probes[i+1:]:
            if abs(u-x)<12:
                continue
            slope=(v-y)/(u-x)
            if abs(slope)>.65:
                continue
            offset=y-slope*x
            inline=[(a,b) for a,b in points if abs(b-slope*a-offset)<2.2]
            if len(inline)>len(best):
                best=inline
    if len(best)<max(12,len(points)*.42):
        return None
    mx,my=(sum(v[i] for v in best)/len(best) for i in range(2))
    slope=sum((x-mx)*(y-my) for x,y in best)/max(1,sum((x-mx)**2 for x,y in best))
    return slope,my-slope*mx


def _boundary_quad(spans,columns,w,h,fallback):
    top=_boundary_line([(x,ends[0]) for x,ends in sorted(columns.items())])
    bottom=_boundary_line([(x,ends[1]) for x,ends in sorted(columns.items())])
    left=_boundary_line([(y,ends[0]) for y,ends in sorted(spans.items())])
    right=_boundary_line([(y,ends[1]) for y,ends in sorted(spans.items())])
    def through(a,b,swap=False):
        if swap:
            a,b=(a[1],a[0]),(b[1],b[0])
        if abs(b[0]-a[0])<1e-5:
            return None
        slope=(b[1]-a[1])/(b[0]-a[0])
        return slope,a[1]-slope*a[0]
    sides=(through(fallback[0],fallback[1]),through(fallback[3],fallback[2]),
           through(fallback[0],fallback[3],True),through(fallback[1],fallback[2],True))
    top,bottom,left,right=tuple(found or old for found,old in zip((top,bottom,left,right),sides))
    if any(line is None for line in (top,bottom,left,right)):
        return None
    if right[1]>=w-2 and abs(right[0])<.01:
        right=sides[3]
    if left[1]<=1 and abs(left[0])<.01:
        left=sides[2]
    def meet(horizontal,vertical,dx,dy):
        a,b=horizontal; c,d=vertical
        b+=dy; d+=dx
        x=(c*b+d)/(1-c*a); y=a*x+b
        return max(0,min(1,x/(w-1))),max(0,min(1,y/(h-1)))
    quad=(meet(top,left,-2,-2),meet(top,right,2,-2),meet(bottom,right,2,2),meet(bottom,left,-2,2))
    return quad if valid_quad(quad) else None


def recommend_paper(image, cancel=None):
    """Conservative neutral-paper segmentation; every proposal needs visual review.

    Deliberately falls back on a full page for low-contrast or busy backgrounds.
    It does not use image-specific coordinates, OCR, or an optional CV runtime.
    """
    sample = image.convert('RGB')
    sample.thumbnail((360,480))
    w,h = sample.size
    if min(w,h)<40:
        return PaperProposal()
    center = sample.crop((w//4,h//5,3*w//4,4*h//5))
    pixels = list(center.get_flattened_data())
    brightness = median((r+g+b)/3 for r,g,b in pixels)
    paper = [(r-g,b-g) for r,g,b in pixels if (r+g+b)/3 >= brightness]
    rg,bg = (median(value[i] for value in paper) for i in range(2))
    all_pixels = list(sample.get_flattened_data())
    edges = ImageOps.grayscale(sample).filter(ImageFilter.FIND_EDGES)
    edge_pixels = edges.load()
    best = None
    for tolerance in (12,20,30):
        check_cancel(cancel)
        mask = Image.new('L',(w,h))
        mask.putdata([255 if (r+g+b)/3 > max(55,brightness*.55)
            and abs(r-g-rg)<tolerance and abs(b-g-bg)<tolerance else 0 for r,g,b in all_pixels])
        mask = mask.filter(ImageFilter.MaxFilter(5)).filter(ImageFilter.MinFilter(5))
        remaining = bytearray(mask.tobytes())
        largest, largest_count, largest_spans, largest_columns = [],0,{},{}
        # Connected components on a bounded thumbnail; collect only each row's extent.
        for seed in range(w*h):
            if remaining[seed] == 0:
                continue
            queue, count, spans, columns = [seed],0,{},{}
            remaining[seed]=0
            while queue:
                pos=queue.pop(); y,x=divmod(pos,w); count+=1
                left,right=spans.get(y,(x,x)); spans[y]=(min(x,left),max(x,right))
                top,bottom=columns.get(x,(y,y)); columns[x]=(min(y,top),max(y,bottom))
                for nxt in (pos-w if y else -1,pos+w if y+1<h else -1,
                            pos-1 if x else -1,pos+1 if x+1<w else -1):
                    if nxt>=0 and remaining[nxt]:
                        remaining[nxt]=0; queue.append(nxt)
            if count>largest_count:
                largest_count=count
                largest_spans,largest_columns=spans,columns
                largest=[point for y,(left,right) in spans.items() for point in ((left,y),(right,y))]
        if largest_count < w*h*.2:
            continue
        hull = _hull(largest)
        while len(hull)>4:
            index=min(range(len(hull)),key=lambda i:abs(_cross(hull[i-1],hull[i],hull[(i+1)%len(hull)])))
            hull.pop(index)
        if len(hull)!=4:
            continue
        start=min(range(4),key=lambda i:sum(hull[i]))
        hull=hull[start:]+hull[:start]
        quad=tuple((x/(w-1),y/(h-1)) for x,y in hull)
        boundary=_boundary_quad(largest_spans,largest_columns,w,h,hull)
        if boundary is not None:
            quad=boundary
            hull=[(x*(w-1),y*(h-1)) for x,y in quad]
        if not valid_quad(quad):
            continue
        area=_area(hull)
        fill=min(1,largest_count/max(area,1))
        line=[]
        for a,b in zip(hull,(*hull[1:],hull[0])):
            for step in range(3,47):
                x=round(a[0]+(b[0]-a[0])*step/50); y=round(a[1]+(b[1]-a[1])*step/50)
                line.append(max(edge_pixels[max(1,min(w-2,x+dx)),max(1,min(h-2,y+dy))]
                                for dx,dy in ((0,0),(-1,0),(1,0),(0,-1),(0,1))))
        edge=sum(line)/len(line)
        score=fill*.5+min(edge/70,1)*.3+min(area/(w*h),.8)*.2
        if fill>=.75 and area/(w*h)<.97 and edge>=14 and (best is None or score>best[0]):
            best=(score,quad)
    if best is None or best[0]<.64:
        return PaperProposal()
    return PaperProposal(best[1],min(.95,best[0]),'已推荐纸张范围，请核对四角；残留细边可向内裁一点或拖动调整。')


def crop_paper(image, quad=FULL_PAGE):
    if not valid_quad(quad):
        raise ValueError('纸张四角须按顺序围成有效区域，至少保留页面的 2.5%。')
    if tuple(quad)==FULL_PAGE:
        return image.copy()
    points=[(x*(image.width-1),y*(image.height-1)) for x,y in quad]
    distance=lambda a,b:hypot(a[0]-b[0],a[1]-b[1])
    width=max(2,round((distance(points[0],points[1])+distance(points[3],points[2]))/2))
    height=max(2,round((distance(points[0],points[3])+distance(points[1],points[2]))/2))
    # Solve the eight projective coefficients mapping output pixels to input pixels.
    matrix=[]
    for (u,v),(x,y) in zip(((0,0),(width-1,0),(width-1,height-1),(0,height-1)),points):
        matrix.extend(([u,v,1,0,0,0,-x*u,-x*v,x],[0,0,0,u,v,1,-y*u,-y*v,y]))
    for col in range(8):
        pivot=max(range(col,8),key=lambda row:abs(matrix[row][col]))
        matrix[col],matrix[pivot]=matrix[pivot],matrix[col]
        divisor=matrix[col][col]
        if abs(divisor)<1e-10:
            raise ValueError('纸张范围过窄，请重新框选。')
        matrix[col]=[value/divisor for value in matrix[col]]
        for row in range(8):
            if row!=col:
                factor=matrix[row][col]
                matrix[row]=[a-factor*b for a,b in zip(matrix[row],matrix[col])]
    return image.transform((width,height),Image.Transform.PERSPECTIVE,
        [row[8] for row in matrix],Image.Resampling.BICUBIC,fillcolor='white')


def _fade_show_through(gray, strength, cancel):
    """Lighten diffuse marks while protecting ink and connected fine strokes."""
    def ramp(image, start, end):
        return image.point(lambda v:max(0,min(255,round(255*(v-start)/(end-start)))))

    # At print resolution a stroke spans more pixels, so its contrast against
    # its immediate neighbours is lower than in the downsampled preview.
    scale=max(0,min(1,(max(gray.size)-500)/1500))
    edge=ImageChops.subtract(gray.filter(ImageFilter.BoxBlur(1)),gray)
    sharp=ramp(edge,12-3*scale,18-5*scale)
    # Require roughly four sharp pixels in a 5x5 area, not a lone dark fleck.
    support=ramp(sharp.filter(ImageFilter.BoxBlur(2)),34,51)
    keep=ImageChops.lighter(ramp(gray,184,154),ImageChops.multiply(sharp,support))
    check_cancel(cancel)

    # Even weaker edges count when aligned along a short ruling or dash.
    weak=ramp(edge,10,12)
    runs=ImageChops.lighter(weak.filter(ImageFilter.BoxBlur((2,0))),
                            weak.filter(ImageFilter.BoxBlur((0,2))))
    keep=ImageChops.lighter(keep,ramp(runs,204,235))
    del edge,sharp,support,weak,runs
    check_cancel(cancel)

    # A faint one-pixel line crosses about 7 of 49 pixels, at any angle.
    # Check that this density persists over neighbouring windows too.
    ink=ramp(gray,253,246)
    density=ink.filter(ImageFilter.BoxBlur(3))
    thin=ImageChops.multiply(ink,density.point(lambda v:max(0,255-abs(v-36)*16)))
    line=ramp(thin.filter(ImageFilter.BoxBlur(3)),23,31)
    keep=ImageChops.lighter(keep,ImageChops.multiply(thin,line))

    # Spread protection over anti-aliased edges, without drawing across gaps.
    amount=.92*(strength-SHOW_THROUGH_THRESHOLD)/(100-SHOW_THROUGH_THRESHOLD)
    fade=keep.filter(ImageFilter.BoxBlur(2)).point(lambda v:round(255*amount*max(0,1-v/10)))
    return ImageChops.screen(gray,fade)


def _paper_max(gray, radius):
    """Square maximum, using separable, overlapping spans instead of a rank sort."""
    # Keep a halo: an intermediate span centred just off the page may still
    # contain the boundary pixel needed by the next, wider step.
    gray = ImageOps.expand(gray, border=radius, fill=0)
    w, h = gray.size
    for horizontal in (True, False):
        reach = 0
        while reach < radius:
            step = min(radius - reach, 2 * reach + 1)
            dx, dy = (step, 0) if horizontal else (0, step)
            # crop pads with zero, which cannot raise a maximum at a page edge.
            a = gray.crop((-dx, -dy, w - dx, h - dy))
            b = gray.crop((dx, dy, w + dx, h + dy))
            gray = ImageChops.lighter(gray, ImageChops.lighter(a, b))
            reach += step
    return gray.crop((radius, radius, w - radius, h - radius))


def _correction_strips(size):
    width, height = size
    rows = max(1, _CORRECTION_PIXELS // width)
    for top in range(0, height, rows):
        yield 0, top, width, min(top + rows, height)


def _correct_channel(channel, background):
    return ImageMath.lambda_eval(
        lambda d: d['convert'](d['a'] * 255 / d['b'], 'L'), a=channel, b=background)


def _print_luminance(image, cancel):
    """Correct illumination before clipping any faint strokes to white."""
    gray = image.convert('L')
    small = gray
    if max(gray.size) > 1100:
        small = gray.copy()
        small.thumbnail((1100, 1100))
    radius = max(1, round(max(small.size) / 90) // 2)
    paper = _paper_max(small, radius)
    check_cancel(cancel)
    lo, hi = paper.getextrema()
    if lo == 255:
        return gray, paper
    if lo == hi:
        return gray.point(lambda v: min(255, v * 255 // max(32, hi))), paper
    paper = paper.filter(ImageFilter.GaussianBlur(radius + .5)).point(lambda v: max(32, v))
    bg = paper.resize(gray.size, Image.Resampling.BILINEAR) if small is not gray else paper
    normalized = Image.new('L', gray.size)
    for box in _correction_strips(gray.size):
        check_cancel(cancel)
        normalized.paste(_correct_channel(gray.crop(box), bg.crop(box)), box)
    return normalized, paper


def _trace_strokes(signal, cancel):
    """Hysteresis on 8-connected runs. Only seeded components can protect ink."""
    if not signal.getbbox():
        return None
    width, height = signal.size
    rows = signal.tobytes()
    runs, parents, bounds = [], [], []
    pattern = re.compile(b'[^\x00]+')

    def root(i):
        while parents[i] != i:
            parents[i] = parents[parents[i]]
            i = parents[i]
        return i

    previous = []
    for y in range(height):
        if y % 32 == 0:
            check_cancel(cancel)
        offset = y * width
        current = []
        cursor = 0
        for match in pattern.finditer(rows, offset, offset + width):
            x, stop = match.start() - offset, match.end() - offset
            while cursor < len(previous) and previous[cursor][1] < x:
                cursor += 1
            k, label = cursor, None
            while k < len(previous) and previous[k][0] <= stop:
                other = root(previous[k][2])
                if label is None:
                    label = other
                elif other != label:
                    parents[other] = label
                k += 1
            if label is None:
                label = len(parents)
                parents.append(label)
                bounds.append([x, stop, y, y, 0, 0])
            current.append((x, stop, label))
            runs.append((x, stop, y, label, max(match[0])))
            # Bound bookkeeping on noisy photographs. The normal print and
            # ruling masks still apply when no reliable paths can be tracked.
            if len(runs) > 75000:
                return None
        previous = current

    for x, stop, y, label, seed in runs:
        b = bounds[root(label)]
        b[0], b[1] = min(b[0], x), max(b[1], stop)
        b[2], b[3] = min(b[2], y), max(b[3], y)
        b[4] = max(b[4], seed)
        b[5] += stop - x
    long_span = max(22, round(max(width, height) * .055))
    short_span = max(13, round(max(width, height) * .015))
    keep = []
    for x0, x1, y0, y1, seed, count in bounds:
        span = max(x1 - x0, y1 - y0 + 1)
        # A short diagonal pencil stroke has far less ink per unit length
        # than an entire printed letter, even when they are equally pale.
        thin = span >= short_span and count <= 1.6 * span
        keep.append(seed >= 2 and (thin or span >= long_span or (seed == 3 and span >= 5)))
    if not any(keep):
        return None
    mask = Image.new('L', signal.size)
    draw = ImageDraw.Draw(mask)
    for x, stop, y, label, _ in runs:
        if keep[root(label)]:
            draw.line((x, y, stop - 1, y), fill=255)
    return mask


def _pencil_mask(normalized, paper, black, cancel):
    """Find connected, locally darker ridges in the unclipped luminance image."""
    step = max(1, round(max(normalized.size) / 1400))
    sample = normalized.reduce(step) if step > 1 else normalized
    detail = ImageChops.subtract(sample.filter(ImageFilter.BoxBlur(2)), sample)
    # The weak threshold follows changes in the local paper level. In a
    # shaded, low-contrast photo, short pencil strokes need less support.
    low, high = paper.getextrema()
    seeds = detail.point(lambda v: 2 if v >= 10 else 1 if v >= 4 else 0)
    if high - low > 24:
        light = paper.resize(sample.size, Image.Resampling.BILINEAR)
        # Do not propagate shadow sensitivity onto bright paper elsewhere.
        dim = 232 if black > 64 else 192
        extra = ImageChops.subtract(detail, light.point(lambda v: max(4, v // 26) if v < dim else 255))
        seeds = ImageChops.lighter(seeds, extra.point(lambda v: 3 if v else 0))
    # Black interiors already have their own mask. Do not use them to bridge
    # unrelated weak strokes across the page.
    seeds = ImageChops.darker(seeds, sample.point(lambda v: 3 if 124 <= v <= 251 else 0))
    strokes = _trace_strokes(seeds, cancel)
    if strokes is None:
        return None
    if high - low > 24:
        # Preserve the detached dot or short tick next to a traced character.
        # An isolated speck on blank paper cannot start a new stroke.
        nearby = strokes.filter(ImageFilter.BoxBlur(4)).point(lambda v: 255 if v >= 18 else 0)
        dots = seeds.point(lambda v: 255 if v == 3 else 0)
        strokes = ImageChops.lighter(strokes, ImageChops.darker(nearby, dots))
    strokes = strokes.filter(ImageFilter.BoxBlur(1)).point(lambda v: min(255, v * 6))
    # Feather the edge without putting the surrounding paper shade back.
    strokes = ImageChops.multiply(strokes, detail.point(lambda v: min(255, 64 + v * 40)))
    return strokes.resize(normalized.size, Image.Resampling.BILINEAR) if step > 1 else strokes


def _suppress_show_through(normalized, paper, strength, cancel):
    """For printed sheets. Sharp but pale reverse text can survive the pencil filter."""
    low, high = 28 + strength * .2, 252 - strength * .15
    gray = normalized.point(lambda v: max(0, min(255, round((v - low) * 255 / (high - low)))))
    # The darkest print on a washed-out photo can itself be mid-gray. Estimate
    # its tone from the darkest quarter of the ink, ignoring near-white paper.
    # Weight by darkness so that a large pale shadow does not count as text.
    mass = [(255 - v) * count for v, count in enumerate(gray.histogram()[:235])]
    remaining = sum(mass) / 4
    for black, weight in enumerate(mass):
        remaining -= weight
        if remaining <= 0:
            break
    cutoff = black + round((255 - black) * (142 - .48 * strength) / 255)
    check_cancel(cancel)

    # Require a dark stroke in the neighbourhood. An isolated dark raster dot
    # should not protect a whole patch of pale reverse print.
    radius = min(4, max(1, round(max(gray.size) / 1000)))
    ink = gray.point(lambda v: max(0, min(255, (cutoff + 16 - v) * 8)))
    density = ink.filter(ImageFilter.BoxBlur(radius))
    floor = min(30, 180 // (2 * radius + 1))
    core = ImageChops.multiply(ink, density.point(lambda v: min(255, max(0, (v - floor) * 16))))
    if radius >= 2:
        # A solid copy speck can pass the density test on its own. Look for
        # adjacent ink in a ring, excluding the spot itself. Punctuation next
        # to a digit and even a one-pixel rule have support beyond the centre.
        outer = 3 * radius
        area_ratio = ((2 * radius + 1) / (2 * outer + 1)) ** 2
        ring = ImageChops.subtract(ink.filter(ImageFilter.BoxBlur(outer)),
                                   density.point(lambda v: round(v * area_ratio)))
        core = ImageChops.multiply(core, ring.point(lambda v: 255 if v >= 2 else 0))
        del ring
    del ink, density
    check_cancel(cancel)

    # Long, faint answer lines and table rules can lack dark pixels altogether.
    marks = gray.point(lambda v: max(0, min(255, (235 - v) * 12)))
    # Look farther than the upright of a letter, then extend along that same
    # axis to protect the endpoints of a ruling without widening its stroke.
    span = max(16, round(max(gray.size) * .03))

    def ruling(axis):
        runs = marks.filter(ImageFilter.BoxBlur(axis)).point(lambda v: 255 if v >= 230 else 0)
        return runs.filter(ImageFilter.BoxBlur(axis)).point(lambda v: 255 if v else 0)

    rules = ImageChops.multiply(marks, ImageChops.lighter(ruling((span, 0)), ruling((0, span))))
    del marks
    check_cancel(cancel)

    # Extend the mask onto anti-aliased edges. Only lighten the original pixels.
    protected = ImageChops.lighter(core, rules).filter(ImageFilter.BoxBlur(radius))
    fade = protected.point(lambda v: max(0, 255 - 32 * v))
    result = ImageChops.screen(gray, fade)
    del core, rules, protected, gray
    check_cancel(cancel)
    strokes = _pencil_mask(normalized, paper, black, cancel)
    if strokes is not None:
        # Only restore measured contrast where cleanup would erase a stroke.
        # Existing dark print and protected answer lines retain their shades.
        pencil = normalized.point(lambda v: 255 - min(86, max(0, round(1.6 * (252 - v)))))
        result.paste(ImageChops.darker(result, pencil), mask=ImageChops.multiply(strokes, fade))
    return result


def _neutral_paper_mask(small, cancel=None):
    """Mask out chromatic ink/stamps relative to local paper lighting so they never
    pollute per-channel background MaxFilter and cause complementary neon halos."""
    sr, sg, sb = small.split()
    raw_chroma = ImageChops.subtract(
        ImageChops.lighter(ImageChops.lighter(sr, sg), sb),
        ImageChops.darker(ImageChops.darker(sr, sg), sb),
    )
    if raw_chroma.getextrema()[1] < 16:
        return None, False
    check_cancel(cancel)
    w, h = small.size
    probe = small.copy()
    probe.thumbnail((160, 160))
    pw, ph = probe.size
    _, psat, pval = probe.convert('HSV').split()
    g_mask = ImageChops.multiply(
        psat.point([255 if v < 105 else 0 for v in range(256)]),
        pval.point([255 if v >= 45 else 0 for v in range(256)]),
    )
    g_paper = tuple(ImageStat.Stat(probe, g_mask).median) if g_mask.getbbox() else tuple(ImageStat.Stat(probe).median)
    if min(g_paper) < 20:
        g_paper = (200, 200, 200)
    # 4x4 tile cast adapts to spatially varying warm/cool lighting across a photo.
    cols, rows = 4, 4
    grid = Image.new('RGB', (cols, rows), g_paper)
    for ty in range(rows):
        y0, y1 = ty * ph // rows, max(ty * ph // rows + 1, (ty + 1) * ph // rows)
        for tx in range(cols):
            x0, x1 = tx * pw // cols, max(tx * pw // cols + 1, (tx + 1) * pw // cols)
            box = (x0, y0, x1, y1)
            t_mask = g_mask.crop(box)
            if t_mask.getbbox():
                st = ImageStat.Stat(probe.crop(box), t_mask)
                if st.count[0] >= max(8, (x1 - x0) * (y1 - y0) // 10):
                    med = tuple(st.median)
                    if min(med) >= 30 and max(med) <= min(med) * 1.65:
                        grid.putpixel((tx, ty), med)
    check_cancel(cancel)
    cast = grid.resize((w, h), Image.Resampling.BILINEAR)
    cr, cg, cb = cast.split()
    floor_32 = [max(32, v) for v in range(256)]
    cmax = ImageChops.lighter(ImageChops.lighter(cr, cg), cb).point(floor_32)
    cr_s, cg_s, cb_s = cr.point(floor_32), cg.point(floor_32), cb.point(floor_32)
    br = ImageMath.lambda_eval(lambda d: d['convert'](d['s'] * d['m'] / d['c'], 'L'), s=sr, m=cmax, c=cr_s)
    bg = ImageMath.lambda_eval(lambda d: d['convert'](d['s'] * d['m'] / d['c'], 'L'), s=sg, m=cmax, c=cg_s)
    bb = ImageMath.lambda_eval(lambda d: d['convert'](d['s'] * d['m'] / d['c'], 'L'), s=sb, m=cmax, c=cb_s)
    bmax = ImageChops.lighter(ImageChops.lighter(br, bg), bb)
    bmin = ImageChops.darker(ImageChops.darker(br, bg), bb)
    bchroma = ImageChops.subtract(bmax, bmin)
    bmax_s = bmax.point([max(1, v) for v in range(256)])
    bsat = ImageMath.lambda_eval(lambda d: d['convert'](d['c'] * 255 / d['m'], 'L'), c=bchroma, m=bmax_s)
    ink = ImageChops.lighter(
        bchroma.point([255 if v >= 24 else 0 for v in range(256)]),
        ImageChops.multiply(
            bchroma.point([255 if v >= 16 else 0 for v in range(256)]),
            bsat.point([255 if v >= 48 else 0 for v in range(256)]),
        ),
    )
    if not ink.getbbox():
        return None, False
    ink = _paper_max(ink, 2)
    return ImageChops.invert(ink), True


def whiten_image(image, *, mode='color', strength=45, quad=FULL_PAGE, straighten=False,
                 strong_cleanup=False, cancel=None):
    if mode not in ('color','bw') or not 0<=strength<=100:
        raise ValueError('增强模式或强度无效。')
    check_cancel(cancel)
    if mode == 'bw' and strong_cleanup:
        if image.mode not in ('RGB', 'L'):
            rgba = image.convert('RGBA')
            image = Image.new('RGB', rgba.size, 'white')
            image.paste(rgba, mask=rgba.getchannel('A'))
        if tuple(quad) != FULL_PAGE:
            image = crop_paper(image, quad)
        normalized, paper = _print_luminance(image, cancel)
        result = _suppress_show_through(normalized, paper, strength, cancel)
    else:
        result = _whiten_standard(image, mode, strength, quad, cancel)
    if straighten:
        from app.scanstraighten import straighten_photo
        result=straighten_photo(result,cancel)
    check_cancel(cancel)
    return result


def _whiten_standard(image, mode, strength, quad, cancel):
    if image.mode == 'RGB' and 'transparency' not in image.info:
        rgb = image
    else:
        rgba = image.convert('RGBA')
        rgb = Image.new('RGB', rgba.size, 'white')
        rgb.paste(rgba, mask=rgba.getchannel('A'))
        del rgba
    if tuple(quad) != FULL_PAGE:
        rgb = crop_paper(rgb, quad)
    small=rgb.copy(); small.thumbnail((1100,1100))
    radius=max(3,round(max(small.size)/90)) | 1
    paper_mask, has_ink = _neutral_paper_mask(small, cancel)
    valid = _paper_max(paper_mask, radius // 2) if has_ink else None
    has_holes = bool(valid is not None and valid.getextrema()[0] == 0)
    backgrounds = []
    for small_channel in small.split():
        check_cancel(cancel)
        if has_ink:
            bg_ch = _paper_max(ImageChops.multiply(small_channel, paper_mask), radius // 2)
            if has_holes:
                cw, ch = max(8, small.width // 6), max(8, small.height // 6)
                coarse = bg_ch.resize((cw, ch), Image.Resampling.NEAREST)
                cvalid = valid.resize((cw, ch), Image.Resampling.NEAREST)
                for _ in range(4):
                    if cvalid.getextrema()[0] > 0:
                        break
                    grown = _paper_max(coarse, 4)
                    coarse = Image.composite(coarse, grown, cvalid)
                    cvalid = _paper_max(cvalid, 4)
                if cvalid.getextrema()[0] == 0:
                    fallback = _paper_max(small_channel, radius // 2)
                    coarse = Image.composite(
                        coarse.resize(small.size, Image.Resampling.BILINEAR),
                        fallback,
                        cvalid.resize(small.size, Image.Resampling.NEAREST),
                    )
                else:
                    coarse = coarse.resize(small.size, Image.Resampling.BILINEAR)
                bg_ch = Image.composite(bg_ch, coarse, valid)
        else:
            bg_ch = _paper_max(small_channel, radius // 2)
        background = bg_ch.filter(ImageFilter.GaussianBlur(radius / 2))
        backgrounds.append(background.resize(rgb.size, Image.Resampling.BILINEAR).point(lambda value: max(32, value)))
    # Resize the backgrounds once for the whole page. Only the pointwise
    # operations below can be split without changing interpolation at seams.
    black, white = 28 + strength * .2, 252 - strength * .15
    levels = [max(0, min(255, round((v - black) * 255 / (white - black)))) for v in range(256)] * 3
    result = Image.new('L' if mode == 'bw' else 'RGB', rgb.size)
    for box in _correction_strips(rgb.size):
        check_cancel(cancel)
        strip = _correct_strip(rgb.crop(box), [bg.crop(box) for bg in backgrounds], has_ink)
        strip = strip.point(levels)
        result.paste(ImageOps.grayscale(strip) if mode == 'bw' else strip, box)
    if mode == 'bw' and strength > SHOW_THROUGH_THRESHOLD:
        # Neighbourhood filters need the entire image, including adjacent strips.
        del backgrounds, rgb
        check_cancel(cancel)
        result = _fade_show_through(result, strength, cancel)
    return result


def _correct_strip(rgb, backgrounds, has_ink):
    r, g, b = rgb.split()
    br, bg, bb = backgrounds
    if has_ink:
        # Preserve ink hue when a bright colored stroke sits over dark shadow paper
        # (independent per-channel clipping would shift red to pink and blue to cyan).
        rn = ImageMath.lambda_eval(lambda d: d['a'] * 255 / d['b'], a=r, b=br)
        gn = ImageMath.lambda_eval(lambda d: d['a'] * 255 / d['b'], a=g, b=bg)
        bn = ImageMath.lambda_eval(lambda d: d['a'] * 255 / d['b'], a=b, b=bb)
        mx = ImageMath.lambda_eval(
            lambda d: d['max'](d['max'](d['max'](d['r'], d['g']), d['b']), 255),
            r=rn, g=gn, b=bn,
        )
        corrected = [
            ImageMath.lambda_eval(lambda d: d['convert'](d['v'] * 255 / d['m'], 'L'), v=ch, m=mx)
            for ch in (rn, gn, bn)
        ]
    else:
        corrected = [_correct_channel(ch, bg_ch) for ch, bg_ch in zip((r, g, b), backgrounds)]
    return Image.merge('RGB', corrected)


def render_scan(store, ref, cancel=None, *, max_side=4200):
    store.require_operation([ref],'content_edit')
    store.require_operation([ref],'copy')
    with store._render_page(ref,cancel) as page:
        if page.annot_xrefs() or page.get_links():
            raise ValueError('含批注、印章、链接或表单的页请先另存图片副本，再增强；原页未修改。')
        width,height=store.page_size(ref)
        scale=min(300/72,max_side/max(width,height),sqrt(24_000_000/(width*height)))
        pix=page.get_pixmap(matrix=p.Matrix(scale,scale).prerotate(ref.rotation),colorspace=p.csRGB,alpha=False,annots=False)
        store.trim_raster_cache()
        return Image.frombytes('RGB',(pix.width,pix.height),pix.samples_mv),(width,height)


@dataclass(frozen=True)
class PreparedPrint:
    """Immutable full-resolution result owned by one scan dialog."""
    ref: PageRef
    preview_revision: int
    quad: tuple
    strength: int
    straighten: bool
    page_size: tuple
    png: bytes

    @classmethod
    def encode(cls, store, ref, quad, strength, straighten, original, result):
        width, height = store.page_size(ref)
        size = width * result.width / original.width, height * result.height / original.height
        stream = BytesIO()
        result.save(stream, format='PNG', compress_level=1)
        return cls(ref, store._source(ref.source_id).preview_revision, quad, strength,
                   straighten, size, stream.getvalue())

    def matches(self, store, ref, quad, strength, straighten):
        if (self.ref is not ref or self.quad != quad or self.strength != strength
                or self.straighten != straighten):
            return False
        store.require_operation([ref], 'content_edit')
        store.require_operation([ref], 'copy')
        return self.preview_revision == store._source(ref.source_id).preview_revision


def prepare_whitening(store, pages, indices, *, mode='color', strength=45, regions=None, straighten=False,
                      strong_cleanup=False, progress=None, cancel=None, prepared=None):
    """Prepare every raster page before the caller atomically changes its workspace."""
    regions=regions or {}
    changes={}
    for step,row in enumerate(indices):
        check_cancel(cancel)
        ref=pages[row]
        if progress:
            progress(step,len(indices),f'正在增强第 {row+1} 页…')
        region=regions.get(row,FULL_PAGE)
        cached = prepared.get(row) if prepared and strong_cleanup and mode == 'bw' else None
        if cached and cached.matches(store, ref, region, strength, straighten):
            width, height = cached.page_size
            png = cached.png
        else:
            try:
                image,(width,height)=render_scan(store,ref,cancel)
            except ValueError as exc:
                raise ValueError(f'第 {row+1} 页：{exc}') from exc
            result=whiten_image(image,mode=mode,strength=strength,quad=region,straighten=straighten,
                                strong_cleanup=strong_cleanup,cancel=cancel)
            width, height = width * result.width / image.width, height * result.height / image.height
            del image
            out=BytesIO()
            # This lossless PNG is only the hand-off to insert_image. MuPDF
            # encodes the PDF image stream again when saving the document.
            result.save(out, format='PNG', compress_level=1)
            png=out.getvalue()
            del result, out
        origin=store._source(ref.source_id)
        from app.pdfstructure import copy_document_properties
        with cancellable_lock(store._native_lock,cancel):
            with p.open() as doc:
                with origin.lock:
                    copy_document_properties(doc,{ref.source_id:origin.doc_locked()},[])
                page=doc.new_page(width=width,height=height)
                page.insert_image(page.rect,stream=png)
                del png
                label=store.page_label(ref)
                if label is not None:
                    doc.set_page_labels([dict(startpage=0,prefix=label,style='')])
                data=doc.tobytes(garbage=4,deflate=True)
            document=p.open(stream=data,filetype='pdf')
            try:
                sid=store._register(origin.path,document,data,origin.password,0,origin.disk_stamp)
                source=store._source(sid)
                source.requires_copy=True
                source.needs_encryption_choice=origin.safety.encrypted or origin.needs_encryption_choice
                source.lost_structures=tuple(dict.fromkeys((*origin.lost_structures,*origin.safety.special_structures)))
            except Exception:
                document.close()
                raise
        changes[row]=PageRef(sid,ref.source_path,0,page_id=ref.page_id)
    check_cancel(cancel)
    if progress:
        progress(len(indices),len(indices),'增强页面已准备好')
    return changes
