use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use std::thread::{self, JoinHandle};
use std::time::{Duration, Instant};

#[derive(Debug, Clone, PartialEq, Eq, Default)]
pub struct TencentMeetingState {
    pub is_running: bool,
    pub is_in_call: bool,
    pub bundle_id: Option<String>,
    pub pids: Vec<u32>,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum DetectorEvent {
    CallStarted,
    CallEnded,
}

/// Pure, deterministic debounce state machine for Tencent Meeting auto-record (3s) & auto-stop (15s).
#[derive(Debug, Clone)]
pub struct CallDebounceMachine {
    pub is_in_call: bool,
    raw_active: bool,
    join_delay_sec: f64,
    leave_delay_sec: f64,
    pending_join_at: Option<f64>,
    pending_leave_at: Option<f64>,
}

impl CallDebounceMachine {
    pub fn new(join_delay_sec: f64, leave_delay_sec: f64) -> Self {
        Self {
            is_in_call: false,
            raw_active: false,
            join_delay_sec: join_delay_sec.clamp(1.0, 60.0),
            leave_delay_sec: leave_delay_sec.clamp(3.0, 300.0),
            pending_join_at: None,
            pending_leave_at: None,
        }
    }

    pub fn update_delays(&mut self, join_delay_sec: f64, leave_delay_sec: f64) {
        self.join_delay_sec = join_delay_sec.clamp(1.0, 60.0);
        self.leave_delay_sec = leave_delay_sec.clamp(3.0, 300.0);
    }

    /// Feeds the latest raw audio-session observation at monotonic timestamp `now_sec`.
    /// Returns `Some(DetectorEvent)` when a debounced CallStarted or CallEnded transition fires.
    pub fn observe(
        &mut self,
        now_sec: f64,
        raw_active: bool,
        app_terminated: bool,
    ) -> Option<DetectorEvent> {
        if raw_active != self.raw_active || app_terminated {
            self.raw_active = raw_active;
            if raw_active {
                self.pending_leave_at = None;
                if !self.is_in_call && self.pending_join_at.is_none() {
                    self.pending_join_at = Some(now_sec + self.join_delay_sec);
                }
            } else {
                self.pending_join_at = None;
                if self.is_in_call {
                    let delay = if app_terminated {
                        1.5
                    } else {
                        self.leave_delay_sec
                    };
                    let deadline = now_sec + delay;
                    self.pending_leave_at = Some(match self.pending_leave_at {
                        Some(existing) if app_terminated => existing.min(deadline),
                        Some(existing) => existing,
                        None => deadline,
                    });
                }
            }
        }

        if let Some(deadline) = self.pending_join_at {
            if self.raw_active && now_sec >= deadline {
                self.pending_join_at = None;
                if !self.is_in_call {
                    self.is_in_call = true;
                    return Some(DetectorEvent::CallStarted);
                }
            }
        }

        if let Some(deadline) = self.pending_leave_at {
            if !self.raw_active && now_sec >= deadline {
                self.pending_leave_at = None;
                if self.is_in_call {
                    self.is_in_call = false;
                    return Some(DetectorEvent::CallEnded);
                }
            }
        }

        None
    }
}

pub type StateChangedCb = Arc<dyn Fn(TencentMeetingState) + Send + Sync>;
pub type SimpleCb = Arc<dyn Fn() + Send + Sync>;

struct DetectorCallbacks {
    on_state_changed: Option<StateChangedCb>,
    on_call_started: Option<SimpleCb>,
    on_call_ended: Option<SimpleCb>,
}

pub struct MeetingDetector {
    state: Arc<Mutex<TencentMeetingState>>,
    machine: Arc<Mutex<CallDebounceMachine>>,
    callbacks: Arc<Mutex<DetectorCallbacks>>,
    stop_flag: Arc<AtomicBool>,
    worker: Mutex<Option<JoinHandle<()>>>,
}

impl MeetingDetector {
    pub fn new() -> Self {
        Self {
            state: Arc::new(Mutex::new(TencentMeetingState::default())),
            machine: Arc::new(Mutex::new(CallDebounceMachine::new(3.0, 15.0))),
            callbacks: Arc::new(Mutex::new(DetectorCallbacks {
                on_state_changed: None,
                on_call_started: None,
                on_call_ended: None,
            })),
            stop_flag: Arc::new(AtomicBool::new(false)),
            worker: Mutex::new(None),
        }
    }

    pub fn current_state(&self) -> TencentMeetingState {
        self.state.lock().unwrap().clone()
    }

    pub fn update_delays(&self, join_delay_sec: f64, leave_delay_sec: f64) {
        self.machine
            .lock()
            .unwrap()
            .update_delays(join_delay_sec, leave_delay_sec);
    }

    pub fn set_callbacks(
        &self,
        on_state_changed: Option<StateChangedCb>,
        on_call_started: Option<SimpleCb>,
        on_call_ended: Option<SimpleCb>,
    ) {
        let mut cbs = self.callbacks.lock().unwrap();
        cbs.on_state_changed = on_state_changed;
        cbs.on_call_started = on_call_started;
        cbs.on_call_ended = on_call_ended;
    }

