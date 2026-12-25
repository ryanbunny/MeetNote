use std::fs;
use std::io::{Read, Write};
use std::net::{TcpListener, TcpStream};
use std::path::PathBuf;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Condvar, Mutex};
use std::thread::{self, JoinHandle};
use std::time::{Duration, Instant};

use serde_json::json;

use crate::capture::CaptureEngine;
use crate::detector::MeetingDetector;
use crate::protocol::{
    CaptureRequest, ControlEndpointFile, MeterSSEPayload, MicTestStartRequest, PermissionStatus,
    VideoSourceRequest, APP_VERSION, SERVICE_NAME,
};
use crate::window_finder::inspect_environment;

const MAX_HEADER_BYTES: usize = 16 * 1024;
const MAX_BODY_BYTES: usize = 1024 * 1024; // 1 MB hard cap per request

pub type SimpleCallback = Arc<dyn Fn() + Send + Sync>;

struct SseClient {
    id: u64,
    stream: TcpStream,
}

struct SseHubInner {
    next_id: u64,
    clients: Vec<SseClient>,
    pending_state_broadcast: bool,
    pending_mic_test_broadcast: bool,
    pending_env_broadcast: bool,
    shutdown: bool,
}

struct SseHub {
    inner: Mutex<SseHubInner>,
    cv: Condvar,
}

impl SseHub {
    fn new() -> Self {
        Self {
            inner: Mutex::new(SseHubInner {
                next_id: 1,
                clients: Vec::new(),
                pending_state_broadcast: false,
                pending_mic_test_broadcast: false,
                pending_env_broadcast: false,
                shutdown: false,
            }),
            cv: Condvar::new(),
        }
    }

    fn add_client(&self, stream: TcpStream) {
        let mut g = self.inner.lock().unwrap();
        let id = g.next_id;
        g.next_id += 1;
        g.clients.push(SseClient { id, stream });
        self.cv.notify_all();
    }

    fn notify_state_changed(&self) {
        let mut g = self.inner.lock().unwrap();
        g.pending_state_broadcast = true;
        self.cv.notify_all();
    }

    fn notify_mic_test_changed(&self) {
        let mut g = self.inner.lock().unwrap();
        g.pending_mic_test_broadcast = true;
        self.cv.notify_all();
    }

    fn notify_env_changed(&self) {
        let mut g = self.inner.lock().unwrap();
        g.pending_env_broadcast = true;
        self.cv.notify_all();
    }

    fn shutdown(&self) {
        let mut g = self.inner.lock().unwrap();
        g.shutdown = true;
        g.clients.clear();
        self.cv.notify_all();
    }

    fn broadcast_raw(&self, payload: &[u8]) {
        let mut g = self.inner.lock().unwrap();
        if g.clients.is_empty() {
            return;
        }
        let mut dead_ids: Vec<u64> = Vec::new();
        for c in &mut g.clients {
            if c.stream.write_all(payload).is_err() || c.stream.flush().is_err() {
                dead_ids.push(c.id);
            }
        }
        if !dead_ids.is_empty() {
            g.clients.retain(|c| !dead_ids.contains(&c.id));
        }
    }
}

pub struct LocalControlServer {
    endpoint_path: PathBuf,
    #[cfg(test)]
    url: String,
    token: String,
    engine: Arc<CaptureEngine>,
    detector: Arc<MeetingDetector>,
    sse_hub: Arc<SseHub>,
    stop_flag: Arc<AtomicBool>,
    on_state_changed: Arc<Mutex<Option<SimpleCallback>>>,
    on_shutdown_requested: Arc<Mutex<Option<SimpleCallback>>>,
    accept_thread: Mutex<Option<JoinHandle<()>>>,
    sse_thread: Mutex<Option<JoinHandle<()>>>,
}

