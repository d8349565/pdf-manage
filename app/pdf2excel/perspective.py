"""Perspective and skew rectification + verified grid reconstruction for scanned/photographed tables."""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import math
from types import SimpleNamespace

from PIL import Image, ImageChops, ImageFilter


@dataclass
class PerspectiveGridResult:
    bbox: tuple[float, float, float, float]
    row_count: int
    col_count: int
    cells: list[tuple[float, float, float, float]]
    lines: list[tuple[tuple[float, float], tuple[float, float]]]
    source_quad: tuple[tuple[float, float], ...]
    target_rect: tuple[float, float, float, float]
    forward_coeffs: tuple[float, ...]
    inverse_coeffs: tuple[float, ...]
    is_skewed: bool
    rectified_image: Image.Image | None = None


def _solve_linear(matrix: list[list[float]], rhs: list[float]) -> list[float] | None:
    n = len(rhs)
    aug = [row[:] + [val] for row, val in zip(matrix, rhs)]
    for col in range(n):
        pivot = max(range(col, n), key=lambda r: abs(aug[r][col]))
        if abs(aug[pivot][col]) < 1e-12:
            return None
        aug[col], aug[pivot] = aug[pivot], aug[col]
        div = aug[col][col]
        for j in range(col, n + 1):
            aug[col][j] /= div
        for r in range(n):
            if r != col:
                factor = aug[r][col]
                if factor:
                    for j in range(col, n + 1):
                        aug[r][j] -= factor * aug[col][j]
    return [aug[i][n] for i in range(n)]


def find_perspective_coeffs(
    src_pts: list[tuple[float, float]] | tuple[tuple[float, float], ...],
    dst_pts: list[tuple[float, float]] | tuple[tuple[float, float], ...],
) -> tuple[float, ...] | None:
    """Return 8 projective homography coefficients mapping src_pts -> dst_pts."""
    a_rows: list[list[float]] = []
    b_vals: list[float] = []
    for (sx, sy), (dx, dy) in zip(src_pts, dst_pts):
        a_rows.append([sx, sy, 1.0, 0.0, 0.0, 0.0, -dx * sx, -dx * sy])
        b_vals.append(dx)
        a_rows.append([0.0, 0.0, 0.0, sx, sy, 1.0, -dy * sx, -dy * sy])
        b_vals.append(dy)
    solved = _solve_linear(a_rows, b_vals)
    return tuple(solved) if solved is not None else None


def apply_homography(coeffs: tuple[float, ...], x: float, y: float) -> tuple[float, float]:
    a, b, c, d, e, f, g, h = coeffs
    denom = g * x + h * y + 1.0
    if abs(denom) < 1e-9:
        return (x, y)
    return ((a * x + b * y + c) / denom, (d * x + e * y + f) / denom)


def _transform_bbox(coeffs: tuple[float, ...], bbox: tuple[float, float, float, float]) -> tuple[float, float, float, float]:
    x0, y0, x1, y1 = bbox
    pts = [
        apply_homography(coeffs, x0, y0),
        apply_homography(coeffs, x1, y0),
        apply_homography(coeffs, x1, y1),
        apply_homography(coeffs, x0, y1),
    ]
    xs = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    return (min(xs), min(ys), max(xs), max(ys))


def transform_spans(spans: list[dict], coeffs: tuple[float, ...]) -> list[dict]:
    """Map PDF/OCR span and character bounding boxes into rectified table coordinates."""
    if not spans:
        return []
    mapped: list[dict] = []
    for span in spans:
        new_span = dict(span)
        new_span["bbox"] = _transform_bbox(coeffs, span["bbox"])
        if "chars" in span and span["chars"]:
            new_span["chars"] = [
                dict(ch, bbox=_transform_bbox(coeffs, ch["bbox"]))
                for ch in span["chars"]
            ]
        mapped.append(new_span)
    return mapped


