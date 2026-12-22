//! PP-OCRv6 DBNet text detector with smart ink-ROI cropping, adaptive resolution,
//! morphological dilation, connected-component convex hull, rotating calipers minAreaRect,
//! exact polygon box scoring, and O(1) rotated-rectangle unclipping.

use crate::image_ops::{resize_rgb, DeskewTransform, PreprocessedPage, RgbImage};
use crate::ort_api::OrtSession;

const DET_THRESH: f32 = 0.3;
const DET_BOX_THRESH: f32 = 0.5;
const DET_UNCLIP_RATIO: f32 = 1.6;
const DET_MAX_CANDIDATES: usize = 10000;
const DET_MIN_SIDE: f32 = 3.0;

#[derive(Clone, Debug)]
pub struct DetectedBox {
    /// Four corners ordered [tl, tr, br, bl] in working image coordinates.
    pub quad: [[f32; 2]; 4],
    /// Four corners mapped back to original page coordinates (identical to `quad` if not deskewed).
    pub orig_quad: [[f32; 2]; 4],
}

/// Run PP-OCRv6 DBNet detection on a preprocessed page.
pub fn detect_text_boxes(
    session: &OrtSession,
    page: &PreprocessedPage,
) -> Result<Vec<DetectedBox>, String> {
    let (rx0, ry0, rx1, ry1) = page.ink_roi;
    let full_roi = rx0 == 0 && ry0 == 0 && rx1 == page.working.width && ry1 == page.working.height;
    let roi_owned;
    let roi: &RgbImage = if full_roi {
        &page.working
    } else {
        roi_owned = page.working.crop(rx0, ry0, rx1, ry1);
        &roi_owned
    };

    let roi_w = roi.width;
    let roi_h = roi.height;
    if roi_w < 8 || roi_h < 8 {
        return Ok(Vec::new());
    }

    // Adaptive detection resolution:
    // - Tiny/dense print (< 16 px median line height): preserve high detail (up to 1600-1920)
    // - Standard office text (16..28 px): 1152-1280
    // - Large clean text (>= 28 px): fast 960
    let max_dim = roi_w.max(roi_h);
    let target_limit: usize = if page.median_line_height < 14.0 {
        1920
    } else if page.median_line_height < 21.0 {
        1536
    } else if page.median_line_height < 30.0 {
        1152
    } else {
        960
    };

    let ratio = if max_dim > target_limit {
        target_limit as f32 / max_dim as f32
    } else {
        1.0
    };

    let mut resize_w = ((roi_w as f32 * ratio / 32.0).round() as usize * 32).max(32);
    let mut resize_h = ((roi_h as f32 * ratio / 32.0).round() as usize * 32).max(32);
    // Keep very small crops reasonably readable for DBNet (at least 64px if small).
    if max_dim < 64 {
        resize_w = resize_w.max(64);
        resize_h = resize_h.max(64);
    }

    let resized = resize_rgb(roi, resize_w, resize_h);
    let plane = resize_w * resize_h;
    let mut input = vec![0.0f32; 3 * plane];
    let inv_scale = 1.0f32 / 127.5;
    // RapidOCR / PaddleOCR feeds BGR channel order with mean=0.5, std=0.5 -> (v/127.5 - 1.0).
    let (ch0, rest) = input.split_at_mut(plane);
    let (ch1, ch2) = rest.split_at_mut(plane);
    for (i, px) in resized.data.chunks_exact(3).enumerate() {
        ch0[i] = px[2] as f32 * inv_scale - 1.0; // B
        ch1[i] = px[1] as f32 * inv_scale - 1.0; // G
        ch2[i] = px[0] as f32 * inv_scale - 1.0; // R
    }

    let (pred, dims) = session.run_f32(&input, &[1, 3, resize_h as i64, resize_w as i64])?;
    if dims.len() != 4 {
        return Err("Unexpected DBNet output rank".into());
    }
    let out_h = dims[2] as usize;
    let out_w = dims[3] as usize;
    if pred.len() < out_h * out_w {
        return Err("DBNet output buffer too short".into());
    }

    let raw_boxes = db_postprocess(
        &pred[..out_h * out_w],
        out_w,
        out_h,
        roi_w as f32,
        roi_h as f32,
    );

    let ox = rx0 as f32;
    let oy = ry0 as f32;
    let w_lim = page.working.width as f32;
    let h_lim = page.working.height as f32;

    let mut boxes: Vec<DetectedBox> = Vec::with_capacity(raw_boxes.len());
    for mut q in raw_boxes {
        for pt in &mut q {
            pt[0] = (pt[0] + ox).clamp(0.0, w_lim);
            pt[1] = (pt[1] + oy).clamp(0.0, h_lim);
        }
        let bw = ((q[1][0] - q[0][0]).hypot(q[1][1] - q[0][1]))
            .max((q[2][0] - q[3][0]).hypot(q[2][1] - q[3][1]));
        let bh = ((q[3][0] - q[0][0]).hypot(q[3][1] - q[0][1]))
            .max((q[2][0] - q[1][0]).hypot(q[2][1] - q[1][1]));
        if bw < 3.0 || bh < 3.0 {
            continue;
        }
        let orig_quad = map_quad_inverse(q, &page.deskew);
        boxes.push(DetectedBox { quad: q, orig_quad });
    }

    sort_boxes(&mut boxes);
    Ok(boxes)
}

