//! PP-OCRv4 orientation classifier, PP-OCRv6 CTC text recognizer with sorted dynamic-width
//! batching, exact CTC word/character box projection, direction consensus, currency refinement,
//! and batched high-res re-recognition of uncertain small text and numbers.

use serde::Serialize;

use crate::det::DetectedBox;
use crate::image_ops::{
    resize_rgb, resize_rgb_bicubic, unsharp_mask_rgb, warp_perspective_crop, PreprocessedPage,
    RgbImage,
};
use crate::ort_api::OrtSession;

pub const CLS_THRESH: f32 = 0.9;
pub const TEXT_SCORE_THRESH: f32 = 0.5;
const CLS_BATCH: usize = 16;
const REC_BATCH: usize = 8;
const REC_HEIGHT: usize = 48;
const MAX_REREAD_CANDIDATES: usize = 16;
// PDF comparison requires 0.97 for every character of a changed amount.
const DIGIT_CONFIRMATION: f32 = 0.97;

#[derive(Clone, Debug, Serialize)]
pub struct OutputLine {
    pub text: String,
    pub bbox: [f32; 4],
    pub polygon: [f32; 8],
    pub confidence: f32,
    pub page_index: i64,
    #[serde(skip_serializing_if = "is_false")]
    pub word_box: bool,
}

fn is_false(v: &bool) -> bool {
    !*v
}

#[derive(Clone, Debug)]
pub struct RecDecoded {
    pub text: String,
    pub score: f32,
    // A conflicting amount is different from a weak reading that direction consensus can fix.
    pub(crate) numeric_conflict: bool,
    /// Per-character CTC spans: (char_str, char_score, frac_start, frac_end) in [0, 1].
    pub char_spans: Vec<(String, f32, f32, f32)>,
}

impl RecDecoded {
    fn has_weak_digit(&self) -> bool {
        self.score >= DIGIT_CONFIRMATION && self.char_spans.iter().any(|(ch, score, _, _)| {
            *score < DIGIT_CONFIRMATION && ch.bytes().any(|b| b.is_ascii_digit())
        })
    }

    fn flag_numeric_conflict(&mut self) {
        self.numeric_conflict = true;
        self.score = self.score.min(0.64);
    }
}

/// Run batched 0/180 orientation classification on a slice of RGB crops.
/// Returns `Vec<(label, score)>` where label is `"0"` or `"180"`.
pub fn classify_crops(session: &OrtSession, crops: &[RgbImage]) -> Result<Vec<(&'static str, f32)>, String> {
    if crops.is_empty() {
        return Ok(Vec::new());
    }
    let mut results = Vec::with_capacity(crops.len());
    const H: usize = 48;
    const W: usize = 192;
    const PLANE: usize = H * W;

    for chunk in crops.chunks(CLS_BATCH) {
        let bs = chunk.len();
        let mut input = vec![0.0f32; bs * 3 * PLANE];
        for (bi, crop) in chunk.iter().enumerate() {
            let ratio = crop.width as f32 / crop.height.max(1) as f32;
            let rw = ((H as f32 * ratio).ceil() as usize).clamp(1, W);
            let resized = resize_rgb(crop, rw, H);
            let base = bi * 3 * PLANE;
            for y in 0..H {
                let srow = y * rw * 3;
                let drow = y * W;
                for x in 0..rw {
                    let si = srow + x * 3;
                    let di = drow + x;
                    // BGR, (v/255 - 0.5) / 0.5
                    input[base + di] = resized.data[si + 2] as f32 / 127.5 - 1.0;
                    input[base + PLANE + di] = resized.data[si + 1] as f32 / 127.5 - 1.0;
                    input[base + 2 * PLANE + di] = resized.data[si] as f32 / 127.5 - 1.0;
                }
            }
        }
        let (out, dims) = session.run_f32(&input, &[bs as i64, 3, H as i64, W as i64])?;
        if dims.len() != 2 || dims[1] < 2 {
            return Err("Unexpected Cls output shape".into());
        }
        let stride = dims[1] as usize;
        for bi in 0..bs {
            let p0 = out[bi * stride];
            let p1 = out[bi * stride + 1];
            if p1 > p0 {
                results.push(("180", p1));
            } else {
                results.push(("0", p0));
            }
        }
    }
    Ok(results)
}

