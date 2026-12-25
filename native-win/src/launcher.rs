use std::env;
use std::fs::{self, OpenOptions};
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::sync::{Arc, Mutex};
use std::thread;
use std::time::{Duration, Instant};

use crate::backend_client::BackendClient;

#[cfg(windows)]
const CREATE_NO_WINDOW: u32 = 0x0800_0000;

#[derive(Debug, Clone)]
pub struct AppPaths {
    pub install_dir: PathBuf,
    pub data_dir: PathBuf,
    pub meetings_dir: PathBuf,
    pub logs_dir: PathBuf,
    pub endpoint_path: PathBuf,
    pub ffmpeg_dir: PathBuf,
    pub ffmpeg_exe: PathBuf,
    pub python_exe: PathBuf,
    pub backend_port: u16,
}

impl AppPaths {
    pub fn resolve() -> Self {
        let exe_dir = env::current_exe()
            .ok()
            .and_then(|p| p.parent().map(Path::to_path_buf))
            .unwrap_or_else(|| env::current_dir().unwrap_or_else(|_| PathBuf::from(".")));

        // Install root: prefer MEETNOTE_WORKSPACE_DIR, else exe_dir (installed layout: $INSTDIR\MeetNote.exe),
        // else dev repo root ancestor containing backend/app.py.
        let install_dir = if let Some(env_ws) = env::var_os("MEETNOTE_WORKSPACE_DIR")
            .filter(|v| !v.is_empty())
            .map(PathBuf::from)
            .filter(|p| p.exists())
        {
            env_ws
        } else if exe_dir.join("backend").join("app.py").exists() {
            exe_dir.clone()
        } else {
            // Dev fallback: walk up from native-win/target/... to workspace root
            let mut cur = exe_dir.clone();
            let mut found = exe_dir.clone();
            for _ in 0..5 {
                if cur.join("backend").join("app.py").exists() {
                    found = cur;
                    break;
                }
                if !cur.pop() {
                    break;
                }
            }
            found
        };

        // User data directory: MEETNOTE_DATA_DIR or %LOCALAPPDATA%\MeetNote\data (strictly isolated from install dir)
        let data_dir = if let Some(d) = env::var_os("MEETNOTE_DATA_DIR")
            .filter(|v| !v.is_empty())
            .map(PathBuf::from)
        {
            d
        } else if let Some(local_app_data) = env::var_os("LOCALAPPDATA")
            .filter(|v| !v.is_empty())
            .map(PathBuf::from)
        {
            local_app_data.join("MeetNote").join("data")
        } else {
            install_dir.join("data")
        };

        let meetings_dir = data_dir.join("meetings");
        let logs_dir = data_dir.join("logs");
        let endpoint_path = env::var_os("MEETNOTE_CONTROL_ENDPOINT")
            .filter(|v| !v.is_empty())
            .map(PathBuf::from)
            .unwrap_or_else(|| data_dir.join("control.endpoint.json"));

        let ffmpeg_dir = if let Some(fd) = env::var_os("MEETNOTE_FFMPEG_DIR")
            .filter(|v| !v.is_empty())
            .map(PathBuf::from)
        {
            fd
        } else if install_dir.join("bin").join("ffmpeg.exe").exists() {
            install_dir.join("bin")
        } else if install_dir
            .join("windows")
            .join("vendor")
            .join("bin")
            .join("ffmpeg.exe")
            .exists()
        {
            install_dir.join("windows").join("vendor").join("bin")
        } else {
            install_dir.join("bin")
        };

        let ffmpeg_exe = if cfg!(windows) {
            let cand = ffmpeg_dir.join("ffmpeg.exe");
            if cand.exists() {
                cand
            } else {
                PathBuf::from("ffmpeg.exe")
            }
        } else {
            PathBuf::from("ffmpeg")
        };

        let python_exe = if install_dir
            .join("runtime")
            .join("python")
            .join("python.exe")
            .exists()
        {
            install_dir.join("runtime").join("python").join("python.exe")
        } else if install_dir
            .join("windows")
            .join("vendor")
            .join("python")
            .join("python.exe")
            .exists()
        {
            install_dir
                .join("windows")
                .join("vendor")
                .join("python")
                .join("python.exe")
        } else {
            PathBuf::from("python.exe")
        };

        let backend_port = env::var("MEETNOTE_BACKEND_PORT")
            .ok()
            .and_then(|s| s.parse::<u16>().ok())
            .unwrap_or(18965);

        Self {
            install_dir,
            data_dir,
            meetings_dir,
            logs_dir,
            endpoint_path,
            ffmpeg_dir,
            ffmpeg_exe,
            python_exe,
            backend_port,
        }
    }
}

