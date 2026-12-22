//! Native Rust port of `app/ocr/field_reader.py` (`page_turn` and boxed `read_fields`).
//! Uses O(W*H) separable 1D morphological operations instead of OpenCV.

use std::collections::{HashMap, HashSet};

use serde::Deserialize;

use crate::image_ops::{otsu_threshold, resize_gray_area, GrayImage, RgbImage};
use crate::ort_api::OrtSession;
use crate::rec::{classify_crops, recognize_crops, OutputLine};

#[derive(Deserialize)]
pub struct FieldSpec(pub [f32; 4], pub usize, pub Vec<String>);

/// Separable 1D horizontal binary erosion (min) of width `k`.
fn erode_h(src: &[u8], w: usize, h: usize, k: usize) -> Vec<u8> {
    if k <= 1 {
        return src.to_vec();
    }
    let left = (k - 1) / 2;
    let right = k - 1 - left;
    let mut out = vec![0u8; w * h];
    for y in 0..h {
        let row = &src[y * w..(y + 1) * w];
        let mut run = 0usize;
        // Count consecutive nonzero pixels ending at x
        let mut prefix = vec![0u32; w + 1];
        for x in 0..w {
            prefix[x + 1] = prefix[x] + if row[x] != 0 { 1 } else { 0 };
        }
        for x in 0..w {
            let x0 = x.saturating_sub(left);
            let x1 = (x + right + 1).min(w);
            let need = (x1 - x0) as u32;
            if prefix[x1] - prefix[x0] == need && need > 0 {
                out[y * w + x] = 255;
                run += 1;
            }
        }
        let _ = run;
    }
    out
}

/// Separable 1D vertical binary erosion of height `k`.
fn erode_v(src: &[u8], w: usize, h: usize, k: usize) -> Vec<u8> {
    if k <= 1 {
        return src.to_vec();
    }
    let top = (k - 1) / 2;
    let bot = k - 1 - top;
    let mut out = vec![0u8; w * h];
    let mut prefix = vec![0u32; h + 1];
    for x in 0..w {
        prefix[0] = 0;
        for y in 0..h {
            prefix[y + 1] = prefix[y] + if src[y * w + x] != 0 { 1 } else { 0 };
        }
        for y in 0..h {
            let y0 = y.saturating_sub(top);
            let y1 = (y + bot + 1).min(h);
            let need = (y1 - y0) as u32;
            if prefix[y1] - prefix[y0] == need && need > 0 {
                out[y * w + x] = 255;
            }
        }
    }
    out
}

/// Separable 1D horizontal binary dilation of width `k`.
fn dilate_h(src: &[u8], w: usize, h: usize, k: usize) -> Vec<u8> {
    if k <= 1 {
        return src.to_vec();
    }
    let left = (k - 1) / 2;
    let right = k - 1 - left;
    let mut out = vec![0u8; w * h];
    let mut prefix = vec![0u32; w + 1];
    for y in 0..h {
        let row = &src[y * w..(y + 1) * w];
        prefix[0] = 0;
        for x in 0..w {
            prefix[x + 1] = prefix[x] + if row[x] != 0 { 1 } else { 0 };
        }
        for x in 0..w {
            let x0 = x.saturating_sub(left);
            let x1 = (x + right + 1).min(w);
            if prefix[x1] > prefix[x0] {
                out[y * w + x] = 255;
            }
        }
    }
    out
}

/// Separable 1D vertical binary dilation of height `k`.
fn dilate_v(src: &[u8], w: usize, h: usize, k: usize) -> Vec<u8> {
    if k <= 1 {
        return src.to_vec();
    }
    let top = (k - 1) / 2;
    let bot = k - 1 - top;
    let mut out = vec![0u8; w * h];
    let mut prefix = vec![0u32; h + 1];
    for x in 0..w {
        prefix[0] = 0;
        for y in 0..h {
            prefix[y + 1] = prefix[y] + if src[y * w + x] != 0 { 1 } else { 0 };
        }
        for y in 0..h {
            let y0 = y.saturating_sub(top);
            let y1 = (y + bot + 1).min(h);
            if prefix[y1] > prefix[y0] {
                out[y * w + x] = 255;
            }
        }
    }
    out
}

