"""Perspective and skew rectification + verified grid reconstruction for scanned/photographed tables."""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import math
from statistics import median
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


@dataclass
class SkewedRulesHint:
    """Detected tilted parallel horizontal rules (e.g. skewed three-line tables) without full vertical grid."""
    slope: float
    forward_coeffs: tuple[float, ...]
    horizontal_rules: list[tuple[float, float, float]]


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


def rotation_homography(angle_rad: float, cx: float, cy: float) -> tuple[float, ...]:
    """Return 8-tuple homography for a 2D rotation around (cx, cy)."""
    c = math.cos(angle_rad)
    s = math.sin(angle_rad)
    tx = cx - c * cx + s * cy
    ty = cy - s * cx - c * cy
    return (c, -s, tx, s, c, ty, 0.0, 0.0)


def apply_homography(coeffs: tuple[float, ...], x: float, y: float) -> tuple[float, float]:
    a, b, c, d, e, f, g, h = coeffs
    denom = g * x + h * y + 1.0
    if abs(denom) < 1e-9:
        return (x, y)
    return ((a * x + b * y + c) / denom, (d * x + e * y + f) / denom)


def _tight_mapped_box(
    coeffs: tuple[float, ...],
    bbox: tuple[float, float, float, float],
) -> tuple[float, float, float, float]:
    """Map a character/small box by its center without AABB rotation inflation."""
    x0, y0, x1, y1 = bbox
    cx, cy = (x0 + x1) / 2.0, (y0 + y1) / 2.0
    rcx, rcy = apply_homography(coeffs, cx, cy)
    rx1, ry1 = apply_homography(coeffs, cx + 1.0, cy)
    rx2, ry2 = apply_homography(coeffs, cx, cy + 1.0)
    sx = math.hypot(rx1 - rcx, ry1 - rcy)
    sy = math.hypot(rx2 - rcx, ry2 - rcy)
    hw = max(0.5, (x1 - x0) * 0.5 * sx)
    hh = max(0.5, (y1 - y0) * 0.5 * sy)
    return (rcx - hw, rcy - hh, rcx + hw, rcy + hh)


def transform_spans(spans: list[dict], coeffs: tuple[float, ...]) -> list[dict]:
    """Map PDF/OCR span and character boxes into rectified table coordinates without AABB row bleed."""
    if not spans:
        return []
    p0 = apply_homography(coeffs, 0.0, 0.0)
    p1 = apply_homography(coeffs, 100.0, 0.0)
    rot_slope = abs((p1[1] - p0[1]) / max(1e-6, abs(p1[0] - p0[0])))
    steep_rot = rot_slope >= 0.06  # >= ~3.4 degrees

    mapped: list[dict] = []
    for span in spans:
        new_span = dict(span)
        chars = span.get("chars") or []
        if chars:
            char_centers = [((c["bbox"][0] + c["bbox"][2]) / 2.0, (c["bbox"][1] + c["bbox"][3]) / 2.0) for c in chars]
            ys = [cy for _, cy in char_centers]
            xs = [cx for cx, _ in char_centers]
            span_w = max(xs) - min(xs) if len(xs) > 1 else 0.0
            flat_horizontal = len(chars) >= 2 and span_w > 12.0 and (max(ys) - min(ys)) < 1.8

            if steep_rot and flat_horizontal:
                sx0, sy0, sx1, sy1 = span["bbox"]
                scx, scy = (sx0 + sx1) / 2.0, (sy0 + sy1) / 2.0
                rcx_mid, rcy_mid = apply_homography(coeffs, scx, scy)
                rx1, ry1 = apply_homography(coeffs, scx + 1.0, scy)
                rx2, ry2 = apply_homography(coeffs, scx, scy + 1.0)
                scale_x = math.hypot(rx1 - rcx_mid, ry1 - rcy_mid)
                scale_y = math.hypot(rx2 - rcx_mid, ry2 - rcy_mid)
                new_chars = []
                for ch, (cx, cy) in zip(chars, char_centers):
                    bx0, by0, bx1, by1 = ch["bbox"]
                    hw = max(0.5, (bx1 - bx0) * 0.5 * scale_x)
                    hh = max(0.5, (by1 - by0) * 0.5 * scale_y)
                    ncx = rcx_mid + (cx - scx) * scale_x
                    ncy = rcy_mid + (cy - scy) * scale_y
                    new_chars.append(dict(ch, bbox=(ncx - hw, ncy - hh, ncx + hw, ncy + hh)))
            else:
                new_chars = [dict(ch, bbox=_tight_mapped_box(coeffs, ch["bbox"])) for ch in chars]

            new_span["chars"] = new_chars
            new_span["bbox"] = (
                min(c["bbox"][0] for c in new_chars),
                min(c["bbox"][1] for c in new_chars),
                max(c["bbox"][2] for c in new_chars),
                max(c["bbox"][3] for c in new_chars),
            )
        else:
            new_span["bbox"] = _tight_mapped_box(coeffs, span["bbox"])
        mapped.append(new_span)
    return mapped


