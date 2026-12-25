use std::sync::{Arc, Mutex};

use crate::backend_client::BackendClient;
use crate::capture::CaptureEngine;
use crate::detector::MeetingDetector;
use crate::launcher::AppPaths;
use crate::protocol::format_elapsed_duration;

#[derive(Clone)]
#[cfg_attr(not(windows), allow(dead_code))]
pub struct TrayContext {
    pub paths: AppPaths,
    pub engine: Arc<CaptureEngine>,
    pub detector: Arc<MeetingDetector>,
    pub backend: Arc<BackendClient>,
}

/// Pure tooltip formatter (unit-tested on all platforms).
pub fn build_tray_tooltip(
    is_recording: bool,
    is_paused: bool,
    elapsed_sec: f64,
    waiting_rejoin: bool,
    mic_test_active: bool,
    tencent_in_call: bool,
) -> String {
    if is_recording {
        let dur = format_elapsed_duration(elapsed_sec);
        if is_paused {
            format!("MeetNote · 已暂停 {}", dur)
        } else {
            format!("MeetNote · 录制中 {}", dur)
        }
    } else if waiting_rejoin {
        "MeetNote · 等待续接（点击操作）".to_string()
    } else if mic_test_active {
        "MeetNote · 正在 15 秒试音自检".to_string()
    } else if tencent_in_call {
        "MeetNote · 检测到腾讯会议通话中".to_string()
    } else {
        "MeetNote · 待机（双击打开工作台）".to_string()
    }
}

#[derive(Clone, Default)]
pub struct TrayHandle {
    #[cfg(windows)]
    hwnd_raw: Arc<Mutex<isize>>,
    balloon_queue: Arc<Mutex<Vec<(String, String)>>>,
}

impl TrayHandle {
    pub fn new() -> Self {
        Self {
            #[cfg(windows)]
            hwnd_raw: Arc::new(Mutex::new(0)),
            balloon_queue: Arc::new(Mutex::new(Vec::new())),
        }
    }

    pub fn request_refresh(&self) {
        #[cfg(windows)]
        win32_tray::post_refresh(&self.hwnd_raw);
    }

    pub fn show_balloon(&self, title: String, body: String) {
        self.balloon_queue.lock().unwrap().push((title, body));
        #[cfg(windows)]
        win32_tray::post_balloon(&self.hwnd_raw);
    }

    pub fn request_quit(&self) {
        #[cfg(windows)]
        win32_tray::post_quit(&self.hwnd_raw);
    }
}

#[cfg(windows)]
pub fn run_tray_loop(ctx: TrayContext, handle: TrayHandle) -> Result<(), String> {
    win32_tray::run_tray_loop(ctx, handle)
}

#[cfg(not(windows))]
pub fn run_tray_loop(_ctx: TrayContext, _handle: TrayHandle) -> Result<(), String> {
    Ok(())
}

#[cfg(windows)]
mod win32_tray {
    use super::*;
    use std::ffi::c_void;
    use std::mem::size_of;
    use std::sync::OnceLock;
    use std::thread;

    use windows::core::{w, PCWSTR};
    use windows::Win32::Foundation::{HINSTANCE, HWND, LPARAM, LRESULT, POINT, WPARAM};
    use windows::Win32::System::LibraryLoader::GetModuleHandleW;
    use windows::Win32::UI::Shell::{
        Shell_NotifyIconW, NIIF_INFO, NIF_ICON, NIF_INFO, NIF_MESSAGE, NIF_TIP, NIM_ADD,
        NIM_DELETE, NIM_MODIFY, NOTIFYICONDATAW,
    };
    use windows::Win32::UI::WindowsAndMessaging::{
        AppendMenuW, CreatePopupMenu, CreateWindowExW, DefWindowProcW, DestroyIcon, DestroyMenu,
        DestroyWindow, DispatchMessageW, GetCursorPos, GetMessageW, KillTimer, LoadIconW,
        LoadImageW, PostMessageW, PostQuitMessage, RegisterClassExW, RegisterWindowMessageW,
        SetForegroundWindow, SetTimer, TrackPopupMenuEx, TranslateMessage, HICON, IDI_APPLICATION,
        IMAGE_ICON, LR_DEFAULTSIZE, MF_CHECKED, MF_GRAYED, MF_SEPARATOR, MF_STRING, MF_UNCHECKED,
        MSG, TPM_BOTTOMALIGN, TPM_LEFTALIGN, TPM_NONOTIFY, TPM_RETURNCMD, TPM_RIGHTBUTTON,
        WINDOW_EX_STYLE, WINDOW_STYLE, WM_APP, WM_DESTROY, WM_LBUTTONDBLCLK, WM_LBUTTONUP,
        WM_RBUTTONUP, WM_TIMER, WNDCLASSEXW,
    };

