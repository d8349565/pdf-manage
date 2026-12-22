//! Fast pure-Rust image decoding (PNG + zero-overhead ZXRAW), geometric transforms,
//! adaptive scan quality enhancement (micro-deskew, illumination cleanup, denoise, sharpen).

use std::fs::File;
use std::io::{BufReader, Read};
use std::path::Path;

const MAX_PIXELS: usize = 80_000_000;

#[derive(Clone)]
pub struct RgbImage {
    pub width: usize,
    pub height: usize,
    /// Interleaved RGB bytes (length == width * height * 3).
    pub data: Vec<u8>,
}

#[derive(Clone)]
pub struct GrayImage {
    pub width: usize,
    pub height: usize,
    pub data: Vec<u8>,
}

impl RgbImage {
    pub fn to_gray(&self) -> GrayImage {
        let n = self.width * self.height;
        let mut out = Vec::with_capacity(n);
        for px in self.data.chunks_exact(3) {
            // Standard BT.601 integer luminance matching cv2.COLOR_RGB2GRAY
            let y = ((px[0] as u32 * 77 + px[1] as u32 * 150 + px[2] as u32 * 29 + 128) >> 8) as u8;
            out.push(y);
        }
        GrayImage {
            width: self.width,
            height: self.height,
            data: out,
        }
    }

    pub fn crop(&self, x0: usize, y0: usize, x1: usize, y1: usize) -> RgbImage {
        let x0 = x0.min(self.width);
        let y0 = y0.min(self.height);
        let x1 = x1.min(self.width).max(x0);
        let y1 = y1.min(self.height).max(y0);
        let w = x1 - x0;
        let h = y1 - y0;
        let mut data = vec![255u8; w * h * 3];
        for y in 0..h {
            let src_row = ((y0 + y) * self.width + x0) * 3;
            let dst_row = y * w * 3;
            data[dst_row..dst_row + w * 3].copy_from_slice(&self.data[src_row..src_row + w * 3]);
        }
        RgbImage {
            width: w,
            height: h,
            data,
        }
    }

    pub fn rotate_180(&self) -> RgbImage {
        let n = self.width * self.height;
        let mut data = vec![0u8; n * 3];
        for i in 0..n {
            let j = n - 1 - i;
            data[j * 3] = self.data[i * 3];
            data[j * 3 + 1] = self.data[i * 3 + 1];
            data[j * 3 + 2] = self.data[i * 3 + 2];
        }
        RgbImage {
            width: self.width,
            height: self.height,
            data,
        }
    }

    pub fn rotate_90_ccw(&self) -> RgbImage {
        let new_w = self.height;
        let new_h = self.width;
        let mut data = vec![0u8; new_w * new_h * 3];
        for y in 0..self.height {
            for x in 0..self.width {
                let nx = y;
                let ny = self.width - 1 - x;
                let si = (y * self.width + x) * 3;
                let di = (ny * new_w + nx) * 3;
                data[di] = self.data[si];
                data[di + 1] = self.data[si + 1];
                data[di + 2] = self.data[si + 2];
            }
        }
        RgbImage {
            width: new_w,
            height: new_h,
            data,
        }
    }
}

impl GrayImage {
    pub fn to_rgb(&self) -> RgbImage {
        let mut data = Vec::with_capacity(self.data.len() * 3);
        for &v in &self.data {
            data.push(v);
            data.push(v);
            data.push(v);
        }
        RgbImage {
            width: self.width,
            height: self.height,
            data,
        }
    }

    pub fn rotate_90_cw(&self) -> GrayImage {
        let new_w = self.height;
        let new_h = self.width;
        let mut data = vec![0u8; new_w * new_h];
        for y in 0..self.height {
            for x in 0..self.width {
                let nx = self.height - 1 - y;
                let ny = x;
                data[ny * new_w + nx] = self.data[y * self.width + x];
            }
        }
        GrayImage {
            width: new_w,
            height: new_h,
            data,
        }
    }

    pub fn transpose(&self) -> GrayImage {
        let mut data = vec![0u8; self.width * self.height];
        for y in 0..self.height {
            for x in 0..self.width {
                data[x * self.height + y] = self.data[y * self.width + x];
            }
        }
        GrayImage {
            width: self.height,
            height: self.width,
            data,
        }
    }
}

/// Load a local `.png` or `.zxraw` image file.
pub fn load_image(path: &Path) -> Result<RgbImage, String> {
    if !path.is_file() {
        return Err("Image file not found".into());
    }
    let ext = path
        .extension()
        .and_then(|e| e.to_str())
        .map(|s| s.to_ascii_lowercase())
        .unwrap_or_default();
    if ext == "zxraw" {
        return load_zxraw(path);
    }
    if ext == "png" {
        return load_png(path);
    }
    Err("Only local PNG or ZXRAW input is accepted".into())
}

fn load_zxraw(path: &Path) -> Result<RgbImage, String> {
    let mut file = File::open(path).map_err(|e| e.to_string())?;
    let mut hdr = [0u8; 13];
    file.read_exact(&mut hdr).map_err(|e| e.to_string())?;
    if &hdr[0..4] != b"ZXRW" {
        return Err("Invalid ZXRAW header".into());
    }
    let width = u32::from_le_bytes(hdr[4..8].try_into().unwrap()) as usize;
    let height = u32::from_le_bytes(hdr[8..12].try_into().unwrap()) as usize;
    let channels = hdr[12];
    let pixels = width
        .checked_mul(height)
        .ok_or_else(|| "Image size overflow".to_string())?;
    if pixels == 0 || pixels > MAX_PIXELS {
        return Err("Invalid ZXRAW dimensions".into());
    }
    match channels {
        3 => {
            let mut data = vec![0u8; pixels * 3];
            file.read_exact(&mut data).map_err(|e| e.to_string())?;
            Ok(RgbImage {
                width,
                height,
                data,
            })
        }
        1 => {
            let mut gray = vec![0u8; pixels];
            file.read_exact(&mut gray).map_err(|e| e.to_string())?;
            Ok(GrayImage {
                width,
                height,
                data: gray,
            }
            .to_rgb())
        }
        _ => Err("Unsupported ZXRAW channel count".into()),
    }
}

fn load_png(path: &Path) -> Result<RgbImage, String> {
    let file = File::open(path).map_err(|e| e.to_string())?;
    let mut decoder = png::Decoder::new(BufReader::new(file));
    decoder.set_transformations(png::Transformations::EXPAND | png::Transformations::STRIP_16);
    let mut reader = decoder.read_info().map_err(|e| e.to_string())?;
    let info = reader.info();
    let width = info.width as usize;
    let height = info.height as usize;
    let pixels = width
        .checked_mul(height)
        .ok_or_else(|| "PNG size overflow".to_string())?;
    if pixels == 0 || pixels > MAX_PIXELS {
        return Err("PNG dimensions out of range".into());
    }
    let mut buf = vec![0u8; reader.output_buffer_size().unwrap_or(pixels * 4)];
    let frame = reader.next_frame(&mut buf).map_err(|e| e.to_string())?;
    let bytes = &buf[..frame.buffer_size()];
    let mut rgb = Vec::with_capacity(pixels * 3);
    match frame.color_type {
        png::ColorType::Rgb => rgb.extend_from_slice(&bytes[..pixels * 3]),
        png::ColorType::Rgba => {
            for px in bytes[..pixels * 4].chunks_exact(4) {
                let a = px[3] as u32;
                let inv = 255 - a;
                rgb.push(((px[0] as u32 * a + 255 * inv + 127) / 255) as u8);
                rgb.push(((px[1] as u32 * a + 255 * inv + 127) / 255) as u8);
                rgb.push(((px[2] as u32 * a + 255 * inv + 127) / 255) as u8);
            }
        }
        png::ColorType::Grayscale => {
            for &g in &bytes[..pixels] {
                rgb.push(g);
                rgb.push(g);
                rgb.push(g);
            }
        }
        png::ColorType::GrayscaleAlpha => {
            for px in bytes[..pixels * 2].chunks_exact(2) {
                let a = px[1] as u32;
                let inv = 255 - a;
                let v = ((px[0] as u32 * a + 255 * inv + 127) / 255) as u8;
                rgb.push(v);
                rgb.push(v);
                rgb.push(v);
            }
        }
        _ => return Err("Unsupported PNG color format".into()),
    }
    Ok(RgbImage {
        width,
        height,
        data: rgb,
    })
}