pub struct BackendLauncher {
    paths: AppPaths,
    backend_client: Arc<BackendClient>,
    child: Mutex<Option<Child>>,
    last_heal: Mutex<Option<Instant>>,
    #[cfg(windows)]
    job_handle: Mutex<Option<win32_job::JobObjectGuard>>,
}

impl BackendLauncher {
    pub fn new(paths: AppPaths, backend_client: Arc<BackendClient>) -> Self {
        Self {
            paths,
            backend_client,
            child: Mutex::new(None),
            last_heal: Mutex::new(None),
            #[cfg(windows)]
            job_handle: Mutex::new(win32_job::create_kill_on_close_job()),
        }
    }

    /// Checks whether the local backend is alive; if not, launches embedded uvicorn silently
    /// with `CREATE_NO_WINDOW` and waits up to 10s for readiness.
    pub fn ensure_backend_running(&self) -> bool {
        if self.backend_client.is_healthy() {
            return true;
        }

        let _ = fs::create_dir_all(&self.paths.data_dir);
        let _ = fs::create_dir_all(&self.paths.meetings_dir);
        let _ = fs::create_dir_all(&self.paths.logs_dir);

        let app_py = self.paths.install_dir.join("backend").join("app.py");
        if !app_py.exists() {
            return false;
        }

        // Clean up any previously exited child handle
        {
            let mut slot = self.child.lock().unwrap();
            if let Some(ref mut ch) = *slot {
                if ch.try_wait().ok().flatten().is_none() {
                    // Already booting, wait briefly
                    drop(slot);
                    return self.wait_until_healthy(Duration::from_secs(8));
                }
                *slot = None;
            }
        }

        let log_path = self.paths.logs_dir.join("backend.log");
        rotate_log_if_needed(&log_path);
        let log_file_out = OpenOptions::new()
            .create(true)
            .append(true)
            .open(&log_path)
            .ok();
        let log_file_err = log_file_out.as_ref().and_then(|f| f.try_clone().ok());

        let mut cmd = Command::new(&self.paths.python_exe);
        cmd.args([
            "-m",
            "uvicorn",
            "backend.app:app",
            "--host",
            "127.0.0.1",
            "--port",
            &self.paths.backend_port.to_string(),
        ])
        .current_dir(&self.paths.install_dir)
        .env("MEETNOTE_DATA_DIR", &self.paths.data_dir)
        .env("MEETNOTE_FFMPEG_DIR", &self.paths.ffmpeg_dir)
        .env("MEETNOTE_CONTROL_ENDPOINT", &self.paths.endpoint_path)
        .env("MEETNOTE_WORKSPACE_DIR", &self.paths.install_dir)
        .env("MEETNOTE_BACKEND_PORT", self.paths.backend_port.to_string())
        .env("PYTHONUTF8", "1")
        .env("PYTHONIOENCODING", "utf-8")
        .stdin(Stdio::null());

        if let Some(f) = log_file_out {
            cmd.stdout(Stdio::from(f));
        } else {
            cmd.stdout(Stdio::null());
        }
        if let Some(f) = log_file_err {
            cmd.stderr(Stdio::from(f));
        } else {
            cmd.stderr(Stdio::null());
        }

        #[cfg(windows)]
        {
            use std::os::windows::process::CommandExt;
            cmd.creation_flags(CREATE_NO_WINDOW);
        }

        let child = match cmd.spawn() {
            Ok(c) => c,
            Err(_) => return false,
        };

        #[cfg(windows)]
        {
            if let Some(ref job) = *self.job_handle.lock().unwrap() {
                win32_job::assign_child_to_job(job, &child);
            }
        }

        let pid_file = self.paths.data_dir.join("backend.pid");
        let _ = fs::write(&pid_file, format!("{}\n", child.id()));
        *self.child.lock().unwrap() = Some(child);

        self.wait_until_healthy(Duration::from_secs(12))
    }