impl LocalControlServer {
    pub fn start(
        endpoint_path: PathBuf,
        engine: Arc<CaptureEngine>,
        detector: Arc<MeetingDetector>,
    ) -> Result<Arc<Self>, String> {
        let listener = TcpListener::bind("127.0.0.1:0")
            .map_err(|e| format!("无法绑定本地控制端口 127.0.0.1:0：{}", e))?;
        let local_addr = listener
            .local_addr()
            .map_err(|e| format!("无法获取监听端口：{}", e))?;
        let url = format!("http://127.0.0.1:{}", local_addr.port());
        let token = generate_random_hex_token_64()?;

        if let Some(parent) = endpoint_path.parent() {
            fs::create_dir_all(parent)
                .map_err(|e| format!("无法创建控制端点目录 ({}): {}", parent.display(), e))?;
        }

        let endpoint_file = ControlEndpointFile {
            url: url.clone(),
            token: token.clone(),
            pid: std::process::id(),
            version: APP_VERSION.to_string(),
        };
        let ep_json = serde_json::to_string_pretty(&endpoint_file)
            .map_err(|e| format!("序列化 control.endpoint.json 失败：{}", e))?;
        let tmp_path = endpoint_path.with_extension("json.tmp");
        fs::write(&tmp_path, ep_json.as_bytes())
            .map_err(|e| format!("写入 control.endpoint.json.tmp 失败：{}", e))?;
        fs::rename(&tmp_path, &endpoint_path)
            .map_err(|e| format!("替换 control.endpoint.json 失败：{}", e))?;

        let _ = listener.set_nonblocking(true);

        let server = Arc::new(Self {
            endpoint_path,
            #[cfg(test)]
            url,
            token,
            engine,
            detector,
            sse_hub: Arc::new(SseHub::new()),
            stop_flag: Arc::new(AtomicBool::new(false)),
            on_state_changed: Arc::new(Mutex::new(None)),
            on_shutdown_requested: Arc::new(Mutex::new(None)),
            accept_thread: Mutex::new(None),
            sse_thread: Mutex::new(None),
        });

        // Start SSE broadcaster thread (0% idle CPU when no clients or idle)
        let sse_srv = Arc::clone(&server);
        let sse_handle = thread::Builder::new()
            .name("meetnote-ctrl-sse".to_string())
            .spawn(move || run_sse_broadcaster(sse_srv))
            .map_err(|e| format!("无法启动 SSE 广播线程：{}", e))?;
        *server.sse_thread.lock().unwrap() = Some(sse_handle);

        // Start accept loop thread
        let acc_srv = Arc::clone(&server);
        let acc_handle = thread::Builder::new()
            .name("meetnote-ctrl-accept".to_string())
            .spawn(move || run_accept_loop(listener, acc_srv))
            .map_err(|e| format!("无法启动本地控制监听线程：{}", e))?;
        *server.accept_thread.lock().unwrap() = Some(acc_handle);

        Ok(server)
    }

    #[cfg(test)]
    pub fn url(&self) -> &str {
        &self.url
    }

    #[cfg(test)]
    pub fn token(&self) -> &str {
        &self.token
    }

    pub fn set_callbacks(
        &self,
        on_state_changed: Option<SimpleCallback>,
        on_shutdown_requested: Option<SimpleCallback>,
    ) {
        *self.on_state_changed.lock().unwrap() = on_state_changed;
        *self.on_shutdown_requested.lock().unwrap() = on_shutdown_requested;
    }

    pub fn notify_state_changed(&self) {
        self.sse_hub.notify_state_changed();
    }

    pub fn notify_mic_test_changed(&self) {
        self.sse_hub.notify_mic_test_changed();
    }

    pub fn notify_env_changed(&self) {
        self.sse_hub.notify_env_changed();
    }

    pub fn stop(&self) {
        if self.stop_flag.swap(true, Ordering::SeqCst) {
            return;
        }
        self.sse_hub.shutdown();
        if let Some(h) = self.accept_thread.lock().unwrap().take() {
            let _ = h.join();
        }
        if let Some(h) = self.sse_thread.lock().unwrap().take() {
            let _ = h.join();
        }
        let _ = fs::remove_file(&self.endpoint_path);
    }
}

impl Drop for LocalControlServer {
    fn drop(&mut self) {
        self.stop();
    }
}

