use std::collections::HashSet;
use std::fs;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::{Arc, Mutex};
use std::thread::{self, JoinHandle};
use std::time::{Duration, Instant};

use crate::audio::{
    default_input_device_name, list_input_devices, run_mic_capture_thread,
    run_remote_capture_thread, AudioTrackEncoder, MicTester,
};
use crate::protocol::{
    compute_effective_elapsed, compute_total_paused_seconds, evaluate_disk_space, now_iso8601,
    round_1, round_2, CaptureRequest, CaptureResult, CaptureStatus, DiskSpaceStatus,
};
use crate::video::{
    capture_target_bgra, display_rect_to_target, fit_dimensions, fit_meeting_canvas_dimensions,
    is_pure_black_frame, scale_letterbox_bgra, CaptureTarget, VideoPipeEncoder,
};
use crate::window_finder::{
    best_display_for_tencent_windows, detect_self_screen_share_target, enumerate_displays,
    enumerate_windows, has_meeting_topic_or_id, identify_lobby_window_ids, index_windows_by_id,
    is_dedicated_chinese_room_window, is_screen_share_title, matches_tencent_process,
    select_best_meeting_room_candidate, DisplayCandidate, MeetingWindowCandidate,
    SelfScreenShareTarget,
};

pub type StatusCallback = Arc<dyn Fn(CaptureStatus) + Send + Sync>;
pub type LowDiskStopCallback = Arc<dyn Fn(String) + Send + Sync>;
pub type InCallProvider = Arc<dyn Fn() -> bool + Send + Sync>;

struct ActiveSession {
    request: CaptureRequest,
    started_at_iso: String,
    start_instant: Instant,
    is_paused: bool,
    pause_started_sec: Option<f64>,
    paused_duration_sec: f64,

    video_source_override: String, // "auto" | "meeting_window" | "display"
    manual_display_id: Option<u32>,
    active_video_kind: String, // "meeting_window" | "self_share_window" | "self_share_display" | "manual_display" | "display"
    target_title: String,
    active_window_id: Option<u32>,
    last_meeting_window_id: Option<u32>,
    known_lobby_ids: HashSet<u32>,
    active_display_id: u32,
    active_tencent_pids: HashSet<u32>,
    current_target: CaptureTarget,

    width: i32,
    height: i32,
    fps: i32,
    active_mic_name: Option<String>,
    selected_mic_uid: Option<String>,
    low_disk_warning: bool,
    did_trigger_low_disk_stop: bool,

    raw_video_path: PathBuf,
    remote_audio_path: PathBuf,
    mic_audio_path: PathBuf,

    muted_mic_accum_sec: f64,
    last_mute_check_sec: f64,
    mic_muted_warning: bool,

    frames_written: Arc<AtomicU64>,
    stop_flag: Arc<AtomicBool>,
    paused_flag: Arc<AtomicBool>,

    remote_encoder: Option<Arc<Mutex<AudioTrackEncoder>>>,
    mic_encoder: Option<Arc<Mutex<AudioTrackEncoder>>>,

    video_thread: Option<JoinHandle<()>>,
    remote_audio_thread: Option<JoinHandle<()>>,
    mic_audio_thread: Option<JoinHandle<()>>,
    monitor_thread: Option<JoinHandle<()>>,
}

struct EngineCallbacks {
    on_state_changed: Option<StatusCallback>,
    on_low_disk_auto_stop: Option<LowDiskStopCallback>,
    is_tencent_in_call: Option<InCallProvider>,
}

pub struct CaptureEngine {
    ffmpeg_path: PathBuf,
    session: Arc<Mutex<Option<ActiveSession>>>,
    is_stopping: AtomicBool,
    last_error: Mutex<Option<String>>,
    cached_idle_mic_name: Mutex<Option<String>>,
    callbacks: Arc<Mutex<EngineCallbacks>>,
    pub mic_tester: Arc<MicTester>,
}

impl CaptureEngine {
    pub fn new(ffmpeg_path: PathBuf) -> Self {
        let idle_mic = default_input_device_name();
        Self {
            ffmpeg_path,
            session: Arc::new(Mutex::new(None)),
            is_stopping: AtomicBool::new(false),
            last_error: Mutex::new(None),
            cached_idle_mic_name: Mutex::new(idle_mic),
            callbacks: Arc::new(Mutex::new(EngineCallbacks {
                on_state_changed: None,
                on_low_disk_auto_stop: None,
                is_tencent_in_call: None,
            })),
            mic_tester: Arc::new(MicTester::new()),
        }
    }

    pub fn set_callbacks(
        &self,
        on_state_changed: Option<StatusCallback>,
        on_low_disk_auto_stop: Option<LowDiskStopCallback>,
        is_tencent_in_call: Option<InCallProvider>,
    ) {
        let mut cbs = self.callbacks.lock().unwrap();
        cbs.on_state_changed = on_state_changed;
        cbs.on_low_disk_auto_stop = on_low_disk_auto_stop;
        cbs.is_tencent_in_call = is_tencent_in_call;
    }