/// Bilinear resize (area-like pre-averaging when downscaling > 2x for crisp anti-aliased strokes).
pub fn resize_rgb(img: &RgbImage, dst_w: usize, dst_h: usize) -> RgbImage {
    let dst_w = dst_w.max(1);
    let dst_h = dst_h.max(1);
    if img.width == dst_w && img.height == dst_h {
        return img.clone();
    }
    let scale_x = img.width as f32 / dst_w as f32;
    let scale_y = img.height as f32 / dst_h as f32;

    // Area averaging for significant downscale (> 1.8x) prevents thin stroke / decimal loss.
    if scale_x > 1.8 && scale_y > 1.8 {
        return resize_rgb_area(img, dst_w, dst_h);
    }

    let mut out = vec![0u8; dst_w * dst_h * 3];
    let x_map: Vec<(usize, usize, f32)> = (0..dst_w)
        .map(|x| {
            let sx = ((x as f32 + 0.5) * scale_x - 0.5).clamp(0.0, (img.width - 1) as f32);
            let x0 = sx.floor() as usize;
            let x1 = (x0 + 1).min(img.width - 1);
            (x0, x1, sx - x0 as f32)
        })
        .collect();

    for y in 0..dst_h {
        let sy = ((y as f32 + 0.5) * scale_y - 0.5).clamp(0.0, (img.height - 1) as f32);
        let y0 = sy.floor() as usize;
        let y1 = (y0 + 1).min(img.height - 1);
        let fy = sy - y0 as f32;
        let inv_fy = 1.0 - fy;
        let row0 = &img.data[y0 * img.width * 3..(y0 + 1) * img.width * 3];
        let row1 = &img.data[y1 * img.width * 3..(y1 + 1) * img.width * 3];
        let dst_row = &mut out[y * dst_w * 3..(y + 1) * dst_w * 3];

        for (x, &(x0, x1, fx)) in x_map.iter().enumerate() {
            let inv_fx = 1.0 - fx;
            let w00 = inv_fx * inv_fy;
            let w10 = fx * inv_fy;
            let w01 = inv_fx * fy;
            let w11 = fx * fy;
            let i0 = x0 * 3;
            let i1 = x1 * 3;
            let di = x * 3;
            for c in 0..3 {
                let v = row0[i0 + c] as f32 * w00
                    + row0[i1 + c] as f32 * w10
                    + row1[i0 + c] as f32 * w01
                    + row1[i1 + c] as f32 * w11;
                dst_row[di + c] = v.round().clamp(0.0, 255.0) as u8;
            }
        }
    }
    RgbImage {
        width: dst_w,
        height: dst_h,
        data: out,
    }
}

fn resize_rgb_area(img: &RgbImage, dst_w: usize, dst_h: usize) -> RgbImage {
    let mut out = vec![0u8; dst_w * dst_h * 3];
    let sx = img.width as f32 / dst_w as f32;
    let sy = img.height as f32 / dst_h as f32;
    for y in 0..dst_h {
        let y0 = (y as f32 * sy).floor() as usize;
        let y1 = (((y + 1) as f32 * sy).ceil() as usize).min(img.height).max(y0 + 1);
        for x in 0..dst_w {
            let x0 = (x as f32 * sx).floor() as usize;
            let x1 = (((x + 1) as f32 * sx).ceil() as usize).min(img.width).max(x0 + 1);
            let mut r = 0u32;
            let mut g = 0u32;
            let mut b = 0u32;
            let count = ((y1 - y0) * (x1 - x0)) as u32;
            for yy in y0..y1 {
                let base = yy * img.width * 3;
                for xx in x0..x1 {
                    let i = base + xx * 3;
                    r += img.data[i] as u32;
                    g += img.data[i + 1] as u32;
                    b += img.data[i + 2] as u32;
                }
            }
            let di = (y * dst_w + x) * 3;
            out[di] = ((r + count / 2) / count) as u8;
            out[di + 1] = ((g + count / 2) / count) as u8;
            out[di + 2] = ((b + count / 2) / count) as u8;
        }
    }
    RgbImage {
        width: dst_w,
        height: dst_h,
        data: out,
    }
}

/// Catmull-Rom bicubic resize for small text upscaling into recognition height=48.
pub fn resize_rgb_bicubic(img: &RgbImage, dst_w: usize, dst_h: usize) -> RgbImage {
    let dst_w = dst_w.max(1);
    let dst_h = dst_h.max(1);
    if img.width >= dst_w && img.height >= dst_h {
        return resize_rgb(img, dst_w, dst_h);
    }
    #[inline]
    fn cubic_weights(t: f32) -> [f32; 4] {
        let t2 = t * t;
        let t3 = t2 * t;
        [
            -0.5 * t3 + t2 - 0.5 * t,
            1.5 * t3 - 2.5 * t2 + 1.0,
            -1.5 * t3 + 2.0 * t2 + 0.5 * t,
            0.5 * t3 - 0.5 * t2,
        ]
    }
    let sx = img.width as f32 / dst_w as f32;
    let sy = img.height as f32 / dst_h as f32;
    let w_max = (img.width as isize) - 1;
    let h_max = (img.height as isize) - 1;
    let mut out = vec![0u8; dst_w * dst_h * 3];

    let x_pre: Vec<([usize; 4], [f32; 4])> = (0..dst_w)
        .map(|x| {
            let fx_pos = (x as f32 + 0.5) * sx - 0.5;
            let xi = fx_pos.floor() as isize;
            let t = fx_pos - xi as f32;
            let idxs = [
                (xi - 1).clamp(0, w_max) as usize,
                xi.clamp(0, w_max) as usize,
                (xi + 1).clamp(0, w_max) as usize,
                (xi + 2).clamp(0, w_max) as usize,
            ];
            (idxs, cubic_weights(t))
        })
        .collect();

    for y in 0..dst_h {
        let fy_pos = (y as f32 + 0.5) * sy - 0.5;
        let yi = fy_pos.floor() as isize;
        let wy = cubic_weights(fy_pos - yi as f32);
        let ys = [
            (yi - 1).clamp(0, h_max) as usize,
            yi.clamp(0, h_max) as usize,
            (yi + 1).clamp(0, h_max) as usize,
            (yi + 2).clamp(0, h_max) as usize,
        ];
        for (x, &(xs, wx)) in x_pre.iter().enumerate() {
            let mut acc = [0.0f32; 3];
            for ky in 0..4 {
                let row = ys[ky] * img.width * 3;
                let wky = wy[ky];
                for kx in 0..4 {
                    let w = wky * wx[kx];
                    let idx = row + xs[kx] * 3;
                    acc[0] += img.data[idx] as f32 * w;
                    acc[1] += img.data[idx + 1] as f32 * w;
                    acc[2] += img.data[idx + 2] as f32 * w;
                }
            }
            let di = (y * dst_w + x) * 3;
            out[di] = acc[0].round().clamp(0.0, 255.0) as u8;
            out[di + 1] = acc[1].round().clamp(0.0, 255.0) as u8;
            out[di + 2] = acc[2].round().clamp(0.0, 255.0) as u8;
        }
    }
    RgbImage {
        width: dst_w,
        height: dst_h,
        data: out,
    }
}