fn run_accept_loop(listener: TcpListener, server: Arc<LocalControlServer>) {
    while !server.stop_flag.load(Ordering::Relaxed) {
        match listener.accept() {
            Ok((stream, _addr)) => {
                let _ = stream.set_nonblocking(false);
                let _ = stream.set_read_timeout(Some(Duration::from_secs(10)));
                let _ = stream.set_write_timeout(Some(Duration::from_secs(10)));
                let _ = stream.set_nodelay(true);
                let srv = Arc::clone(&server);
                let _ = thread::Builder::new()
                    .name("meetnote-ctrl-req".to_string())
                    .spawn(move || handle_client(stream, srv));
            }
            Err(ref e) if e.kind() == std::io::ErrorKind::WouldBlock => {
                thread::sleep(Duration::from_millis(25));
            }
            Err(_) => {
                thread::sleep(Duration::from_millis(50));
            }
        }
    }
}

fn run_sse_broadcaster(server: Arc<LocalControlServer>) {
    let mut last_meter = Instant::now();
    let mut last_mic_test = Instant::now();
    let mut last_keepalive = Instant::now();

    loop {
        let (has_clients, pending_state, pending_mic, pending_env, shutdown) = {
            let mut g = server.sse_hub.inner.lock().unwrap();
            loop {
                if g.shutdown {
                    return;
                }
                if g.pending_state_broadcast
                    || g.pending_mic_test_broadcast
                    || g.pending_env_broadcast
                {
                    break;
                }
                if g.clients.is_empty() {
                    g = server.sse_hub.cv.wait(g).unwrap();
                    continue;
                }
                // Connected clients: compute minimum wake interval
                let is_rec = server.engine.is_recording();
                let is_mt = server.engine.mic_tester.is_active();
                let mut wait_dur = Duration::from_secs(15)
                    .saturating_sub(last_keepalive.elapsed());
                if is_rec {
                    let m_wait = Duration::from_millis(71).saturating_sub(last_meter.elapsed());
                    wait_dur = wait_dur.min(m_wait);
                }
                if is_mt {
                    let mt_wait =
                        Duration::from_millis(66).saturating_sub(last_mic_test.elapsed());
                    wait_dur = wait_dur.min(mt_wait);
                }
                if wait_dur.is_zero() {
                    break;
                }
                let (ng, _) = server.sse_hub.cv.wait_timeout(g, wait_dur).unwrap();
                g = ng;
                break;
            }
            let st = g.pending_state_broadcast;
            let mt = g.pending_mic_test_broadcast;
            let env = g.pending_env_broadcast;
            g.pending_state_broadcast = false;
            g.pending_mic_test_broadcast = false;
            g.pending_env_broadcast = false;
            (!g.clients.is_empty(), st, mt, env, g.shutdown)
        };

        if shutdown {
            return;
        }
        if !has_clients {
            continue;
        }

        if pending_state {
            let frame = make_state_sse_frame(&server.engine);
            server.sse_hub.broadcast_raw(frame.as_bytes());
            let meter = make_meter_sse_frame(&server.engine, &server.detector);
            server.sse_hub.broadcast_raw(meter.as_bytes());
            last_meter = Instant::now();
        }
        if pending_mic {
            let frame = make_mic_test_sse_frame(&server.engine);
            server.sse_hub.broadcast_raw(frame.as_bytes());
            last_mic_test = Instant::now();
        }
        if pending_env {
            let snap = inspect_environment(&server.detector.current_state());
            let json_str = serde_json::to_string(&snap).unwrap_or_else(|_| "{}".to_string());
            let frame = format!("event: env\ndata: {}\n\n", json_str);
            server.sse_hub.broadcast_raw(frame.as_bytes());
        }

        if server.engine.is_recording() && last_meter.elapsed() >= Duration::from_millis(70) {
            let frame = make_meter_sse_frame(&server.engine, &server.detector);
            server.sse_hub.broadcast_raw(frame.as_bytes());
            last_meter = Instant::now();
        }

        if server.engine.mic_tester.is_active()
            && last_mic_test.elapsed() >= Duration::from_millis(65)
        {
            let frame = make_mic_test_sse_frame(&server.engine);
            server.sse_hub.broadcast_raw(frame.as_bytes());
            last_mic_test = Instant::now();
        }

        if last_keepalive.elapsed() >= Duration::from_secs(15) {
            server.sse_hub.broadcast_raw(b": keepalive\n\n");
            last_keepalive = Instant::now();
        }
    }
}

#[derive(Debug)]
pub struct ParsedHttpRequest {
    pub method: String,
    pub path: String,
    pub token_header: Option<String>,
    pub body: Vec<u8>,
}

