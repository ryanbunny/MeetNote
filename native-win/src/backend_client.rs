use std::io::{BufRead, BufReader, Read, Write};
use std::net::{Shutdown, TcpStream};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use std::thread::{self, JoinHandle};
use std::time::{Duration, Instant};

use serde_json::{json, Value};

#[derive(Debug, Clone)]
pub struct BackendSettings {
    pub auto_record_tencent: bool,
    pub auto_stop_on_leave: bool,
    pub auto_record_delay_sec: f64,
    pub auto_stop_delay_sec: f64,
    pub capture_mode: String,
    pub tencent_video_source_mode: String,
    pub mic_device_uid: String,
}

impl Default for BackendSettings {
    fn default() -> Self {
        Self {
            auto_record_tencent: false,
            auto_stop_on_leave: true,
            auto_record_delay_sec: 3.0,
            auto_stop_delay_sec: 15.0,
            capture_mode: "tencent_app".to_string(),
            tencent_video_source_mode: "auto".to_string(),
            mic_device_uid: String::new(),
        }
    }
}

#[derive(Debug, Clone)]
pub struct WaitingRejoinInfo {
    pub meeting_id: String,
    #[cfg_attr(not(windows), allow(dead_code))]
    pub part_count: i32,
}

#[derive(Debug, Clone, Default)]
pub struct SharedBackendState {
    pub connected: bool,
    pub settings: BackendSettings,
    pub waiting_rejoin: Option<WaitingRejoinInfo>,
}

pub struct StartRecOutcome {
    pub started: bool,
    pub continued: bool,
    pub part_count: i32,
    #[cfg_attr(not(windows), allow(dead_code))]
    pub error: Option<String>,
}

pub struct StopRecOutcome {
    pub stopped: bool,
    pub waiting_rejoin: bool,
    pub part_count: i32,
}

pub type SettingsSyncCb = Arc<dyn Fn(BackendSettings) + Send + Sync>;
pub type VisualDirtyCb = Arc<dyn Fn() + Send + Sync>;
pub type NotifyCb = Arc<dyn Fn(String, String) + Send + Sync>;
pub type CrashHealCb = Arc<dyn Fn() + Send + Sync>;

struct BridgeCallbacks {
    on_settings_synced: Option<SettingsSyncCb>,
    on_visual_dirty: Option<VisualDirtyCb>,
    on_notify: Option<NotifyCb>,
    on_backend_crash: Option<CrashHealCb>,
}

/// Lightweight direct-localhost (127.0.0.1, zero system proxy) HTTP/1.1 + SSE client
/// communicating with the local FastAPI backend (`127.0.0.1:18965`).
pub struct BackendClient {
    port: u16,
    state: Arc<Mutex<SharedBackendState>>,
    callbacks: Arc<Mutex<BridgeCallbacks>>,
    stop_flag: Arc<AtomicBool>,
    active_sse_stream: Mutex<Option<TcpStream>>,
    sse_thread: Mutex<Option<JoinHandle<()>>>,
}

impl BackendClient {
    pub fn new(port: u16) -> Self {
        Self {
            port,
            state: Arc::new(Mutex::new(SharedBackendState::default())),
            callbacks: Arc::new(Mutex::new(BridgeCallbacks {
                on_settings_synced: None,
                on_visual_dirty: None,
                on_notify: None,
                on_backend_crash: None,
            })),
            stop_flag: Arc::new(AtomicBool::new(false)),
            active_sse_stream: Mutex::new(None),
            sse_thread: Mutex::new(None),
        }
    }

    #[cfg_attr(not(windows), allow(dead_code))]
    pub fn base_url(&self) -> String {
        format!("http://127.0.0.1:{}", self.port)
    }

    pub fn snapshot(&self) -> SharedBackendState {
        self.state.lock().unwrap().clone()
    }

    pub fn set_callbacks(
        &self,
        on_settings_synced: Option<SettingsSyncCb>,
        on_visual_dirty: Option<VisualDirtyCb>,
        on_notify: Option<NotifyCb>,
        on_backend_crash: Option<CrashHealCb>,
    ) {
        let mut cbs = self.callbacks.lock().unwrap();
        cbs.on_settings_synced = on_settings_synced;
        cbs.on_visual_dirty = on_visual_dirty;
        cbs.on_notify = on_notify;
        cbs.on_backend_crash = on_backend_crash;
    }