def _dark_stroke_map(img: Image.Image, *, value: int = 255) -> Image.Image:
    """Illumination-invariant local-contrast dark stroke binarization resilient to shadows and low contrast."""
    w, h = img.size
    diff = ImageChops.subtract(img.filter(ImageFilter.MaxFilter(5)), img)
    hist = diff.histogram()
    total = w * h
    cutoff = max(1, int(total * 0.005))
    acc = 0
    p995 = 0
    for level in range(255, -1, -1):
        acc += hist[level]
        if acc >= cutoff:
            p995 = level
            break
    thr = max(16, min(26, int(p995 * 0.18)))
    return diff.point(lambda v: value if v > thr else 0)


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
    *,
    min_abs_run: int = 35,
    nms_gap: int = 6,
) -> list[tuple[int, int, float, int, int]]:
    w, h = bin_img.size
    min_run = max(min_abs_run, int(w * min_run_frac))
    half_w = w / 2.0
    candidates: list[tuple[int, int, float, int, int]] = []
    for slope in slopes:
        pad_y = min(int(h * 0.25), int(abs(slope) * half_w * 0.65))
        th = h + 2 * pad_y
        warped = bin_img.transform(
            (w, th),
            Image.Transform.AFFINE,
            (1.0, 0.0, 0.0, slope, 1.0, -slope * half_w - pad_y),
            Image.Resampling.NEAREST,
            fillcolor=0,
        )
        raw = warped.tobytes()
        for wy in range(1, th - 1):
            row = raw[wy * w : (wy + 1) * w]
            if row.count(255) < min_run:
                continue
            run_len, x0, x1 = _scan_row_best_run(row, min_run)
            if run_len >= min_run:
                candidates.append((run_len, wy - pad_y, slope, x0, x1))
    candidates.sort(key=lambda item: -item[0])
    kept: list[tuple[int, int, float, int, int]] = []
    for cand in candidates:
        _, y, _, _, _ = cand
        if all(abs(y - ky) > nms_gap for _, ky, _, _, _ in kept):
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
    pad_y = max(0, 8 - y0, y0 + 8 - h)
    th = h + 2 * pad_y
    y_lo = max(1, y0 + pad_y - 6)
    y_hi = min(th - 1, y0 + pad_y + 7)
    min_accept = max(25, int(run_len * 0.7))
    for step in range(-16, 17):
        slope = round(s0 + step * 0.0005, 5)
        warped = bin_img.transform(
            (w, th),
            Image.Transform.AFFINE,
            (1.0, 0.0, 0.0, slope, 1.0, -slope * half_w - pad_y),
            Image.Resampling.NEAREST,
            fillcolor=0,
        )
        raw = warped.tobytes()
        for wy in range(y_lo, y_hi):
            row = raw[wy * w : (wy + 1) * w]
            if row.count(255) < min_accept:
                continue
            rlen, rx0, rx1 = _scan_row_best_run(row, min_accept)
            if rlen > best[0]:
                best = (rlen, float(wy - pad_y), slope, rx0, rx1)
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
    margin_x, margin_y = width * 0.16, height * 0.16
    if any(x < -margin_x or x > width + margin_x or y < -margin_y or y > height + margin_y for x, y in quad):
        return False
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
    min_inner_gap: int = 14,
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
        if val - cleaned[-1] < min_inner_gap:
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


