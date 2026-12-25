from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import uuid
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Awaitable, Callable, Literal, Optional
from urllib.parse import urlparse

import httpx

from backend.config import (
    CONTROL_ENDPOINT_ENV,
    CONTROL_ENDPOINT_PATH,
    CONTROL_SOCK_PATH,
    CONTROL_TOKEN_ENV,
    MEETINGS_DIR,
    AppConfig,
    ensure_dirs,
    get_platform_name,
    subprocess_no_window_kwargs,
)
from backend.events import event_bus
from backend.models import MeetingMeta, StartRecordingRequest
from backend.storage import resolve_meeting_dir, storage

logger = logging.getLogger("meetnote.recorder")

_PART_DIR_RE = re.compile(r"^part_(\d+)$")
_ROOT_MEDIA_NAMES = (
    "raw_video.mp4",
    "recording.mp4",
    "remote.m4a",
    "mic.m4a",
    "remote.wav",
    "mic.wav",
    "mixed.m4a",
    "capture_meta.json",
)
_GENERIC_TENCENT_TITLES = {"", "腾讯会议", "tencentmeeting", "tencent meeting", "wemeetapp"}


def _parse_local_datetime(ts: Optional[str]) -> Optional[datetime]:
    if not ts or not ts.strip():
        return None
    s = ts.strip()
    try:
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is not None:
            return dt.astimezone().replace(tzinfo=None)
        return dt
    except Exception:
        pass
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
        try:
            return datetime.strptime(s, fmt)
        except Exception:
            continue
    return None


def _list_part_dirs_sorted(meeting_dir: Path) -> list[tuple[int, Path]]:
    parts_root = meeting_dir / "parts"
    if not parts_root.is_dir():
        return []
    found: list[tuple[int, Path]] = []
    for child in parts_root.iterdir():
        if not child.is_dir():
            continue
        m = _PART_DIR_RE.fullmatch(child.name)
        if m:
            found.append((int(m.group(1)), child))
    found.sort(key=lambda x: x[0])
    return found


def _part_has_video(part_dir: Path) -> bool:
    for name in ("raw_video.mp4", "recording.mp4"):
        p = part_dir / name
        if p.exists() and p.stat().st_size > 1024:
            return True
    return False


def _move_root_media_to_dir(meeting_dir: Path, dst_dir: Path) -> list[tuple[Path, Path]]:
    dst_dir.mkdir(parents=True, exist_ok=True)
    moved: list[tuple[Path, Path]] = []
    for name in _ROOT_MEDIA_NAMES:
        src = meeting_dir / name
        if src.exists():
            dst = dst_dir / name
            shutil.move(str(src), str(dst))
            moved.append((src, dst))
    return moved


def save_meeting_meta(meeting_dir: Path, meta: MeetingMeta) -> None:
    """Persist meeting metadata to SQLite WAL (source of truth)."""
    storage.upsert_meeting(meta)


def load_meeting_meta(meeting_dir: Path) -> Optional[MeetingMeta]:
    return storage.get_meeting(meeting_dir.name)


def find_meeting_dir(meeting_id: str) -> Optional[Path]:
    return resolve_meeting_dir(meeting_id, must_exist=True)


def list_all_meetings() -> list[MeetingMeta]:
    return storage.list_meetings()


@dataclass(frozen=True)
class _ControlTarget:
    mode: Literal["uds", "http"]
    uds_path: Optional[Path] = None
    base_url: Optional[str] = None
    token: str = ""
    source_path: Optional[Path] = None
    source_mtime_ns: int = -1


def _is_loopback_http_url(url: str) -> bool:
    try:
        parsed = urlparse(url)
        if parsed.scheme != "http":
            return False
        host = (parsed.hostname or "").lower()
        return host in ("127.0.0.1", "localhost", "::1") and bool(parsed.port)
    except Exception:
        return False


def _native_service_label() -> str:
    return "MeetNote 系统托盘服务" if sys.platform == "win32" else "MeetNoteBar 原生菜单栏程序"


def _native_offline_hint() -> str:
    if sys.platform == "win32":
        return "未检测到 MeetNote 系统托盘服务，请先启动 MeetNote.exe"
    return "未检测到 MeetNoteBar 菜单栏服务，请先运行 ./start.sh"


def _offline_environment(error: Optional[str] = None) -> dict[str, Any]:
    is_win = sys.platform == "win32"
    return {
        "platform": get_platform_name(),
        "menubarConnected": False,
        "permissions": {"screenRecording": True if is_win else False, "microphone": "unknown"},
        "tencentMeetingRunning": False,
        "tencentMeetingInCall": False,
        "tencentMeetingBundleId": None,
        "tencentMeetingWindowCount": 0,
        "tencentMeetingActiveWindow": None,
        "displays": [],
        "tencentWindows": [],
        "audioInputs": [],
        "shareableWindows": [],
        "error": error,
    }


def _idle_status(menubar_connected: bool = False) -> dict[str, Any]:
    return {
        "isRecording": False,
        "isPaused": False,
        "pausedSeconds": 0.0,
        "meetingId": None,
        "mode": None,
        "targetTitle": None,
        "outputDir": None,
        "startedAt": None,
        "elapsedSeconds": 0.0,
        "framesWritten": 0,
        "width": 0,
        "height": 0,
        "fps": 5,
        "micLevel": 0.0,
        "remoteLevel": 0.0,
        "micPeak": 0.0,
        "remotePeak": 0.0,
        "micMutedWarning": False,
        "autoStarted": False,
        "lastError": None,
        "videoSourceMode": "auto",
        "activeVideoKind": "meeting_window",
        "activeMicName": None,
        "micDeviceUid": None,
        "micTestActive": False,
        "micTestLevel": 0.0,
        "micTestPeak": 0.0,
        "lowDiskWarning": False,
        "menubarConnected": menubar_connected,
    }