fn dilate_rect(src: &[u8], w: usize, h: usize, kw: usize, kh: usize) -> Vec<u8> {
    let tmp = dilate_h(src, w, h, kw);
    dilate_v(&tmp, w, h, kh)
}

fn open_rect(src: &[u8], w: usize, h: usize, kw: usize, kh: usize) -> Vec<u8> {
    let e1 = erode_h(src, w, h, kw);
    let e2 = erode_v(&e1, w, h, kh);
    dilate_rect(&e2, w, h, kw, kh)
}

/// Find text band bounding boxes after grid removal. Mirrors `field_reader._text_bands`.
fn text_bands(ink: &GrayImage) -> Vec<(usize, usize, usize, usize)> {
    let h = ink.height;
    let w = ink.width;
    let span = ((h.max(w) as f32 / 80.0).round() as usize).max(6);
    let merged = dilate_rect(&ink.data, w, h, span, 3);
    let mut visited = vec![0u8; w * h];
    let mut stack = Vec::new();
    let mut boxes = Vec::new();

    for sy in 0..h {
        for sx in 0..w {
            let sidx = sy * w + sx;
            if merged[sidx] == 0 || visited[sidx] != 0 {
                continue;
            }
            visited[sidx] = 1;
            stack.clear();
            stack.push((sx, sy));
            let (mut x0, mut x1, mut y0, mut y1) = (sx, sx, sy, sy);
            while let Some((cx, cy)) = stack.pop() {
                if cx < x0 { x0 = cx; }
                if cx > x1 { x1 = cx; }
                if cy < y0 { y0 = cy; }
                if cy > y1 { y1 = cy; }
                let ny0 = cy.saturating_sub(1);
                let ny1 = (cy + 1).min(h - 1);
                let nx0 = cx.saturating_sub(1);
                let nx1 = (cx + 1).min(w - 1);
                for ny in ny0..=ny1 {
                    let row = ny * w;
                    for nx in nx0..=nx1 {
                        let idx = row + nx;
                        if merged[idx] != 0 && visited[idx] == 0 {
                            visited[idx] = 1;
                            stack.push((nx, ny));
                        }
                    }
                }
            }
            let bw = x1 - x0 + 1;
            let bh = y1 - y0 + 1;
            let bhf = bh as f32;
            let bwf = bw as f32;
            if bh >= 7
                && bhf <= 0.095 * h as f32
                && bwf >= 2.3 * bhf
                && bwf <= 25.0 * bhf
                && bwf >= w as f32 * 0.042
            {
                let mut nz = 0usize;
                for y in y0..=y1 {
                    let row = y * w;
                    for x in x0..=x1 {
                        if ink.data[row + x] != 0 {
                            nz += 1;
                        }
                    }
                }
                let density = nz as f32 / (bw * bh) as f32;
                if density > 0.08 && density < 0.67 {
                    boxes.push((x0, y0, bw, bh));
                }
            }
        }
    }
    boxes.sort_by(|a, b| {
        let sa = (a.2 as f32 / a.3 as f32).min(10.0) * (a.3 as f32).sqrt();
        let sb = (b.2 as f32 / b.3 as f32).min(10.0) * (b.3 as f32).sqrt();
        sb.total_cmp(&sa)
    });
    boxes
}