#[derive(Debug, PartialEq, Eq)]
pub enum ParseHttpError {
    EmptyOrClosed,
    HeaderTooLarge,
    BodyTooLarge,
    BadRequest,
}

pub fn read_http_request(stream: &mut TcpStream) -> Result<ParsedHttpRequest, ParseHttpError> {
    let mut buf: Vec<u8> = Vec::with_capacity(2048);
    let mut chunk = [0u8; 4096];
    let header_end: usize;

    loop {
        if let Some(pos) = find_header_end(&buf) {
            header_end = pos;
            break;
        }
        if buf.len() > MAX_HEADER_BYTES {
            return Err(ParseHttpError::HeaderTooLarge);
        }
        match stream.read(&mut chunk) {
            Ok(0) => return Err(ParseHttpError::EmptyOrClosed),
            Ok(n) => buf.extend_from_slice(&chunk[..n]),
            Err(ref e) if e.kind() == std::io::ErrorKind::Interrupted => continue,
            Err(_) => return Err(ParseHttpError::EmptyOrClosed),
        }
    }

    let header_str = std::str::from_utf8(&buf[..header_end]).map_err(|_| ParseHttpError::BadRequest)?;
    let mut lines = header_str.split("\r\n");
    let first_line = lines.next().ok_or(ParseHttpError::BadRequest)?;
    let mut parts = first_line.split_whitespace();
    let method = parts.next().ok_or(ParseHttpError::BadRequest)?.to_string();
    let full_path = parts.next().ok_or(ParseHttpError::BadRequest)?;
    let path = full_path
        .split('?')
        .next()
        .unwrap_or(full_path)
        .to_string();

    let mut content_length: usize = 0;
    let mut token_header: Option<String> = None;

    for line in lines {
        if let Some((k, v)) = line.split_once(':') {
            let key = k.trim();
            let val = v.trim();
            if key.eq_ignore_ascii_case("content-length") {
                content_length = val.parse::<usize>().map_err(|_| ParseHttpError::BadRequest)?;
            } else if key.eq_ignore_ascii_case("x-meetnote-token") {
                token_header = Some(val.to_string());
            }
        }
    }

    if content_length > MAX_BODY_BYTES {
        return Err(ParseHttpError::BodyTooLarge);
    }

    let body_start = header_end + 4;
    let mut body = if body_start <= buf.len() {
        buf[body_start..].to_vec()
    } else {
        Vec::new()
    };

    while body.len() < content_length {
        let remaining = content_length - body.len();
        let to_read = chunk.len().min(remaining);
        match stream.read(&mut chunk[..to_read]) {
            Ok(0) => break,
            Ok(n) => body.extend_from_slice(&chunk[..n]),
            Err(ref e) if e.kind() == std::io::ErrorKind::Interrupted => continue,
            Err(_) => break,
        }
    }
    body.truncate(content_length);

    Ok(ParsedHttpRequest {
        method,
        path,
        token_header,
        body,
    })
}

fn find_header_end(buf: &[u8]) -> Option<usize> {
    buf.windows(4).position(|w| w == b"\r\n\r\n")
}

/// Constant-time token comparison to prevent timing side-channels on X-MeetNote-Token.
pub fn verify_token(provided: Option<&str>, expected: &str) -> bool {
    let Some(p) = provided else {
        return false;
    };
    let a = p.as_bytes();
    let b = expected.as_bytes();
    if a.len() != b.len() || b.is_empty() {
        return false;
    }
    let mut diff: u8 = 0;
    for (&x, &y) in a.iter().zip(b.iter()) {
        diff |= x ^ y;
    }
    diff == 0
}

