use std::io::{Read, Write};
use std::path::{Path, PathBuf};
use std::process::{Child, ChildStdin, Command, Stdio};
use std::thread::{self, JoinHandle};
use std::time::{Duration, Instant};

use crate::window_finder::RectF;

pub const PURE_BLACK_LUMA_THRESHOLD: f32 = 3.0 / 255.0;

#[cfg(windows)]
const CREATE_NO_WINDOW: u32 = 0x0800_0000;

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum CaptureTarget {
    Window(u32),
    Display { x: i32, y: i32, width: i32, height: i32 },
}

/// Fits `(src_w, src_h)` into `(max_w, max_h)` preserving aspect ratio with even dimensions >= 320x240.
pub fn fit_dimensions(src_w: i32, src_h: i32, max_w: i32, max_h: i32) -> (i32, i32) {
    let sw = src_w.max(2) as f64;
    let sh = src_h.max(2) as f64;
    let mw = max_w.max(320) as f64;
    let mh = max_h.max(240) as f64;
    let scale = (mw / sw).min(mh / sh).min(1.0);
    let mut w = ((sw * scale).round() as i32) & !1;
    let mut h = ((sh * scale).round() as i32) & !1;
    if w < 320 {
        w = 320;
    }
    if h < 240 {
        h = 240;
    }
    (w, h)
}

/// Computes fixed even canvas dimensions for `tencent_app` mode so hot-switching between
/// meeting window, shared app window, and full display never breaks the rawvideo pipe dimensions.
pub fn fit_meeting_canvas_dimensions(src_w: i32, src_h: i32, max_w: i32, max_h: i32) -> (i32, i32) {
    let mw = (max_w.max(640) & !1).min(1920);
    let mh = (max_h.max(360) & !1).min(1080);
    if src_w >= 640 && src_h >= 360 {
        let (fw, fh) = fit_dimensions(src_w, src_h, mw, mh);
        if fw >= 960 && fh >= 540 {
            return (fw, fh);
        }
    }
    // Standard 16:9 canvas capped by max_w x max_h
    fit_dimensions(1920, 1080, mw, mh)
}

/// Fast strided mean luma computation over a 64x36 grid (<0.02ms per 1080p frame).
pub fn compute_mean_luma_bgra(bgra: &[u8], width: usize, height: usize) -> f32 {
    if width == 0 || height == 0 || bgra.len() < width * height * 4 {
        return 0.0;
    }
    let gx = 64usize.min(width);
    let gy = 36usize.min(height);
    let mut sum: f64 = 0.0;
    let mut count: usize = 0;

    for sy in 0..gy {
        let y = (sy * height) / gy;
        let row_off = y * width * 4;
        for sx in 0..gx {
            let x = (sx * width) / gx;
            let idx = row_off + x * 4;
            let b = bgra[idx] as f64;
            let g = bgra[idx + 1] as f64;
            let r = bgra[idx + 2] as f64;
            sum += (0.2126 * r + 0.7152 * g + 0.0722 * b) / 255.0;
            count += 1;
        }
    }
    if count == 0 {
        0.0
    } else {
        (sum / (count as f64)) as f32
    }
}

pub fn is_pure_black_frame(bgra: &[u8], width: usize, height: usize) -> bool {
    compute_mean_luma_bgra(bgra, width, height) < PURE_BLACK_LUMA_THRESHOLD
}