/// Clockwise rotation correction (0, 90, 180, 270) or None when ambiguous/sparse.
/// Exact port of `app/ocr/field_reader.py::page_turn`.
pub fn page_turn(cls_session: &OrtSession, rgb: &RgbImage) -> Result<Option<i32>, String> {
    let mut gray = rgb.to_gray();
    let max_side = gray.width.max(gray.height);
    if max_side > 1050 {
        let scale = 1050.0 / max_side as f32;
        let nw = ((gray.width as f32 * scale).round() as usize).max(1);
        let nh = ((gray.height as f32 * scale).round() as usize).max(1);
        gray = resize_gray_area(&gray, nw, nh);
    }

    let thresh = otsu_threshold(&gray.data);
    let mut ink_data: Vec<u8> = gray
        .data
        .iter()
        .map(|&v| if v <= thresh { 255 } else { 0 })
        .collect();
    let w = gray.width;
    let h = gray.height;
    let length = ((w.max(h) as f32 * 0.045) as usize).max(28);

    // Remove long horizontal and vertical table rules
    for (kw, kh) in [(length, 1), (1, length)] {
        let bars = open_rect(&ink_data, w, h, kw, kh);
        let thick_bars = dilate_rect(&bars, w, h, 3, 3);
        for (px, &b) in ink_data.iter_mut().zip(thick_bars.iter()) {
            *px = px.saturating_sub(b);
        }
    }

    let ink = GrayImage {
        width: w,
        height: h,
        data: ink_data,
    };
    let ink_t = ink.transpose();
    let axes = [text_bands(&ink), text_bands(&ink_t)];
    let scores: [f32; 2] = [
        axes[0]
            .iter()
            .take(12)
            .map(|&(_, _, bw, bh)| (bw as f32 / bh as f32).min(10.0))
            .sum(),
        axes[1]
            .iter()
            .take(12)
            .map(|&(_, _, bw, bh)| (bw as f32 / bh as f32).min(10.0))
            .sum(),
    ];
    let hi = scores[0].max(scores[1]);
    let lo = scores[0].min(scores[1]);
    if hi < 9.0 || hi < 1.7 * lo {
        return Ok(None);
    }
    let vertical = scores[1] > scores[0];
    if vertical {
        gray = gray.rotate_90_cw();
    }
    let chosen = &axes[vertical as usize];
    let mut crops = Vec::new();
    for &(mut x, y, bw, bh) in chosen.iter().take(7) {
        if vertical {
            if gray.width < x + bw {
                continue;
            }
            x = gray.width - x - bw;
        }
        let pad = ((bh as f32 * 0.13) as usize).max(1);
        let y0 = y.saturating_sub(pad);
        let y1 = (y + bh + pad).min(gray.height);
        let x1 = (x + bw).min(gray.width);
        if x1 <= x || y1 <= y0 {
            continue;
        }
        let cw = x1 - x;
        let ch = y1 - y0;
        let mut rgb_crop = Vec::with_capacity(cw * ch * 3);
        for yy in y0..y1 {
            let row = yy * gray.width;
            for xx in x..x1 {
                let g = gray.data[row + xx];
                rgb_crop.push(g);
                rgb_crop.push(g);
                rgb_crop.push(g);
            }
        }
        crops.push(RgbImage {
            width: cw,
            height: ch,
            data: rgb_crop,
        });
    }
    if crops.is_empty() {
        return Ok(None);
    }
    let cls_res = classify_crops(cls_session, &crops)?;
    let mut votes = Vec::new();
    for (label, score) in cls_res {
        if (label == "0" || label == "180") && score >= 0.90 {
            votes.push(if label == "180" { 180i32 } else { 0i32 });
        }
    }
    if votes.len() < 3 || (votes.len() as f32) < (crops.len() as f32) * 0.6 {
        return Ok(None);
    }
    let c180 = votes.iter().filter(|&&v| v == 180).count();
    let c0 = votes.len() - c180;
    let winner = if c180 > c0 { 180 } else { 0 };
    let win_cnt = if winner == 180 { c180 } else { c0 };
    if (win_cnt as f32) < (votes.len() as f32) * 0.8 {
        return Ok(None);
    }
    Ok(Some((if vertical { 90 } else { 0 }) + winner))
}

pub(crate) fn runs(active: &[bool], gap: usize) -> Vec<(usize, usize)> {
    let mut out = Vec::new();
    let mut i = 0;
    while i < active.len() {
        if !active[i] {
            i += 1;
            continue;
        }
        let start = i;
        let mut last = i;
        i += 1;
        while i < active.len() {
            if active[i] {
                last = i;
                i += 1;
            } else if i - last <= gap {
                i += 1;
            } else {
                break;
            }
        }
        out.push((start, last + 1));
    }
    out
}

fn sub_gray(img: &GrayImage, x: usize, y: usize, right: usize, bottom: usize) -> GrayImage {
    let right = right.min(img.width);
    let bottom = bottom.min(img.height);
    let x = x.min(right);
    let y = y.min(bottom);
    let w = right - x;
    let h = bottom - y;
    let mut data = vec![0u8; w * h];
    for yy in 0..h {
        let src = (y + yy) * img.width + x;
        let dst = yy * w;
        data[dst..dst + w].copy_from_slice(&img.data[src..src + w]);
    }
    GrayImage {
        width: w,
        height: h,
        data,
    }
}