pub fn resize_gray_area(img: &GrayImage, dst_w: usize, dst_h: usize) -> GrayImage {
    let dst_w = dst_w.max(1);
    let dst_h = dst_h.max(1);
    if img.width == dst_w && img.height == dst_h {
        return img.clone();
    }
    let mut out = vec![0u8; dst_w * dst_h];
    let sx = img.width as f32 / dst_w as f32;
    let sy = img.height as f32 / dst_h as f32;
    for y in 0..dst_h {
        let y0 = (y as f32 * sy).floor() as usize;
        let y1 = (((y + 1) as f32 * sy).ceil() as usize).min(img.height).max(y0 + 1);
        for x in 0..dst_w {
            let x0 = (x as f32 * sx).floor() as usize;
            let x1 = (((x + 1) as f32 * sx).ceil() as usize).min(img.width).max(x0 + 1);
            let mut sum = 0u32;
            let cnt = ((y1 - y0) * (x1 - x0)) as u32;
            for yy in y0..y1 {
                let row = yy * img.width;
                for xx in x0..x1 {
                    sum += img.data[row + xx] as u32;
                }
            }
            out[y * dst_w + x] = ((sum + cnt / 2) / cnt) as u8;
        }
    }
    GrayImage {
        width: dst_w,
        height: dst_h,
        data: out,
    }
}

/// Solve 8x8 linear system for homography mapping dst quad (0,0),(w,0),(w,h),(0,h) -> src quad.
fn solve_homography_from_rect(w: f64, h: f64, dst: [[f64; 2]; 4]) -> Option<[f64; 9]> {
    let src = [[0.0, 0.0], [w, 0.0], [w, h], [0.0, h]];
    let mut a = [[0.0f64; 9]; 8];
    for i in 0..4 {
        let (x, y) = (src[i][0], src[i][1]);
        let (u, v) = (dst[i][0], dst[i][1]);
        a[2 * i] = [x, y, 1.0, 0.0, 0.0, 0.0, -u * x, -u * y, u];
        a[2 * i + 1] = [0.0, 0.0, 0.0, x, y, 1.0, -v * x, -v * y, v];
    }
    // Gaussian elimination with partial pivoting
    for col in 0..8 {
        let mut pivot = col;
        let mut max_val = a[col][col].abs();
        for row in (col + 1)..8 {
            if a[row][col].abs() > max_val {
                max_val = a[row][col].abs();
                pivot = row;
            }
        }
        if max_val < 1e-12 {
            return None;
        }
        a.swap(col, pivot);
        let div = a[col][col];
        for j in col..9 {
            a[col][j] /= div;
        }
        for row in 0..8 {
            if row != col {
                let factor = a[row][col];
                if factor != 0.0 {
                    for j in col..9 {
                        a[row][j] -= factor * a[col][j];
                    }
                }
            }
        }
    }
    Some([
        a[0][8], a[1][8], a[2][8], a[3][8], a[4][8], a[5][8], a[6][8], a[7][8], 1.0,
    ])
}

/// Perspective warp matching RapidOCR's `get_rotate_crop_image`.
pub fn warp_perspective_crop(img: &RgbImage, quad: [[f32; 2]; 4]) -> RgbImage {
    let dist = |p: [f32; 2], q: [f32; 2]| -> f32 {
        let dx = p[0] - q[0];
        let dy = p[1] - q[1];
        (dx * dx + dy * dy).sqrt()
    };
    let crop_w = dist(quad[0], quad[1]).max(dist(quad[2], quad[3])).round().max(1.0) as usize;
    let crop_h = dist(quad[0], quad[3]).max(dist(quad[1], quad[2])).round().max(1.0) as usize;

    let dst = [
        [quad[0][0] as f64, quad[0][1] as f64],
        [quad[1][0] as f64, quad[1][1] as f64],
        [quad[2][0] as f64, quad[2][1] as f64],
        [quad[3][0] as f64, quad[3][1] as f64],
    ];
    let hmat = match solve_homography_from_rect(crop_w as f64, crop_h as f64, dst) {
        Some(m) => m,
        None => {
            let x0 = quad.iter().map(|p| p[0]).fold(f32::INFINITY, f32::min).max(0.0) as usize;
            let y0 = quad.iter().map(|p| p[1]).fold(f32::INFINITY, f32::min).max(0.0) as usize;
            let x1 = quad.iter().map(|p| p[0]).fold(0.0f32, f32::max).ceil() as usize;
            let y1 = quad.iter().map(|p| p[1]).fold(0.0f32, f32::max).ceil() as usize;
            return img.crop(x0, y0, x1.max(x0 + 1), y1.max(y0 + 1));
        }
    };

    let mut out = vec![255u8; crop_w * crop_h * 3];
    let max_x = (img.width - 1) as f64;
    let max_y = (img.height - 1) as f64;

    for y in 0..crop_h {
        let yf = y as f64;
        for x in 0..crop_w {
            let xf = x as f64;
            let denom = hmat[6] * xf + hmat[7] * yf + hmat[8];
            if denom.abs() < 1e-9 {
                continue;
            }
            let sx = ((hmat[0] * xf + hmat[1] * yf + hmat[2]) / denom).clamp(0.0, max_x);
            let sy = ((hmat[3] * xf + hmat[4] * yf + hmat[5]) / denom).clamp(0.0, max_y);
            let x0 = sx.floor() as usize;
            let y0 = sy.floor() as usize;
            let x1 = (x0 + 1).min(img.width - 1);
            let y1 = (y0 + 1).min(img.height - 1);
            let fx = (sx - x0 as f64) as f32;
            let fy = (sy - y0 as f64) as f32;
            let w00 = (1.0 - fx) * (1.0 - fy);
            let w10 = fx * (1.0 - fy);
            let w01 = (1.0 - fx) * fy;
            let w11 = fx * fy;
            let i00 = (y0 * img.width + x0) * 3;
            let i10 = (y0 * img.width + x1) * 3;
            let i01 = (y1 * img.width + x0) * 3;
            let i11 = (y1 * img.width + x1) * 3;
            let di = (y * crop_w + x) * 3;
            for c in 0..3 {
                let v = img.data[i00 + c] as f32 * w00
                    + img.data[i10 + c] as f32 * w10
                    + img.data[i01 + c] as f32 * w01
                    + img.data[i11 + c] as f32 * w11;
                out[di + c] = v.round().clamp(0.0, 255.0) as u8;
            }
        }
    }

    let cropped = RgbImage {
        width: crop_w,
        height: crop_h,
        data: out,
    };
    if (crop_h as f32) / (crop_w.max(1) as f32) >= 1.5 {
        cropped.rotate_90_ccw()
    } else {
        cropped
    }
}

/// Optional reversible rotation applied during OCR preprocessing to straighten skewed scans.
/// Uses an expanded canvas (`work_w x work_h`) so page corners are never clipped.
#[derive(Clone, Copy, Debug)]
pub struct DeskewTransform {
    pub active: bool,
    pub orig_cx: f32,
    pub orig_cy: f32,
    pub work_cx: f32,
    pub work_cy: f32,
    pub work_w: usize,
    pub work_h: usize,
    pub cos_a: f32,
    pub sin_a: f32,
    pub orig_w: f32,
    pub orig_h: f32,
}

/// Cap expanded deskew canvas memory on extreme long-strip scans (e.g. 80000x500).
/// Normal pages (up to 40M pixels at <= 10 deg) stay well under both limits.
const MAX_DESKEW_PIXELS: u64 = 48_000_000;
const MAX_DESKEW_AREA_RATIO: u64 = 3;