    const WM_TRAY_ICON: u32 = WM_APP + 1;
    const WM_APP_REFRESH: u32 = WM_APP + 2;
    const WM_APP_BALLOON: u32 = WM_APP + 3;
    const WM_APP_QUIT: u32 = WM_APP + 4;

    const TIMER_STATUS_TICK: usize = 1;
    const TIMER_SINGLE_CLICK: usize = 2;

    const ID_START_REC: u32 = 1001;
    const ID_PAUSE_RESUME: u32 = 1002;
    const ID_STOP_REC: u32 = 1003;
    const ID_FINALIZE_NOW: u32 = 1004;
    const ID_MODE_TENCENT: u32 = 1010;
    const ID_MODE_DISPLAY: u32 = 1011;
    const ID_SRC_AUTO: u32 = 1015;
    const ID_SRC_ROOM: u32 = 1016;
    const ID_SRC_DISPLAY: u32 = 1017;
    const ID_TOGGLE_LOCK_ROOM: u32 = 1018;
    const ID_MIC_TEST: u32 = 1020;
    const ID_TOGGLE_AUTO_REC: u32 = 1030;
    const ID_TOGGLE_AUTO_STOP: u32 = 1031;
    const ID_TOGGLE_AUTOSTART: u32 = 1032;
    const ID_OPEN_DASHBOARD: u32 = 1040;
    const ID_OPEN_FOLDER: u32 = 1041;
    const ID_QUIT: u32 = 1099;

    struct GlobalTrayState {
        ctx: TrayContext,
        handle: TrayHandle,
        icon: HICON,
        taskbar_created_msg: u32,
    }
    unsafe impl Send for GlobalTrayState {}
    unsafe impl Sync for GlobalTrayState {}

    static TRAY_STATE: OnceLock<Mutex<Option<GlobalTrayState>>> = OnceLock::new();

    pub fn post_refresh(hwnd_raw: &Arc<Mutex<isize>>) {
        let raw = *hwnd_raw.lock().unwrap();
        if raw != 0 {
            unsafe {
                let _ = PostMessageW(HWND(raw as *mut c_void), WM_APP_REFRESH, WPARAM(0), LPARAM(0));
            }
        }
    }

    pub fn post_balloon(hwnd_raw: &Arc<Mutex<isize>>) {
        let raw = *hwnd_raw.lock().unwrap();
        if raw != 0 {
            unsafe {
                let _ = PostMessageW(HWND(raw as *mut c_void), WM_APP_BALLOON, WPARAM(0), LPARAM(0));
            }
        }
    }

    pub fn post_quit(hwnd_raw: &Arc<Mutex<isize>>) {
        let raw = *hwnd_raw.lock().unwrap();
        if raw != 0 {
            unsafe {
                let _ = PostMessageW(HWND(raw as *mut c_void), WM_APP_QUIT, WPARAM(0), LPARAM(0));
            }
        }
    }

    fn copy_wide_fixed<const N: usize>(dst: &mut [u16; N], text: &str) {
        dst.fill(0);
        for (i, ch) in text.encode_utf16().take(N - 1).enumerate() {
            dst[i] = ch;
        }
    }