    pub fn current_status(&self) -> CaptureStatus {
        let mic_test = self.mic_tester.snapshot();
        let last_err = self.last_error.lock().unwrap().clone();

        let guard = self.session.lock().unwrap();
        if let Some(ref s) = *guard {
            let now_sec = s.start_instant.elapsed().as_secs_f64();
            let elapsed = compute_effective_elapsed(
                now_sec,
                0.0,
                s.is_paused,
                s.pause_started_sec,
                s.paused_duration_sec,
            );
            let total_paused = compute_total_paused_seconds(
                now_sec,
                s.is_paused,
                s.pause_started_sec,
                s.paused_duration_sec,
            );
            let (mic_level, mic_peak) = s
                .mic_encoder
                .as_ref()
                .and_then(|e| e.lock().ok().map(|g| (g.latest_level(), g.peak_level())))
                .unwrap_or((0.0, 0.0));
            let (remote_level, remote_peak) = s
                .remote_encoder
                .as_ref()
                .and_then(|e| e.lock().ok().map(|g| (g.latest_level(), g.peak_level())))
                .unwrap_or((0.0, 0.0));

            return CaptureStatus {
                is_recording: true,
                is_paused: s.is_paused,
                paused_seconds: round_1(total_paused),
                meeting_id: Some(s.request.meeting_id.clone()),
                mode: Some(s.request.mode.clone()),
                target_title: if s.target_title.is_empty() {
                    None
                } else {
                    Some(s.target_title.clone())
                },
                output_dir: Some(s.request.output_dir.clone()),
                started_at: Some(s.started_at_iso.clone()),
                elapsed_seconds: round_1(elapsed),
                frames_written: s.frames_written.load(Ordering::Relaxed),
                width: s.width,
                height: s.height,
                fps: s.fps,
                mic_level: if s.is_paused { 0.0 } else { mic_level },
                remote_level: if s.is_paused { 0.0 } else { remote_level },
                mic_peak,
                remote_peak,
                mic_muted_warning: !s.is_paused && s.mic_muted_warning,
                auto_started: s.request.auto_started,
                last_error: last_err,
                video_source_mode: s.video_source_override.clone(),
                active_video_kind: s.active_video_kind.clone(),
                active_mic_name: s.active_mic_name.clone(),
                mic_device_uid: s.selected_mic_uid.clone(),
                low_disk_warning: s.low_disk_warning,
                mic_test_active: mic_test.active,
                mic_test_level: mic_test.level,
                mic_test_peak: mic_test.peak,
            };
        }
        drop(guard);

        let idle_mic = default_input_device_name()
            .or_else(|| self.cached_idle_mic_name.lock().unwrap().clone());
        *self.cached_idle_mic_name.lock().unwrap() = idle_mic.clone();

        CaptureStatus {
            is_recording: false,
            is_paused: false,
            paused_seconds: 0.0,
            meeting_id: None,
            mode: None,
            target_title: None,
            output_dir: None,
            started_at: None,
            elapsed_seconds: 0.0,
            frames_written: 0,
            width: 0,
            height: 0,
            fps: 10,
            mic_level: 0.0,
            remote_level: 0.0,
            mic_peak: 0.0,
            remote_peak: 0.0,
            mic_muted_warning: false,
            auto_started: false,
            last_error: last_err,
            video_source_mode: "auto".to_string(),
            active_video_kind: "meeting_window".to_string(),
            active_mic_name: idle_mic,
            mic_device_uid: None,
            low_disk_warning: false,
            mic_test_active: mic_test.active,
            mic_test_level: mic_test.level,
            mic_test_peak: mic_test.peak,
        }
    }

    pub fn is_recording(&self) -> bool {
        self.session.lock().unwrap().is_some()
    }