impl DeskewTransform {
    pub fn identity(w: usize, h: usize) -> Self {
        Self {
            active: false,
            orig_cx: w as f32 * 0.5,
            orig_cy: h as f32 * 0.5,
            work_cx: w as f32 * 0.5,
            work_cy: h as f32 * 0.5,
            work_w: w,
            work_h: h,
            cos_a: 1.0,
            sin_a: 0.0,
            orig_w: w as f32,
            orig_h: h as f32,
        }
    }

    pub fn try_from_angle(w: usize, h: usize, angle_deg: f32) -> Option<Self> {
        if w == 0 || h == 0 || !angle_deg.is_finite() {
            return None;
        }
        let rad = (angle_deg as f64).to_radians();
        let cos_a = rad.cos();
        let sin_a = rad.sin();
        let work_w_f = (w as f64 * cos_a.abs() + h as f64 * sin_a.abs()).ceil();
        let work_h_f = (w as f64 * sin_a.abs() + h as f64 * cos_a.abs()).ceil();
        if !work_w_f.is_finite()
            || !work_h_f.is_finite()
            || work_w_f > usize::MAX as f64
            || work_h_f > usize::MAX as f64
        {
            return None;
        }
        let work_w = (work_w_f as usize).max(w);
        let work_h = (work_h_f as usize).max(h);
        let work_pixels = (work_w as u64).checked_mul(work_h as u64)?;
        let orig_pixels = (w as u64).checked_mul(h as u64)?.max(1);
        if work_pixels > MAX_DESKEW_PIXELS
            || work_pixels > orig_pixels.saturating_mul(MAX_DESKEW_AREA_RATIO)
        {
            return None;
        }
        Some(Self {
            active: true,
            orig_cx: w as f32 * 0.5,
            orig_cy: h as f32 * 0.5,
            work_cx: work_w as f32 * 0.5,
            work_cy: work_h as f32 * 0.5,
            work_w,
            work_h,
            cos_a: cos_a as f32,
            sin_a: sin_a as f32,
            orig_w: w as f32,
            orig_h: h as f32,
        })
    }

    /// Map a point from the original image into the expanded deskewed working image.
    #[cfg(test)]
    #[inline]
    pub fn forward_point(&self, ox: f32, oy: f32) -> [f32; 2] {
        if !self.active {
            return [ox, oy];
        }
        let dx = ox - self.orig_cx;
        let dy = oy - self.orig_cy;
        let wx = self.work_cx + dx * self.cos_a + dy * self.sin_a;
        let wy = self.work_cy - dx * self.sin_a + dy * self.cos_a;
        [wx, wy]
    }

    /// Map a point from the deskewed working image back to the original image coordinates.
    #[inline]
    pub fn inverse_point(&self, x: f32, y: f32) -> [f32; 2] {
        if !self.active {
            return [x.clamp(0.0, self.orig_w), y.clamp(0.0, self.orig_h)];
        }
        let dx = x - self.work_cx;
        let dy = y - self.work_cy;
        // Forward rotated by -theta: x' = work_cx + dx*cos + dy*sin, y' = work_cy - dx*sin + dy*cos
        // Inverse rotates by +theta around original center:
        let ox = self.orig_cx + dx * self.cos_a - dy * self.sin_a;
        let oy = self.orig_cy + dx * self.sin_a + dy * self.cos_a;
        [ox.clamp(0.0, self.orig_w), oy.clamp(0.0, self.orig_h)]
    }
}

pub struct PreprocessedPage {
    pub(crate) decimal_candidates: Vec<crate::decimal::Candidate>,
    /// Working image for detection & recognition (may be cleaned / deskewed).
    pub working: RgbImage,
    /// Exact inverse transform from `working` coordinates back to original page coordinates.
    pub deskew: DeskewTransform,
    /// Tight ink region of interest inside `working`: (x0, y0, x1, y1).
    pub ink_roi: (usize, usize, usize, usize),
    /// Estimated median text-line height in pixels (used for adaptive DBNet resolution).
    pub median_line_height: f32,
    /// Whether the scan was detected as blurry/low-DPI or low-contrast.
    pub enhanced: bool,
}

/// Fast adaptive preprocessing:
/// - Clean crisp scans: skips heavy pixel filters (< 2 ms telemetry + ink ROI + deskew check).
/// - Skewed scans (0.6..10 deg): micro-deskews working image and records exact inverse transform.
/// - Faint/shadowed/noisy/blurry scans: background division, speckle denoise, gentle unsharp mask.
pub fn preprocess_for_ocr(orig: &RgbImage, allow_deskew: bool) -> PreprocessedPage {
    let w = orig.width;
    let h = orig.height;
    let mut working = orig.clone();
    let mut enhanced = false;

    // 1. Fast grayscale telemetry on a small proxy (max_side <= 560)
    let gray_full = orig.to_gray();
    let max_dim = w.max(h);
    let proxy_scale = if max_dim > 560 {
        560.0 / max_dim as f32
    } else {
        1.0
    };
    let pw = ((w as f32 * proxy_scale).round() as usize).max(16);
    let ph = ((h as f32 * proxy_scale).round() as usize).max(16);
    let proxy = resize_gray_area(&gray_full, pw, ph);

    let mut hist = [0u32; 256];
    for &v in &proxy.data {
        hist[v as usize] += 1;
    }
    let total = proxy.data.len() as u32;
    let p02 = percentile(&hist, total, 0.02);
    let p90 = percentile(&hist, total, 0.90);
    let contrast = p90.saturating_sub(p02);

    // Measure local background unevenness across an 8x8 block grid.
    let bg_range = local_background_range(&proxy);
    // Measure isolated salt-and-pepper speckle noise on full-res sampled stride.
    let speckle_ratio = estimate_speckle_ratio(&gray_full);
    // Measure edge sharpness on dark strokes.
    let sharpness = estimate_stroke_sharpness(&gray_full, p90);

    // 2. Impulse-only adaptive speckle removal (only touches true isolated spikes;
    //    never erodes 1px comma tails, decimal points, or thin CJK strokes).
    if speckle_ratio > 0.0018 {
        working = impulse_denoise_rgb(&working);
        enhanced = true;
    }

    // 3. Adaptive illumination & faint-ink normalization (only for low-contrast / shadowed scans).
    let needs_illum = bg_range >= 26 || p90 < 222 || (contrast > 10 && contrast < 145);
    if needs_illum {
        normalize_illumination_rgb(&mut working);
        enhanced = true;
    }

    // 4. Gentle unsharp mask ONLY on severely blurry low-DPI scans (keeps full-width punctuation intact).
    if sharpness > 0.0 && sharpness < 16.0 && speckle_ratio <= 0.004 {
        unsharp_mask_rgb(&mut working, 0.25);
        enhanced = true;
    }

    // 5. Fast micro-deskew on a fresh binary ink proxy (only for tilted pages 0.6..10 deg).
    let mut deskew = DeskewTransform::identity(w, h);
    let work_gray = if enhanced {
        working.to_gray()
    } else {
        gray_full
    };
    if allow_deskew && w >= 400 && h >= 400 {
        if let Some(angle_deg) = detect_micro_skew(&work_gray) {
            if let Some(tf) = DeskewTransform::try_from_angle(w, h, angle_deg) {
                deskew = tf;
                working = rotate_rgb_white(&working, deskew);
                enhanced = true;
            }
        }
    }

    // 6. Compute tight ink ROI & estimate median text-line height for adaptive DBNet resolution.
    let final_gray = if deskew.active {
        working.to_gray()
    } else {
        work_gray
    };
    let (ink_roi, median_line_height) = analyze_ink_geometry(&final_gray);

    PreprocessedPage {
        decimal_candidates: crate::decimal::candidates(&final_gray),
        working,
        deskew,
        ink_roi,
        median_line_height,
        enhanced,
    }
}