    fn load_app_icon(hinst: HINSTANCE) -> HICON {
        // Load embedded resource ID 1 (MeetNote.ico compiled by build.rs)
        if let Ok(h) = unsafe {
            LoadImageW(
                hinst,
                PCWSTR(1usize as *const u16),
                IMAGE_ICON,
                0,
                0,
                LR_DEFAULTSIZE,
            )
        } {
            if !h.is_invalid() {
                return HICON(h.0);
            }
        }
        unsafe { LoadIconW(None, IDI_APPLICATION) }.unwrap_or_default()
    }

    fn add_tray_icon(hwnd: HWND, icon: HICON, tip: &str) {
        let mut nid = NOTIFYICONDATAW {
            cbSize: size_of::<NOTIFYICONDATAW>() as u32,
            hWnd: hwnd,
            uID: 1,
            uFlags: NIF_MESSAGE | NIF_ICON | NIF_TIP,
            uCallbackMessage: WM_TRAY_ICON,
            hIcon: icon,
            ..Default::default()
        };
        copy_wide_fixed(&mut nid.szTip, tip);
        unsafe {
            let _ = Shell_NotifyIconW(NIM_ADD, &nid);
        }
    }

    fn update_tray_tooltip(hwnd: HWND, tip: &str) {
        let mut nid = NOTIFYICONDATAW {
            cbSize: size_of::<NOTIFYICONDATAW>() as u32,
            hWnd: hwnd,
            uID: 1,
            uFlags: NIF_TIP,
            ..Default::default()
        };
        copy_wide_fixed(&mut nid.szTip, tip);
        unsafe {
            let _ = Shell_NotifyIconW(NIM_MODIFY, &nid);
        }
    }

    fn display_balloon(hwnd: HWND, title: &str, body: &str) {
        let mut nid = NOTIFYICONDATAW {
            cbSize: size_of::<NOTIFYICONDATAW>() as u32,
            hWnd: hwnd,
            uID: 1,
            uFlags: NIF_INFO,
            dwInfoFlags: NIIF_INFO,
            ..Default::default()
        };
        copy_wide_fixed(&mut nid.szInfoTitle, title);
        copy_wide_fixed(&mut nid.szInfo, body);
        unsafe {
            let _ = Shell_NotifyIconW(NIM_MODIFY, &nid);
        }
    }

    fn remove_tray_icon(hwnd: HWND) {
        let nid = NOTIFYICONDATAW {
            cbSize: size_of::<NOTIFYICONDATAW>() as u32,
            hWnd: hwnd,
            uID: 1,
            ..Default::default()
        };
        unsafe {
            let _ = Shell_NotifyIconW(NIM_DELETE, &nid);
        }
    }

    fn refresh_tooltip_from_state(hwnd: HWND, ctx: &TrayContext) {
        let st = ctx.engine.current_status();
        let det = ctx.detector.current_state();
        let bstate = ctx.backend.snapshot();
        let tip = build_tray_tooltip(
            st.is_recording,
            st.is_paused,
            st.elapsed_seconds,
            bstate.waiting_rejoin.is_some(),
            st.mic_test_active,
            det.is_in_call,
        );
        update_tray_tooltip(hwnd, &tip);
    }

    fn append_item(menu: windows::Win32::UI::WindowsAndMessaging::HMENU, flags: u32, id: usize, text: &str) {
        let wide: Vec<u16> = text.encode_utf16().chain(std::iter::once(0)).collect();
        unsafe {
            let _ = AppendMenuW(
                menu,
                windows::Win32::UI::WindowsAndMessaging::MENU_ITEM_FLAGS(flags),
                id,
                PCWSTR(wide.as_ptr()),
            );
        }
    }