    pub fn self_heal_with_cooldown(&self) {
        {
            let mut last = self.last_heal.lock().unwrap();
            if let Some(t) = *last {
                if t.elapsed() < Duration::from_secs(30) {
                    return;
                }
            }
            *last = Some(Instant::now());
        }
        let _ = self.ensure_backend_running();
    }

    fn wait_until_healthy(&self, timeout: Duration) -> bool {
        let deadline = Instant::now() + timeout;
        while Instant::now() < deadline {
            if self.backend_client.is_healthy() {
                return true;
            }
            thread::sleep(Duration::from_millis(250));
        }
        false
    }

    pub fn stop_backend(&self) {
        // Politely request shutdown first so FastAPI cleans SQLite WAL and ffmpeg children cleanly
        self.backend_client.notify_backend_shutdown();

        let mut slot = self.child.lock().unwrap();
        if let Some(mut ch) = slot.take() {
            let deadline = Instant::now() + Duration::from_secs(3);
            loop {
                match ch.try_wait() {
                    Ok(Some(_)) => break,
                    Ok(None) => {
                        if Instant::now() >= deadline {
                            let _ = ch.kill();
                            let _ = ch.wait();
                            break;
                        }
                        thread::sleep(Duration::from_millis(50));
                    }
                    Err(_) => break,
                }
            }
        }
        let _ = fs::remove_file(self.paths.data_dir.join("backend.pid"));
    }
}

impl Drop for BackendLauncher {
    fn drop(&mut self) {
        self.stop_backend();
    }
}

fn rotate_log_if_needed(log_path: &Path) {
    let Ok(meta) = fs::metadata(log_path) else {
        return;
    };
    if meta.len() <= 5_242_880 {
        return;
    }
    let log1 = PathBuf::from(format!("{}.1", log_path.display()));
    let log2 = PathBuf::from(format!("{}.2", log_path.display()));
    let _ = fs::remove_file(&log2);
    if log1.exists() {
        let _ = fs::rename(&log1, &log2);
    }
    let _ = fs::rename(log_path, &log1);
}

#[cfg(windows)]
mod win32_job {
    use std::mem::size_of;
    use std::os::windows::io::AsRawHandle;
    use std::process::Child;

    use windows::Win32::Foundation::{CloseHandle, HANDLE};
    use windows::Win32::System::JobObjects::{
        AssignProcessToJobObject, CreateJobObjectW, JobObjectExtendedLimitInformation,
        SetInformationJobObject, JOBOBJECT_EXTENDED_LIMIT_INFORMATION,
        JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE,
    };

    pub struct JobObjectGuard(HANDLE);
    // Win32 job handles are process-wide kernel handles safe to send across threads.
    unsafe impl Send for JobObjectGuard {}

    impl Drop for JobObjectGuard {
        fn drop(&mut self) {
            if !self.0.is_invalid() {
                unsafe {
                    let _ = CloseHandle(self.0);
                }
            }
        }
    }

    pub fn create_kill_on_close_job() -> Option<JobObjectGuard> {
        let job = unsafe { CreateJobObjectW(None, None).ok()? };
        let mut info = JOBOBJECT_EXTENDED_LIMIT_INFORMATION::default();
        info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE;
        let res = unsafe {
            SetInformationJobObject(
                job,
                JobObjectExtendedLimitInformation,
                &info as *const _ as *const _,
                size_of::<JOBOBJECT_EXTENDED_LIMIT_INFORMATION>() as u32,
            )
        };
        if res.is_ok() {
            Some(JobObjectGuard(job))
        } else {
            unsafe {
                let _ = CloseHandle(job);
            }
            None
        }
    }

    pub fn assign_child_to_job(job: &JobObjectGuard, child: &Child) {
        let raw = child.as_raw_handle();
        let hproc = HANDLE(raw as *mut _);
        unsafe {
            let _ = AssignProcessToJobObject(job.0, hproc);
        }
    }
}