fn percentile(hist: &[u32; 256], total: u32, q: f32) -> u8 {
    let target = (total as f32 * q) as u32;
    let mut acc = 0u32;
    for (v, &c) in hist.iter().enumerate() {
        acc += c;
        if acc >= target {
            return v as u8;
        }
    }
    255
}

fn local_background_range(proxy: &GrayImage) -> u8 {
    let cols = 8usize;
    let rows = 8usize;
    if proxy.width < cols * 4 || proxy.height < rows * 4 {
        return 0;
    }
    let mut lo = 255u8;
    let mut hi = 0u8;
    for r in 0..rows {
        let y0 = r * proxy.height / rows;
        let y1 = (r + 1) * proxy.height / rows;
        for c in 0..cols {
            let x0 = c * proxy.width / cols;
            let x1 = (c + 1) * proxy.width / cols;
            let mut h = [0u32; 256];
            let mut cnt = 0u32;
            for y in y0..y1 {
                let row = y * proxy.width;
                for x in x0..x1 {
                    h[proxy.data[row + x] as usize] += 1;
                    cnt += 1;
                }
            }
            if cnt > 0 {
                let p85 = percentile(&h, cnt, 0.85);
                lo = lo.min(p85);
                hi = hi.max(p85);
            }
        }
    }
    hi.saturating_sub(lo)
}

fn estimate_speckle_ratio(gray: &GrayImage) -> f32 {
    if gray.width < 16 || gray.height < 16 {
        return 0.0;
    }
    let step = ((gray.width.max(gray.height)) / 400).max(1);
    let mut spikes = 0u32;
    let mut checked = 0u32;
    let mut y = 2;
    while y + 2 < gray.height {
        let mut x = 2;
        while x + 2 < gray.width {
            let c = gray.data[y * gray.width + x] as i32;
            let n1 = gray.data[(y - 1) * gray.width + x] as i32;
            let n2 = gray.data[(y + 1) * gray.width + x] as i32;
            let n3 = gray.data[y * gray.width + (x - 1)] as i32;
            let n4 = gray.data[y * gray.width + (x + 1)] as i32;
            let avg = (n1 + n2 + n3 + n4) / 4;
            let spread = n1.max(n2).max(n3).max(n4) - n1.min(n2).min(n3).min(n4);
            if spread < 35 && (c - avg).abs() > 55 {
                spikes += 1;
            }
            checked += 1;
            x += step;
        }
        y += step;
    }
    if checked == 0 {
        0.0
    } else {
        spikes as f32 / checked as f32
    }
}

fn estimate_stroke_sharpness(gray: &GrayImage, bg: u8) -> f32 {
    if gray.width < 16 || gray.height < 16 {
        return 0.0;
    }
    let thresh = bg.saturating_sub(30);
    let step = ((gray.width.max(gray.height)) / 500).max(1);
    let mut grad_sum = 0.0f64;
    let mut count = 0u64;
    let mut y = 1;
    while y + 1 < gray.height {
        let mut x = 1;
        while x + 1 < gray.width {
            let c = gray.data[y * gray.width + x];
            if c < thresh {
                let gx = (gray.data[y * gray.width + x + 1] as i32
                    - gray.data[y * gray.width + x - 1] as i32)
                    .abs();
                let gy = (gray.data[(y + 1) * gray.width + x] as i32
                    - gray.data[(y - 1) * gray.width + x] as i32)
                    .abs();
                grad_sum += (gx + gy) as f64;
                count += 1;
            }
            x += step;
        }
        y += step;
    }
    if count < 50 {
        0.0
    } else {
        (grad_sum / count as f64) as f32
    }
}

#[inline]
fn rgb_lum_sum(data: &[u8], w: usize, x: usize, y: usize) -> i32 {
    let i = (y * w + x) * 3;
    data[i] as i32 + data[i + 1] as i32 + data[i + 2] as i32
}

/// Returns true if an isolated dark 1px dot sits strictly on the baseline between two
/// closely flanking multi-pixel text strokes (e.g. a tiny 1px decimal point in `12.34`),
/// with white space directly above it and no strokes extending below the baseline.
/// Random salt-and-pepper dust in wide inter-character gaps, open background, or mid-character
/// heights is NOT protected and gets denoised cleanly.
fn near_text_stroke_punctuation(img: &RgbImage, x: usize, y: usize, bg_lum: i32) -> bool {
    let w = img.width;
    let h = img.height;
    let ink_thresh = bg_lum - 120;
    if ink_thresh <= 0 {
        return false;
    }
    let is_connected_stroke = |px: usize, py: usize| -> bool {
        if rgb_lum_sum(&img.data, w, px, py) >= ink_thresh {
            return false;
        }
        (px > 0 && rgb_lum_sum(&img.data, w, px - 1, py) < ink_thresh)
            || (px + 1 < w && rgb_lum_sum(&img.data, w, px + 1, py) < ink_thresh)
            || (py > 0 && rgb_lum_sum(&img.data, w, px, py - 1) < ink_thresh)
            || (py + 1 < h && rgb_lum_sum(&img.data, w, px, py + 1) < ink_thresh)
    };

    // Directly above a true decimal point is clean background space (not an overhanging stroke).
    let ay0 = y.saturating_sub(4);
    let ay1 = y.saturating_sub(2);
    let ax0 = x.saturating_sub(1);
    let ax1 = (x + 1).min(w - 1);
    if y >= 2 {
        for ny in ay0..=ay1 {
            for nx in ax0..=ax1 {
                if is_connected_stroke(nx, ny) {
                    return false;
                }
            }
        }
    }

    // Real 1px decimal points sit at the bottom baseline of tiny text; strokes do not continue below them.
    let by0 = (y + 2).min(h - 1);
    let by1 = (y + 3).min(h - 1);
    // Check the same width above and below the baseline, including wide leading dots.
    const REACH: usize = 7;
    let bx0 = x.saturating_sub(REACH);
    let bx1 = (x + REACH).min(w - 1);
    if y + 2 < h {
        let mut below_strokes = 0u32;
        for ny in by0..=by1 {
            for nx in bx0..=bx1 {
                if is_connected_stroke(nx, ny) {
                    below_strokes += 1;
                    if below_strokes >= 2 {
                        return false;
                    }
                }
            }
        }
    }

    // Check baseline-aligned connected strokes flanking the dot (`12.34`, wider-spaced `12 . 34`)
    // OR directly to its right with open left margin (leading decimal `.50`).
    let y0 = y.saturating_sub(5);
    let y1 = y;
    let mut left_strokes = 0u32;
    let mut right_strokes = 0u32;
    let mut left_base = 0u32;
    let mut right_base = 0u32;
    let mut left_upper = 0u32;
    let mut right_upper = 0u32;

    for ny in y0..=y1 {
        let dy = ny as isize - y as isize;
        for nx in bx0..=bx1 {
            let dx = nx as isize - x as isize;
            if dx.abs() <= 1 {
                continue;
            }
            if !is_connected_stroke(nx, ny) {
                continue;
            }
            if dx <= -2 {
                left_strokes += 1;
                if dy >= -1 {
                    left_base += 1;
                } else {
                    left_upper += 1;
                }
            } else if dx >= 2 {
                right_strokes += 1;
                if dy >= -1 {
                    right_base += 1;
                } else {
                    right_upper += 1;
                }
            }
        }
    }
    let flanked_decimal = left_strokes >= 2
        && right_strokes >= 2
        && (left_base >= 1 || right_base >= 1)
        && (left_upper >= 1 || right_upper >= 1);
    let leading_decimal = left_strokes == 0 && right_base >= 1 && right_upper >= 2;
    flanked_decimal || leading_decimal
}