fn map_quad_inverse(quad: [[f32; 2]; 4], deskew: &DeskewTransform) -> [[f32; 2]; 4] {
    if !deskew.active {
        return quad;
    }
    [
        deskew.inverse_point(quad[0][0], quad[0][1]),
        deskew.inverse_point(quad[1][0], quad[1][1]),
        deskew.inverse_point(quad[2][0], quad[2][1]),
        deskew.inverse_point(quad[3][0], quad[3][1]),
    ]
}

fn db_postprocess(
    pred: &[f32],
    w: usize,
    h: usize,
    dest_w: f32,
    dest_h: f32,
) -> Vec<[[f32; 2]; 4]> {
    let n = w * h;
    let mut bin = vec![0u8; n];
    for i in 0..n {
        if pred[i] > DET_THRESH {
            bin[i] = 1;
        }
    }

    // 3x3 morphological dilation (use_dilation = true in RapidOCR config.yaml).
    let mut dilated = vec![0u8; n];
    for y in 0..h {
        let y0 = y.saturating_sub(1);
        let y1 = (y + 1).min(h - 1);
        for x in 0..w {
            if bin[y * w + x] != 0 {
                let x0 = x.saturating_sub(1);
                let x1 = (x + 1).min(w - 1);
                for yy in y0..=y1 {
                    let row = yy * w;
                    for xx in x0..=x1 {
                        dilated[row + xx] = 1;
                    }
                }
            }
        }
    }

    // Extract 8-connected components and collect only their boundary pixels (4-neighbor border).
    let mut visited = vec![0u8; n];
    let mut stack: Vec<(usize, usize)> = Vec::new();
    let mut results: Vec<[[f32; 2]; 4]> = Vec::new();
    let scale_x = dest_w / w as f32;
    let scale_y = dest_h / h as f32;

    for sy in 0..h {
        for sx in 0..w {
            let start = sy * w + sx;
            if dilated[start] == 0 || visited[start] != 0 {
                continue;
            }
            if results.len() >= DET_MAX_CANDIDATES {
                break;
            }
            visited[start] = 1;
            stack.clear();
            stack.push((sx, sy));

            let mut boundary: Vec<[f32; 2]> = Vec::new();
            let mut min_x = sx;
            let mut max_x = sx;
            let mut min_y = sy;
            let mut max_y = sy;
            let mut comp_area = 0usize;

            while let Some((cx, cy)) = stack.pop() {
                comp_area += 1;
                if cx < min_x { min_x = cx; }
                if cx > max_x { max_x = cx; }
                if cy < min_y { min_y = cy; }
                if cy > max_y { max_y = cy; }

                // Check if (cx, cy) is on the component's boundary (any 4-neighbor is 0 or out of bounds).
                let is_border = cx == 0
                    || cy == 0
                    || cx + 1 == w
                    || cy + 1 == h
                    || dilated[cy * w + cx - 1] == 0
                    || dilated[cy * w + cx + 1] == 0
                    || dilated[(cy - 1) * w + cx] == 0
                    || dilated[(cy + 1) * w + cx] == 0;
                if is_border {
                    boundary.push([cx as f32, cy as f32]);
                }

                // 8-connected flood fill
                let ny0 = cy.saturating_sub(1);
                let ny1 = (cy + 1).min(h - 1);
                let nx0 = cx.saturating_sub(1);
                let nx1 = (cx + 1).min(w - 1);
                for ny in ny0..=ny1 {
                    let row = ny * w;
                    for nx in nx0..=nx1 {
                        let idx = row + nx;
                        if dilated[idx] != 0 && visited[idx] == 0 {
                            visited[idx] = 1;
                            stack.push((nx, ny));
                        }
                    }
                }
            }

            if comp_area < 4 || (max_x - min_x + 1) < 2 || (max_y - min_y + 1) < 2 {
                continue;
            }

            let hull = convex_hull(&mut boundary);
            let Some((mini_box, sside)) = min_area_rect(&hull) else {
                continue;
            };
            if sside < DET_MIN_SIDE {
                continue;
            }

            let score = box_score_fast(pred, w, h, &mini_box);
            if score < DET_BOX_THRESH {
                continue;
            }

            let expanded = unclip_rect(&mini_box, DET_UNCLIP_RATIO);
            let exp_sside = rect_short_side(&expanded);
            if exp_sside < DET_MIN_SIDE + 2.0 {
                continue;
            }

            let mut scaled = [[0.0f32; 2]; 4];
            for i in 0..4 {
                scaled[i][0] = (expanded[i][0] * scale_x).clamp(0.0, dest_w);
                scaled[i][1] = (expanded[i][1] * scale_y).clamp(0.0, dest_h);
            }
            results.push(order_points_clockwise(scaled));
        }
    }

    results
}