    pub fn start(&self, request: CaptureRequest) -> Result<CaptureStatus, String> {
        if self.is_stopping.load(Ordering::SeqCst) || self.session.lock().unwrap().is_some() {
            return Err("当前已有正在进行的录制任务".to_string());
        }

        // Stop pre-meeting mic test cleanly before opening WASAPI recording stream.
        self.mic_tester.stop();

        let out_dir = PathBuf::from(&request.output_dir);
        fs::create_dir_all(&out_dir)
            .map_err(|e| format!("无法创建会议输出目录 ({}): {}", out_dir.display(), e))?;

        // Pre-start disk space guard (< 500 MB refuses start; < 2 GB sets warning)
        let mut initial_low_disk = false;
        if let Some(avail) = available_disk_space_bytes(&out_dir) {
            match evaluate_disk_space(avail) {
                DiskSpaceStatus::Critical(bytes) => {
                    let mb = bytes / (1024 * 1024);
                    return Err(format!(
                        "磁盘可用空间不足（剩余 {} MB，至少需要 500 MB），请清理磁盘空间后再开始录制",
                        mb
                    ));
                }
                DiskSpaceStatus::Warning(_) => initial_low_disk = true,
                DiskSpaceStatus::Ok => initial_low_disk = false,
            }
        }

        let displays = enumerate_displays();
        if displays.is_empty() {
            return Err("未检测到可用显示器".to_string());
        }
        let all_windows = enumerate_windows();
        let in_call_now = self
            .callbacks
            .lock()
            .unwrap()
            .is_tencent_in_call
            .as_ref()
            .map_or(false, |f| f());

        let initial_override = match request.mode.as_str() {
            "tencent_app" => match request.video_source_mode.as_deref().map(str::trim) {
                Some("meeting_window") => "meeting_window",
                Some("display") => "display",
                _ => "auto",
            },
            "window" => "meeting_window",
            _ => "display",
        }
        .to_string();

        let resolved = resolve_initial_target(
            &request,
            &displays,
            &all_windows,
            in_call_now,
            &initial_override,
        )?;

        let clamped_fps = request.fps.clamp(1, 30);
        let (canvas_w, canvas_h) = if request.mode == "tencent_app" {
            fit_meeting_canvas_dimensions(
                resolved.source_width,
                resolved.source_height,
                request.max_width,
                request.max_height,
            )
        } else {
            fit_dimensions(
                resolved.source_width,
                resolved.source_height,
                request.max_width,
                request.max_height,
            )
        };

        let raw_video_path = out_dir.join("raw_video.mp4");
        let remote_audio_path = out_dir.join("remote.m4a");
        let mic_audio_path = out_dir.join("mic.m4a");

        // Resolve requested mic UID
        let requested_uid = request.normalized_mic_uid();
        let all_mics = list_input_devices();
        let (effective_mic_uid, active_mic_name) = if let Some(ref uid) = requested_uid {
            if let Some(found) = all_mics.iter().find(|d| d.uid == *uid) {
                (Some(found.uid.clone()), Some(found.name.clone()))
            } else {
                let def = all_mics
                    .iter()
                    .find(|d| d.is_default)
                    .or(all_mics.first())
                    .map(|d| d.name.clone());
                (None, def)
            }
        } else {
            let def = all_mics
                .iter()
                .find(|d| d.is_default)
                .or(all_mics.first())
                .map(|d| d.name.clone());
            (None, def)
        };

        // Start FFmpeg encoders (video + remote audio + mic audio)
        let video_encoder = VideoPipeEncoder::start(
            &self.ffmpeg_path,
            &raw_video_path,
            canvas_w,
            canvas_h,
            clamped_fps,
        )?;

        let remote_encoder = if request.capture_system_audio {
            match AudioTrackEncoder::start(&self.ffmpeg_path, &remote_audio_path) {
                Ok(enc) => Some(Arc::new(Mutex::new(enc))),
                Err(e) => {
                    drop(video_encoder);
                    return Err(e);
                }
            }
        } else {
            None
        };

        let mic_encoder = if request.capture_mic {
            match AudioTrackEncoder::start(&self.ffmpeg_path, &mic_audio_path) {
                Ok(enc) => Some(Arc::new(Mutex::new(enc))),
                Err(e) => {
                    drop(video_encoder);
                    if let Some(r) = remote_encoder {
                        r.lock().unwrap().cancel();
                    }
                    return Err(e);
                }
            }
        } else {
            None
        };

        let stop_flag = Arc::new(AtomicBool::new(false));
        let paused_flag = Arc::new(AtomicBool::new(false));
        let frames_written = Arc::new(AtomicU64::new(0));
        let start_instant = Instant::now();
        let started_at_iso = now_iso8601();

        // Pick primary Tencent Meeting PID for Windows 10 20348+ / Win11 Process Loopback
        let process_loopback_pid = if request.mode == "tencent_app" {
            resolved.primary_tencent_pid
        } else {
            None
        };

        let session_arc = Arc::clone(&self.session);
        let elapsed_fn: Arc<dyn Fn() -> f64 + Send + Sync> = {
            let sess = Arc::clone(&session_arc);
            Arc::new(move || {
                let guard = sess.lock().unwrap();
                if let Some(ref s) = *guard {
                    let now = s.start_instant.elapsed().as_secs_f64();
                    compute_effective_elapsed(
                        now,
                        0.0,
                        s.is_paused,
                        s.pause_started_sec,
                        s.paused_duration_sec,
                    )
                } else {
                    0.0
                }
            })
        };

        // Insert active session state before spawning worker threads (sleep prevention runs on monitor thread for Win32 thread affinity)
        {
            let mut guard = self.session.lock().unwrap();
            *guard = Some(ActiveSession {
                request: request.clone(),
                started_at_iso,
                start_instant,
                is_paused: false,
                pause_started_sec: None,
                paused_duration_sec: 0.0,
                video_source_override: initial_override.clone(),
                manual_display_id: if request.mode == "display" || initial_override == "display" {
                    Some(resolved.display_id)
                } else {
                    None
                },
                active_video_kind: resolved.active_video_kind,
                target_title: resolved.title,
                active_window_id: resolved.window_id,
                last_meeting_window_id: resolved.last_meeting_window_id,
                known_lobby_ids: resolved.known_lobby_ids,
                active_display_id: resolved.display_id,
                active_tencent_pids: resolved.tencent_pids,
                current_target: resolved.target,
                width: canvas_w,
                height: canvas_h,
                fps: clamped_fps,
                active_mic_name,
                selected_mic_uid: requested_uid,
                low_disk_warning: initial_low_disk,
                did_trigger_low_disk_stop: false,
                raw_video_path,
                remote_audio_path,
                mic_audio_path,
                muted_mic_accum_sec: 0.0,
                last_mute_check_sec: 0.0,
                mic_muted_warning: false,
                frames_written: Arc::clone(&frames_written),
                stop_flag: Arc::clone(&stop_flag),
                paused_flag: Arc::clone(&paused_flag),
                remote_encoder: remote_encoder.clone(),
                mic_encoder: mic_encoder.clone(),
                video_thread: None,
                remote_audio_thread: None,
                mic_audio_thread: None,
                monitor_thread: None,
            });
        }

        // Spawn video capture thread
        let video_thread = {
            let sess = Arc::clone(&self.session);
            let stop = Arc::clone(&stop_flag);
            let paused = Arc::clone(&paused_flag);
            let frames = Arc::clone(&frames_written);
            let elapsed_cb = Arc::clone(&elapsed_fn);
            let w = canvas_w as usize;
            let h = canvas_h as usize;
            let fps = clamped_fps;
            thread::Builder::new()
                .name("meetnote-video-cap".to_string())
                .spawn(move || {
                    run_video_capture_loop(
                        video_encoder,
                        sess,
                        stop,
                        paused,
                        frames,
                        elapsed_cb,
                        w,
                        h,
                        fps,
                    );
                })
                .ok()
        };

        // Spawn remote audio capture thread (Process Loopback -> System Loopback fallback)
        let remote_audio_thread = remote_encoder.map(|enc| {
            let stop = Arc::clone(&stop_flag);
            let paused = Arc::clone(&paused_flag);
            let elapsed_cb = Arc::clone(&elapsed_fn);
            thread::Builder::new()
                .name("meetnote-remote-audio".to_string())
                .spawn(move || {
                    run_remote_capture_thread(process_loopback_pid, enc, stop, paused, elapsed_cb);
                })
                .ok()
        })
        .flatten();

        // Spawn mic audio capture thread (WASAPI eCapture)
        let mic_audio_thread = mic_encoder.map(|enc| {
            let stop = Arc::clone(&stop_flag);
            let paused = Arc::clone(&paused_flag);
            let elapsed_cb = Arc::clone(&elapsed_fn);
            thread::Builder::new()
                .name("meetnote-mic-audio".to_string())
                .spawn(move || {
                    run_mic_capture_thread(effective_mic_uid, enc, stop, paused, elapsed_cb);
                })
                .ok()
        })
        .flatten();

        // Spawn active-recording monitor thread (2s Tencent self-share hot-tracking + 10s disk guard + 30s muted-mic warning)
        let monitor_thread = {
            let sess = Arc::clone(&self.session);
            let cbs = Arc::clone(&self.callbacks);
            let stop = Arc::clone(&stop_flag);
            let out_dir_mon = out_dir.clone();
            let mode_mon = request.mode.clone();
            let mic_tester_mon = Arc::clone(&self.mic_tester);
            thread::Builder::new()
                .name("meetnote-rec-monitor".to_string())
                .spawn(move || {
                    run_recording_monitor_loop(
                        sess,
                        cbs,
                        stop,
                        out_dir_mon,
                        mode_mon,
                        mic_tester_mon,
                    );
                })
                .ok()
        };

        {
            let mut guard = self.session.lock().unwrap();
            if let Some(ref mut s) = *guard {
                s.video_thread = video_thread;
                s.remote_audio_thread = remote_audio_thread;
                s.mic_audio_thread = mic_audio_thread;
                s.monitor_thread = monitor_thread;
            }
        }

        *self.last_error.lock().unwrap() = None;
        let status = self.current_status();
        self.emit_state_changed(status.clone());
        Ok(status)
    }

    pub fn pause(&self) -> Result<CaptureStatus, String> {
        let changed = {
            let mut guard = self.session.lock().unwrap();
            let Some(ref mut s) = *guard else {
                return Err("当前没有正在进行的录制任务".to_string());
            };
            if s.is_paused {
                false
            } else {
                s.is_paused = true;
                s.pause_started_sec = Some(s.start_instant.elapsed().as_secs_f64());
                s.paused_flag.store(true, Ordering::SeqCst);
                true
            }
        };
        let status = self.current_status();
        if changed {
            self.emit_state_changed(status.clone());
        }
        Ok(status)
    }