def _scan_row_best_run(row: bytes, min_run: int) -> tuple[int, int, int]:
    bridged = row.replace(b"\xff\x00\xff", b"\xff\xff\xff")
    bridged = bridged.replace(b"\xff\x00\x00\xff", b"\xff\xff\xff\xff")
    bridged = bridged.replace(b"\xff\x00\x00\x00\xff", b"\xff\xff\xff\xff\xff")
    best_len = best_x0 = best_x1 = 0
    offset = 0
    for seg in bridged.split(b"\x00"):
        seg_len = len(seg)
        if seg_len >= min_run and seg_len > best_len:
            best_len = seg_len
            best_x0 = offset
            best_x1 = offset + seg_len - 1
        offset += seg_len + 1
    return best_len, best_x0, best_x1


def _find_tilted_lines(
    bin_img: Image.Image,
    slopes: list[float],
    min_run_frac: float = 0.22,
) -> list[tuple[int, int, float, int, int]]:
    w, h = bin_img.size
    min_run = max(35, int(w * min_run_frac))
    half_w = w / 2.0
    candidates: list[tuple[int, int, float, int, int]] = []
    for slope in slopes:
        warped = bin_img.transform(
            (w, h),
            Image.Transform.AFFINE,
            (1.0, 0.0, 0.0, slope, 1.0, -slope * half_w),
            Image.Resampling.NEAREST,
            fillcolor=0,
        )
        raw = warped.tobytes()
        for y in range(1, h - 1):
            row = raw[y * w : (y + 1) * w]
            if row.count(255) < min_run:
                continue
            run_len, x0, x1 = _scan_row_best_run(row, min_run)
            if run_len >= min_run:
                candidates.append((run_len, y, slope, x0, x1))
    candidates.sort(key=lambda item: -item[0])
    kept: list[tuple[int, int, float, int, int]] = []
    for cand in candidates:
        _, y, _, _, _ = cand
        if all(abs(y - ky) > 6 for _, ky, _, _, _ in kept):
            kept.append(cand)
            if len(kept) >= 48:
                break
    return kept


def _refine_line(
    bin_img: Image.Image,
    line: tuple[int, int, float, int, int],
) -> tuple[int, float, float, int, int]:
    run_len, y0, s0, x0, x1 = line
    w, h = bin_img.size
    half_w = w / 2.0
    best: tuple[int, float, float, int, int] = (run_len, float(y0), s0, x0, x1)
    y_lo = max(1, y0 - 6)
    y_hi = min(h - 1, y0 + 7)
    min_accept = max(25, int(run_len * 0.7))
    for step in range(-18, 19):
        slope = round(s0 + step * 0.0005, 5)
        warped = bin_img.transform(
            (w, h),
            Image.Transform.AFFINE,
            (1.0, 0.0, 0.0, slope, 1.0, -slope * half_w),
            Image.Resampling.NEAREST,
            fillcolor=0,
        )
        raw = warped.tobytes()
        for y in range(y_lo, y_hi):
            row = raw[y * w : (y + 1) * w]
            if row.count(255) < min_accept:
                continue
            rlen, rx0, rx1 = _scan_row_best_run(row, min_accept)
            if rlen > best[0]:
                best = (rlen, float(y), slope, rx0, rx1)
    return best


def _intersect_hv(
    h_line: tuple[int, float, float, int, int],
    v_line: tuple[int, float, float, int, int],
    dw: int,
    dh: int,
) -> tuple[float, float] | None:
    _, ym, sh, _, _ = h_line
    _, xm, sv, _, _ = v_line
    bh = ym - sh * dw / 2.0
    bv = xm - sv * dh / 2.0
    denom = 1.0 - sh * sv
    if abs(denom) < 1e-6:
        return None
    x = (sv * bh + bv) / denom
    y = sh * x + bh
    return (x, y)


