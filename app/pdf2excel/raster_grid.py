"""Find connected ruled grids in page pixels, independent of text and filenames."""
from collections import defaultdict
from statistics import mean, median


def _runs(data, minimum):
    # Bridge only tiny antialiasing/compression gaps, not word/column whitespace.
    data = data.replace(b'\1\0\1', b'\1\1\1').replace(b'\1\0\0\1', b'\1\1\1\1')
    offset = 0
    for run in data.split(b'\0'):
        if len(run) >= minimum:
            yield offset, offset + len(run) - 1
        offset += len(run) + 1


def _thin_segments(values):
    groups = []
    for coordinate, start, end in values:
        original=(coordinate,start,end)
        matching = []
        for group in reversed(groups):
            last = group[-1]
            if coordinate - last[0] > 3:
                break
            left = min(value[1] for value in group)
            right = max(value[2] for value in group)
            overlap = min(end, right) - max(start, left)
            if overlap >= min(end - start, right - left) * .25 or -2 <= overlap <= 0:
                matching.append(group)
                start, end = min(start, left), max(end, right)
        combined = [value for group in matching for value in group]
        for group in matching:
            groups.remove(group)
        # Keep groups ordered by their LAST coordinate. Otherwise a finished
        # short stroke hides a still-active rule behind the early break above.
        groups.append([*sorted(combined), original])
    result=[]
    for group in groups:
        # Preserve the actual run lengths: a graphic branching off a long
        # rule must not turn every following short stroke into a full rule.
        span=max(v[2] for v in group)-min(v[1] for v in group)+1
        longest=max(v[2]-v[1]+1 for v in group)
        core=[v for v in group if v[2]-v[1]+1>=longest*.8]
        if (group[-1][0]-group[0][0]>8 and longest>=span*.8 and len(core)<=8
                and max(v[0] for v in core)-min(v[0] for v in core)<=8):
            group=core
        left=min(value[1] for value in group);right=max(value[2] for value in group)
        band=group[-1][0]-group[0][0]
        centers=[(v[1]+v[2])/2 for v in group]
        along=mean(centers);across=mean(v[0] for v in group)
        variance=sum((v-along)**2 for v in centers)
        # Within a thin pixel band, ragged antialiasing endpoints can move the
        # run centres much more than the rule itself. That is not a diagonal.
        if band>8 and max(centers)-min(centers)>(right-left)*.25 and variance:
            slope=sum((center-along)*(value[0]-across) for center,value in zip(centers,group))/variance
            if abs(slope)>.02:continue  # Rotated artwork is not an almost-axis-aligned rule.
        # A slightly tilted thin rule spans more rows than a horizontal one.
        # Its ink area / length stays small; a filled panel does not.
        thickness=sum(value[2]-value[1]+1 for value in group)/max(1,right-left+1)
        if thickness<=8 and band<=max(8,min(20,(right-left)*.02)):
            result.append((mean(value[0] for value in group),left,right))
    return result


def _bridge_rule_gaps(rules, crossings, scale):
    """Reconnect measured fragments without bridging a whole cell or table gutter."""
    bands = []
    for rule in sorted(rules):
        if not bands or rule[0] - bands[-1][0][0] > 3:
            bands.append([])
        bands[-1].append(rule)
    starts, ends = defaultdict(set), defaultdict(set)
    for index, band in enumerate(bands):
        for _, start, end in band:
            for offset in range(-3, 4):
                starts[start + offset].add(index)
                ends[end + offset].add(index)
    result = []
    for band in bands:
        band.sort(key=lambda rule: rule[1])
        coordinate, first, end = band[0]
        previous_start = first
        for across, start, last in band[1:]:
            gap = start - end
            support = min(end - previous_start, last - start)
            if 0 < gap <= min(16 * scale, support):
                joints = [pos for pos, left, right in crossings
                          if end - 3 <= pos <= start + 3 and left - 3 <= across <= right + 3]
                # Two separate joints mark a missing cell edge or the borders
                # of adjacent tables. Repeated facing endpoints can mark a
                # gutter even when both facing borders have faded.
                repeated_gap = len(ends[end] & starts[start]) >= 3
                inside_joint = any(end + 3 < pos < start - 3 for pos in joints)
                bridge = max(joints) - min(joints) <= 3 if joints else gap * 3 <= support
                if bridge and (not repeated_gap or inside_joint):
                    end, previous_start = last, start
                    continue
            result.append((coordinate, first, end))
            coordinate, first, end = across, start, last
            previous_start = start
        result.append((coordinate, first, end))
    return result