    pub fn resume(&self) -> Result<CaptureStatus, String> {
        let changed = {
            let mut guard = self.session.lock().unwrap();
            let Some(ref mut s) = *guard else {
                return Err("当前没有正在进行的录制任务".to_string());
            };
            if !s.is_paused {
                false
            } else {
                let now = s.start_instant.elapsed().as_secs_f64();
                if let Some(p_start) = s.pause_started_sec.take() {
                    s.paused_duration_sec += (now - p_start).max(0.0);
                }
                s.is_paused = false;
                s.last_mute_check_sec = 0.0;
                s.paused_flag.store(false, Ordering::SeqCst);
                true
            }
        };
        let status = self.current_status();
        if changed {
            self.emit_state_changed(status.clone());
        }
        Ok(status)
    }

    pub fn set_video_source(
        &self,
        override_mode: &str,
        display_id: Option<u32>,
    ) -> Result<CaptureStatus, String> {
        let normalized = override_mode.trim();
        if normalized != "auto" && normalized != "meeting_window" && normalized != "display" {
            return Err(format!(
                "仅支持 auto / meeting_window / display，收到：{}",
                override_mode
            ));
        }

        let displays = enumerate_displays();
        let all_windows = enumerate_windows();
        let in_call = self
            .callbacks
            .lock()
            .unwrap()
            .is_tencent_in_call
            .as_ref()
            .map_or(false, |f| f());

        {
            let mut guard = self.session.lock().unwrap();
            let Some(ref mut s) = *guard else {
                return Err("当前没有正在进行的录制任务".to_string());
            };

            if s.request.mode != "tencent_app" && normalized != "display" {
                return Err(
                    "当前为整屏或单窗口录制模式，仅「锁定腾讯会议」模式支持在会议室窗口与屏幕间热切"
                        .to_string(),
                );
            }

            s.video_source_override = normalized.to_string();
            s.manual_display_id = if normalized == "display" {
                display_id
            } else {
                None
            };

            apply_video_source_to_session(s, &displays, &all_windows, in_call)?;
        }

        let status = self.current_status();
        self.emit_state_changed(status.clone());
        Ok(status)
    }

    pub fn stop(&self) -> Result<CaptureResult, String> {
        if self.is_stopping.swap(true, Ordering::SeqCst) {
            return Err("正在停止录制，请稍候".to_string());
        }

        let session_opt = {
            let mut guard = self.session.lock().unwrap();
            if let Some(ref s) = *guard {
                s.stop_flag.store(true, Ordering::SeqCst);
            }
            guard.take()
        };

        let Some(mut s) = session_opt else {
            self.is_stopping.store(false, Ordering::SeqCst);
            return Err("当前没有正在进行的录制任务".to_string());
        };

        // Join worker threads cleanly so all FFmpeg pipes finish writing before finalization.
        if let Some(h) = s.monitor_thread.take() {
            let _ = h.join();
        }
        if let Some(h) = s.video_thread.take() {
            let _ = h.join();
        }
        if let Some(h) = s.remote_audio_thread.take() {
            let _ = h.join();
        }
        if let Some(h) = s.mic_audio_thread.take() {
            let _ = h.join();
        }

        let now_sec = s.start_instant.elapsed().as_secs_f64();
        let total_dur = compute_effective_elapsed(
            now_sec,
            0.0,
            s.is_paused,
            s.pause_started_sec,
            s.paused_duration_sec,
        )
        .max(0.1);
        let stopped_at_iso = now_iso8601();

        let rem_metrics = s
            .remote_encoder
            .as_ref()
            .and_then(|e| e.lock().ok().map(|mut g| g.finish(total_dur)))
            .unwrap_or_default();
        let mic_metrics = s
            .mic_encoder
            .as_ref()
            .and_then(|e| e.lock().ok().map(|mut g| g.finish(total_dur)))
            .unwrap_or_default();

        let raw_video_bytes = file_size(&s.raw_video_path);
        let remote_audio_bytes = file_size(&s.remote_audio_path);
        let mic_audio_bytes = file_size(&s.mic_audio_path);

        let result = CaptureResult {
            meeting_id: s.request.meeting_id.clone(),
            output_dir: s.request.output_dir.clone(),
            mode: s.request.mode.clone(),
            target_title: s.target_title.clone(),
            video_path: s.raw_video_path.to_string_lossy().to_string(),
            remote_audio_path: s.remote_audio_path.to_string_lossy().to_string(),
            mic_audio_path: s.mic_audio_path.to_string_lossy().to_string(),
            duration_seconds: round_2(total_dur),
            frames_written: s.frames_written.load(Ordering::Relaxed),
            width: s.width,
            height: s.height,
            fps: s.fps,
            raw_video_bytes,
            remote_audio_bytes,
            mic_audio_bytes,
            mic_peak: mic_metrics.raw_peak,
            remote_peak: rem_metrics.raw_peak,
            mic_has_signal: mic_metrics.has_signal,
            remote_has_signal: rem_metrics.has_signal,
            mic_vad_segments: mic_metrics.vad_segments,
            remote_vad_segments: rem_metrics.vad_segments,
            started_at: s.started_at_iso.clone(),
            stopped_at: stopped_at_iso,
            auto_started: s.request.auto_started,
        };

        // Atomically persist capture_meta.json inside outputDir
        let meta_path = Path::new(&s.request.output_dir).join("capture_meta.json");
        let tmp_meta = Path::new(&s.request.output_dir).join("capture_meta.json.tmp");
        if let Ok(json_str) = serde_json::to_string_pretty(&result) {
            if fs::write(&tmp_meta, json_str.as_bytes()).is_ok() {
                let _ = fs::rename(&tmp_meta, &meta_path);
            }
        }

        self.is_stopping.store(false, Ordering::SeqCst);
        let idle = self.current_status();
        self.emit_state_changed(idle);
        Ok(result)
    }

    fn emit_state_changed(&self, status: CaptureStatus) {
        let cb = self.callbacks.lock().unwrap().on_state_changed.clone();
        if let Some(f) = cb {
            f(status);
        }
    }
}

