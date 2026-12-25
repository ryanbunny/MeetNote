use std::io::{Read, Write};
use std::path::{Path, PathBuf};
use std::process::{Child, ChildStdin, Command, Stdio};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use std::thread::{self, JoinHandle};
use std::time::{Duration, Instant};

use crate::protocol::{AudioInputDeviceInfo, MicTestSnapshot, VadSegment};

pub const TARGET_SAMPLE_RATE: u32 = 24_000;
pub const TARGET_BITRATE: &str = "32k";

#[cfg(windows)]
const CREATE_NO_WINDOW: u32 = 0x0800_0000;

#[derive(Debug, Clone)]
pub struct AudioTrackMetrics {
    pub raw_peak: f32,
    pub has_signal: bool,
    pub vad_segments: Vec<VadSegment>,
}

impl Default for AudioTrackMetrics {
    fn default() -> Self {
        Self {
            raw_peak: 0.0,
            has_signal: false,
            vad_segments: Vec::new(),
        }
    }
}

/// Streaming linear resampler from arbitrary source sample rate to 24kHz mono i16.
#[derive(Debug, Clone)]
pub struct MonoResampler {
    src_rate: u32,
    dst_rate: u32,
    phase: f64,
    prev_sample: f32,
    has_prev: bool,
}

impl MonoResampler {
    pub fn new(src_rate: u32, dst_rate: u32) -> Self {
        Self {
            src_rate: src_rate.max(1),
            dst_rate: dst_rate.max(1),
            phase: 0.0,
            prev_sample: 0.0,
            has_prev: false,
        }
    }

    #[cfg(test)]
    pub fn src_rate(&self) -> u32 {
        self.src_rate
    }

    pub fn push_mono_f32(&mut self, input: &[f32], out: &mut Vec<i16>) {
        if input.is_empty() {
            return;
        }
        if self.src_rate == self.dst_rate {
            out.reserve(input.len());
            for &s in input {
                out.push(f32_to_i16(s));
            }
            self.prev_sample = *input.last().unwrap_or(&0.0);
            self.has_prev = true;
            return;
        }

        let step = (self.src_rate as f64) / (self.dst_rate as f64);
        let n = input.len();
        let est_out = ((n as f64) / step).ceil() as usize + 4;
        out.reserve(est_out);

        while self.phase < (n as f64) {
            let idx_floor = self.phase.floor() as isize;
            let frac = (self.phase - (idx_floor as f64)) as f32;
            let s0 = if idx_floor < 0 {
                if self.has_prev {
                    self.prev_sample
                } else {
                    input[0]
                }
            } else {
                input[idx_floor as usize]
            };
            let next_idx = (idx_floor + 1) as usize;
            let s1 = if next_idx < n {
                input[next_idx]
            } else {
                input[n - 1]
            };
            let interp = s0 + (s1 - s0) * frac;
            out.push(f32_to_i16(interp));
            self.phase += step;
        }
        self.phase -= n as f64;
        self.prev_sample = input[n - 1];
        self.has_prev = true;
    }
}

#[inline]
pub fn f32_to_i16(sample: f32) -> i16 {
    let clamped = sample.clamp(-1.0, 1.0);
    (clamped * 32767.0).round() as i16
}

/// Downmixes interleaved f32 PCM (1..N channels) into mono f32.
#[cfg_attr(not(windows), allow(dead_code))]
pub fn downmix_f32_to_mono(interleaved: &[f32], channels: usize, mono_out: &mut Vec<f32>) {
    mono_out.clear();
    if channels == 0 || interleaved.is_empty() {
        return;
    }
    let frames = interleaved.len() / channels;
    mono_out.reserve(frames);
    if channels == 1 {
        mono_out.extend_from_slice(&interleaved[..frames]);
    } else if channels == 2 {
        for f in 0..frames {
            let base = f * 2;
            mono_out.push((interleaved[base] + interleaved[base + 1]) * 0.5);
        }
    } else {
        // Multi-channel interface: average first two primary channels (L+R) to avoid phase cancellation.
        for f in 0..frames {
            let base = f * channels;
            mono_out.push((interleaved[base] + interleaved[base + 1]) * 0.5);
        }
    }
}

/// Downmixes interleaved i16 PCM (1..N channels) into mono f32 in [-1.0, 1.0].
#[cfg_attr(not(windows), allow(dead_code))]
pub fn downmix_i16_to_mono_f32(interleaved: &[i16], channels: usize, mono_out: &mut Vec<f32>) {
    mono_out.clear();
    if channels == 0 || interleaved.is_empty() {
        return;
    }
    let frames = interleaved.len() / channels;
    mono_out.reserve(frames);
    const INV_32768: f32 = 1.0 / 32768.0;
    if channels == 1 {
        for &s in &interleaved[..frames] {
            mono_out.push((s as f32) * INV_32768);
        }
    } else {
        for f in 0..frames {
            let base = f * channels;
            let avg = ((interleaved[base] as f32) + (interleaved[base + 1] as f32)) * 0.5;
            mono_out.push(avg * INV_32768);
        }
    }
}

/// Computes normalized display level (0..1, scaled by 3.5x like macOS) and raw peak (0..1).
#[cfg_attr(not(windows), allow(dead_code))]
pub fn compute_pcm_i16_levels(samples: &[i16]) -> (f32, f32) {
    if samples.is_empty() {
        return (0.0, 0.0);
    }
    let mut sum_sq: f64 = 0.0;
    let mut peak_abs: f32 = 0.0;
    for &s in samples {
        let v = (s as f32).abs();
        if v > peak_abs {
            peak_abs = v;
        }
        sum_sq += (s as f64) * (s as f64);
    }
    let rms = (sum_sq / (samples.len() as f64)).sqrt() as f32 / 32768.0;
    let peak_norm = (peak_abs / 32768.0).clamp(0.0, 1.0);
    let display_level = (rms * 3.5).clamp(0.0, 1.0);
    (display_level, peak_norm)
}

/// Streaming 100ms-window adaptive noise-floor VAD (100% parity with macOS AudioTrackWriter.swift).
#[derive(Debug, Clone)]
pub struct StreamingVad {
    sample_rate: f64,
    window_frames: usize,
    min_floor_db: f32,
    snr_db: f32,
    min_active_windows: usize,
    hangover_windows: usize,
    merge_gap_ms: i64,

    noise_floor_db: f32,
    noise_floor_initialized: bool,
    hp_prev_x: f32,
    hp_prev_y: f32,
    accum_sq: f64,
    accum_count: usize,
    window_start_frame: i64,
    in_speech: bool,
    pending_active_windows: usize,
    pending_start_ms: i64,
    current_start_ms: i64,
    last_active_end_ms: i64,
    silent_windows_since_active: usize,
    segments: Vec<VadSegment>,
}

impl StreamingVad {
    pub fn new(sample_rate: u32) -> Self {
        let sr = sample_rate.max(8000) as f64;
        let win = (sr * 0.1).round() as usize; // 100ms = 2400 samples at 24kHz
        Self {
            sample_rate: sr,
            window_frames: win.max(160),
            min_floor_db: -36.0,
            snr_db: 12.0,
            min_active_windows: 3,
            hangover_windows: 4,
            merge_gap_ms: 350,
            noise_floor_db: -55.0,
            noise_floor_initialized: false,
            hp_prev_x: 0.0,
            hp_prev_y: 0.0,
            accum_sq: 0.0,
            accum_count: 0,
            window_start_frame: 0,
            in_speech: false,
            pending_active_windows: 0,
            pending_start_ms: 0,
            current_start_ms: 0,
            last_active_end_ms: 0,
            silent_windows_since_active: 0,
            segments: Vec::new(),
        }
    }