def _complete_rule_ends(horizontal, vertical, contrast, scale):
    """Recover a thin rule that drifted off one scanline near its last crossing."""
    radius = max(2, round(scale * 1.5))
    for y, left, right in horizontal:
        xs = sorted(x for x, a, b in vertical if a - 3 <= y <= b + 3)
        crossed = [x for x in xs if left - 3 <= x <= right + 3]
        if len(crossed) >= 2:
            for side in (-1, 1):
                end = left if side < 0 else right
                anchor = crossed[0] if side < 0 else crossed[-1]
                # A line ending at a divider, including the end of an
                # intentional merge, is not a partially detected stroke.
                if (end - anchor)*side <= 3:
                    continue
                beyond = [x for x in xs if (x-end)*side > 3]
                if not beyond:
                    continue
                target = min(beyond) if side > 0 else max(beyond)
                if abs(target-end) > min(abs(target-anchor)*.75, (right-left)*.35):
                    continue
                start, stop = sorted((round(end), round(target)))
                strip = contrast.crop((start, round(y)-radius, stop, round(y)+radius+1))
                ink = strip.tobytes()
                if not any(sum(x>15 for x in ink[i:i+strip.width]) >= strip.width*.95
                           for i in range(0,len(ink),strip.width)):
                    continue
                if side < 0:
                    left = target
                else:
                    right = target
        yield y, left, right


def _supported_frame(hs, vs, scale, contrast):
    """Trim overshooting rules to measured crossings, retaining partial dividers."""
    tolerance = max(3, 2 * scale)
    span = max(h[0] for h in hs) - min(h[0] for h in hs)
    sides = sorted(v for v in vs if v[2] - v[1] >= span * .7)
    if len(sides) < 3:
        return []
    left, right = sides[0][0], sides[-1][0]
    if right - left < 40 * scale:
        return []

    def crosses(h, v):
        y, start, end = h
        x, top, bottom = v
        return start - tolerance <= x <= end + tolerance and top - tolerance <= y <= bottom + tolerance

    # Ignore caption strokes touching a single divider. An interrupted rule
    # over a merged cell must stay interrupted even at the foot of the table.
    horizontal = []
    for h in hs:
        xs = [v[0] for v in sides if crosses(h, v)]
        if len(xs) >= 2:
            horizontal.append((h[0], xs[0], xs[-1]))
    full = [y for y, x0, x1 in horizontal if x0 == left and x1 == right]
    # A two-row table can lose a spurious fourth stroke from the caption.
    # Require three full rules and every long divider to cross all three.
    compact = (len(horizontal) == len(set(full)) == 3 and len(sides) >= 4
               and all(crosses(h, v) for h in horizontal for v in sides))
    if len(full) < 2 or (len({y for y, _, _ in horizontal}) < 4 and not compact):
        return []
    top = min(y for y, _, _ in horizontal)
    bottom = max(y for y, _, _ in horizontal)
    if bottom - top < 32 * scale:
        return []
    for x in (left, right):
        if not all(any(y == edge and x in (x0, x1) for y, x0, x1 in horizontal)
                   for edge in (top, bottom)):
            return []
    if any(start > top + tolerance or end < bottom - tolerance
           for _, start, end in (sides[0], sides[-1])):
        return []
    def continuous(v, ys):
        # The centre of a short text stroke can appear to join two baselines
        # after gap bridging. Verify it against the unbridged pixel columns.
        a, b = sorted(ys)
        if abs(a-v[1]) > tolerance or abs(b-v[2]) > tolerance:
            return False
        x = round(v[0])
        strip = contrast.crop((x-1, round(a)+1, x+2, round(b)))
        return strip.height > 0 and any(
            sum(value > 10 for value in strip.crop((i, 0, i+1, strip.height)).tobytes())
            >= strip.height * .9 for i in range(3))

    vertical = []
    for v in vs:
        if left <= v[0] <= right:
            ys = [y for y, x0, x1 in horizontal if crosses((y, x0, x1), v)]
            # A short stroke cutting across two lines may be a glyph. Only
            # admit a single-row divider if both ends actually meet its rules.
            if len(ys) >= 3 or (len(ys) == 2 and continuous(v, ys)):
                vertical.append((v[0], min(ys), max(ys)))
    return ([((x0, y), (x1, y)) for y, x0, x1 in horizontal]
            + [((x, y0), (x, y1)) for x, y0, y1 in vertical])