struct ResolvedTarget {
    target: CaptureTarget,
    title: String,
    active_video_kind: String,
    window_id: Option<u32>,
    last_meeting_window_id: Option<u32>,
    known_lobby_ids: HashSet<u32>,
    display_id: u32,
    tencent_pids: HashSet<u32>,
    primary_tencent_pid: Option<u32>,
    source_width: i32,
    source_height: i32,
}

fn resolve_initial_target(
    request: &CaptureRequest,
    displays: &[DisplayCandidate],
    all_windows: &[MeetingWindowCandidate],
    tencent_in_call: bool,
    video_source_override: &str,
) -> Result<ResolvedTarget, String> {
    let main_disp = displays
        .iter()
        .find(|d| d.is_main)
        .or(displays.first())
        .ok_or_else(|| "未找到可用显示器".to_string())?;

    if request.mode == "display" {
        let disp = request
            .display_id
            .and_then(|did| displays.iter().find(|d| d.display_id == did))
            .unwrap_or(main_disp);
        let w = disp.frame.width.round() as i32;
        let h = disp.frame.height.round() as i32;
        return Ok(ResolvedTarget {
            target: display_rect_to_target(disp.frame),
            title: format!("整个屏幕 ({}×{})", w, h),
            active_video_kind: "display".to_string(),
            window_id: None,
            last_meeting_window_id: None,
            known_lobby_ids: HashSet::new(),
            display_id: disp.display_id,
            tencent_pids: HashSet::new(),
            primary_tencent_pid: None,
            source_width: w,
            source_height: h,
        });
    }

    if request.mode == "window" {
        let wid = request
            .window_id
            .ok_or_else(|| "请先选择要录制的应用窗口".to_string())?;
        let win = all_windows
            .iter()
            .find(|w| w.window_id == wid)
            .ok_or_else(|| "未找到选中的应用窗口（可能已关闭），请刷新窗口列表后重试".to_string())?;
        let title = if !win.title.trim().is_empty() {
            win.title.trim().to_string()
        } else {
            win.app_name.clone()
        };
        return Ok(ResolvedTarget {
            target: CaptureTarget::Window(win.window_id),
            title,
            active_video_kind: "meeting_window".to_string(),
            window_id: Some(win.window_id),
            last_meeting_window_id: Some(win.window_id),
            known_lobby_ids: HashSet::new(),
            display_id: main_disp.display_id,
            tencent_pids: HashSet::new(),
            primary_tencent_pid: None,
            source_width: win.width.round() as i32,
            source_height: win.height.round() as i32,
        });
    }

    // "tencent_app" mode
    let (proc_pids, _) = crate::detector::probe_tencent_processes();
    let mut tencent_pids: HashSet<u32> = proc_pids.iter().copied().collect();
    for w in all_windows {
        if matches_tencent_process(Some(&w.exe_name), Some(&w.app_name)) {
            tencent_pids.insert(w.owner_pid);
        }
    }
    if tencent_pids.is_empty() {
        return Err(
            "未检测到正在运行的腾讯会议，请先打开腾讯会议，或切换为「录制整个屏幕」模式"
                .to_string(),
        );
    }

    let tencent_windows: Vec<MeetingWindowCandidate> = all_windows
        .iter()
        .filter(|w| tencent_pids.contains(&w.owner_pid))
        .cloned()
        .collect();
    let known_lobby_ids = identify_lobby_window_ids(&tencent_windows, &tencent_pids);
    let win_map = index_windows_by_id(all_windows);

    let primary_pid = all_windows
        .iter()
        .find(|w| {
            tencent_pids.contains(&w.owner_pid) && w.exe_name.eq_ignore_ascii_case("wemeetapp.exe")
        })
        .map(|w| w.owner_pid)
        .or_else(|| proc_pids.first().copied())
        .or_else(|| tencent_pids.iter().next().copied());

    if video_source_override == "display" {
        let disp = request
            .display_id
            .and_then(|did| displays.iter().find(|d| d.display_id == did))
            .or_else(|| best_display_for_tencent_windows(&tencent_windows, displays))
            .unwrap_or(main_disp);
        let w = disp.frame.width.round() as i32;
        let h = disp.frame.height.round() as i32;
        return Ok(ResolvedTarget {
            target: display_rect_to_target(disp.frame),
            title: format!("当前屏幕 ({}×{})", w, h),
            active_video_kind: "manual_display".to_string(),
            window_id: None,
            last_meeting_window_id: None,
            known_lobby_ids,
            display_id: disp.display_id,
            tencent_pids,
            primary_tencent_pid: primary_pid,
            source_width: w,
            source_height: h,
        });
    }

    if video_source_override == "meeting_window" {
        if let Some(best) =
            select_best_meeting_room_candidate(&tencent_windows, &tencent_pids, &known_lobby_ids)
        {
            let title = if !best.title.trim().is_empty() {
                best.title.trim().to_string()
            } else {
                "腾讯会议".to_string()
            };
            let disp = best_display_for_tencent_windows(&tencent_windows, displays).unwrap_or(main_disp);
            return Ok(ResolvedTarget {
                target: CaptureTarget::Window(best.window_id),
                title,
                active_video_kind: "meeting_window".to_string(),
                window_id: Some(best.window_id),
                last_meeting_window_id: Some(best.window_id),
                known_lobby_ids,
                display_id: disp.display_id,
                tencent_pids,
                primary_tencent_pid: primary_pid,
                source_width: best.width.round() as i32,
                source_height: best.height.round() as i32,
            });
        }
    } else if let Some(detected) = detect_self_screen_share_target(
        &tencent_windows,
        all_windows,
        displays,
        &known_lobby_ids,
        None,
        tencent_in_call,
    ) {
        match detected {
            SelfScreenShareTarget::MeetingWindow(wid) => {
                if let Some(win) = win_map.get(&wid) {
                    let title = if !win.title.trim().is_empty() {
                        win.title.trim().to_string()
                    } else {
                        "腾讯会议".to_string()
                    };
                    let disp =
                        best_display_for_tencent_windows(&tencent_windows, displays).unwrap_or(main_disp);
                    return Ok(ResolvedTarget {
                        target: CaptureTarget::Window(wid),
                        title,
                        active_video_kind: "meeting_window".to_string(),
                        window_id: Some(wid),
                        last_meeting_window_id: Some(wid),
                        known_lobby_ids,
                        display_id: disp.display_id,
                        tencent_pids,
                        primary_tencent_pid: primary_pid,
                        source_width: win.width.round() as i32,
                        source_height: win.height.round() as i32,
                    });
                }
            }
            SelfScreenShareTarget::SharedAppWindow(wid, title) => {
                if let Some(win) = win_map.get(&wid) {
                    return Ok(ResolvedTarget {
                        target: CaptureTarget::Window(wid),
                        title,
                        active_video_kind: "self_share_window".to_string(),
                        window_id: Some(wid),
                        last_meeting_window_id: None,
                        known_lobby_ids,
                        display_id: main_disp.display_id,
                        tencent_pids,
                        primary_tencent_pid: primary_pid,
                        source_width: win.width.round() as i32,
                        source_height: win.height.round() as i32,
                    });
                }
            }
            SelfScreenShareTarget::SharedDisplay(did) => {
                let disp = displays
                    .iter()
                    .find(|d| d.display_id == did)
                    .unwrap_or(main_disp);
                let w = disp.frame.width.round() as i32;
                let h = disp.frame.height.round() as i32;
                return Ok(ResolvedTarget {
                    target: display_rect_to_target(disp.frame),
                    title: format!("共享屏幕 ({}×{})", w, h),
                    active_video_kind: "self_share_display".to_string(),
                    window_id: None,
                    last_meeting_window_id: None,
                    known_lobby_ids,
                    display_id: disp.display_id,
                    tencent_pids,
                    primary_tencent_pid: primary_pid,
                    source_width: w,
                    source_height: h,
                });
            }
        }
    }

    // Fallback: best display containing Tencent Meeting
    let disp = best_display_for_tencent_windows(&tencent_windows, displays).unwrap_or(main_disp);
    let w = disp.frame.width.round() as i32;
    let h = disp.frame.height.round() as i32;
    Ok(ResolvedTarget {
        target: display_rect_to_target(disp.frame),
        title: "腾讯会议".to_string(),
        active_video_kind: "display".to_string(),
        window_id: None,
        last_meeting_window_id: None,
        known_lobby_ids,
        display_id: disp.display_id,
        tencent_pids,
        primary_tencent_pid: primary_pid,
        source_width: w,
        source_height: h,
    })
}