    pub fn feed_samples(&mut self, samples: &[i16], start_frame: i64) {
        let hp_alpha: f32 = 0.938; // ~250Hz 1st-order highpass at 24kHz
        let mut idx = 0usize;
        let count = samples.len();
        while idx < count {
            if self.accum_count == 0 {
                self.window_start_frame = start_frame + (idx as i64);
            }
            let take = (count - idx).min(self.window_frames - self.accum_count);
            let mut sum_sq: f64 = 0.0;
            let mut px = self.hp_prev_x;
            let mut py = self.hp_prev_y;
            for i in 0..take {
                let x = samples[idx + i] as f32;
                let y = hp_alpha * (py + x - px);
                px = x;
                py = y;
                sum_sq += (y as f64) * (y as f64);
            }
            self.hp_prev_x = px;
            self.hp_prev_y = py;
            self.accum_sq += sum_sq;
            self.accum_count += take;
            idx += take;

            if self.accum_count >= self.window_frames {
                let rms = ((self.accum_sq / (self.accum_count as f64)).sqrt() as f32) / 32768.0;
                self.process_window(rms, self.window_start_frame, self.accum_count);
                self.accum_sq = 0.0;
                self.accum_count = 0;
            }
        }
    }

    pub fn feed_silence(&mut self, count: usize, start_frame: i64) {
        self.hp_prev_x = 0.0;
        self.hp_prev_y = 0.0;
        let mut idx = 0usize;
        while idx < count {
            if self.accum_count == 0 {
                self.window_start_frame = start_frame + (idx as i64);
            }
            let take = (count - idx).min(self.window_frames - self.accum_count);
            self.accum_count += take;
            idx += take;

            if self.accum_count >= self.window_frames {
                let rms = ((self.accum_sq / (self.accum_count as f64)).sqrt() as f32) / 32768.0;
                self.process_window(rms, self.window_start_frame, self.accum_count);
                self.accum_sq = 0.0;
                self.accum_count = 0;
            }
        }
    }

    fn process_window(&mut self, rms: f32, start_frame: i64, frames: usize) {
        let win_start_ms = ((start_frame as f64) / self.sample_rate * 1000.0) as i64;
        let win_end_ms = (((start_frame + frames as i64) as f64) / self.sample_rate * 1000.0) as i64;
        let rms_db = 20.0 * rms.max(1e-6).log10();

        if !self.noise_floor_initialized {
            self.noise_floor_db = rms_db.clamp(-65.0, -40.0);
            self.noise_floor_initialized = true;
        } else if rms_db < self.noise_floor_db {
            self.noise_floor_db += 0.25 * (rms_db - self.noise_floor_db);
        } else if !self.in_speech
            && self.pending_active_windows == 0
            && rms_db < self.noise_floor_db + 8.0
        {
            self.noise_floor_db += 0.015 * (rms_db - self.noise_floor_db);
        }
        self.noise_floor_db = self.noise_floor_db.clamp(-65.0, -38.0);

        let thresh_db = self.min_floor_db.max(self.noise_floor_db + self.snr_db);

        if rms_db >= thresh_db {
            if !self.in_speech {
                if self.pending_active_windows == 0 {
                    self.pending_start_ms = (win_start_ms - 100).max(0);
                }
                self.pending_active_windows += 1;
                if self.pending_active_windows >= self.min_active_windows {
                    self.in_speech = true;
                    self.current_start_ms = self.pending_start_ms;
                    self.last_active_end_ms = win_end_ms;
                    self.silent_windows_since_active = 0;
                }
            } else {
                self.last_active_end_ms = win_end_ms;
                self.silent_windows_since_active = 0;
            }
        } else {
            self.pending_active_windows = 0;
            if self.in_speech {
                self.silent_windows_since_active += 1;
                if self.silent_windows_since_active >= self.hangover_windows {
                    self.commit_segment(self.current_start_ms, self.last_active_end_ms + 200);
                    self.in_speech = false;
                    self.silent_windows_since_active = 0;
                }
            }
        }
    }

    pub fn finalize(&mut self, end_frame: i64) -> Vec<VadSegment> {
        if self.accum_count > 0 {
            let rms = ((self.accum_sq / (self.accum_count as f64)).sqrt() as f32) / 32768.0;
            self.process_window(rms, self.window_start_frame, self.accum_count);
            self.accum_sq = 0.0;
            self.accum_count = 0;
        }
        if self.in_speech {
            let max_ms = ((end_frame as f64) / self.sample_rate * 1000.0) as i64;
            let end_ms = max_ms.min(self.last_active_end_ms + 200);
            self.commit_segment(self.current_start_ms, end_ms);
            self.in_speech = false;
        }
        self.segments.clone()
    }

    fn commit_segment(&mut self, start_ms: i64, end_ms: i64) {
        let clamped_end = end_ms.max(start_ms + 100);
        if let Some(last) = self.segments.last_mut() {
            if start_ms - last.end_ms <= self.merge_gap_ms {
                last.end_ms = last.end_ms.max(clamped_end);
                return;
            }
        }
        self.segments.push(VadSegment {
            start_ms,
            end_ms: clamped_end,
        });
    }

    pub fn segments(&self) -> &[VadSegment] {
        &self.segments
    }
}

/// Real-time 24kHz mono 32kbps fragmented M4A writer piped into bundled `ffmpeg.exe`.
/// Includes stderr draining thread (deadlock-free), bi-directional timeline alignment, and live VAD/metering.
pub struct AudioTrackEncoder {
    child: Option<Child>,
    stdin: Option<ChildStdin>,
    stderr_thread: Option<JoinHandle<String>>,
    output_path: PathBuf,
    written_frames: i64,
    #[cfg_attr(not(windows), allow(dead_code))]
    needs_fade_in: bool,
    closed: bool,
    zero_bytes: Vec<u8>,
    #[cfg_attr(not(windows), allow(dead_code))]
    pcm_byte_buf: Vec<u8>,
    vad: StreamingVad,
    latest_level: f32,
    peak_level: f32,
    raw_peak: f32,
}