    pub fn is_healthy(&self) -> bool {
        match http_request(self.port, "GET", "/api/settings", None, Duration::from_millis(1500)) {
            Ok((200, body)) => body.contains("aliyun_asr_model"),
            _ => false,
        }
    }

    pub fn fetch_initial_snapshot(&self) {
        if let Ok((200, body)) =
            http_request(self.port, "GET", "/api/settings", None, Duration::from_secs(4))
        {
            if let Ok(val) = serde_json::from_str::<Value>(&body) {
                self.apply_settings_json(&val);
            }
        }
        if let Ok((200, body)) =
            http_request(self.port, "GET", "/api/meetings", None, Duration::from_secs(4))
        {
            if let Ok(val) = serde_json::from_str::<Value>(&body) {
                let waiting = val
                    .get("meetings")
                    .and_then(|v| v.as_array())
                    .and_then(|arr| {
                        arr.iter().find_map(|m| {
                            if m.get("stage").and_then(|s| s.as_str()) == Some("waiting_rejoin") {
                                Some(WaitingRejoinInfo {
                                    meeting_id: m.get("id")?.as_str()?.to_string(),
                                    part_count: m
                                        .get("part_count")
                                        .and_then(|n| n.as_i64())
                                        .unwrap_or(1)
                                        .max(1)
                                        as i32,
                                })
                            } else {
                                None
                            }
                        })
                    });
                let mut st = self.state.lock().unwrap();
                st.waiting_rejoin = waiting;
                st.connected = true;
            }
            self.fire_visual_dirty();
        }
    }

    pub fn start_sse(self: &Arc<Self>) {
        let mut slot = self.sse_thread.lock().unwrap();
        if slot.is_some() {
            return;
        }
        self.stop_flag.store(false, Ordering::SeqCst);
        let client = Arc::clone(self);
        *slot = thread::Builder::new()
            .name("meetnote-backend-sse".to_string())
            .spawn(move || run_sse_loop(client))
            .ok();
    }

    pub fn stop_sse(&self) {
        self.stop_flag.store(true, Ordering::SeqCst);
        if let Some(stream) = self.active_sse_stream.lock().unwrap().take() {
            let _ = stream.shutdown(Shutdown::Both);
        }
        if let Some(h) = self.sse_thread.lock().unwrap().take() {
            let _ = h.join();
        }
    }

    pub fn start_recording(
        &self,
        mode: &str,
        auto_started: bool,
        force_new: bool,
    ) -> StartRecOutcome {
        let saved_uid = self.state.lock().unwrap().settings.mic_device_uid.clone();
        let mut payload = json!({
            "mode": mode,
            "auto_started": auto_started,
            "force_new": force_new,
        });
        if !saved_uid.trim().is_empty() {
            payload["mic_device_uid"] = json!(saved_uid.trim());
        }
        let body = payload.to_string();
        match http_request(
            self.port,
            "POST",
            "/api/recordings/start",
            Some(body.as_bytes()),
            Duration::from_secs(15),
        ) {
            Ok((status, resp)) if status < 400 => {
                let v: Value = serde_json::from_str(&resp).unwrap_or(Value::Null);
                let continued = v.get("continued").and_then(|b| b.as_bool()).unwrap_or(false);
                let part_count = v
                    .get("meeting")
                    .and_then(|m| m.get("part_count"))
                    .and_then(|n| n.as_i64())
                    .unwrap_or(1)
                    .max(1) as i32;
                {
                    let mut st = self.state.lock().unwrap();
                    st.waiting_rejoin = None;
                    st.connected = true;
                }
                self.fire_visual_dirty();
                StartRecOutcome {
                    started: true,
                    continued,
                    part_count,
                    error: None,
                }
            }
            Ok((_, resp)) => StartRecOutcome {
                started: false,
                continued: false,
                part_count: 1,
                error: Some(extract_err(&resp).unwrap_or_else(|| "启动录制失败".to_string())),
            },
            Err(e) => StartRecOutcome {
                started: false,
                continued: false,
                part_count: 1,
                error: Some(format!("无法连接本地后端：{}", e)),
            },
        }
    }