#[cfg(windows)]
pub fn open_url_or_path(target: &str) {
    use windows::core::{w, PCWSTR};
    use windows::Win32::UI::Shell::ShellExecuteW;
    use windows::Win32::UI::WindowsAndMessaging::SW_SHOWNORMAL;

    let wide: Vec<u16> = target.encode_utf16().chain(std::iter::once(0)).collect();
    unsafe {
        ShellExecuteW(
            None,
            w!("open"),
            PCWSTR(wide.as_ptr()),
            None,
            None,
            SW_SHOWNORMAL,
        );
    }
}

#[cfg(not(windows))]
pub fn open_url_or_path(_target: &str) {}

#[cfg(windows)]
pub fn open_folder_in_explorer(dir: &Path) {
    let _ = fs::create_dir_all(dir);
    let s = dir.to_string_lossy();
    open_url_or_path(&s);
}

#[cfg(not(windows))]
#[allow(dead_code)]
pub fn open_folder_in_explorer(_dir: &Path) {}

// ---------------- Launch at Login (HKCU Run Registry Key, No Admin Required) ----------------

#[cfg(windows)]
pub fn is_launch_at_login_enabled() -> bool {
    use windows::core::w;
    use windows::Win32::System::Registry::{
        RegCloseKey, RegOpenKeyExW, RegQueryValueExW, HKEY, HKEY_CURRENT_USER, KEY_READ,
    };

    let mut hkey = HKEY::default();
    let status = unsafe {
        RegOpenKeyExW(
            HKEY_CURRENT_USER,
            w!("Software\\Microsoft\\Windows\\CurrentVersion\\Run"),
            0,
            KEY_READ,
            &mut hkey,
        )
    };
    if status.is_err() {
        return false;
    }
    let mut size: u32 = 0;
    let exists = unsafe {
        RegQueryValueExW(hkey, w!("MeetNote"), None, None, None, Some(&mut size)).is_ok()
    };
    unsafe {
        let _ = RegCloseKey(hkey);
    }
    exists && size > 0
}

#[cfg(not(windows))]
#[allow(dead_code)]
pub fn is_launch_at_login_enabled() -> bool {
    false
}

#[cfg(windows)]
pub fn set_launch_at_login(enable: bool) -> Result<(), String> {
    use windows::core::w;
    use windows::Win32::System::Registry::{
        RegCloseKey, RegCreateKeyExW, RegDeleteValueW, RegSetValueExW, HKEY, HKEY_CURRENT_USER,
        KEY_WRITE, REG_OPTION_NON_VOLATILE, REG_SZ,
    };

    let mut hkey = HKEY::default();
    let status = unsafe {
        RegCreateKeyExW(
            HKEY_CURRENT_USER,
            w!("Software\\Microsoft\\Windows\\CurrentVersion\\Run"),
            0,
            None,
            REG_OPTION_NON_VOLATILE,
            KEY_WRITE,
            None,
            &mut hkey,
            None,
        )
    };
    if status.is_err() {
        return Err(format!("无法打开开机自启注册表项：{:?}", status));
    }

    let res = if enable {
        let exe = env::current_exe().map_err(|e| format!("无法获取程序路径：{}", e))?;
        let val = format!("\"{}\" --autostart", exe.display());
        let wide: Vec<u16> = val.encode_utf16().chain(std::iter::once(0)).collect();
        let bytes = unsafe {
            std::slice::from_raw_parts(wide.as_ptr() as *const u8, wide.len() * 2)
        };
        unsafe { RegSetValueExW(hkey, w!("MeetNote"), 0, REG_SZ, Some(bytes)) }
            .ok()
            .map_err(|e| format!("写入开机自启注册表失败：{:?}", e))
    } else {
        let _ = unsafe { RegDeleteValueW(hkey, w!("MeetNote")) };
        Ok(())
    };

    unsafe {
        let _ = RegCloseKey(hkey);
    }
    res
}

#[cfg(not(windows))]
#[allow(dead_code)]
pub fn set_launch_at_login(_enable: bool) -> Result<(), String> {
    Ok(())
}