fn handle_client(mut stream: TcpStream, server: Arc<LocalControlServer>) {
    let req = match read_http_request(&mut stream) {
        Ok(r) => r,
        Err(ParseHttpError::EmptyOrClosed) => return,
        Err(ParseHttpError::HeaderTooLarge) => {
            send_json_response(&mut stream, 431, &json_error("Request header too large"));
            return;
        }
        Err(ParseHttpError::BodyTooLarge) => {
            send_json_response(&mut stream, 413, &json_error("Request body exceeds 1MB limit"));
            return;
        }
        Err(ParseHttpError::BadRequest) => {
            send_json_response(&mut stream, 400, &json_error("Bad HTTP request"));
            return;
        }
    };

    // Enforce X-MeetNote-Token on ALL endpoints (HTTP & SSE)
    if !verify_token(req.token_header.as_deref(), &server.token) {
        send_json_response(&mut stream, 401, &json_error("Unauthorized"));
        return;
    }

    // Streaming SSE endpoint keeps TCP connection open
    if req.method == "GET" && req.path == "/stream/meters" {
        upgrade_to_meter_sse(stream, server);
        return;
    }

    let (status, body, trigger_shutdown) = route_request(&req.method, &req.path, &req.body, &server);
    send_json_response(&mut stream, status, &body);
    drop(stream);

    if trigger_shutdown {
        let cb = server.on_shutdown_requested.lock().unwrap().clone();
        if let Some(f) = cb {
            thread::spawn(move || {
                thread::sleep(Duration::from_millis(50));
                f();
            });
        }
    }
}

fn route_request(
    method: &str,
    path: &str,
    body: &[u8],
    server: &Arc<LocalControlServer>,
) -> (u16, Vec<u8>, bool) {
    match (method, path) {
        ("GET", "/health") => (
            200,
            serde_json::to_vec(&json!({
                "ok": true,
                "service": SERVICE_NAME,
                "pid": std::process::id(),
                "version": APP_VERSION,
                "platform": "windows"
            }))
            .unwrap_or_else(|_| b"{}".to_vec()),
            false,
        ),

        ("GET", "/status") => {
            let st = server.engine.current_status();
            (200, serde_json::to_vec(&st).unwrap_or_else(|_| b"{}".to_vec()), false)
        }

        ("GET", "/environment") => {
            let snap = inspect_environment(&server.detector.current_state());
            (200, serde_json::to_vec(&snap).unwrap_or_else(|_| b"{}".to_vec()), false)
        }

        ("POST", "/permissions/request") => {
            let inputs = crate::audio::list_input_devices();
            let perms = PermissionStatus {
                screen_recording: true,
                microphone: if inputs.is_empty() {
                    "denied".to_string()
                } else {
                    "authorized".to_string()
                },
            };
            (200, serde_json::to_vec(&perms).unwrap_or_else(|_| b"{}".to_vec()), false)
        }

        ("POST", "/permissions/open-screen") => (
            200,
            serde_json::to_vec(&json!({ "ok": true })).unwrap_or_else(|_| b"{}".to_vec()),
            false,
        ),

        ("POST", "/permissions/open-mic") => {
            crate::launcher::open_url_or_path("ms-settings:privacy-microphone");
            (
                200,
                serde_json::to_vec(&json!({ "ok": true })).unwrap_or_else(|_| b"{}".to_vec()),
                false,
            )
        }

        ("POST", "/start") => {
            let req: CaptureRequest = match serde_json::from_slice(body) {
                Ok(r) => r,
                Err(e) => return (400, json_error(&format!("无效的录制参数：{}", e)), false),
            };
            match server.engine.start(req) {
                Ok(st) => {
                    server.notify_state_changed();
                    fire_state_cb(server);
                    (200, serde_json::to_vec(&st).unwrap_or_else(|_| b"{}".to_vec()), false)
                }
                Err(msg) => (400, json_error(&msg), false),
            }
        }

        ("POST", "/pause") => match server.engine.pause() {
            Ok(st) => {
                server.notify_state_changed();
                fire_state_cb(server);
                (200, serde_json::to_vec(&st).unwrap_or_else(|_| b"{}".to_vec()), false)
            }
            Err(msg) => (400, json_error(&msg), false),
        },

        ("POST", "/resume") => match server.engine.resume() {
            Ok(st) => {
                server.notify_state_changed();
                fire_state_cb(server);
                (200, serde_json::to_vec(&st).unwrap_or_else(|_| b"{}".to_vec()), false)
            }
            Err(msg) => (400, json_error(&msg), false),
        },

        ("POST", "/stop") => match server.engine.stop() {
            Ok(res) => {
                server.notify_state_changed();
                fire_state_cb(server);
                (200, serde_json::to_vec(&res).unwrap_or_else(|_| b"{}".to_vec()), false)
            }
            Err(msg) => (400, json_error(&msg), false),
        },

        ("POST", "/video-source") => {
            let req: VideoSourceRequest = match serde_json::from_slice(body) {
                Ok(r) => r,
                Err(e) => return (400, json_error(&format!("无效的视频源请求：{}", e)), false),
            };
            match server.engine.set_video_source(&req.source, req.display_id) {
                Ok(st) => {
                    server.notify_state_changed();
                    fire_state_cb(server);
                    (200, serde_json::to_vec(&st).unwrap_or_else(|_| b"{}".to_vec()), false)
                }
                Err(msg) => (400, json_error(&msg), false),
            }
        }

        ("POST", "/mic-test/start") => {
            if server.engine.is_recording() {
                return (
                    400,
                    json_error("正在录制中，请先停止录制后再进行会前试音"),
                    false,
                );
            }
            let req: MicTestStartRequest = if body.is_empty() {
                MicTestStartRequest::default()
            } else {
                serde_json::from_slice(body).unwrap_or_default()
            };
            let dur = req.duration_sec.unwrap_or(15) as f64;
            match server.engine.mic_tester.start(req.device_uid, dur) {
                Ok(device_name) => {
                    server.notify_mic_test_changed();
                    fire_state_cb(server);
                    (
                        200,
                        serde_json::to_vec(&json!({ "ok": true, "deviceName": device_name }))
                            .unwrap_or_else(|_| b"{}".to_vec()),
                        false,
                    )
                }
                Err(msg) => (400, json_error(&msg), false),
            }
        }

        ("POST", "/mic-test/stop") => {
            server.engine.mic_tester.stop();
            server.notify_mic_test_changed();
            fire_state_cb(server);
            (
                200,
                serde_json::to_vec(&json!({ "ok": true })).unwrap_or_else(|_| b"{}".to_vec()),
                false,
            )
        }

        ("POST", "/shutdown") => (
            200,
            serde_json::to_vec(&json!({ "ok": true, "shuttingDown": true }))
                .unwrap_or_else(|_| b"{}".to_vec()),
            true,
        ),

        _ => (404, json_error(&format!("Not found: {} {}", method, path)), false),
    }
}