def _normalize_status(data: dict[str, Any], menubar_connected: bool = True) -> dict[str, Any]:
    out = dict(data or {})
    out["menubarConnected"] = menubar_connected
    out.setdefault("isPaused", False)
    out.setdefault("pausedSeconds", 0.0)
    out.setdefault("videoSourceMode", "auto")
    out.setdefault("activeVideoKind", "meeting_window")
    out.setdefault("activeMicName", None)
    out.setdefault("micDeviceUid", None)
    out.setdefault("micTestActive", False)
    out.setdefault("micTestLevel", 0.0)
    out.setdefault("micTestPeak", 0.0)
    out.setdefault("lowDiskWarning", False)
    return out


class RecorderManager:
    """
    Coordinates native capture over dual-mode local control channels using a pooled httpx.AsyncClient:
    - macOS (default): 0600 Unix Domain Socket (`data/control.sock`).
    - Windows (or explicit MEETNOTE_CONTROL_ENDPOINT): Loopback HTTP/1.1 + SSE with `X-MeetNote-Token`
      discovered via `<DATA_DIR>/control.endpoint.json` and direct `trust_env=False` transport.
    """

    def __init__(
        self,
        uds_path: Optional[Path] = None,
        endpoint_path: Optional[Path] = None,
        endpoint_override: Optional[str] = None,
    ) -> None:
        self._uds_path: Path = uds_path or CONTROL_SOCK_PATH
        self._endpoint_path: Optional[Path] = endpoint_path
        self._endpoint_override: Optional[str] = endpoint_override
        self._client: Optional[httpx.AsyncClient] = None
        self._client_key: Optional[tuple[str, str, str]] = None
        self._active_meeting_id: Optional[str] = None
        self._active_meeting_dir: Optional[Path] = None
        self._active_part_dir: Optional[Path] = None
        self._bridge_task: Optional[asyncio.Task] = None
        self._last_env: Optional[dict[str, Any]] = None
        self._last_status: dict[str, Any] = _idle_status(False)
        self._menubar_connected: bool = False

    def _use_http_mode(self) -> bool:
        ep_raw = (
            self._endpoint_override
            if self._endpoint_override is not None
            else os.getenv(CONTROL_ENDPOINT_ENV, "")
        ).strip()
        return bool(ep_raw) or (self._endpoint_path is not None) or (sys.platform == "win32")

    def control_channel_kind(self) -> Literal["uds", "http"]:
        return "http" if self._use_http_mode() else "uds"

    def _read_endpoint_file(self, ep_file: Path) -> Optional[_ControlTarget]:
        if not ep_file.is_file():
            return None
        try:
            st = ep_file.stat()
            raw = json.loads(ep_file.read_text(encoding="utf-8"))
        except Exception:
            return None
        if not isinstance(raw, dict):
            return None
        url = str(raw.get("url") or "").strip().rstrip("/")
        if not _is_loopback_http_url(url):
            logger.warning("ignoring non-loopback control endpoint URL in %s", ep_file)
            return None
        token = str(raw.get("token") or "").strip()
        return _ControlTarget(
            mode="http",
            base_url=url,
            token=token,
            source_path=ep_file,
            source_mtime_ns=st.st_mtime_ns,
        )

    def _resolve_control_target(self) -> Optional[_ControlTarget]:
        if not self._use_http_mode():
            if not self._uds_path.exists():
                return None
            return _ControlTarget(mode="uds", uds_path=self._uds_path)

        ep_raw = (
            self._endpoint_override
            if self._endpoint_override is not None
            else os.getenv(CONTROL_ENDPOINT_ENV, "")
        ).strip()

        if ep_raw.startswith(("http://", "https://")):
            url = ep_raw.rstrip("/")
            if not _is_loopback_http_url(url):
                logger.warning("ignoring non-loopback %s URL", CONTROL_ENDPOINT_ENV)
                return None
            token = os.getenv(CONTROL_TOKEN_ENV, "").strip()
            if not token:
                fallback_ep = self._read_endpoint_file(self._endpoint_path or CONTROL_ENDPOINT_PATH)
                if fallback_ep and fallback_ep.base_url == url:
                    token = fallback_ep.token
            return _ControlTarget(mode="http", base_url=url, token=token)

        if ep_raw.startswith("{"):
            try:
                raw = json.loads(ep_raw)
            except Exception:
                return None
            if not isinstance(raw, dict):
                return None
            url = str(raw.get("url") or "").strip().rstrip("/")
            if not _is_loopback_http_url(url):
                return None
            token = str(raw.get("token") or "").strip()
            return _ControlTarget(mode="http", base_url=url, token=token)

        ep_file = Path(ep_raw).expanduser() if ep_raw else (self._endpoint_path or CONTROL_ENDPOINT_PATH)
        return self._read_endpoint_file(ep_file)

    async def _invalidate_client(self) -> None:
        old = self._client
        self._client = None
        self._client_key = None
        if old is not None and not old.is_closed:
            try:
                await old.aclose()
            except Exception:
                pass

    async def _get_client(self, target: _ControlTarget) -> httpx.AsyncClient:
        key = (
            target.mode,
            str(target.uds_path) if target.mode == "uds" else (target.base_url or ""),
            target.token,
        )
        if self._client is not None and not self._client.is_closed and self._client_key == key:
            return self._client

        await self._invalidate_client()

        if target.mode == "uds":
            transport = httpx.AsyncHTTPTransport(
                uds=str(target.uds_path),
                retries=0,
            )
            self._client = httpx.AsyncClient(
                transport=transport,
                base_url="http://meetnote.local",
                timeout=httpx.Timeout(15.0, connect=2.0),
                trust_env=False,
            )
        else:
            headers = {"X-MeetNote-Token": target.token} if target.token else {}
            transport = httpx.AsyncHTTPTransport(retries=0)
            self._client = httpx.AsyncClient(
                transport=transport,
                base_url=target.base_url or "http://127.0.0.1",
                headers=headers,
                timeout=httpx.Timeout(15.0, connect=2.0),
                trust_env=False,
            )
        self._client_key = key
        return self._client

    async def close(self) -> None:
        await self.stop_meter_bridge()
        await self._invalidate_client()

    def start_meter_bridge(self) -> None:
        if self._bridge_task is None or self._bridge_task.done():
            self._bridge_task = asyncio.create_task(self._meter_bridge_loop())

    async def stop_meter_bridge(self) -> None:
        if self._bridge_task and not self._bridge_task.done():
            self._bridge_task.cancel()
            try:
                await self._bridge_task
            except asyncio.CancelledError:
                pass
        self._bridge_task = None

    async def _meter_bridge_loop(self) -> None:
        """Bridge native GET /stream/meters SSE (UDS on macOS, HTTP+Token on Windows) to EventBus."""
        prev_in_call: Optional[bool] = None
        prev_recording: Optional[bool] = None
        prev_paused: Optional[bool] = None
        offline_msg = "系统托盘原生服务未运行" if sys.platform == "win32" else "菜单栏原生服务未运行"
        reconn_msg = "系统托盘连接已断开，正在重连..." if sys.platform == "win32" else "菜单栏连接已断开，正在重连..."

        while True:
            try:
                target = self._resolve_control_target()
                if target is None:
                    if self._menubar_connected:
                        self._menubar_connected = False
                        self._last_status = _idle_status(False)
                        event_bus.publish("recording.state", self._last_status)
                        event_bus.publish("env.changed", _offline_environment(offline_msg))
                    await asyncio.sleep(2.0)
                    continue

                client = await self._get_client(target)
                stream_timeout = httpx.Timeout(connect=2.0, read=45.0, write=5.0, pool=5.0)
                async with client.stream("GET", "/stream/meters", timeout=stream_timeout) as resp:
                    if resp.status_code == 401:
                        await self._invalidate_client()
                        await asyncio.sleep(1.0)
                        continue
                    if resp.status_code != 200:
                        await asyncio.sleep(2.0)
                        continue
                    if not self._menubar_connected:
                        self._menubar_connected = True
                        env = await self.get_environment()
                        event_bus.publish("env.changed", env)
                        st = await self.get_live_status()
                        event_bus.publish("recording.state", st)

                    event_name = "meter"
                    async for raw_line in resp.aiter_lines():
                        line = raw_line.strip()
                        if not line or line.startswith(":"):
                            continue
                        if line.startswith("event:"):
                            event_name = line[6:].strip()
                            continue
                        if line.startswith("data:"):
                            payload_str = line[5:].strip()
                            try:
                                data = json.loads(payload_str)
                            except Exception:
                                continue

                            if event_name in ("meter", "recording_meter"):
                                event_bus.publish("recording.meter", data)
                                cur_rec = bool(data.get("isRecording"))
                                cur_paused = bool(data.get("isPaused"))
                                cur_in_call = bool(data.get("tencentMeetingInCall"))
                                if (
                                    (prev_recording is not None and cur_rec != prev_recording)
                                    or (prev_paused is not None and cur_paused != prev_paused)
                                ):
                                    st = await self.get_live_status()
                                    event_bus.publish("recording.state", st)
                                if prev_in_call is not None and cur_in_call != prev_in_call:
                                    env = await self.get_environment()
                                    event_bus.publish("env.changed", env)
                                prev_recording = cur_rec
                                prev_paused = cur_paused
                                prev_in_call = cur_in_call
                            elif event_name == "mic_test":
                                event_bus.publish(
                                    "mic.test",
                                    {
                                        "active": bool(data.get("active")),
                                        "level": float(data.get("level") or 0.0),
                                        "peak": float(data.get("peak") or 0.0),
                                        "deviceName": str(data.get("deviceName") or ""),
                                    },
                                )
                            elif event_name == "env":
                                data["menubarConnected"] = True
                                data.setdefault("platform", get_platform_name())
                                data.setdefault("audioInputs", [])
                                data.setdefault("shareableWindows", [])
                                self._last_env = data
                                event_bus.publish("env.changed", data)
                            elif event_name in ("state", "status"):
                                norm = _normalize_status(data, menubar_connected=True)
                                self._last_status = norm
                                prev_recording = bool(norm.get("isRecording"))
                                prev_paused = bool(norm.get("isPaused"))
                                event_bus.publish("recording.state", norm)
                            event_name = "meter"
            except asyncio.CancelledError:
                raise
            except Exception:
                if self._use_http_mode():
                    await self._invalidate_client()
                if self._menubar_connected:
                    self._menubar_connected = False
                    self._last_status = _idle_status(False)
                    event_bus.publish("recording.state", self._last_status)
                    event_bus.publish("env.changed", _offline_environment(reconn_msg))
                await asyncio.sleep(2.0)

    async def get_native_health(self) -> dict[str, Any]:
        target = self._resolve_control_target()
        if target is None:
            return {"ok": False, "platform": get_platform_name()}
        try:
            client = await self._get_client(target)
            r = await client.get("/health", timeout=3.0)
            if r.status_code == 200:
                data = r.json()
                data.setdefault("ok", True)
                data.setdefault("platform", get_platform_name())
                return data
            if r.status_code == 401:
                await self._invalidate_client()
            return {"ok": False, "status_code": r.status_code, "platform": get_platform_name()}
        except Exception as exc:
            return {"ok": False, "error": str(exc), "platform": get_platform_name()}

    async def get_environment(self) -> dict[str, Any]:
        target = self._resolve_control_target()
        if target is None:
            self._menubar_connected = False
            env = _offline_environment(_native_offline_hint())
            self._last_env = env
            return env
        try:
            client = await self._get_client(target)
            r = await client.get("/environment", timeout=5.0)
            if r.status_code == 200:
                data = r.json()
                data["menubarConnected"] = True
                data.setdefault("platform", get_platform_name())
                perms = data.get("permissions")
                if isinstance(perms, dict) and data.get("platform") == "windows":
                    perms.setdefault("screenRecording", True)
                data.setdefault("tencentMeetingInCall", False)
                data.setdefault("tencentMeetingBundleId", None)
                data.setdefault("tencentMeetingActiveWindow", None)
                data.setdefault("audioInputs", [])
                data.setdefault("shareableWindows", [])
                self._menubar_connected = True
                self._last_env = data
                return data
            if r.status_code == 401:
                await self._invalidate_client()
            return _offline_environment(f"获取原生环境状态失败 (HTTP {r.status_code})")
        except Exception as exc:
            self._menubar_connected = False
            chan = "HTTP" if target.mode == "http" else "UDS"
            return _offline_environment(f"无法连接 {_native_service_label()} ({chan}): {exc}")

    async def request_permissions(self) -> dict[str, Any]:
        target = self._resolve_control_target()
        if target is not None:
            try:
                client = await self._get_client(target)
                r = await client.post("/permissions/request", timeout=15.0)
                if r.status_code == 200:
                    perms = r.json()
                    env = await self.get_environment()
                    event_bus.publish("env.changed", env)
                    return perms
            except Exception:
                pass
        return {
            "screenRecording": True if sys.platform == "win32" else False,
            "microphone": "unknown",
        }

    async def open_permission_settings(self, kind: str) -> dict[str, Any]:
        ep = "/permissions/open-screen" if kind == "screen" else "/permissions/open-mic"
        target = self._resolve_control_target()
        if target is not None:
            try:
                client = await self._get_client(target)
                r = await client.post(ep, timeout=5.0)
                if r.status_code == 200:
                    return {"ok": True}
            except Exception:
                pass
        if sys.platform == "win32":
            uri = "ms-settings:display" if kind == "screen" else "ms-settings:privacy-microphone"
            try:
                os.startfile(uri)  # type: ignore[attr-defined]
            except Exception:
                subprocess.Popen(
                    ["cmd", "/c", "start", "", uri],
                    **subprocess_no_window_kwargs(),
                )
            return {"ok": True}
        if sys.platform == "darwin":
            url = (
                "x-apple.systempreferences:com.apple.preference.security?Privacy_ScreenCapture"
                if kind == "screen"
                else "x-apple.systempreferences:com.apple.preference.security?Privacy_Microphone"
            )
            subprocess.Popen(["open", url], **subprocess_no_window_kwargs())
        return {"ok": True}

    async def get_live_status(self) -> dict[str, Any]:
        target = self._resolve_control_target()
        if target is None:
            self._menubar_connected = False
            self._last_status = _idle_status(False)
            return self._last_status
        try:
            client = await self._get_client(target)
            r = await client.get("/status", timeout=2.5)
            if r.status_code == 200:
                data = _normalize_status(r.json(), menubar_connected=True)
                self._menubar_connected = True
                if data.get("isRecording") and data.get("meetingId"):
                    self._active_meeting_id = data["meetingId"]
                    self._active_meeting_dir = resolve_meeting_dir(data["meetingId"])
                    out_dir_str = data.get("outputDir")
                    if out_dir_str and self._active_meeting_dir:
                        out_p = Path(out_dir_str)
                        parts_root = (self._active_meeting_dir / "parts").resolve()
                        try:
                            if out_p.resolve().is_relative_to(parts_root):
                                self._active_part_dir = out_p
                            else:
                                self._active_part_dir = None
                        except Exception:
                            self._active_part_dir = None
                elif not data.get("isRecording"):
                    self._active_meeting_id = None
                    self._active_meeting_dir = None
                    self._active_part_dir = None
                self._last_status = data
                return data
            if r.status_code == 401:
                await self._invalidate_client()
        except Exception:
            self._menubar_connected = False
        self._last_status = _idle_status(False)
        return self._last_status

    async def _find_continuable_meeting(
        self,
        req: StartRecordingRequest,
        cfg: AppConfig,
        now: datetime,
    ) -> Optional[tuple[MeetingMeta, Path, str]]:
        """
        Check if an incoming tencent_app recording should automatically continue a recent meeting:
        - Condition A: stage == 'waiting_rejoin' (100% continue!)
        - Condition B: most recent stopped tencent_app meeting within cfg.rejoin_auto_merge_window_minutes
          AND (auto_started OR previous duration in 34..44 min OR matching window title).
        """
        meetings = storage.list_meetings()
        tencent_meetings = [m for m in meetings if m.mode == "tencent_app"]
        if not tencent_meetings:
            return None

        # Condition A: Any meeting currently in waiting_rejoin grace period (100% continue)
        for cand in tencent_meetings:
            if cand.stage == "waiting_rejoin":
                mdir = resolve_meeting_dir(cand.id, must_exist=True)
                if mdir and mdir.is_dir():
                    return cand, mdir, "waiting_rejoin"

        # Condition B: Most recent stopped tencent_app meeting within auto-merge window (sorted by created_at DESC)
        window_sec = max(60, int(cfg.rejoin_auto_merge_window_minutes or 15) * 60)
        ordered_recent = sorted(tencent_meetings, key=lambda m: m.created_at, reverse=True)
        cand = next((m for m in ordered_recent if m.stage != "recording"), None)
        if not cand:
            return None

        mdir = resolve_meeting_dir(cand.id, must_exist=True)
        if not mdir or not mdir.is_dir():
            return None

        stopped_dt = _parse_local_datetime(cand.stopped_at)
        if stopped_dt is None:
            created_dt = _parse_local_datetime(cand.created_at)
            if created_dt is not None:
                from datetime import timedelta

                stopped_dt = created_dt + timedelta(seconds=float(cand.duration_seconds or 0.0))
        if stopped_dt is None:
            return None

        elapsed_sec = (now - stopped_dt).total_seconds()
        if elapsed_sec < -120 or elapsed_sec > window_sec:
            return None

        is_auto = bool(req.auto_started) or bool(cand.auto_started)
        is_40min_cutoff = 34 * 60 <= float(cand.duration_seconds or 0.0) <= 44 * 60

        same_window_title = False
        cand_target = (cand.target_title or "").strip()
        if cand_target:
            req_title = (req.title or "").strip()
            if req_title and req_title.lower() == cand_target.lower():
                same_window_title = True
            else:
                env = self._last_env
                if env is None and self._resolve_control_target() is not None:
                    try:
                        env = await self.get_environment()
                    except Exception:
                        env = None
                if env:
                    active_win = (env.get("tencentMeetingActiveWindow") or "").strip()
                    if active_win and active_win.lower() == cand_target.lower():
                        same_window_title = True
                    else:
                        wins = env.get("tencentWindows") or []
                        for w in wins:
                            wtitle = (w.get("title") if isinstance(w, dict) else str(w or "")).strip()
                            if wtitle and wtitle.lower() == cand_target.lower():
                                same_window_title = True
                                break

        if is_auto or is_40min_cutoff or same_window_title:
            reason = (
                "40min_cutoff"
                if is_40min_cutoff
                else ("auto_started" if is_auto else "same_window_title")
            )
            return cand, mdir, reason
        return None

    async def start_recording(
        self,
        req: StartRecordingRequest,
        cfg: AppConfig,
        on_before_continue: Optional[Callable[[str], Awaitable[None]]] = None,
        on_continue_aborted: Optional[Callable[[Path, MeetingMeta], Awaitable[None]]] = None,
    ) -> tuple[MeetingMeta, dict[str, Any], bool]:
        target = self._resolve_control_target()
        if target is None:
            raise RuntimeError(_native_offline_hint())

        live = await self.get_live_status()
        if live.get("isRecording"):
            raise RuntimeError("当前已有正在进行的录制任务，请先停止当前录制")

        ensure_dirs()
        now = datetime.now()
        mode = req.mode or cfg.capture_mode or "tencent_app"
        fps = req.fps or cfg.capture_fps or 5
        eff_capture_mic = cfg.capture_mic if req.capture_mic is None else bool(req.capture_mic)
        eff_capture_sys = (
            cfg.capture_system_audio if req.capture_system_audio is None else bool(req.capture_system_audio)
        )
        if "mic_device_uid" in req.model_fields_set:
            eff_mic_uid = (req.mic_device_uid or "").strip() or None
        else:
            eff_mic_uid = (cfg.mic_device_uid or "").strip() or None
        raw_vsrc = (
            req.video_source_mode
            if req.video_source_mode is not None
            else (cfg.tencent_video_source_mode if mode == "tencent_app" else None)
        )
        eff_video_source_mode = (
            raw_vsrc if raw_vsrc in ("auto", "meeting_window", "display") else "auto"
        )

        # Auto-continue check for Tencent Meeting (40-min rejoin grace / auto-merge window)
        continuable: Optional[tuple[MeetingMeta, Path, str]] = None
        if mode == "tencent_app" and not req.force_new:
            continuable = await self._find_continuable_meeting(req, cfg, now)

        if continuable is not None:
            cand, meeting_dir, continue_reason = continuable
            if on_before_continue is not None:
                await on_before_continue(cand.id)

            # Re-read latest metadata after cancelling any waiting/in-flight task
            cand = storage.get_meeting(cand.id) or cand
            parts_root = meeting_dir / "parts"
            existing_parts = _list_part_dirs_sorted(meeting_dir)
            moved_root: list[tuple[Path, Path]] = []
            archived_old_parts_backup: Optional[Path] = None
            target_part_dir: Path

            if not existing_parts:
                part_01 = parts_root / "part_01"
                moved_root = _move_root_media_to_dir(meeting_dir, part_01)
                new_part_count = max(1, int(cand.part_count or 1)) + 1
                target_part_dir = parts_root / "part_02"
            else:
                # If previous finalization already cleaned parts/*/raw_video.mp4 while root has stitched recording.mp4,
                # consolidate the stitched root into a fresh part_01 so prior parts' video is never lost!
                any_missing_vid = any(not _part_has_video(p) for _, p in existing_parts)
                root_has_vid = (meeting_dir / "recording.mp4").exists() or (meeting_dir / "raw_video.mp4").exists()
                if any_missing_vid and root_has_vid:
                    archived_old_parts_backup = meeting_dir / f".parts_backup_{uuid.uuid4().hex[:6]}"
                    shutil.move(str(parts_root), str(archived_old_parts_backup))
                    part_01 = parts_root / "part_01"
                    moved_root = _move_root_media_to_dir(meeting_dir, part_01)
                    new_part_count = max(len(existing_parts), int(cand.part_count or 1)) + 1
                    target_part_dir = parts_root / "part_02"
                else:
                    max_idx = existing_parts[-1][0]
                    new_part_count = max(len(existing_parts), int(cand.part_count or 1)) + 1
                    target_part_dir = parts_root / f"part_{max_idx + 1:02d}"

            target_part_dir.mkdir(parents=True, exist_ok=True)
            capture_payload = {
                "meetingId": cand.id,
                "outputDir": str(target_part_dir),
                "mode": mode,
                "displayId": req.display_id,
                "windowId": req.window_id,
                "fps": fps,
                "maxWidth": cfg.capture_max_width,
                "maxHeight": cfg.capture_max_height,
                "captureMic": eff_capture_mic,
                "captureSystemAudio": eff_capture_sys,
                "micDeviceUid": eff_mic_uid,
                "videoSourceMode": eff_video_source_mode,
                "autoStarted": bool(req.auto_started),
            }

            def _rollback_continue_fs() -> None:
                try:
                    shutil.rmtree(target_part_dir, ignore_errors=True)
                except Exception:
                    pass
                for orig_src, moved_dst in moved_root:
                    try:
                        if moved_dst.exists():
                            shutil.move(str(moved_dst), str(orig_src))
                    except Exception:
                        pass
                if archived_old_parts_backup and archived_old_parts_backup.exists():
                    try:
                        shutil.rmtree(parts_root, ignore_errors=True)
                        shutil.move(str(archived_old_parts_backup), str(parts_root))
                    except Exception:
                        pass
                elif moved_root:
                    try:
                        if (parts_root / "part_01").exists():
                            (parts_root / "part_01").rmdir()
                        if parts_root.exists():
                            parts_root.rmdir()
                    except Exception:
                        pass

            client = await self._get_client(target)
            try:
                r = await client.post("/start", json=capture_payload, timeout=15.0)
            except Exception as exc:
                _rollback_continue_fs()
                if on_continue_aborted is not None:
                    try:
                        await on_continue_aborted(meeting_dir, cand)
                    except Exception:
                        pass
                raise RuntimeError(f"无法连接 {_native_service_label()} 续录会议：{exc}")

            if r.status_code != 200:
                _rollback_continue_fs()
                if on_continue_aborted is not None:
                    try:
                        await on_continue_aborted(meeting_dir, cand)
                    except Exception:
                        pass
                err = (
                    r.json().get("error")
                    if r.headers.get("content-type", "").startswith("application/json")
                    else r.text
                )
                raise RuntimeError(err or f"续录会议失败 (HTTP {r.status_code})")

            if archived_old_parts_backup and archived_old_parts_backup.exists():
                shutil.rmtree(archived_old_parts_backup, ignore_errors=True)

            status_data = _normalize_status(r.json(), menubar_connected=True)
            self._active_meeting_id = cand.id
            self._active_meeting_dir = meeting_dir
            self._active_part_dir = target_part_dir
            self._last_status = status_data

            new_extra = dict(cand.extra or {})
            new_extra["active_part_dir"] = target_part_dir.name
            new_extra["last_continue_reason"] = continue_reason
            new_extra.pop("stitched_parts_sig", None)

            updates: dict[str, Any] = {
                "part_count": new_part_count,
                "stage": "recording",
                "rejoin_deadline": None,
                "stage_message": f"正在续录第 {new_part_count} 段...",
                "error": None,
                "extra": new_extra,
            }
            new_target = (status_data.get("targetTitle") or "").strip()
            if new_target and (
                not cand.target_title
                or cand.target_title.strip().lower() in _GENERIC_TENCENT_TITLES
            ):
                updates["target_title"] = new_target

            meta = storage.update_meeting_fields(cand.id, **updates) or cand
            logger.info(
                "auto_continued meeting=%s part=%d dir=%s reason=%s",
                cand.id,
                new_part_count,
                target_part_dir.name,
                continue_reason,
            )
            event_bus.publish("meeting.upsert", meta.model_dump())
            event_bus.publish("recording.state", status_data)
            return meta, status_data, True

        # Normal fresh recording path
        short_id = uuid.uuid4().hex[:8]
        folder_name = f"{now.strftime('%Y-%m-%d_%H-%M-%S')}_{short_id}"
        meeting_dir = MEETINGS_DIR / folder_name
        meeting_dir.mkdir(parents=True, exist_ok=True)

        title = (req.title or "").strip() or f"腾讯会议 {now.strftime('%m-%d %H:%M')}"

        capture_payload = {
            "meetingId": folder_name,
            "outputDir": str(meeting_dir),
            "mode": mode,
            "displayId": req.display_id,
            "windowId": req.window_id,
            "fps": fps,
            "maxWidth": cfg.capture_max_width,
            "maxHeight": cfg.capture_max_height,
            "captureMic": eff_capture_mic,
            "captureSystemAudio": eff_capture_sys,
            "micDeviceUid": eff_mic_uid,
            "videoSourceMode": eff_video_source_mode,
            "autoStarted": bool(req.auto_started),
        }

        client = await self._get_client(target)
        try:
            r = await client.post("/start", json=capture_payload, timeout=15.0)
        except Exception as exc:
            try:
                meeting_dir.rmdir()
            except Exception:
                pass
            raise RuntimeError(f"无法连接 {_native_service_label()} 开始录制：{exc}")

        if r.status_code != 200:
            try:
                meeting_dir.rmdir()
            except Exception:
                pass
            err = (
                r.json().get("error")
                if r.headers.get("content-type", "").startswith("application/json")
                else r.text
            )
            raise RuntimeError(err or f"启动录制失败 (HTTP {r.status_code})")

        status_data = _normalize_status(r.json(), menubar_connected=True)
        self._active_meeting_id = folder_name
        self._active_meeting_dir = meeting_dir
        self._active_part_dir = None
        self._last_status = status_data

        meta = MeetingMeta(
            id=folder_name,
            title=title,
            created_at=now.strftime("%Y-%m-%d %H:%M:%S"),
            mode=mode,
            target_title=status_data.get("targetTitle") or ("腾讯会议" if mode == "tencent_app" else "整个屏幕"),
            stage="recording",
            stage_message="正在录制画面与双轨语音..." if not req.auto_started else "检测到腾讯会议通话，已自动开始录制...",
            progress=0,
            auto_started=bool(req.auto_started),
            part_count=1,
            rejoin_deadline=None,
        )
        meta = storage.upsert_meeting(meta)
        event_bus.publish("meeting.upsert", meta.model_dump())
        event_bus.publish("recording.state", status_data)
        return meta, status_data, False

    async def stop_recording(
        self,
        defer_stage: bool = False,
    ) -> tuple[Path, MeetingMeta, dict[str, Any]]:
        meeting_id = self._active_meeting_id
        meeting_dir = self._active_meeting_dir
        active_part_dir = self._active_part_dir
        capture_result: dict[str, Any] = {}

        target = self._resolve_control_target()
        if target is not None:
            client = await self._get_client(target)
            r = await client.post("/stop", timeout=25.0)
            if r.status_code == 200:
                capture_result = r.json()
                if capture_result.get("meetingId"):
                    meeting_id = capture_result["meetingId"]
                    meeting_dir = resolve_meeting_dir(meeting_id)
            else:
                err = (
                    r.json().get("error")
                    if r.headers.get("content-type", "").startswith("application/json")
                    else r.text
                )
                raise RuntimeError(err or "当前没有正在进行的录制")
        else:
            raise RuntimeError(f"{_native_service_label()}未运行，无法停止录制")

        self._active_meeting_id = None
        self._active_meeting_dir = None
        self._active_part_dir = None

        if not meeting_dir and meeting_id:
            meeting_dir = resolve_meeting_dir(meeting_id)
        if not meeting_dir or not meeting_dir.exists():
            raise RuntimeError("未找到本次录制对应的会议目录")

        existing = storage.get_meeting(meeting_dir.name)
        if not existing:
            existing = MeetingMeta(
                id=meeting_dir.name,
                title=f"会议记录 {meeting_dir.name}",
                created_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            )
            storage.upsert_meeting(existing)

        # Resolve whether this stop belongs to a multi-part subdirectory
        part_dir: Optional[Path] = None
        parts_root = (meeting_dir / "parts").resolve()
        out_dir_str = capture_result.get("outputDir")
        if out_dir_str:
            cand_out = Path(out_dir_str)
            try:
                if cand_out.resolve().is_relative_to(parts_root):
                    part_dir = cand_out
            except Exception:
                pass
        if part_dir is None and active_part_dir is not None:
            try:
                if active_part_dir.resolve().is_relative_to(parts_root):
                    part_dir = active_part_dir
            except Exception:
                pass
        if part_dir is None and existing.extra.get("active_part_dir"):
            cand_p = meeting_dir / "parts" / str(existing.extra["active_part_dir"])
            if cand_p.is_dir():
                part_dir = cand_p

        # Read capture_meta.json from the active part dir (if multi-part) or meeting root
        cap_meta_path = (part_dir / "capture_meta.json") if part_dir else (meeting_dir / "capture_meta.json")
        if cap_meta_path.exists():
            try:
                file_cap = json.loads(cap_meta_path.read_text(encoding="utf-8"))
                capture_result = {**file_cap, **capture_result}
            except Exception:
                pass

        part_duration = float(capture_result.get("durationSeconds") or 0.0)
        if part_dir is not None or existing.part_count > 1:
            duration = round(float(existing.duration_seconds or 0.0) + part_duration, 2)
        else:
            duration = round(part_duration or float(existing.duration_seconds or 0.0), 2)

        new_extra = dict(existing.extra or {})
        new_extra.pop("active_part_dir", None)

        updates: dict[str, Any] = {
            "stopped_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "duration_seconds": duration,
            "stage": "queued",
            "rejoin_deadline": None,
            "stage_message": "录制已停止，正在并发启动快速封装与语音转写...",
            "progress": 5,
            "error": None,
            "extra": new_extra,
        }
        if capture_result.get("targetTitle"):
            new_t = str(capture_result["targetTitle"]).strip()
            if new_t and (
                not existing.target_title
                or existing.target_title.strip().lower() in _GENERIC_TENCENT_TITLES
            ):
                updates["target_title"] = new_t

        meta = storage.update_meeting_fields(meeting_dir.name, **updates) or existing
        idle = _idle_status(True)
        self._last_status = idle
        event_bus.publish("recording.state", idle)
        if not defer_stage:
            event_bus.publish("meeting.upsert", meta.model_dump())
        return meeting_dir, meta, capture_result

    async def set_video_source(
        self,
        source: str,
        display_id: Optional[int] = None,
    ) -> dict[str, Any]:
        if source not in ("auto", "meeting_window", "display"):
            raise ValueError(f"无效的视频源选项：{source}")
        target = self._resolve_control_target()
        if target is None:
            raise RuntimeError(f"{_native_service_label()}未运行，无法切换录制画面来源")

        payload: dict[str, Any] = {
            "source": source,
            "displayId": display_id,
        }
        client = await self._get_client(target)
        try:
            r = await client.post("/video-source", json=payload, timeout=10.0)
        except Exception as exc:
            raise RuntimeError(f"无法连接 {_native_service_label()} 切换视频源：{exc}")

        if r.status_code != 200:
            err = (
                r.json().get("error")
                if r.headers.get("content-type", "").startswith("application/json")
                else r.text
            )
            raise RuntimeError(err or f"切换视频源失败 (HTTP {r.status_code})")

        status_data = _normalize_status(r.json(), menubar_connected=True)
        status_data.setdefault("videoSourceMode", source)
        self._last_status = status_data
        event_bus.publish("recording.state", status_data)
        return status_data

    async def pause_recording(self) -> dict[str, Any]:
        target = self._resolve_control_target()
        if target is None:
            raise RuntimeError(f"{_native_service_label()}未运行，无法暂停录制")
        client = await self._get_client(target)
        try:
            r = await client.post("/pause", timeout=10.0)
        except Exception as exc:
            raise RuntimeError(f"无法连接 {_native_service_label()} 暂停录制：{exc}")
        if r.status_code != 200:
            err = (
                r.json().get("error")
                if r.headers.get("content-type", "").startswith("application/json")
                else r.text
            )
            raise RuntimeError(err or f"暂停录制失败 (HTTP {r.status_code})")
        status_data = _normalize_status(r.json(), menubar_connected=True)
        self._last_status = status_data
        event_bus.publish("recording.state", status_data)
        return status_data

    async def resume_recording(self) -> dict[str, Any]:
        target = self._resolve_control_target()
        if target is None:
            raise RuntimeError(f"{_native_service_label()}未运行，无法恢复录制")
        client = await self._get_client(target)
        try:
            r = await client.post("/resume", timeout=10.0)
        except Exception as exc:
            raise RuntimeError(f"无法连接 {_native_service_label()} 恢复录制：{exc}")
        if r.status_code != 200:
            err = (
                r.json().get("error")
                if r.headers.get("content-type", "").startswith("application/json")
                else r.text
            )
            raise RuntimeError(err or f"恢复录制失败 (HTTP {r.status_code})")
        status_data = _normalize_status(r.json(), menubar_connected=True)
        self._last_status = status_data
        event_bus.publish("recording.state", status_data)
        return status_data

    async def start_mic_test(
        self,
        device_uid: Optional[str] = None,
        duration_sec: int = 15,
    ) -> dict[str, Any]:
        target = self._resolve_control_target()
        if target is None:
            raise RuntimeError(f"{_native_service_label()}未运行，无法启动麦克风试音")
        uid = (device_uid or "").strip() or None
        client = await self._get_client(target)
        try:
            r = await client.post(
                "/mic-test/start",
                json={"deviceUid": uid, "durationSec": max(3, min(60, int(duration_sec)))},
                timeout=10.0,
            )
        except Exception as exc:
            raise RuntimeError(f"无法连接 {_native_service_label()} 启动试音：{exc}")
        if r.status_code != 200:
            err = (
                r.json().get("error")
                if r.headers.get("content-type", "").startswith("application/json")
                else r.text
            )
            raise RuntimeError(err or f"启动试音失败 (HTTP {r.status_code})")
        return r.json()

    async def stop_mic_test(self) -> dict[str, Any]:
        target = self._resolve_control_target()
        if target is None:
            event_bus.publish("mic.test", {"active": False, "level": 0.0, "peak": 0.0, "deviceName": ""})
            return {"ok": True}
        client = await self._get_client(target)
        try:
            r = await client.post("/mic-test/stop", timeout=5.0)
            data = r.json() if r.status_code == 200 else {"ok": True}
        except Exception:
            data = {"ok": True}
        event_bus.publish("mic.test", {"active": False, "level": 0.0, "peak": 0.0, "deviceName": ""})
        return data

    async def shutdown_menubar(self) -> None:
        target = self._resolve_control_target()
        if target is None:
            return
        try:
            client = await self._get_client(target)
            await client.post("/shutdown", timeout=5.0)
        except Exception:
            pass