/// Detect horizontal (`axis == 1`) or vertical (`axis == 0`) table rulings.
fn rules(area: &GrayImage, axis: usize) -> Vec<(usize, usize)> {
    let w = area.width;
    let h = area.height;
    if w == 0 || h == 0 {
        return Vec::new();
    }
    let length = if axis == 1 { w } else { h };
    let k = (length / 9).clamp(18, 90);
    let (thick, opened) = if axis == 1 {
        let t = dilate_v(&area.data, w, h, 3);
        let o = open_rect(&t, w, h, k, 1);
        (t, o)
    } else {
        let t = dilate_h(&area.data, w, h, 3);
        let o = open_rect(&t, w, h, 1, k);
        (t, o)
    };
    let _ = thick;

    let counts: Vec<usize> = if axis == 1 {
        (0..h)
            .map(|y| {
                let row = &opened[y * w..(y + 1) * w];
                row.iter().filter(|&&v| v != 0).count()
            })
            .collect()
    } else {
        (0..w)
            .map(|x| (0..h).filter(|&y| opened[y * w + x] != 0).count())
            .collect()
    };

    let thresh = ((length as f32 * 0.04) as usize).max(5);
    let active: Vec<bool> = counts.iter().map(|&c| c > thresh).collect();
    runs(&active, 3)
        .into_iter()
        .filter(|&(a, b)| {
            let sum: usize = counts[a..b].iter().sum();
            sum as f32 > length as f32 * 0.58 && (b - a) as f32 <= length as f32 * 0.055
        })
        .collect()
}

fn compact_anchor(text: &str) -> String {
    let mut s = String::new();
    for ch in text.chars() {
        let mapped = match ch {
            '：' => ':',
            '（' => '(',
            '）' => ')',
            '\u{3000}' => ' ',
            '\u{FF01}'..='\u{FF5E}' => char::from_u32(ch as u32 - 0xFEE0).unwrap_or(ch),
            _ => ch,
        };
        if !mapped.is_whitespace() {
            s.push(mapped);
        }
    }
    s.trim_matches(':').to_string()
}

fn ink_bounds(ink: &GrayImage, x: usize, y: usize, right: usize, bottom: usize) -> Option<(usize, usize, usize, usize)> {
    let right = right.min(ink.width);
    let bottom = bottom.min(ink.height);
    if right <= x || bottom <= y {
        return None;
    }
    let mut min_x = right;
    let mut max_x = x;
    let mut min_y = bottom;
    let mut max_y = y;
    let mut found = false;
    for yy in y..bottom {
        let row = yy * ink.width;
        for xx in x..right {
            if ink.data[row + xx] != 0 {
                found = true;
                if xx < min_x { min_x = xx; }
                if xx > max_x { max_x = xx; }
                if yy < min_y { min_y = yy; }
                if yy > max_y { max_y = yy; }
            }
        }
    }
    if !found {
        return None;
    }
    let bw = max_x - min_x + 1;
    let bh = max_y - min_y + 1;
    if bw < 4 || bh < 6 {
        return None;
    }
    Some((min_x, min_y, min_x + bw, min_y + bh))
}

fn count_nonzero(ink: &GrayImage, x: usize, y: usize, right: usize, bottom: usize) -> usize {
    let right = right.min(ink.width);
    let bottom = bottom.min(ink.height);
    if right <= x || bottom <= y {
        return 0;
    }
    let mut cnt = 0usize;
    for yy in y..bottom {
        let row = yy * ink.width;
        for xx in x..right {
            if ink.data[row + xx] != 0 {
                cnt += 1;
            }
        }
    }
    cnt
}