fn apply_video_source_to_session(
    s: &mut ActiveSession,
    displays: &[DisplayCandidate],
    all_windows: &[MeetingWindowCandidate],
    tencent_in_call: bool,
) -> Result<bool, String> {
    let main_disp = displays
        .iter()
        .find(|d| d.is_main)
        .or(displays.first())
        .ok_or_else(|| "未找到可用显示器".to_string())?;

    if s.video_source_override == "display" {
        let disp = s
            .manual_display_id
            .and_then(|did| displays.iter().find(|d| d.display_id == did))
            .or_else(|| displays.iter().find(|d| d.display_id == s.active_display_id))
            .unwrap_or(main_disp);
        let new_target = display_rect_to_target(disp.frame);
        let new_kind = if s.request.mode == "tencent_app" {
            "manual_display"
        } else {
            "display"
        };
        let new_title = format!(
            "当前屏幕 ({}×{})",
            disp.frame.width.round() as i32,
            disp.frame.height.round() as i32
        );
        let changed = s.current_target != new_target
            || s.active_video_kind != new_kind
            || s.target_title != new_title;
        s.current_target = new_target;
        s.active_video_kind = new_kind.to_string();
        s.active_display_id = disp.display_id;
        s.active_window_id = None;
        s.target_title = new_title;
        return Ok(changed);
    }

    if s.request.mode != "tencent_app" {
        return Ok(false);
    }

    // Refresh known Tencent PIDs
    let (proc_pids, _) = crate::detector::probe_tencent_processes();
    for pid in proc_pids {
        s.active_tencent_pids.insert(pid);
    }
    for w in all_windows {
        if matches_tencent_process(Some(&w.exe_name), Some(&w.app_name)) {
            s.active_tencent_pids.insert(w.owner_pid);
        }
    }

    let tencent_windows: Vec<MeetingWindowCandidate> = all_windows
        .iter()
        .filter(|w| s.active_tencent_pids.contains(&w.owner_pid))
        .cloned()
        .collect();
    let dyn_lobby = identify_lobby_window_ids(&tencent_windows, &s.active_tencent_pids);
    s.known_lobby_ids.extend(dyn_lobby);
    let tc_refs: Vec<&MeetingWindowCandidate> = tencent_windows.iter().collect();
    for c in &tencent_windows {
        if c.window_layer == 0
            && (is_screen_share_title(&c.title)
                || has_meeting_topic_or_id(&c.title)
                || is_dedicated_chinese_room_window(c, &tc_refs))
        {
            s.known_lobby_ids.remove(&c.window_id);
        }
    }

    let win_map = index_windows_by_id(all_windows);

    if s.video_source_override == "meeting_window" {
        if let Some(best) = select_best_meeting_room_candidate(
            &tencent_windows,
            &s.active_tencent_pids,
            &s.known_lobby_ids,
        ) {
            let new_target = CaptureTarget::Window(best.window_id);
            let new_title = if !best.title.trim().is_empty() {
                best.title.trim().to_string()
            } else {
                "腾讯会议".to_string()
            };
            let changed = s.current_target != new_target
                || s.active_video_kind != "meeting_window"
                || s.target_title != new_title;
            s.current_target = new_target;
            s.active_video_kind = "meeting_window".to_string();
            s.active_window_id = Some(best.window_id);
            s.last_meeting_window_id = Some(best.window_id);
            s.target_title = new_title;
            return Ok(changed);
        }
        return Ok(false);
    }

    // Auto mode: detect meeting room vs self-screen-share
    let Some(detected) = detect_self_screen_share_target(
        &tencent_windows,
        all_windows,
        displays,
        &s.known_lobby_ids,
        s.last_meeting_window_id,
        tencent_in_call,
    ) else {
        return Ok(false);
    };

    match detected {
        SelfScreenShareTarget::MeetingWindow(wid) => {
            let new_target = CaptureTarget::Window(wid);
            let new_title = win_map
                .get(&wid)
                .map(|w| w.title.trim())
                .filter(|t| !t.is_empty())
                .unwrap_or("腾讯会议")
                .to_string();
            let changed = s.current_target != new_target
                || s.active_video_kind != "meeting_window"
                || s.target_title != new_title;
            s.current_target = new_target;
            s.active_video_kind = "meeting_window".to_string();
            s.active_window_id = Some(wid);
            s.last_meeting_window_id = Some(wid);
            s.target_title = new_title;
            Ok(changed)
        }
        SelfScreenShareTarget::SharedAppWindow(wid, title) => {
            let new_target = CaptureTarget::Window(wid);
            let changed = s.current_target != new_target
                || s.active_video_kind != "self_share_window"
                || s.target_title != title;
            s.current_target = new_target;
            s.active_video_kind = "self_share_window".to_string();
            s.active_window_id = Some(wid);
            s.target_title = title;
            Ok(changed)
        }
        SelfScreenShareTarget::SharedDisplay(did) => {
            let disp = displays
                .iter()
                .find(|d| d.display_id == did)
                .unwrap_or(main_disp);
            let new_target = display_rect_to_target(disp.frame);
            let new_title = format!(
                "共享屏幕 ({}×{})",
                disp.frame.width.round() as i32,
                disp.frame.height.round() as i32
            );
            let changed = s.current_target != new_target
                || s.active_video_kind != "self_share_display"
                || s.target_title != new_title;
            s.current_target = new_target;
            s.active_video_kind = "self_share_display".to_string();
            s.active_display_id = disp.display_id;
            s.active_window_id = None;
            s.target_title = new_title;
            Ok(changed)
        }
    }
}