fn fire_state_cb(server: &Arc<LocalControlServer>) {
    let cb = server.on_state_changed.lock().unwrap().clone();
    if let Some(f) = cb {
        f();
    }
}

fn upgrade_to_meter_sse(mut stream: TcpStream, server: Arc<LocalControlServer>) {
    // Short write timeout so dead SSE consumers never block broadcasts
    let _ = stream.set_write_timeout(Some(Duration::from_secs(2)));
    let mut initial = String::from(
        "HTTP/1.1 200 OK\r\nContent-Type: text/event-stream; charset=utf-8\r\nCache-Control: no-cache\r\nConnection: keep-alive\r\n\r\n",
    );
    initial.push_str(&make_meter_sse_frame(&server.engine, &server.detector));
    if server.engine.mic_tester.is_active() {
        initial.push_str(&make_mic_test_sse_frame(&server.engine));
    }
    if stream.write_all(initial.as_bytes()).is_err() || stream.flush().is_err() {
        return;
    }
    server.sse_hub.add_client(stream);
}

pub fn make_state_sse_frame(engine: &CaptureEngine) -> String {
    let st = engine.current_status();
    let json_str = serde_json::to_string(&st).unwrap_or_else(|_| "{}".to_string());
    format!("event: state\ndata: {}\n\n", json_str)
}

pub fn make_mic_test_sse_frame(engine: &CaptureEngine) -> String {
    let snap = engine.mic_tester.snapshot();
    let json_str = serde_json::to_string(&snap).unwrap_or_else(|_| "{}".to_string());
    format!("event: mic_test\ndata: {}\n\n", json_str)
}

pub fn make_meter_sse_frame(engine: &CaptureEngine, detector: &MeetingDetector) -> String {
    let st = engine.current_status();
    let meeting = detector.current_state();
    let payload = MeterSSEPayload {
        is_recording: st.is_recording,
        is_paused: st.is_paused,
        paused_seconds: st.paused_seconds,
        elapsed_seconds: st.elapsed_seconds,
        mic_level: st.mic_level,
        remote_level: st.remote_level,
        mic_muted_warning: st.mic_muted_warning,
        tencent_meeting_in_call: meeting.is_in_call,
    };
    let json_str = serde_json::to_string(&payload).unwrap_or_else(|_| "{}".to_string());
    format!("event: meter\ndata: {}\n\n", json_str)
}