    fn show_context_menu(hwnd: HWND, ctx: &TrayContext, handle: &TrayHandle) {
        let st = ctx.engine.current_status();
        let det = ctx.detector.current_state();
        let bstate = ctx.backend.snapshot();
        let launch_login = crate::launcher::is_launch_at_login_enabled();

        let Ok(menu) = (unsafe { CreatePopupMenu() }) else {
            return;
        };

        // 1. Status header
        let status_label = if st.is_recording {
            let dur = format_elapsed_duration(st.elapsed_seconds);
            if st.is_paused {
                format!("状态：已暂停 {}", dur)
            } else {
                format!("状态：录制中 {}", dur)
            }
        } else if let Some(ref wr) = bstate.waiting_rejoin {
            format!("状态：等待续接（第 {} 段）", wr.part_count)
        } else if st.mic_test_active {
            "状态：正在 15 秒麦克风试音...".to_string()
        } else if det.is_in_call {
            "状态：检测到腾讯会议通话中".to_string()
        } else {
            "状态：待机（MeetNote v2.3.0）".to_string()
        };
        append_item(menu, MF_STRING.0 | MF_GRAYED.0, 0, &status_label);
        append_item(menu, MF_SEPARATOR.0, 0, "");

        // 2. Primary recording controls
        if st.is_recording {
            append_item(
                menu,
                MF_STRING.0,
                ID_PAUSE_RESUME as usize,
                if st.is_paused { "继续录制" } else { "暂停录制" },
            );
            append_item(menu, MF_STRING.0, ID_STOP_REC as usize, "停止录制并生成纪要");

            if st.mode.as_deref() == Some("tencent_app") {
                append_item(menu, MF_SEPARATOR.0, 0, "");
                let cur_src = match st.video_source_mode.as_str() {
                    "meeting_window" => "meeting_window",
                    "display" => "display",
                    _ => "auto",
                };
                append_item(
                    menu,
                    MF_STRING.0
                        | if cur_src == "auto" {
                            MF_CHECKED.0
                        } else {
                            MF_UNCHECKED.0
                        },
                    ID_SRC_AUTO as usize,
                    "画面来源：自动追踪（会议室/自共享）",
                );
                append_item(
                    menu,
                    MF_STRING.0
                        | if cur_src == "meeting_window" {
                            MF_CHECKED.0
                        } else {
                            MF_UNCHECKED.0
                        },
                    ID_SRC_ROOM as usize,
                    "画面来源：仅会议室窗口（锁定）",
                );
                append_item(
                    menu,
                    MF_STRING.0
                        | if cur_src == "display" {
                            MF_CHECKED.0
                        } else {
                            MF_UNCHECKED.0
                        },
                    ID_SRC_DISPLAY as usize,
                    "画面来源：切录整个屏幕",
                );
            }
        } else {
            if bstate.waiting_rejoin.is_some() {
                append_item(
                    menu,
                    MF_STRING.0,
                    ID_FINALIZE_NOW as usize,
                    "立即生成纪要（结束续接等待）",
                );
            }
            append_item(
                menu,
                MF_STRING.0,
                ID_START_REC as usize,
                if bstate.waiting_rejoin.is_some() {
                    "续接录制上一场会议"
                } else {
                    "开始录制"
                },
            );
        }

        append_item(menu, MF_SEPARATOR.0, 0, "");

        // 3. Capture mode selector
        let is_tencent_mode = bstate.settings.capture_mode != "display";
        append_item(
            menu,
            MF_STRING.0 | if is_tencent_mode { MF_CHECKED.0 } else { MF_UNCHECKED.0 },
            ID_MODE_TENCENT as usize,
            "捕获模式：腾讯会议（推荐）",
        );
        append_item(
            menu,
            MF_STRING.0 | if !is_tencent_mode { MF_CHECKED.0 } else { MF_UNCHECKED.0 },
            ID_MODE_DISPLAY as usize,
            "捕获模式：整个屏幕",
        );
        if is_tencent_mode {
            let lock_room = bstate.settings.tencent_video_source_mode == "meeting_window";
            append_item(
                menu,
                MF_STRING.0 | if lock_room { MF_CHECKED.0 } else { MF_UNCHECKED.0 },
                ID_TOGGLE_LOCK_ROOM as usize,
                "默认仅录会议室（不自动切自共享）",
            );
        }

        // 4. 15s Mic Test
        let mic_flags = MF_STRING.0 | if st.is_recording { MF_GRAYED.0 } else { 0 };
        append_item(
            menu,
            mic_flags,
            ID_MIC_TEST as usize,
            if st.mic_test_active {
                "停止麦克风试音自检"
            } else {
                "15 秒麦克风试音自检"
            },
        );

        append_item(menu, MF_SEPARATOR.0, 0, "");

        // 5. Automation & Startup toggles
        append_item(
            menu,
            MF_STRING.0
                | if bstate.settings.auto_record_tencent {
                    MF_CHECKED.0
                } else {
                    MF_UNCHECKED.0
                },
            ID_TOGGLE_AUTO_REC as usize,
            "检测到腾讯会议自动开录",
        );
        append_item(
            menu,
            MF_STRING.0
                | if bstate.settings.auto_stop_on_leave {
                    MF_CHECKED.0
                } else {
                    MF_UNCHECKED.0
                },
            ID_TOGGLE_AUTO_STOP as usize,
            "离会 15 秒自动停止录制",
        );
        append_item(
            menu,
            MF_STRING.0 | if launch_login { MF_CHECKED.0 } else { MF_UNCHECKED.0 },
            ID_TOGGLE_AUTOSTART as usize,
            "开机自动启动",
        );

        append_item(menu, MF_SEPARATOR.0, 0, "");

        // 6. Dashboard / Folder / Quit
        append_item(menu, MF_STRING.0, ID_OPEN_DASHBOARD as usize, "打开 MeetNote 工作台");
        append_item(menu, MF_STRING.0, ID_OPEN_FOLDER as usize, "打开会议保存目录");
        append_item(menu, MF_SEPARATOR.0, 0, "");
        append_item(menu, MF_STRING.0, ID_QUIT as usize, "退出 MeetNote");

        let mut pt = POINT::default();
        unsafe {
            let _ = GetCursorPos(&mut pt);
            let _ = SetForegroundWindow(hwnd);
        }
        let cmd = unsafe {
            TrackPopupMenuEx(
                menu,
                (TPM_RIGHTBUTTON | TPM_BOTTOMALIGN | TPM_LEFTALIGN | TPM_RETURNCMD | TPM_NONOTIFY)
                    .0,
                pt.x,
                pt.y,
                hwnd,
                None,
            )
        };
        unsafe {
            let _ = DestroyMenu(menu);
        }

        if cmd.0 > 0 {
            dispatch_menu_command(cmd.0 as u32, ctx.clone(), handle.clone());
        }
    }