def _regular_grid(hs, vs, ink, width, height, scale):
    """Recover a slightly skewed rectangular form from long sides and ink on every row."""
    top, bottom = min(h[0] for h in hs), max(h[0] for h in hs)
    slack = max(3, min(8 * scale, (bottom - top) * .014))
    xs = sorted(x for x, start, end in vs if start <= top + slack and end >= bottom - slack)
    if len(xs) < 3:
        return []
    # An internal divider that stops part-way can indicate a genuinely merged header.
    if any(end - start > (bottom - top) * .5 and min(abs(x - side) for side in xs) > slack
           for x, start, end in vs):
        return []
    left, right = xs[0], xs[-1]
    radius = max(2, round(min(7 * scale, (right - left) * .008)))
    bands = []
    for y, start, end in sorted(hs):
        if end - start < (right - left) * .15:
            continue
        if not bands or y - bands[-1][0] > radius:
            bands.append([])
        bands[-1].append(y)
    ys = []
    for band in bands:
        y = round(median(band))
        strip = range(max(0, y - radius), min(height, y + radius + 1))
        # Sample each column separately. A line missing across a merged cell
        # must never be extended just because the rest of the row has a rule.
        for x0, x1 in zip(xs, xs[1:]):
            samples = [round(x0 + (x1 - x0) * (i + .5) / 24) for i in range(24)]
            if sum(any(ink[row * width + x] for row in strip) for x in samples) < 14:
                break
        else:
            ys.append(y)
    if len(ys) < 5 or abs(ys[0] - top) > radius or abs(ys[-1] - bottom) > radius:
        return []
    gaps = [b - a for a, b in zip(ys, ys[1:])]
    pitch = median(gaps)
    if min(gaps) < max(2 * radius, pitch * .68) or max(gaps) > pitch * 1.35:
        return []
    return [((left, y), (right, y)) for y in ys] + [((x, ys[0]), (x, ys[-1])) for x in xs]


def _stepped_grid(hs, vs, scale):
    """Follow long row rules interrupted by a shared stub or an inset header."""
    slop = max(3, 2 * scale)
    height = max(h[0] for h in hs) - min(h[0] for h in hs)
    sides = sorted(v for v in vs if v[2] - v[1] >= height * .68)
    if not 4 <= len(sides) <= 64:
        return []
    xs = [s[0] for s in sides]
    left, right = xs[0], xs[-1]
    if min(b-a for a,b in zip(xs, xs[1:])) < 6 * scale:
        return []
    # Require the opposite edge and actual divider intersections. A short
    # underline, glyph or rule within an unrelated table cannot close a row.
    rows = []
    for y, a, b in sorted(hs):
        x = min(xs, key=lambda pos: abs(pos-a))
        if abs(right-b) <= slop and abs(x-a) <= slop and right-x >= (right-left)*.5:
            rows.append((y, x, right))
    steps = [b[0]-a[0] for a,b in zip(rows, rows[1:])]
    if len(rows) < 7 or min(steps) < 5*scale or max(steps) > 4*median(steps):
        return []
    top, bottom = rows[0][0], rows[-1][0]
    if bottom-top < height*.9 or any(abs(b-bottom) > slop for _,_,b in sides):
        return []
    starts = {x for _, x, _ in rows}
    if left not in starts or xs[1] not in starts:
        return []
    # Only the first column may end without a closing stroke. Internal cell
    # boundaries still come entirely from the scan, including grouped rows.
    if rows[0][1] not in xs[:2] or rows[-1][1] not in xs[:2]:
        return []
    if rows[0][1] == rows[-1][1] == left and (
            len(starts) < 3 or sum(x == xs[1] for _, x, _ in rows) < 2):
        return []
    if any(not any(abs(a-y) <= slop for y,_,_ in rows) for _,a,_ in sides):
        return []
    if max(sides[xs.index(rows[0][1])][1], sides[-1][1]) > top+slop:
        return []
    rows[0], rows[-1] = (top, left, right), (bottom, left, right)
    output = [((a, y), (b, y)) for y,a,b in rows]
    for x,a,b in vs:
        divider = min(xs, key=lambda pos: abs(pos-x))
        if abs(x-divider) > slop:
            continue
        crossings = [y for y,start,_ in rows if a-slop <= y <= b+slop and start <= divider]
        if len(crossings) >= 2:
            output.append(((divider, top if divider == left else crossings[0]), (divider, crossings[-1])))
    return output