fn send_json_response(stream: &mut TcpStream, status: u16, body: &[u8]) {
    let reason = match status {
        200 => "OK",
        400 => "Bad Request",
        401 => "Unauthorized",
        404 => "Not Found",
        413 => "Payload Too Large",
        431 => "Request Header Fields Too Large",
        _ => "Error",
    };
    let header = format!(
        "HTTP/1.1 {} {}\r\nContent-Type: application/json; charset=utf-8\r\nContent-Length: {}\r\nConnection: close\r\n\r\n",
        status,
        reason,
        body.len()
    );
    let _ = stream.write_all(header.as_bytes());
    let _ = stream.write_all(body);
    let _ = stream.flush();
}

fn json_error(message: &str) -> Vec<u8> {
    serde_json::to_vec(&json!({ "error": message })).unwrap_or_else(|_| b"{}".to_vec())
}

pub fn generate_random_hex_token_64() -> Result<String, String> {
    let mut bytes = [0u8; 32];
    fill_random_bytes(&mut bytes)?;
    let mut out = String::with_capacity(64);
    const HEX: &[u8; 16] = b"0123456789abcdef";
    for b in bytes {
        out.push(HEX[(b >> 4) as usize] as char);
        out.push(HEX[(b & 0x0f) as usize] as char);
    }
    Ok(out)
}

#[cfg(windows)]
fn fill_random_bytes(buf: &mut [u8]) -> Result<(), String> {
    use windows::Win32::Security::Cryptography::{BCryptGenRandom, BCRYPT_USE_SYSTEM_PREFERRED_RNG};
    let status = unsafe { BCryptGenRandom(None, buf, BCRYPT_USE_SYSTEM_PREFERRED_RNG) };
    if status.is_ok() {
        Ok(())
    } else {
        Err(format!("BCryptGenRandom 失败：{:?}", status))
    }
}