/// Aspect-ratio-preserving nearest/box scale + black letterbox from arbitrary `(src_w, src_h)` BGRA
/// into fixed `(dst_w, dst_h)` BGRA canvas. Zero heap allocations after warmup.
pub fn scale_letterbox_bgra(
    src: &[u8],
    src_w: usize,
    src_h: usize,
    dst: &mut [u8],
    dst_w: usize,
    dst_h: usize,
) {
    if src_w == 0 || src_h == 0 || dst_w == 0 || dst_h == 0 {
        return;
    }
    let expected_src = src_w * src_h * 4;
    let expected_dst = dst_w * dst_h * 4;
    if src.len() < expected_src || dst.len() < expected_dst {
        return;
    }
    if src_w == dst_w && src_h == dst_h {
        dst[..expected_dst].copy_from_slice(&src[..expected_src]);
        return;
    }

    // Clear canvas to opaque black (B=0, G=0, R=0, A=255 -> 0x00 is also fine for libx264 bgra->yuv420p)
    dst[..expected_dst].fill(0);

    let scale = ((dst_w as f64) / (src_w as f64)).min((dst_h as f64) / (src_h as f64));
    let out_w = ((src_w as f64 * scale).round() as usize).clamp(1, dst_w);
    let out_h = ((src_h as f64 * scale).round() as usize).clamp(1, dst_h);
    let pad_x = (dst_w - out_w) / 2;
    let pad_y = (dst_h - out_h) / 2;

    for dy in 0..out_h {
        let sy = ((dy as u64 * src_h as u64) / out_h as u64) as usize;
        let sy = sy.min(src_h - 1);
        let src_row = &src[sy * src_w * 4..(sy + 1) * src_w * 4];
        let dst_row_start = ((pad_y + dy) * dst_w + pad_x) * 4;
        for dx in 0..out_w {
            let sx = ((dx as u64 * src_w as u64) / out_w as u64) as usize;
            let sx = sx.min(src_w - 1);
            let s_off = sx * 4;
            let d_off = dst_row_start + dx * 4;
            dst[d_off..d_off + 4].copy_from_slice(&src_row[s_off..s_off + 4]);
        }
    }
}

/// Real-time raw BGRA -> libx264 fragmented MP4 pipe encoder (`CREATE_NO_WINDOW`, deadlock-free stderr).
pub struct VideoPipeEncoder {
    child: Option<Child>,
    stdin: Option<ChildStdin>,
    stderr_thread: Option<JoinHandle<String>>,
    output_path: PathBuf,
    width: usize,
    height: usize,
    closed: bool,
}

impl VideoPipeEncoder {
    pub fn start(
        ffmpeg_path: &Path,
        output_path: &Path,
        width: i32,
        height: i32,
        fps: i32,
    ) -> Result<Self, String> {
        if output_path.exists() {
            let _ = std::fs::remove_file(output_path);
        }
        let w = (width.max(320) & !1) as usize;
        let h = (height.max(240) & !1) as usize;
        let clamped_fps = fps.clamp(1, 30);
        let size_arg = format!("{}x{}", w, h);
        let fps_arg = clamped_fps.to_string();
        let gop_arg = (clamped_fps * 5).max(clamped_fps).to_string();

        let mut cmd = Command::new(ffmpeg_path);
        cmd.args([
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "rawvideo",
            "-pix_fmt",
            "bgra",
            "-s",
            &size_arg,
            "-r",
            &fps_arg,
            "-i",
            "pipe:0",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-crf",
            "24",
            "-bf",
            "0",
            "-g",
            &gop_arg,
            "-pix_fmt",
            "yuv420p",
            "-movflags",
            "+frag_keyframe+empty_moov+default_base_moof",
        ])
        .arg(output_path)
        .stdin(Stdio::piped())
        .stdout(Stdio::null())
        .stderr(Stdio::piped());

        #[cfg(windows)]
        {
            use std::os::windows::process::CommandExt;
            cmd.creation_flags(CREATE_NO_WINDOW);
        }

        let mut child = cmd
            .spawn()
            .map_err(|e| format!("无法启动视频编码器 ffmpeg ({}): {}", ffmpeg_path.display(), e))?;

        let stdin = child
            .stdin
            .take()
            .ok_or_else(|| "无法打开 ffmpeg 视频标准输入管道".to_string())?;
        let stderr = child.stderr.take();
        let stderr_thread = stderr
            .map(|mut err_pipe| {
                thread::Builder::new()
                    .name("ffmpeg-video-stderr".to_string())
                    .spawn(move || {
                        let mut buf = Vec::new();
                        let mut chunk = [0u8; 1024];
                        while let Ok(n) = err_pipe.read(&mut chunk) {
                            if n == 0 {
                                break;
                            }
                            if buf.len() < 4096 {
                                let take = (4096 - buf.len()).min(n);
                                buf.extend_from_slice(&chunk[..take]);
                            }
                        }
                        String::from_utf8_lossy(&buf).to_string()
                    })
                    .ok()
            })
            .flatten();

        Ok(Self {
            child: Some(child),
            stdin: Some(stdin),
            stderr_thread,
            output_path: output_path.to_path_buf(),
            width: w,
            height: h,
            closed: false,
        })
    }

