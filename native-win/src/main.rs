#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

mod audio;
mod backend_client;
mod capture;
mod control_server;
mod detector;
mod launcher;
mod protocol;
mod tray;
mod video;
mod window_finder;

use std::env;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Arc;
use std::thread;

use backend_client::BackendClient;
use capture::CaptureEngine;
use control_server::LocalControlServer;
use detector::MeetingDetector;
use launcher::{open_url_or_path, AppPaths, BackendLauncher};
use tray::{run_tray_loop, TrayContext, TrayHandle};

fn main() {
    enable_dpi_awareness();

    let paths = AppPaths::resolve();
    let dashboard_url = format!("http://127.0.0.1:{}", paths.backend_port);
    let is_autostart = env::args().any(|a| a.eq_ignore_ascii_case("--autostart"));

    // 1. Single-instance named mutex: if MeetNote is already running, open the Web dashboard and exit cleanly.
    let _single_instance_guard = match acquire_single_instance_mutex() {
        Some(g) => g,
        None => {
            if !is_autostart {
                open_url_or_path(&dashboard_url);
            }
            return;
        }
    };

    // 2. Core native subsystems
    let engine = Arc::new(CaptureEngine::new(paths.ffmpeg_exe.clone()));
    let detector = Arc::new(MeetingDetector::new());
    let backend = Arc::new(BackendClient::new(paths.backend_port));
    let launcher = Arc::new(BackendLauncher::new(paths.clone(), Arc::clone(&backend)));
    let tray_handle = TrayHandle::new();
    let shutting_down = Arc::new(AtomicBool::new(false));

    // 3. Start local HTTP/1.1 + SSE control server (127.0.0.1:0 + X-MeetNote-Token)
    let control_server = match LocalControlServer::start(
        paths.endpoint_path.clone(),
        Arc::clone(&engine),
        Arc::clone(&detector),
    ) {
        Ok(srv) => srv,
        Err(_) => return,
    };

    // Shared graceful shutdown routine (idempotent)
    let perform_shutdown: Arc<dyn Fn() + Send + Sync> = {
        let shutting_down = Arc::clone(&shutting_down);
        let detector = Arc::clone(&detector);
        let engine = Arc::clone(&engine);
        let backend = Arc::clone(&backend);
        let control_server = Arc::clone(&control_server);
        let launcher = Arc::clone(&launcher);
        Arc::new(move || {
            if shutting_down.swap(true, Ordering::SeqCst) {
                return;
            }
            detector.stop();
            engine.mic_tester.stop();
            if engine.is_recording() {
                let _ = engine.stop();
            }
            backend.stop_sse();
            control_server.stop();
            launcher.stop_backend();
        })
    };

    // 4. Wire callbacks across CaptureEngine, MicTester, MeetingDetector, LocalControlServer, BackendClient & Tray
    {
        let srv = Arc::clone(&control_server);
        let th = tray_handle.clone();
        let th_low_disk = tray_handle.clone();
        let backend_low_disk = Arc::clone(&backend);
        let det_in_call = Arc::clone(&detector);
        engine.set_callbacks(
            Some(Arc::new(move |_st| {
                srv.notify_state_changed();
                th.request_refresh();
            })),
            Some(Arc::new(move |reason| {
                let _ = backend_low_disk.stop_recording(false);
                th_low_disk.show_balloon("MeetNote 低磁盘自动停录".to_string(), reason);
                th_low_disk.request_refresh();
            })),
            Some(Arc::new(move || det_in_call.current_state().is_in_call)),
        );
    }

    {
        let srv = Arc::clone(&control_server);
        let th = tray_handle.clone();
        engine.mic_tester.set_on_state_changed(Some(Arc::new(move |_snap| {
            srv.notify_mic_test_changed();
            th.request_refresh();
        })));
    }

    {
        let th = tray_handle.clone();
        let th_quit = tray_handle.clone();
        control_server.set_callbacks(
            Some(Arc::new(move || th.request_refresh())),
            Some(Arc::new(move || {
                // Exit tray loop immediately so main() runs perform_shutdown() cleanly on the main thread.
                th_quit.request_quit();
            })),
        );
    }

    {
        let srv = Arc::clone(&control_server);
        let th = tray_handle.clone();

        let eng_start = Arc::clone(&engine);
        let backend_start = Arc::clone(&backend);
        let th_start = tray_handle.clone();

        let eng_stop = Arc::clone(&engine);
        let backend_stop = Arc::clone(&backend);
        let th_stop = tray_handle.clone();

        detector.set_callbacks(
            Some(Arc::new(move |_tstate| {
                srv.notify_state_changed();
                srv.notify_env_changed();
                th.request_refresh();
            })),
            Some(Arc::new(move || {
                let auto_rec = backend_start.snapshot().settings.auto_record_tencent;
                if !auto_rec || eng_start.is_recording() {
                    return;
                }
                let res = backend_start.start_recording("tencent_app", true, false);
                if res.started {
                    if res.continued {
                        th_start.show_balloon(
                            "MeetNote 已自动续接录制".to_string(),
                            format!("已自动续接上一场腾讯会议（第 {} 段）。", res.part_count),
                        );
                    } else {
                        th_start.show_balloon(
                            "MeetNote 已自动开始录制".to_string(),
                            "检测到腾讯会议通话已激活，正在录制画面与双轨语音。".to_string(),
                        );
                    }
                    th_start.request_refresh();
                }
            })),
            Some(Arc::new(move || {
                let st = eng_stop.current_status();
                let auto_stop = backend_stop.snapshot().settings.auto_stop_on_leave;
                if !auto_stop || !st.is_recording || st.mode.as_deref() != Some("tencent_app") {
                    return;
                }
                let out = backend_stop.stop_recording(false);
                if out.stopped {
                    if out.waiting_rejoin {
                        th_stop.show_balloon(
                            "MeetNote 正在等待重连续接".to_string(),
                            format!(
                                "检测到腾讯会议已断开，重连将自动续接为第 {} 段，也可右键托盘立即生成纪要。",
                                out.part_count + 1
                            ),
                        );
                    } else {
                        th_stop.show_balloon(
                            "MeetNote 已自动停止录制".to_string(),
                            "检测到腾讯会议已结束，正在快速封装并生成会议纪要。".to_string(),
                        );
                    }
                    th_stop.request_refresh();
                }
            })),
        );
    }

    {
        let det = Arc::clone(&detector);
        let th = tray_handle.clone();
        let th_notify = tray_handle.clone();
        let launcher_heal = Arc::clone(&launcher);
        let shutting_heal = Arc::clone(&shutting_down);
        backend.set_callbacks(
            Some(Arc::new(move |settings| {
                det.update_delays(settings.auto_record_delay_sec, settings.auto_stop_delay_sec);
            })),
            Some(Arc::new(move || th.request_refresh())),
            Some(Arc::new(move |title, body| {
                th_notify.show_balloon(title, body);
            })),
            Some(Arc::new(move || {
                if !shutting_heal.load(Ordering::Relaxed) {
                    launcher_heal.self_heal_with_cooldown();
                }
            })),
        );
    }

    // 5. Start Tencent Meeting call detector
    detector.start();

    // 6. Launch embedded Python backend silently if needed, connect SSE, and open browser on manual launch
    {
        let launcher_boot = Arc::clone(&launcher);
        let backend_boot = Arc::clone(&backend);
        let th_boot = tray_handle.clone();
        let dash_url = dashboard_url.clone();
        thread::Builder::new()
            .name("meetnote-boot".to_string())
            .spawn(move || {
                let ready = launcher_boot.ensure_backend_running();
                backend_boot.start_sse();
                th_boot.request_refresh();
                if !is_autostart && ready {
                    open_url_or_path(&dash_url);
                }
            })
            .ok();
    }

    // 7. Run Win32 system tray message loop on main thread until Quit
    let tray_ctx = TrayContext {
        paths,
        engine,
        detector,
        backend,
    };
    let _ = run_tray_loop(tray_ctx, tray_handle);

    // Ensure graceful cleanup on any exit path (Tray Quit, POST /shutdown, WM_CLOSE)
    perform_shutdown();
}

