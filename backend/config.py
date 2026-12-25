from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Literal, Optional
from urllib.parse import urlparse, urlunparse

from pydantic import BaseModel, Field

APP_VERSION = "1.0.0"
ROOT_DIR = Path(__file__).resolve().parent.parent


def _resolve_data_dir() -> Path:
    raw = os.getenv("MEETNOTE_DATA_DIR", "").strip()
    if raw:
        return Path(raw).expanduser().resolve()
    return ROOT_DIR / "data"


DATA_DIR = _resolve_data_dir()
MEETINGS_DIR = DATA_DIR / "meetings"
LOGS_DIR = DATA_DIR / "logs"
BACKEND_LOG_PATH = LOGS_DIR / "backend.log"
CONFIG_PATH = DATA_DIR / "config.json"
DB_PATH = DATA_DIR / "meetnote.db"
NATIVE_DIST_DIR = ROOT_DIR / "native" / "dist"
# The packaged backend lives in <bundle>.app/Contents/Resources.
if ROOT_DIR.name == "Resources" and ROOT_DIR.parent.name == "Contents" and ROOT_DIR.parent.parent.suffix == ".app":
    MEET_NOTE_BAR_APP = ROOT_DIR.parent.parent
else:
    MEET_NOTE_BAR_APP = NATIVE_DIST_DIR / "MeetNote.app"

BACKEND_HOST = "127.0.0.1"
BACKEND_PORT = int(os.getenv("MEETNOTE_BACKEND_PORT", "18965"))
CONTROL_SOCK_PATH = Path(
    os.getenv("MEETNOTE_CONTROL_SOCK", str(DATA_DIR / "control.sock"))
)
CONTROL_ENDPOINT_ENV = "MEETNOTE_CONTROL_ENDPOINT"
CONTROL_TOKEN_ENV = "MEETNOTE_CONTROL_TOKEN"
CONTROL_ENDPOINT_PATH = DATA_DIR / "control.endpoint.json"


def get_platform_name() -> Literal["windows", "darwin", "linux"]:
    if sys.platform == "win32":
        return "windows"
    if sys.platform == "darwin":
        return "darwin"
    return "linux"


def subprocess_no_window_kwargs() -> dict[str, Any]:
    """Return extra kwargs for subprocess / asyncio.create_subprocess_exec to prevent Windows console flashes."""
    if sys.platform == "win32":
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        return {"creationflags": flags}
    return {}


def atomic_replace_file(src: Path, dst: Path) -> None:
    """Replace dst with src atomically, retrying briefly on transient Windows AV/index locks."""
    if sys.platform != "win32":
        src.replace(dst)
        return
    last_exc: Optional[BaseException] = None
    for delay in (0.0, 0.02, 0.05, 0.1):
        if delay > 0:
            time.sleep(delay)
        try:
            src.replace(dst)
            return
        except PermissionError as exc:
            last_exc = exc
    if last_exc is not None:
        raise last_exc


def find_ffmpeg_tool(name: str) -> str:
    """
    Resolve ffmpeg / ffprobe path:
    1. MEETNOTE_FFMPEG_DIR env var (<dir>/<name>.exe or <dir>/<name>)
    2. Bundled sibling directory (<ROOT_DIR>/bin/<name> or <ROOT_DIR>/bin/<name>.exe) on all platforms
    3. System PATH via shutil.which
    4. Bare tool name fallback
    """
    names = (f"{name}.exe", name) if sys.platform == "win32" else (name, f"{name}.exe")

    ffmpeg_dir = os.getenv("MEETNOTE_FFMPEG_DIR", "").strip()
    if ffmpeg_dir:
        base = Path(ffmpeg_dir).expanduser()
        for candidate_name in names:
            cand = base / candidate_name
            if cand.is_file():
                return str(cand)

    bundled_dir = ROOT_DIR / "bin"
    for candidate_name in names:
        bundled = bundled_dir / candidate_name
        if bundled.is_file():
            return str(bundled)

    found = shutil.which(name)
    if found:
        return found
    if sys.platform == "win32":
        found_exe = shutil.which(f"{name}.exe")
        if found_exe:
            return found_exe
    return name


def get_ffmpeg_bin() -> str:
    return find_ffmpeg_tool("ffmpeg")


def get_ffprobe_bin() -> str:
    return find_ffmpeg_tool("ffprobe")


LOCAL_ASR_HOSTS = {"127.0.0.1", "localhost", "::1"}
DEFAULT_OPENAI_ASR_BASE_URL = "https://api.openai.com/v1"


def is_local_asr_url(base_url: str) -> bool:
    """Return True if base_url points to a local loopback ASR server (127.0.0.1 / localhost / ::1)."""
    raw = (base_url or "").strip()
    if not raw:
        return False
    try:
        parsed = urlparse(raw)
        if parsed.scheme.lower() not in ("http", "https"):
            return False
        host = (parsed.hostname or "").strip().lower().strip("[]")
        return host in LOCAL_ASR_HOSTS
    except Exception:
        return False