    pub fn write_frame(&mut self, bgra_frame: &[u8]) -> Result<(), String> {
        if self.closed {
            return Err("视频编码器已关闭".to_string());
        }
        let expected = self.width * self.height * 4;
        if bgra_frame.len() != expected {
            return Err(format!(
                "视频帧字节数不匹配：期望 {}，实际 {}",
                expected,
                bgra_frame.len()
            ));
        }
        let Some(ref mut stdin) = self.stdin else {
            return Err("ffmpeg 视频管道已断开".to_string());
        };
        stdin
            .write_all(bgra_frame)
            .map_err(|e| format!("写入 ffmpeg 视频帧失败：{}", e))
    }

    pub fn finish(&mut self) {
        if self.closed {
            return;
        }
        self.closed = true;
        if let Some(mut stdin) = self.stdin.take() {
            let _ = stdin.flush();
        }
        if let Some(mut child) = self.child.take() {
            let deadline = Instant::now() + Duration::from_secs(20);
            loop {
                match child.try_wait() {
                    Ok(Some(_)) => break,
                    Ok(None) => {
                        if Instant::now() >= deadline {
                            let _ = child.kill();
                            let _ = child.wait();
                            break;
                        }
                        thread::sleep(Duration::from_millis(25));
                    }
                    Err(_) => break,
                }
            }
        }
        if let Some(h) = self.stderr_thread.take() {
            let _ = h.join();
        }
        let _ = &self.output_path;
    }

    pub fn cancel(&mut self) {
        if self.closed {
            return;
        }
        self.closed = true;
        self.stdin = None;
        if let Some(mut child) = self.child.take() {
            let _ = child.kill();
            let _ = child.wait();
        }
        if let Some(h) = self.stderr_thread.take() {
            let _ = h.join();
        }
    }
}

impl Drop for VideoPipeEncoder {
    fn drop(&mut self) {
        self.cancel();
    }
}

pub fn display_rect_to_target(rect: RectF) -> CaptureTarget {
    CaptureTarget::Display {
        x: rect.x.round() as i32,
        y: rect.y.round() as i32,
        width: rect.width.round().max(2.0) as i32,
        height: rect.height.round().max(2.0) as i32,
    }
}

// ---------------- Native Windows GDI PrintWindow / BitBlt with Strict RAII ----------------

#[cfg(windows)]
mod win32_video {
    use super::*;
    use std::ffi::c_void;
    use std::mem::size_of;
    use std::ptr;

    use windows::Win32::Foundation::{HWND, RECT};
    use windows::Win32::Graphics::Gdi::{
        BitBlt, CreateCompatibleDC, CreateDIBSection, DeleteDC, DeleteObject, GetDC, ReleaseDC,
        SelectObject, BITMAPINFO, BITMAPINFOHEADER, BI_RGB, DIB_RGB_COLORS, HBITMAP, HDC, HGDIOBJ,
        SRCCOPY,
    };
    use windows::Win32::Storage::Xps::{PrintWindow, PRINT_WINDOW_FLAGS};
    use windows::Win32::UI::WindowsAndMessaging::{GetWindowRect, IsIconic, IsWindow};

    const PW_RENDERFULLCONTENT: u32 = 0x0000_0002;

    struct ScreenDcGuard {
        hwnd: HWND,
        dc: HDC,
    }
    impl Drop for ScreenDcGuard {
        fn drop(&mut self) {
            if !self.dc.is_invalid() {
                unsafe {
                    ReleaseDC(self.hwnd, self.dc);
                }
            }
        }
    }

    struct MemDcGuard(HDC);
    impl Drop for MemDcGuard {
        fn drop(&mut self) {
            if !self.0.is_invalid() {
                unsafe {
                    let _ = DeleteDC(self.0);
                }
            }
        }
    }

    struct SelectedBitmapGuard {
        mem_dc: HDC,
        old_obj: HGDIOBJ,
        bitmap: HBITMAP,
    }
    impl Drop for SelectedBitmapGuard {
        fn drop(&mut self) {
            unsafe {
                if !self.mem_dc.is_invalid() && !self.old_obj.is_invalid() {
                    SelectObject(self.mem_dc, self.old_obj);
                }
                if !self.bitmap.is_invalid() {
                    let _ = DeleteObject(self.bitmap);
                }
            }
        }
    }