    fn dispatch_menu_command(cmd: u32, ctx: TrayContext, handle: TrayHandle) {
        match cmd {
            ID_OPEN_DASHBOARD => {
                crate::launcher::open_url_or_path(&ctx.backend.base_url());
            }
            ID_OPEN_FOLDER => {
                crate::launcher::open_folder_in_explorer(&ctx.paths.meetings_dir);
            }
            ID_START_REC => {
                let mode = ctx.backend.snapshot().settings.capture_mode;
                thread::spawn(move || {
                    ctx.engine.mic_tester.stop();
                    let res = ctx.backend.start_recording(&mode, false, false);
                    if !res.started {
                        if let Some(err) = res.error {
                            handle.show_balloon("MeetNote 启动录制失败".to_string(), err);
                        }
                    } else if res.continued {
                        handle.show_balloon(
                            "MeetNote 已续接录制".to_string(),
                            format!("已自动续接上一场会议（第 {} 段）。", res.part_count),
                        );
                    }
                    handle.request_refresh();
                });
            }
            ID_PAUSE_RESUME => {
                let is_paused = ctx.engine.current_status().is_paused;
                thread::spawn(move || {
                    let res = if is_paused {
                        ctx.backend
                            .resume_recording()
                            .or_else(|_| ctx.engine.resume().map(|_| ()))
                    } else {
                        ctx.backend
                            .pause_recording()
                            .or_else(|_| ctx.engine.pause().map(|_| ()))
                    };
                    if let Err(e) = res {
                        handle.show_balloon("MeetNote 操作失败".to_string(), e);
                    }
                    handle.request_refresh();
                });
            }
            ID_STOP_REC => {
                thread::spawn(move || {
                    let out = ctx.backend.stop_recording(false);
                    if !out.stopped && ctx.engine.is_recording() {
                        let _ = ctx.engine.stop();
                    } else if out.waiting_rejoin {
                        handle.show_balloon(
                            "MeetNote 等待重连续接".to_string(),
                            "已进入续接宽限期，可在托盘或工作台点击「立即生成纪要」。"
                                .to_string(),
                        );
                    }
                    handle.request_refresh();
                });
            }
            ID_FINALIZE_NOW => {
                if let Some(wr) = ctx.backend.snapshot().waiting_rejoin {
                    thread::spawn(move || {
                        if let Err(e) = ctx.backend.finalize_meeting_now(&wr.meeting_id) {
                            handle.show_balloon("立即生成纪要失败".to_string(), e);
                        } else {
                            handle.show_balloon(
                                "MeetNote 开始生成纪要".to_string(),
                                "已结束续接等待，正在加速转写与总结。".to_string(),
                            );
                        }
                        handle.request_refresh();
                    });
                }
            }
            ID_MODE_TENCENT => {
                let s = ctx.backend.snapshot().settings;
                thread::spawn(move || {
                    ctx.backend.sync_auto_settings(
                        s.auto_record_tencent,
                        s.auto_stop_on_leave,
                        "tencent_app",
                    );
                    handle.request_refresh();
                });
            }
            ID_MODE_DISPLAY => {
                let s = ctx.backend.snapshot().settings;
                thread::spawn(move || {
                    ctx.backend.sync_auto_settings(
                        s.auto_record_tencent,
                        s.auto_stop_on_leave,
                        "display",
                    );
                    handle.request_refresh();
                });
            }
            ID_SRC_AUTO | ID_SRC_ROOM | ID_SRC_DISPLAY => {
                let src = match cmd {
                    ID_SRC_ROOM => "meeting_window",
                    ID_SRC_DISPLAY => "display",
                    _ => "auto",
                };
                thread::spawn(move || {
                    if let Err(e) = ctx.engine.set_video_source(src, None) {
                        handle.show_balloon("切换画面来源失败".to_string(), e);
                    }
                    handle.request_refresh();
                });
            }
            ID_TOGGLE_LOCK_ROOM => {
                let cur = ctx.backend.snapshot().settings.tencent_video_source_mode;
                let next = if cur == "meeting_window" {
                    "auto"
                } else {
                    "meeting_window"
                };
                thread::spawn(move || {
                    ctx.backend.sync_tencent_video_source_mode(next);
                    handle.request_refresh();
                });
            }
            ID_MIC_TEST => {
                thread::spawn(move || {
                    if ctx.engine.mic_tester.is_active() {
                        ctx.engine.mic_tester.stop();
                        handle.show_balloon(
                            "麦克风试音已停止".to_string(),
                            "已释放麦克风设备。".to_string(),
                        );
                    } else {
                        let uid = ctx.backend.snapshot().settings.mic_device_uid;
                        let uid_opt = if uid.is_empty() { None } else { Some(uid) };
                        match ctx.engine.mic_tester.start(uid_opt, 15.0) {
                            Ok(dev_name) => {
                                handle.show_balloon(
                                    "正在 15 秒麦克风试音".to_string(),
                                    format!(
                                        "设备：{}。请在工作台「设置 → 录屏与音频」查看实时波形，15 秒后自动结束。",
                                        dev_name
                                    ),
                                );
                            }
                            Err(e) => {
                                handle.show_balloon("试音启动失败".to_string(), e);
                            }
                        }
                    }
                    handle.request_refresh();
                });
            }
            ID_TOGGLE_AUTO_REC => {
                let s = ctx.backend.snapshot().settings;
                thread::spawn(move || {
                    ctx.backend.sync_auto_settings(
                        !s.auto_record_tencent,
                        s.auto_stop_on_leave,
                        &s.capture_mode,
                    );
                    handle.request_refresh();
                });
            }
            ID_TOGGLE_AUTO_STOP => {
                let s = ctx.backend.snapshot().settings;
                thread::spawn(move || {
                    ctx.backend.sync_auto_settings(
                        s.auto_record_tencent,
                        !s.auto_stop_on_leave,
                        &s.capture_mode,
                    );
                    handle.request_refresh();
                });
            }
            ID_TOGGLE_AUTOSTART => {
                let next = !crate::launcher::is_launch_at_login_enabled();
                match crate::launcher::set_launch_at_login(next) {
                    Ok(()) => {
                        handle.show_balloon(
                            "开机自动启动".to_string(),
                            if next {
                                "已开启开机自动静默驻留托盘。".to_string()
                            } else {
                                "已关闭开机自动启动。".to_string()
                            },
                        );
                    }
                    Err(e) => {
                        handle.show_balloon("开机自启设置失败".to_string(), e);
                    }
                }
            }
            ID_QUIT => {
                // Exit tray message loop immediately without blocking wnd_proc;
                // main() runs perform_shutdown() right after run_tray_loop() returns.
                handle.request_quit();
            }
            _ => {}
        }
    }