def validate_and_normalize_http_url(raw: str, label: str = "接口地址") -> str:
    """Validate that raw is a well-formed http(s) URL and return normalized string without trailing slash."""
    s = (raw or "").strip()
    if not s:
        raise ValueError(f"{label}不能为空")
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in s):
        raise ValueError(f"{label}包含非法空白或控制字符")
    try:
        parsed = urlparse(s)
        _ = parsed.port  # validates numeric port in 0..65535
    except ValueError:
        raise ValueError(f"{label}格式无效（端口或主机名非法）")

    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https"):
        raise ValueError(f"{label}必须以 http:// 或 https:// 开头")

    host = (parsed.hostname or "").strip()
    if not host or "\\" in parsed.netloc or "@" in parsed.netloc:
        raise ValueError(f"{label}缺少有效主机名或包含非法字符")

    if scheme == "http" and host.lower() not in LOCAL_ASR_HOSTS:
        raise ValueError(f"{label}请使用 HTTPS，仅本机接口支持 HTTP")
    if parsed.query or parsed.fragment or parsed.params:
        raise ValueError(f"{label}请填写基础路径，不要包含查询参数或片段")
    clean_path = parsed.path.rstrip("/")
    return urlunparse((scheme, parsed.netloc, clean_path, "", parsed.query, ""))


def validate_and_normalize_openai_asr_base_url(raw: str) -> str:
    """
    Validate and normalize OpenAI-compatible ASR base URL:
    - Accepts base URL (e.g. https://api.siliconflow.cn/v1) or full /audio/transcriptions URL.
    - Strips trailing slash and trailing /audio/transcriptions (when no query string) for clean storage.
    """
    norm = validate_and_normalize_http_url(raw, label="OpenAI 兼容 ASR 接口地址")
    parsed = urlparse(norm)
    clean_path = parsed.path.rstrip("/")
    if not parsed.query and clean_path.lower().endswith("/audio/transcriptions"):
        clean_path = clean_path[: -len("/audio/transcriptions")].rstrip("/")
    return urlunparse((parsed.scheme, parsed.netloc, clean_path, "", parsed.query, ""))


def build_openai_transcriptions_url(base_url: str) -> str:
    """Build exact POST .../audio/transcriptions endpoint URL from a validated base or full URL."""
    norm = validate_and_normalize_openai_asr_base_url(base_url)
    parsed = urlparse(norm)
    clean_path = parsed.path.rstrip("/")
    if clean_path.lower().endswith("/audio/transcriptions"):
        final_path = clean_path
    else:
        final_path = f"{clean_path}/audio/transcriptions"
    return urlunparse((parsed.scheme, parsed.netloc, final_path, "", parsed.query, ""))


class AppConfig(BaseModel):
    # ASR Provider Switch
    asr_provider: Literal["aliyun_dashscope", "openai_compatible"] = "aliyun_dashscope"

    # Aliyun DashScope ASR
    aliyun_api_key: str = ""
    aliyun_base_url: str = "https://dashscope.aliyuncs.com/api/v1"
    aliyun_asr_model: str = "paraformer-v2"
    asr_track_mode: Literal["dual_track", "mixed_single"] = "dual_track"
    asr_language_hints: list[str] = Field(default_factory=lambda: ["zh", "en"])
    asr_speaker_count_hint: Optional[int] = None
    asr_hotwords: list[str] = Field(default_factory=list)
    asr_vocabulary_id: str = ""
    asr_vocabulary_hash: str = ""
    asr_hotwords_status: str = "idle"
    asr_hotwords_error: Optional[str] = None

    # OpenAI-Compatible ASR (OpenAI Whisper / SiliconFlow SenseVoice / Groq / Local Whisper)
    openai_asr_base_url: str = DEFAULT_OPENAI_ASR_BASE_URL
    openai_asr_api_key: str = ""
    openai_asr_model: str = "whisper-1"
    openai_asr_prompt: str = ""

    # SiliconFlow (or OpenAI-compatible LLM)
    llm_api_key: str = ""
    llm_base_url: str = "https://api.siliconflow.cn/v1"
    llm_model: str = "Qwen/Qwen3.5-27B"
    llm_enable_thinking: bool = False
    llm_temperature: float = 0.3
    llm_max_tokens: int = 8192
    minutes_template: Literal["standard", "tech_review", "weekly_sync", "custom"] = "standard"
    custom_minutes_prompt: str = ""

    # Capture & Smart Archival
    capture_mode: Literal["tencent_app", "display", "window"] = "tencent_app"
    tencent_video_source_mode: Literal["auto", "meeting_window"] = "auto"
    capture_fps: int = 5
    capture_max_width: int = 1920
    capture_max_height: int = 1080
    capture_mic: bool = True
    capture_system_audio: bool = True
    mic_device_uid: Optional[str] = None
    compression_preset: Literal["av1_ultra", "hevc_balanced", "hevc_fast"] = "av1_ultra"
    delete_raw_after_compress: bool = True

    # Tencent Meeting Auto-Record / Auto-Stop
    auto_record_tencent: bool = False
    auto_stop_on_leave: bool = True
    auto_record_delay_sec: int = 3
    auto_stop_delay_sec: int = 15

    # Tencent Meeting 40-min Rejoin Grace & Auto-Merge
    rejoin_grace_enabled: bool = True
    rejoin_grace_seconds: int = 180
    rejoin_auto_merge_window_minutes: int = 15

    # UI Theme
    theme: Literal["system", "light", "dark"] = "system"

    # Export / Obsidian
    export_dir: str = ""
    auto_export_markdown: bool = False
    my_display_name: str = "我"


