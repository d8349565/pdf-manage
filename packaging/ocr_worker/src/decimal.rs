//! Recheck tiny, isolated numeric fields missed or clipped by whole-page detection.
use crate::det::DetectedBox;
use crate::field_reader::{recognize_field_boxes, runs};
use crate::image_ops::{GrayImage, PreprocessedPage};
use crate::ort_api::OrtSession;
use crate::rec::RecDecoded;

type Bounds = (usize, usize, usize, usize);
pub(crate) type Candidate = (Bounds, usize, usize);

// Require a compact baseline mark and individually separated, digit-height strokes.
// Do not turn isolated noise, a dash or a blank space into punctuation.
pub(crate) fn candidates(gray: &GrayImage) -> Vec<Candidate> {
    let (w, h) = (gray.width, gray.height);
    if w < 8 || h < 8 || w.max(h) > 24000 {
        return Vec::new();
    }
    let mut found = Vec::new();
    let solid = |x: usize, y: usize| {
        let i = y * w + x;
        gray.data[i] < 180
            && gray.data[i + 1] < 180
            && gray.data[i + w] < 180
            && gray.data[i + w + 1] < 180
    };
    let active: Vec<bool> = (0..h - 1)
        .map(|y| (0..w - 1).filter(|&x| solid(x, y)).take(4).count() == 4)
        .collect();
    for (top, end) in runs(&active, 2) {
        if !(7..=64).contains(&(end - top)) {
            continue;
        }
        let cols: Vec<bool> = (0..w - 1)
            .map(|x| (top..end).any(|y| solid(x, y)))
            .collect();
        for (left, right) in runs(&cols, (end - top + 1) * 3 / 4) {
            if !(10..=280).contains(&(right - left)) {
                continue;
            }
            let strokes = runs(&cols[left..right], 1);
            if !(3..=12).contains(&strokes.len()) {
                continue;
            }
            let mut bands = Vec::new();
            for &(a, b) in &strokes {
                let mut range = (end, top);
                for y in top..end {
                    if (left + a..left + b).any(|x| solid(x, y)) {
                        range.0 = range.0.min(y);
                        range.1 = y + 2;
                    }
                }
                bands.push(range);
            }
            let y0 = bands.iter().map(|b| b.0).min().unwrap();
            let y1 = bands.iter().map(|b| b.1).max().unwrap();
            let height = y1 - y0;
            if !(10..=32).contains(&height) {
                continue;
            }
            let Some(dot) = bands.iter().position(|&(a, b)| (b - a) * 3 <= height) else {
                continue;
            };
            let (a, b) = strokes[dot];
            let dot_height = bands[dot].1 - bands[dot].0;
            if dot + 1 == bands.len()
                || (b - a + 1) * 3 > height
                || y1 - bands[dot].1 > height / 5
                || (b - a + 1) > 2 * dot_height
                || dot_height > 2 * (b - a + 1)
                || strokes[dot + 1].0 - b > height * 3 / 4
                || (dot > 0 && a - strokes[dot - 1].1 > height * 3 / 4)
                || bands
                    .iter()
                    .enumerate()
                    .any(|(i, &(a, b))| i != dot && (b - a) * 3 < height * 2)
            {
                continue;
            }
            found.push(((left, y0, right + 1, y1), dot, strokes.len()));
            if found.len() == 16 {
                return found;
            }
        }
    }
    found
}

pub(crate) fn recover(
    session: &OrtSession,
    chars: &[String],
    page: &PreprocessedPage,
    boxes: &mut Vec<DetectedBox>,
    readings: &mut Vec<RecDecoded>,
    dirs: &mut Vec<&'static str>,
) -> Result<(), String> {
    let mut pending = Vec::new();
    for &(bounds, dot, count) in &page.decimal_candidates {
        let (x, y, r, b) = bounds;
        let mut overlap = boxes.iter().enumerate().filter(|(_, det)| {
            let q = det.quad;
            q[0][0].min(q[3][0]) < r as f32
                && q[1][0].max(q[2][0]) > x as f32
                && q[0][1].min(q[1][1]) < b as f32
                && q[2][1].max(q[3][1]) > y as f32
        });
        let index = overlap.next().map(|(i, _)| i);
        if let Some(i) = index {
            let old = &readings[i];
            if overlap.next().is_some()
                || old.numeric_conflict
                || dirs[i] != "0"
                || !old.text.bytes().all(|c| c.is_ascii_digit())
                || old.text.len() + 1 != count
            {
                continue;
            }
        }
        pending.push((bounds, dot, count, index));
    }
    if pending.is_empty() {
        return Ok(());
    }
    // Replace existing fields before inserting new ones, while indices are stable.
    pending.sort_by_key(|p| p.3.is_none());
    let gray = page.working.to_gray();
    let regions: Vec<_> = pending.iter().map(|p| p.0).collect();
    let first = recognize_field_boxes(session, chars, &gray, &regions, 0.12)?;
    let second = recognize_field_boxes(session, chars, &gray, &regions, 0.24)?;
    for (((bounds, dot, count, index), (_, value, score)), (_, check, other)) in
        pending.into_iter().zip(first).zip(second)
    {
        if value != check
            || score.min(other) < 0.90
            || value.len() != count
            || value.as_bytes()[dot] != b'.'
            || !value
                .bytes()
                .enumerate()
                .all(|(i, c)| i == dot || c.is_ascii_digit())
        {
            continue;
        }
        let (x, y, r, b) = bounds;
        let quad = [
            [x as f32, y as f32],
            [r as f32, y as f32],
            [r as f32, b as f32],
            [x as f32, b as f32],
        ];
        let det = DetectedBox {
            quad,
            orig_quad: quad.map(|[x, y]| page.deskew.inverse_point(x, y)),
        };
        let reading = RecDecoded {
            text: value,
            score: score.min(other),
            char_spans: Vec::new(),
            numeric_conflict: false,
        };
        if let Some(i) = index {
            if readings[i].text == reading.text.replace('.', "") {
                readings[i] = reading;
                boxes[i] = det;
            }
        } else {
            let pos = boxes
                .iter()
                .position(|d| {
                    d.quad[0][1] > b as f32 || (d.quad[3][1] > y as f32 && d.quad[0][0] > r as f32)
                })
                .unwrap_or(boxes.len());
            boxes.insert(pos, det);
            readings.insert(pos, reading);
            dirs.insert(pos, "0");
        }
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn only_compact_baseline_marks_between_or_before_digits_qualify() {
        let mut gray = GrayImage {
            width: 80,
            height: 48,
            data: vec![255; 80 * 48],
        };
        for x in [30, 44] {
            for y in 10..28 {
                gray.data[y * 80 + x..y * 80 + x + 6].fill(0);
            }
        }
        assert!(candidates(&gray).is_empty());
        for (x, y, width, expected) in [
            (23, 25, 3, Some(0)),
            (38, 25, 3, Some(1)),
            (23, 13, 3, None),
            (38, 25, 1, None),
            (52, 25, 3, None),
            (5, 25, 3, None),
        ] {
            let mut test = gray.clone();
            for row in y..y + 3 {
                test.data[row * 80 + x..row * 80 + x + width].fill(0);
            }
            assert_eq!(candidates(&test).first().map(|c| c.1), expected);
        }
    }
}