    unsafe extern "system" fn wnd_proc(
        hwnd: HWND,
        msg: u32,
        wparam: WPARAM,
        lparam: LPARAM,
    ) -> LRESULT {
        let cell = TRAY_STATE.get();

        if let Some(lock) = cell {
            if let Ok(guard) = lock.lock() {
                if let Some(ref st) = *guard {
                    if st.taskbar_created_msg != 0 && msg == st.taskbar_created_msg {
                        let tip = "MeetNote · 待机（双击打开工作台）";
                        add_tray_icon(hwnd, st.icon, tip);
                        refresh_tooltip_from_state(hwnd, &st.ctx);
                        return LRESULT(0);
                    }
                }
            }
        }

        match msg {
            WM_TRAY_ICON => {
                let event = (lparam.0 & 0xffff) as u32;
                if event == WM_LBUTTONDBLCLK {
                    let _ = KillTimer(hwnd, TIMER_SINGLE_CLICK);
                    if let Some(lock) = cell {
                        if let Ok(guard) = lock.lock() {
                            if let Some(ref st) = *guard {
                                crate::launcher::open_url_or_path(&st.ctx.backend.base_url());
                            }
                        }
                    }
                } else if event == WM_LBUTTONUP {
                    // Wait brief double-click window before treating left-click as popup menu trigger
                    let _ = SetTimer(hwnd, TIMER_SINGLE_CLICK, 260, None);
                } else if event == WM_RBUTTONUP {
                    let _ = KillTimer(hwnd, TIMER_SINGLE_CLICK);
                    let pair = cell.and_then(|lock| {
                        lock.lock()
                            .ok()
                            .and_then(|g| g.as_ref().map(|s| (s.ctx.clone(), s.handle.clone())))
                    });
                    if let Some((ctx, handle)) = pair {
                        show_context_menu(hwnd, &ctx, &handle);
                    }
                }
                LRESULT(0)
            }
            WM_TIMER => {
                if wparam.0 == TIMER_SINGLE_CLICK {
                    let _ = KillTimer(hwnd, TIMER_SINGLE_CLICK);
                    let pair = cell.and_then(|lock| {
                        lock.lock()
                            .ok()
                            .and_then(|g| g.as_ref().map(|s| (s.ctx.clone(), s.handle.clone())))
                    });
                    if let Some((ctx, handle)) = pair {
                        show_context_menu(hwnd, &ctx, &handle);
                    }
                } else if wparam.0 == TIMER_STATUS_TICK {
                    let ctx_opt = cell.and_then(|lock| {
                        lock.lock()
                            .ok()
                            .and_then(|g| g.as_ref().map(|s| s.ctx.clone()))
                    });
                    if let Some(ctx) = ctx_opt {
                        if ctx.engine.is_recording() || ctx.engine.mic_tester.is_active() {
                            refresh_tooltip_from_state(hwnd, &ctx);
                        }
                    }
                }
                LRESULT(0)
            }
            WM_APP_REFRESH => {
                let ctx_opt = cell.and_then(|lock| {
                    lock.lock()
                        .ok()
                        .and_then(|g| g.as_ref().map(|s| s.ctx.clone()))
                });
                if let Some(ctx) = ctx_opt {
                    refresh_tooltip_from_state(hwnd, &ctx);
                }
                LRESULT(0)
            }
            WM_APP_BALLOON => {
                let items = cell.and_then(|lock| {
                    lock.lock().ok().and_then(|g| {
                        g.as_ref().map(|s| {
                            let mut q = s.handle.balloon_queue.lock().unwrap();
                            std::mem::take(&mut *q)
                        })
                    })
                });
                if let Some(list) = items {
                    if let Some((title, body)) = list.into_iter().last() {
                        display_balloon(hwnd, &title, &body);
                    }
                }
                LRESULT(0)
            }
            WM_APP_QUIT => {
                remove_tray_icon(hwnd);
                let _ = DestroyWindow(hwnd);
                LRESULT(0)
            }
            WM_DESTROY => {
                remove_tray_icon(hwnd);
                PostQuitMessage(0);
                LRESULT(0)
            }
            _ => DefWindowProcW(hwnd, msg, wparam, lparam),
        }
    }