fn run_video_capture_loop(
    mut encoder: VideoPipeEncoder,
    session: Arc<Mutex<Option<ActiveSession>>>,
    stop_flag: Arc<AtomicBool>,
    paused_flag: Arc<AtomicBool>,
    frames_written: Arc<AtomicU64>,
    elapsed_fn: Arc<dyn Fn() -> f64 + Send + Sync>,
    canvas_w: usize,
    canvas_h: usize,
    fps: i32,
) {
    let frame_period = Duration::from_secs_f64(1.0 / (fps.max(1) as f64));
    let mut raw_buf: Vec<u8> = Vec::with_capacity(canvas_w * canvas_h * 4);
    let mut canvas_buf: Vec<u8> = vec![0u8; canvas_w * canvas_h * 4];
    let mut last_valid_frame: Vec<u8> = vec![0u8; canvas_w * canvas_h * 4];
    let mut has_valid_frame = false;
    let mut emitted_frames: u64 = 0;

    while !stop_flag.load(Ordering::Relaxed) {
        let tick_start = Instant::now();
        if paused_flag.load(Ordering::Relaxed) {
            thread::sleep(Duration::from_millis(30));
            continue;
        }

        let target = {
            let guard = session.lock().unwrap();
            match *guard {
                Some(ref s) => s.current_target.clone(),
                None => break,
            }
        };

        let is_window_target = matches!(target, CaptureTarget::Window(_));
        let captured = capture_target_bgra(&target, &mut raw_buf);
        let mut frame_ready = false;

        if let Some((sw, sh)) = captured {
            let pure_black = is_window_target && is_pure_black_frame(&raw_buf, sw, sh);
            if !pure_black {
                scale_letterbox_bgra(&raw_buf, sw, sh, &mut canvas_buf, canvas_w, canvas_h);
                last_valid_frame.copy_from_slice(&canvas_buf);
                has_valid_frame = true;
                frame_ready = true;
            }
        }

        let frame_to_write: &[u8] = if frame_ready {
            &canvas_buf
        } else if has_valid_frame {
            &last_valid_frame
        } else {
            // Very start of capture before first non-black frame: emit black canvas so timeline starts cleanly.
            &last_valid_frame
        };

        // Keep frame count tightly aligned to unpaused active elapsed time
        let active_elapsed = elapsed_fn();
        let target_frames = ((active_elapsed * (fps as f64)).floor() as u64).max(emitted_frames + 1);
        let to_emit = (target_frames - emitted_frames).clamp(1, 3);
        let mut pipe_err = false;
        for _ in 0..to_emit {
            if encoder.write_frame(frame_to_write).is_err() {
                pipe_err = true;
                break;
            }
            emitted_frames += 1;
            frames_written.store(emitted_frames, Ordering::Relaxed);
        }
        if pipe_err {
            break;
        }

        let spent = tick_start.elapsed();
        if spent < frame_period {
            let mut rem = frame_period - spent;
            while rem > Duration::ZERO && !stop_flag.load(Ordering::Relaxed) {
                let sl = rem.min(Duration::from_millis(25));
                thread::sleep(sl);
                rem = rem.saturating_sub(sl);
            }
        }
    }

    encoder.finish();
}