/// Impulse-only adaptive filter: replaces ONLY isolated salt-and-pepper noise pixels
/// whose 4-neighbors agree with each other while differing strongly from the center pixel.
/// Preserves 1px decimal points, comma tails, and thin CJK strokes untouched.
fn impulse_denoise_rgb(img: &RgbImage) -> RgbImage {
    let w = img.width;
    let h = img.height;
    let mut out = img.data.clone();
    if w < 3 || h < 3 {
        return RgbImage {
            width: w,
            height: h,
            data: out,
        };
    }
    for y in 1..(h - 1) {
        let r_prev = (y - 1) * w;
        let r_curr = y * w;
        let r_next = (y + 1) * w;
        for x in 1..(w - 1) {
            let ic = (r_curr + x) * 3;
            let i1 = (r_prev + x) * 3;
            let i2 = (r_next + x) * 3;
            let i3 = (r_curr + x - 1) * 3;
            let i4 = (r_curr + x + 1) * 3;
            // Fast luminance test first
            let lc = img.data[ic] as i32 + img.data[ic + 1] as i32 + img.data[ic + 2] as i32;
            let l1 = img.data[i1] as i32 + img.data[i1 + 1] as i32 + img.data[i1 + 2] as i32;
            let l2 = img.data[i2] as i32 + img.data[i2 + 1] as i32 + img.data[i2 + 2] as i32;
            let l3 = img.data[i3] as i32 + img.data[i3 + 1] as i32 + img.data[i3 + 2] as i32;
            let l4 = img.data[i4] as i32 + img.data[i4 + 1] as i32 + img.data[i4 + 2] as i32;
            let l_min = l1.min(l2).min(l3).min(l4);
            let l_max = l1.max(l2).max(l3).max(l4);
            let l_avg = (l1 + l2 + l3 + l4) / 4;
            // Only replace isolated impulse spikes (4-neighbors mutually close, center far away)
            if (l_max - l_min) < 135 && (lc - l_avg).abs() > 140 {
                // Also verify diagonal neighbors don't connect a real thin stroke (e.g. comma/slash)
                let d1 = (r_prev + x - 1) * 3;
                let d2 = (r_prev + x + 1) * 3;
                let d3 = (r_next + x - 1) * 3;
                let d4 = (r_next + x + 1) * 3;
                let mut same_diag = 0u8;
                for di in [d1, d2, d3, d4] {
                    let ld = img.data[di] as i32 + img.data[di + 1] as i32 + img.data[di + 2] as i32;
                    if (ld - lc).abs() < 90 {
                        same_diag += 1;
                    }
                }
                if same_diag == 0 {
                    // Never erase a dark 1px decimal point / period sitting on a real text baseline.
                    if lc < l_avg && near_text_stroke_punctuation(img, x, y, l_avg) {
                        continue;
                    }
                    for c in 0..3 {
                        out[ic + c] = ((img.data[i1 + c] as u16
                            + img.data[i2 + c] as u16
                            + img.data[i3 + c] as u16
                            + img.data[i4 + c] as u16
                            + 2)
                            / 4) as u8;
                    }
                }
            }
        }
    }
    RgbImage {
        width: w,
        height: h,
        data: out,
    }
}

/// Fast illumination background normalization via 16x16 smooth local-background grid division
/// followed by gentle contrast expansion so faint ink and tiny decimals become crisp.
fn normalize_illumination_rgb(img: &mut RgbImage) {
    let w = img.width;
    let h = img.height;
    let gx = 16usize;
    let gy = 16usize;
    let mut bg = vec![[240.0f32; 3]; gx * gy];
    for r in 0..gy {
        let y0 = r * h / gy;
        let y1 = ((r + 1) * h / gy).max(y0 + 1);
        for c in 0..gx {
            let x0 = c * w / gx;
            let x1 = ((c + 1) * w / gx).max(x0 + 1);
            let mut hists = [[0u32; 256]; 3];
            let mut cnt = 0u32;
            let step_y = ((y1 - y0) / 24).max(1);
            let step_x = ((x1 - x0) / 24).max(1);
            let mut y = y0;
            while y < y1 {
                let row = y * w * 3;
                let mut x = x0;
                while x < x1 {
                    let i = row + x * 3;
                    hists[0][img.data[i] as usize] += 1;
                    hists[1][img.data[i + 1] as usize] += 1;
                    hists[2][img.data[i + 2] as usize] += 1;
                    cnt += 1;
                    x += step_x;
                }
                y += step_y;
            }
            if cnt > 0 {
                for ch in 0..3 {
                    bg[r * gx + c][ch] = (percentile(&hists[ch], cnt, 0.85) as f32).max(40.0);
                }
            }
        }
    }

    // Divide out local background and measure post-division ink floor for gentle stretch.
    let mut norm_hist = [0u32; 256];
    let mut norm_cnt = 0u32;
    let step_sample = (w * h / 60_000).max(1);

    for y in 0..h {
        let fy = ((y as f32 + 0.5) * gy as f32 / h as f32 - 0.5).clamp(0.0, (gy - 1) as f32);
        let r0 = fy.floor() as usize;
        let r1 = (r0 + 1).min(gy - 1);
        let wy = fy - r0 as f32;
        for x in 0..w {
            let fx = ((x as f32 + 0.5) * gx as f32 / w as f32 - 0.5).clamp(0.0, (gx - 1) as f32);
            let c0 = fx.floor() as usize;
            let c1 = (c0 + 1).min(gx - 1);
            let wx = fx - c0 as f32;
            let b00 = bg[r0 * gx + c0];
            let b10 = bg[r0 * gx + c1];
            let b01 = bg[r1 * gx + c0];
            let b11 = bg[r1 * gx + c1];
            let i = (y * w + x) * 3;
            let mut lum = 0u32;
            for ch in 0..3 {
                let b = (b00[ch] * (1.0 - wx) + b10[ch] * wx) * (1.0 - wy)
                    + (b01[ch] * (1.0 - wx) + b11[ch] * wx) * wy;
                let v = ((img.data[i + ch] as f32 / b) * 255.0).clamp(0.0, 255.0) as u8;
                img.data[i + ch] = v;
                lum += v as u32;
            }
            if (y * w + x) % step_sample == 0 {
                norm_hist[(lum / 3) as usize] += 1;
                norm_cnt += 1;
            }
        }
    }

    // Gentle contrast stretch when ink is still faint after background normalization.
    let ink_p01 = percentile(&norm_hist, norm_cnt.max(1), 0.008) as f32;
    let bg_p85 = percentile(&norm_hist, norm_cnt.max(1), 0.85) as f32;
    if bg_p85 - ink_p01 > 12.0 && ink_p01 > 75.0 {
        let lo = (ink_p01 - 24.0).max(0.0);
        let hi = (bg_p85 - 2.0).max(lo + 25.0);
        let inv = 255.0 / (hi - lo);
        let mut lut = [0u8; 256];
        for (v, slot) in lut.iter_mut().enumerate() {
            *slot = (((v as f32 - lo) * inv).clamp(0.0, 255.0)) as u8;
        }
        for px in img.data.iter_mut() {
            *px = lut[*px as usize];
        }
    }
}

pub fn unsharp_mask_rgb(img: &mut RgbImage, amount: f32) {
    let w = img.width;
    let h = img.height;
    if w < 3 || h < 3 {
        return;
    }
    let src = img.data.clone();
    for y in 1..(h - 1) {
        for x in 1..(w - 1) {
            let idx = (y * w + x) * 3;
            for c in 0..3 {
                let center = src[idx + c] as f32;
                let blur = (src[((y - 1) * w + (x - 1)) * 3 + c] as f32
                    + 2.0 * src[((y - 1) * w + x) * 3 + c] as f32
                    + src[((y - 1) * w + (x + 1)) * 3 + c] as f32
                    + 2.0 * src[(y * w + (x - 1)) * 3 + c] as f32
                    + 4.0 * center
                    + 2.0 * src[(y * w + (x + 1)) * 3 + c] as f32
                    + src[((y + 1) * w + (x - 1)) * 3 + c] as f32
                    + 2.0 * src[((y + 1) * w + x) * 3 + c] as f32
                    + src[((y + 1) * w + (x + 1)) * 3 + c] as f32)
                    * (1.0 / 16.0);
                let sharp = center + amount * (center - blur);
                img.data[idx + c] = sharp.round().clamp(0.0, 255.0) as u8;
            }
        }
    }
}