    #[cfg_attr(not(windows), allow(dead_code))]
    pub fn pause_recording(&self) -> Result<(), String> {
        match http_request(
            self.port,
            "POST",
            "/api/recordings/pause",
            Some(b"{}"),
            Duration::from_secs(8),
        ) {
            Ok((status, _)) if status < 400 => Ok(()),
            Ok((_, resp)) => Err(extract_err(&resp).unwrap_or_else(|| "暂停录制失败".to_string())),
            Err(e) => Err(e),
        }
    }

    #[cfg_attr(not(windows), allow(dead_code))]
    pub fn resume_recording(&self) -> Result<(), String> {
        match http_request(
            self.port,
            "POST",
            "/api/recordings/resume",
            Some(b"{}"),
            Duration::from_secs(8),
        ) {
            Ok((status, _)) if status < 400 => Ok(()),
            Ok((_, resp)) => Err(extract_err(&resp).unwrap_or_else(|| "继续录制失败".to_string())),
            Err(e) => Err(e),
        }
    }

    pub fn stop_recording(&self, skip_grace: bool) -> StopRecOutcome {
        let body = json!({ "skip_grace": skip_grace }).to_string();
        match http_request(
            self.port,
            "POST",
            "/api/recordings/stop",
            Some(body.as_bytes()),
            Duration::from_secs(20),
        ) {
            Ok((status, resp)) if status < 400 => {
                let v: Value = serde_json::from_str(&resp).unwrap_or(Value::Null);
                let meeting = v.get("meeting").unwrap_or(&v);
                let stage = meeting.get("stage").and_then(|s| s.as_str()).unwrap_or("");
                let is_waiting = stage == "waiting_rejoin";
                let part_count = meeting
                    .get("part_count")
                    .and_then(|n| n.as_i64())
                    .unwrap_or(1)
                    .max(1) as i32;
                if is_waiting {
                    if let Some(id) = meeting.get("id").and_then(|s| s.as_str()) {
                        self.state.lock().unwrap().waiting_rejoin = Some(WaitingRejoinInfo {
                            meeting_id: id.to_string(),
                            part_count,
                        });
                    }
                }
                self.fire_visual_dirty();
                StopRecOutcome {
                    stopped: true,
                    waiting_rejoin: is_waiting,
                    part_count,
                }
            }
            _ => StopRecOutcome {
                stopped: false,
                waiting_rejoin: false,
                part_count: 1,
            },
        }
    }

    #[cfg_attr(not(windows), allow(dead_code))]
    pub fn finalize_meeting_now(&self, meeting_id: &str) -> Result<(), String> {
        let path = format!("/api/meetings/{}/finalize-now", meeting_id);
        match http_request(self.port, "POST", &path, Some(b"{}"), Duration::from_secs(15)) {
            Ok((status, _)) if status < 400 => {
                self.state.lock().unwrap().waiting_rejoin = None;
                self.fire_visual_dirty();
                Ok(())
            }
            Ok((_, resp)) => {
                Err(extract_err(&resp).unwrap_or_else(|| "立即生成纪要失败".to_string()))
            }
            Err(e) => Err(e),
        }
    }

    #[cfg_attr(not(windows), allow(dead_code))]
    pub fn sync_auto_settings(&self, auto_record: bool, auto_stop: bool, capture_mode: &str) {
        let body = json!({
            "auto_record_tencent": auto_record,
            "auto_stop_on_leave": auto_stop,
            "capture_mode": capture_mode,
        })
        .to_string();
        let _ = http_request(
            self.port,
            "PUT",
            "/api/settings",
            Some(body.as_bytes()),
            Duration::from_secs(6),
        );
        {
            let mut st = self.state.lock().unwrap();
            st.settings.auto_record_tencent = auto_record;
            st.settings.auto_stop_on_leave = auto_stop;
            st.settings.capture_mode = capture_mode.to_string();
        }
        self.fire_visual_dirty();
    }

    #[cfg_attr(not(windows), allow(dead_code))]
    pub fn sync_tencent_video_source_mode(&self, mode: &str) {
        let normalized = if mode == "meeting_window" {
            "meeting_window"
        } else {
            "auto"
        };
        let body = json!({
            "tencent_video_source_mode": normalized,
        })
        .to_string();
        let _ = http_request(
            self.port,
            "PUT",
            "/api/settings",
            Some(body.as_bytes()),
            Duration::from_secs(6),
        );
        {
            let mut st = self.state.lock().unwrap();
            st.settings.tencent_video_source_mode = normalized.to_string();
        }
        self.fire_visual_dirty();
    }