#[cfg(not(windows))]
fn fill_random_bytes(buf: &mut [u8]) -> Result<(), String> {
    let mut f = fs::File::open("/dev/urandom")
        .map_err(|e| format!("无法读取 /dev/urandom：{}", e))?;
    f.read_exact(buf)
        .map_err(|e| format!("读取随机数失败：{}", e))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn token_generation_and_constant_time_verification() {
        let t1 = generate_random_hex_token_64().unwrap();
        let t2 = generate_random_hex_token_64().unwrap();
        assert_eq!(t1.len(), 64);
        assert!(t1.chars().all(|c| c.is_ascii_hexdigit()));
        assert_ne!(t1, t2);

        assert!(verify_token(Some(&t1), &t1));
        assert!(!verify_token(Some(&t2), &t1));
        assert!(!verify_token(None, &t1));
        assert!(!verify_token(Some(""), &t1));
    }

    #[test]
    fn control_server_auth_and_endpoints_end_to_end() {
        let tmp_dir = std::env::temp_dir().join(format!(
            "meetnote_win_ctrl_test_{}",
            std::process::id()
        ));
        let _ = fs::create_dir_all(&tmp_dir);
        let ep_path = tmp_dir.join("control.endpoint.json");

        let engine = Arc::new(CaptureEngine::new(PathBuf::from("ffmpeg")));
        let detector = Arc::new(MeetingDetector::new());
        let server = LocalControlServer::start(ep_path.clone(), engine, detector).unwrap();

        // Verify endpoint JSON file written correctly
        let ep_text = fs::read_to_string(&ep_path).unwrap();
        let ep: ControlEndpointFile = serde_json::from_str(&ep_text).unwrap();
        assert_eq!(ep.url, server.url());
        assert_eq!(ep.token, server.token());
        assert_eq!(ep.version, "2.3.0");

        let addr = ep.url.trim_start_matches("http://");

        // 1. Missing token -> 401 Unauthorized
        let mut s1 = TcpStream::connect(addr).unwrap();
        s1.write_all(b"GET /health HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")
            .unwrap();
        let mut resp1 = String::new();
        s1.read_to_string(&mut resp1).unwrap();
        assert!(resp1.starts_with("HTTP/1.1 401 Unauthorized"), "got: {}", resp1);

        // 2. Valid token -> 200 /health with platform=windows
        let mut s2 = TcpStream::connect(addr).unwrap();
        let req2 = format!(
            "GET /health HTTP/1.1\r\nHost: 127.0.0.1\r\nX-MeetNote-Token: {}\r\n\r\n",
            ep.token
        );
        s2.write_all(req2.as_bytes()).unwrap();
        let mut resp2 = String::new();
        s2.read_to_string(&mut resp2).unwrap();
        assert!(resp2.starts_with("HTTP/1.1 200 OK"), "got: {}", resp2);
        assert!(resp2.contains("\"service\":\"MeetNoteWin\""));
        assert!(resp2.contains("\"platform\":\"windows\""));

        // 3. Valid token -> 200 /status
        let mut s3 = TcpStream::connect(addr).unwrap();
        let req3 = format!(
            "GET /status HTTP/1.1\r\nHost: 127.0.0.1\r\nX-MeetNote-Token: {}\r\n\r\n",
            ep.token
        );
        s3.write_all(req3.as_bytes()).unwrap();
        let mut resp3 = String::new();
        s3.read_to_string(&mut resp3).unwrap();
        assert!(resp3.starts_with("HTTP/1.1 200 OK"));
        assert!(resp3.contains("\"isRecording\":false"));

        // 4. Valid token -> GET /environment, POST /pause (400 idle), POST /mic-test/start + stop
        let send_authed = |method: &str, path: &str, body: &str| -> String {
            let mut s = TcpStream::connect(addr).unwrap();
            let req = format!(
                "{} {} HTTP/1.1\r\nHost: 127.0.0.1\r\nX-MeetNote-Token: {}\r\nContent-Type: application/json\r\nContent-Length: {}\r\n\r\n{}",
                method, path, ep.token, body.len(), body
            );
            s.write_all(req.as_bytes()).unwrap();
            let mut out = String::new();
            s.read_to_string(&mut out).unwrap();
            out
        };
        let env_resp = send_authed("GET", "/environment", "");
        assert!(env_resp.starts_with("HTTP/1.1 200 OK"));
        assert!(env_resp.contains("\"platform\":\"windows\""));
        assert!(env_resp.contains("\"screenRecording\":true"));

        let pause_idle = send_authed("POST", "/pause", "{}");
        assert!(pause_idle.starts_with("HTTP/1.1 400 Bad Request"));

        let mt_start = send_authed("POST", "/mic-test/start", r#"{"durationSec":5}"#);
        assert!(mt_start.starts_with("HTTP/1.1 200 OK"), "got: {}", mt_start);
        assert!(mt_start.contains("\"deviceName\""));

        let mt_stop = send_authed("POST", "/mic-test/stop", "{}");
        assert!(mt_stop.starts_with("HTTP/1.1 200 OK"));

        // 5. Valid token -> GET /stream/meters SSE initial meter frame
        let mut s4 = TcpStream::connect(addr).unwrap();
        s4.set_read_timeout(Some(Duration::from_secs(2))).unwrap();
        let req4 = format!(
            "GET /stream/meters HTTP/1.1\r\nHost: 127.0.0.1\r\nX-MeetNote-Token: {}\r\n\r\n",
            ep.token
        );
        s4.write_all(req4.as_bytes()).unwrap();
        let mut sse_txt = String::new();
        let mut sse_buf = [0u8; 2048];
        while !sse_txt.contains("event: meter") {
            let n = s4.read(&mut sse_buf).unwrap();
            assert!(n > 0, "SSE closed early: {}", sse_txt);
            sse_txt.push_str(&String::from_utf8_lossy(&sse_buf[..n]));
        }
        assert!(sse_txt.contains("text/event-stream"), "got: {}", sse_txt);
        assert!(sse_txt.contains("event: meter"), "got: {}", sse_txt);
        drop(s4);

        server.stop();
        assert!(!ep_path.exists());
        let _ = fs::remove_dir_all(&tmp_dir);
    }
}