/// Detect small page skew (0.6..10 deg) using horizontal projection variance maximization.
fn detect_micro_skew(gray: &GrayImage) -> Option<f32> {
    let max_dim = gray.width.max(gray.height);
    let scale = (420.0 / max_dim as f32).min(1.0);
    let sw = ((gray.width as f32 * scale).round() as usize).max(32);
    let sh = ((gray.height as f32 * scale).round() as usize).max(32);
    let small = resize_gray_area(gray, sw, sh);

    let thresh = otsu_threshold(&small.data).min(230);
    let mut points: Vec<(f32, f32)> = Vec::new();
    let cx = sw as f32 * 0.5;
    let cy = sh as f32 * 0.5;
    for y in 2..(sh - 2) {
        let row = y * sw;
        for x in 2..(sw - 2) {
            if small.data[row + x] < thresh {
                points.push((x as f32 - cx, y as f32 - cy));
            }
        }
    }
    if points.len() < 120 || points.len() > (sw * sh) / 2 {
        return None;
    }

    let score_angle = |deg: f32| -> f64 {
        let rad = deg.to_radians();
        let s = rad.sin();
        let c = rad.cos();
        let bins = sh + 80;
        let half = (bins / 2) as f32;
        let mut hist = vec![0u32; bins];
        for &(dx, dy) in &points {
            let y_rot = (-dx * s + dy * c + half).round() as isize;
            if y_rot >= 0 && (y_rot as usize) < bins {
                hist[y_rot as usize] += 1;
            }
        }
        // Horizontal line sharpness = sum of squared first differences of row projection!
        let mut energy = 0.0f64;
        for pair in hist.windows(2) {
            let d = pair[1] as f64 - pair[0] as f64;
            energy += d * d;
        }
        energy
    };

    let base_score = score_angle(0.0);
    if base_score <= 1.0 {
        return None;
    }
    let mut best_deg = 0.0f32;
    let mut best_score = base_score;
    // Coarse sweep -9..+9 step 1.0
    for step in -9..=9 {
        if step == 0 {
            continue;
        }
        let deg = step as f32;
        let sc = score_angle(deg);
        if sc > best_score {
            best_score = sc;
            best_deg = deg;
        }
    }
    // Fine sweep around best_deg ± 1.0 step 0.25
    let center = best_deg;
    for k in -4..=4 {
        let deg = center + k as f32 * 0.25;
        let sc = score_angle(deg);
        if sc > best_score {
            best_score = sc;
            best_deg = deg;
        }
    }
    // Require clear angle and strong sharpness improvement over upright 0 deg.
    if best_deg.abs() >= 0.6 && best_score >= base_score * 1.22 {
        Some(best_deg)
    } else {
        None
    }
}

fn rotate_rgb_white(img: &RgbImage, tf: DeskewTransform) -> RgbImage {
    let src_w = img.width;
    let src_h = img.height;
    let dst_w = tf.work_w;
    let dst_h = tf.work_h;
    let mut out = vec![255u8; dst_w * dst_h * 3];
    let max_x = (src_w - 1) as f32;
    let max_y = (src_h - 1) as f32;
    for y in 0..dst_h {
        let dy = y as f32 - tf.work_cy;
        for x in 0..dst_w {
            let dx = x as f32 - tf.work_cx;
            // Sample from original image at inverse_point(x, y)
            let sx = tf.orig_cx + dx * tf.cos_a - dy * tf.sin_a;
            let sy = tf.orig_cy + dx * tf.sin_a + dy * tf.cos_a;
            if sx < 0.0 || sy < 0.0 || sx > max_x || sy > max_y {
                continue;
            }
            let x0 = sx.floor() as usize;
            let y0 = sy.floor() as usize;
            let x1 = (x0 + 1).min(src_w - 1);
            let y1 = (y0 + 1).min(src_h - 1);
            let fx = sx - x0 as f32;
            let fy = sy - y0 as f32;
            let w00 = (1.0 - fx) * (1.0 - fy);
            let w10 = fx * (1.0 - fy);
            let w01 = (1.0 - fx) * fy;
            let w11 = fx * fy;
            let i00 = (y0 * src_w + x0) * 3;
            let i10 = (y0 * src_w + x1) * 3;
            let i01 = (y1 * src_w + x0) * 3;
            let i11 = (y1 * src_w + x1) * 3;
            let di = (y * dst_w + x) * 3;
            for c in 0..3 {
                let v = img.data[i00 + c] as f32 * w00
                    + img.data[i10 + c] as f32 * w10
                    + img.data[i01 + c] as f32 * w01
                    + img.data[i11 + c] as f32 * w11;
                out[di + c] = v.round().clamp(0.0, 255.0) as u8;
            }
        }
    }
    RgbImage {
        width: dst_w,
        height: dst_h,
        data: out,
    }
}

/// Find tight ink ROI (with safe margins) and estimate median text-line height for adaptive det sizing.
fn analyze_ink_geometry(gray: &GrayImage) -> ((usize, usize, usize, usize), f32) {
    let w = gray.width;
    let h = gray.height;
    let mut hist = [0u32; 256];
    let step = ((w * h) / 100_000).max(1);
    let mut cnt = 0u32;
    let mut idx = 0;
    while idx < gray.data.len() {
        hist[gray.data[idx] as usize] += 1;
        cnt += 1;
        idx += step;
    }
    let bg = percentile(&hist, cnt.max(1), 0.90);
    let ink_thresh = bg.saturating_sub(28).min(225);

    let mut row_counts = vec![0u32; h];
    let mut min_x = w;
    let mut max_x = 0usize;
    let mut min_y = h;
    let mut max_y = 0usize;

    // Scan at stride 2 for speed (< 1ms on 4MP image), ignoring isolated 1-pixel noise specks.
    let sx = if w > 1200 { 2 } else { 1 };
    let mut col_counts = vec![0u32; w];
    for y in 0..h {
        let row = y * w;
        let mut r_ink = 0u32;
        let mut x = 0;
        while x < w {
            if gray.data[row + x] < ink_thresh {
                // Require at least one adjacent dark pixel so isolated speckles don't expand ROI.
                let neighbor_dark = (x + 1 < w && gray.data[row + x + 1] < ink_thresh)
                    || (y + 1 < h && gray.data[(y + 1) * w + x] < ink_thresh);
                if neighbor_dark {
                    r_ink += 1;
                    col_counts[x] += 1;
                }
            }
            x += sx;
        }
        row_counts[y] = r_ink;
    }

    let min_row_ink = if sx == 2 { 3 } else { 5 };
    for (y, &c) in row_counts.iter().enumerate() {
        if c >= min_row_ink {
            if y < min_y {
                min_y = y;
            }
            if y > max_y {
                max_y = y;
            }
        }
    }
    for (x, &c) in col_counts.iter().enumerate() {
        if c >= 2 {
            if x < min_x {
                min_x = x;
            }
            if x > max_x {
                max_x = x;
            }
        }
    }

    // Estimate median horizontal band height to detect small print (4.5-8pt).
    let mut heights: Vec<f32> = Vec::new();
    let mut in_run = false;
    let mut run_start = 0usize;
    for (y, &c) in row_counts.iter().enumerate() {
        if c >= min_row_ink {
            if !in_run {
                in_run = true;
                run_start = y;
            }
        } else if in_run {
            let rh = y - run_start;
            if (6..=120).contains(&rh) {
                heights.push(rh as f32);
            }
            in_run = false;
        }
    }
    if in_run {
        let rh = h - run_start;
        if (6..=120).contains(&rh) {
            heights.push(rh as f32);
        }
    }
    heights.sort_by(|a, b| a.total_cmp(b));
    let median_h = if heights.is_empty() {
        24.0
    } else {
        heights[heights.len() / 2]
    };

    if min_x >= max_x || min_y >= max_y {
        return ((0, 0, w, h), median_h);
    }
    // Generous padding around ink bounds so DBNet boundary context is fully preserved.
    let pad = (w.max(h) / 36).clamp(32, 96);
    let x0 = min_x.saturating_sub(pad);
    let y0 = min_y.saturating_sub(pad);
    let x1 = (max_x + sx + pad).min(w);
    let y1 = (max_y + 1 + pad).min(h);
    // Only crop ROI if it meaningfully reduces detection area (< 78% of full page).
    let roi_area = (x1 - x0) * (y1 - y0);
    if roi_area * 100 < w * h * 78 && (x1 - x0) >= 96 && (y1 - y0) >= 96 {
        ((x0, y0, x1, y1), median_h)
    } else {
        ((0, 0, w, h), median_h)
    }
}