    pub fn notify_backend_shutdown(&self) {
        let _ = http_request(
            self.port,
            "POST",
            "/api/system/shutdown",
            Some(b"{}"),
            Duration::from_secs(2),
        );
    }

    fn apply_settings_json(&self, obj: &Value) {
        let updated = {
            let mut st = self.state.lock().unwrap();
            if let Some(v) = obj.get("auto_record_tencent").and_then(|b| b.as_bool()) {
                st.settings.auto_record_tencent = v;
            }
            if let Some(v) = obj.get("auto_stop_on_leave").and_then(|b| b.as_bool()) {
                st.settings.auto_stop_on_leave = v;
            }
            if let Some(v) = obj.get("auto_record_delay_sec").and_then(|n| n.as_f64()) {
                st.settings.auto_record_delay_sec = v;
            }
            if let Some(v) = obj.get("auto_stop_delay_sec").and_then(|n| n.as_f64()) {
                st.settings.auto_stop_delay_sec = v;
            }
            if let Some(m) = obj.get("capture_mode").and_then(|s| s.as_str()) {
                if m == "tencent_app" || m == "display" || m == "window" {
                    st.settings.capture_mode = m.to_string();
                }
            }
            if let Some(vs) = obj.get("tencent_video_source_mode").and_then(|s| s.as_str()) {
                st.settings.tencent_video_source_mode = if vs == "meeting_window" {
                    "meeting_window".to_string()
                } else {
                    "auto".to_string()
                };
            }
            if obj.get("mic_device_uid").is_some() {
                st.settings.mic_device_uid = obj
                    .get("mic_device_uid")
                    .and_then(|s| s.as_str())
                    .unwrap_or("")
                    .trim()
                    .to_string();
            }
            st.connected = true;
            st.settings.clone()
        };
        let cb = self.callbacks.lock().unwrap().on_settings_synced.clone();
        if let Some(f) = cb {
            f(updated);
        }
        self.fire_visual_dirty();
    }

    fn handle_sse_event(&self, event_name: &str, data_str: &str) {
        let Ok(obj) = serde_json::from_str::<Value>(data_str) else {
            return;
        };
        match event_name {
            "settings.updated" => {
                self.apply_settings_json(&obj);
            }
            "meeting.upsert" => {
                let stage = obj.get("stage").and_then(|s| s.as_str()).unwrap_or("");
                let mid = obj.get("id").and_then(|s| s.as_str()).unwrap_or("");
                let mut st = self.state.lock().unwrap();
                if stage == "waiting_rejoin" && !mid.is_empty() {
                    st.waiting_rejoin = Some(WaitingRejoinInfo {
                        meeting_id: mid.to_string(),
                        part_count: obj
                            .get("part_count")
                            .and_then(|n| n.as_i64())
                            .unwrap_or(1)
                            .max(1) as i32,
                    });
                } else if st
                    .waiting_rejoin
                    .as_ref()
                    .map_or(false, |w| w.meeting_id == mid)
                {
                    st.waiting_rejoin = None;
                }
                drop(st);
                self.fire_visual_dirty();
            }
            "meeting.progress" => {
                let stage = obj.get("stage").and_then(|s| s.as_str()).unwrap_or("");
                let mid = obj.get("id").and_then(|s| s.as_str()).unwrap_or("");
                let mut st = self.state.lock().unwrap();
                if stage == "waiting_rejoin" && !mid.is_empty() {
                    let pc = obj
                        .get("part_count")
                        .and_then(|n| n.as_i64())
                        .unwrap_or(1)
                        .max(1) as i32;
                    st.waiting_rejoin = Some(WaitingRejoinInfo {
                        meeting_id: mid.to_string(),
                        part_count: pc,
                    });
                } else if st
                    .waiting_rejoin
                    .as_ref()
                    .map_or(false, |w| w.meeting_id == mid)
                {
                    st.waiting_rejoin = None;
                }
                drop(st);
                self.fire_visual_dirty();
            }
            "meeting.deleted" => {
                let mid = obj.get("id").and_then(|s| s.as_str()).unwrap_or("");
                let mut st = self.state.lock().unwrap();
                if st
                    .waiting_rejoin
                    .as_ref()
                    .map_or(false, |w| w.meeting_id == mid)
                {
                    st.waiting_rejoin = None;
                }
                drop(st);
                self.fire_visual_dirty();
            }
            "summary.done" => {
                if let Some(m) = obj.get("meeting") {
                    let title = m.get("title").and_then(|s| s.as_str()).unwrap_or("会议纪要");
                    let cb = self.callbacks.lock().unwrap().on_notify.clone();
                    if let Some(f) = cb {
                        f(
                            "会议纪要已就绪".to_string(),
                            format!("{} 已生成纪要与逐字稿，双击托盘图标打开工作台查看。", title),
                        );
                    }
                }
                self.fire_visual_dirty();
            }
            _ => {}
        }
    }