#[inline]
fn cross(o: [f32; 2], a: [f32; 2], b: [f32; 2]) -> f32 {
    (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0])
}

/// Andrew's monotone chain 2D convex hull (CCW).
fn convex_hull(pts: &mut Vec<[f32; 2]>) -> Vec<[f32; 2]> {
    if pts.len() <= 3 {
        return pts.clone();
    }
    pts.sort_by(|a, b| a[0].total_cmp(&b[0]).then_with(|| a[1].total_cmp(&b[1])));
    pts.dedup();
    if pts.len() <= 3 {
        return pts.clone();
    }
    let mut lower: Vec<[f32; 2]> = Vec::with_capacity(pts.len());
    for &p in pts.iter() {
        while lower.len() >= 2 && cross(lower[lower.len() - 2], lower[lower.len() - 1], p) <= 0.0 {
            lower.pop();
        }
        lower.push(p);
    }
    let mut upper: Vec<[f32; 2]> = Vec::with_capacity(pts.len());
    for &p in pts.iter().rev() {
        while upper.len() >= 2 && cross(upper[upper.len() - 2], upper[upper.len() - 1], p) <= 0.0 {
            upper.pop();
        }
        upper.push(p);
    }
    lower.pop();
    upper.pop();
    lower.extend(upper);
    lower
}

/// Minimum-area enclosing rectangle of a convex hull. Returns ordered corners + shortest side.
fn min_area_rect(hull: &[[f32; 2]]) -> Option<([[f32; 2]; 4], f32)> {
    let m = hull.len();
    if m == 0 {
        return None;
    }
    if m <= 2 {
        let mut x0 = f32::INFINITY;
        let mut y0 = f32::INFINITY;
        let mut x1 = f32::NEG_INFINITY;
        let mut y1 = f32::NEG_INFINITY;
        for &p in hull {
            x0 = x0.min(p[0]);
            y0 = y0.min(p[1]);
            x1 = x1.max(p[0]);
            y1 = y1.max(p[1]);
        }
        let s = (x1 - x0).min(y1 - y0);
        return Some(([[x0, y0], [x1, y0], [x1, y1], [x0, y1]], s));
    }

    let mut best_area = f32::INFINITY;
    let mut best_quad = [[0.0f32; 2]; 4];
    let mut best_short = 0.0f32;

    for i in 0..m {
        let p0 = hull[i];
        let p1 = hull[(i + 1) % m];
        let dx = p1[0] - p0[0];
        let dy = p1[1] - p0[1];
        let len = dx.hypot(dy);
        if len < 1e-6 {
            continue;
        }
        let ux = dx / len;
        let uy = dy / len;
        let vx = -uy;
        let vy = ux;

        let mut min_u = f32::INFINITY;
        let mut max_u = f32::NEG_INFINITY;
        let mut min_v = f32::INFINITY;
        let mut max_v = f32::NEG_INFINITY;
        for &p in hull {
            let u = p[0] * ux + p[1] * uy;
            let v = p[0] * vx + p[1] * vy;
            if u < min_u { min_u = u; }
            if u > max_u { max_u = u; }
            if v < min_v { min_v = v; }
            if v > max_v { max_v = v; }
        }
        let w = max_u - min_u;
        let h = max_v - min_v;
        let area = w * h;
        if area < best_area {
            best_area = area;
            best_short = w.min(h);
            best_quad = [
                [min_u * ux + min_v * vx, min_u * uy + min_v * vy],
                [max_u * ux + min_v * vx, max_u * uy + min_v * vy],
                [max_u * ux + max_v * vx, max_u * uy + max_v * vy],
                [min_u * ux + max_v * vx, min_u * uy + max_v * vy],
            ];
        }
    }

    if !best_area.is_finite() {
        return None;
    }
    Some((order_points_clockwise(best_quad), best_short))
}

/// Order 4 points as [tl, tr, br, bl] matching RapidOCR's `get_mini_boxes` / `order_points_clockwise`.
pub fn order_points_clockwise(mut pts: [[f32; 2]; 4]) -> [[f32; 2]; 4] {
    pts.sort_by(|a, b| a[0].total_cmp(&b[0]).then_with(|| a[1].total_cmp(&b[1])));
    let (tl, bl) = if pts[0][1] <= pts[1][1] {
        (pts[0], pts[1])
    } else {
        (pts[1], pts[0])
    };
    let (tr, br) = if pts[2][1] <= pts[3][1] {
        (pts[2], pts[3])
    } else {
        (pts[3], pts[2])
    };
    [tl, tr, br, bl]
}