    /// Captures a window via `PrintWindow(..., PW_RENDERFULLCONTENT)` (works even when covered/occluded).
    /// Returns `Some((width, height))` with top-down BGRA bytes written into `out_buf`.
    fn capture_window_bgra(window_id: u32, out_buf: &mut Vec<u8>) -> Option<(usize, usize)> {
        if window_id == 0 {
            return None;
        }
        let hwnd = HWND(window_id as usize as *mut c_void);
        if !unsafe { IsWindow(hwnd) }.as_bool() {
            return None;
        }
        if unsafe { IsIconic(hwnd) }.as_bool() {
            return None;
        }

        let mut rect = RECT::default();
        if unsafe { GetWindowRect(hwnd, &mut rect) }.is_err() {
            return None;
        }
        let w = rect.right - rect.left;
        let h = rect.bottom - rect.top;
        if w <= 1 || h <= 1 || w > 8192 || h > 8192 {
            return None;
        }

        let screen_dc = unsafe { GetDC(HWND::default()) };
        if screen_dc.is_invalid() {
            return None;
        }
        let _screen_guard = ScreenDcGuard {
            hwnd: HWND::default(),
            dc: screen_dc,
        };

        let mem_dc = unsafe { CreateCompatibleDC(screen_dc) };
        if mem_dc.is_invalid() {
            return None;
        }
        let _mem_guard = MemDcGuard(mem_dc);

        let bmi = BITMAPINFO {
            bmiHeader: BITMAPINFOHEADER {
                biSize: size_of::<BITMAPINFOHEADER>() as u32,
                biWidth: w,
                biHeight: -h, // top-down DIB
                biPlanes: 1,
                biBitCount: 32,
                biCompression: BI_RGB.0,
                ..Default::default()
            },
            ..Default::default()
        };

        let mut bits_ptr: *mut c_void = ptr::null_mut();
        let Ok(bitmap) =
            (unsafe { CreateDIBSection(screen_dc, &bmi, DIB_RGB_COLORS, &mut bits_ptr, None, 0) })
        else {
            return None;
        };
        if bitmap.is_invalid() || bits_ptr.is_null() {
            if !bitmap.is_invalid() {
                unsafe {
                    let _ = DeleteObject(bitmap);
                }
            }
            return None;
        }

        let old_obj = unsafe { SelectObject(mem_dc, bitmap) };
        let _bmp_guard = SelectedBitmapGuard {
            mem_dc,
            old_obj,
            bitmap,
        };

        // PW_RENDERFULLCONTENT captures DirectComposition/Electron/Chromium/Qt occluded windows cleanly.
        let mut ok = unsafe { PrintWindow(hwnd, mem_dc, PRINT_WINDOW_FLAGS(PW_RENDERFULLCONTENT)) }
            .as_bool();
        if !ok {
            ok = unsafe { PrintWindow(hwnd, mem_dc, PRINT_WINDOW_FLAGS(0)) }.as_bool();
        }
        if !ok {
            return None;
        }

        let byte_len = (w as usize) * (h as usize) * 4;
        out_buf.resize(byte_len, 0);
        unsafe {
            ptr::copy_nonoverlapping(bits_ptr as *const u8, out_buf.as_mut_ptr(), byte_len);
        }
        Some((w as usize, h as usize))
    }