    fn fire_visual_dirty(&self) {
        let cb = self.callbacks.lock().unwrap().on_visual_dirty.clone();
        if let Some(f) = cb {
            f();
        }
    }
}

impl Drop for BackendClient {
    fn drop(&mut self) {
        self.stop_sse();
    }
}

fn run_sse_loop(client: Arc<BackendClient>) {
    let mut backoff_ms: u64 = 2000;
    let mut consecutive_disconnects: u32 = 0;
    let mut last_heal: Option<Instant> = None;

    while !client.stop_flag.load(Ordering::Relaxed) {
        client.fetch_initial_snapshot();
        let started = Instant::now();
        let connected = consume_sse_once(&client);
        let lived = started.elapsed();

        if client.stop_flag.load(Ordering::Relaxed) {
            break;
        }

        if connected && lived >= Duration::from_secs(8) {
            backoff_ms = 2000;
            consecutive_disconnects = 1;
        } else {
            consecutive_disconnects += 1;
        }

        client.state.lock().unwrap().connected = false;
        client.fire_visual_dirty();

        // Watchdog: trigger backend crash self-heal after 3 consecutive SSE disconnects (30s cooldown)
        if consecutive_disconnects >= 3 {
            let cooldown_ok = last_heal.map_or(true, |t| t.elapsed() >= Duration::from_secs(30));
            if cooldown_ok {
                last_heal = Some(Instant::now());
                consecutive_disconnects = 0;
                backoff_ms = 2000;
                let cb = client.callbacks.lock().unwrap().on_backend_crash.clone();
                if let Some(f) = cb {
                    f();
                }
                continue;
            }
        }

        let mut slept = 0u64;
        while slept < backoff_ms && !client.stop_flag.load(Ordering::Relaxed) {
            thread::sleep(Duration::from_millis(200));
            slept += 200;
        }
        backoff_ms = ((backoff_ms as f64) * 1.8).min(15_000.0) as u64;
    }
}

struct ActiveSseStreamGuard<'a> {
    client: &'a BackendClient,
}

impl Drop for ActiveSseStreamGuard<'_> {
    fn drop(&mut self) {
        *self.client.active_sse_stream.lock().unwrap() = None;
    }
}