def raster_grid_lines(page, *, incomplete=None, include_inline=False, horizontal_support=None, scan_frames=None):
    """Return closed grids and optionally collect bounds of incomplete grids."""
    import pymupdf as p
    if not include_inline and not page.get_images():
        return []
    # Dense, large tables lose their thin rules when reduced to a 1600px page.
    scale = min(2, 3200 / max(page.rect.width, page.rect.height))
    pix = page.get_pixmap(matrix=p.Matrix(scale, scale), colorspace=p.csGRAY, alpha=False, annots=False)
    lines = _grid_lines(pix, scale, incomplete, horizontal_support=horizontal_support, scan_frames=scan_frames)
    if not lines and scan_frames is not None:
        return _shaded_grid(pix, scale)
    return lines


def _shaded_grid(pix, scale):
    """Recover a dense, dark-headed grid when textured fill broke the contrast ridges."""
    from itertools import groupby
    from PIL import Image, ImageFilter

    image = Image.frombytes('L', (pix.width, pix.height), pix.samples)
    # Look for a broad shaded strip first. Plain scans and sparse charts stay
    # on the original path. Limit dilation to one pixel of registration error.
    shade = image.resize((1, image.height), Image.Resampling.BOX).tobytes()
    if min(shade) > 165:
        return []
    ink = image.point(lambda x: 255 if x < 80 else 0).filter(ImageFilter.MaxFilter(3))

    def tracks(mask, fraction):
        projection = mask.resize((1, mask.height), Image.Resampling.BOX).tobytes()
        for on, group in groupby(enumerate(projection), lambda p: p[1] > 255 * fraction):
            if on:
                band = [i for i, _ in group]
                if len(band) <= 5 * scale:
                    yield round(mean(band))

    ys = list(tracks(ink, .55))
    if (not 8 <= len(ys) <= 160 or ys[-1] - ys[0] < pix.height * .15
            or sum(s < 165 for s in shade[ys[0]:ys[3]]) < 6 * scale):
        return []
    strip = ink.crop((0, ys[0], ink.width, ys[-1]))
    xs = list(tracks(strip.transpose(Image.Transpose.TRANSPOSE), .75))
    if (not 4 <= len(xs) <= 40 or xs[-1] - xs[0] < .55 * pix.width
            or any(b - a < max(8, 5 * scale) for coords in (xs, ys) for a, b in zip(coords, coords[1:]))):
        return []

    def point(x, y):
        # Include the outside half of the final stroke: the half-open cell
        # interval otherwise strands digits centred exactly on that rule.
        outer = 1.5 if x == xs[-1] else 0
        return ((x + pix.x) / scale + outer, (y + pix.y) / scale)

    result = []
    for y in ys:
        row = ink.crop((xs[0], y-2, xs[-1], y+3))
        if max(row.resize((1, 5), Image.Resampling.BOX).tobytes()) < .76 * 255:
            return []
        result.append((point(xs[0], y), point(xs[-1], y)))
    for x in xs:
        # A group heading can span several columns. Never extend a line
        # through it. Demand continuous sides and dividers in the data rows.
        start = None
        for top, bottom in zip(ys, ys[1:]):
            col = ink.crop((x-3, top+3, x+4, bottom-3))
            supported = max(col.resize((7, 1), Image.Resampling.BOX).tobytes()) > .82 * 255
            if not supported:
                if start is not None or x in (xs[0], xs[-1]) or top >= ys[2]:
                    return []
            elif start is None:
                start = top
        result.append((point(x, start), point(x, ys[-1])))
    return result