    pub fn run_tray_loop(ctx: TrayContext, handle: TrayHandle) -> Result<(), String> {
        let hmodule = unsafe { GetModuleHandleW(None) }
            .map_err(|e| format!("GetModuleHandleW 失败：{:?}", e))?;
        let hinst = HINSTANCE(hmodule.0);
        let icon = load_app_icon(hinst);
        let class_name = w!("MeetNoteWinTrayClass");

        let wc = WNDCLASSEXW {
            cbSize: size_of::<WNDCLASSEXW>() as u32,
            lpfnWndProc: Some(wnd_proc),
            hInstance: hinst,
            hIcon: icon,
            lpszClassName: class_name,
            ..Default::default()
        };
        unsafe {
            RegisterClassExW(&wc);
        }

        let taskbar_msg = unsafe { RegisterWindowMessageW(w!("TaskbarCreated")) };

        let state_cell = TRAY_STATE.get_or_init(|| Mutex::new(None));
        *state_cell.lock().unwrap() = Some(GlobalTrayState {
            ctx: ctx.clone(),
            handle: handle.clone(),
            icon,
            taskbar_created_msg: taskbar_msg,
        });

        let hwnd = unsafe {
            CreateWindowExW(
                WINDOW_EX_STYLE(0),
                class_name,
                w!("MeetNote"),
                WINDOW_STYLE(0),
                0,
                0,
                0,
                0,
                None,
                None,
                hinst,
                None,
            )
        }
        .map_err(|e| format!("CreateWindowExW 失败：{:?}", e))?;

        *handle.hwnd_raw.lock().unwrap() = hwnd.0 as isize;
        add_tray_icon(hwnd, icon, "MeetNote · 待机（双击打开工作台）");
        unsafe {
            let _ = SetTimer(hwnd, TIMER_STATUS_TICK, 1000, None);
        }

        let mut msg = MSG::default();
        unsafe {
            while GetMessageW(&mut msg, None, 0, 0).as_bool() {
                let _ = TranslateMessage(&msg);
                DispatchMessageW(&msg);
            }
        }

        *handle.hwnd_raw.lock().unwrap() = 0;
        if let Some(lock) = TRAY_STATE.get() {
            *lock.lock().unwrap() = None;
        }
        if !icon.is_invalid() {
            unsafe {
                let _ = DestroyIcon(icon);
            }
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn tray_tooltip_reflects_every_state_cleanly() {
        assert_eq!(
            build_tray_tooltip(false, false, 0.0, false, false, false),
            "MeetNote · 待机（双击打开工作台）"
        );
        assert_eq!(
            build_tray_tooltip(true, false, 312.0, false, false, true),
            "MeetNote · 录制中 05:12"
        );
        assert_eq!(
            build_tray_tooltip(true, true, 3912.0, false, false, true),
            "MeetNote · 已暂停 1:05:12"
        );
        assert_eq!(
            build_tray_tooltip(false, false, 0.0, true, false, false),
            "MeetNote · 等待续接（点击操作）"
        );
        assert_eq!(
            build_tray_tooltip(false, false, 0.0, false, true, false),
            "MeetNote · 正在 15 秒试音自检"
        );
    }
}