fn run_recording_monitor_loop(
    session: Arc<Mutex<Option<ActiveSession>>>,
    callbacks: Arc<Mutex<EngineCallbacks>>,
    stop_flag: Arc<AtomicBool>,
    out_dir: PathBuf,
    mode: String,
    mic_tester: Arc<MicTester>,
) {
    // Hold Win32 ES_CONTINUOUS | ES_SYSTEM_REQUIRED | ES_DISPLAY_REQUIRED on this long-lived
    // recording thread so thread affinity is strictly preserved until recording ends.
    let _sleep_guard = PreventSleepGuard::acquire();
    let mut ticks: u64 = 0;

    while !stop_flag.load(Ordering::Relaxed) {
        // Sleep 1s in 200ms slices for instant shutdown
        for _ in 0..5 {
            if stop_flag.load(Ordering::Relaxed) {
                return;
            }
            thread::sleep(Duration::from_millis(200));
        }
        ticks += 1;

        let mut notify_status = false;
        let mut trigger_low_disk_msg: Option<String> = None;

        // Every 2s: Tencent Meeting window & self-share hot-tracking + 30s muted-mic warning check
        if ticks % 2 == 0 {
            if mode == "tencent_app" {
                let displays = enumerate_displays();
                let all_windows = enumerate_windows();
                let in_call = callbacks
                    .lock()
                    .unwrap()
                    .is_tencent_in_call
                    .as_ref()
                    .map_or(false, |f| f());
                let mut guard = session.lock().unwrap();
                if let Some(ref mut s) = *guard {
                    if let Ok(changed) =
                        apply_video_source_to_session(s, &displays, &all_windows, in_call)
                    {
                        if changed {
                            notify_status = true;
                        }
                    }
                }
            }

            // 30s muted-mic check while remote speaker is active
            let mut guard = session.lock().unwrap();
            if let Some(ref mut s) = *guard {
                if !s.is_paused && s.request.capture_mic && s.request.capture_system_audio {
                    let now_sec = s.start_instant.elapsed().as_secs_f64();
                    let dt = if s.last_mute_check_sec > 0.0 {
                        (now_sec - s.last_mute_check_sec).clamp(0.0, 5.0)
                    } else {
                        0.0
                    };
                    s.last_mute_check_sec = now_sec;

                    let rem_lvl = s
                        .remote_encoder
                        .as_ref()
                        .and_then(|e| e.lock().ok().map(|g| g.latest_level()))
                        .unwrap_or(0.0);
                    let mic_lvl = s
                        .mic_encoder
                        .as_ref()
                        .and_then(|e| e.lock().ok().map(|g| g.latest_level()))
                        .unwrap_or(0.0);

                    if mic_lvl > 0.03 {
                        s.muted_mic_accum_sec = 0.0;
                        if s.mic_muted_warning {
                            s.mic_muted_warning = false;
                            notify_status = true;
                        }
                    } else if rem_lvl > 0.08 {
                        s.muted_mic_accum_sec += dt;
                        if s.muted_mic_accum_sec >= 30.0 && !s.mic_muted_warning {
                            s.mic_muted_warning = true;
                            notify_status = true;
                        }
                    }
                }
            }
        }

        // Every 10s: low-disk-space protection (<2GB warn, <500MB auto-stop)
        if ticks % 10 == 0 {
            if let Some(avail) = available_disk_space_bytes(&out_dir) {
                let status = evaluate_disk_space(avail);
                let mut guard = session.lock().unwrap();
                if let Some(ref mut s) = *guard {
                    match status {
                        DiskSpaceStatus::Critical(bytes) => {
                            s.low_disk_warning = true;
                            if !s.did_trigger_low_disk_stop {
                                s.did_trigger_low_disk_stop = true;
                                notify_status = true;
                                let mb = bytes / (1024 * 1024);
                                trigger_low_disk_msg = Some(format!(
                                    "磁盘剩余空间不足 {} MB，已自动安全停止录制以保护会议文件",
                                    mb
                                ));
                            }
                        }
                        DiskSpaceStatus::Warning(_) => {
                            if !s.low_disk_warning {
                                s.low_disk_warning = true;
                                notify_status = true;
                            }
                        }
                        DiskSpaceStatus::Ok => {
                            if s.low_disk_warning {
                                s.low_disk_warning = false;
                                notify_status = true;
                            }
                        }
                    }
                }
            }
        }

        if notify_status {
            let status_snap = {
                let mt = mic_tester.snapshot();
                let guard = session.lock().unwrap();
                guard.as_ref().map(|s| {
                    let now_sec = s.start_instant.elapsed().as_secs_f64();
                    let elapsed = compute_effective_elapsed(
                        now_sec,
                        0.0,
                        s.is_paused,
                        s.pause_started_sec,
                        s.paused_duration_sec,
                    );
                    let total_paused = compute_total_paused_seconds(
                        now_sec,
                        s.is_paused,
                        s.pause_started_sec,
                        s.paused_duration_sec,
                    );
                    CaptureStatus {
                        is_recording: true,
                        is_paused: s.is_paused,
                        paused_seconds: round_1(total_paused),
                        meeting_id: Some(s.request.meeting_id.clone()),
                        mode: Some(s.request.mode.clone()),
                        target_title: Some(s.target_title.clone()),
                        output_dir: Some(s.request.output_dir.clone()),
                        started_at: Some(s.started_at_iso.clone()),
                        elapsed_seconds: round_1(elapsed),
                        frames_written: s.frames_written.load(Ordering::Relaxed),
                        width: s.width,
                        height: s.height,
                        fps: s.fps,
                        mic_level: 0.0,
                        remote_level: 0.0,
                        mic_peak: 0.0,
                        remote_peak: 0.0,
                        mic_muted_warning: s.mic_muted_warning,
                        auto_started: s.request.auto_started,
                        last_error: None,
                        video_source_mode: s.video_source_override.clone(),
                        active_video_kind: s.active_video_kind.clone(),
                        active_mic_name: s.active_mic_name.clone(),
                        mic_device_uid: s.selected_mic_uid.clone(),
                        low_disk_warning: s.low_disk_warning,
                        mic_test_active: mt.active,
                        mic_test_level: mt.level,
                        mic_test_peak: mt.peak,
                    }
                })
            };
            if let Some(st) = status_snap {
                let cb = callbacks.lock().unwrap().on_state_changed.clone();
                if let Some(f) = cb {
                    f(st);
                }
            }
        }

        if let Some(reason) = trigger_low_disk_msg {
            let cb = callbacks.lock().unwrap().on_low_disk_auto_stop.clone();
            if let Some(f) = cb {
                thread::spawn(move || f(reason));
            }
            return;
        }
    }
}

fn file_size(path: &Path) -> u64 {
    fs::metadata(path).map(|m| m.len()).unwrap_or(0)
}

#[cfg(windows)]
pub fn available_disk_space_bytes(path: &Path) -> Option<u64> {
    use windows::core::PCWSTR;
    use windows::Win32::Storage::FileSystem::GetDiskFreeSpaceExW;

    let mut cur = path.to_path_buf();
    while !cur.exists() {
        if !cur.pop() {
            break;
        }
    }
    let wide: Vec<u16> = cur
        .to_string_lossy()
        .encode_utf16()
        .chain(std::iter::once(0))
        .collect();
    let mut free_avail: u64 = 0;
    if unsafe { GetDiskFreeSpaceExW(PCWSTR(wide.as_ptr()), Some(&mut free_avail), None, None) }
        .is_ok()
    {
        Some(free_avail)
    } else {
        None
    }
}

#[cfg(not(windows))]
pub fn available_disk_space_bytes(_path: &Path) -> Option<u64> {
    None
}

struct PreventSleepGuard;

impl PreventSleepGuard {
    fn acquire() -> Self {
        set_prevent_sleep(true);
        Self
    }
}

impl Drop for PreventSleepGuard {
    fn drop(&mut self) {
        set_prevent_sleep(false);
    }
}

#[cfg(windows)]
fn set_prevent_sleep(prevent: bool) {
    use windows::Win32::System::Power::{
        SetThreadExecutionState, ES_CONTINUOUS, ES_DISPLAY_REQUIRED, ES_SYSTEM_REQUIRED,
    };
    unsafe {
        if prevent {
            SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED | ES_DISPLAY_REQUIRED);
        } else {
            SetThreadExecutionState(ES_CONTINUOUS);
        }
    }
}

#[cfg(not(windows))]
fn set_prevent_sleep(_prevent: bool) {}