    /// Captures a display region via `BitBlt(..., SRCCOPY)` into a top-down 32-bit DIB section.
    fn capture_display_bgra(
        x: i32,
        y: i32,
        w: i32,
        h: i32,
        out_buf: &mut Vec<u8>,
    ) -> Option<(usize, usize)> {
        if w <= 1 || h <= 1 || w > 8192 || h > 8192 {
            return None;
        }

        let screen_dc = unsafe { GetDC(HWND::default()) };
        if screen_dc.is_invalid() {
            return None;
        }
        let _screen_guard = ScreenDcGuard {
            hwnd: HWND::default(),
            dc: screen_dc,
        };

        let mem_dc = unsafe { CreateCompatibleDC(screen_dc) };
        if mem_dc.is_invalid() {
            return None;
        }
        let _mem_guard = MemDcGuard(mem_dc);

        let bmi = BITMAPINFO {
            bmiHeader: BITMAPINFOHEADER {
                biSize: size_of::<BITMAPINFOHEADER>() as u32,
                biWidth: w,
                biHeight: -h, // top-down DIB
                biPlanes: 1,
                biBitCount: 32,
                biCompression: BI_RGB.0,
                ..Default::default()
            },
            ..Default::default()
        };

        let mut bits_ptr: *mut c_void = ptr::null_mut();
        let Ok(bitmap) =
            (unsafe { CreateDIBSection(screen_dc, &bmi, DIB_RGB_COLORS, &mut bits_ptr, None, 0) })
        else {
            return None;
        };
        if bitmap.is_invalid() || bits_ptr.is_null() {
            if !bitmap.is_invalid() {
                unsafe {
                    let _ = DeleteObject(bitmap);
                }
            }
            return None;
        }

        let old_obj = unsafe { SelectObject(mem_dc, bitmap) };
        let _bmp_guard = SelectedBitmapGuard {
            mem_dc,
            old_obj,
            bitmap,
        };

        if unsafe { BitBlt(mem_dc, 0, 0, w, h, screen_dc, x, y, SRCCOPY) }.is_err() {
            return None;
        }

        let byte_len = (w as usize) * (h as usize) * 4;
        out_buf.resize(byte_len, 0);
        unsafe {
            ptr::copy_nonoverlapping(bits_ptr as *const u8, out_buf.as_mut_ptr(), byte_len);
        }
        Some((w as usize, h as usize))
    }

    pub fn capture_target_bgra(
        target: &CaptureTarget,
        out_buf: &mut Vec<u8>,
    ) -> Option<(usize, usize)> {
        match *target {
            CaptureTarget::Window(wid) => capture_window_bgra(wid, out_buf),
            CaptureTarget::Display {
                x,
                y,
                width,
                height,
            } => capture_display_bgra(x, y, width, height, out_buf),
        }
    }
}

#[cfg(windows)]
pub fn capture_target_bgra(target: &CaptureTarget, out_buf: &mut Vec<u8>) -> Option<(usize, usize)> {
    win32_video::capture_target_bgra(target, out_buf)
}

#[cfg(not(windows))]
pub fn capture_target_bgra(target: &CaptureTarget, out_buf: &mut Vec<u8>) -> Option<(usize, usize)> {
    let (w, h) = match *target {
        CaptureTarget::Window(_) => (640usize, 360usize),
        CaptureTarget::Display { width, height, .. } => {
            (width.max(320) as usize, height.max(240) as usize)
        }
    };
    out_buf.resize(w * h * 4, 0x40);
    Some((w, h))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn fit_dimensions_preserves_aspect_ratio_and_even_bounds() {
        assert_eq!(fit_dimensions(2560, 1440, 1920, 1080), (1920, 1080));
        assert_eq!(fit_dimensions(1281, 721, 1920, 1080), (1280, 720));
        let (cw, ch) = fit_meeting_canvas_dimensions(1280, 720, 1920, 1080);
        assert_eq!((cw, ch), (1280, 720));
    }

    #[test]
    fn pure_black_frame_detector_distinguishes_black_and_clear_frames() {
        let black = vec![0u8; 320 * 240 * 4];
        assert!(is_pure_black_frame(&black, 320, 240));

        let mut gray = vec![0u8; 320 * 240 * 4];
        for px in gray.chunks_exact_mut(4) {
            px[0] = 40;
            px[1] = 40;
            px[2] = 40;
            px[3] = 255;
        }
        assert!(!is_pure_black_frame(&gray, 320, 240));
    }

    #[test]
    fn scale_letterbox_centers_and_preserves_content() {
        let mut src = vec![0u8; 100 * 100 * 4];
        for px in src.chunks_exact_mut(4) {
            px[0] = 10;
            px[1] = 200;
            px[2] = 30;
            px[3] = 255;
        }
        let mut dst = vec![0u8; 200 * 100 * 4];
        scale_letterbox_bgra(&src, 100, 100, &mut dst, 200, 100);
        // Left margin pixel (0, 50) should be black letterbox
        let left_idx = (50 * 200 + 5) * 4;
        assert_eq!(&dst[left_idx..left_idx + 3], &[0, 0, 0]);
        // Center pixel (100, 50) should be green
        let mid_idx = (50 * 200 + 100) * 4;
        assert_eq!(&dst[mid_idx..mid_idx + 3], &[10, 200, 30]);
    }
}