def _quad_valid(
    quad: list[tuple[float, float]],
    width: int,
    height: int,
    scale: float,
) -> bool:
    if any(not (math.isfinite(x) and math.isfinite(y)) for x, y in quad):
        return False
    margin_x, margin_y = width * 0.08, height * 0.08
    if any(x < -margin_x or x > width + margin_x or y < -margin_y or y > height + margin_y for x, y in quad):
        return False
    # Check convexity and interior angles within [60, 120] degrees
    signs = []
    for i in range(4):
        p0 = quad[i - 1]
        p1 = quad[i]
        p2 = quad[(i + 1) % 4]
        v1 = (p0[0] - p1[0], p0[1] - p1[1])
        v2 = (p2[0] - p1[0], p2[1] - p1[1])
        n1 = math.hypot(*v1)
        n2 = math.hypot(*v2)
        if n1 < 30 * scale or n2 < 30 * scale:
            return False
        cross = v1[0] * v2[1] - v1[1] * v2[0]
        signs.append(cross > 0)
        cos_a = max(-1.0, min(1.0, (v1[0] * v2[0] + v1[1] * v2[1]) / (n1 * n2)))
        angle = math.degrees(math.acos(cos_a))
        if angle < 60.0 or angle > 120.0:
            return False
    if len(set(signs)) != 1:
        return False
    # Shoelace area
    area = 0.5 * abs(
        sum(quad[i][0] * quad[(i + 1) % 4][1] - quad[(i + 1) % 4][0] * quad[i][1] for i in range(4))
    )
    if area < width * height * 0.03:
        return False
    top_w = math.hypot(quad[1][0] - quad[0][0], quad[1][1] - quad[0][1])
    bot_w = math.hypot(quad[2][0] - quad[3][0], quad[2][1] - quad[3][1])
    left_h = math.hypot(quad[3][0] - quad[0][0], quad[3][1] - quad[0][1])
    right_h = math.hypot(quad[2][0] - quad[1][0], quad[2][1] - quad[1][1])
    avg_w = (top_w + bot_w) / 2.0
    avg_h = (left_h + right_h) / 2.0
    if avg_w < 40 * scale or avg_h < 32 * scale:
        return False
    aspect = avg_w / max(1.0, avg_h)
    return 0.08 <= aspect <= 12.0


def _find_peaks(proj: list[int], min_val: int, min_sep: int = 8) -> list[int]:
    n = len(proj)
    smooth = [max(proj[max(0, i - 1) : min(n, i + 2)]) for i in range(n)]
    peaks: list[tuple[float, int]] = []
    i = 0
    while i < n:
        if smooth[i] >= min_val:
            j = i
            while j < n and smooth[j] >= min_val:
                j += 1
            wsum = sum(proj[k] for k in range(i, j))
            center = sum(k * proj[k] for k in range(i, j)) / wsum if wsum > 0 else (i + j - 1) / 2.0
            peaks.append((center, max(proj[i:j])))
            i = j
        else:
            i += 1
    merged: list[tuple[float, int]] = []
    for c, s in peaks:
        if merged and c - merged[-1][0] < min_sep:
            if s > merged[-1][1]:
                merged[-1] = (c, s)
        else:
            merged.append((c, s))
    return [round(c) for c, _ in merged]


def _collapse_double_borders(
    coords: list[int],
    max_double: int = 24,
) -> tuple[list[int], dict[int, int]]:
    """Collapse outer double-line borders to the inner line, recording the outer offset."""
    if len(coords) < 3:
        return coords, {}
    out = list(coords)
    outer_alts: dict[int, int] = {}
    while len(out) >= 3 and out[1] - out[0] <= max_double:
        outer_start = out.pop(0)
        outer_alts.setdefault(0, outer_start)
    while len(out) >= 3 and out[-1] - out[-2] <= max_double:
        outer_end = out.pop(-1)
        outer_alts.setdefault(-1, outer_end)
    cleaned = [out[0]]
    for val in out[1:]:
        if val - cleaned[-1] < 12:
            cleaned[-1] = round((cleaned[-1] + val) / 2)
        else:
            cleaned.append(val)
    alts: dict[int, int] = {}
    if 0 in outer_alts:
        alts[0] = outer_alts[0]
    if -1 in outer_alts:
        alts[len(cleaned) - 1] = outer_alts[-1]
    return cleaned, alts