    pub fn start(&self) {
        let mut slot = self.worker.lock().unwrap();
        if slot.is_some() {
            return;
        }
        self.stop_flag.store(false, Ordering::SeqCst);

        let state = Arc::clone(&self.state);
        let machine = Arc::clone(&self.machine);
        let callbacks = Arc::clone(&self.callbacks);
        let stop_flag = Arc::clone(&self.stop_flag);

        let handle = thread::Builder::new()
            .name("meetnote-detector".to_string())
            .spawn(move || {
                detector_loop(state, machine, callbacks, stop_flag);
            })
            .ok();
        *slot = handle;
    }

    pub fn stop(&self) {
        self.stop_flag.store(true, Ordering::SeqCst);
        if let Some(h) = self.worker.lock().unwrap().take() {
            let _ = h.join();
        }
    }
}

impl Drop for MeetingDetector {
    fn drop(&mut self) {
        self.stop();
    }
}

fn detector_loop(
    state: Arc<Mutex<TencentMeetingState>>,
    machine: Arc<Mutex<CallDebounceMachine>>,
    callbacks: Arc<Mutex<DetectorCallbacks>>,
    stop_flag: Arc<AtomicBool>,
) {
    #[cfg(windows)]
    let _com = win32_detector::ComGuard::init_mta();

    let started = Instant::now();
    let mut prev_running = false;

    while !stop_flag.load(Ordering::Relaxed) {
        let (pids, bundle_id) = probe_tencent_processes();
        let is_running = !pids.is_empty();
        let app_terminated = prev_running && !is_running;
        prev_running = is_running;

        let raw_audio_active = if is_running {
            probe_tencent_audio_session_active(&pids)
        } else {
            false
        };

        let now_sec = started.elapsed().as_secs_f64();
        let (event, in_call) = {
            let mut m = machine.lock().unwrap();
            let ev = m.observe(now_sec, raw_audio_active, app_terminated);
            (ev, m.is_in_call)
        };

        let changed_snap = {
            let mut st = state.lock().unwrap();
            let changed =
                st.is_running != is_running || st.is_in_call != in_call || st.bundle_id != bundle_id;
            st.is_running = is_running;
            st.is_in_call = in_call;
            st.bundle_id = bundle_id;
            st.pids = pids;
            if changed {
                Some(st.clone())
            } else {
                None
            }
        };

        if let Some(snap) = changed_snap {
            let cb = callbacks.lock().unwrap().on_state_changed.clone();
            if let Some(f) = cb {
                f(snap);
            }
        }

        if let Some(ev) = event {
            match ev {
                DetectorEvent::CallStarted => {
                    let cb = callbacks.lock().unwrap().on_call_started.clone();
                    if let Some(f) = cb {
                        f();
                    }
                }
                DetectorEvent::CallEnded => {
                    let cb = callbacks.lock().unwrap().on_call_ended.clone();
                    if let Some(f) = cb {
                        f();
                    }
                }
            }
        }

        // Sleep 1.2s in responsive 200ms slices so shutdown is instant.
        for _ in 0..6 {
            if stop_flag.load(Ordering::Relaxed) {
                return;
            }
            thread::sleep(Duration::from_millis(200));
        }
    }
}

#[cfg(windows)]
mod win32_detector {
    use std::collections::HashSet;
    use std::mem::size_of;

    use windows::core::Interface;
    use windows::Win32::Foundation::{CloseHandle, HANDLE, RPC_E_CHANGED_MODE, S_FALSE, S_OK};
    use windows::Win32::Media::Audio::{
        eCapture, eConsole, eRender, AudioSessionStateActive, IAudioSessionControl2,
        IAudioSessionManager2, IMMDeviceEnumerator, MMDeviceEnumerator,
    };
    use windows::Win32::System::Com::{
        CoCreateInstance, CoInitializeEx, CoUninitialize, CLSCTX_ALL, COINIT_MULTITHREADED,
    };
    use windows::Win32::System::Diagnostics::ToolHelp::{
        CreateToolhelp32Snapshot, Process32FirstW, Process32NextW, PROCESSENTRY32W,
        TH32CS_SNAPPROCESS,
    };

    use crate::window_finder::matches_tencent_process;

    pub struct ComGuard {
        should_uninit: bool,
    }

    impl ComGuard {
        pub fn init_mta() -> Self {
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
    impl Drop for HandleGuard {
        fn drop(&mut self) {
            if !self.0.is_invalid() {
                unsafe {
                    let _ = CloseHandle(self.0);
                }
            }
        }
    }

    pub fn probe_tencent_processes() -> (Vec<u32>, Option<String>) {
        let Ok(snap) = (unsafe { CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0) }) else {
            return (Vec::new(), None);
        };
        let _guard = HandleGuard(snap);

        let mut entry = PROCESSENTRY32W {
            dwSize: size_of::<PROCESSENTRY32W>() as u32,
            ..Default::default()
        };

        let mut pids = Vec::new();
        let mut primary_bundle: Option<String> = None;

        if unsafe { Process32FirstW(snap, &mut entry) }.is_ok() {
            loop {
                let end = entry
                    .szExeFile
                    .iter()
                    .position(|&c| c == 0)
                    .unwrap_or(entry.szExeFile.len());
                let exe = String::from_utf16_lossy(&entry.szExeFile[..end]);
                if matches_tencent_process(Some(&exe), None) {
                    pids.push(entry.th32ProcessID);
                    if primary_bundle.is_none() || exe.eq_ignore_ascii_case("wemeetapp.exe") {
                        primary_bundle = Some(exe);
                    }
                }
                if unsafe { Process32NextW(snap, &mut entry) }.is_err() {
                    break;
                }
            }
        }

        (pids, primary_bundle)
    }

