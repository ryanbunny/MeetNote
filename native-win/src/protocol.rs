use serde::{Deserialize, Serialize};
use std::time::{SystemTime, UNIX_EPOCH};

pub const APP_VERSION: &str = "2.3.0";
pub const SERVICE_NAME: &str = "MeetNoteWin";
pub const MIN_START_DISK_SPACE_BYTES: u64 = 500 * 1024 * 1024; // 500 MB
pub const LOW_DISK_WARNING_BYTES: u64 = 2 * 1024 * 1024 * 1024; // 2 GB

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
#[serde(rename_all = "camelCase")]
pub struct ControlEndpointFile {
    pub url: String,
    pub token: String,
    pub pid: u32,
    pub version: String,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
#[serde(rename_all = "camelCase")]
pub struct PermissionStatus {
    pub screen_recording: bool,
    pub microphone: String,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
#[serde(rename_all = "camelCase")]
pub struct DisplayInfo {
    pub display_id: u32,
    pub width: i32,
    pub height: i32,
    pub is_main: bool,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
#[serde(rename_all = "camelCase")]
pub struct WindowInfo {
    pub window_id: u32,
    pub title: String,
    pub app_name: String,
    pub bundle_id: String,
    pub width: i32,
    pub height: i32,
    pub is_on_screen: bool,
    pub is_tencent_meeting: bool,
    pub is_meeting_room: bool,
    pub is_screen_share: bool,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
#[serde(rename_all = "camelCase")]
pub struct AudioInputDeviceInfo {
    pub uid: String,
    pub name: String,
    pub is_default: bool,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
#[serde(rename_all = "camelCase")]
pub struct EnvironmentSnapshot {
    pub platform: String,
    pub permissions: PermissionStatus,
    pub tencent_meeting_running: bool,
    pub tencent_meeting_in_call: bool,
    pub tencent_meeting_bundle_id: Option<String>,
    pub tencent_meeting_window_count: usize,
    pub tencent_meeting_active_window: Option<String>,
    pub displays: Vec<DisplayInfo>,
    pub tencent_windows: Vec<WindowInfo>,
    pub audio_inputs: Vec<AudioInputDeviceInfo>,
    pub shareable_windows: Vec<WindowInfo>,
    pub error: Option<String>,
}

fn default_mode() -> String {
    "tencent_app".to_string()
}
fn default_fps() -> i32 {
    10
}
fn default_max_width() -> i32 {
    1920
}
fn default_max_height() -> i32 {
    1080
}
fn default_true() -> bool {
    true
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct CaptureRequest {
    pub meeting_id: String,
    pub output_dir: String,
    #[serde(default = "default_mode")]
    pub mode: String,
    #[serde(default)]
    pub display_id: Option<u32>,
    #[serde(default)]
    pub window_id: Option<u32>,
    #[serde(default = "default_fps")]
    pub fps: i32,
    #[serde(default = "default_max_width")]
    pub max_width: i32,
    #[serde(default = "default_max_height")]
    pub max_height: i32,
    #[serde(default = "default_true")]
    pub capture_mic: bool,
    #[serde(default = "default_true")]
    pub capture_system_audio: bool,
    #[serde(default)]
    pub auto_started: bool,
    #[serde(default)]
    pub mic_device_uid: Option<String>,
    #[serde(default)]
    pub video_source_mode: Option<String>,
}

impl CaptureRequest {
    pub fn normalized_mic_uid(&self) -> Option<String> {
        self.mic_device_uid
            .as_deref()
            .map(str::trim)
            .filter(|s| !s.is_empty())
            .map(ToOwned::to_owned)
    }
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct CaptureStatus {
    pub is_recording: bool,
    pub is_paused: bool,
    pub paused_seconds: f64,
    pub meeting_id: Option<String>,
    pub mode: Option<String>,
    pub target_title: Option<String>,
    pub output_dir: Option<String>,
    pub started_at: Option<String>,
    pub elapsed_seconds: f64,
    pub frames_written: u64,
    pub width: i32,
    pub height: i32,
    pub fps: i32,
    pub mic_level: f32,
    pub remote_level: f32,
    pub mic_peak: f32,
    pub remote_peak: f32,
    pub mic_muted_warning: bool,
    pub auto_started: bool,
    pub last_error: Option<String>,
    pub video_source_mode: String,
    pub active_video_kind: String,
    pub active_mic_name: Option<String>,
    pub mic_device_uid: Option<String>,
    pub low_disk_warning: bool,
    pub mic_test_active: bool,
    pub mic_test_level: f32,
    pub mic_test_peak: f32,
}

impl Default for CaptureStatus {
    fn default() -> Self {
        Self {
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
            last_error: None,
            video_source_mode: "auto".to_string(),
            active_video_kind: "meeting_window".to_string(),
            active_mic_name: None,
            mic_device_uid: None,
            low_disk_warning: false,
            mic_test_active: false,
            mic_test_level: 0.0,
            mic_test_peak: 0.0,
        }
    }
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
#[serde(rename_all = "camelCase")]
pub struct VadSegment {
    pub start_ms: i64,
    pub end_ms: i64,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct CaptureResult {
    pub meeting_id: String,
    pub output_dir: String,
    pub mode: String,
    pub target_title: String,
    pub video_path: String,
    pub remote_audio_path: String,
    pub mic_audio_path: String,
    pub duration_seconds: f64,
    pub frames_written: u64,
    pub width: i32,
    pub height: i32,
    pub fps: i32,
    pub raw_video_bytes: u64,
    pub remote_audio_bytes: u64,
    pub mic_audio_bytes: u64,
    pub mic_peak: f32,
    pub remote_peak: f32,
    pub mic_has_signal: bool,
    pub remote_has_signal: bool,
    pub mic_vad_segments: Vec<VadSegment>,
    pub remote_vad_segments: Vec<VadSegment>,
    pub started_at: String,
    pub stopped_at: String,
    pub auto_started: bool,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
#[serde(rename_all = "camelCase")]
pub struct MicTestSnapshot {
    pub active: bool,
    pub level: f32,
    pub peak: f32,
    pub device_name: String,
}

impl Default for MicTestSnapshot {
    fn default() -> Self {
        Self {
            active: false,
            level: 0.0,
            peak: 0.0,
            device_name: String::new(),
        }
    }
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct MeterSSEPayload {
    pub is_recording: bool,
    pub is_paused: bool,
    pub paused_seconds: f64,
    pub elapsed_seconds: f64,
    pub mic_level: f32,
    pub remote_level: f32,
    pub mic_muted_warning: bool,
    pub tencent_meeting_in_call: bool,
}

#[derive(Debug, Clone, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct VideoSourceRequest {
    pub source: String,
    #[serde(default)]
    pub display_id: Option<u32>,
}

#[derive(Debug, Clone, Deserialize, Default)]
#[serde(rename_all = "camelCase")]
pub struct MicTestStartRequest {
    #[serde(default)]
    pub device_uid: Option<String>,
    #[serde(default)]
    pub duration_sec: Option<i32>,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum DiskSpaceStatus {
    Ok,
    Warning(u64),
    Critical(u64),
}

pub fn evaluate_disk_space(available_bytes: u64) -> DiskSpaceStatus {
    if available_bytes < MIN_START_DISK_SPACE_BYTES {
        DiskSpaceStatus::Critical(available_bytes)
    } else if available_bytes < LOW_DISK_WARNING_BYTES {
        DiskSpaceStatus::Warning(available_bytes)
    } else {
        DiskSpaceStatus::Ok
    }
}

/// Computes total paused seconds including any currently active pause interval.
pub fn compute_total_paused_seconds(
    now_sec: f64,
    is_paused: bool,
    pause_started_sec: Option<f64>,
    paused_duration_sec: f64,
) -> f64 {
    let base = paused_duration_sec.max(0.0);
    if is_paused {
        if let Some(p_start) = pause_started_sec {
            return base + (now_sec - p_start).max(0.0);
        }
    }
    base
}

/// Computes active (non-paused) elapsed recording seconds.
pub fn compute_effective_elapsed(
    now_sec: f64,
    start_sec: f64,
    is_paused: bool,
    pause_started_sec: Option<f64>,
    paused_duration_sec: f64,
) -> f64 {
    let total_paused =
        compute_total_paused_seconds(now_sec, is_paused, pause_started_sec, paused_duration_sec);
    ((now_sec - start_sec) - total_paused).max(0.0)
}

/// Formats elapsed seconds as `MM:SS` under 1 hour and `H:MM:SS` at/above 1 hour.
pub fn format_elapsed_duration(seconds: f64) -> String {
    let total = seconds.max(0.0).floor() as u64;
    let hrs = total / 3600;
    let mins = (total % 3600) / 60;
    let secs = total % 60;
    if hrs > 0 {
        format!("{}:{:02}:{:02}", hrs, mins, secs)
    } else {
        format!("{:02}:{:02}", mins, secs)
    }
}

/// Rounds to 1 decimal place (matches macOS status reporting).
pub fn round_1(v: f64) -> f64 {
    (v * 10.0).round() / 10.0
}

/// Rounds to 2 decimal places (matches macOS CaptureResult durationSeconds).
pub fn round_2(v: f64) -> f64 {
    (v * 100.0).round() / 100.0
}

/// Formats a UTC Unix timestamp (seconds) as ISO-8601 (`YYYY-MM-DDTHH:MM:SSZ`).
/// Uses Howard Hinnant's civil-from-days algorithm with zero external dependencies.
pub fn format_unix_iso8601(unix_secs: i64) -> String {
    let days = unix_secs.div_euclid(86_400);
    let secs_of_day = unix_secs.rem_euclid(86_400);
    let hour = secs_of_day / 3600;
    let minute = (secs_of_day % 3600) / 60;
    let second = secs_of_day % 60;

    let z = days + 719_468;
    let era = z.div_euclid(146_097);
    let doe = z - era * 146_097;
    let yoe = (doe - doe / 1460 + doe / 36_524 - doe / 146_096) / 365;
    let mut year = yoe + era * 400;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let day = doy - (153 * mp + 2) / 5 + 1;
    let month = if mp < 10 { mp + 3 } else { mp - 9 };
    if month <= 2 {
        year += 1;
    }

    format!(
        "{:04}-{:02}-{:02}T{:02}:{:02}:{:02}Z",
        year, month, day, hour, minute, second
    )
}

pub fn now_iso8601() -> String {
    let secs = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs() as i64)
        .unwrap_or(0);
    format_unix_iso8601(secs)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn capture_request_deserializes_camel_case_with_defaults() {
        let raw = r#"{"meetingId":"2026-12-18_10-00-00_abcd1234","outputDir":"C:\\MeetNote\\m1"}"#;
        let req: CaptureRequest = serde_json::from_str(raw).unwrap();
        assert_eq!(req.meeting_id, "2026-12-18_10-00-00_abcd1234");
        assert_eq!(req.mode, "tencent_app");
        assert_eq!(req.fps, 10);
        assert_eq!(req.max_width, 1920);
        assert_eq!(req.max_height, 1080);
        assert!(req.capture_mic);
        assert!(req.capture_system_audio);
        assert!(!req.auto_started);
        assert_eq!(req.normalized_mic_uid(), None);
    }

    #[test]
    fn capture_status_serializes_all_camel_case_contract_fields() {
        let st = CaptureStatus::default();
        let val = serde_json::to_value(&st).unwrap();
        let obj = val.as_object().unwrap();
        for key in [
            "isRecording",
            "isPaused",
            "pausedSeconds",
            "meetingId",
            "mode",
            "targetTitle",
            "outputDir",
            "startedAt",
            "elapsedSeconds",
            "framesWritten",
            "width",
            "height",
            "fps",
            "micLevel",
            "remoteLevel",
            "micPeak",
            "remotePeak",
            "micMutedWarning",
            "autoStarted",
            "lastError",
            "videoSourceMode",
            "activeVideoKind",
            "activeMicName",
            "micDeviceUid",
            "lowDiskWarning",
            "micTestActive",
            "micTestLevel",
            "micTestPeak",
        ] {
            assert!(obj.contains_key(key), "missing key {}", key);
        }
    }

    #[test]
    fn pause_resume_timing_math_is_exact() {
        // Started at t=100, paused at t=130 for 20s, now t=175 -> elapsed = (75 - 20) = 55s
        let paused = compute_total_paused_seconds(150.0, true, Some(130.0), 0.0);
        assert!((paused - 20.0).abs() < 1e-6);

        let elapsed_while_paused = compute_effective_elapsed(150.0, 100.0, true, Some(130.0), 0.0);
        assert!((elapsed_while_paused - 30.0).abs() < 1e-6);

        let elapsed_after_resume = compute_effective_elapsed(175.0, 100.0, false, None, 20.0);
        assert!((elapsed_after_resume - 55.0).abs() < 1e-6);

        // Second pause at t=180 for 10s -> total paused 30s, elapsed stays frozen at 60s
        let elapsed_second_pause =
            compute_effective_elapsed(190.0, 100.0, true, Some(180.0), 20.0);
        assert!((elapsed_second_pause - 60.0).abs() < 1e-6);
        let total_second_pause = compute_total_paused_seconds(190.0, true, Some(180.0), 20.0);
        assert!((total_second_pause - 30.0).abs() < 1e-6);
    }

    #[test]
    fn duration_formatting_and_iso8601() {
        assert_eq!(format_elapsed_duration(0.0), "00:00");
        assert_eq!(format_elapsed_duration(65.9), "01:05");
        assert_eq!(format_elapsed_duration(3912.0), "1:05:12");
        assert_eq!(format_unix_iso8601(0), "1970-01-01T00:00:00Z");
        assert_eq!(format_unix_iso8601(1_735_689_600), "2025-01-01T00:00:00Z");
    }

    #[test]
    fn disk_space_thresholds_match_contract() {
        assert_eq!(
            evaluate_disk_space(499 * 1024 * 1024),
            DiskSpaceStatus::Critical(499 * 1024 * 1024)
        );
        assert_eq!(
            evaluate_disk_space(500 * 1024 * 1024),
            DiskSpaceStatus::Warning(500 * 1024 * 1024)
        );
        assert_eq!(
            evaluate_disk_space(2 * 1024 * 1024 * 1024),
            DiskSpaceStatus::Ok
        );
    }

    #[test]
    fn capture_result_and_environment_serialize_exact_camel_case_contract() {
        let res = CaptureResult {
            meeting_id: "m1".to_string(),
            output_dir: "C:\\MeetNote\\m1".to_string(),
            mode: "tencent_app".to_string(),
            target_title: "产品周会".to_string(),
            video_path: "C:\\MeetNote\\m1\\raw_video.mp4".to_string(),
            remote_audio_path: "C:\\MeetNote\\m1\\remote.m4a".to_string(),
            mic_audio_path: "C:\\MeetNote\\m1\\mic.m4a".to_string(),
            duration_seconds: 120.5,
            frames_written: 1205,
            width: 1920,
            height: 1080,
            fps: 10,
            raw_video_bytes: 5_000_000,
            remote_audio_bytes: 500_000,
            mic_audio_bytes: 400_000,
            mic_peak: 0.4,
            remote_peak: 0.7,
            mic_has_signal: true,
            remote_has_signal: true,
            mic_vad_segments: vec![VadSegment {
                start_ms: 1000,
                end_ms: 5000,
            }],
            remote_vad_segments: vec![VadSegment {
                start_ms: 2000,
                end_ms: 9000,
            }],
            started_at: "2026-12-18T10:00:00Z".to_string(),
            stopped_at: "2026-12-18T10:02:00Z".to_string(),
            auto_started: true,
        };
        let v = serde_json::to_value(&res).unwrap();
        let obj = v.as_object().unwrap();
        for key in [
            "meetingId",
            "outputDir",
            "mode",
            "targetTitle",
            "videoPath",
            "remoteAudioPath",
            "micAudioPath",
            "durationSeconds",
            "framesWritten",
            "width",
            "height",
            "fps",
            "rawVideoBytes",
            "remoteAudioBytes",
            "micAudioBytes",
            "micPeak",
            "remotePeak",
            "micHasSignal",
            "remoteHasSignal",
            "micVadSegments",
            "remoteVadSegments",
            "startedAt",
            "stoppedAt",
            "autoStarted",
        ] {
            assert!(obj.contains_key(key), "CaptureResult missing {}", key);
        }
        assert_eq!(obj["micVadSegments"][0]["startMs"], 1000);
        assert_eq!(obj["micVadSegments"][0]["endMs"], 5000);

        let meter = MeterSSEPayload {
            is_recording: true,
            is_paused: false,
            paused_seconds: 12.5,
            elapsed_seconds: 90.0,
            mic_level: 0.25,
            remote_level: 0.6,
            mic_muted_warning: false,
            tencent_meeting_in_call: true,
        };
        let mv = serde_json::to_value(&meter).unwrap();
        let mobj = mv.as_object().unwrap();
        for key in [
            "isRecording",
            "isPaused",
            "pausedSeconds",
            "elapsedSeconds",
            "micLevel",
            "remoteLevel",
            "micMutedWarning",
            "tencentMeetingInCall",
        ] {
            assert!(mobj.contains_key(key), "MeterSSEPayload missing {}", key);
        }
    }
}