/// Unified rule for whether a crop is actually rotated 180 degrees from raw classifier output.
#[inline]
fn applied_direction(label: &'static str, score: f32) -> &'static str {
    if label == "180" && score > CLS_THRESH {
        "180"
    } else {
        "0"
    }
}

/// Stabilize short symmetric crops using page consensus from wide crops (w/h >= 4).
/// Direct port of `app/ocr/worker.py::stabilize_short_directions`.
fn stabilize_short_directions(
    orig_crops: &[RgbImage],
    rotated_crops: &mut [RgbImage],
    cls_res: &mut [(&'static str, f32)],
    actual_dirs: &mut [&'static str],
) {
    let mut votes_0 = 0usize;
    let mut votes_180 = 0usize;
    for (crop, &(label, score)) in orig_crops.iter().zip(cls_res.iter()) {
        if (crop.width as f32) / (crop.height.max(1) as f32) >= 4.0 && score >= CLS_THRESH {
            if label == "0" {
                votes_0 += 1;
            } else {
                votes_180 += 1;
            }
        }
    }
    let total = votes_0 + votes_180;
    if total < 3 {
        return;
    }
    let (direction, count) = if votes_0 >= votes_180 {
        ("0", votes_0)
    } else {
        ("180", votes_180)
    };
    if (count as f32) / (total as f32) < 0.8 {
        return;
    }
    for i in 0..orig_crops.len() {
        let ratio = (orig_crops[i].width as f32) / (orig_crops[i].height.max(1) as f32);
        if ratio < 4.0 && actual_dirs[i] != direction {
            rotated_crops[i] = if direction == "0" {
                orig_crops[i].clone()
            } else {
                orig_crops[i].rotate_180()
            };
            actual_dirs[i] = direction;
            cls_res[i].0 = direction;
        }
    }
}

/// Run sorted dynamic-width batched PP-OCRv6 recognition on RGB crops.
pub fn recognize_crops(
    session: &OrtSession,
    chars: &[String],
    crops: &[RgbImage],
    bicubic_upscale: bool,
) -> Result<Vec<RecDecoded>, String> {
    if crops.is_empty() {
        return Ok(Vec::new());
    }
    let mut order: Vec<usize> = (0..crops.len()).collect();
    order.sort_by(|&a, &b| {
        let ra = crops[a].width as f32 / crops[a].height.max(1) as f32;
        let rb = crops[b].width as f32 / crops[b].height.max(1) as f32;
        ra.total_cmp(&rb)
    });

    let mut outputs: Vec<Option<RecDecoded>> = vec![None; crops.len()];

    for batch_indices in order.chunks(REC_BATCH) {
        // Compute tight batch width aligned to 8px so short numbers aren't padded to 320px
        // and long table/sentence lines aren't squashed into 320px!
        let mut max_rw = 48usize;
        let mut rws = Vec::with_capacity(batch_indices.len());
        for &idx in batch_indices {
            let c = &crops[idx];
            let ratio = c.width as f32 / c.height.max(1) as f32;
            let rw = ((REC_HEIGHT as f32 * ratio).ceil() as usize).clamp(8, 1600);
            rws.push(rw);
            if rw > max_rw {
                max_rw = rw;
            }
        }
        let batch_w = ((max_rw + 7) / 8 * 8).clamp(48, 1600);
        let plane = REC_HEIGHT * batch_w;
        let bs = batch_indices.len();
        let mut input = vec![0.0f32; bs * 3 * plane];

        for (bi, (&idx, &rw)) in batch_indices.iter().zip(rws.iter()).enumerate() {
            let crop = &crops[idx];
            let rw_clamped = rw.min(batch_w);
            let resized = if bicubic_upscale && crop.height < REC_HEIGHT {
                resize_rgb_bicubic(crop, rw_clamped, REC_HEIGHT)
            } else {
                resize_rgb(crop, rw_clamped, REC_HEIGHT)
            };
            let base = bi * 3 * plane;
            for y in 0..REC_HEIGHT {
                let srow = y * rw_clamped * 3;
                let drow = y * batch_w;
                for x in 0..rw_clamped {
                    let si = srow + x * 3;
                    let di = drow + x;
                    input[base + di] = resized.data[si + 2] as f32 / 127.5 - 1.0;
                    input[base + plane + di] = resized.data[si + 1] as f32 / 127.5 - 1.0;
                    input[base + 2 * plane + di] = resized.data[si] as f32 / 127.5 - 1.0;
                }
            }
        }

        let (logits, dims) =
            session.run_f32(&input, &[bs as i64, 3, REC_HEIGHT as i64, batch_w as i64])?;
        if dims.len() != 3 {
            return Err("Unexpected Rec output shape".into());
        }
        let t_steps = dims[1] as usize;
        let num_classes = dims[2] as usize;

        for (bi, (&idx, &rw)) in batch_indices.iter().zip(rws.iter()).enumerate() {
            let valid_t = ((rw.min(batch_w) as f32 / batch_w as f32) * t_steps as f32).max(1.0);
            let slice = &logits[bi * t_steps * num_classes..(bi + 1) * t_steps * num_classes];
            outputs[idx] = Some(decode_ctc_single(slice, t_steps, num_classes, chars, valid_t));
        }
    }

    Ok(outputs
        .into_iter()
        .map(|o| {
            o.unwrap_or(RecDecoded {
                text: String::new(),
                score: 0.0,
                numeric_conflict: false,
                char_spans: Vec::new(),
            })
        })
        .collect())
}

fn char_half_reach(ch: &str, adjacent: &str) -> f32 {
    // Wide Latin letters can be four CTC steps apart inside one word.
    // Explicit spaces and wider column gutters still bound the projection.
    if ch.bytes().chain(adjacent.bytes()).all(|b| b.is_ascii_alphabetic()) {
        1.5
    } else if ch.is_ascii() {
        0.9
    } else {
        1.6
    }
}

/// Build text, mean confidence, and bounded fractional CTC spans from decoded non-blank tokens.
/// Each token is `(text, confidence, t_start, t_end)`.
/// Adjacent non-space tokens meet at midpoint ONLY within their natural character reach;
/// wide CTC blank runs between table columns remain open whitespace instead of merging columns.
fn spans_from_tokens(
    tokens: &[(String, f32, usize, usize)],
    valid_t: f32,
) -> RecDecoded {
    let mut text = String::new();
    let mut score_sum = 0.0f32;
    let mut char_spans = Vec::new();
    let valid_t = valid_t.max(1.0);

    for (i, (ch, sc, t_start, t_end)) in tokens.iter().enumerate() {
        text.push_str(ch);
        score_sum += *sc;
        if ch.trim().is_empty() {
            continue;
        }
        let ts = *t_start as f32;
        let te = *t_end as f32;
        let left_t = if i > 0 && !tokens[i - 1].0.trim().is_empty() {
            let prev_end = tokens[i - 1].3 as f32;
            let mid = (prev_end + 1.0 + ts) * 0.5;
            mid.max(ts - char_half_reach(ch, &tokens[i - 1].0)).max(0.0)
        } else {
            (ts - 0.25).max(0.0)
        };
        let right_t = if i + 1 < tokens.len() && !tokens[i + 1].0.trim().is_empty() {
            let next_start = tokens[i + 1].2 as f32;
            let mid = (te + 1.0 + next_start) * 0.5;
            mid.min(te + 1.0 + char_half_reach(ch, &tokens[i + 1].0)).min(valid_t)
        } else {
            (te + 1.25).min(valid_t)
        };
        let f0 = (left_t / valid_t).clamp(0.0, 0.999);
        let f1 = (right_t / valid_t).clamp((f0 + 0.001).min(1.0), 1.0);
        char_spans.push((ch.clone(), *sc, f0, f1));
    }

    let score = if tokens.is_empty() {
        0.0
    } else {
        score_sum / tokens.len() as f32
    };

    RecDecoded {
        text,
        score,
        numeric_conflict: false,
        char_spans,
    }
}

fn decode_ctc_single(
    logits: &[f32],
    t_steps: usize,
    num_classes: usize,
    chars: &[String],
    valid_t: f32,
) -> RecDecoded {
    let mut tokens: Vec<(String, f32, usize, usize)> = Vec::new();
    let mut prev_idx: usize = 0;

    for t in 0..t_steps {
        let row = &logits[t * num_classes..(t + 1) * num_classes];
        let mut best_i = 0usize;
        let mut best_v = row[0];
        for (i, &v) in row.iter().enumerate().skip(1) {
            if v > best_v {
                best_v = v;
                best_i = i;
            }
        }
        if best_i != 0 {
            if best_i != prev_idx {
                let ch = if best_i - 1 < chars.len() {
                    chars[best_i - 1].clone()
                } else if best_i == chars.len() + 1 {
                    " ".to_string()
                } else {
                    String::new()
                };
                if !ch.is_empty() {
                    tokens.push((ch, best_v.clamp(0.0, 1.0), t, t));
                }
            } else if let Some(last) = tokens.last_mut() {
                last.3 = t;
            }
        }
        prev_idx = best_i;
    }

    spans_from_tokens(&tokens, valid_t)
}

fn is_short_number(s: &str) -> bool {
    let trimmed = s.trim();
    let chars: Vec<char> = trimmed.chars().collect();
    if chars.is_empty() || chars.len() > 16 {
        return false;
    }
    let mut has_digit = false;
    for &c in &chars {
        if c.is_ascii_digit() {
            has_digit = true;
        } else if !matches!(
            c,
            '.' | ',' | '+' | '-' | '−' | '%' | '％' | '¥' | '￥' | '$' | '(' | ')' | '（' | '）'
        ) {
            return false;
        }
    }
    has_digit
}

fn has_han_or_latin_word(s: &str) -> bool {
    let han_count = s.chars().filter(|&c| ('\u{4e00}'..='\u{9fff}').contains(&c)).count();
    if han_count >= 2 {
        return true;
    }
    let mut run = 0usize;
    for c in s.chars() {
        if c.is_ascii_alphabetic() {
            run += 1;
            if run >= 3 {
                return true;
            }
        } else {
            run = 0;
        }
    }
    false
}

/// Core numeric direction refinement logic separated from ORT session execution for unit testing.
fn apply_numeric_direction_refinement<F>(
    crop_dims: &[(usize, usize)],
    cls_res: &mut [(&'static str, f32)],
    actual_dirs: &mut [&'static str],
    rec_res: &mut [RecDecoded],
    mut reread: F,
) -> Result<(), String>
where
    F: FnMut(&[(usize, &'static str)]) -> Result<Vec<RecDecoded>, String>,
{
    let mut votes_0 = 0usize;
    let mut votes_180 = 0usize;
    for ((rec, &(_, certainty)), &actual_dir) in
        rec_res.iter().zip(cls_res.iter()).zip(actual_dirs.iter())
    {
        if certainty >= CLS_THRESH && rec.score >= 0.9 && has_han_or_latin_word(&rec.text) {
            if actual_dir == "0" {
                votes_0 += 1;
            } else {
                votes_180 += 1;
            }
        }
    }
    let total = votes_0 + votes_180;
    let preferred = if total >= 3 {
        let (dir, cnt) = if votes_0 >= votes_180 {
            ("0", votes_0)
        } else {
            ("180", votes_180)
        };
        if (cnt as f32) / (total as f32) >= 0.8 {
            Some(dir)
        } else {
            None
        }
    } else {
        None
    };

    let mut candidates: Vec<(usize, &'static str)> = Vec::new();
    for (idx, ((&(w, h), rec), &actual)) in
        crop_dims.iter().zip(rec_res.iter()).zip(actual_dirs.iter()).enumerate()
    {
        if rec.numeric_conflict || w >= 4 * h || !is_short_number(&rec.text) {
            continue;
        }
        if preferred.is_none() && actual != "180" {
            continue;
        }
        let alternative = preferred.unwrap_or("0");
        if actual != alternative {
            candidates.push((idx, alternative));
        }
    }
    if candidates.is_empty() {
        return Ok(());
    }
    let replacement = reread(&candidates)?;
    for ((idx, label), rep) in candidates.into_iter().zip(replacement.into_iter()) {
        if rep.score < 0.9 || !is_short_number(&rep.text) {
            continue;
        }
        let old = &mut rec_res[idx];
        if preferred.is_none() {
            if rep.text != old.text {
                old.flag_numeric_conflict();
            }
        } else if evaluate_reread(&old.text, old.score, &rep.text, rep.score)
            == RereadDecision::ConflictDowngrade
        {
            // Consensus establishes the reading direction, not the sign or decimal position.
            old.flag_numeric_conflict();
        } else {
            *old = rep;
            cls_res[idx].0 = label;
            actual_dirs[idx] = label;
        }
    }
    Ok(())
}

/// Port of `app/ocr/worker.py::refine_numeric_directions`.
fn refine_numeric_directions(
    rec_session: &OrtSession,
    chars: &[String],
    orig_crops: &[RgbImage],
    cls_res: &mut [(&'static str, f32)],
    actual_dirs: &mut [&'static str],
    rec_res: &mut [RecDecoded],
) -> Result<(), String> {
    let crop_dims: Vec<(usize, usize)> = orig_crops.iter().map(|c| (c.width, c.height)).collect();
    apply_numeric_direction_refinement(&crop_dims, cls_res, actual_dirs, rec_res, |candidates| {
        let probe_imgs: Vec<RgbImage> = candidates
            .iter()
            .map(|&(idx, alternative)| {
                if alternative == "0" {
                    orig_crops[idx].clone()
                } else {
                    orig_crops[idx].rotate_180()
                }
            })
            .collect();
        recognize_crops(rec_session, chars, &probe_imgs, true)
    })
}

/// Normalize local contrast + gentle sharpening on an individual uncertain/small crop.
fn enhance_single_crop(crop: &RgbImage) -> RgbImage {
    let mut out = crop.clone();
    // Compute crop luminance percentiles
    let mut hist = [0u32; 256];
    for px in out.data.chunks_exact(3) {
        let y = ((px[0] as u32 * 77 + px[1] as u32 * 150 + px[2] as u32 * 29 + 128) >> 8) as usize;
        hist[y] += 1;
    }
    let total = (out.width * out.height) as u32;
    let pct = |q: f32| -> u8 {
        let target = (total as f32 * q) as u32;
        let mut acc = 0u32;
        for (v, &c) in hist.iter().enumerate() {
            acc += c;
            if acc >= target {
                return v as u8;
            }
        }
        255
    };
    let lo = pct(0.02) as f32;
    let hi = pct(0.92) as f32;
    if hi - lo > 15.0 && (lo > 45.0 || hi < 230.0) {
        let lo_adj = (lo - 16.0).max(0.0);
        let hi_adj = hi.min(252.0).max(lo_adj + 20.0);
        let inv = 255.0 / (hi_adj - lo_adj);
        for v in out.data.iter_mut() {
            *v = ((*v as f32 - lo_adj) * inv).clamp(0.0, 255.0) as u8;
        }
    }
    if out.height < 28 {
        unsharp_mask_rgb(&mut out, 0.22);
    }
    out
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum RereadDecision {
    Accept,
    Keep,
    /// High-confidence semantic conflict on financial sign, currency, or decimal placement:
    /// keep original text and cap confidence <= 0.64 so downstream review (< 0.65) flags it.
    ConflictDowngrade,
}

// Keep number boundaries before removing whitespace. A single crop may span several cells.
#[derive(Default)]
struct AmountLayout {
    symbols: Vec<(usize, char)>,
    decimals: Vec<(usize, String)>,
}

fn amount_layout(text: &str) -> AmountLayout {
    let mut layout = AmountLayout::default();
    let mut number = 0;
    let mut chars = text.chars().peekable();
    while let Some(ch) = chars.next() {
        if ch.is_ascii_digit() || ch == '.' {
            let mut token = String::from(ch);
            while let Some(c) = chars.next_if(|&c| c.is_ascii_digit() || c == '.' || c == ',') {
                if c != ',' {
                    token.push(c);
                }
            }
            if !token.bytes().any(|b| b.is_ascii_digit()) {
                continue;
            }
            // Dates and versions such as 2026.12.22 are not decimal amounts.
            if let Some((_, fraction)) = token.split_once('.') {
                if !fraction.is_empty() && !fraction.contains('.') {
                    layout.decimals.push((number, token));
                }
            }
            number += 1;
        } else {
            let symbol = match ch {
                '−' => '-',
                '￥' => '¥',
                '+' | '-' | '¥' | '$' | '€' | '£' => ch,
                _ => continue,
            };
            layout.symbols.push((number, symbol));
        }
    }
    layout
}

/// Evaluate whether a padded high-res re-read candidate may replace an initial recognition result.
/// Protects against sign flips (`-120` <-> `+120`), currency changes (`$` <-> `¥`),
/// decimal-point shifts (`12.34` <-> `123.4`) or drops (`12.34` -> `1234`), and flags
/// high-confidence financial conflicts for review (`ConflictDowngrade`, score <= 0.64).
fn evaluate_reread(old_text: &str, old_score: f32, new_text: &str, new_score: f32) -> RereadDecision {
    if new_text.trim().is_empty() {
        return RereadDecision::Keep;
    }
    // Disagreement is useful evidence even if the new result is not strong enough to replace the old one.
    let improves = new_score >= old_score + 0.03 || (old_score < 0.85 && new_score >= 0.90);
    if !improves && new_score < 0.90 {
        return RereadDecision::Keep;
    }
    let old_compact: Vec<char> = old_text.chars().filter(|c| !c.is_whitespace()).collect();
    let new_compact: Vec<char> = new_text.chars().filter(|c| !c.is_whitespace()).collect();
    let count_in = |chars: &[char], set: &[char]| chars.iter().filter(|c| set.contains(c)).count();
    let high_conf_conflict = || {
        if new_score >= 0.90 {
            RereadDecision::ConflictDowngrade
        } else {
            RereadDecision::Keep
        }
    };

    let old = amount_layout(old_text);
    let new = amount_layout(new_text);
    if old.symbols != new.symbols || count_in(&new_compact, &['.']) < count_in(&old_compact, &['.']) {
        return high_conf_conflict();
    }
    if !old.decimals.is_empty() {
        if old.decimals.len() != new.decimals.len() {
            return high_conf_conflict();
        }
        for ((i, first), (j, second)) in old.decimals.iter().zip(&new.decimals) {
            // Allow a clipped edge digit to be recovered, but never move a point between cells.
            let same_format = first.len() == second.len() && first.find('.') == second.find('.');
            if i != j || (!same_format && !second.contains(first.as_str())) {
                return high_conf_conflict();
            }
        }
    }

    // Reject character truncation, digit loss, or loss of separators/percent/slash.
    if !improves || new_compact.len() < old_compact.len() {
        return RereadDecision::Keep;
    }
    let count_digits = |chars: &[char]| chars.iter().filter(|c| c.is_ascii_digit()).count();
    if count_digits(&new_compact) < count_digits(&old_compact) {
        return RereadDecision::Keep;
    }
    for group in [&['.', ','][..], &['%', '％'][..], &['/'][..]] {
        if count_in(&new_compact, group) < count_in(&old_compact, group) {
            return RereadDecision::Keep;
        }
    }
    RereadDecision::Accept
}

fn apply_reread(original: &mut RecDecoded, candidate: RecDecoded) {
    // A strong line average can hide one uncertain digit. Keep the original geometry
    // and use the second crop's evidence only when the entire reading agrees.
    if original.score >= DIGIT_CONFIRMATION && candidate.score >= DIGIT_CONFIRMATION
        && original.text == candidate.text
    {
        for ((ch, score, _, _), (other, verified, _, _)) in
            original.char_spans.iter_mut().zip(&candidate.char_spans)
        {
            if ch == other && ch.bytes().any(|b| b.is_ascii_digit())
                && *score < DIGIT_CONFIRMATION && *verified >= DIGIT_CONFIRMATION
            {
                *score = verified.min(candidate.score);
            }
        }
        return;
    }
    match evaluate_reread(&original.text, original.score, &candidate.text, candidate.score) {
        RereadDecision::Accept => *original = candidate,
        RereadDecision::Keep => {}
        RereadDecision::ConflictDowngrade => original.flag_numeric_conflict(),
    }
}

/// Re-read uncertain or tiny crops with padded bicubic upscaling + local contrast/sharpening
/// in ONE single batched rec call (keeps overhead to ~8-15 ms while boosting hard-scan accuracy).
fn refine_uncertain_crops(
    rec_session: &OrtSession,
    chars: &[String],
    working: &RgbImage,
    boxes: &[DetectedBox],
    actual_dirs: &[&'static str],
    word_boxes: bool,
    rec_res: &mut [RecDecoded],
) -> Result<(), String> {
    let mut candidates: Vec<(usize, RgbImage)> = Vec::new();
    for (idx, ((det, &actual_dir), rec)) in boxes
        .iter()
        .zip(actual_dirs.iter())
        .zip(rec_res.iter())
        .enumerate()
    {
        if rec.text.trim().is_empty() {
            continue;
        }
        let q = det.quad;
        let box_h = ((q[3][0] - q[0][0]).hypot(q[3][1] - q[0][1]))
            .max((q[2][0] - q[1][0]).hypot(q[2][1] - q[1][1]));
        let has_num_or_punct = rec.text.chars().any(|c| {
            c.is_ascii_digit()
                || matches!(c, '.' | ',' | '%' | '¥' | '￥' | '$' | '/' | '-' | '（' | '）')
        });
        let uncertain = rec.score < 0.90
            || (box_h < 22.0 && rec.score < 0.96)
            || (has_num_or_punct && rec.score < 0.94)
            || (word_boxes && rec.has_weak_digit());
        if !uncertain {
            continue;
        }
        // Expand quad slightly by 10% height to recover clipped decimal points / top strokes
        let ux = q[1][0] - q[0][0];
        let uy = q[1][1] - q[0][1];
        let vx = q[3][0] - q[0][0];
        let vy = q[3][1] - q[0][1];
        let w = ux.hypot(uy).max(1.0);
        let h = vx.hypot(vy).max(1.0);
        let pad_x = (h * 0.14).clamp(2.0, 10.0);
        let pad_y = (h * 0.12).clamp(2.0, 8.0);
        let dux = (ux / w) * pad_x;
        let duy = (uy / w) * pad_x;
        let dvx = (vx / h) * pad_y;
        let dvy = (vy / h) * pad_y;
        let w_lim = working.width as f32;
        let h_lim = working.height as f32;
        let padded_quad = [
            [(q[0][0] - dux - dvx).clamp(0.0, w_lim), (q[0][1] - duy - dvy).clamp(0.0, h_lim)],
            [(q[1][0] + dux - dvx).clamp(0.0, w_lim), (q[1][1] + duy - dvy).clamp(0.0, h_lim)],
            [(q[2][0] + dux + dvx).clamp(0.0, w_lim), (q[2][1] + duy + dvy).clamp(0.0, h_lim)],
            [(q[3][0] - dux + dvx).clamp(0.0, w_lim), (q[3][1] - duy + dvy).clamp(0.0, h_lim)],
        ];
        let mut crop = warp_perspective_crop(working, padded_quad);
        // Strictly follow the actual applied direction from pass 1 (never rotate on sub-threshold cls label).
        if actual_dir == "180" {
            crop = crop.rotate_180();
        }
        candidates.push((idx, enhance_single_crop(&crop)));
    }
    if candidates.is_empty() {
        return Ok(());
    }
    // Sort lowest confidence first and cap batch size for bounded latency
    candidates.sort_by(|a, b| rec_res[a.0].score.total_cmp(&rec_res[b.0].score));
    candidates.truncate(MAX_REREAD_CANDIDATES);

    let probe_imgs: Vec<RgbImage> = candidates.iter().map(|(_, c)| c.clone()).collect();
    let reread = recognize_crops(rec_session, chars, &probe_imgs, true)?;
    for ((idx, _), cand) in candidates.into_iter().zip(reread.into_iter()) {
        apply_reread(&mut rec_res[idx], cand);
    }
    Ok(())
}

fn is_plain_numeric(s: &str) -> bool {
    let mut it = s.chars().peekable();
    if matches!(it.peek(), Some('+') | Some('-')) {
        it.next();
    }
    let Some(first) = it.next() else { return false; };
    if !first.is_ascii_digit() {
        return false;
    }
    let mut seen_dot = false;
    let mut digits_after_dot = 0usize;
    for c in it {
        if c.is_ascii_digit() {
            if seen_dot {
                digits_after_dot += 1;
            }
        } else if c == ',' && !seen_dot {
            continue;
        } else if c == '.' && !seen_dot {
            seen_dot = true;
        } else {
            return false;
        }
    }
    !seen_dot || digits_after_dot > 0
}

/// Port of `app/ocr/worker.py::refine_currency_symbols`.
fn refine_currency_symbols(
    rec_session: &OrtSession,
    chars: &[String],
    working: &RgbImage,
    lines: &mut [OutputLine],
    work_quads: &[[[f32; 2]; 4]],
) -> Result<(), String> {
    let mut candidates: Vec<(usize, usize)> = Vec::new();
    for (i, line) in lines.iter().enumerate() {
        let t = line.text.trim();
        if !matches!(t, "夫" | "羊" | "半" | "丰" | "Y" | "y") {
            continue;
        }
        let [left, top, right, bottom] = line.bbox;
        let height = bottom - top;
        if height <= 0.0 || right - left > height * 1.8 {
            continue;
        }
        let mut best_neighbor: Option<(usize, f32)> = None;
        for (j, other) in lines.iter().enumerate() {
            if i == j || !is_plain_numeric(other.text.trim()) {
                continue;
            }
            let [ol, ot, _or, ob] = other.bbox;
            let oh = ob - ot;
            let gap = ol - right;
            if gap >= 0.0
                && gap <= height * 12.0
                && ((ot + ob) * 0.5 - (top + bottom) * 0.5).abs() <= height * 0.35
                && oh >= 0.65 * height
                && oh <= 1.5 * height
            {
                if best_neighbor.map_or(true, |(_, bx)| ol < bx) {
                    best_neighbor = Some((j, ol));
                }
            }
        }
        if let Some((nj, _)) = best_neighbor {
            candidates.push((i, nj));
        }
    }
    if candidates.is_empty() {
        return Ok(());
    }

    let mut probes: Vec<RgbImage> = Vec::with_capacity(candidates.len() * 2);
    for &(i, j) in &candidates {
        let c0 = warp_perspective_crop(working, work_quads[i]);
        let c1 = warp_perspective_crop(working, work_quads[j]);
        let w0 = ((c0.width as f32 * 48.0 / c0.height.max(1) as f32).round() as usize).max(1);
        let w1 = ((c1.width as f32 * 48.0 / c1.height.max(1) as f32).round() as usize).max(1);
        let r0 = resize_rgb(&c0, w0, 48);
        let r1 = resize_rgb(&c1, w1, 48);
        let total_w = w0 + 5 + w1;
        let mut combined = vec![255u8; total_w * 48 * 3];
        for y in 0..48 {
            let d = y * total_w * 3;
            let s0 = y * w0 * 3;
            combined[d..d + w0 * 3].copy_from_slice(&r0.data[s0..s0 + w0 * 3]);
            let s1 = y * w1 * 3;
            combined[d + (w0 + 5) * 3..d + total_w * 3]
                .copy_from_slice(&r1.data[s1..s1 + w1 * 3]);
        }
        let img = RgbImage {
            width: total_w,
            height: 48,
            data: combined,
        };
        let rot = img.rotate_180();
        probes.push(img);
        probes.push(rot);
    }

    let reread = recognize_crops(rec_session, chars, &probes, false)?;
    for (offset, &(i, j)) in candidates.iter().enumerate() {
        let neighbor_text = lines[j].text.trim().to_string();
        for probe in [offset * 2, offset * 2 + 1] {
            let compact: String = reread[probe].text.split_whitespace().collect();
            let score = reread[probe].score;
            let mut chars_it = compact.chars();
            if let Some(first) = chars_it.next() {
                if score >= 0.9 && (first == '¥' || first == '￥') && chars_it.as_str() == neighbor_text {
                    lines[i].text = first.to_string();
                    lines[i].confidence = score;
                    break;
                }
            }
        }
    }
    Ok(())
}

/// Project CTC per-character fractional spans onto the line's original quadrilateral.
fn build_word_boxes(line: &OutputLine, spans: &[(String, f32, f32, f32)]) -> Vec<OutputLine> {
    let [left, top, right, bottom] = line.bbox;
    if bottom - top >= (right - left) * 1.5 || spans.is_empty() {
        return Vec::new();
    }
    let compact_line: String = line.text.split_whitespace().collect();
    let compact_spans: String = spans.iter().map(|s| s.0.as_str()).collect();
    if compact_spans != compact_line {
        return Vec::new();
    }

    let p = line.polygon;
    let tl = [p[0], p[1]];
    let tr = [p[2], p[3]];
    let br = [p[4], p[5]];
    let bl = [p[6], p[7]];

    let lerp = |a: [f32; 2], b: [f32; 2], t: f32| -> [f32; 2] {
        [a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t]
    };

    let mut out = Vec::with_capacity(spans.len());
    for (ch, sc, f0, f1) in spans {
        if ch.is_empty() || !sc.is_finite() || *sc < 0.0 || *sc > 1.0 {
            return Vec::new();
        }
        let ctl = lerp(tl, tr, *f0);
        let ctr = lerp(tl, tr, *f1);
        let cbr = lerp(bl, br, *f1);
        let cbl = lerp(bl, br, *f0);
        let poly = [
            ctl[0], ctl[1], ctr[0], ctr[1], cbr[0], cbr[1], cbl[0], cbl[1],
        ];
        if !poly.iter().all(|v| v.is_finite()) {
            return Vec::new();
        }
        let min_x = ctl[0].min(ctr[0]).min(cbr[0]).min(cbl[0]);
        let max_x = ctl[0].max(ctr[0]).max(cbr[0]).max(cbl[0]);
        let min_y = ctl[1].min(ctr[1]).min(cbr[1]).min(cbl[1]);
        let max_y = ctl[1].max(ctr[1]).max(cbr[1]).max(cbl[1]);
        if max_x <= min_x
            || max_y <= min_y
            || min_x < left - 3.0
            || max_x > right + 3.0
            || min_y < top - 3.0
            || max_y > bottom + 3.0
        {
            return Vec::new();
        }
        out.push(OutputLine {
            text: ch.clone(),
            bbox: [min_x, min_y, max_x, max_y],
            polygon: poly,
            confidence: line.confidence.min(*sc),
            page_index: line.page_index,
            word_box: true,
        });
    }
    out
}

/// Complete recognition pipeline for one page image.
pub fn recognize_page(
    det_session: &OrtSession,
    cls_session: &OrtSession,
    rec_session: &OrtSession,
    chars: &[String],
    page: &PreprocessedPage,
    page_index: i64,
    word_boxes: bool,
    stabilize_numeric: bool,
) -> Result<Vec<OutputLine>, String> {
    let mut boxes = crate::det::detect_text_boxes(det_session, page)?;

    let orig_crops: Vec<RgbImage> = boxes
        .iter()
        .map(|b| warp_perspective_crop(&page.working, b.quad))
        .collect();

    // 1. Batched orientation classification + consensus stabilization.
    // Track `actual_dirs` as the single source of truth for whether each crop is actually rotated 180 deg.
    let mut cls_res = classify_crops(cls_session, &orig_crops)?;
    let mut actual_dirs: Vec<&'static str> = cls_res
        .iter()
        .map(|&(label, score)| applied_direction(label, score))
        .collect();
    let mut rotated_crops: Vec<RgbImage> = orig_crops
        .iter()
        .zip(actual_dirs.iter())
        .map(|(crop, &dir)| {
            if dir == "180" {
                crop.rotate_180()
            } else {
                crop.clone()
            }
        })
        .collect();
    stabilize_short_directions(&orig_crops, &mut rotated_crops, &mut cls_res, &mut actual_dirs);

    // 2. Sorted dynamic-width batched recognition
    let mut rec_res = recognize_crops(rec_session, chars, &rotated_crops, page.enhanced)?;

    // 3. Batched high-res re-read for uncertain small text, numbers, and punctuation
    refine_uncertain_crops(
        rec_session,
        chars,
        &page.working,
        &boxes,
        &actual_dirs,
        word_boxes,
        &mut rec_res,
    )?;

    // 4. Optional numeric direction refinement (word_scan / stabilize_numeric mode).
    // Must execute AFTER uncertain-crop re-read so downgraded ambiguous direction scores (<= 0.64)
    // are never overwritten back to high confidence.
    if stabilize_numeric && !word_boxes {
        refine_numeric_directions(
            rec_session,
            chars,
            &orig_crops,
            &mut cls_res,
            &mut actual_dirs,
            &mut rec_res,
        )?;
    }

    crate::decimal::recover(rec_session, chars, page, &mut boxes, &mut rec_res, &mut actual_dirs)?;

    // 5. Filter by text score and build line objects
    let mut kept_lines: Vec<OutputLine> = Vec::with_capacity(boxes.len());
    let mut kept_spans: Vec<Vec<(String, f32, f32, f32)>> = Vec::with_capacity(boxes.len());
    let mut kept_dirs: Vec<&'static str> = Vec::with_capacity(boxes.len());
    let mut kept_work_quads: Vec<[[f32; 2]; 4]> = Vec::with_capacity(boxes.len());

    for ((det, rec), &dir) in boxes.iter().zip(rec_res.into_iter()).zip(actual_dirs.iter()) {
        // Word needs even a very weak conflicting box to retain that area as an image.
        let review_in_word = stabilize_numeric && !word_boxes && rec.numeric_conflict;
        if rec.text.trim().is_empty() || (rec.score < TEXT_SCORE_THRESH && !review_in_word) {
            continue;
        }
        let q = det.orig_quad;
        let poly = [
            q[0][0], q[0][1], q[1][0], q[1][1], q[2][0], q[2][1], q[3][0], q[3][1],
        ];
        let min_x = q[0][0].min(q[1][0]).min(q[2][0]).min(q[3][0]);
        let max_x = q[0][0].max(q[1][0]).max(q[2][0]).max(q[3][0]);
        let min_y = q[0][1].min(q[1][1]).min(q[2][1]).min(q[3][1]);
        let max_y = q[0][1].max(q[1][1]).max(q[2][1]).max(q[3][1]);
        if max_x <= min_x || max_y <= min_y {
            continue;
        }
        kept_lines.push(OutputLine {
            text: rec.text,
            bbox: [min_x, min_y, max_x, max_y],
            polygon: poly,
            confidence: rec.score.clamp(0.0, 1.0),
            page_index,
            word_box: false,
        });
        kept_spans.push(rec.char_spans);
        kept_dirs.push(dir);
        kept_work_quads.push(det.quad);
    }

    // 6. Currency symbol neighbor refinement
    refine_currency_symbols(
        rec_session,
        chars,
        &page.working,
        &mut kept_lines,
        &kept_work_quads,
    )?;

    if !word_boxes {
        return Ok(kept_lines);
    }

    // 7. Project CTC word/character boxes when line is upright (direction == "0")
    let mut final_out = Vec::with_capacity(kept_lines.len() * 6);
    for ((line, spans), dir) in kept_lines
        .into_iter()
        .zip(kept_spans.into_iter())
        .zip(kept_dirs.into_iter())
    {
        if dir == "0" {
            let pieces = build_word_boxes(&line, &spans);
            if !pieces.is_empty() {
                final_out.extend(pieces);
                continue;
            }
        }
        final_out.push(line);
    }
    Ok(final_out)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn mk_rec(text: &str, score: f32) -> RecDecoded {
        RecDecoded {
            text: text.to_string(),
            score,
            numeric_conflict: false,
            char_spans: Vec::new(),
        }
    }

    fn mk_crop(width: usize, height: usize, fill: u8) -> RgbImage {
        RgbImage {
            width,
            height,
            data: vec![fill; width * height * 3],
        }
    }

    #[test]
    fn sub_threshold_180_cls_never_rotates_in_pass1_or_reread() {
        // Reviewer P1 scenario: cls returns ("180", 0.80) <= CLS_THRESH (0.90).
        // Pass 1 does NOT rotate, so actual_dirs must stay "0" for reread & word boxes too.
        assert_eq!(applied_direction("180", 0.80), "0");
        assert_eq!(applied_direction("180", 0.90), "0");
        assert_eq!(applied_direction("180", 0.91), "180");
        assert_eq!(applied_direction("0", 0.99), "0");

        let dims = vec![(40, 20), (40, 20)];
        let mut cls = vec![("0", 0.99), ("180", 0.80)];
        let mut actual_dirs: Vec<&'static str> = cls.iter().map(|&(l, s)| applied_direction(l, s)).collect();
        assert_eq!(actual_dirs, vec!["0", "0"]);
        let mut rec = vec![mk_rec("编号", 0.99), mk_rec("00098", 0.88)];
        let mut probed = false;
        apply_numeric_direction_refinement(&dims, &mut cls, &mut actual_dirs, &mut rec, |_cands| {
            probed = true;
            Ok(vec![])
        })
        .unwrap();
        assert!(!probed, "upright unrotated crop should not be flipped without consensus");
        assert_eq!(actual_dirs[1], "0");
        assert_eq!(rec[1].text, "00098");
    }

    #[test]
    fn numeric_direction_conflict_downgrades_ambiguous_amount() {
        // Without page consensus (only 1 text label), 86000 (180) vs 00098 (0) must downgrade <= 0.64.
        let dims = vec![(40, 20), (40, 20)];
        let mut cls = vec![("0", 0.99), ("180", 0.99)];
        let mut actual_dirs: Vec<&'static str> = cls.iter().map(|&(l, s)| applied_direction(l, s)).collect();
        let mut rec = vec![mk_rec("编号", 0.99), mk_rec("86000", 0.99)];
        apply_numeric_direction_refinement(&dims, &mut cls, &mut actual_dirs, &mut rec, |cands| {
            assert_eq!(cands, &[(1, "0")]);
            Ok(vec![mk_rec("00098", 0.99)])
        })
        .unwrap();
        assert_eq!(rec[1].text, "86000");
        assert!(rec[1].score <= 0.64, "expected downgraded score <= 0.64, got {}", rec[1].score);
    }

    #[test]
    fn numeric_direction_consensus_corrects_inverted_amount_upright_and_inverted_page() {
        // Upright consensus (3 CJK labels at 0) flips inverted 86000 -> 00098.
        let dims = vec![(40, 20); 5];
        let mut cls = vec![("0", 0.99), ("0", 0.99), ("0", 0.99), ("180", 0.99), ("0", 0.99)];
        let mut actual_dirs: Vec<&'static str> = cls.iter().map(|&(l, s)| applied_direction(l, s)).collect();
        let mut rec = vec![
            mk_rec("编号", 0.99),
            mk_rec("项目", 0.99),
            mk_rec("金额", 0.99),
            mk_rec("86000", 0.99),
            mk_rec("00100", 0.99),
        ];
        apply_numeric_direction_refinement(&dims, &mut cls, &mut actual_dirs, &mut rec, |cands| {
            assert_eq!(cands, &[(3, "0")]);
            Ok(vec![mk_rec("00098", 0.99)])
        })
        .unwrap();
        assert_eq!(rec[3].text, "00098");
        assert_eq!(cls[3].0, "0");
        assert_eq!(actual_dirs[3], "0");

        // Upside-down consensus (3 CJK labels at 180) flips upright 86000 -> 00098 at 180.
        let dims2 = vec![(40, 20); 4];
        let mut cls2 = vec![("180", 0.99), ("180", 0.99), ("180", 0.99), ("0", 0.99)];
        let mut actual_dirs2: Vec<&'static str> = cls2.iter().map(|&(l, s)| applied_direction(l, s)).collect();
        let mut rec2 = vec![
            mk_rec("编号", 0.99),
            mk_rec("项目", 0.99),
            mk_rec("金额", 0.99),
            mk_rec("86000", 0.99),
        ];
        apply_numeric_direction_refinement(&dims2, &mut cls2, &mut actual_dirs2, &mut rec2, |cands| {
            assert_eq!(cands, &[(3, "180")]);
            Ok(vec![mk_rec("00098", 0.99)])
        })
        .unwrap();
        assert_eq!(rec2[3].text, "00098");
        assert_eq!(cls2[3].0, "180");
        assert_eq!(actual_dirs2[3], "180");
    }

    #[test]
    fn weak_digit_needs_a_matching_confident_reread_and_keeps_its_box() {
        let mut first = mk_rec("金额50", 0.99);
        first.char_spans.push(("0".into(), 0.87, 0.7, 0.9));
        assert!(first.has_weak_digit());
        for (text, score, digit_score) in [("金额60", 0.99, 0.99), ("金额50", 0.91, 0.99), ("金额50", 0.99, 0.9)] {
            let mut probe = mk_rec(text, score);
            probe.char_spans.push(("0".into(), digit_score, 0.6, 0.8));
            apply_reread(&mut first, probe);
            assert_eq!(first.char_spans[0].1, 0.87);
        }
        let mut probe = mk_rec("金额50", 0.98);
        probe.char_spans.push(("0".into(), 0.99, 0.6, 0.8));
        apply_reread(&mut first, probe);
        assert_eq!(first.char_spans[0], ("0".into(), 0.98, 0.7, 0.9));
    }

    #[test]
    fn direction_consensus_cannot_clear_an_amount_conflict() {
        // Short labels establish a consensus only after the first recognition pass.
        let mut cls = [("0", 0.99), ("0", 0.99), ("0", 0.99), ("180", 0.99), ("180", 0.99)];
        let mut dirs = ["0", "0", "0", "180", "180"];
        let mut rec = [
            mk_rec("编号", 0.99), mk_rec("项目", 0.99), mk_rec("金额", 0.99),
            mk_rec("12.34", 0.80), mk_rec("-120", 0.92),
        ];
        apply_reread(&mut rec[3], mk_rec("1234", 0.98));
        assert!(rec[3].score <= 0.64);
        apply_numeric_direction_refinement(&[(40, 20); 5], &mut cls, &mut dirs, &mut rec, |cands| {
            assert_eq!(cands, &[(4, "0")]);
            Ok(vec![mk_rec("+120", 0.93)])
        }).unwrap();
        assert!(rec[3..].iter().all(|r| r.numeric_conflict && r.score <= 0.64));
        assert_eq!(rec[3].text, "12.34");
        assert_eq!(rec[4].text, "-120");
    }

    #[test]
    fn financial_conflicts_are_checked_even_when_scores_are_close() {
        for (first, second) in [("-120", "+120"), ("$827", "¥827"), ("12.34", "123.4")] {
            assert_eq!(evaluate_reread(first, 0.92, second, 0.93), RereadDecision::ConflictDowngrade);
        }
        assert_eq!(evaluate_reread("12.34", 0.92, "12.34", 0.93), RereadDecision::Keep);
        assert_eq!(evaluate_reread("12.34", 0.92, "123.4", 0.84), RereadDecision::Keep);
    }

    #[test]
    fn financial_conflicts_are_checked_per_amount() {
        for (first, second) in [
            ("12.34 56.78", "123.4 56.78"),
            ("12.34 56.78", "12.34 5.678"),
            ("-120 +350", "+120 -350"),
            ("$12.34 ¥56.78", "￥12.34 $56.78"),
        ] {
            assert_eq!(evaluate_reread(first, 0.80, second, 0.98), RereadDecision::ConflictDowngrade);
        }
        assert_eq!(evaluate_reread("￥12.34 56.78", 0.80, "¥12.34 56.78", 0.98), RereadDecision::Accept);
        assert_eq!(evaluate_reread("2026.12.22", 0.80, "2026.12.23", 0.98), RereadDecision::Accept);
    }

    #[test]
    fn reread_flags_sign_currency_decimal_conflicts_and_accepts_safe_improvements() {
        // High-confidence financial conflicts must NEVER replace silently and must flag for review.
        assert_eq!(evaluate_reread("-120", 0.80, "+120", 0.98), RereadDecision::ConflictDowngrade);
        assert_eq!(evaluate_reread("+120", 0.80, "-120", 0.98), RereadDecision::ConflictDowngrade);
        assert_eq!(evaluate_reread("-120", 0.80, "120", 0.98), RereadDecision::ConflictDowngrade);
        assert_eq!(evaluate_reread("$827", 0.80, "¥827", 0.98), RereadDecision::ConflictDowngrade);
        assert_eq!(evaluate_reread("¥827", 0.80, "$827", 0.98), RereadDecision::ConflictDowngrade);
        assert_eq!(evaluate_reread("¥827", 0.80, "827", 0.98), RereadDecision::ConflictDowngrade);
        assert_eq!(evaluate_reread("12.34", 0.80, "123.4", 0.98), RereadDecision::ConflictDowngrade);
        assert_eq!(evaluate_reread("12.34", 0.80, "1.234", 0.98), RereadDecision::ConflictDowngrade);
        assert_eq!(evaluate_reread("12.34", 0.80, "1234", 0.98), RereadDecision::ConflictDowngrade);
        assert_eq!(evaluate_reread("12.34", 0.80, "12134", 0.98), RereadDecision::ConflictDowngrade);

        // Non-financial truncation / symbol drops stay rejected.
        assert_eq!(evaluate_reread("1,234", 0.80, "11234", 0.99), RereadDecision::Keep);
        assert_eq!(evaluate_reread("5%", 0.80, "5", 0.99), RereadDecision::Keep);
        assert_eq!(evaluate_reread("2026/04", 0.80, "202604", 0.99), RereadDecision::Keep);

        // Genuine improvements (recovering clipped decimal/digit, same currency family, CJK fix) are accepted.
        assert_eq!(evaluate_reread("1234", 0.80, "12.34", 0.95), RereadDecision::Accept);
        assert_eq!(evaluate_reread("12.3", 0.80, "12.34", 0.96), RereadDecision::Accept);
        assert_eq!(evaluate_reread("2.34", 0.80, "12.34", 0.96), RereadDecision::Accept);
        assert_eq!(evaluate_reread("12.34", 0.80, "12.35", 0.96), RereadDecision::Accept);
        assert_eq!(evaluate_reread("12,34", 0.82, "12.34", 0.95), RereadDecision::Accept);
        assert_eq!(evaluate_reread("含税全额", 0.81, "含税金额", 0.97), RereadDecision::Accept);
        assert_eq!(evaluate_reread("￥827.50", 0.82, "¥827.50", 0.96), RereadDecision::Accept);
        assert_eq!(evaluate_reread("12.34", 0.95, "12.34", 0.96), RereadDecision::Keep);
    }

    #[test]
    fn latin_word_spans_keep_wide_letter_pairs_but_respect_spaces_and_columns() {
        let tokens = [("A", 2), ("m", 6), ("o", 10), (" ", 13), ("A", 16), ("B", 28)]
            .map(|(ch, t)| (ch.to_string(), 0.99, t, t));
        let spans = spans_from_tokens(&tokens, 32.0).char_spans;
        assert_eq!(spans[0].3, spans[1].2);
        assert_eq!(spans[1].3, spans[2].2);
        assert!(spans[2].3 < spans[3].2);
        assert!(spans[4].2 - spans[3].3 > 0.2);
        assert_eq!(char_half_reach("A", "号"), 0.9);
        assert_eq!(char_half_reach("A", "2"), 0.9);
    }

    #[test]
    fn ctc_spans_keep_amount_contiguous_and_preserve_table_column_gaps() {
        // Mirrors real PP-OCRv6 CTC timesteps for "1250.75" (t=2..13) followed by
        // a blank column gutter (no space token) and "88.00" (t=28..36) and "9" (t=44).
        let tokens: Vec<(String, f32, usize, usize)> = vec![
            ("1".into(), 0.99, 2, 2),
            ("2".into(), 0.99, 4, 4),
            ("5".into(), 0.99, 6, 6),
            ("0".into(), 0.99, 8, 8),
            (".".into(), 0.99, 9, 9),
            ("7".into(), 0.99, 11, 11),
            ("5".into(), 0.99, 13, 13),
            ("8".into(), 0.99, 28, 28),
            ("8".into(), 0.99, 30, 30),
            (".".into(), 0.99, 32, 32),
            ("0".into(), 0.99, 33, 33),
            ("0".into(), 0.99, 36, 36),
            ("9".into(), 0.99, 44, 44),
        ];
        let valid_t = 50.0f32;
        let decoded = spans_from_tokens(&tokens, valid_t);
        assert_eq!(decoded.char_spans.len(), tokens.len());

        // Within "1250.75", adjacent digits meet cleanly with zero gap.
        for pair in decoded.char_spans[0..7].windows(2) {
            let gap_t = (pair[1].2 - pair[0].3) * valid_t;
            assert!(gap_t <= 0.51, "unexpected gap {gap_t} inside 1250.75");
        }
        // Between "5" (index 6, t=13) and "8" (index 7, t=28), column whitespace stays wide open.
        let col_gap_1 = (decoded.char_spans[7].2 - decoded.char_spans[6].3) * valid_t;
        assert!(col_gap_1 >= 10.0, "column gutter 1 collapsed to {col_gap_1} timesteps");

        // Between "0" (index 11, t=36) and "9" (index 12, t=44), column whitespace stays wide open.
        let col_gap_2 = (decoded.char_spans[12].2 - decoded.char_spans[11].3) * valid_t;
        assert!(col_gap_2 >= 4.5, "column gutter 2 collapsed to {col_gap_2} timesteps");

        // Verify projected word boxes on a 400px-wide line preserve real pixel gap.
        let line = OutputLine {
            text: decoded.text.clone(),
            bbox: [0.0, 0.0, 400.0, 48.0],
            polygon: [0.0, 0.0, 400.0, 0.0, 400.0, 48.0, 0.0, 48.0],
            confidence: 0.99,
            page_index: 0,
            word_box: false,
        };
        let boxes = build_word_boxes(&line, &decoded.char_spans);
        assert_eq!(boxes.len(), tokens.len());
        let px_gap_1 = boxes[7].bbox[0] - boxes[6].bbox[2];
        let px_gap_2 = boxes[12].bbox[0] - boxes[11].bbox[2];
        assert!(px_gap_1 > 80.0, "expected >80px column gap, got {px_gap_1}");
        assert!(px_gap_2 > 36.0, "expected >36px column gap, got {px_gap_2}");
    }

    #[test]
    fn stabilize_short_directions_follows_wide_crop_consensus() {
        let orig = vec![
            mk_crop(100, 20, 10),
            mk_crop(100, 20, 20),
            mk_crop(100, 20, 30),
            mk_crop(40, 20, 40),
        ];
        let mut rotated = orig.clone();
        let mut cls = vec![("0", 0.99), ("0", 0.99), ("0", 0.99), ("180", 0.99)];
        let mut actual_dirs: Vec<&'static str> = cls.iter().map(|&(l, s)| applied_direction(l, s)).collect();
        stabilize_short_directions(&orig, &mut rotated, &mut cls, &mut actual_dirs);
        assert_eq!(cls[3].0, "0");
        assert_eq!(actual_dirs[3], "0");
    }
}