impl AudioTrackEncoder {
    pub fn start(ffmpeg_path: &Path, output_path: &Path) -> Result<Self, String> {
        if output_path.exists() {
            let _ = std::fs::remove_file(output_path);
        }
        let mut cmd = Command::new(ffmpeg_path);
        cmd.args([
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "s16le",
            "-ar",
            "24000",
            "-ac",
            "1",
            "-i",
            "pipe:0",
            "-c:a",
            "aac",
            "-b:a",
            TARGET_BITRATE,
            "-frag_duration",
            "10000000",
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
            .map_err(|e| format!("无法启动音频编码器 ffmpeg ({}): {}", ffmpeg_path.display(), e))?;

        let stdin = child
            .stdin
            .take()
            .ok_or_else(|| "无法打开 ffmpeg 音频标准输入管道".to_string())?;
        let stderr = child.stderr.take();
        let stderr_thread = stderr.map(|mut err_pipe| {
            thread::Builder::new()
                .name("ffmpeg-audio-stderr".to_string())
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
            written_frames: 0,
            needs_fade_in: false,
            closed: false,
            zero_bytes: vec![0u8; (TARGET_SAMPLE_RATE as usize) * 2], // 1s silence chunk
            pcm_byte_buf: Vec::with_capacity(16384),
            vad: StreamingVad::new(TARGET_SAMPLE_RATE),
            latest_level: 0.0,
            peak_level: 0.0,
            raw_peak: 0.0,
        })
    }

    pub fn latest_level(&self) -> f32 {
        self.latest_level
    }

    pub fn peak_level(&self) -> f32 {
        self.peak_level
    }

    #[cfg_attr(not(windows), allow(dead_code))]
    pub fn set_idle_level(&mut self) {
        self.latest_level = 0.0;
    }

    #[cfg_attr(not(windows), allow(dead_code))]
    pub fn append_aligned(&mut self, samples: &mut [i16], elapsed_sec: f64) {
        if self.closed || samples.is_empty() {
            return;
        }
        let expected_frame = (elapsed_sec.max(0.0) * (TARGET_SAMPLE_RATE as f64)).round() as i64;
        let deadband = ((TARGET_SAMPLE_RATE as f64) * 0.025) as i64; // 25ms = 600 frames

        let mut offset = 0usize;
        if expected_frame > self.written_frames + deadband {
            let pad = expected_frame - self.written_frames;
            self.write_silence(pad);
            self.needs_fade_in = true;
        } else if expected_frame < self.written_frames - deadband {
            let overlap = (self.written_frames - expected_frame).min(samples.len() as i64) as usize;
            offset = overlap;
            if offset >= samples.len() {
                return;
            }
            self.needs_fade_in = true;
        }

        let slice = &mut samples[offset..];
        if self.needs_fade_in {
            let ramp = 120usize.min(slice.len());
            if ramp > 1 {
                for (i, s) in slice.iter_mut().take(ramp).enumerate() {
                    let gain = (i as f32) / (ramp as f32);
                    *s = ((*s as f32) * gain).clamp(-32768.0, 32767.0) as i16;
                }
            }
            self.needs_fade_in = false;
        }

        let (display_level, peak_norm) = compute_pcm_i16_levels(slice);
        self.vad.feed_samples(slice, self.written_frames);
        self.latest_level = display_level;
        if display_level > self.peak_level {
            self.peak_level = display_level;
        }
        if peak_norm > self.raw_peak {
            self.raw_peak = peak_norm;
        }

        self.write_pcm_raw(slice);
    }

    pub fn write_silence(&mut self, frames: i64) {
        if self.closed || frames <= 0 {
            return;
        }
        let mut remaining = frames as usize;
        let max_chunk_frames = self.zero_bytes.len() / 2;
        while remaining > 0 {
            let n = remaining.min(max_chunk_frames);
            self.vad.feed_silence(n, self.written_frames);
            if let Some(ref mut stdin) = self.stdin {
                if stdin.write_all(&self.zero_bytes[..n * 2]).is_err() {
                    self.stdin = None;
                    return;
                }
            } else {
                return;
            }
            self.written_frames += n as i64;
            remaining -= n;
        }
    }

    #[cfg_attr(not(windows), allow(dead_code))]
    fn write_pcm_raw(&mut self, samples: &[i16]) {
        if self.closed || samples.is_empty() {
            return;
        }
        self.pcm_byte_buf.clear();
        self.pcm_byte_buf.reserve(samples.len() * 2);
        for &s in samples {
            self.pcm_byte_buf.extend_from_slice(&s.to_le_bytes());
        }
        if let Some(ref mut stdin) = self.stdin {
            if stdin.write_all(&self.pcm_byte_buf).is_ok() {
                self.written_frames += samples.len() as i64;
            } else {
                self.stdin = None;
            }
        }
    }

    pub fn finish(&mut self, total_duration_sec: f64) -> AudioTrackMetrics {
        if self.closed {
            return self.snapshot_metrics();
        }
        let target_frames = (total_duration_sec.max(0.1) * (TARGET_SAMPLE_RATE as f64)).round() as i64;
        if target_frames > self.written_frames {
            self.write_silence(target_frames - self.written_frames);
        } else if self.written_frames == 0 {
            self.write_silence(2400); // Ensure valid non-empty M4A even with 0 packets
        }
        self.closed = true;
        let segs = self.vad.finalize(self.written_frames);

        // Drop stdin to signal clean EOF to ffmpeg so it finalizes MOOV/MOOF cleanly.
        if let Some(mut stdin) = self.stdin.take() {
            let _ = stdin.flush();
        }

        if let Some(mut child) = self.child.take() {
            let deadline = Instant::now() + Duration::from_secs(15);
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
        AudioTrackMetrics {
            raw_peak: self.raw_peak,
            has_signal: !segs.is_empty(),
            vad_segments: segs,
        }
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

    pub fn snapshot_metrics(&self) -> AudioTrackMetrics {
        let segs = self.vad.segments().to_vec();
        AudioTrackMetrics {
            raw_peak: self.raw_peak,
            has_signal: !segs.is_empty(),
            vad_segments: segs,
        }
    }
}

impl Drop for AudioTrackEncoder {
    fn drop(&mut self) {
        self.cancel();
    }
}

// ---------------- Pre-Meeting 15s Mic Tester (0% Idle CPU) ----------------

pub type MicTestCallback = Arc<dyn Fn(MicTestSnapshot) + Send + Sync>;

pub struct MicTester {
    state: Arc<Mutex<MicTestSnapshot>>,
    stop_flag: Arc<AtomicBool>,
    worker: Mutex<Option<JoinHandle<()>>>,
    on_state_changed: Mutex<Option<MicTestCallback>>,
}

impl MicTester {
    pub fn new() -> Self {
        Self {
            state: Arc::new(Mutex::new(MicTestSnapshot::default())),
            stop_flag: Arc::new(AtomicBool::new(false)),
            worker: Mutex::new(None),
            on_state_changed: Mutex::new(None),
        }
    }

    pub fn set_on_state_changed(&self, cb: Option<MicTestCallback>) {
        *self.on_state_changed.lock().unwrap() = cb;
    }

    pub fn is_active(&self) -> bool {
        self.state.lock().unwrap().active
    }

    pub fn snapshot(&self) -> MicTestSnapshot {
        let st = self.state.lock().unwrap();
        MicTestSnapshot {
            active: st.active,
            level: if st.active { st.level } else { 0.0 },
            peak: st.peak,
            device_name: st.device_name.clone(),
        }
    }

    pub fn start(&self, device_uid: Option<String>, duration_sec: f64) -> Result<String, String> {
        self.stop();

        let clamped_dur = duration_sec.clamp(0.3, 60.0);
        let requested_uid = device_uid
            .as_deref()
            .map(str::trim)
            .filter(|s| !s.is_empty())
            .map(ToOwned::to_owned);

        let resolved_name = resolve_mic_device_name(requested_uid.as_deref())?;

        let start_snap = {
            let mut st = self.state.lock().unwrap();
            st.active = true;
            st.level = 0.0;
            st.peak = 0.0;
            st.device_name = resolved_name.clone();
            st.clone()
        };

        self.stop_flag.store(false, Ordering::SeqCst);
        let state = Arc::clone(&self.state);
        let stop_flag = Arc::clone(&self.stop_flag);
        let cb = self.on_state_changed.lock().unwrap().clone();

        if let Some(ref f) = cb {
            f(start_snap);
        }

        let handle = thread::Builder::new()
            .name("meetnote-mic-tester".to_string())
            .spawn(move || {
                run_mic_test_loop(requested_uid, clamped_dur, state.clone(), stop_flag);
                let final_snap = {
                    let mut st = state.lock().unwrap();
                    let was_active = st.active;
                    st.active = false;
                    st.level = 0.0;
                    if was_active {
                        Some(st.clone())
                    } else {
                        None
                    }
                };
                if let (Some(f), Some(snap)) = (cb, final_snap) {
                    f(snap);
                }
            })
            .map_err(|e| format!("无法启动麦克风试音线程：{}", e))?;

        *self.worker.lock().unwrap() = Some(handle);
        Ok(resolved_name)
    }

    pub fn stop(&self) {
        self.stop_flag.store(true, Ordering::SeqCst);
        if let Some(h) = self.worker.lock().unwrap().take() {
            let _ = h.join();
        }
        let changed = {
            let mut st = self.state.lock().unwrap();
            if st.active {
                st.active = false;
                st.level = 0.0;
                Some(st.clone())
            } else {
                None
            }
        };
        if let Some(snap) = changed {
            if let Some(cb) = self.on_state_changed.lock().unwrap().clone() {
                cb(snap);
            }
        }
    }
}

impl Drop for MicTester {
    fn drop(&mut self) {
        self.stop();
    }
}

// ---------------- Native Windows WASAPI + Process Loopback Implementation ----------------

#[cfg(windows)]
mod win32_audio {
    use super::*;
    use std::mem::size_of;
    use std::ptr;

    use windows::core::{implement, Interface, GUID, HRESULT, PCWSTR, PROPVARIANT, PWSTR};
    use windows::Win32::Devices::FunctionDiscovery::PKEY_Device_FriendlyName;
    use windows::Win32::Foundation::{
        CloseHandle, HANDLE, RPC_E_CHANGED_MODE, S_FALSE, S_OK, WAIT_OBJECT_0,
    };
    use windows::Win32::Media::Audio::{
        eCapture, eConsole, eRender, ActivateAudioInterfaceAsync,
        IActivateAudioInterfaceAsyncOperation, IActivateAudioInterfaceCompletionHandler,
        IActivateAudioInterfaceCompletionHandler_Impl, IAudioCaptureClient, IAudioClient,
        IMMDevice, IMMDeviceEnumerator, MMDeviceEnumerator, AUDCLNT_BUFFERFLAGS_SILENT,
        AUDCLNT_SHAREMODE_SHARED, AUDCLNT_STREAMFLAGS_EVENTCALLBACK, AUDCLNT_STREAMFLAGS_LOOPBACK,
        AUDIOCLIENT_ACTIVATION_PARAMS, AUDIOCLIENT_ACTIVATION_PARAMS_0,
        AUDIOCLIENT_ACTIVATION_TYPE_PROCESS_LOOPBACK, AUDIOCLIENT_PROCESS_LOOPBACK_PARAMS,
        DEVICE_STATE_ACTIVE, PROCESS_LOOPBACK_MODE_INCLUDE_TARGET_PROCESS_TREE,
        VIRTUAL_AUDIO_DEVICE_PROCESS_LOOPBACK, WAVEFORMATEX, WAVEFORMATEXTENSIBLE, WAVE_FORMAT_PCM,
    };
    use windows::Win32::Media::KernelStreaming::{
        KSDATAFORMAT_SUBTYPE_PCM, WAVE_FORMAT_EXTENSIBLE,
    };
    use windows::Win32::Media::Multimedia::{
        KSDATAFORMAT_SUBTYPE_IEEE_FLOAT, WAVE_FORMAT_IEEE_FLOAT,
    };
    use windows::Win32::System::Com::{
        CoCreateInstance, CoInitializeEx, CoTaskMemFree, CoUninitialize, IAgileObject,
        IAgileObject_Impl, BLOB, CLSCTX_ALL, COINIT_MULTITHREADED, STGM_READ,
    };
    use windows::Win32::System::Threading::{CreateEventW, SetEvent, WaitForSingleObject};
    use windows::Win32::System::Variant::VT_BLOB;

    #[repr(C)]
    struct RawBlobPropVariant {
        vt: u16,
        w_reserved1: u16,
        w_reserved2: u16,
        w_reserved3: u16,
        blob: BLOB,
    }

    const _: () = assert!(size_of::<RawBlobPropVariant>() == size_of::<PROPVARIANT>());

    struct ComGuard {
        should_uninit: bool,
    }
    impl ComGuard {
        fn init_mta() -> Self {
            let hr = unsafe { CoInitializeEx(None, COINIT_MULTITHREADED) };
            let should_uninit = hr == S_OK || hr == S_FALSE;
            let _ = hr == RPC_E_CHANGED_MODE;
            Self { should_uninit }
        }
    }
    impl Drop for ComGuard {
        fn drop(&mut self) {
            if self.should_uninit {
                unsafe {
                    CoUninitialize();
                }
            }
        }
    }

    struct HandleGuard(HANDLE);
    unsafe impl Send for HandleGuard {}
    unsafe impl Sync for HandleGuard {}
    impl Drop for HandleGuard {
        fn drop(&mut self) {
            if !self.0.is_invalid() {
                unsafe {
                    let _ = CloseHandle(self.0);
                }
            }
        }
    }

    struct CoTaskMemGuard(*mut core::ffi::c_void);
    impl Drop for CoTaskMemGuard {
        fn drop(&mut self) {
            if !self.0.is_null() {
                unsafe {
                    CoTaskMemFree(Some(self.0));
                }
            }
        }
    }

    fn read_device_id(dev: &IMMDevice) -> Option<String> {
        let pwstr: PWSTR = unsafe { dev.GetId().ok()? };
        let _guard = CoTaskMemGuard(pwstr.0 as *mut _);
        unsafe { pwstr.to_string().ok() }.filter(|s| !s.trim().is_empty())
    }

    fn read_device_friendly_name(dev: &IMMDevice) -> Option<String> {
        let store = unsafe { dev.OpenPropertyStore(STGM_READ).ok()? };
        // windows-core PROPVARIANT implements Drop (PropVariantClear) and Display automatically.
        let pv = unsafe { store.GetValue(&PKEY_Device_FriendlyName).ok()? };
        let text = pv.to_string();
        let trimmed = text.trim();
        if trimmed.is_empty() {
            None
        } else {
            Some(trimmed.to_string())
        }
    }

    pub fn list_input_devices() -> Vec<AudioInputDeviceInfo> {
        let _com = ComGuard::init_mta();
        let Ok(enumerator): windows::core::Result<IMMDeviceEnumerator> =
            (unsafe { CoCreateInstance(&MMDeviceEnumerator, None, CLSCTX_ALL) })
        else {
            return Vec::new();
        };

        let default_uid = unsafe { enumerator.GetDefaultAudioEndpoint(eCapture, eConsole).ok() }
            .and_then(|d| read_device_id(&d));

        let Ok(collection) =
            (unsafe { enumerator.EnumAudioEndpoints(eCapture, DEVICE_STATE_ACTIVE) })
        else {
            return Vec::new();
        };
        let Ok(count) = (unsafe { collection.GetCount() }) else {
            return Vec::new();
        };

        let mut list = Vec::with_capacity(count as usize);
        for i in 0..count {
            let Ok(dev) = (unsafe { collection.Item(i) }) else {
                continue;
            };
            let Some(uid) = read_device_id(&dev) else {
                continue;
            };
            let name = read_device_friendly_name(&dev).unwrap_or_else(|| uid.clone());
            let is_default = default_uid.as_deref() == Some(uid.as_str());
            list.push(AudioInputDeviceInfo {
                uid,
                name,
                is_default,
            });
        }

        list.sort_by(|a, b| {
            b.is_default
                .cmp(&a.is_default)
                .then_with(|| a.name.to_lowercase().cmp(&b.name.to_lowercase()))
                .then_with(|| a.uid.cmp(&b.uid))
        });
        list
    }

    pub fn default_input_device_name() -> Option<String> {
        let _com = ComGuard::init_mta();
        let enumerator: IMMDeviceEnumerator =
            unsafe { CoCreateInstance(&MMDeviceEnumerator, None, CLSCTX_ALL).ok()? };
        let dev = unsafe { enumerator.GetDefaultAudioEndpoint(eCapture, eConsole).ok()? };
        read_device_friendly_name(&dev)
    }

    pub fn resolve_mic_device_name(device_uid: Option<&str>) -> Result<String, String> {
        let devices = list_input_devices();
        if devices.is_empty() {
            return Err("未检测到可用的麦克风输入设备".to_string());
        }
        if let Some(uid) = device_uid {
            if let Some(found) = devices.iter().find(|d| d.uid == uid) {
                return Ok(found.name.clone());
            }
        }
        if let Some(def) = devices.iter().find(|d| d.is_default) {
            return Ok(def.name.clone());
        }
        Ok(devices[0].name.clone())
    }

    #[derive(Clone, Copy)]
    enum SampleEncoding {
        Float32,
        Int16,
    }

    #[derive(Clone, Copy)]
    struct ParsedWaveFormat {
        sample_rate: u32,
        channels: usize,
        encoding: SampleEncoding,
    }

    unsafe fn parse_wave_format(wf: *const WAVEFORMATEX) -> Option<ParsedWaveFormat> {
        if wf.is_null() {
            return None;
        }
        let base = &*wf;
        let sample_rate = base.nSamplesPerSec;
        let channels = base.nChannels as usize;
        let bits = base.wBitsPerSample;
        if sample_rate == 0 || channels == 0 {
            return None;
        }
        let tag = base.wFormatTag as u32;
        if tag == WAVE_FORMAT_IEEE_FLOAT && bits == 32 {
            return Some(ParsedWaveFormat {
                sample_rate,
                channels,
                encoding: SampleEncoding::Float32,
            });
        }
        if tag == WAVE_FORMAT_PCM && bits == 16 {
            return Some(ParsedWaveFormat {
                sample_rate,
                channels,
                encoding: SampleEncoding::Int16,
            });
        }
        if tag == WAVE_FORMAT_EXTENSIBLE && base.cbSize >= 22 {
            let ext = &*(wf as *const WAVEFORMATEXTENSIBLE);
            let sub: GUID = ext.SubFormat;
            if sub == KSDATAFORMAT_SUBTYPE_IEEE_FLOAT && bits == 32 {
                return Some(ParsedWaveFormat {
                    sample_rate,
                    channels,
                    encoding: SampleEncoding::Float32,
                });
            }
            if sub == KSDATAFORMAT_SUBTYPE_PCM && bits == 16 {
                return Some(ParsedWaveFormat {
                    sample_rate,
                    channels,
                    encoding: SampleEncoding::Int16,
                });
            }
        }
        None
    }

    fn open_capture_device(
        enumerator: &IMMDeviceEnumerator,
        uid: Option<&str>,
    ) -> Result<IMMDevice, String> {
        if let Some(id_str) = uid {
            let wide: Vec<u16> = id_str.encode_utf16().chain(std::iter::once(0)).collect();
            if let Ok(dev) = unsafe { enumerator.GetDevice(PCWSTR(wide.as_ptr())) } {
                return Ok(dev);
            }
        }
        unsafe { enumerator.GetDefaultAudioEndpoint(eCapture, eConsole) }
            .map_err(|e| format!("无法打开默认麦克风设备：{:?}", e))
    }

    pub fn run_mic_test_loop(
        device_uid: Option<String>,
        duration_sec: f64,
        state: Arc<Mutex<MicTestSnapshot>>,
        stop_flag: Arc<AtomicBool>,
    ) {
        let _com = ComGuard::init_mta();
        let Ok(enumerator): windows::core::Result<IMMDeviceEnumerator> =
            (unsafe { CoCreateInstance(&MMDeviceEnumerator, None, CLSCTX_ALL) })
        else {
            return;
        };
        let Ok(device) = open_capture_device(&enumerator, device_uid.as_deref()) else {
            return;
        };
        let Ok(client) = (unsafe { device.Activate::<IAudioClient>(CLSCTX_ALL, None) }) else {
            return;
        };
        let Ok(mix_fmt_ptr) = (unsafe { client.GetMixFormat() }) else {
            return;
        };
        let _fmt_guard = CoTaskMemGuard(mix_fmt_ptr as *mut _);
        let Some(fmt) = (unsafe { parse_wave_format(mix_fmt_ptr) }) else {
            return;
        };

        if unsafe {
            client.Initialize(
                AUDCLNT_SHAREMODE_SHARED,
                0,
                1_000_000, // 100ms buffer
                0,
                mix_fmt_ptr,
                None,
            )
        }
        .is_err()
        {
            return;
        }
        let Ok(capture_client) = (unsafe { client.GetService::<IAudioCaptureClient>() }) else {
            return;
        };
        if unsafe { client.Start() }.is_err() {
            return;
        }

        let deadline = Instant::now() + Duration::from_secs_f64(duration_sec);
        let mut mono_buf: Vec<f32> = Vec::with_capacity(4096);

        while !stop_flag.load(Ordering::Relaxed) && Instant::now() < deadline {
            let mut got_packet = false;
            while let Ok(pkt_len) = unsafe { capture_client.GetNextPacketSize() } {
                if pkt_len == 0 {
                    break;
                }
                let mut data_ptr = ptr::null_mut();
                let mut num_frames = 0u32;
                let mut flags = 0u32;
                if unsafe {
                    capture_client.GetBuffer(&mut data_ptr, &mut num_frames, &mut flags, None, None)
                }
                .is_err()
                {
                    break;
                }
                got_packet = true;

                let is_silent = (flags & (AUDCLNT_BUFFERFLAGS_SILENT.0 as u32)) != 0;
                let level = if is_silent || data_ptr.is_null() || num_frames == 0 {
                    0.0
                } else {
                    let total_samples = (num_frames as usize) * fmt.channels;
                    match fmt.encoding {
                        SampleEncoding::Float32 => {
                            let sl = unsafe {
                                std::slice::from_raw_parts(data_ptr as *const f32, total_samples)
                            };
                            downmix_f32_to_mono(sl, fmt.channels, &mut mono_buf);
                        }
                        SampleEncoding::Int16 => {
                            let sl = unsafe {
                                std::slice::from_raw_parts(data_ptr as *const i16, total_samples)
                            };
                            downmix_i16_to_mono_f32(sl, fmt.channels, &mut mono_buf);
                        }
                    }
                    let mut sum_sq: f64 = 0.0;
                    for &s in &mono_buf {
                        sum_sq += (s as f64) * (s as f64);
                    }
                    let rms = if mono_buf.is_empty() {
                        0.0
                    } else {
                        (sum_sq / (mono_buf.len() as f64)).sqrt() as f32
                    };
                    (rms * 3.5).clamp(0.0, 1.0)
                };

                let _ = unsafe { capture_client.ReleaseBuffer(num_frames) };

                let mut st = state.lock().unwrap();
                if st.active {
                    st.level = level;
                    if level > st.peak {
                        st.peak = level;
                    }
                }
            }
            if !got_packet {
                thread::sleep(Duration::from_millis(15));
            }
        }

        let _ = unsafe { client.Stop() };
    }

    // ---- Windows 10 20348+ / Win11 Process Loopback Activation Handler ----

    #[implement(IActivateAudioInterfaceCompletionHandler, IAgileObject)]
    struct ProcessLoopbackHandler {
        event: Arc<HandleGuard>,
        result: Mutex<Option<windows::core::Result<IAudioClient>>>,
    }

    impl IAgileObject_Impl for ProcessLoopbackHandler_Impl {}

    impl IActivateAudioInterfaceCompletionHandler_Impl for ProcessLoopbackHandler_Impl {
        fn ActivateCompleted(
            &self,
            operation: Option<&IActivateAudioInterfaceAsyncOperation>,
        ) -> windows::core::Result<()> {
            let outcome = (|| -> windows::core::Result<IAudioClient> {
                let op = operation.ok_or_else(|| windows::core::Error::from(HRESULT(-1)))?;
                let mut hr = HRESULT(0);
                let mut unk = None;
                unsafe { op.GetActivateResult(&mut hr, &mut unk)? };
                hr.ok()?;
                let unk = unk.ok_or_else(|| windows::core::Error::from(HRESULT(-1)))?;
                unk.cast::<IAudioClient>()
            })();
            *self.result.lock().unwrap() = Some(outcome);
            unsafe {
                let _ = SetEvent(self.event.0);
            }
            Ok(())
        }
    }

    /// Attempts Windows 10 20348+ / Win11 Process Loopback for `target_pid` (including its process tree).
    /// Returns `(IAudioClient, ParsedWaveFormat, HandleGuard for sample event)` on success.
    fn activate_process_loopback_client(
        target_pid: u32,
    ) -> Result<(IAudioClient, ParsedWaveFormat, HandleGuard), String> {
        let done_event_raw = unsafe { CreateEventW(None, true, false, None) }
            .map_err(|e| format!("CreateEventW failed: {:?}", e))?;
        let done_event = Arc::new(HandleGuard(done_event_raw));

        let mut activation_params = AUDIOCLIENT_ACTIVATION_PARAMS {
            ActivationType: AUDIOCLIENT_ACTIVATION_TYPE_PROCESS_LOOPBACK,
            Anonymous: AUDIOCLIENT_ACTIVATION_PARAMS_0 {
                ProcessLoopbackParams: AUDIOCLIENT_PROCESS_LOOPBACK_PARAMS {
                    TargetProcessId: target_pid,
                    ProcessLoopbackMode: PROCESS_LOOPBACK_MODE_INCLUDE_TARGET_PROCESS_TREE,
                },
            },
        };

        // Stack-backed VT_BLOB PROPVARIANT view (no PropVariantClear on stack pointer!)
        let raw_pv = RawBlobPropVariant {
            vt: VT_BLOB.0,
            w_reserved1: 0,
            w_reserved2: 0,
            w_reserved3: 0,
            blob: BLOB {
                cbSize: size_of::<AUDIOCLIENT_ACTIVATION_PARAMS>() as u32,
                pBlobData: (&mut activation_params as *mut AUDIOCLIENT_ACTIVATION_PARAMS) as *mut u8,
            },
        };
        let pv_ptr = (&raw_pv as *const RawBlobPropVariant) as *const PROPVARIANT;

        let handler_obj = ProcessLoopbackHandler {
            event: Arc::clone(&done_event),
            result: Mutex::new(None),
        };
        let handler_iface: IActivateAudioInterfaceCompletionHandler = handler_obj.into();

        let _async_op = unsafe {
            ActivateAudioInterfaceAsync(
                VIRTUAL_AUDIO_DEVICE_PROCESS_LOOPBACK,
                &IAudioClient::IID,
                Some(pv_ptr),
                &handler_iface,
            )
        }
        .map_err(|e| format!("ActivateAudioInterfaceAsync failed: {:?}", e))?;

        let wait_res = unsafe { WaitForSingleObject(done_event.0, 3000) };
        if wait_res != WAIT_OBJECT_0 {
            return Err("Process Loopback 激活超时".to_string());
        }

        // Retrieve activation result safely via the implementation wrapper.
        let handler_impl: &ProcessLoopbackHandler = unsafe { windows::core::AsImpl::as_impl(&handler_iface) };
        let client = handler_impl
            .result
            .lock()
            .unwrap()
            .take()
            .ok_or_else(|| "Process Loopback 未返回 IAudioClient".to_string())?
            .map_err(|e| format!("Process Loopback GetActivateResult failed: {:?}", e))?;

        // Process Loopback does not implement GetMixFormat; initialize directly with 48kHz 2ch 16-bit PCM.
        let wf = WAVEFORMATEX {
            wFormatTag: WAVE_FORMAT_PCM as u16,
            nChannels: 2,
            nSamplesPerSec: 48_000,
            nAvgBytesPerSec: 48_000 * 4,
            nBlockAlign: 4,
            wBitsPerSample: 16,
            cbSize: 0,
        };

        let sample_event = unsafe { CreateEventW(None, false, false, None) }
            .map_err(|e| format!("CreateEventW(sample) failed: {:?}", e))?;
        let sample_guard = HandleGuard(sample_event);

        unsafe {
            client
                .Initialize(
                    AUDCLNT_SHAREMODE_SHARED,
                    AUDCLNT_STREAMFLAGS_LOOPBACK | AUDCLNT_STREAMFLAGS_EVENTCALLBACK,
                    0,
                    0,
                    &wf,
                    None,
                )
                .map_err(|e| format!("Process Loopback Initialize failed: {:?}", e))?;
            client
                .SetEventHandle(sample_event)
                .map_err(|e| format!("Process Loopback SetEventHandle failed: {:?}", e))?;
        }

        Ok((
            client,
            ParsedWaveFormat {
                sample_rate: 48_000,
                channels: 2,
                encoding: SampleEncoding::Int16,
            },
            sample_guard,
        ))
    }

    /// Standard WASAPI system default render loopback fallback (works on all Windows 10/11 builds).
    fn activate_system_loopback_client() -> Result<(IAudioClient, ParsedWaveFormat), String> {
        let enumerator: IMMDeviceEnumerator =
            unsafe { CoCreateInstance(&MMDeviceEnumerator, None, CLSCTX_ALL) }
                .map_err(|e| format!("MMDeviceEnumerator failed: {:?}", e))?;
        let dev = unsafe { enumerator.GetDefaultAudioEndpoint(eRender, eConsole) }
            .map_err(|e| format!("GetDefaultAudioEndpoint(eRender) failed: {:?}", e))?;
        let client: IAudioClient = unsafe { dev.Activate(CLSCTX_ALL, None) }
            .map_err(|e| format!("Activate IAudioClient(eRender) failed: {:?}", e))?;
        let mix_fmt_ptr = unsafe { client.GetMixFormat() }
            .map_err(|e| format!("GetMixFormat(eRender) failed: {:?}", e))?;
        let _fmt_guard = CoTaskMemGuard(mix_fmt_ptr as *mut _);
        let fmt = unsafe { parse_wave_format(mix_fmt_ptr) }
            .ok_or_else(|| "不支持的系统音频混音格式".to_string())?;

        unsafe {
            client
                .Initialize(
                    AUDCLNT_SHAREMODE_SHARED,
                    AUDCLNT_STREAMFLAGS_LOOPBACK,
                    10_000_000, // 1.0s buffer
                    0,
                    mix_fmt_ptr,
                    None,
                )
                .map_err(|e| format!("System Loopback Initialize failed: {:?}", e))?;
        }
        Ok((client, fmt))
    }

    fn activate_mic_client(uid: Option<&str>) -> Result<(IAudioClient, ParsedWaveFormat), String> {
        let enumerator: IMMDeviceEnumerator =
            unsafe { CoCreateInstance(&MMDeviceEnumerator, None, CLSCTX_ALL) }
                .map_err(|e| format!("MMDeviceEnumerator failed: {:?}", e))?;
        let dev = open_capture_device(&enumerator, uid)?;
        let client: IAudioClient = unsafe { dev.Activate(CLSCTX_ALL, None) }
            .map_err(|e| format!("Activate IAudioClient(eCapture) failed: {:?}", e))?;
        let mix_fmt_ptr = unsafe { client.GetMixFormat() }
            .map_err(|e| format!("GetMixFormat(eCapture) failed: {:?}", e))?;
        let _fmt_guard = CoTaskMemGuard(mix_fmt_ptr as *mut _);
        let fmt = unsafe { parse_wave_format(mix_fmt_ptr) }
            .ok_or_else(|| "不支持的麦克风音频格式".to_string())?;

        unsafe {
            client
                .Initialize(
                    AUDCLNT_SHAREMODE_SHARED,
                    0,
                    10_000_000, // 1.0s buffer
                    0,
                    mix_fmt_ptr,
                    None,
                )
                .map_err(|e| format!("Mic Initialize failed: {:?}", e))?;
        }
        Ok((client, fmt))
    }

    fn drain_capture_loop(
        client: IAudioClient,
        fmt: ParsedWaveFormat,
        sample_event: Option<HandleGuard>,
        encoder: Arc<Mutex<AudioTrackEncoder>>,
        stop_flag: Arc<AtomicBool>,
        paused_flag: Arc<AtomicBool>,
        elapsed_fn: Arc<dyn Fn() -> f64 + Send + Sync>,
    ) -> Result<(), String> {
        let capture_client: IAudioCaptureClient = unsafe { client.GetService() }
            .map_err(|e| format!("GetService(IAudioCaptureClient) failed: {:?}", e))?;
        unsafe { client.Start() }.map_err(|e| format!("IAudioClient::Start failed: {:?}", e))?;

        let mut resampler = MonoResampler::new(fmt.sample_rate, TARGET_SAMPLE_RATE);
        let mut mono_buf: Vec<f32> = Vec::with_capacity(4096);
        let mut out_i16: Vec<i16> = Vec::with_capacity(4096);
        let mut last_packet_at = Instant::now();

        while !stop_flag.load(Ordering::Relaxed) {
            if let Some(ref ev) = sample_event {
                unsafe {
                    let _ = WaitForSingleObject(ev.0, 25);
                }
            }

            let mut got_any = false;
            loop {
                let pkt_len = match unsafe { capture_client.GetNextPacketSize() } {
                    Ok(n) => n,
                    Err(e) => {
                        let _ = unsafe { client.Stop() };
                        return Err(format!("GetNextPacketSize failed: {:?}", e));
                    }
                };
                if pkt_len == 0 {
                    break;
                }
                let mut data_ptr = ptr::null_mut();
                let mut num_frames = 0u32;
                let mut flags = 0u32;
                if let Err(e) = unsafe {
                    capture_client.GetBuffer(&mut data_ptr, &mut num_frames, &mut flags, None, None)
                } {
                    let _ = unsafe { client.Stop() };
                    return Err(format!("GetBuffer failed: {:?}", e));
                }

                got_any = true;
                last_packet_at = Instant::now();
                let is_paused = paused_flag.load(Ordering::Relaxed);
                let is_silent = (flags & (AUDCLNT_BUFFERFLAGS_SILENT.0 as u32)) != 0;

                if !is_paused && num_frames > 0 {
                    let frames_usize = num_frames as usize;
                    if is_silent || data_ptr.is_null() {
                        mono_buf.clear();
                        mono_buf.resize(frames_usize, 0.0);
                    } else {
                        let total_samples = frames_usize * fmt.channels;
                        match fmt.encoding {
                            SampleEncoding::Float32 => {
                                let sl = unsafe {
                                    std::slice::from_raw_parts(
                                        data_ptr as *const f32,
                                        total_samples,
                                    )
                                };
                                downmix_f32_to_mono(sl, fmt.channels, &mut mono_buf);
                            }
                            SampleEncoding::Int16 => {
                                let sl = unsafe {
                                    std::slice::from_raw_parts(
                                        data_ptr as *const i16,
                                        total_samples,
                                    )
                                };
                                downmix_i16_to_mono_f32(sl, fmt.channels, &mut mono_buf);
                            }
                        }
                    }

                    out_i16.clear();
                    resampler.push_mono_f32(&mono_buf, &mut out_i16);
                    let elapsed_sec = elapsed_fn();
                    if let Ok(mut enc) = encoder.lock() {
                        enc.append_aligned(&mut out_i16, elapsed_sec);
                    }
                }

                let _ = unsafe { capture_client.ReleaseBuffer(num_frames) };
            }

            if !got_any {
                if paused_flag.load(Ordering::Relaxed)
                    || last_packet_at.elapsed() > Duration::from_millis(250)
                {
                    if let Ok(mut enc) = encoder.lock() {
                        enc.set_idle_level();
                    }
                }
                if sample_event.is_none() {
                    thread::sleep(Duration::from_millis(12));
                }
            }
        }

        let _ = unsafe { client.Stop() };
        Ok(())
    }

    pub fn run_remote_capture_thread(
        target_pid: Option<u32>,
        encoder: Arc<Mutex<AudioTrackEncoder>>,
        stop_flag: Arc<AtomicBool>,
        paused_flag: Arc<AtomicBool>,
        elapsed_fn: Arc<dyn Fn() -> f64 + Send + Sync>,
    ) {
        let _com = ComGuard::init_mta();
        let mut try_process_loopback = target_pid;
        let mut retries = 0u32;

        while !stop_flag.load(Ordering::Relaxed) && retries < 6 {
            let open_res = if let Some(pid) = try_process_loopback {
                match activate_process_loopback_client(pid) {
                    Ok((c, f, ev)) => Ok((c, f, Some(ev))),
                    Err(_) => {
                        // Gracefully fall back to system default WASAPI loopback on older Win10 or exited process
                        try_process_loopback = None;
                        activate_system_loopback_client().map(|(c, f)| (c, f, None))
                    }
                }
            } else {
                activate_system_loopback_client().map(|(c, f)| (c, f, None))
            };

            match open_res {
                Ok((client, fmt, ev)) => {
                    let res = drain_capture_loop(
                        client,
                        fmt,
                        ev,
                        Arc::clone(&encoder),
                        Arc::clone(&stop_flag),
                        Arc::clone(&paused_flag),
                        Arc::clone(&elapsed_fn),
                    );
                    if res.is_ok() || stop_flag.load(Ordering::Relaxed) {
                        break;
                    }
                    // On stream invalidation (e.g. audio output device switched), retry with system loopback
                    try_process_loopback = None;
                    retries += 1;
                    thread::sleep(Duration::from_millis(300));
                }
                Err(_) => {
                    retries += 1;
                    thread::sleep(Duration::from_millis(400));
                }
            }
        }
    }

    pub fn run_mic_capture_thread(
        mic_uid: Option<String>,
        encoder: Arc<Mutex<AudioTrackEncoder>>,
        stop_flag: Arc<AtomicBool>,
        paused_flag: Arc<AtomicBool>,
        elapsed_fn: Arc<dyn Fn() -> f64 + Send + Sync>,
    ) {
        let _com = ComGuard::init_mta();
        let mut active_uid = mic_uid;
        let mut retries = 0u32;

        while !stop_flag.load(Ordering::Relaxed) && retries < 6 {
            match activate_mic_client(active_uid.as_deref()) {
                Ok((client, fmt)) => {
                    let res = drain_capture_loop(
                        client,
                        fmt,
                        None,
                        Arc::clone(&encoder),
                        Arc::clone(&stop_flag),
                        Arc::clone(&paused_flag),
                        Arc::clone(&elapsed_fn),
                    );
                    if res.is_ok() || stop_flag.load(Ordering::Relaxed) {
                        break;
                    }
                    // Device disconnected (e.g. Bluetooth) -> fall back to system default mic
                    active_uid = None;
                    retries += 1;
                    thread::sleep(Duration::from_millis(300));
                }
                Err(_) => {
                    active_uid = None;
                    retries += 1;
                    thread::sleep(Duration::from_millis(400));
                }
            }
        }
    }
}

#[cfg(windows)]
pub fn list_input_devices() -> Vec<AudioInputDeviceInfo> {
    win32_audio::list_input_devices()
}

#[cfg(not(windows))]
pub fn list_input_devices() -> Vec<AudioInputDeviceInfo> {
    Vec::new()
}

#[cfg(windows)]
pub fn default_input_device_name() -> Option<String> {
    win32_audio::default_input_device_name()
}

#[cfg(not(windows))]
pub fn default_input_device_name() -> Option<String> {
    None
}

#[cfg(windows)]
fn resolve_mic_device_name(device_uid: Option<&str>) -> Result<String, String> {
    win32_audio::resolve_mic_device_name(device_uid)
}

#[cfg(not(windows))]
fn resolve_mic_device_name(device_uid: Option<&str>) -> Result<String, String> {
    Ok(device_uid
        .map(|s| format!("Mock Mic ({})", s))
        .unwrap_or_else(|| "系统默认麦克风".to_string()))
}

#[cfg(windows)]
fn run_mic_test_loop(
    device_uid: Option<String>,
    duration_sec: f64,
    state: Arc<Mutex<MicTestSnapshot>>,
    stop_flag: Arc<AtomicBool>,
) {
    win32_audio::run_mic_test_loop(device_uid, duration_sec, state, stop_flag);
}

#[cfg(not(windows))]
fn run_mic_test_loop(
    _device_uid: Option<String>,
    duration_sec: f64,
    _state: Arc<Mutex<MicTestSnapshot>>,
    stop_flag: Arc<AtomicBool>,
) {
    let deadline = Instant::now() + Duration::from_secs_f64(duration_sec);
    while !stop_flag.load(Ordering::Relaxed) && Instant::now() < deadline {
        thread::sleep(Duration::from_millis(20));
    }
}

#[cfg(windows)]
pub fn run_remote_capture_thread(
    target_pid: Option<u32>,
    encoder: Arc<Mutex<AudioTrackEncoder>>,
    stop_flag: Arc<AtomicBool>,
    paused_flag: Arc<AtomicBool>,
    elapsed_fn: Arc<dyn Fn() -> f64 + Send + Sync>,
) {
    win32_audio::run_remote_capture_thread(target_pid, encoder, stop_flag, paused_flag, elapsed_fn);
}

#[cfg(not(windows))]
pub fn run_remote_capture_thread(
    _target_pid: Option<u32>,
    _encoder: Arc<Mutex<AudioTrackEncoder>>,
    stop_flag: Arc<AtomicBool>,
    _paused_flag: Arc<AtomicBool>,
    _elapsed_fn: Arc<dyn Fn() -> f64 + Send + Sync>,
) {
    while !stop_flag.load(Ordering::Relaxed) {
        thread::sleep(Duration::from_millis(50));
    }
}

#[cfg(windows)]
pub fn run_mic_capture_thread(
    mic_uid: Option<String>,
    encoder: Arc<Mutex<AudioTrackEncoder>>,
    stop_flag: Arc<AtomicBool>,
    paused_flag: Arc<AtomicBool>,
    elapsed_fn: Arc<dyn Fn() -> f64 + Send + Sync>,
) {
    win32_audio::run_mic_capture_thread(mic_uid, encoder, stop_flag, paused_flag, elapsed_fn);
}

#[cfg(not(windows))]
pub fn run_mic_capture_thread(
    _mic_uid: Option<String>,
    _encoder: Arc<Mutex<AudioTrackEncoder>>,
    stop_flag: Arc<AtomicBool>,
    _paused_flag: Arc<AtomicBool>,
    _elapsed_fn: Arc<dyn Fn() -> f64 + Send + Sync>,
) {
    while !stop_flag.load(Ordering::Relaxed) {
        thread::sleep(Duration::from_millis(50));
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn resampler_48k_to_24k_halves_sample_count() {
        let mut r = MonoResampler::new(48_000, 24_000);
        let input: Vec<f32> = (0..480)
            .map(|i| (2.0 * std::f32::consts::PI * 1000.0 * (i as f32) / 48000.0).sin() * 0.5)
            .collect();
        let mut out = Vec::new();
        r.push_mono_f32(&input, &mut out);
        assert_eq!(out.len(), 240);
        assert_eq!(r.src_rate(), 48_000);
    }

    #[test]
    fn streaming_vad_detects_speech_burst_and_ignores_silence() {
        let mut vad = StreamingVad::new(24_000);
        // 1s silence
        vad.feed_silence(24_000, 0);
        // 1s speech-band 1kHz tone at -12 dBFS (well above -36 dBFS floor)
        let mut speech = Vec::with_capacity(24_000);
        for i in 0..24_000 {
            let v = (2.0 * std::f32::consts::PI * 1000.0 * (i as f32) / 24_000.0).sin() * 0.25;
            speech.push(f32_to_i16(v));
        }
        vad.feed_samples(&speech, 24_000);
        // 1s silence
        vad.feed_silence(24_000, 48_000);

        let segs = vad.finalize(72_000);
        assert_eq!(segs.len(), 1);
        assert!(segs[0].start_ms <= 1100);
        assert!(segs[0].end_ms >= 1900);
    }

    #[test]
    fn downmix_and_pcm_metering_match_expected_levels() {
        let stereo_f32 = vec![0.5f32, -0.5, 0.4, 0.4, 0.2, 0.6];
        let mut mono = Vec::new();
        downmix_f32_to_mono(&stereo_f32, 2, &mut mono);
        assert_eq!(mono.len(), 3);
        assert!((mono[0] - 0.0).abs() < 1e-6);
        assert!((mono[1] - 0.4).abs() < 1e-6);
        assert!((mono[2] - 0.4).abs() < 1e-6);

        let stereo_i16 = vec![16384i16, 16384, -16384, -16384];
        downmix_i16_to_mono_f32(&stereo_i16, 2, &mut mono);
        assert_eq!(mono.len(), 2);
        assert!((mono[0] - 0.5).abs() < 1e-4);
        assert!((mono[1] + 0.5).abs() < 1e-4);

        let samples = vec![10000i16; 240];
        let (lvl, peak) = compute_pcm_i16_levels(&samples);
        assert!(lvl > 0.9 && lvl <= 1.0);
        assert!((peak - (10000.0 / 32768.0)).abs() < 1e-3);
    }
}