fn rows_boxes(ink: &GrayImage, rect: (usize, usize, usize, usize), title: bool) -> Vec<(usize, usize, usize, usize)> {
    let (x, y, right, bottom) = rect;
    let mut area = sub_gray(ink, x, y, right, bottom);
    let h_rules = rules(&area, 1);
    if let Some(&(first_rule, _)) = h_rules.first() {
        area = sub_gray(ink, x, y, right, y + first_rule);
    }
    let width = ink.width;
    let mut boxes = Vec::new();
    let row_active: Vec<bool> = (0..area.height)
        .map(|yy| {
            let row = &area.data[yy * area.width..(yy + 1) * area.width];
            row.iter().filter(|&&v| v != 0).count() > 1
        })
        .collect();

    for (top, end) in runs(&row_active, (width / 240).max(3)) {
        let height = end - top;
        if !((height as f32) > width as f32 * 0.006 && (height as f32) < width as f32 * 0.07) {
            continue;
        }
        let col_active: Vec<bool> = (0..area.width)
            .map(|xx| (top..end).any(|yy| area.data[yy * area.width + xx] != 0))
            .collect();
        let col_gap = (height as f32 * if title { 1.25 } else { 1.55 }) as usize;
        for (start, stop) in runs(&col_active, col_gap) {
            if (stop - start) as f32 > 1.5 * height as f32 {
                if let Some(b) = ink_bounds(ink, x + start, y + top, x + stop, y + end) {
                    if b.0 > x && b.2 < right && b.1 > y {
                        boxes.push(b);
                    }
                }
            }
        }
    }
    boxes
}

fn grid_columns(
    ink: &GrayImage,
    rect: (usize, usize, usize, usize),
) -> HashMap<(usize, usize, usize, usize), Vec<(usize, usize, usize, usize)>> {
    let (x, y, right, bottom) = rect;
    let width = ink.width;
    let ext_right = (right + (width as f32 * 0.055) as usize).min(width);
    let area = sub_gray(ink, x, y, ext_right, bottom);
    let horizontal = rules(&area, 1);
    if horizontal.len() < 3 {
        return HashMap::new();
    }
    let table_body = sub_gray(
        &area,
        0,
        horizontal[0].0,
        area.width,
        horizontal[horizontal.len() - 1].1,
    );
    let vertical = rules(&table_body, 0);
    let mut columns = HashMap::new();
    for win in vertical.windows(2) {
        let left = win[0].1;
        let end = win[1].0;
        if (end as isize - left as isize) < (width as f32 * 0.04) as isize
            || (x as f32 + (end + left) as f32 * 0.5) > right as f32
        {
            continue;
        }
        let cells: Vec<(usize, usize, usize, usize)> = horizontal
            .windows(2)
            .map(|hw| (x + left + 1, y + hw[0].1 + 1, x + end.saturating_sub(1), y + hw[1].0.saturating_sub(1)))
            .collect();
        if cells.len() < 2 {
            continue;
        }
        let Some(header) = ink_bounds(ink, cells[0].0, cells[0].1, cells[0].2, cells[0].3) else {
            continue;
        };
        let last = y + horizontal[horizontal.len() - 1].1;
        let last_cell = cells[cells.len() - 1];
        let tail_bot = bottom.min(last + last_cell.3.saturating_sub(last_cell.1));
        let tail_nz = count_nonzero(ink, x + left + 2, last, x + end.saturating_sub(2), tail_bot);
        if (tail_nz as f32) < width as f32 * 0.04
            || ink_bounds(ink, last_cell.0, last_cell.1, last_cell.2, last_cell.3).is_none()
        {
            columns.insert(header, cells[1..].to_vec());
        }
    }
    columns
}

fn column_cells(
    ink: &GrayImage,
    cells: &[(usize, usize, usize, usize)],
    limit: usize,
) -> Vec<(usize, usize, usize, usize)> {
    if cells.is_empty() {
        return Vec::new();
    }
    let mut heights: Vec<usize> = cells.iter().map(|c| c.3.saturating_sub(c.1)).collect();
    heights.sort();
    let normal = heights[heights.len() / 2] as f32;
    let mut found = Vec::new();
    let mut empty = false;

    for &(x, y, right, bottom) in cells {
        let ch = bottom.saturating_sub(y) as f32;
        if ch < 0.55 * normal || ch > 1.5 * normal {
            return Vec::new();
        }
        let Some(b) = ink_bounds(ink, x, y, right, bottom) else {
            if count_nonzero(ink, x, y, right, bottom) > 8 {
                return Vec::new();
            }
            empty = true;
            continue;
        };
        let (a, bb, c, d) = b;
        let bh = d - bb;
        let bw = c - a;
        let margin = (a - x).min(bb - y).min(right - c).min(bottom - d);
        if empty
            || margin < 1
            || (bh as f32) > 0.85 * ch
            || (bw as f32) < 0.6 * (bh as f32)
        {
            return Vec::new();
        }
        let line_active: Vec<bool> = (bb..d)
            .map(|yy| (a..c).any(|xx| ink.data[yy * ink.width + xx] != 0))
            .collect();
        if runs(&line_active, (bh / 5).max(3)).len() != 1 {
            return Vec::new();
        }
        found.push(b);
        if found.len() == limit {
            break;
        }
    }
    found
}