pub fn otsu_threshold(data: &[u8]) -> u8 {
    let mut hist = [0u64; 256];
    for &v in data {
        hist[v as usize] += 1;
    }
    let total = data.len() as f64;
    if total == 0.0 {
        return 128;
    }
    let mut sum_all = 0.0f64;
    for (i, &c) in hist.iter().enumerate() {
        sum_all += i as f64 * c as f64;
    }
    let mut sum_b = 0.0f64;
    let mut w_b = 0.0f64;
    let mut best_var = -1.0f64;
    let mut best_t = 128u8;
    for (t, &c) in hist.iter().enumerate() {
        w_b += c as f64;
        if w_b == 0.0 {
            continue;
        }
        let w_f = total - w_b;
        if w_f == 0.0 {
            break;
        }
        sum_b += t as f64 * c as f64;
        let m_b = sum_b / w_b;
        let m_f = (sum_all - sum_b) / w_f;
        let diff = m_b - m_f;
        let var = w_b * w_f * diff * diff;
        if var > best_var {
            best_var = var;
            best_t = t as u8;
        }
    }
    best_t
}

#[cfg(test)]
mod tests {
    use super::*;

    fn set_px(img: &mut RgbImage, x: usize, y: usize, v: u8) {
        let i = (y * img.width + x) * 3;
        img.data[i] = v;
        img.data[i + 1] = v;
        img.data[i + 2] = v;
    }

    fn get_px(img: &RgbImage, x: usize, y: usize) -> u8 {
        img.data[(y * img.width + x) * 3]
    }

    #[test]
    fn impulse_denoise_preserves_flanked_wide_and_leading_decimals_while_removing_speckle() {
        let mut img = RgbImage {
            width: 100,
            height: 24,
            data: vec![255u8; 100 * 24 * 3],
        };
        // 1. Tight flanked decimal (`12.34`): strokes at x=17..18 and x=24..25, dot at (21, 15)
        for y in 8..=15 {
            set_px(&mut img, 17, y, 10);
            set_px(&mut img, 18, y, 10);
            set_px(&mut img, 24, y, 10);
            set_px(&mut img, 25, y, 10);
        }
        set_px(&mut img, 21, 15, 10);
        // Mid-height speckle between tight digits at (21, 10) -> must be removed
        set_px(&mut img, 21, 10, 10);

        // 2. Wider-spaced decimal (`12 . 34`): strokes at x=34..35 and x=47..48, dot at (41, 15) (dx=-6/+6)
        for y in 8..=15 {
            set_px(&mut img, 34, y, 10);
            set_px(&mut img, 35, y, 10);
            set_px(&mut img, 47, y, 10);
            set_px(&mut img, 48, y, 10);
        }
        set_px(&mut img, 41, 15, 10);

        // 3. Leading decimal (`.50`): open left margin, stroke at x=64..65, dot at (61, 15) (dx=+3)
        for y in 8..=15 {
            set_px(&mut img, 64, y, 10);
            set_px(&mut img, 65, y, 10);
        }
        set_px(&mut img, 61, 15, 10);

        // Leading decimal with the next stroke six or seven pixels away.
        for y in 8..=15 {
            set_px(&mut img, 88, y, 10);
            set_px(&mut img, 89, y, 10);
        }
        set_px(&mut img, 82, 15, 10);
        set_px(&mut img, 81, 10, 10);

        // 4. Distant isolated dark noise speckle in empty background at (4, 4) -> must be removed
        set_px(&mut img, 4, 4, 10);

        let cleaned = impulse_denoise_rgb(&img);
        assert!(get_px(&cleaned, 21, 15) < 40, "tight decimal point erased");
        assert!(get_px(&cleaned, 41, 15) < 40, "wide-spaced decimal point erased");
        assert!(get_px(&cleaned, 61, 15) < 40, "leading decimal point (.50) erased");
        assert!(get_px(&cleaned, 82, 15) < 40, "wide leading decimal point erased");
        assert!(get_px(&cleaned, 81, 10) > 220, "wide mid-height speckle not removed");
        assert!(get_px(&cleaned, 21, 10) > 220, "mid-height speckle was not removed");
        assert!(get_px(&cleaned, 4, 4) > 220, "background speckle was not removed");
    }

    #[test]
    fn deskew_expanded_canvas_preserves_corners_and_enforces_memory_budget() {
        let w = 200usize;
        let h = 300usize;
        let mut img = RgbImage {
            width: w,
            height: h,
            data: vec![255u8; w * h * 3],
        };
        // Place dark 5x5 markers near all four extreme corners (like page numbers & serial codes).
        let corners = [(8usize, 8usize), (w - 9, 8), (w - 9, h - 9), (8, h - 9)];
        for &(cx, cy) in &corners {
            for dy in -2isize..=2 {
                for dx in -2isize..=2 {
                    set_px(&mut img, (cx as isize + dx) as usize, (cy as isize + dy) as usize, 0);
                }
            }
        }

        let tf = DeskewTransform::try_from_angle(w, h, 7.5).expect("normal page must deskew");
        assert!(tf.work_w > w && tf.work_h > h, "canvas must expand to avoid corner clipping");
        let rotated = rotate_rgb_white(&img, tf);
        assert_eq!(rotated.width, tf.work_w);
        assert_eq!(rotated.height, tf.work_h);

        for &(cx, cy) in &corners {
            let [wx, wy] = tf.forward_point(cx as f32, cy as f32);
            assert!(
                wx >= 1.0 && wx <= (rotated.width - 2) as f32 && wy >= 1.0 && wy <= (rotated.height - 2) as f32,
                "corner ({cx}, {cy}) clipped at ({wx}, {wy}) in {}x{}",
                rotated.width,
                rotated.height
            );
            let px = get_px(&rotated, wx.round() as usize, wy.round() as usize);
            assert!(px < 40, "corner ({cx}, {cy}) lost ink after rotation: px={px}");

            let [rx, ry] = tf.inverse_point(wx, wy);
            assert!(
                (rx - cx as f32).abs() < 1e-3 && (ry - cy as f32).abs() < 1e-3,
                "inverse_point mismatch for ({cx}, {cy}) -> ({rx}, {ry})"
            );
        }

        // Standard A4 200 DPI page at 9.0 deg is within budget.
        assert!(DeskewTransform::try_from_angle(1654, 2339, 9.0).is_some());
        // Extreme 80000x500 long strip at 5.0 deg would allocate ~2.39 GB and must be skipped.
        assert!(DeskewTransform::try_from_angle(80_000, 500, 5.0).is_none());
    }
}