def _grid_lines(pix, scale, incomplete=None, *, horizontal_support=None, scan_frames=None):
    """Recover rule fragments and supported outer edges from grayscale pixels."""
    width, height = pix.width, pix.height
    from PIL import Image,ImageChops,ImageFilter
    image=Image.frombytes('L',(width,height),pix.samples)
    # Thin pale rules may never reach an absolute grey threshold. Compare
    # each stroke with its local surroundings, including on coloured paper.
    contrast=ImageChops.subtract(image.filter(ImageFilter.MaxFilter(5)),image)
    dark_image=contrast.point(lambda value:1 if value>10 else 0)
    def ridge(dx,dy):
        # A bright rule must be brighter than BOTH sides. Bright paper beside
        # a dark glyph is not evidence of a white grid rule.
        a=ImageChops.subtract(image,ImageChops.offset(image,dx,dy))
        b=ImageChops.subtract(image,ImageChops.offset(image,-dx,-dy))
        return ImageChops.lighter(dark_image,ImageChops.darker(a,b).point(lambda v:1 if v>10 else 0)).tobytes()
    dark=ridge(0,3);vertical_dark=ridge(3,0)
    minimum = max(20, min(width, height) // 35)
    horizontal = _thin_segments([(y, x0, x1) for y in range(height)
                                for x0, x1 in _runs(dark[y * width:(y + 1) * width], minimum)])
    if horizontal_support is not None:
        horizontal_support.extend(((y + pix.y) / scale, (left + pix.x) / scale, (right + pix.x) / scale)
                                  for y, left, right in horizontal if right - left >= 40 * scale)
    vertical = _thin_segments([(x, y0, y1) for x in range(width)
                              for y0, y1 in _runs(vertical_dark[x::width], minimum)])
    # Bound work for dense artwork; uncertain pages must not become fake tables.
    if not horizontal or not vertical or len(horizontal) * len(vertical) > 250000:
        return []
    # Both directions must use measured crossings, without treating a bridge
    # created in one direction as evidence for a bridge in the other.
    horizontal, vertical = (_bridge_rule_gaps(horizontal, vertical, scale),
                            _bridge_rule_gaps(vertical, horizontal, scale))
    edges = {}
    for h_index, (y, left, right) in enumerate(horizontal):
        for v_index, (x, top, bottom) in enumerate(vertical):
            if left - 3 <= x <= right + 3 and top - 3 <= y <= bottom + 3:
                h, v = ('h', h_index), ('v', v_index)
                edges.setdefault(h, set()).add(v)
                edges.setdefault(v, set()).add(h)
    seen, output = set(), []
    for node in edges:
        if node in seen:
            continue
        component, pending = set(), [node]
        while pending:
            current = pending.pop()
            if current in component:
                continue
            component.add(current)
            pending.extend(edges[current] - component)
        seen.update(component)
        hs = [horizontal[index] for kind, index in component if kind == 'h']
        vs = [vertical[index] for kind, index in component if kind == 'v']
        if len(hs) < 3 or len(vs) < 3:
            continue
        left = min(min(v[0] for v in vs), min(h[1] for h in hs))
        right = max(max(v[0] for v in vs), max(h[2] for h in hs))
        top, bottom = min(h[0] for h in hs), max(h[0] for h in hs)
        if right - left < 40 * scale or bottom - top < 32 * scale:
            continue
        hs = list(_complete_rule_ends(hs, vs, contrast, scale))
        if scan_frames is not None:
            stepped = _stepped_grid(hs, vs, scale)
            if stepped:
                rules = [(((x + pix.x) / scale, (y + pix.y) / scale),
                          ((r + pix.x) / scale, (b + pix.y) / scale)) for (x,y),(r,b) in stepped]
                scan_frames.append((*rules[0][0], rules[0][1][0], max(end[1] for _, end in rules)))
                output.extend(rules)
                continue
        # Outer horizontal/vertical rules separate the table from nearby prose.
        closed_rows = all(any(abs(h[0] - y) <= 3 and h[1] <= left + 3 and h[2] >= right - 3 for h in hs)
                          for y in (top, bottom))
        missing_sides = [(x, endpoint) for x, endpoint in ((left, 1), (right, 2))
                         if not any(abs(v[0] - x) <= 3 and v[1] <= top + 3 and v[2] >= bottom - 3 for v in vs)]
        # A faded side needs three aligned row endpoints as evidence.
        if not closed_rows or any(sum(abs(h[endpoint] - x) <= 3 for h in hs) < 3 for x, endpoint in missing_sides):
            regular = (_regular_grid(hs, vs, dark, width, height, scale)
                       or _supported_frame(hs, vs, scale, contrast))
            if regular:
                output.extend([(((x0 + pix.x) / scale, (y0 + pix.y) / scale),
                                ((x1 + pix.x) / scale, (y1 + pix.y) / scale))
                               for (x0, y0), (x1, y1) in regular])
                continue
            if incomplete is not None:
                incomplete.append(((left + pix.x) / scale, (top + pix.y) / scale,
                                   (right + pix.x) / scale, (bottom + pix.y) / scale))
            continue
        borders = [(x, top, bottom) for x, _ in missing_sides]
        output.extend([(((start + pix.x) / scale, (y + pix.y) / scale),
                        ((end + pix.x) / scale, (y + pix.y) / scale)) for y, start, end in hs])
        output.extend([(((x + pix.x) / scale, (max(start, top) + pix.y) / scale),
                        ((x + pix.x) / scale, (min(end, bottom) + pix.y) / scale))
                       for x, start, end in vs + borders])
    return output