pub(crate) fn recognize_field_boxes(
    rec_session: &OrtSession,
    chars: &[String],
    gray: &GrayImage,
    boxes: &[(usize, usize, usize, usize)],
    pad_ratio: f32,
) -> Result<Vec<((usize, usize, usize, usize), String, f32)>, String> {
    if boxes.is_empty() || boxes.len() > 24 {
        return Ok(Vec::new());
    }
    let mut crops = Vec::with_capacity(boxes.len());
    for &(x, y, right, bottom) in boxes {
        let h = bottom.saturating_sub(y);
        let w = right.saturating_sub(x);
        if h < 6 || w > 35 * h {
            return Ok(Vec::new());
        }
        let pad = ((h as f32 * pad_ratio).round() as usize).max(2);
        let cw = w + 2 * pad;
        let ch = h + 2 * pad;
        let mut data = vec![255u8; cw * ch * 3];
        for yy in 0..h {
            let srow = (y + yy) * gray.width + x;
            let drow = (yy + pad) * cw + pad;
            for xx in 0..w {
                let g = gray.data[srow + xx];
                let di = (drow + xx) * 3;
                data[di] = g;
                data[di + 1] = g;
                data[di + 2] = g;
            }
        }
        crops.push(RgbImage {
            width: cw,
            height: ch,
            data,
        });
    }
    let recs = recognize_crops(rec_session, chars, &crops, false)?;
    if recs.len() != boxes.len() {
        return Ok(Vec::new());
    }
    Ok(boxes
        .iter()
        .copied()
        .zip(recs.into_iter())
        .map(|(b, r)| (b, r.text, r.score))
        .collect())
}