def _line_seg_present(
    buf: bytes,
    stride: int,
    limit_perp: int,
    coord: int,
    a: int,
    b: int,
    tol: int = 5,
    alt_coord: int | None = None,
) -> bool:
    """Verify whether a continuous straight dark line exists along [a, b] near coord."""
    length = b - a
    if length < 6:
        return False
    margin = max(2, min(8, length // 10))
    p0, p1 = a + margin, b - margin
    span = p1 - p0 + 1
    if span < 4:
        return False
    step = max(1, span // 60)
    positions = range(p0, p1 + 1, step)
    n_samples = len(positions)
    max_gap_samples = max(2, math.ceil(max(8, span * 0.18) / step))

    check_coords = [coord] if alt_coord is None else [coord, alt_coord]
    for target in check_coords:
        c_lo = max(0, target - tol)
        c_hi = min(limit_perp - 1, target + tol)
        for center in range(c_lo, c_hi + 1):
            lo = max(0, center - 1)
            hi = min(limit_perp - 1, center + 1)
            hits = 0
            max_gap = 0
            cur_gap = 0
            for pos in positions:
                found = False
                for c in range(lo, hi + 1):
                    if buf[c * stride + pos]:
                        found = True
                        break
                if found:
                    hits += 1
                    cur_gap = 0
                else:
                    cur_gap += 1
                    if cur_gap > max_gap:
                        max_gap = cur_gap
            if hits / n_samples >= 0.78 and max_gap <= max_gap_samples:
                return True
    return False


def _build_cells_from_edges(
    xs_pdf: list[float],
    ys_pdf: list[float],
    h_edge: list[list[bool]],
    v_edge: list[list[bool]],
) -> list[tuple[float, float, float, float]]:
    """Reconstruct exact merged & atomic cell rectangles via BFS on verified grid edges."""
    rows = len(ys_pdf) - 1
    cols = len(xs_pdf) - 1
    visited = [[False] * cols for _ in range(rows)]
    rects: list[tuple[float, float, float, float]] = []

    for r0 in range(rows):
        for c0 in range(cols):
            if visited[r0][c0]:
                continue
            comp: list[tuple[int, int]] = []
            queue = deque([(r0, c0)])
            visited[r0][c0] = True
            while queue:
                r, c = queue.popleft()
                comp.append((r, c))
                if c + 1 < cols and not visited[r][c + 1] and not v_edge[r][c + 1]:
                    visited[r][c + 1] = True
                    queue.append((r, c + 1))
                if c - 1 >= 0 and not visited[r][c - 1] and not v_edge[r][c]:
                    visited[r][c - 1] = True
                    queue.append((r, c - 1))
                if r + 1 < rows and not visited[r + 1][c] and not h_edge[r + 1][c]:
                    visited[r + 1][c] = True
                    queue.append((r + 1, c))
                if r - 1 >= 0 and not visited[r - 1][c] and not h_edge[r][c]:
                    visited[r - 1][c] = True
                    queue.append((r - 1, c))

            min_r = min(r for r, _ in comp)
            max_r = max(r for r, _ in comp)
            min_c = min(c for _, c in comp)
            max_c = max(c for _, c in comp)
            if len(comp) == (max_r - min_r + 1) * (max_c - min_c + 1):
                rects.append((xs_pdf[min_c], ys_pdf[min_r], xs_pdf[max_c + 1], ys_pdf[max_r + 1]))
            else:
                # Non-rectangular component (e.g. faded single inner edge): decompose cleanly by row runs
                by_row: dict[int, list[int]] = {}
                for r, c in comp:
                    by_row.setdefault(r, []).append(c)
                for r in sorted(by_row):
                    cs = sorted(by_row[r])
                    start = prev = cs[0]
                    for c in cs[1:]:
                        if c == prev + 1:
                            prev = c
                        else:
                            rects.append((xs_pdf[start], ys_pdf[r], xs_pdf[prev + 1], ys_pdf[r + 1]))
                            start = prev = c
                    rects.append((xs_pdf[start], ys_pdf[r], xs_pdf[prev + 1], ys_pdf[r + 1]))

    rects.sort(key=lambda rect: (round(rect[1], 1), round(rect[0], 1)))
    return rects


def cells_from_raster_lines(
    raster_lines: list[tuple[tuple[float, float], tuple[float, float]]],
    *,
    tol: float = 2.0,
) -> SimpleNamespace | None:
    """Build a TableModel-compatible grid spec directly from straight raster_grid_lines (works without text)."""
    hs: list[tuple[float, float, float]] = []
    vs: list[tuple[float, float, float]] = []
    for (x0, y0), (x1, y1) in raster_lines:
        if abs(y1 - y0) <= tol and abs(x1 - x0) > tol:
            hs.append(((y0 + y1) / 2.0, min(x0, x1), max(x0, x1)))
        elif abs(x1 - x0) <= tol and abs(y1 - y0) > tol:
            vs.append(((x0 + x1) / 2.0, min(y0, y1), max(y0, y1)))
    if len(hs) < 3 or len(vs) < 3:
        return None

    def cluster(vals: list[float]) -> list[float]:
        vals = sorted(vals)
        groups: list[list[float]] = [[vals[0]]]
        for v in vals[1:]:
            if v - groups[-1][-1] <= tol:
                groups[-1].append(v)
            else:
                groups.append([v])
        return [sum(g) / len(g) for g in groups]

    xs = cluster([x for x, _, _ in vs])
    ys = cluster([y for y, _, _ in hs])
    if len(xs) < 3 or len(ys) < 3:
        return None

    rows, cols = len(ys) - 1, len(xs) - 1
    h_edge = [[False] * cols for _ in range(rows + 1)]
    v_edge = [[False] * (cols + 1) for _ in range(rows)]
    for ri, y in enumerate(ys):
        for ci in range(cols):
            x0, x1 = xs[ci], xs[ci + 1]
            span = max(1.0, x1 - x0)
            if any(abs(hy - y) <= tol * 1.5 and min(hx1, x1) - max(hx0, x0) >= span * 0.65 for hy, hx0, hx1 in hs):
                h_edge[ri][ci] = True
    for ci, x in enumerate(xs):
        for ri in range(rows):
            y0, y1 = ys[ri], ys[ri + 1]
            span = max(1.0, y1 - y0)
            if any(abs(vx - x) <= tol * 1.5 and min(vy1, y1) - max(vy0, y0) >= span * 0.65 for vx, vy0, vy1 in vs):
                v_edge[ri][ci] = True

    for ci in range(cols):
        h_edge[0][ci] = True
        h_edge[rows][ci] = True
    for ri in range(rows):
        v_edge[ri][0] = True
        v_edge[ri][cols] = True

    cells = _build_cells_from_edges(xs, ys, h_edge, v_edge)
    if not cells:
        return None
    return SimpleNamespace(
        bbox=(xs[0], ys[0], xs[-1], ys[-1]),
        row_count=rows,
        col_count=cols,
        cells=cells,
    )


def detect_perspective_table(
    page,
    *,
    return_image: bool = False,
) -> PerspectiveGridResult | None:
    """Detect, perspective-rectify, and reconstruct a ruled table from a photographed/skewed page."""
    import pymupdf as p

    if not page.get_images():
        return None
    scale = min(2.0, 3200.0 / max(1.0, page.rect.width, page.rect.height))
    pix = page.get_pixmap(
        matrix=p.Matrix(scale, scale),
        colorspace=p.csGRAY,
        alpha=False,
        annots=False,
    )
    full_img = Image.frombytes("L", (pix.width, pix.height), pix.samples)
    width, height = full_img.size
    if width < 80 or height < 80:
        return None

    det_scale = min(1.0, 1000.0 / max(width, height))
    dw = max(1, int(round(width * det_scale)))
    dh = max(1, int(round(height * det_scale)))
    small = full_img.resize((dw, dh), Image.Resampling.BILINEAR) if det_scale < 1.0 else full_img
    contrast = ImageChops.subtract(small.filter(ImageFilter.MaxFilter(5)), small)
    binary = contrast.point(lambda v: 255 if v > 12 else 0)

    # Sweep slopes in [-0.32, +0.32] (approx +-18 degrees)
    slopes = [round(i * 0.008, 4) for i in range(-40, 41)]
    h_lines = _find_tilted_lines(binary, slopes, min_run_frac=0.22)
    if len(h_lines) < 3:
        return None
    v_bin = binary.transpose(Image.Transpose.TRANSPOSE)
    v_lines = _find_tilted_lines(v_bin, slopes, min_run_frac=0.22)
    if len(v_lines) < 3:
        return None

    tol = 18.0
    edges: dict[tuple[str, int], set[tuple[str, int]]] = {}
    for hi, hl in enumerate(h_lines):
        for vi, vl in enumerate(v_lines):
            pt = _intersect_hv(hl, vl, dw, dh)
            if pt is None:
                continue
            x, y = pt
            if hl[3] - tol <= x <= hl[4] + tol and vl[3] - tol <= y <= vl[4] + tol:
                edges.setdefault(("h", hi), set()).add(("v", vi))
                edges.setdefault(("v", vi), set()).add(("h", hi))

    seen: set[tuple[str, int]] = set()
    best_comp: tuple[int, list, list] | None = None
    for node in edges:
        if node in seen:
            continue
        comp: set[tuple[str, int]] = set()
        stack = [node]
        while stack:
            cur = stack.pop()
            if cur in comp:
                continue
            comp.add(cur)
            stack.extend(edges[cur] - comp)
        seen.update(comp)
        hs = [h_lines[i] for kind, i in comp if kind == "h"]
        vs = [v_lines[i] for kind, i in comp if kind == "v"]
        if len(hs) >= 3 and len(vs) >= 3:
            score = len(hs) * len(vs)
            if best_comp is None or score > best_comp[0]:
                best_comp = (score, hs, vs)

    if best_comp is None:
        return None
    _, comp_hs, comp_vs = best_comp

    max_hlen = max(h[0] for h in comp_hs)
    long_hs = [h for h in comp_hs if h[0] >= max_hlen * 0.55]
    max_vlen = max(v[0] for v in comp_vs)
    long_vs = [v for v in comp_vs if v[0] >= max_vlen * 0.55]
    if len(long_hs) < 2 or len(long_vs) < 2:
        return None

    top_h = _refine_line(binary, min(long_hs, key=lambda h: h[1]))
    bot_h = _refine_line(binary, max(long_hs, key=lambda h: h[1]))
    left_v = _refine_line(v_bin, min(long_vs, key=lambda v: v[1]))
    right_v = _refine_line(v_bin, max(long_vs, key=lambda v: v[1]))

    corners_small = [
        _intersect_hv(top_h, left_v, dw, dh),
        _intersect_hv(top_h, right_v, dw, dh),
        _intersect_hv(bot_h, right_v, dw, dh),
        _intersect_hv(bot_h, left_v, dw, dh),
    ]
    if any(pt is None for pt in corners_small):
        return None

    src_quad_px = [(pt[0] / det_scale, pt[1] / det_scale) for pt in corners_small]  # type: ignore[index]
    if not _quad_valid(src_quad_px, width, height, scale):
        return None

    avg_w = (
        math.hypot(src_quad_px[1][0] - src_quad_px[0][0], src_quad_px[1][1] - src_quad_px[0][1])
        + math.hypot(src_quad_px[2][0] - src_quad_px[3][0], src_quad_px[2][1] - src_quad_px[3][1])
    ) / 2.0
    avg_h = (
        math.hypot(src_quad_px[3][0] - src_quad_px[0][0], src_quad_px[3][1] - src_quad_px[0][1])
        + math.hypot(src_quad_px[2][0] - src_quad_px[1][0], src_quad_px[2][1] - src_quad_px[1][1])
    ) / 2.0
    cx = sum(pt[0] for pt in src_quad_px) / 4.0
    cy = sum(pt[1] for pt in src_quad_px) / 4.0
    dst_quad_px = [
        (cx - avg_w / 2.0, cy - avg_h / 2.0),
        (cx + avg_w / 2.0, cy - avg_h / 2.0),
        (cx + avg_w / 2.0, cy + avg_h / 2.0),
        (cx - avg_w / 2.0, cy + avg_h / 2.0),
    ]

    pil_coeffs = find_perspective_coeffs(dst_quad_px, src_quad_px)
    if pil_coeffs is None:
        return None

    src_quad_pt = tuple(((x + pix.x) / scale, (y + pix.y) / scale) for x, y in src_quad_px)
    dst_quad_pt = tuple(((x + pix.x) / scale, (y + pix.y) / scale) for x, y in dst_quad_px)
    fwd_coeffs_pt = find_perspective_coeffs(src_quad_pt, dst_quad_pt)
    inv_coeffs_pt = find_perspective_coeffs(dst_quad_pt, src_quad_pt)
    if fwd_coeffs_pt is None or inv_coeffs_pt is None:
        return None

    max_corner_shift = max(
        math.hypot(sx - dx, sy - dy)
        for (sx, sy), (dx, dy) in zip(src_quad_pt, dst_quad_pt)
    )
    max_slope = max(abs(top_h[2]), abs(bot_h[2]), abs(left_v[2]), abs(right_v[2]))
    is_skewed = max_corner_shift > 3.0 or max_slope >= 0.008
    if not is_skewed:
        return None

    rectified = full_img.transform(
        (width, height),
        Image.Transform.PERSPECTIVE,
        pil_coeffs,
        Image.Resampling.BICUBIC,
        fillcolor=255,
    )

    pad = 16
    bx0 = max(0, int(round(dst_quad_px[0][0])) - pad)
    by0 = max(0, int(round(dst_quad_px[0][1])) - pad)
    bx1 = min(width, int(round(dst_quad_px[2][0])) + pad)
    by1 = min(height, int(round(dst_quad_px[2][1])) + pad)
    crop = rectified.crop((bx0, by0, bx1, by1))
    cw, ch = crop.size
    if cw < 40 or ch < 32:
        return None

    c_dark = ImageChops.subtract(crop.filter(ImageFilter.MaxFilter(5)), crop).point(lambda v: 1 if v > 12 else 0).tobytes()
    crop_t = crop.transpose(Image.Transpose.TRANSPOSE)
    c_dark_t = ImageChops.subtract(crop_t.filter(ImageFilter.MaxFilter(5)), crop_t).point(lambda v: 1 if v > 12 else 0).tobytes()

    min_h_run = max(25, int(cw * 0.04))
    min_v_run = max(22, int(ch * 0.032))

    h_proj = [0] * ch
    for y in range(ch):
        row = c_dark[y * cw : (y + 1) * cw]
        b = row.replace(b"\x01\x00\x01", b"\x01\x01\x01").replace(b"\x01\x00\x00\x01", b"\x01\x01\x01\x01")
        h_proj[y] = sum(len(seg) for seg in b.split(b"\x00") if len(seg) >= min_h_run)

    v_proj = [0] * cw
    for x in range(cw):
        col = c_dark_t[x * ch : (x + 1) * ch]
        b = col.replace(b"\x01\x00\x01", b"\x01\x01\x01").replace(b"\x01\x00\x00\x01", b"\x01\x01\x01\x01")
        v_proj[x] = sum(len(seg) for seg in b.split(b"\x00") if len(seg) >= min_v_run)

    raw_ys = _find_peaks(h_proj, min_val=max(40, int(cw * 0.12)), min_sep=8)
    raw_xs = _find_peaks(v_proj, min_val=max(40, int(ch * 0.10)), min_sep=8)
    ys, y_alts = _collapse_double_borders(raw_ys)
    xs, x_alts = _collapse_double_borders(raw_xs)
    if len(ys) < 3 or len(xs) < 3:
        return None

    rows, cols = len(ys) - 1, len(xs) - 1
    seg_tol = max(4, int(round(2.5 * scale)))
    h_edge = [
        [
            _line_seg_present(c_dark, cw, ch, ys[ri], xs[ci], xs[ci + 1], tol=seg_tol, alt_coord=y_alts.get(ri))
            for ci in range(cols)
        ]
        for ri in range(rows + 1)
    ]
    v_edge = [
        [
            _line_seg_present(c_dark_t, ch, cw, xs[ci], ys[ri], ys[ri + 1], tol=seg_tol, alt_coord=x_alts.get(ci))
            for ci in range(cols + 1)
        ]
        for ri in range(rows)
    ]

    # Strict perimeter and interior validation so non-table photos never hallucinate fake grids.
    top_cov = sum(h_edge[0]) / cols
    bot_cov = sum(h_edge[rows]) / cols
    left_cov = sum(v_edge[ri][0] for ri in range(rows)) / rows
    right_cov = sum(v_edge[ri][cols] for ri in range(rows)) / rows
    if min(top_cov, bot_cov, left_cov, right_cov) < 0.50:
        return None
    if (top_cov + bot_cov + left_cov + right_cov) / 4.0 < 0.70:
        return None

    # Prune any interior candidate gridline that has zero verified segments (e.g. text-stroke noise).
    keep_ys = [ys[0]] + [ys[ri] for ri in range(1, rows) if any(h_edge[ri])] + [ys[rows]]
    keep_xs = [xs[0]] + [xs[ci] for ci in range(1, cols) if any(v_edge[ri][ci] for ri in range(rows))] + [xs[cols]]
    if len(keep_ys) != len(ys) or len(keep_xs) != len(xs):
        ys, xs = keep_ys, keep_xs
        if len(ys) < 3 or len(xs) < 3:
            return None
        old_rows, old_cols = rows, cols
        rows, cols = len(ys) - 1, len(xs) - 1
        y_alts = {k: v for k, v in ((0, y_alts.get(0)), (rows, y_alts.get(old_rows))) if v is not None}
        x_alts = {k: v for k, v in ((0, x_alts.get(0)), (cols, x_alts.get(old_cols))) if v is not None}
        h_edge = [
            [_line_seg_present(c_dark, cw, ch, ys[ri], xs[ci], xs[ci + 1], tol=seg_tol, alt_coord=y_alts.get(ri))
             for ci in range(cols)]
            for ri in range(rows + 1)
        ]
        v_edge = [
            [_line_seg_present(c_dark_t, ch, cw, xs[ci], ys[ri], ys[ri + 1], tol=seg_tol, alt_coord=x_alts.get(ci))
             for ci in range(cols + 1)]
            for ri in range(rows)
        ]

    inner_h = sum(1 for ri in range(1, rows) if any(h_edge[ri]))
    inner_v = sum(1 for ci in range(1, cols) if any(v_edge[ri][ci] for ri in range(rows)))
    if inner_h < 1 or inner_v < 1:
        return None

    # Close outer perimeter for exact rectangular tiling
    for ci in range(cols):
        h_edge[0][ci] = True
        h_edge[rows][ci] = True
    for ri in range(rows):
        v_edge[ri][0] = True
        v_edge[ri][cols] = True

    xs_pdf = [(bx0 + x + pix.x) / scale for x in xs]
    ys_pdf = [(by0 + y + pix.y) / scale for y in ys]
    cells = _build_cells_from_edges(xs_pdf, ys_pdf, h_edge, v_edge)
    if not cells:
        return None

    # Emit merged contiguous verified grid line segments in PDF points
    grid_lines: list[tuple[tuple[float, float], tuple[float, float]]] = []
    for ri, y_pdf in enumerate(ys_pdf):
        run_start: float | None = None
        for ci in range(cols):
            if h_edge[ri][ci]:
                if run_start is None:
                    run_start = xs_pdf[ci]
            else:
                if run_start is not None:
                    grid_lines.append(((run_start, y_pdf), (xs_pdf[ci], y_pdf)))
                    run_start = None
        if run_start is not None:
            grid_lines.append(((run_start, y_pdf), (xs_pdf[-1], y_pdf)))

    for ci, x_pdf in enumerate(xs_pdf):
        run_start = None
        for ri in range(rows):
            if v_edge[ri][ci]:
                if run_start is None:
                    run_start = ys_pdf[ri]
            else:
                if run_start is not None:
                    grid_lines.append(((x_pdf, run_start), (x_pdf, ys_pdf[ri])))
                    run_start = None
        if run_start is not None:
            grid_lines.append(((x_pdf, run_start), (x_pdf, ys_pdf[-1])))

    return PerspectiveGridResult(
        bbox=(xs_pdf[0], ys_pdf[0], xs_pdf[-1], ys_pdf[-1]),
        row_count=rows,
        col_count=cols,
        cells=cells,
        lines=grid_lines,
        source_quad=src_quad_pt,
        target_rect=(dst_quad_pt[0][0], dst_quad_pt[0][1], dst_quad_pt[2][0], dst_quad_pt[2][1]),
        forward_coeffs=fwd_coeffs_pt,
        inverse_coeffs=inv_coeffs_pt,
        is_skewed=is_skewed,
        rectified_image=rectified if return_image else None,
    )