def _narrow_slopes(coarse_lines: list[tuple[int, int, float, int, int]], limit: float = 0.34) -> list[float]:
    """Build fine slope grid (step 0.008) around detected coarse slopes."""
    pts: set[float] = set()
    for _, _, s, _, _ in coarse_lines:
        lo = max(-limit, s - 0.032)
        hi = min(limit, s + 0.032)
        cur = round(lo / 0.008) * 0.008
        while cur <= hi + 1e-6:
            pts.add(round(cur, 4))
            cur += 0.008
    return sorted(pts)


def detect_perspective_table(
    page,
    *,
    return_image: bool = False,
    diagnostics: dict | None = None,
) -> PerspectiveGridResult | None:
    """Detect, perspective-rectify, and reconstruct a ruled table from a photographed/skewed page.

    When diagnostics dict is passed, records 'extreme_skew' (> +-18 deg) or
    'skewed_rules' (SkewedRulesHint for tilted three-line tables without vertical rules).
    """
    import pymupdf as p

    if not page.get_images():
        return None
    page_max = max(1.0, page.rect.width, page.rect.height)
    scale = min(2.0, 3200.0 / page_max)
    # --- Stage 1: Fast coarse pre-screen rendered directly at ~520px (~0.04s) ---
    pre_pdf_scale = min(scale, 520.0 / page_max)
    pre_pix = page.get_pixmap(
        matrix=p.Matrix(pre_pdf_scale, pre_pdf_scale),
        colorspace=p.csGRAY,
        alpha=False,
        annots=False,
    )
    pw, ph = pre_pix.width, pre_pix.height
    if pw < 40 or ph < 40:
        return None
    pre_img = Image.frombytes("L", (pw, ph), pre_pix.samples)
    pre_bin = _dark_stroke_map(pre_img, value=255)

    coarse_slopes = [round(i * 0.025, 4) for i in range(-14, 15)]
    coarse_h = _find_tilted_lines(pre_bin, coarse_slopes, min_run_frac=0.22, min_abs_run=24, nms_gap=4)
    if len(coarse_h) < 3:
        if diagnostics is not None:
            extreme_slopes = [round(s, 3) for s in (-0.65, -0.55, -0.46, -0.39, -0.36, 0.36, 0.39, 0.46, 0.55, 0.65)]
            ext_h = _find_tilted_lines(pre_bin, extreme_slopes, min_run_frac=0.22, min_abs_run=24, nms_gap=4)
            if len(ext_h) >= 3:
                diagnostics["extreme_skew"] = True
        return None

    pre_v_bin = pre_bin.transpose(Image.Transpose.TRANSPOSE)
    coarse_v = _find_tilted_lines(pre_v_bin, coarse_slopes, min_run_frac=0.22, min_abs_run=24, nms_gap=4)

    if len(coarse_v) < 3:
        if diagnostics is not None:
            dominant_s = median(h[2] for h in coarse_h)
            if abs(dominant_s) >= 0.30:
                extreme_slopes = [round(s, 3) for s in (-0.65, -0.55, -0.46, -0.39, -0.36, 0.36, 0.39, 0.46, 0.55, 0.65)]
                ext_h = _find_tilted_lines(pre_bin, extreme_slopes, min_run_frac=0.22, min_abs_run=24, nms_gap=4)
                if len(ext_h) >= 3:
                    diagnostics["extreme_skew"] = True
                    return None
            parallel = [h for h in coarse_h if abs(h[2] - dominant_s) <= 0.03]
            if len(parallel) >= 3 and abs(dominant_s) >= 0.015:
                angle = -math.atan(dominant_s)
                cx_pt = (pw * 0.5 + pre_pix.x) / pre_pdf_scale
                cy_pt = (ph * 0.5 + pre_pix.y) / pre_pdf_scale
                fwd = rotation_homography(angle, cx_pt, cy_pt)
                rules = []
                for _, ym, sh, x0, x1 in parallel:
                    bh = ym - sh * pw / 2.0
                    p_left = apply_homography(fwd, (x0 + pre_pix.x) / pre_pdf_scale, ((sh * x0 + bh) + pre_pix.y) / pre_pdf_scale)
                    p_right = apply_homography(fwd, (x1 + pre_pix.x) / pre_pdf_scale, ((sh * x1 + bh) + pre_pix.y) / pre_pdf_scale)
                    rules.append(((p_left[1] + p_right[1]) / 2.0, min(p_left[0], p_right[0]), max(p_left[0], p_right[0])))
                diagnostics["skewed_rules"] = SkewedRulesHint(slope=dominant_s, forward_coeffs=fwd, horizontal_rules=rules)
        return None

    if abs(median(h[2] for h in coarse_h)) >= 0.32:
        extreme_slopes = [round(s, 3) for s in (-0.65, -0.55, -0.46, -0.39, -0.36, 0.36, 0.39, 0.46, 0.55, 0.65)]
        ext_h = _find_tilted_lines(pre_bin, extreme_slopes, min_run_frac=0.22, min_abs_run=24, nms_gap=4)
        if len(ext_h) >= 3 and max(l[0] for l in ext_h) > max(l[0] for l in coarse_h) * 1.15:
            if diagnostics is not None:
                diagnostics["extreme_skew"] = True
            return None

    def _probe_extreme():
        if diagnostics is not None and not diagnostics.get("extreme_skew"):
            extreme_slopes = [round(s, 3) for s in (-0.65, -0.55, -0.46, -0.39, -0.36, 0.36, 0.39, 0.46, 0.55, 0.65)]
            ext_h = _find_tilted_lines(pre_bin, extreme_slopes, min_run_frac=0.22, min_abs_run=24, nms_gap=4)
            if len(ext_h) >= 3:
                diagnostics["extreme_skew"] = True

    # --- Stage 2: Render full-res pixmap lazily now that coarse grid lines were confirmed ---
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
    det_scale = min(1.0, 960.0 / max(width, height))
    dw = max(1, int(round(width * det_scale)))
    dh = max(1, int(round(height * det_scale)))
    small = full_img.resize((dw, dh), Image.Resampling.BILINEAR) if det_scale < 1.0 else full_img
    binary = _dark_stroke_map(small, value=255)

    h_slopes = _narrow_slopes(coarse_h)
    v_slopes = _narrow_slopes(coarse_v)
    h_lines = _find_tilted_lines(binary, h_slopes, min_run_frac=0.22)
    if len(h_lines) < 3:
        return None
    v_bin = binary.transpose(Image.Transpose.TRANSPOSE)
    v_lines = _find_tilted_lines(v_bin, v_slopes, min_run_frac=0.22)
    if len(v_lines) < 3:
        return None

    tol = 20.0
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
        _probe_extreme()
        return None
    _, comp_hs, comp_vs = best_comp

    # Recover clipped outer parallel H-lines (e.g. steep rotation where a top/bottom border's corner
    # was clipped off the page edge and missed direct endpoint crossings with left_v/right_v).
    med_hs = median(h[2] for h in comp_hs)
    max_hlen = max(h[0] for h in comp_hs)
    comp_h_ys = sorted(h[1] for h in comp_hs)
    row_span = max(30, comp_h_ys[-1] - comp_h_ys[0])
    comp_left = min(h[3] for h in comp_hs)
    comp_right = max(h[4] for h in comp_hs)
    comp_w = max(1, comp_right - comp_left)
    lv_line = min(comp_vs, key=lambda l: l[1])
    rv_line = max(comp_vs, key=lambda l: l[1])

    def _visible_h_span(hl_item: tuple[int, int, float, int, int]) -> float:
        """Expected in-bounds horizontal span of a table border line clipped to [0, dw] x [0, dh]."""
        _, ym_h, sh_h, _, _ = hl_item
        lx = max(0.0, lv_line[1] + lv_line[2] * (ym_h - dh / 2.0))
        rx = min(float(dw), rv_line[1] + rv_line[2] * (ym_h - dh / 2.0))
        if abs(sh_h) > 1e-4:
            # y(x) = ym_h + sh_h * (x - dw/2) in [0, dh]
            x_at_0 = dw / 2.0 + (0.0 - ym_h) / sh_h
            x_at_dh = dw / 2.0 + (dh - ym_h) / sh_h
            lo_x, hi_x = min(x_at_0, x_at_dh), max(x_at_0, x_at_dh)
            lx = max(lx, lo_x)
            rx = min(rx, hi_x)
        return max(0.0, rx - lx)

    extra_hs = []
    for hl in h_lines:
        if hl in comp_hs:
            continue
        # Must be parallel, stay within table's X footprint (exclude wider paper edges),
        # and sit within ~1-2 header/footer row heights outside comp_hs.
        lv_x = lv_line[1] + lv_line[2] * (hl[1] - dh / 2.0)
        rv_x = rv_line[1] + rv_line[2] * (hl[1] - dh / 2.0)
        within_sides = (hl[3] >= lv_x - 28 and hl[4] <= rv_x + 28)
        full_table_w = max(1.0, rv_x - lv_x)
        vis_span = _visible_h_span(hl)
        clipped_by_page = (vis_span < full_table_w * 0.88 and vis_span >= 120.0)
        near_page_edge = (hl[3] <= 24 or hl[4] >= dw - 24 or hl[1] <= 75 or hl[1] >= dh - 75)
        len_ok = (
            hl[0] >= max_hlen * 0.78
            or (near_page_edge and hl[0] >= max_hlen * 0.52)
            or (clipped_by_page and hl[0] >= vis_span * 0.72 and hl[0] >= max_hlen * 0.28)
        )
        if within_sides and hl[0] <= max_hlen * 1.08 and abs(hl[2] - med_hs) <= 0.04 and len_ok:
            if (comp_h_ys[0] - row_span * 0.26 <= hl[1] < comp_h_ys[0] - 8
                    or comp_h_ys[-1] + 8 < hl[1] <= comp_h_ys[-1] + row_span * 0.26):
                extra_hs.append(hl)
    all_hs = comp_hs + extra_hs

    max_hlen = max(h[0] for h in all_hs)
    extra_set = set(extra_hs)
    long_hs = [h for h in all_hs if h[0] >= max_hlen * 0.52 or h in extra_set]
    max_vlen = max(v[0] for v in comp_vs)
    long_vs = [v for v in comp_vs if v[0] >= max_vlen * 0.52]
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

    c_bin = _dark_stroke_map(crop, value=1)
    c_dark = c_bin.tobytes()
    c_dark_t = c_bin.transpose(Image.Transpose.TRANSPOSE).tobytes()

    min_h_run = max(45, int(cw * 0.08))
    min_v_run = max(32, int(ch * 0.05))

    h_proj = [0] * ch
    for y in range(ch):
        row = c_dark[y * cw : (y + 1) * cw]
        b = row.replace(b"\x01\x00\x01", b"\x01\x01\x01")
        h_proj[y] = sum(len(seg) for seg in b.split(b"\x00") if len(seg) >= min_h_run)

    v_proj = [0] * cw
    for x in range(cw):
        col = c_dark_t[x * ch : (x + 1) * ch]
        b = col.replace(b"\x01\x00\x01", b"\x01\x01\x01")
        v_proj[x] = sum(len(seg) for seg in b.split(b"\x00") if len(seg) >= min_v_run)

    raw_ys = _find_peaks(h_proj, min_val=max(45, int(cw * 0.12)), min_sep=8)
    raw_xs = _find_peaks(v_proj, min_val=max(40, int(ch * 0.10)), min_sep=8)
    ys, y_alts = _collapse_double_borders(raw_ys, min_inner_gap=max(14, int(ch * 0.018)))
    xs, x_alts = _collapse_double_borders(raw_xs, min_inner_gap=max(14, int(cw * 0.014)))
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

    keep_ys = [ys[0]] + [ys[ri] for ri in range(1, rows) if any(h_edge[ri])] + [ys[rows]]
    keep_xs = [xs[0]] + [xs[ci] for ci in range(1, cols) if any(v_edge[ri][ci] for ri in range(rows))] + [xs[cols]]
    if len(keep_ys) != len(ys) or len(keep_xs) != len(xs):
        old_rows, old_cols = rows, cols
        ys, xs = keep_ys, keep_xs
        if len(ys) < 3 or len(xs) < 3:
            return None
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

    def _seg_in_bounds(rx_px: float, ry_px: float) -> bool:
        ox, oy = apply_homography(pil_coeffs, bx0 + rx_px, by0 + ry_px)
        return 2.0 <= ox <= width - 3.0 and 2.0 <= oy <= height - 3.0

    # Trim false outer rows (e.g. a paper edge parallel to a trapezoid table) whose
    # vertical border strokes are completely absent inside the visible page bounds.
    while rows > 2 and not any(v_edge[0]) and (
        _seg_in_bounds(xs[0], (ys[0] + ys[1]) / 2.0) and _seg_in_bounds(xs[cols], (ys[0] + ys[1]) / 2.0)
    ):
        ys = ys[1:]
        h_edge = h_edge[1:]
        v_edge = v_edge[1:]
        rows -= 1
    while rows > 2 and not any(v_edge[rows - 1]) and (
        _seg_in_bounds(xs[0], (ys[rows - 1] + ys[rows]) / 2.0) and _seg_in_bounds(xs[cols], (ys[rows - 1] + ys[rows]) / 2.0)
    ):
        ys = ys[:-1]
        h_edge = h_edge[:-1]
        v_edge = v_edge[:-1]
        rows -= 1

    def _side_coverage(checks: list[tuple[bool, bool]]) -> float:
        visible = [ok for ok, vis in checks if vis]
        if len(visible) < max(1, int(len(checks) * 0.25)):
            return 0.0
        return sum(visible) / len(visible)

    top_cov = _side_coverage([(h_edge[0][ci], _seg_in_bounds((xs[ci] + xs[ci + 1]) / 2.0, ys[0])) for ci in range(cols)])
    bot_cov = _side_coverage([(h_edge[rows][ci], _seg_in_bounds((xs[ci] + xs[ci + 1]) / 2.0, ys[rows])) for ci in range(cols)])
    left_cov = _side_coverage([(v_edge[ri][0], _seg_in_bounds(xs[0], (ys[ri] + ys[ri + 1]) / 2.0)) for ri in range(rows)])
    right_cov = _side_coverage([(v_edge[ri][cols], _seg_in_bounds(xs[cols], (ys[ri] + ys[ri + 1]) / 2.0)) for ri in range(rows)])

    if min(top_cov, bot_cov, left_cov, right_cov) < 0.50:
        _probe_extreme()
        return None
    if (top_cov + bot_cov + left_cov + right_cov) / 4.0 < 0.70:
        return None

    inner_h = sum(1 for ri in range(1, rows) if any(h_edge[ri]))
    inner_v = sum(1 for ci in range(1, cols) if any(v_edge[ri][ci] for ri in range(rows)))
    if inner_h < 1 or inner_v < 1:
        return None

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