_config_lock = threading.RLock()
_cached_config: Optional[AppConfig] = None
_cached_mtime_ns: int = -1


def ensure_dirs() -> None:
    DATA_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    MEETINGS_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    LOGS_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)


def _backup_corrupt_config() -> None:
    if not CONFIG_PATH.exists():
        return
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    bak = DATA_DIR / f"config.json.bak.{ts}"
    try:
        shutil.copy2(CONFIG_PATH, bak)
    except Exception:
        pass


def invalidate_config_cache() -> None:
    global _cached_config, _cached_mtime_ns
    with _config_lock:
        _cached_config = None
        _cached_mtime_ns = -1


def load_config(force_reload: bool = False) -> AppConfig:
    global _cached_config, _cached_mtime_ns
    with _config_lock:
        ensure_dirs()
        if CONFIG_PATH.exists():
            try:
                st = CONFIG_PATH.stat()
                if not force_reload and _cached_config is not None and st.st_mtime_ns == _cached_mtime_ns:
                    return _cached_config.model_copy(deep=True)

                raw = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
                # Normalize legacy low llm_max_tokens smoothly without breaking explicit user override
                cfg = AppConfig.model_validate(raw)
                _cached_config = cfg
                _cached_mtime_ns = st.st_mtime_ns
                return cfg.model_copy(deep=True)
            except Exception:
                # Never silently wipe a corrupted config file without backing it up first!
                _backup_corrupt_config()
                if _cached_config is not None:
                    return _cached_config.model_copy(deep=True)

        cfg = AppConfig()
        save_config(cfg)
        return cfg.model_copy(deep=True)


def save_config(cfg: AppConfig) -> AppConfig:
    global _cached_config, _cached_mtime_ns
    with _config_lock:
        ensure_dirs()
        # Use unique temp filename to prevent concurrent write collisions
        tmp = CONFIG_PATH.with_name(f"config.{uuid.uuid4().hex[:8]}.json.tmp")
        try:
            with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as f:
                f.write(cfg.model_dump_json(indent=2))
            atomic_replace_file(tmp, CONFIG_PATH)
        finally:
            if tmp.exists():
                try:
                    tmp.unlink()
                except Exception:
                    pass
        _cached_config = cfg.model_copy(deep=True)
        try:
            _cached_mtime_ns = CONFIG_PATH.stat().st_mtime_ns
        except Exception:
            _cached_mtime_ns = -1
        return cfg.model_copy(deep=True)


def mask_secret(secret: str) -> str:
    return "***" if secret else ""


def resolve_api_key(raw: Optional[str], saved: str, target_url: str, saved_url: str) -> str:
    """Only reuse a stored credential at its configured endpoint."""
    supplied = (raw or "").strip()
    if supplied and "••••" not in supplied and supplied != "***":
        return supplied
    if target_url.strip().rstrip("/") != saved_url.strip().rstrip("/"):
        return ""
    return saved


def get_masked_settings_dict(cfg: Optional[AppConfig] = None) -> dict:
    c = cfg or load_config()
    data = c.model_dump()
    data["aliyun_api_key_masked"] = mask_secret(c.aliyun_api_key)
    data["llm_api_key_masked"] = mask_secret(c.llm_api_key)
    data["openai_asr_api_key_masked"] = mask_secret(c.openai_asr_api_key)
    data["has_aliyun_key"] = bool(c.aliyun_api_key)
    data["has_llm_key"] = bool(c.llm_api_key)
    data["openai_asr_api_key_set"] = bool(c.openai_asr_api_key)
    # Never leak raw secrets to browser responses
    data["aliyun_api_key"] = ""
    data["llm_api_key"] = ""
    data["openai_asr_api_key"] = ""
    return data