#[cfg(windows)]
fn enable_dpi_awareness() {
    use windows::Win32::UI::HiDpi::{
        SetProcessDpiAwarenessContext, DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2,
    };
    unsafe {
        let _ = SetProcessDpiAwarenessContext(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2);
    }
}

#[cfg(not(windows))]
fn enable_dpi_awareness() {}

#[cfg(windows)]
struct SingleInstanceGuard(windows::Win32::Foundation::HANDLE);

#[cfg(windows)]
impl Drop for SingleInstanceGuard {
    fn drop(&mut self) {
        if !self.0.is_invalid() {
            unsafe {
                let _ = windows::Win32::Foundation::CloseHandle(self.0);
            }
        }
    }
}

#[cfg(windows)]
fn acquire_single_instance_mutex() -> Option<SingleInstanceGuard> {
    use windows::core::w;
    use windows::Win32::Foundation::{CloseHandle, GetLastError, ERROR_ALREADY_EXISTS};
    use windows::Win32::System::Threading::CreateMutexW;

    let handle = unsafe { CreateMutexW(None, false, w!("Local\\MeetNote_SingleInstance_v2")) }.ok()?;
    let err = unsafe { GetLastError() };
    if err == ERROR_ALREADY_EXISTS {
        unsafe {
            let _ = CloseHandle(handle);
        }
        return None;
    }
    Some(SingleInstanceGuard(handle))
}

#[cfg(not(windows))]
struct SingleInstanceGuard;

#[cfg(not(windows))]
fn acquire_single_instance_mutex() -> Option<SingleInstanceGuard> {
    Some(SingleInstanceGuard)
}
