//! Native Windows x64 CPU OCR worker for ZhiXuPDF.
//! Protocol-1 compatible stdin/stdout JSON IPC with optional zero-overhead ZXRAW input.

mod det;
mod decimal;
mod field_reader;
mod image_ops;
mod ort_api;
mod rec;
mod win_sys;

use std::env;
use std::fs;
use std::io::{self, BufRead, Write};
use std::path::{Path, PathBuf};
use std::sync::Arc;
use std::thread;

use serde::Deserialize;
use serde_json::json;

use crate::field_reader::{page_turn, read_fields, FieldSpec};
use crate::image_ops::{load_image, preprocess_for_ocr};
use crate::ort_api::{OrtRuntime, OrtSession};
use crate::rec::recognize_page;
use crate::win_sys::configure_worker_threads;

struct Engine {
    _runtime: Arc<OrtRuntime>,
    det: OrtSession,
    rec: OrtSession,
    cls: OrtSession,
    chars: Vec<String>,
}

#[derive(Deserialize)]
struct Request {
    image: String,
    #[serde(default)]
    page_index: i64,
    #[serde(default)]
    word_boxes: bool,
    #[serde(default)]
    stabilize_numeric: bool,
    #[serde(default)]
    page_turn: bool,
    fields: Option<Vec<FieldSpec>>,
}

fn validate_char_dict(file_chars: &str, meta_chars: &str) -> Result<Vec<String>, String> {
    let chars: Vec<String> = file_chars.lines().map(|l| l.to_string()).collect();
    let meta_lines: Vec<&str> = meta_chars.lines().collect();
    if chars.is_empty()
        || chars.len() != meta_lines.len()
        || chars.iter().zip(meta_lines.iter()).any(|(a, b)| a.as_str() != *b)
    {
        return Err("识别模型字典与本地字典不一致，请重新安装 OCR 包。".into());
    }
    Ok(chars)
}

fn parse_models_arg() -> Result<PathBuf, String> {
    let mut args = env::args_os().skip(1);
    while let Some(arg) = args.next() {
        if arg == "--models" {
            if let Some(val) = args.next() {
                return Ok(PathBuf::from(val));
            }
        }
    }
    Err("Missing --models argument".into())
}

fn load_engine(models_dir: &Path) -> Result<Engine, String> {
    let models = fs::canonicalize(models_dir).map_err(|e| e.to_string())?;
    let det_path = models.join("PP-OCRv6_det_small.onnx");
    let rec_path = models.join("PP-OCRv6_rec_small.onnx");
    let cls_path = models.join("ch_ppocr_mobile_v2.0_cls_mobile.onnx");
    let chars_path = models.join("characters.txt");
    for p in [&det_path, &rec_path, &cls_path, &chars_path] {
        if !p.is_file() {
            return Err("OCR 模型缺失，请重新安装 OCR 包。".into());
        }
    }

    let exe_dir = env::current_exe()
        .map_err(|e| e.to_string())?
        .parent()
        .ok_or_else(|| "Cannot locate runtime directory".to_string())?
        .to_path_buf();
    let dll_path = exe_dir.join("onnxruntime.dll");
    let threads = configure_worker_threads();
    let runtime = Arc::new(OrtRuntime::load(&dll_path)?);

    // Parallel 3-thread model loading cuts cold-start latency by ~40-50%.
    let r1 = Arc::clone(&runtime);
    let r2 = Arc::clone(&runtime);
    let r3 = Arc::clone(&runtime);
    let t_det = thread::spawn(move || r1.load_session(&det_path, threads));
    let t_rec = thread::spawn(move || r2.load_session(&rec_path, threads));
    let t_cls = thread::spawn(move || r3.load_session(&cls_path, threads.min(2)));

    let det = t_det.join().map_err(|_| "Det loader panicked".to_string())??;
    let rec = t_rec.join().map_err(|_| "Rec loader panicked".to_string())??;
    let cls = t_cls.join().map_err(|_| "Cls loader panicked".to_string())??;

    // Enforce bound character dictionary invariant matching worker.py.
    let meta_chars = rec
        .custom_metadata("character")?
        .ok_or_else(|| "识别模型缺少绑定的字符字典，拒绝使用其他字典。".to_string())?;
    let file_chars = fs::read_to_string(&chars_path).map_err(|e| e.to_string())?;
    let chars = validate_char_dict(&file_chars, &meta_chars)?;

    Ok(Engine {
        _runtime: runtime,
        det,
        rec,
        cls,
        chars,
    })
}

fn write_json_line(out: &mut impl Write, val: &serde_json::Value) {
    let _ = serde_json::to_writer(&mut *out, val);
    let _ = out.write_all(b"\n");
    let _ = out.flush();
}

fn main() {
    let mut stdout = io::BufWriter::new(io::stdout().lock());

    let engine = match parse_models_arg().and_then(|m| load_engine(&m)) {
        Ok(e) => e,
        Err(_) => {
            write_json_line(
                &mut stdout,
                &json!({"error": "OCR 组件加载失败，请检查版本和模型，重新安装离线 OCR 包。"}),
            );
            std::process::exit(1);
        }
    };

    write_json_line(
        &mut stdout,
        &json!({"ready": true, "field_reader": 1, "page_turn": 1, "raw_input": 1}),
    );

    let stdin = io::stdin();
    let mut line = String::new();
    let mut reader = io::BufReader::new(stdin.lock());

    loop {
        line.clear();
        match reader.read_line(&mut line) {
            Ok(0) => break,
            Ok(_) => {}
            Err(_) => break,
        }
        let trimmed = line.trim();
        if trimmed.is_empty() {
            continue;
        }
        let response = match handle_request(&engine, trimmed) {
            Ok(val) => val,
            Err(_) => json!({"error": "此页 OCR 推理失败，可重新尝试或更换扫描件。"}),
        };
        write_json_line(&mut stdout, &response);
    }
}

fn handle_request(engine: &Engine, raw: &str) -> Result<serde_json::Value, String> {
    let req: Request = serde_json::from_str(raw).map_err(|e| e.to_string())?;
    let image = load_image(Path::new(&req.image))?;

    if req.page_turn {
        let turn = page_turn(&engine.cls, &image)?;
        return Ok(json!({"turn": turn}));
    }
    if let Some(fields) = req.fields {
        let lines = read_fields(&engine.rec, &engine.chars, &image, req.page_index, &fields)?;
        return Ok(json!({"lines": lines}));
    }
    // Micro-deskew only when full-page image; skip deskew on tiny narrow crops (e.g. recheck sheet / line retry).
    let allow_deskew = image.width >= 500 && image.height >= 500;
    let prep = preprocess_for_ocr(&image, allow_deskew);
    let lines = recognize_page(
        &engine.det,
        &engine.cls,
        &engine.rec,
        &engine.chars,
        &prep,
        req.page_index,
        req.word_boxes,
        req.stabilize_numeric,
    )?;
    Ok(json!({"lines": lines}))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn validate_char_dict_rejects_reordered_same_length_dict() {
        assert_eq!(validate_char_dict("a\nb\nc\n", "a\nb\nc\n").unwrap(), vec!["a", "b", "c"]);
        assert_eq!(validate_char_dict("a\r\nb\r\nc\r\n", "a\nb\nc").unwrap(), vec!["a", "b", "c"]);
        assert!(validate_char_dict("a\nc\nb\n", "a\nb\nc\n").is_err());
        assert!(validate_char_dict("a\nb\n", "a\nb\nc\n").is_err());
        assert!(validate_char_dict("", "").is_err());
    }
}