fn consume_sse_once(client: &Arc<BackendClient>) -> bool {
    if client.stop_flag.load(Ordering::Relaxed) {
        return false;
    }
    let addr = format!("127.0.0.1:{}", client.port);
    let Ok(mut stream) = TcpStream::connect_timeout(&addr.parse().unwrap(), Duration::from_secs(3))
    else {
        return false;
    };
    let _ = stream.set_read_timeout(Some(Duration::from_secs(45)));
    let _ = stream.set_write_timeout(Some(Duration::from_secs(5)));

    // Register cloned socket handle so stop_sse() can interrupt blocking reads in <1ms via Shutdown::Both.
    if let Ok(cloned) = stream.try_clone() {
        *client.active_sse_stream.lock().unwrap() = Some(cloned);
    }
    let _stream_guard = ActiveSseStreamGuard { client };
    if client.stop_flag.load(Ordering::SeqCst) {
        let _ = stream.shutdown(Shutdown::Both);
        return false;
    }

    let req = format!(
        "GET /api/events HTTP/1.1\r\nHost: 127.0.0.1:{}\r\nAccept: text/event-stream\r\nCache-Control: no-cache\r\nConnection: keep-alive\r\n\r\n",
        client.port
    );
    if stream.write_all(req.as_bytes()).is_err() {
        return false;
    }

    let mut reader = BufReader::new(stream);
    let mut status_line = String::new();
    if reader.read_line(&mut status_line).unwrap_or(0) == 0 || !status_line.contains(" 200 ") {
        return false;
    }

    // Consume HTTP headers
    let mut is_chunked = false;
    loop {
        let mut hdr = String::new();
        if reader.read_line(&mut hdr).unwrap_or(0) == 0 {
            return false;
        }
        if hdr == "\r\n" || hdr == "\n" {
            break;
        }
        if hdr.to_ascii_lowercase().contains("transfer-encoding:")
            && hdr.to_ascii_lowercase().contains("chunked")
        {
            is_chunked = true;
        }
    }

    client.state.lock().unwrap().connected = true;
    client.fire_visual_dirty();

    let mut current_event = "message".to_string();
    let mut data_lines: Vec<String> = Vec::new();

    if is_chunked {
        let mut pending_line = String::new();
        loop {
            if client.stop_flag.load(Ordering::Relaxed) {
                break;
            }
            let mut size_line = String::new();
            if reader.read_line(&mut size_line).unwrap_or(0) == 0 {
                break;
            }
            let hex = size_line.trim().split(';').next().unwrap_or("").trim();
            let Ok(chunk_size) = usize::from_str_radix(hex, 16) else {
                break;
            };
            if chunk_size == 0 {
                break;
            }
            let mut chunk_buf = vec![0u8; chunk_size];
            if reader.read_exact(&mut chunk_buf).is_err() {
                break;
            }
            let mut crlf = [0u8; 2];
            let _ = reader.read_exact(&mut crlf);

            let text = String::from_utf8_lossy(&chunk_buf);
            pending_line.push_str(&text);
            while let Some(pos) = pending_line.find('\n') {
                let line = pending_line[..pos].trim_end_matches('\r').to_string();
                pending_line.drain(..=pos);
                process_sse_line(client, &line, &mut current_event, &mut data_lines);
            }
        }
    } else {
        loop {
            if client.stop_flag.load(Ordering::Relaxed) {
                break;
            }
            let mut raw = String::new();
            match reader.read_line(&mut raw) {
                Ok(0) => break,
                Ok(_) => {
                    let line = raw.trim_end_matches(&['\r', '\n'][..]);
                    process_sse_line(client, line, &mut current_event, &mut data_lines);
                }
                Err(_) => break,
            }
        }
    }
    true
}

fn process_sse_line(
    client: &BackendClient,
    line: &str,
    current_event: &mut String,
    data_lines: &mut Vec<String>,
) {
    if line.is_empty() {
        if !data_lines.is_empty() {
            let payload = data_lines.join("\n");
            client.handle_sse_event(current_event, &payload);
            data_lines.clear();
        }
        *current_event = "message".to_string();
    } else if line.starts_with(':') {
        // heartbeat comment
    } else if let Some(rest) = line.strip_prefix("event:") {
        *current_event = rest.trim().to_string();
    } else if let Some(rest) = line.strip_prefix("data:") {
        data_lines.push(rest.trim().to_string());
    }
}

fn http_request(
    port: u16,
    method: &str,
    path: &str,
    body: Option<&[u8]>,
    timeout: Duration,
) -> Result<(u16, String), String> {
    let addr = format!("127.0.0.1:{}", port);
    let mut stream = TcpStream::connect_timeout(&addr.parse().unwrap(), Duration::from_secs(2))
        .map_err(|e| e.to_string())?;
    let _ = stream.set_read_timeout(Some(timeout));
    let _ = stream.set_write_timeout(Some(timeout));

    let body_bytes = body.unwrap_or(&[]);
    let mut req = format!(
        "{} {} HTTP/1.1\r\nHost: 127.0.0.1:{}\r\nConnection: close\r\n",
        method, path, port
    );
    if !body_bytes.is_empty() || method == "POST" || method == "PUT" {
        req.push_str("Content-Type: application/json\r\n");
        req.push_str(&format!("Content-Length: {}\r\n", body_bytes.len()));
    }
    req.push_str("\r\n");

    stream
        .write_all(req.as_bytes())
        .map_err(|e| e.to_string())?;
    if !body_bytes.is_empty() {
        stream.write_all(body_bytes).map_err(|e| e.to_string())?;
    }
    let _ = stream.flush();

    let mut raw = Vec::new();
    stream.read_to_end(&mut raw).map_err(|e| e.to_string())?;
    let Some(hdr_end) = raw.windows(4).position(|w| w == b"\r\n\r\n") else {
        return Err("无效的 HTTP 响应".to_string());
    };
    let hdr_str = String::from_utf8_lossy(&raw[..hdr_end]);
    let status = hdr_str
        .lines()
        .next()
        .and_then(|l| l.split_whitespace().nth(1))
        .and_then(|s| s.parse::<u16>().ok())
        .unwrap_or(500);

    let is_chunked = hdr_str
        .to_ascii_lowercase()
        .contains("transfer-encoding: chunked");
    let body_slice = &raw[hdr_end + 4..];
    let decoded = if is_chunked {
        decode_chunked_body(body_slice)
    } else {
        String::from_utf8_lossy(body_slice).to_string()
    };
    Ok((status, decoded))
}