/// Mean probability inside the quad (exact match to DBPostProcess.box_score_fast).
fn box_score_fast(pred: &[f32], w: usize, h: usize, quad: &[[f32; 2]; 4]) -> f32 {
    let mut min_x = f32::INFINITY;
    let mut max_x = f32::NEG_INFINITY;
    let mut min_y = f32::INFINITY;
    let mut max_y = f32::NEG_INFINITY;
    for &p in quad {
        min_x = min_x.min(p[0]);
        max_x = max_x.max(p[0]);
        min_y = min_y.min(p[1]);
        max_y = max_y.max(p[1]);
    }
    let x0 = (min_x.floor() as isize).clamp(0, w as isize - 1) as usize;
    let x1 = (max_x.ceil() as isize).clamp(0, w as isize - 1) as usize;
    let y0 = (min_y.floor() as isize).clamp(0, h as isize - 1) as usize;
    let y1 = (max_y.ceil() as isize).clamp(0, h as isize - 1) as usize;

    let mut sum = 0.0f32;
    let mut cnt = 0u32;
    for y in y0..=y1 {
        let py = y as f32 + 0.5;
        let row = y * w;
        for x in x0..=x1 {
            let px = x as f32 + 0.5;
            if point_in_convex_quad(px, py, quad) {
                sum += pred[row + x];
                cnt += 1;
            }
        }
    }
    if cnt == 0 {
        // Fallback to center sample for ultra-thin boxes
        let cx = ((min_x + max_x) * 0.5).clamp(0.0, (w - 1) as f32) as usize;
        let cy = ((min_y + max_y) * 0.5).clamp(0.0, (h - 1) as f32) as usize;
        return pred[cy * w + cx];
    }
    sum / cnt as f32
}

#[inline]
fn point_in_convex_quad(px: f32, py: f32, q: &[[f32; 2]; 4]) -> bool {
    let mut pos = 0;
    let mut neg = 0;
    for i in 0..4 {
        let a = q[i];
        let b = q[(i + 1) % 4];
        let c = (b[0] - a[0]) * (py - a[1]) - (b[1] - a[1]) * (px - a[0]);
        if c > 1e-5 {
            pos += 1;
        } else if c < -1e-5 {
            neg += 1;
        }
    }
    pos == 0 || neg == 0
}

/// Exact O(1) outward expansion of a rotated rectangle matching pyclipper unclip + minAreaRect.
fn unclip_rect(q: &[[f32; 2]; 4], unclip_ratio: f32) -> [[f32; 2]; 4] {
    let ux = q[1][0] - q[0][0];
    let uy = q[1][1] - q[0][1];
    let vx = q[3][0] - q[0][0];
    let vy = q[3][1] - q[0][1];
    let w = ux.hypot(uy).max(1e-4);
    let h = vx.hypot(vy).max(1e-4);
    let area = w * h;
    let perim = 2.0 * (w + h);
    let dist = area * unclip_ratio / perim;

    let du_x = (ux / w) * dist;
    let du_y = (uy / w) * dist;
    let dv_x = (vx / h) * dist;
    let dv_y = (vy / h) * dist;

    [
        [q[0][0] - du_x - dv_x, q[0][1] - du_y - dv_y],
        [q[1][0] + du_x - dv_x, q[1][1] + du_y - dv_y],
        [q[2][0] + du_x + dv_x, q[2][1] + du_y + dv_y],
        [q[3][0] - du_x + dv_x, q[3][1] - du_y + dv_y],
    ]
}

fn rect_short_side(q: &[[f32; 2]; 4]) -> f32 {
    let w = (q[1][0] - q[0][0]).hypot(q[1][1] - q[0][1]);
    let h = (q[3][0] - q[0][0]).hypot(q[3][1] - q[0][1]);
    w.min(h)
}

/// Sort boxes top-to-bottom, left-to-right matching RapidOCR's `sorted_boxes`.
fn sort_boxes(boxes: &mut [DetectedBox]) {
    boxes.sort_by(|a, b| {
        a.quad[0][1]
            .total_cmp(&b.quad[0][1])
            .then_with(|| a.quad[0][0].total_cmp(&b.quad[0][0]))
    });
    for i in 0..boxes.len().saturating_sub(1) {
        for j in (0..=i).rev() {
            if (boxes[j + 1].quad[0][1] - boxes[j].quad[0][1]).abs() < 10.0
                && boxes[j + 1].quad[0][0] < boxes[j].quad[0][0]
            {
                boxes.swap(j, j + 1);
            } else {
                break;
            }
        }
    }
}