/// Exact port of `app/ocr/field_reader.py::read_fields`.
pub fn read_fields(
    rec_session: &OrtSession,
    chars: &[String],
    rgb: &RgbImage,
    page_index: i64,
    request: &[FieldSpec],
) -> Result<Vec<OutputLine>, String> {
    let gray = rgb.to_gray();
    let w = gray.width;
    let h = gray.height;
    if request.len() > 12 || !(600..=4800).contains(&w) {
        return Ok(Vec::new());
    }
    let ink = GrayImage {
        width: w,
        height: h,
        data: gray
            .data
            .iter()
            .map(|&v| if v < 210 { 255 } else { 0 })
            .collect(),
    };

    let results = if request.is_empty() {
        let boxes = rows_boxes(&ink, (0, 0, w, (h as f32 * 0.16) as usize), true);
        if boxes.is_empty() {
            return Ok(Vec::new());
        }
        let tallest = boxes.iter().map(|b| b.3 - b.1).max().unwrap_or(0) as f32;
        let titles: Vec<_> = boxes
            .into_iter()
            .filter(|b| (b.3 - b.1) as f32 > tallest * 0.78)
            .collect();
        if titles.len() != 1 {
            return Ok(Vec::new());
        }
        let cx = (titles[0].0 + titles[0].2) as f32 / (2.0 * w as f32);
        if !(0.25..0.75).contains(&cx) {
            return Ok(Vec::new());
        }
        recognize_field_boxes(rec_session, chars, &gray, &titles, 0.22)?
    } else {
        let mut candidates = Vec::with_capacity(request.len());
        let mut all_boxes = Vec::new();
        for FieldSpec(rect, limit, anchors) in request {
            let ax0 = (((rect[0] - 0.012) * w as f32).round() as isize).clamp(0, w as isize) as usize;
            let ay0 = (((rect[1] - 0.010) * h as f32).round() as isize).clamp(0, h as isize) as usize;
            let ax1 = (((rect[2] + 0.012) * w as f32).round() as isize).clamp(0, w as isize) as usize;
            let ay1 = (((rect[3] + 0.010) * h as f32).round() as isize).clamp(0, h as isize) as usize;
            let columns = if *limit > 1 {
                grid_columns(&ink, (ax0, ay0, ax1, ay1))
            } else {
                HashMap::new()
            };
            let boxes: Vec<_> = if *limit > 1 {
                columns.keys().copied().collect()
            } else {
                rows_boxes(&ink, (ax0, ay0, ax1, ay1), false)
            };
            if boxes.is_empty() {
                return Ok(Vec::new());
            }
            all_boxes.extend(boxes.iter().copied());
            let clean_anchors: HashSet<String> = anchors
                .iter()
                .map(|a| compact_anchor(a))
                .filter(|a| !a.is_empty())
                .collect();
            candidates.push((boxes, columns, *limit, clean_anchors));
        }

        let reads = recognize_field_boxes(rec_session, chars, &gray, &all_boxes, 0.22)?;
        let mut values = Vec::new();
        let mut products = Vec::new();
        for (boxes, columns, limit, anchors) in candidates {
            let box_set: HashSet<_> = boxes.into_iter().collect();
            let mut matches = Vec::new();
            for &(b, ref text, score) in &reads {
                if !box_set.contains(&b) {
                    continue;
                }
                let clean = compact_anchor(text);
                let ok = if !columns.is_empty() {
                    anchors.contains(&clean)
                } else {
                    anchors.iter().any(|a| clean.starts_with(a.as_str()))
                };
                if ok {
                    matches.push((b, text.clone(), score));
                }
            }
            if matches.len() != 1 {
                return Ok(Vec::new());
            }
            let matched = matches.remove(0);
            if !columns.is_empty() {
                let cells = column_cells(&ink, &columns[&matched.0], limit);
                if cells.is_empty() {
                    return Ok(Vec::new());
                }
                products.extend(cells);
            }
            values.push(matched);
        }
        if !products.is_empty() {
            let items = recognize_field_boxes(rec_session, chars, &gray, &products, 0.22)?;
            if items.len() != products.len() {
                return Ok(Vec::new());
            }
            let uniq: HashSet<String> = items.iter().map(|(_, t, _)| compact_anchor(t)).collect();
            if uniq.len() != items.len() {
                return Ok(Vec::new());
            }
            values.extend(items);
        }
        let val_boxes: Vec<_> = values.iter().map(|v| v.0).collect();
        let check = recognize_field_boxes(rec_session, chars, &gray, &val_boxes, 0.31)?;
        if check.len() != values.len() {
            return Ok(Vec::new());
        }
        let mut verified = Vec::with_capacity(values.len());
        for ((b, text, score), (_, other, conf)) in values.into_iter().zip(check.into_iter()) {
            if text != other || score.min(conf) < 0.90 || score.max(conf) < 0.97 {
                return Ok(Vec::new());
            }
            verified.push((b, text, score.min(conf)));
        }
        verified
    };

    Ok(results
        .into_iter()
        .map(|((x, y, r, b), text, score)| {
            let (xf, yf, rf, bf) = (x as f32, y as f32, r as f32, b as f32);
            OutputLine {
                text,
                bbox: [xf, yf, rf, bf],
                polygon: [xf, yf, rf, yf, rf, bf, xf, bf],
                confidence: score,
                page_index,
                word_box: false,
            }
        })
        .collect())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn runs_matches_exact_gap_boundary_of_python_reference() {
        // gap = 0: any single false pixel splits
        assert_eq!(runs(&[true, true, false, true], 0), vec![(0, 2), (3, 4)]);
        // gap = 1: 1 false pixel merges (diff = 2 <= gap + 1), 2 false pixels split (diff = 3 > gap + 1)
        assert_eq!(runs(&[true, false, true], 1), vec![(0, 3)]);
        assert_eq!(runs(&[true, false, false, true], 1), vec![(0, 1), (3, 4)]);
        // gap = 3: 3 false pixels merge (diff = 4), 4 false pixels split (diff = 5)
        assert_eq!(runs(&[true, false, false, false, true], 3), vec![(0, 5)]);
        assert_eq!(runs(&[true, false, false, false, false, true], 3), vec![(0, 1), (5, 6)]);
        // Leading/trailing false pixels are excluded
        assert_eq!(runs(&[false, false, true, true, false, false], 2), vec![(2, 4)]);
        assert_eq!(runs(&[false, false, false], 1), Vec::<(usize, usize)>::new());
    }
}