fn decode_chunked_body(raw: &[u8]) -> String {
    let mut out = Vec::new();
    let mut pos = 0usize;
    while pos < raw.len() {
        let Some(rel) = raw[pos..].windows(2).position(|w| w == b"\r\n") else {
            break;
        };
        let len_str = String::from_utf8_lossy(&raw[pos..pos + rel]);
        let hex = len_str.trim().split(';').next().unwrap_or("").trim();
        let Ok(sz) = usize::from_str_radix(hex, 16) else {
            break;
        };
        pos += rel + 2;
        if sz == 0 || pos + sz > raw.len() {
            break;
        }
        out.extend_from_slice(&raw[pos..pos + sz]);
        pos += sz + 2;
    }
    String::from_utf8_lossy(&out).to_string()
}

fn extract_err(resp: &str) -> Option<String> {
    let v: Value = serde_json::from_str(resp).ok()?;
    v.get("detail")
        .or_else(|| v.get("error"))
        .and_then(|s| s.as_str())
        .map(ToOwned::to_owned)
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::net::TcpListener;

    #[test]
    fn stop_sse_wakes_blocked_stream_immediately() {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let port = listener.local_addr().unwrap().port();
        let server_done = Arc::new(AtomicBool::new(false));
        let done_clone = Arc::clone(&server_done);
        let accepted_sse = Arc::new(AtomicBool::new(false));
        let accepted_clone = Arc::clone(&accepted_sse);

        let srv = thread::spawn(move || {
            let _ = listener.set_nonblocking(true);
            let mut held_streams = Vec::new();
            while !done_clone.load(Ordering::Relaxed) {
                match listener.accept() {
                    Ok((mut s, _)) => {
                        let _ = s.set_read_timeout(Some(Duration::from_millis(500)));
                        let mut buf = [0u8; 1024];
                        let n = s.read(&mut buf).unwrap_or(0);
                        let req = String::from_utf8_lossy(&buf[..n]);
                        if req.starts_with("GET /api/events ") {
                            let _ = s.write_all(
                                b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nConnection: keep-alive\r\n\r\n",
                            );
                            let _ = s.flush();
                            accepted_clone.store(true, Ordering::SeqCst);
                            // Intentionally keep socket open with zero further writes to simulate 25s idle wait
                            held_streams.push(s);
                        } else {
                            let body = b"{}";
                            let resp = format!(
                                "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n",
                                body.len()
                            );
                            let _ = s.write_all(resp.as_bytes());
                            let _ = s.write_all(body);
                        }
                    }
                    Err(ref e) if e.kind() == std::io::ErrorKind::WouldBlock => {
                        thread::sleep(Duration::from_millis(10));
                    }
                    Err(_) => break,
                }
            }
        });

        let client = Arc::new(BackendClient::new(port));
        client.start_sse();

        let wait_deadline = Instant::now() + Duration::from_secs(3);
        while !accepted_sse.load(Ordering::SeqCst) && Instant::now() < wait_deadline {
            thread::sleep(Duration::from_millis(15));
        }
        assert!(accepted_sse.load(Ordering::SeqCst), "SSE client did not connect");
        // Give SSE reader thread a brief moment to enter blocking read_line()
        thread::sleep(Duration::from_millis(50));

        let t0 = Instant::now();
        client.stop_sse();
        let elapsed = t0.elapsed();
        assert!(
            elapsed < Duration::from_millis(500),
            "stop_sse took {:?}, expected < 500ms",
            elapsed
        );

        server_done.store(true, Ordering::SeqCst);
        let _ = srv.join();
    }
}