    fn endpoint_has_active_session_for_pids(
        enumerator: &IMMDeviceEnumerator,
        flow: windows::Win32::Media::Audio::EDataFlow,
        pid_set: &HashSet<u32>,
    ) -> bool {
        let Ok(device) = (unsafe { enumerator.GetDefaultAudioEndpoint(flow, eConsole) }) else {
            return false;
        };
        let Ok(mgr) = (unsafe { device.Activate::<IAudioSessionManager2>(CLSCTX_ALL, None) }) else {
            return false;
        };
        let Ok(session_enum) = (unsafe { mgr.GetSessionEnumerator() }) else {
            return false;
        };
        let Ok(count) = (unsafe { session_enum.GetCount() }) else {
            return false;
        };
        for i in 0..count {
            let Ok(ctrl) = (unsafe { session_enum.GetSession(i) }) else {
                continue;
            };
            let Ok(state) = (unsafe { ctrl.GetState() }) else {
                continue;
            };
            if state != AudioSessionStateActive {
                continue;
            }
            if let Ok(ctrl2) = ctrl.cast::<IAudioSessionControl2>() {
                if let Ok(pid) = unsafe { ctrl2.GetProcessId() } {
                    if pid_set.contains(&pid) {
                        return true;
                    }
                }
            }
        }
        false
    }

    pub fn probe_tencent_audio_session_active(pids: &[u32]) -> bool {
        if pids.is_empty() {
            return false;
        }
        let pid_set: HashSet<u32> = pids.iter().copied().collect();
        let Ok(enumerator): windows::core::Result<IMMDeviceEnumerator> =
            (unsafe { CoCreateInstance(&MMDeviceEnumerator, None, CLSCTX_ALL) })
        else {
            return false;
        };

        endpoint_has_active_session_for_pids(&enumerator, eRender, &pid_set)
            || endpoint_has_active_session_for_pids(&enumerator, eCapture, &pid_set)
    }
}

#[cfg(windows)]
pub fn probe_tencent_processes() -> (Vec<u32>, Option<String>) {
    win32_detector::probe_tencent_processes()
}

#[cfg(not(windows))]
pub fn probe_tencent_processes() -> (Vec<u32>, Option<String>) {
    (Vec::new(), None)
}

#[cfg(windows)]
pub fn probe_tencent_audio_session_active(pids: &[u32]) -> bool {
    win32_detector::probe_tencent_audio_session_active(pids)
}

#[cfg(not(windows))]
pub fn probe_tencent_audio_session_active(_pids: &[u32]) -> bool {
    false
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn debounce_machine_respects_join_and_leave_delays() {
        let mut m = CallDebounceMachine::new(3.0, 15.0);

        // Brief 2s audio blip should NOT trigger CallStarted
        assert_eq!(m.observe(0.0, true, false), None);
        assert_eq!(m.observe(2.0, true, false), None);
        assert_eq!(m.observe(2.5, false, false), None);
        assert!(!m.is_in_call);

        // Sustained >= 3s triggers CallStarted
        assert_eq!(m.observe(10.0, true, false), None);
        assert_eq!(m.observe(12.9, true, false), None);
        assert_eq!(m.observe(13.0, true, false), Some(DetectorEvent::CallStarted));
        assert!(m.is_in_call);

        // Brief 5s dropout should NOT trigger CallEnded
        assert_eq!(m.observe(20.0, false, false), None);
        assert_eq!(m.observe(25.0, false, false), None);
        assert_eq!(m.observe(26.0, true, false), None);
        assert!(m.is_in_call);

        // Sustained >= 15s inactivity triggers CallEnded
        assert_eq!(m.observe(30.0, false, false), None);
        assert_eq!(m.observe(44.9, false, false), None);
        assert_eq!(m.observe(45.0, false, false), Some(DetectorEvent::CallEnded));
        assert!(!m.is_in_call);
    }

    #[test]
    fn debounce_machine_fast_leaves_on_app_termination() {
        let mut m = CallDebounceMachine::new(3.0, 15.0);
        assert_eq!(m.observe(0.0, true, false), None);
        assert_eq!(m.observe(3.1, true, false), Some(DetectorEvent::CallStarted));
        assert!(m.is_in_call);

        assert_eq!(m.observe(10.0, false, true), None);
        assert_eq!(m.observe(11.6, false, true), Some(DetectorEvent::CallEnded));
        assert!(!m.is_in_call);
    }
}
