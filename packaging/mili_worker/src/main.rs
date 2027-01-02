//! Offline 24 kHz, mono signed PCM. Only a voice key appears on the command line.
#![windows_subsystem = "windows"]

use mili_web::{bilingual::BilingualSentence, Mili};
use std::io::{self, BufRead, Write};

const HZ: usize = 24_000;

// The GGUF reader borrows aligned tensor data for the life of the model.
#[repr(align(64))]
struct Aligned<const N: usize>([u8; N]);

macro_rules! model {
    ($name:literal) => {{
        const BYTES: &[u8] = include_bytes!(concat!(env!("MILI_MODEL_DIR"), "/", $name, ".gguf"));
        static DATA: Aligned<{ BYTES.len() }> = Aligned(*include_bytes!(concat!(
            env!("MILI_MODEL_DIR"),
            "/",
            $name,
            ".gguf"
        )));
        &DATA.0
    }};
}

// Restrict edits to timed punctuation tokens. Keep their edges and any audible content.
fn shorten_pauses(
    audio: &mut Vec<f32>,
    text: &str,
    sentence: &BilingualSentence,
    durations: &[u32],
    hop: usize,
    rate: f32,
) {
    let mut end = audio.len();
    if durations.iter().map(|&n| n as usize * hop).sum::<usize>() != end {
        return;
    }
    let chars: Vec<_> = text.chars().collect();
    let spans = &sentence.symbol_spans;
    // Remove quiet samples right to left, preserving all earlier time offsets.
    for (i, &frames) in durations.iter().enumerate().rev() {
        let stop = end;
        end -= frames as usize * hop;
        let target_ms = match sentence.symbols[i].as_str() {
            "," if spans[i].and_then(|s| chars.get(s.char_start)) == Some(&'，') => 270,
            // Mili emits an unlabelled #2 between the words on either side of a 顿号.
            "#2" if i > 0 && spans[i - 1].and_then(|s| chars.get(s.char_end)) == Some(&'、') => {
                160
            }
            _ => continue,
        };
        let edge = (target_ms as f32 * HZ as f32 / (2000.0 * rate)).round() as usize;
        if stop - end <= 2 * edge + HZ / 50 {
            continue;
        }
        let (left, right) = (end + edge, stop - edge);
        let fade = 3 * HZ / 1000;
        if audio[left - fade..right].iter().any(|s| s.abs() > 0.012) {
            continue;
        }
        for j in 0..fade {
            let mix = (j + 1) as f32 / fade as f32;
            audio[left - fade + j] =
                audio[left - fade + j] * (1.0 - mix) + audio[right - fade + j] * mix;
        }
        audio.drain(left..right);
    }
}

fn render(
    mili: &Mili,
    voice: usize,
    text: &str,
    rate: f32,
    boundary: &str,
) -> Result<Vec<u8>, String> {
    let mut pcm = Vec::new();
    for sentence in mili.read_bilingual(text) {
        // Match the demo's per-language speed calibration, original pitch and fixed seed.
        let speech = mili.synthesize_with_adapter(
            &sentence.symbols,
            &sentence.tones,
            voice,
            rate * sentence.default_speed,
            0.0,
            0,
        )?;
        let mut audio = speech.audio();
        if text.contains(['，', '、']) {
            shorten_pauses(
                &mut audio,
                text,
                &sentence,
                &speech.durations(),
                mili.hop() as usize,
                rate,
            );
        }
        if pcm.len() / 2 + audio.len() > HZ * 180 - HZ {
            return Err("speech too long".into());
        }
        pcm.reserve(audio.len() * 2);
        for sample in audio {
            pcm.extend_from_slice(&((sample * 32767.0).round() as i16).to_le_bytes());
        }
    }
    // Avoid losing the whole session on a punctuation-only PDF fragment.
    if pcm.is_empty() {
        pcm.resize(HZ / 10 * 2, 0);
    } else {
        let ms = match boundary {
            "heading" => 360,
            "paragraph" => 180,
            _ => 0,
        };
        let pad = (ms as f32 * 24.0 / rate).round() as usize;
        pcm.resize(pcm.len() + pad * 2, 0);
    }
    Ok(pcm)
}

fn main() -> Result<(), Box<dyn std::error::Error>> {
    let adapter: &'static [u8] = match std::env::args().nth(1).as_deref() {
        Some("linxi") => model!("linxi"),
        Some("suqing") => model!("suqing"),
        Some("luchuan") => model!("luchuan"),
        _ => return Err("unknown voice".into()),
    };
    let mut mili = Mili::new();
    mili.load_yomi_bytes(model!("yomi"))?;
    mili.load_trunk_static(model!("trunk"))?;
    let voice = mili.load_adapter_static(adapter)?;
    if mili.sample_rate() as usize != HZ {
        return Err("unexpected sample rate".into());
    }
    let mut input = io::stdin().lock();
    let mut output = io::stdout().lock();
    let mut line = String::new();
    loop {
        line.clear();
        if input.read_line(&mut line)? == 0 {
            break;
        }
        let (seq, text, rate, boundary): (u32, String, f32, String) = serde_json::from_str(&line)?;
        if text.is_empty() || text.chars().count() > 2048 || !(0.5..=2.0).contains(&rate) {
            return Err("invalid speech request".into());
        }
        let pcm = render(&mili, voice, &text, rate, &boundary)?;
        output.write_all(&seq.to_le_bytes())?;
        output.write_all(&(pcm.len() as u32).to_le_bytes())?;
        output.write_all(&pcm)?;
        output.flush()?;
    }
    Ok(())
}
