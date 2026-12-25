from __future__ import annotations

import array
import asyncio
import json
import logging
import math
import re
import shutil
import sys
import time
import uuid
import warnings
from pathlib import Path
from typing import Any, Callable, Optional

from backend.config import get_ffmpeg_bin, get_ffprobe_bin, subprocess_no_window_kwargs
from backend.models import CompressionStats

logger = logging.getLogger("meetnote.compressor")

MIC_SPEECH_FLOOR_DB = -34.0
MIC_SPEECH_SNR_DB = 12.0
MIC_MIN_CONSEC_MS = 300
VAD_COMPACT_SEP_MS = 900

with warnings.catch_warnings():
    warnings.simplefilter("ignore", DeprecationWarning)
    try:
        import audioop  # type: ignore[import-not-found]
    except ImportError:
        audioop = None  # type: ignore[assignment]

ProcCallback = Callable[[asyncio.subprocess.Process], None]

_SILENCE_START_RE = re.compile(r"silence_start:\s*([-0-9.]+)")
_SILENCE_END_RE = re.compile(r"silence_end:\s*([-0-9.]+)")
_MAX_VOL_RE = re.compile(r"max_volume:\s*([-0-9.]+)\s*dB")
_MEAN_VOL_RE = re.compile(r"mean_volume:\s*([-0-9.]+)\s*dB")


def default_aac_codec() -> str:
    """Prefer Apple AudioToolbox on macOS, native FFmpeg AAC encoder on Windows/Linux."""
    return "aac_at" if sys.platform == "darwin" else "aac"


def _resolve_cmd_binary(cmd: list[str]) -> list[str]:
    if not cmd:
        return cmd
    head = cmd[0]
    if head == "ffmpeg":
        return [get_ffmpeg_bin(), *cmd[1:]]
    if head == "ffprobe":
        return [get_ffprobe_bin(), *cmd[1:]]
    return cmd


async def run_subprocess(
    cmd: list[str],
    on_proc: Optional[ProcCallback] = None,
    timeout: Optional[float] = None,
) -> tuple[int, bytes, bytes]:
    """Run an external command asynchronously with cancellable subprocess handle registration."""
    resolved_cmd = _resolve_cmd_binary(cmd)
    proc = await asyncio.create_subprocess_exec(
        *resolved_cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        **subprocess_no_window_kwargs(),
    )
    if on_proc:
        on_proc(proc)
    try:
        if timeout is not None:
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        else:
            stdout, stderr = await proc.communicate()
        return proc.returncode or 0, stdout, stderr
    except asyncio.CancelledError:
        if proc.returncode is None:
            try:
                proc.terminate()
                await asyncio.wait_for(proc.wait(), timeout=3.0)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        raise
    except asyncio.TimeoutError:
        if proc.returncode is None:
            try:
                proc.kill()
            except Exception:
                pass
        raise RuntimeError(f"子进程执行超时 ({timeout}s): {' '.join(cmd[:4])}")


def load_capture_meta(meeting_dir: Path) -> dict[str, Any]:
    p = meeting_dir / "capture_meta.json"
    if not p.exists():
        return {}
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return {}


def find_track_files(meeting_dir: Path) -> dict[str, Optional[Path]]:
    """Locate remote/mic tracks supporting both new segmented .m4a and legacy .wav."""
    remote = next(
        (meeting_dir / n for n in ("remote.m4a", "remote.wav") if (meeting_dir / n).exists()),
        None,
    )
    mic = next(
        (meeting_dir / n for n in ("mic.m4a", "mic.wav") if (meeting_dir / n).exists()),
        None,
    )
    mixed = next(
        (meeting_dir / n for n in ("mixed.m4a", "audio.m4a") if (meeting_dir / n).exists()),
        None,
    )
    return {"remote": remote, "mic": mic, "mixed": mixed}


def _parse_frame_rate(rate_str: Any) -> float:
    s = str(rate_str or "").strip()
    if not s or s in ("0/0", "N/A"):
        return 0.0
    if "/" in s:
        parts = s.split("/", 1)
        try:
            num = float(parts[0])
            den = float(parts[1])
            return num / den if den > 0 else 0.0
        except Exception:
            return 0.0
    try:
        return float(s)
    except Exception:
        return 0.0


async def probe_media(path: Path, on_proc: Optional[ProcCallback] = None) -> dict[str, Any]:
    """Async ffprobe returning duration, size, dimensions, codecs, pix_fmt, fps, time_base, and stream presence."""
    if not path or not path.exists():
        return {}
    cmd = [
        "ffprobe",
        "-v", "error",
        "-print_format", "json",
        "-show_format",
        "-show_streams",
        str(path),
    ]
    rc, stdout, _ = await run_subprocess(cmd, on_proc=on_proc, timeout=20.0)
    if rc != 0 or not stdout:
        return {}
    try:
        data = json.loads(stdout.decode("utf-8", errors="ignore"))
    except Exception:
        return {}
    fmt_dur = float(data.get("format", {}).get("duration") or 0.0)
    info: dict[str, Any] = {
        "duration": fmt_dur,
        "size": int(data.get("format", {}).get("size") or path.stat().st_size),
        "has_video": False,
        "has_audio": False,
        "width": 0,
        "height": 0,
        "video_codec": "",
        "audio_codec": "",
        "pix_fmt": "",
        "fps": 0.0,
        "time_base": "",
        "video_duration": 0.0,
        "audio_duration": 0.0,
    }
    for st in data.get("streams", []):
        ctype = st.get("codec_type")
        if ctype == "video" and not info["has_video"]:
            info["has_video"] = True
            info["width"] = int(st.get("width") or 0)
            info["height"] = int(st.get("height") or 0)
            info["video_codec"] = st.get("codec_name") or ""
            info["pix_fmt"] = st.get("pix_fmt") or ""
            info["fps"] = _parse_frame_rate(st.get("avg_frame_rate")) or _parse_frame_rate(
                st.get("r_frame_rate")
            )
            info["time_base"] = st.get("time_base") or ""
            info["video_duration"] = float(st.get("duration") or fmt_dur or 0.0)
        elif ctype == "audio" and not info["has_audio"]:
            info["has_audio"] = True
            info["audio_codec"] = st.get("codec_name") or ""
            info["audio_duration"] = float(st.get("duration") or fmt_dur or 0.0)
    return info


async def detect_audio_activity_and_vad(
    audio_path: Optional[Path],
    track_kind: Optional[str] = None,
    capture_meta: Optional[dict[str, Any]] = None,
    silence_db: float = -42.0,
    min_silence_sec: float = 1.2,
    on_proc: Optional[ProcCallback] = None,
) -> dict[str, Any]:
    """
    Fast, non-blocking speech activity + VAD interval detector.
    - For `mic` tracks: ALWAYS runs speech-band (300-3400Hz) adaptive noise-floor human speech gate
      (requires >=300ms consecutive windows >= max(-34 dBFS, p50 + 12 dB)) so ambient noise / clicks
      never trigger false mic ASR or pollute video audio mixes.
    - For `remote` tracks: reuses native Swift vDSP VAD metadata when valid, else FFmpeg silencedetect.
    """
    if not audio_path or not audio_path.exists() or audio_path.stat().st_size <= 64:
        return {
            "exists": False,
            "duration": 0.0,
            "max_volume_db": -91.0,
            "mean_volume_db": -91.0,
            "has_signal": False,
            "speech_segments": [],
        }

    # Strict speech-band adaptive noise-floor gate for mic tracks
    if track_kind == "mic":
        sb_stats, env_20ms = await analyze_mic_speech_activity(audio_path, on_proc=on_proc)
        dur = float(sb_stats.get("duration_sec") or 0.0)
        if dur <= 0.05:
            probe = await probe_media(audio_path, on_proc=on_proc)
            dur = float(probe.get("duration") or 0.0)
        return {
            "exists": True,
            "duration": round(dur, 3),
            "max_volume_db": float(sb_stats.get("max_win_db", -91.0)),
            "mean_volume_db": float(sb_stats.get("p50_db", -91.0)),
            "has_signal": bool(sb_stats.get("has_speech")),
            "speech_segments": sb_stats.get("speech_segments") or [],
            "speech_diag": sb_stats,
            "env_20ms": env_20ms,
        }

    # Fast path: reuse native Swift vDSP VAD metadata for remote track when valid
    if capture_meta and track_kind == "remote":
        has_sig_key = "remoteHasSignal"
        vad_key = "remoteVadSegments"
        peak_key = "remotePeak"
        dur_meta = float(capture_meta.get("durationSeconds") or 0.0)
        if has_sig_key in capture_meta and vad_key in capture_meta and dur_meta > 0.1:
            raw_segs = capture_meta.get(vad_key) or []
            norm_segs: list[dict[str, int]] = []
            for item in raw_segs:
                s_ms = int(item.get("startMs", item.get("start_ms", 0)))
                e_ms = int(item.get("endMs", item.get("end_ms", 0)))
                if e_ms > s_ms:
                    norm_segs.append({"start_ms": s_ms, "end_ms": e_ms})
            peak_lin = float(capture_meta.get(peak_key) or 0.0)
            peak_db = 20.0 * math.log10(max(peak_lin, 1e-5))
            has_sig = bool(norm_segs) or (bool(capture_meta.get(has_sig_key)) and peak_db > -45.0)
            if not has_sig or norm_segs:
                return {
                    "exists": True,
                    "duration": round(dur_meta, 3),
                    "max_volume_db": round(peak_db, 2),
                    "mean_volume_db": -91.0,
                    "has_signal": has_sig,
                    "speech_segments": norm_segs,
                }

    probe = await probe_media(audio_path, on_proc=on_proc)
    duration = float(probe.get("duration") or 0.0)
    if duration <= 0.05:
        return {
            "exists": True,
            "duration": 0.0,
            "max_volume_db": -91.0,
            "mean_volume_db": -91.0,
            "has_signal": False,
            "speech_segments": [],
        }

    cmd = [
        "ffmpeg", "-hide_banner", "-nostats",
        "-i", str(audio_path),
        "-af", f"silencedetect=n={silence_db:.1f}dB:d={min_silence_sec:.2f},volumedetect",
        "-f", "null", "-",
    ]
    rc, _, stderr_b = await run_subprocess(cmd, on_proc=on_proc, timeout=180.0)
    if rc != 0:
        return {
            "exists": True,
            "duration": duration,
            "max_volume_db": -91.0,
            "mean_volume_db": -91.0,
            "has_signal": False,
            "speech_segments": [],
        }

    err_txt = stderr_b.decode("utf-8", errors="ignore")
    m_max = _MAX_VOL_RE.search(err_txt)
    m_mean = _MEAN_VOL_RE.search(err_txt)
    max_db = float(m_max.group(1)) if m_max else -91.0
    mean_db = float(m_mean.group(1)) if m_mean else -91.0

    # Parse silence intervals -> invert to active speech segments
    silences: list[tuple[float, float]] = []
    cur_start: Optional[float] = None
    for line in err_txt.splitlines():
        ms = _SILENCE_START_RE.search(line)
        if ms:
            cur_start = max(0.0, float(ms.group(1)))
            continue
        me = _SILENCE_END_RE.search(line)
        if me:
            end_s = min(duration, float(me.group(1)))
            start_s = cur_start if cur_start is not None else 0.0
            silences.append((start_s, end_s))
            cur_start = None
    if cur_start is not None:
        silences.append((cur_start, duration))

    speech_segs: list[dict[str, int]] = []
    cursor = 0.0
    for s_start, s_end in sorted(silences):
        if s_start - cursor >= 0.15:
            speech_segs.append(
                {"start_ms": int(round(cursor * 1000)), "end_ms": int(round(s_start * 1000))}
            )
        cursor = max(cursor, s_end)
    if duration - cursor >= 0.15:
        speech_segs.append(
            {"start_ms": int(round(cursor * 1000)), "end_ms": int(round(duration * 1000))}
        )

    # Peak-based threshold (not global RMS) so even 2s quiet speech in a 2h meeting is preserved!
    has_signal = (max_db > -48.0) and (len(speech_segs) > 0 or max_db > -44.0)
    if has_signal and not speech_segs:
        # Very short spike (<0.15s) or non-silent full track: keep whole duration conservatively
        speech_segs = [{"start_ms": 0, "end_ms": int(round(duration * 1000))}]

    return {
        "exists": True,
        "duration": round(duration, 3),
        "max_volume_db": round(max_db, 2),
        "mean_volume_db": round(mean_db, 2),
        "has_signal": has_signal,
        "speech_segments": speech_segs,
    }


async def _extract_frame_rms_envelope(
    audio_path: Path,
    frame_ms: int = 20,
    sample_rate: int = 8000,
    speech_band: bool = True,
    on_proc: Optional[ProcCallback] = None,
) -> list[float]:
    """Decode audio to lightweight mono PCM16 (optionally 300-3400Hz speech-band filtered) and compute 20ms frame RMS."""
    cmd = [
        "ffmpeg", "-hide_banner", "-loglevel", "error",
        "-i", str(audio_path),
        "-vn",
    ]
    if speech_band:
        cmd += ["-af", "highpass=f=300,lowpass=f=3400"]
    cmd += [
        "-ac", "1", "-ar", str(sample_rate),
        "-f", "s16le", "-",
    ]
    rc, stdout, _ = await run_subprocess(cmd, on_proc=on_proc, timeout=120.0)
    if rc != 0 or not stdout:
        return []

    frame_samples = max(1, int(sample_rate * frame_ms / 1000))
    frame_bytes = frame_samples * 2
    n_frames = len(stdout) // frame_bytes
    env: list[float] = [0.0] * n_frames

    if audioop is not None:
        mv = memoryview(stdout)
        for i in range(n_frames):
            off = i * frame_bytes
            env[i] = audioop.rms(mv[off : off + frame_bytes], 2) / 32768.0
    else:
        arr = array.array("h")
        arr.frombytes(stdout[: n_frames * frame_bytes])
        for i in range(n_frames):
            seg = arr[i * frame_samples : (i + 1) * frame_samples]
            env[i] = math.sqrt(sum(x * x for x in seg) / frame_samples) / 32768.0
    return env


def _percentile(sorted_vals: list[float], q: float) -> float:
    if not sorted_vals:
        return -91.0
    idx = min(len(sorted_vals) - 1, max(0, int(len(sorted_vals) * q)))
    return sorted_vals[idx]


def compute_speech_band_activity(
    env_20ms: list[float],
    frame_ms: int = 20,
    min_floor_db: float = MIC_SPEECH_FLOOR_DB,
    snr_db: float = MIC_SPEECH_SNR_DB,
    min_consec_ms: int = MIC_MIN_CONSEC_MS,
    pad_ms: int = 350,
    merge_gap_ms: int = 800,
) -> dict[str, Any]:
    """
    Speech-band (300-3400Hz) adaptive noise-floor human speech detector over 100ms windows.
    - Computes real noise floor median `p50` (falling back to `p15` on continuous-speech tracks where >50% is speech).
    - Requires >= `min_consec_ms` (300ms = 3 consecutive 100ms windows) with energy >= max(-34 dBFS, floor + 12 dB).
    """
    if not env_20ms:
        return {
            "has_speech": False,
            "noise_floor_db": -91.0,
            "p50_db": -91.0,
            "p15_db": -91.0,
            "threshold_db": min_floor_db,
            "threshold_lin": 10.0 ** (min_floor_db / 20.0),
            "max_win_db": -91.0,
            "active_windows_100ms": 0,
            "max_consec_ms": 0,
            "speech_segments": [],
            "duration_sec": 0.0,
        }

    win_frames = max(1, int(round(100.0 / max(1, frame_ms))))
    win_ms = win_frames * frame_ms
    n_wins = len(env_20ms) // win_frames
    if n_wins == 0:
        r = math.sqrt(sum(x * x for x in env_20ms) / len(env_20ms))
        win_dbs = [20.0 * math.log10(max(r, 1e-6))]
    else:
        win_dbs = []
        for w in range(n_wins):
            chunk = env_20ms[w * win_frames : (w + 1) * win_frames]
            r = math.sqrt(sum(x * x for x in chunk) / win_frames)
            win_dbs.append(20.0 * math.log10(max(r, 1e-6)))

    sorted_dbs = sorted(win_dbs)
    p15_db = _percentile(sorted_dbs, 0.15)
    p50_db = _percentile(sorted_dbs, 0.50)

    # Guard against >50% continuous-speech recordings/short clips inflating p50 above real noise floor
    noise_floor_db = p50_db
    if p50_db > -36.0 and p15_db < (p50_db - 6.0):
        noise_floor_db = p15_db
    elif len(win_dbs) < 150 and p50_db >= min_floor_db:
        noise_floor_db = min(p15_db, -46.0)

    threshold_db = max(min_floor_db, noise_floor_db + snr_db)
    threshold_lin = 10.0 ** (threshold_db / 20.0)
    min_consec_wins = max(1, int(math.ceil(min_consec_ms / float(win_ms))))

    raw_runs: list[tuple[int, int]] = []
    run_start = -1
    active_count = 0
    best_run = 0
    for idx, db in enumerate(win_dbs):
        if db >= threshold_db:
            active_count += 1
            if run_start < 0:
                run_start = idx
        else:
            if run_start >= 0:
                run_len = idx - run_start
                if run_len > best_run:
                    best_run = run_len
                if run_len >= min_consec_wins:
                    raw_runs.append((run_start * win_ms, idx * win_ms))
                run_start = -1
    if run_start >= 0:
        run_len = len(win_dbs) - run_start
        if run_len > best_run:
            best_run = run_len
        if run_len >= min_consec_wins:
            raw_runs.append((run_start * win_ms, len(win_dbs) * win_ms))

    total_ms = len(env_20ms) * frame_ms
    merged: list[dict[str, int]] = []
    for s_ms, e_ms in raw_runs:
        ps = max(0, s_ms - pad_ms)
        pe = min(total_ms, e_ms + pad_ms)
        if merged and ps - merged[-1]["end_ms"] <= merge_gap_ms:
            merged[-1]["end_ms"] = max(merged[-1]["end_ms"], pe)
        else:
            merged.append({"start_ms": ps, "end_ms": pe})

    return {
        "has_speech": len(merged) > 0,
        "noise_floor_db": round(noise_floor_db, 2),
        "p50_db": round(p50_db, 2),
        "p15_db": round(p15_db, 2),
        "threshold_db": round(threshold_db, 2),
        "threshold_lin": threshold_lin,
        "max_win_db": round(max(win_dbs) if win_dbs else -91.0, 2),
        "active_windows_100ms": active_count,
        "max_consec_ms": best_run * win_ms,
        "speech_segments": merged,
        "duration_sec": round(total_ms / 1000.0, 3),
    }


async def analyze_mic_speech_activity(
    audio_path: Path,
    on_proc: Optional[ProcCallback] = None,
) -> tuple[dict[str, Any], list[float]]:
    """Decode mic track through 300-3400Hz speech-band filter and run adaptive noise-floor human speech gate."""
    t0 = time.monotonic()
    env_20ms = await _extract_frame_rms_envelope(
        audio_path,
        frame_ms=20,
        sample_rate=8000,
        speech_band=True,
        on_proc=on_proc,
    )
    stats = compute_speech_band_activity(env_20ms, frame_ms=20)
    logger.info(
        "mic_speech_gate path=%s dur=%.1fs has_speech=%s segs=%d p50=%.1fdB floor=%.1fdB thr=%.1fdB max=%.1fdB max_consec=%dms elapsed=%.2fs",
        audio_path.name,
        stats["duration_sec"],
        stats["has_speech"],
        len(stats["speech_segments"]),
        stats["p50_db"],
        stats["noise_floor_db"],
        stats["threshold_db"],
        stats["max_win_db"],
        stats["max_consec_ms"],
        time.monotonic() - t0,
    )
    return stats, env_20ms


def verify_mic_segment_energy(
    begin_ms: int,
    end_ms: int,
    mic_env_20ms: list[float],
    threshold_lin: float,
    frame_ms: int = 20,
) -> tuple[bool, float]:
    """
    Post-ASR per-segment speech-band energy verification against real mic.m4a envelope.
    Returns (passed, max_100ms_db). Drops ASR hallucinations on low-energy ambient noise/clicks.
    """
    if not mic_env_20ms:
        return True, -91.0
    win_frames = max(1, int(round(100.0 / max(1, frame_ms))))
    pad_frames = max(1, int(round(100.0 / max(1, frame_ms))))
    f_start = max(0, int(begin_ms // frame_ms) - pad_frames)
    f_end = min(len(mic_env_20ms), int(math.ceil(end_ms / float(frame_ms))) + pad_frames)
    if f_end <= f_start:
        return False, -91.0

    slice_env = mic_env_20ms[f_start:f_end]
    # Evaluate sliding 100ms RMS windows across the utterance span
    max_rms = 0.0
    active_100ms = 0
    if len(slice_env) < win_frames:
        r = math.sqrt(sum(x * x for x in slice_env) / len(slice_env))
        max_rms = r
        if r >= threshold_lin:
            active_100ms = 1
    else:
        for i in range(0, len(slice_env) - win_frames + 1, win_frames):
            chunk = slice_env[i : i + win_frames]
            r = math.sqrt(sum(x * x for x in chunk) / win_frames)
            if r > max_rms:
                max_rms = r
            if r >= threshold_lin:
                active_100ms += 1

    max_db = 20.0 * math.log10(max(max_rms, 1e-6))
    seg_dur_ms = max(100, end_ms - begin_ms)
    # Require >= 2 active 100ms windows for segments >= 500ms, else >= 1 active 100ms window
    min_wins = 2 if seg_dur_ms >= 500 else 1
    return (max_rms >= threshold_lin and active_100ms >= min_wins), round(max_db, 2)


def compute_echo_gated_mic_intervals(
    remote_env: list[float],
    mic_env: list[float],
    frame_ms: int = 20,
    speech_thresh: Optional[float] = None,
    pad_ms: int = 350,
    merge_gap_ms: int = 800,
    min_consec_ms: int = MIC_MIN_CONSEC_MS,
) -> tuple[list[dict[str, int]], dict[str, Any]]:
    """
    Non-destructive [-500ms, +800ms] lag cross-correlation + energy-ratio echo gate + adaptive speech-band VAD.
    - Detects speakerphone bleed in mic track without damaging original mic.m4a,
      while preserving genuine close-talk double-talk backchannels.
    - Even when echo_detected=False, outputs clean adaptive noise-floor filtered intervals (>=300ms consecutive).
    """
    n_mic = len(mic_env)
    n_rem = len(remote_env)
    if n_mic == 0:
        return [], {
            "lag_ms": 0,
            "bleed_corr": 0.0,
            "bleed_gain": 0.0,
            "echo_detected": False,
            "gated_frames": 0,
            "noise_floor_db": -91.0,
            "threshold_db": MIC_SPEECH_FLOOR_DB,
            "has_speech": False,
        }

    sb = compute_speech_band_activity(
        mic_env,
        frame_ms=frame_ms,
        min_consec_ms=min_consec_ms,
        pad_ms=pad_ms,
        merge_gap_ms=merge_gap_ms,
    )
    eff_thresh = float(speech_thresh) if speech_thresh is not None else float(sb["threshold_lin"])
    eff_thresh_db = 20.0 * math.log10(max(eff_thresh, 1e-6))

    n = min(n_mic, n_rem)
    min_lag_frames = -max(1, int(500 / frame_ms))  # -500ms -> -25 frames
    max_lag_frames = max(1, int(800 / frame_ms))   # +800ms -> +40 frames
    best_lag = 0
    best_corr = 0.0

    # Estimate speaker-to-mic acoustic lag via normalized cross-correlation over [-500ms, +800ms]
    # Anchor strictly on remote speech + onset/offset transition edges (never silent-remote user turns!)
    # so loud close-talk user speech during remote silence cannot swamp m_norm and hide real echo!
    if n_rem > 0 and n > (max_lag_frames - min_lag_frames) + 25:
        i_lo = max(0, -min_lag_frames)
        i_hi = min(n_rem, n_mic - max_lag_frames)
        if i_hi > i_lo + 20:
            rem_act_thresh = 0.010
            margin_f = 15
            active_indices: list[int] = []
            last_active = -999
            for i in range(i_lo, i_hi):
                if remote_env[i] > rem_act_thresh:
                    last_active = i
                if i - last_active <= margin_f:
                    active_indices.append(i)
            if active_indices:
                idx_set = set(active_indices)
                for i in list(active_indices):
                    for back in range(1, margin_f + 1):
                        if i - back >= i_lo:
                            idx_set.add(i - back)
                active_indices = sorted(idx_set)
            if len(active_indices) > 4000:
                step = len(active_indices) // 4000
                active_indices = active_indices[::step]
            if len(active_indices) >= 20:
                r_vals = [remote_env[i] for i in active_indices]
                r_mean = sum(r_vals) / len(r_vals)
                r_centered = [v - r_mean for v in r_vals]
                r_norm = math.sqrt(sum(v * v for v in r_centered))
                if r_norm > 1e-6:
                    for lag in range(min_lag_frames, max_lag_frames + 1):
                        raw_m = [mic_env[i + lag] for i in active_indices]
                        # Winsorize top 5% mic outliers (double-talk close-talk peaks) so echo peak stays crisp
                        m_cap = _percentile(sorted(raw_m), 0.95)
                        m_vals = [min(v, m_cap) for v in raw_m] if m_cap > 0 else raw_m
                        m_mean = sum(m_vals) / len(m_vals)
                        m_centered = [v - m_mean for v in m_vals]
                        m_norm = math.sqrt(sum(v * v for v in m_centered))
                        if m_norm > 1e-6:
                            corr = sum(a * b for a, b in zip(r_centered, m_centered)) / (r_norm * m_norm)
                            if corr > best_corr:
                                best_corr = corr
                                best_lag = lag

    # Estimate typical bleed gain ratio (lower 45th percentile when remote is loud so double-talk won't skew)
    bleed_gain = 0.0
    echo_detected = best_corr >= 0.42
    if echo_detected:
        r_start = max(0, -best_lag)
        r_end = min(n_rem, n_mic - best_lag)
        ratios = sorted(
            mic_env[i + best_lag] / remote_env[i]
            for i in range(r_start, r_end)
            if remote_env[i] > 0.012 and mic_env[i + best_lag] > 0.002
        )
        if len(ratios) >= 15:
            bleed_gain = min(ratios[int(len(ratios) * 0.45)], 1.2)
        else:
            echo_detected = False

    # Build gated 20ms mic envelope (zero out frames explained by acoustic bleed)
    gated_env = list(mic_env)
    gated_frames = 0
    if echo_detected and n_rem > 0:
        for t in range(n_mic):
            m = mic_env[t]
            if m <= eff_thresh * 0.5:
                continue
            r_idx = t - best_lag
            if 0 <= r_idx < n_rem:
                r_local = max(
                    remote_env[r_idx],
                    remote_env[max(0, r_idx - 1)],
                    remote_env[min(n_rem - 1, r_idx + 1)],
                )
                if r_local > 0.008:
                    expected_bleed = r_local * bleed_gain
                    # Genuine user close-talk double-talk rises well above expected bleed
                    if m <= max(expected_bleed * 1.85, eff_thresh * 1.2):
                        gated_env[t] = 0.0
                        gated_frames += 1

    # Convert surviving 20ms frames into 100ms sustained speech-band intervals (>= min_consec_ms)
    win_frames = max(1, int(round(100.0 / max(1, frame_ms))))
    win_ms = win_frames * frame_ms
    n_wins = n_mic // win_frames
    min_consec_wins = max(1, int(math.ceil(min_consec_ms / float(win_ms))))

    raw_runs: list[tuple[int, int]] = []
    run_start = -1
    for w in range(n_wins):
        chunk = gated_env[w * win_frames : (w + 1) * win_frames]
        w_rms = math.sqrt(sum(x * x for x in chunk) / win_frames)
        if w_rms >= eff_thresh:
            if run_start < 0:
                run_start = w
        else:
            if run_start >= 0:
                if (w - run_start) >= min_consec_wins:
                    raw_runs.append((run_start * win_ms, w * win_ms))
                run_start = -1
    if run_start >= 0 and (n_wins - run_start) >= min_consec_wins:
        raw_runs.append((run_start * win_ms, n_wins * win_ms))

    total_ms = n_mic * frame_ms
    merged: list[dict[str, int]] = []
    for s_ms, e_ms in raw_runs:
        ps = max(0, s_ms - pad_ms)
        pe = min(total_ms, e_ms + pad_ms)
        if merged and ps - merged[-1]["end_ms"] <= merge_gap_ms:
            merged[-1]["end_ms"] = max(merged[-1]["end_ms"], pe)
        else:
            merged.append({"start_ms": ps, "end_ms": pe})

    return merged, {
        "lag_ms": best_lag * frame_ms,
        "bleed_corr": round(best_corr, 3),
        "bleed_gain": round(bleed_gain, 3),
        "echo_detected": echo_detected,
        "gated_frames": gated_frames,
        "noise_floor_db": sb["noise_floor_db"],
        "threshold_db": round(eff_thresh_db, 2),
        "has_speech": len(merged) > 0,
    }


def remap_compact_ms(
    compact_ms: int,
    timeline_map: list[tuple[int, int, int]],
    is_end: bool = False,
) -> int:
    """
    Map timestamp in VAD-compacted audio back to original meeting timeline with <20ms precision.
    timeline_map entries: (compact_start_ms, compact_end_ms, orig_start_ms) in strictly ascending order.
    If `compact_ms` falls in a silent separator gap `(c_end_i, c_start_{i+1})`:
    - `is_end=True`  clamps to previous entry's original end `orig_end_i`
    - `is_end=False` clamps to next entry's original start `orig_start_{i+1}`
    NEVER falls through to `timeline_map[-1]`!
    """
    if not timeline_map:
        return max(0, compact_ms)
    if compact_ms <= timeline_map[0][0]:
        return timeline_map[0][2]

    for idx, (c_start, c_end, o_start) in enumerate(timeline_map):
        if c_start <= compact_ms <= c_end:
            return o_start + (compact_ms - c_start)
        if compact_ms < c_start:
            # Landed in the silent separator gap between entry[idx - 1] and entry[idx]
            if is_end and idx > 0:
                prev_cs, prev_ce, prev_os = timeline_map[idx - 1]
                return prev_os + max(0, prev_ce - prev_cs)
            return o_start

    last_cs, last_ce, last_os = timeline_map[-1]
    return last_os + max(0, last_ce - last_cs)


def find_compact_entry_index(
    compact_ms: int,
    timeline_map: list[tuple[int, int, int]],
    is_end: bool = False,
) -> int:
    """Return the owning timeline_map index for a compact timestamp (respecting gap clamping direction)."""
    if not timeline_map:
        return -1
    if compact_ms <= timeline_map[0][0]:
        return 0
    for idx, (c_start, c_end, _) in enumerate(timeline_map):
        if c_start <= compact_ms <= c_end:
            return idx
        if compact_ms < c_start:
            if is_end and idx > 0:
                return idx - 1
            return idx
    return len(timeline_map) - 1


async def prepare_vad_compacted_audio(
    mic_path: Path,
    remote_path: Optional[Path],
    out_m4a: Path,
    base_vad_segments: Optional[list[dict[str, int]]] = None,
    total_duration_sec: float = 0.0,
    mic_env: Optional[list[float]] = None,
    on_proc: Optional[ProcCallback] = None,
) -> tuple[Path, list[tuple[int, int, int]], dict[str, Any]]:
    """
    Prepare non-destructive echo-gated & adaptive speech-band VAD-compacted mic audio for DashScope ASR.
    Returns (audio_path_to_upload, timeline_map, diagnostics).
    - Always runs speech-band adaptive noise-floor filtering (+ [-500ms, +800ms] echo gate when remote exists),
      never falling back to raw noisy VAD clicks when echo_detected=False.
    - Uses 900ms silent separators between disjoint cuts to prevent ASR cross-cut sentence gluing.
    """
    t0 = time.monotonic()
    intervals: list[dict[str, int]] = []
    diag: dict[str, Any] = {"compacted": False, "echo_gate": {}}

    # Extract 300-3400Hz speech-band 20ms envelopes (reusing precomputed mic_env when available)
    if mic_path.exists():
        if mic_env is not None:
            m_env = mic_env
            r_env = (
                await _extract_frame_rms_envelope(remote_path, frame_ms=20, sample_rate=8000, speech_band=True, on_proc=on_proc)
                if (remote_path and remote_path.exists())
                else []
            )
        elif remote_path and remote_path.exists():
            r_env, m_env = await asyncio.gather(
                _extract_frame_rms_envelope(remote_path, frame_ms=20, sample_rate=8000, speech_band=True, on_proc=on_proc),
                _extract_frame_rms_envelope(mic_path, frame_ms=20, sample_rate=8000, speech_band=True, on_proc=on_proc),
            )
        else:
            r_env = []
            m_env = await _extract_frame_rms_envelope(mic_path, frame_ms=20, sample_rate=8000, speech_band=True, on_proc=on_proc)

        if m_env:
            gated_intervals, gate_diag = compute_echo_gated_mic_intervals(r_env, m_env)
            diag["echo_gate"] = gate_diag
            intervals = gated_intervals
        else:
            intervals = list(base_vad_segments or [])
    else:
        intervals = list(base_vad_segments or [])

    if not intervals:
        if diag.get("echo_gate", {}).get("echo_detected"):
            diag["all_bleed"] = True
        diag["no_speech"] = True
        logger.info(
            "mic_vad_compact skipped (no valid human speech): mic=%s echo_gate=%s elapsed=%.2fs",
            mic_path.name,
            diag.get("echo_gate"),
            time.monotonic() - t0,
        )
        return mic_path, [], diag

    total_ms = int(round(total_duration_sec * 1000)) if total_duration_sec > 0 else intervals[-1]["end_ms"]
    active_ms = sum(max(0, seg["end_ms"] - seg["start_ms"]) for seg in intervals)
    diag["orig_ms"] = total_ms
    diag["active_ms"] = active_ms

    # If user spoke >= 75% of meeting or meeting < 15s and no echo gating needed, skip compaction
    if total_ms < 15_000 and not diag.get("echo_gate", {}).get("echo_detected"):
        return mic_path, [], diag
    if total_ms > 0 and (active_ms / float(total_ms)) >= 0.75 and not diag.get("echo_gate", {}).get("echo_detected"):
        return mic_path, [], diag

    # Normalize & merge nearby intervals
    merged: list[dict[str, int]] = []
    for seg in sorted(intervals, key=lambda x: x["start_ms"]):
        s = max(0, int(seg["start_ms"]))
        e = max(s + 100, int(seg["end_ms"]))
        if merged and s - merged[-1]["end_ms"] <= 600:
            merged[-1]["end_ms"] = max(merged[-1]["end_ms"], e)
        else:
            merged.append({"start_ms": s, "end_ms": e})

    # Insert 900ms silent separator between disjoint cuts so ASR never glues distinct utterances
    sep_ms = VAD_COMPACT_SEP_MS
    timeline_map: list[tuple[int, int, int]] = []
    compact_cursor = 0

    # Use filter_complex_script file to safely support hundreds of VAD intervals without argv limits
    filter_parts: list[str] = []
    concat_inputs: list[str] = []
    for idx, seg in enumerate(merged):
        s_sec = seg["start_ms"] / 1000.0
        e_sec = seg["end_ms"] / 1000.0
        dur_ms = seg["end_ms"] - seg["start_ms"]
        filter_parts.append(
            f"[0:a]atrim=start={s_sec:.3f}:end={e_sec:.3f},asetpts=PTS-STARTPTS,apad=pad_dur={sep_ms/1000.0:.3f}[s{idx}]"
        )
        concat_inputs.append(f"[s{idx}]")
        timeline_map.append((compact_cursor, compact_cursor + dur_ms, seg["start_ms"]))
        compact_cursor += dur_ms + sep_ms

    filter_parts.append(f"{''.join(concat_inputs)}concat=n={len(merged)}:v=0:a=1[aout]")
    script_path = out_m4a.with_suffix(".filter.txt")
    try:
        script_path.write_text(";\n".join(filter_parts), encoding="utf-8")
        aac_codec = default_aac_codec()
        cmd = [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-i", str(mic_path),
            "-filter_complex_script", str(script_path),
            "-map", "[aout]",
            "-ac", "1", "-ar", "16000",
            "-c:a", aac_codec, "-b:a", "32k",
            "-movflags", "+faststart",
            str(out_m4a),
        ]
        rc, _, stderr = await run_subprocess(cmd, on_proc=on_proc, timeout=180.0)
        if rc != 0:
            if aac_codec != "aac":
                cmd_fb = [c if c != aac_codec else "aac" for c in cmd]
                rc, _, stderr = await run_subprocess(cmd_fb, on_proc=on_proc, timeout=180.0)
            if rc != 0:
                raise RuntimeError(f"VAD 裁剪编码失败: {stderr.decode('utf-8', errors='ignore')[:300]}")
        diag["compacted"] = True
        diag["compact_ms"] = compact_cursor
        diag["sep_ms"] = sep_ms
        diag["segments_kept"] = len(merged)
        logger.info(
            "mic_vad_compact done: segs=%d orig_ms=%d active_ms=%d compact_ms=%d echo=%s elapsed=%.2fs",
            len(merged),
            total_ms,
            active_ms,
            compact_cursor,
            diag.get("echo_gate"),
            time.monotonic() - t0,
        )
        return out_m4a, timeline_map, diag
    finally:
        try:
            if script_path.exists():
                script_path.unlink()
        except Exception:
            pass


def _build_mix_filter_args(
    remote_path: Optional[Path],
    mic_path: Optional[Path],
    rem_has_sig: bool,
    mic_has_sig: bool,
    input_offset: int = 0,
) -> tuple[list[str], list[str], str]:
    """Build balanced non-echo-amplifying audio mix arguments."""
    inputs: list[str] = []
    if remote_path and mic_path:
        inputs = ["-i", str(remote_path), "-i", str(mic_path)]
        i0, i1 = input_offset, input_offset + 1
        if rem_has_sig and mic_has_sig:
            # Gentle highpass + limiter without aggressive dynaudnorm gain-pumping on silence/bleed
            fgraph = (
                f"[{i0}:a]aresample=24000,highpass=f=80[r];"
                f"[{i1}:a]aresample=24000,highpass=f=80[m];"
                f"[r][m]amix=inputs=2:duration=longest:normalize=0,alimiter=limit=0.95[aout]"
            )
            return inputs, ["-filter_complex", fgraph], "[aout]"
        if rem_has_sig:
            return inputs, ["-filter_complex", f"[{i0}:a]aresample=24000,highpass=f=80[aout]"], "[aout]"
        if mic_has_sig:
            return inputs, ["-filter_complex", f"[{i1}:a]aresample=24000,highpass=f=80[aout]"], "[aout]"
        return inputs, ["-filter_complex", f"[{i0}:a][{i1}:a]amix=inputs=2:duration=longest:normalize=0[aout]"], "[aout]"

    single = remote_path or mic_path
    if single:
        inputs = ["-i", str(single)]
        return inputs, ["-af", "aresample=24000,highpass=f=80"], f"{input_offset}:a:0"
    return [], [], ""


async def fast_remux_playable_mp4(
    meeting_dir: Path,
    imported_source: Optional[Path] = None,
    capture_meta: Optional[dict[str, Any]] = None,
    on_proc: Optional[ProcCallback] = None,
) -> CompressionStats:
    """
    Zero-wait (<0.5s) playable MP4 muxer.
    Stream-copies Stage-1 HEVC video (-c:v copy, ZERO video re-encoding!) and muxes dual audio
    directly into recording.mp4 (+faststart). No redundant permanent mixed.m4a for video meetings!
    """
    t0 = time.monotonic()
    aac_codec = default_aac_codec()
    raw_video = imported_source if imported_source else (meeting_dir / "raw_video.mp4")
    tracks = find_track_files(meeting_dir)
    remote_audio = tracks["remote"]
    mic_audio = tracks["mic"]
    final_mp4 = meeting_dir / "recording.mp4"
    tmp_mp4 = meeting_dir / f"recording.remux.{uuid.uuid4().hex[:8]}.tmp.mp4"
    mixed_m4a = meeting_dir / "mixed.m4a"
    if not imported_source and not raw_video.exists() and final_mp4.exists():
        # Resilient fallback if native capture wrote video directly to recording.mp4 without audio
        raw_video = final_mp4

    raw_bytes = (
        (raw_video.stat().st_size if raw_video and raw_video.exists() else 0)
        + (remote_audio.stat().st_size if remote_audio and remote_audio.exists() else 0)
        + (mic_audio.stat().st_size if mic_audio and mic_audio.exists() else 0)
    )

    if imported_source and imported_source.exists():
        src_probe = await probe_media(imported_source, on_proc=on_proc)
        if not src_probe.get("has_video"):
            # Audio-only import: convert to single 48k mono m4a
            if src_probe.get("has_audio"):
                cmd = [
                    "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                    "-i", str(imported_source),
                    "-vn", "-c:a", aac_codec, "-b:a", "48k", "-ac", "1", "-ar", "24000",
                    "-movflags", "+faststart",
                    str(mixed_m4a),
                ]
                rc, _, err = await run_subprocess(cmd, on_proc=on_proc, timeout=180.0)
                if rc != 0 and aac_codec != "aac":
                    cmd_fb = [c if c != aac_codec else "aac" for c in cmd]
                    rc, _, err = await run_subprocess(cmd_fb, on_proc=on_proc, timeout=180.0)
                if rc != 0:
                    raise RuntimeError(f"导入音频转码失败: {err.decode('utf-8', errors='ignore')[:240]}")
            return CompressionStats(
                preset="audio_only",
                codec=src_probe.get("audio_codec", "aac"),
                raw_bytes=raw_bytes,
                final_bytes=mixed_m4a.stat().st_size if mixed_m4a.exists() else raw_bytes,
                saved_percent=0.0,
                encode_seconds=round(time.monotonic() - t0, 2),
                duration_seconds=round(float(src_probe.get("duration") or 0.0), 2),
            )

        # Video import: fast remux copy when mp4-compatible codec, else keep fast playable copy
        vcodec = (src_probe.get("video_codec") or "").lower()
        can_copy_v = vcodec in ("h264", "hevc", "av1")
        cmd = [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-i", str(imported_source),
            "-map", "0:v:0",
        ]
        if src_probe.get("has_audio"):
            cmd += ["-map", "0:a:0", "-c:a", aac_codec, "-b:a", "48k", "-ac", "1", "-ar", "24000"]
        if can_copy_v:
            cmd += ["-c:v", "copy"]
            if vcodec == "hevc":
                cmd += ["-tag:v", "hvc1"]
        elif sys.platform == "darwin":
            cmd += ["-c:v", "hevc_videotoolbox", "-q:v", "55", "-tag:v", "hvc1", "-pix_fmt", "yuv420p"]
        else:
            cmd += ["-c:v", "libx264", "-crf", "23", "-preset", "veryfast", "-pix_fmt", "yuv420p"]
        cmd += ["-movflags", "+faststart", str(tmp_mp4)]
        rc, _, err = await run_subprocess(cmd, on_proc=on_proc, timeout=300.0)
        if rc != 0 and aac_codec != "aac":
            cmd_fb = [c if c != aac_codec else "aac" for c in cmd]
            rc, _, err = await run_subprocess(cmd_fb, on_proc=on_proc, timeout=300.0)
        if rc != 0:
            raise RuntimeError(f"导入视频封装失败: {err.decode('utf-8', errors='ignore')[:300]}")
        tmp_mp4.replace(final_mp4)
        fp = await probe_media(final_mp4, on_proc=on_proc)
        final_bytes = final_mp4.stat().st_size
        return CompressionStats(
            preset="instant_remux",
            codec=f"{vcodec.upper() or 'HEVC'} (快速封装)",
            raw_bytes=raw_bytes,
            final_bytes=final_bytes,
            saved_percent=round(max(0.0, (1.0 - final_bytes / max(1, raw_bytes)) * 100.0), 1),
            encode_seconds=round(time.monotonic() - t0, 2),
            width=fp.get("width", 0),
            height=fp.get("height", 0),
            duration_seconds=round(float(fp.get("duration") or src_probe.get("duration") or 0.0), 2),
        )

    # Native recording path
    rem_info, mic_info = await asyncio.gather(
        detect_audio_activity_and_vad(remote_audio, "remote", capture_meta, on_proc=on_proc),
        detect_audio_activity_and_vad(mic_audio, "mic", capture_meta, on_proc=on_proc),
    )
    rem_ok = rem_info["exists"] and rem_info["duration"] > 0.05
    mic_ok = mic_info["exists"] and mic_info["duration"] > 0.05

    src_probe = await probe_media(raw_video, on_proc=on_proc) if raw_video.exists() else {}
    if not src_probe.get("has_video"):
        # Audio-only recording fallback
        if rem_ok or mic_ok:
            in_args, flt_args, amap = _build_mix_filter_args(
                remote_audio if rem_ok else None,
                mic_audio if mic_ok else None,
                rem_info["has_signal"],
                mic_info["has_signal"],
                input_offset=0,
            )
            cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", *in_args, *flt_args, "-map", amap]
            cmd += ["-c:a", aac_codec, "-b:a", "48k", "-ac", "1", "-ar", "24000", "-movflags", "+faststart", str(mixed_m4a)]
            rc, _, _ = await run_subprocess(cmd, on_proc=on_proc, timeout=180.0)
            if rc != 0 and aac_codec != "aac":
                cmd_fb = [c if c != aac_codec else "aac" for c in cmd]
                await run_subprocess(cmd_fb, on_proc=on_proc, timeout=180.0)
        mp = await probe_media(mixed_m4a, on_proc=on_proc) if mixed_m4a.exists() else {}
        return CompressionStats(
            preset="audio_only",
            codec="AAC",
            raw_bytes=raw_bytes,
            final_bytes=mixed_m4a.stat().st_size if mixed_m4a.exists() else 0,
            saved_percent=0.0,
            encode_seconds=round(time.monotonic() - t0, 2),
            duration_seconds=round(float(mp.get("duration") or 0.0), 2),
        )

    # Video + dual audio instant stream-copy remux (<0.5s!)
    cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-i", str(raw_video)]
    if rem_ok or mic_ok:
        in_args, flt_args, amap = _build_mix_filter_args(
            remote_audio if rem_ok else None,
            mic_audio if mic_ok else None,
            rem_info["has_signal"],
            mic_info["has_signal"],
            input_offset=1,
        )
        cmd += in_args + flt_args + ["-map", "0:v:0", "-map", amap]
        cmd += ["-c:v", "copy"]
        if (src_probe.get("video_codec") or "").lower() == "hevc":
            cmd += ["-tag:v", "hvc1"]
        cmd += ["-c:a", aac_codec, "-b:a", "48k", "-ac", "1", "-ar", "24000"]
    else:
        cmd += ["-map", "0:v:0", "-c:v", "copy"]
        if (src_probe.get("video_codec") or "").lower() == "hevc":
            cmd += ["-tag:v", "hvc1"]

    cmd += ["-movflags", "+faststart", str(tmp_mp4)]
    rc, _, err = await run_subprocess(cmd, on_proc=on_proc, timeout=180.0)
    if rc != 0 and aac_codec != "aac":
        cmd_fb = [c if c != aac_codec else "aac" for c in cmd]
        rc, _, err = await run_subprocess(cmd_fb, on_proc=on_proc, timeout=180.0)
    if rc != 0:
        raise RuntimeError(f"快速无损封装失败: {err.decode('utf-8', errors='ignore')[:300]}")

    tmp_mp4.replace(final_mp4)
    fp = await probe_media(final_mp4, on_proc=on_proc)
    final_bytes = final_mp4.stat().st_size
    saved_pct = round(max(0.0, (1.0 - final_bytes / max(1, raw_bytes)) * 100.0), 1) if raw_bytes > 0 else 0.0
    elapsed = round(time.monotonic() - t0, 2)
    logger.info(
        "fast_remux done: meeting=%s rem_sig=%s mic_sig=%s bytes=%d raw=%d dur=%.1fs elapsed=%.2fs",
        meeting_dir.name,
        rem_info["has_signal"],
        mic_info["has_signal"],
        final_bytes,
        raw_bytes,
        float(fp.get("duration") or src_probe.get("duration") or 0.0),
        elapsed,
    )
    actual_vcodec = (fp.get("video_codec") or src_probe.get("video_codec") or "hevc").lower()
    codec_str = "H.264 (零等待直出)" if actual_vcodec == "h264" else "HEVC (零等待直出)"
    return CompressionStats(
        preset="instant_remux",
        codec=codec_str,
        raw_bytes=raw_bytes,
        final_bytes=final_bytes,
        saved_percent=saved_pct,
        encode_seconds=elapsed,
        width=fp.get("width", 0),
        height=fp.get("height", 0),
        duration_seconds=round(float(fp.get("duration") or src_probe.get("duration") or 0.0), 2),
    )


async def archive_video_background(
    meeting_dir: Path,
    preset: str = "av1_ultra",
    max_width: int = 1920,
    max_height: int = 1080,
    raw_bytes_baseline: int = 0,
    on_proc: Optional[ProcCallback] = None,
) -> CompressionStats:
    """
    Non-blocking background archival compression.
    - hevc_fast: already instant-remuxed HEVC, zero destructive re-encoding!
    - av1_ultra: SVT-AV1 with scm=1 (Screen Content Mode) + forced <=10s keyframes + tightened mpdecimate.
    - hevc_balanced: x265 CRF 28 + forced <=10s keyframes.
    """
    t0 = time.monotonic()
    final_mp4 = meeting_dir / "recording.mp4"
    if not final_mp4.exists():
        raise RuntimeError("未找到可归档的 recording.mp4")

    src_probe = await probe_media(final_mp4, on_proc=on_proc)
    orig_size = final_mp4.stat().st_size
    baseline = raw_bytes_baseline or orig_size

    if preset == "hevc_fast":
        return CompressionStats(
            preset="hevc_fast",
            codec="HEVC (硬件直出无损封装)",
            raw_bytes=baseline,
            final_bytes=orig_size,
            saved_percent=round(max(0.0, (1.0 - orig_size / max(1, baseline)) * 100.0), 1),
            encode_seconds=0.0,
            width=src_probe.get("width", 0),
            height=src_probe.get("height", 0),
            duration_seconds=round(float(src_probe.get("duration") or 0.0), 2),
        )

    tmp_mp4 = meeting_dir / f"recording.archive.{uuid.uuid4().hex[:8]}.tmp.mp4"
    # max=15 (3.0s at 5fps) + forced KF every 7s guarantees worst-case KF interval <= 10.0s on pure static PPT
    vf = (
        f"mpdecimate=hi=512:lo=192:frac=0.20:max=15,"
        f"scale='min({max_width},iw)':'min({max_height},ih)':force_original_aspect_ratio=decrease:force_divisible_by=2"
    )
    cmd = [
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
        "-i", str(final_mp4),
        "-map", "0:v:0",
    ]
    if src_probe.get("has_audio"):
        cmd += ["-map", "0:a:0"]

    if preset == "av1_ultra":
        # SVT-AV1 with scm=1 (Screen Content Mode) + <=5s forced keyframes for crisp scrubbing
        cmd += [
            "-vf", vf,
            "-fps_mode", "vfr",
            "-force_key_frames", "expr:gte(t,n_forced*5)",
            "-c:v", "libsvtav1",
            "-crf", "34",
            "-preset", "8",
            "-g", "30",
            "-svtav1-params", "tune=0:scd=1:scm=1:film-grain=0",
            "-pix_fmt", "yuv420p",
        ]
        codec_label = "AV1-SCM (SVT-AV1)"
    else:
        cmd += [
            "-vf", vf,
            "-fps_mode", "vfr",
            "-force_key_frames", "expr:gte(t,n_forced*5)",
            "-c:v", "libx265",
            "-crf", "28",
            "-preset", "medium",
            "-tag:v", "hvc1",
            "-x265-params", "keyint=30:min-keyint=5:scenecut=40:log-level=error",
            "-pix_fmt", "yuv420p",
        ]
        codec_label = "HEVC (x265)"

    if src_probe.get("has_audio"):
        cmd += ["-c:a", "copy"]
    cmd += ["-movflags", "+faststart", str(tmp_mp4)]

    try:
        rc, _, stderr = await run_subprocess(cmd, on_proc=on_proc, timeout=3600.0)
        if rc != 0:
            raise RuntimeError(f"后台归档编码失败: {stderr.decode('utf-8', errors='ignore')[:300]}")

        new_probe = await probe_media(tmp_mp4, on_proc=on_proc)
        if not new_probe.get("has_video") or tmp_mp4.stat().st_size < 1024:
            raise RuntimeError("归档视频校验失败")

        new_size = tmp_mp4.stat().st_size
        # Only replace if archive actually saved space (or wasn't AV1 already)
        if new_size < orig_size or (src_probe.get("video_codec") or "").lower() != "av1":
            tmp_mp4.replace(final_mp4)
            final_size = new_size
        else:
            tmp_mp4.unlink(missing_ok=True)
            final_size = orig_size
            codec_label = f"{(src_probe.get('video_codec') or 'HEVC').upper()} (保留原清晰直出)"

        saved_pct = round(max(0.0, (1.0 - final_size / max(1, baseline)) * 100.0), 1)
        elapsed = round(time.monotonic() - t0, 2)
        logger.info(
            "archive_video done: meeting=%s preset=%s orig=%d final=%d saved=%.1f%% elapsed=%.2fs",
            meeting_dir.name,
            preset,
            orig_size,
            final_size,
            saved_pct,
            elapsed,
        )
        return CompressionStats(
            preset=preset,
            codec=codec_label,
            raw_bytes=baseline,
            final_bytes=final_size,
            saved_percent=saved_pct,
            encode_seconds=elapsed,
            width=new_probe.get("width", src_probe.get("width", 0)),
            height=new_probe.get("height", src_probe.get("height", 0)),
            duration_seconds=round(float(new_probe.get("duration") or src_probe.get("duration") or 0.0), 2),
        )
    finally:
        if tmp_mp4.exists():
            try:
                tmp_mp4.unlink()
            except Exception:
                pass


def _normalize_proc_cb(
    proc_registry: Any = None,
    on_proc: Optional[ProcCallback] = None,
) -> Optional[ProcCallback]:
    if on_proc is not None:
        return on_proc
    if proc_registry is None:
        return None
    if callable(proc_registry):
        return proc_registry
    if isinstance(proc_registry, set):
        return lambda p: proc_registry.add(p)
    if isinstance(proc_registry, list):
        return lambda p: proc_registry.append(p)
    return None


def _concat_quote_path(path: Path) -> str:
    resolved = path.resolve()
    raw = resolved.as_posix() if sys.platform == "win32" else str(resolved)
    escaped = raw.replace("'", "'\\''")
    return f"file '{escaped}'"


def _find_part_video(part_dir: Path) -> Optional[Path]:
    for name in ("raw_video.mp4", "recording.mp4"):
        p = part_dir / name
        if p.exists() and p.stat().st_size > 1024:
            return p
    return None


async def _stitch_audio_track(
    meeting_dir: Path,
    parts_info: list[dict[str, Any]],
    track_key: str,
    out_name: str,
    on_proc: Optional[ProcCallback] = None,
) -> Optional[Path]:
    """
    Concatenate a single audio track ('remote' or 'mic') across parts into 24kHz mono 32k AAC.
    Missing tracks in any part are automatically padded with exact-length silence so timelines stay locked.
    """
    src_field = f"{track_key}_src"
    if not any(p[src_field] is not None for p in parts_info):
        return None

    out_path = meeting_dir / out_name
    uid = uuid.uuid4().hex[:8]
    tmp_path = meeting_dir / f"{out_path.stem}.stitch.{uid}.tmp.m4a"
    script_path = meeting_dir / f"{out_path.stem}.stitch.{uid}.tmp.filter.txt"

    inputs: list[str] = []
    filter_parts: list[str] = []
    concat_labels: list[str] = []
    inp_idx = 0

    for idx, part in enumerate(parts_info):
        dur = max(0.05, float(part["duration"]))
        src: Optional[Path] = part[src_field]
        if src is not None:
            inputs += ["-i", str(src)]
            filter_parts.append(
                f"[{inp_idx}:a:0]aresample=24000,aformat=channel_layouts=mono,"
                f"asetpts=PTS-STARTPTS,apad=whole_dur={dur:.6f},atrim=duration={dur:.6f},"
                f"asetpts=PTS-STARTPTS[a{idx}]"
            )
            inp_idx += 1
        else:
            filter_parts.append(
                f"anullsrc=r=24000:cl=mono,atrim=duration={dur:.6f},asetpts=PTS-STARTPTS[a{idx}]"
            )
        concat_labels.append(f"[a{idx}]")

    if len(parts_info) == 1:
        filter_parts.append("[a0]anull[aout]")
    else:
        filter_parts.append(f"{''.join(concat_labels)}concat=n={len(parts_info)}:v=0:a=1[aout]")

    try:
        script_path.write_text(";\n".join(filter_parts), encoding="utf-8")
        aac_codec = default_aac_codec()
        cmd = [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            *inputs,
            "-filter_complex_script", str(script_path),
            "-map", "[aout]",
            "-ac", "1", "-ar", "24000",
            "-c:a", aac_codec, "-b:a", "32k",
            "-movflags", "+faststart",
            str(tmp_path),
        ]
        rc, _, stderr = await run_subprocess(cmd, on_proc=on_proc, timeout=900.0)
        if rc != 0 and aac_codec != "aac":
            cmd_fb = [c if c != aac_codec else "aac" for c in cmd]
            rc, _, stderr = await run_subprocess(cmd_fb, on_proc=on_proc, timeout=900.0)
        if rc != 0:
            raise RuntimeError(
                f"音频轨 {track_key} 拼接失败: {stderr.decode('utf-8', errors='ignore')[:300]}"
            )
        tmp_path.replace(out_path)
        return out_path
    finally:
        for p in (script_path, tmp_path):
            if p.exists():
                try:
                    p.unlink()
                except Exception:
                    pass


async def stitch_meeting_parts(
    meeting_dir: Path,
    part_dirs: list[Path],
    max_width: int = 1920,
    max_height: int = 1080,
    proc_registry: Any = None,
    on_proc: Optional[ProcCallback] = None,
) -> dict[str, Any]:
    """
    Seamlessly stitch multiple meeting parts (video + dual audio tracks) into meeting_dir root:
    - Reads each part's raw_video.mp4 (fallback recording.mp4), remote.m4a/wav, mic.m4a/wav
      (falling back to mixed.m4a or embedded video audio when separate tracks are absent).
    - Records exact per-part durations and splice offsets (start ms of part 2..N for auto bookmarks).
    - Video: uses zero-reencode `-f concat -c copy` when all parts match codec/resolution/pix_fmt/time_base/fps;
      otherwise normalizes with scale+pad+setsar=1+fps=5 and hardware hevc_videotoolbox (8s KF) into raw_video.mp4.
    - Dual audio: stitches remote.m4a and mic.m4a (24kHz mono 32k AAC), padding exact-length silence
      for any part missing a track so A/V timelines stay locked.
    """
    t0 = time.monotonic()
    cb = _normalize_proc_cb(proc_registry, on_proc)
    meeting_dir.mkdir(parents=True, exist_ok=True)

    if not part_dirs:
        raise RuntimeError("没有可供拼接的会议分段目录")

    # 1. Inspect every part in order
    valid_parts: list[dict[str, Any]] = []
    for pdir in part_dirs:
        if not pdir or not pdir.is_dir():
            continue
        vid_src = _find_part_video(pdir)
        v_probe = await probe_media(vid_src, on_proc=cb) if vid_src else {}
        if not v_probe.get("has_video"):
            vid_src = None
            v_probe = {}

        tracks = find_track_files(pdir)
        rem_src = tracks["remote"]
        mic_src = tracks["mic"]

        r_probe = await probe_media(rem_src, on_proc=cb) if rem_src else {}
        if not (r_probe.get("has_audio") and float(r_probe.get("audio_duration") or r_probe.get("duration") or 0.0) > 0.02):
            rem_src = None
            r_probe = {}

        m_probe = await probe_media(mic_src, on_proc=cb) if mic_src else {}
        if not (m_probe.get("has_audio") and float(m_probe.get("audio_duration") or m_probe.get("duration") or 0.0) > 0.02):
            mic_src = None
            m_probe = {}

        # Fallback when neither remote nor mic track exists: try mixed.m4a or embedded video audio
        if rem_src is None and mic_src is None:
            if tracks["mixed"] is not None:
                mx_probe = await probe_media(tracks["mixed"], on_proc=cb)
                if mx_probe.get("has_audio") and float(mx_probe.get("audio_duration") or mx_probe.get("duration") or 0.0) > 0.02:
                    rem_src = tracks["mixed"]
                    r_probe = mx_probe
            if rem_src is None:
                for cand in (vid_src, pdir / "recording.mp4"):
                    if cand and cand.exists():
                        cp = v_probe if cand == vid_src else await probe_media(cand, on_proc=cb)
                        if cp.get("has_audio") and float(cp.get("audio_duration") or cp.get("duration") or 0.0) > 0.02:
                            rem_src = cand
                            r_probe = cp
                            break

        v_dur = float(v_probe.get("video_duration") or v_probe.get("duration") or 0.0) if vid_src else 0.0
        r_dur = float(r_probe.get("audio_duration") or r_probe.get("duration") or 0.0) if rem_src else 0.0
        m_dur = float(m_probe.get("audio_duration") or m_probe.get("duration") or 0.0) if mic_src else 0.0
        a_max = max(r_dur, m_dur)

        if v_dur > 0.02:
            if a_max > v_dur + 0.5:
                part_dur = a_max
                video_needs_pad = a_max - v_dur
            else:
                part_dur = v_dur
                video_needs_pad = 0.0
        else:
            part_dur = a_max
            video_needs_pad = 0.0

        if part_dur <= 0.02:
            logger.warning("stitch_meeting_parts: skipping empty part dir %s", pdir)
            continue

        valid_parts.append(
            {
                "dir": pdir,
                "video_src": vid_src,
                "v_probe": v_probe,
                "remote_src": rem_src,
                "r_probe": r_probe,
                "mic_src": mic_src,
                "m_probe": m_probe,
                "duration": part_dur,
                "v_dur": v_dur,
                "video_needs_pad": video_needs_pad,
            }
        )

    if not valid_parts:
        raise RuntimeError("所选分段均不包含有效的音视频媒体文件")

    # 2. Compute exact durations & splice offsets (start ms of part 2..N)
    part_durations_ms: list[int] = []
    splice_offsets_ms: list[int] = []
    cursor_ms = 0
    for idx, part in enumerate(valid_parts):
        if idx > 0:
            splice_offsets_ms.append(cursor_ms)
        d_ms = int(round(part["duration"] * 1000.0))
        part_durations_ms.append(d_ms)
        cursor_ms += d_ms
    total_expected_sec = cursor_ms / 1000.0

    # 3. Stitch video -> meeting_dir / raw_video.mp4
    video_parts = [p for p in valid_parts if p["video_src"] is not None]
    out_video = meeting_dir / "raw_video.mp4"
    out_width = 0
    out_height = 0
    out_v_dur = 0.0
    video_mode = "none"

    if video_parts:
        first_vp = video_parts[0]["v_probe"]
        first_codec = (first_vp.get("video_codec") or "").lower()
        first_w = int(first_vp.get("width") or 0)
        first_h = int(first_vp.get("height") or 0)
        first_pix = first_vp.get("pix_fmt") or ""
        first_tb = first_vp.get("time_base") or ""
        fps_vals = [float(p["v_probe"].get("fps") or 0.0) for p in video_parts]

        can_stream_copy = (
            len(video_parts) == len(valid_parts)
            and bool(first_codec)
            and first_w > 0
            and first_h > 0
            and first_w <= max_width
            and first_h <= max_height
            and bool(first_pix)
            and bool(first_tb)
            and all(p["video_needs_pad"] <= 0.01 for p in valid_parts)
            and all(
                (p["v_probe"].get("video_codec") or "").lower() == first_codec
                and int(p["v_probe"].get("width") or 0) == first_w
                and int(p["v_probe"].get("height") or 0) == first_h
                and (p["v_probe"].get("pix_fmt") or "") == first_pix
                and (p["v_probe"].get("time_base") or "") == first_tb
                for p in video_parts
            )
            and (all(f > 0 for f in fps_vals) and (max(fps_vals) - min(fps_vals) <= 0.5))
        )

        uid = uuid.uuid4().hex[:8]
        tmp_video = meeting_dir / f"raw_video.stitch.{uid}.tmp.mp4"
        concat_list = meeting_dir / f"raw_video.concat.{uid}.tmp.txt"
        v_script = meeting_dir / f"raw_video.filter.{uid}.tmp.txt"
        stitched_ok = False

        try:
            if can_stream_copy:
                if len(valid_parts) == 1:
                    src0 = valid_parts[0]["video_src"]
                    if src0.resolve() != out_video.resolve():
                        shutil.copy2(src0, tmp_video)
                        tmp_video.replace(out_video)
                    stitched_ok = True
                    video_mode = "copy"
                else:
                    concat_list.write_text(
                        "\n".join(_concat_quote_path(p["video_src"]) for p in valid_parts) + "\n",
                        encoding="utf-8",
                    )
                    cmd = [
                        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                        "-f", "concat", "-safe", "0",
                        "-i", str(concat_list),
                        "-map", "0:v:0",
                        "-c:v", "copy",
                    ]
                    if first_codec == "hevc":
                        cmd += ["-tag:v", "hvc1"]
                    cmd += ["-movflags", "+faststart", str(tmp_video)]
                    rc, _, err = await run_subprocess(cmd, on_proc=cb, timeout=600.0)
                    if rc == 0 and tmp_video.exists() and tmp_video.stat().st_size > 1024:
                        tp = await probe_media(tmp_video, on_proc=cb)
                        if tp.get("has_video") and float(tp.get("duration") or 0.0) >= total_expected_sec * 0.85:
                            tmp_video.replace(out_video)
                            stitched_ok = True
                            video_mode = "copy"
                        else:
                            logger.warning(
                                "stitch stream-copy duration sanity failed (got %.2fs vs %.2fs), falling back to reencode",
                                float(tp.get("duration") or 0.0),
                                total_expected_sec,
                            )
                    else:
                        logger.warning(
                            "stitch stream-copy failed (rc=%s: %s), falling back to reencode",
                            rc,
                            err.decode("utf-8", errors="ignore")[:200],
                        )

            if not stitched_ok:
                # Unified normalized canvas re-encode (handles mixed resolutions/aspect ratios/codecs/fps)
                raw_max_w = max(int(p["v_probe"].get("width") or 0) for p in video_parts)
                raw_max_h = max(int(p["v_probe"].get("height") or 0) for p in video_parts)
                target_w = max(2, (min(max_width, raw_max_w or max_width) // 2) * 2)
                target_h = max(2, (min(max_height, raw_max_h or max_height) // 2) * 2)

                v_inputs: list[str] = []
                v_filters: list[str] = []
                v_labels: list[str] = []
                inp_idx = 0
                for idx, part in enumerate(valid_parts):
                    if part["video_src"] is not None:
                        v_inputs += ["-i", str(part["video_src"])]
                        chain = (
                            f"[{inp_idx}:v:0]scale={target_w}:{target_h}:force_original_aspect_ratio=decrease,"
                            f"pad={target_w}:{target_h}:(ow-iw)/2:(oh-ih)/2:color=black,"
                            f"setsar=1,fps=5,format=yuv420p"
                        )
                        if part["video_needs_pad"] > 0.05:
                            chain += f",tpad=stop_mode=clone:stop_duration={part['video_needs_pad']:.3f}"
                        chain += f",setpts=PTS-STARTPTS[v{idx}]"
                        v_filters.append(chain)
                        inp_idx += 1
                    else:
                        v_filters.append(
                            f"color=c=black:s={target_w}x{target_h}:r=5:d={part['duration']:.3f},"
                            f"format=yuv420p,setsar=1[v{idx}]"
                        )
                    v_labels.append(f"[v{idx}]")

                if len(valid_parts) == 1:
                    v_filters.append("[v0]null[vout]")
                else:
                    v_filters.append(f"{''.join(v_labels)}concat=n={len(valid_parts)}:v=1:a=0[vout]")

                v_script.write_text(";\n".join(v_filters), encoding="utf-8")

                # Primary: Apple hardware HEVC VideoToolbox on macOS, libx265/libx264 cross-platform
                encoder_attempts: list[list[str]] = []
                if sys.platform == "darwin":
                    encoder_attempts.append(
                        [
                            "-c:v", "hevc_videotoolbox",
                            "-q:v", "62",
                            "-g", "40",
                            "-tag:v", "hvc1",
                            "-pix_fmt", "yuv420p",
                        ]
                    )
                encoder_attempts.extend(
                    [
                        [
                            "-c:v", "libx265",
                            "-crf", "24",
                            "-preset", "veryfast",
                            "-g", "40",
                            "-tag:v", "hvc1",
                            "-pix_fmt", "yuv420p",
                        ],
                        [
                            "-c:v", "libx264",
                            "-crf", "22",
                            "-preset", "veryfast",
                            "-g", "40",
                            "-pix_fmt", "yuv420p",
                        ],
                    ]
                )
                last_err = ""
                for enc_args in encoder_attempts:
                    if tmp_video.exists():
                        tmp_video.unlink(missing_ok=True)
                    cmd = [
                        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                        *v_inputs,
                        "-filter_complex_script", str(v_script),
                        "-map", "[vout]",
                        *enc_args,
                        "-movflags", "+faststart",
                        str(tmp_video),
                    ]
                    rc, _, err = await run_subprocess(cmd, on_proc=cb, timeout=3600.0)
                    if rc == 0 and tmp_video.exists() and tmp_video.stat().st_size > 1024:
                        tmp_video.replace(out_video)
                        stitched_ok = True
                        video_mode = "reencode"
                        break
                    last_err = err.decode("utf-8", errors="ignore")[:300]
                if not stitched_ok:
                    raise RuntimeError(f"多段视频统一拼接编码失败: {last_err}")

            vp_out = await probe_media(out_video, on_proc=cb)
            out_width = int(vp_out.get("width") or 0)
            out_height = int(vp_out.get("height") or 0)
            out_v_dur = float(vp_out.get("video_duration") or vp_out.get("duration") or 0.0)
        finally:
            for p in (tmp_video, concat_list, v_script):
                if p.exists():
                    try:
                        p.unlink()
                    except Exception:
                        pass

    # 4. Stitch dual audio tracks in parallel (remote.m4a + mic.m4a)
    out_remote, out_mic = await asyncio.gather(
        _stitch_audio_track(meeting_dir, valid_parts, "remote", "remote.m4a", on_proc=cb),
        _stitch_audio_track(meeting_dir, valid_parts, "mic", "mic.m4a", on_proc=cb),
    )

    # Remove stale root capture_meta.json / legacy wav / mixed.m4a so VAD & remux inspect freshly stitched tracks
    part_resolved = {p["dir"].resolve() for p in valid_parts}
    if meeting_dir.resolve() not in part_resolved:
        for stale_name in ("capture_meta.json", "remote.wav", "mic.wav", "mixed.m4a"):
            sp = meeting_dir / stale_name
            if sp.exists():
                try:
                    sp.unlink()
                except Exception:
                    pass

    out_r_dur = 0.0
    out_m_dur = 0.0
    if out_remote and out_remote.exists():
        rp_out = await probe_media(out_remote, on_proc=cb)
        out_r_dur = float(rp_out.get("audio_duration") or rp_out.get("duration") or 0.0)
    if out_mic and out_mic.exists():
        mp_out = await probe_media(out_mic, on_proc=cb)
        out_m_dur = float(mp_out.get("audio_duration") or mp_out.get("duration") or 0.0)

    final_dur = out_v_dur if out_v_dur > 0.02 else max(out_r_dur, out_m_dur, total_expected_sec)
    logger.info(
        "stitch_meeting_parts done: meeting=%s parts=%d mode=%s res=%dx%d dur=%.2fs splices=%s elapsed=%.2fs",
        meeting_dir.name,
        len(valid_parts),
        video_mode,
        out_width,
        out_height,
        final_dur,
        splice_offsets_ms,
        time.monotonic() - t0,
    )
    return {
        "duration_seconds": round(final_dur, 2),
        "splice_offsets_ms": splice_offsets_ms,
        "part_durations_ms": part_durations_ms,
        "width": out_width,
        "height": out_height,
        "has_video": bool(video_parts and out_video.exists()),
        "has_remote": bool(out_remote and out_remote.exists()),
        "has_mic": bool(out_mic and out_mic.exists()),
        "video_mode": video_mode,
    }


def cleanup_raw_artifacts(meeting_dir: Path, delete_raw: bool = True) -> None:
    """
    Post-DAG cleanup (only called after BOTH fast-track ASR/clips AND video archive finish).
    Deletes bulky raw_video.mp4 (both root and parts/*/raw_video.mp4), imported_source.*,
    legacy uncompressed WAVs, redundant mixed.m4a (when recording.mp4 exists), and already-stitched
    parts/*/remote.m4a + parts/*/mic.m4a while keeping root remote.m4a / mic.m4a for re-audition / re-ASR.
    """
    has_final_mp4 = (meeting_dir / "recording.mp4").exists()
    has_final_audio = (meeting_dir / "mixed.m4a").exists() or (meeting_dir / "audio.m4a").exists()
    has_stitched_root_tracks = (
        has_final_mp4
        or has_final_audio
        or (meeting_dir / "remote.m4a").exists()
        or (meeting_dir / "mic.m4a").exists()
    )

    if delete_raw and (has_final_mp4 or has_final_audio):
        # Always remove bulky original imported upload once playable recording.mp4 / mixed.m4a is ready
        for imp in meeting_dir.glob("imported_source.*"):
            try:
                if imp.is_file():
                    imp.unlink()
            except Exception:
                pass

    if delete_raw and has_final_mp4:
        for name in ("raw_video.mp4", "mixed.m4a", "remote.wav", "mic.wav"):
            p = meeting_dir / name
            if p.exists():
                try:
                    p.unlink()
                except Exception:
                    pass

    if delete_raw and has_stitched_root_tracks:
        parts_dir = meeting_dir / "parts"
        if parts_dir.is_dir():
            for pdir in list(parts_dir.iterdir()):
                if not pdir.is_dir():
                    continue
                for name in (
                    "raw_video.mp4",
                    "recording.mp4",
                    "mixed.m4a",
                    "remote.wav",
                    "mic.wav",
                    "remote.m4a",
                    "mic.m4a",
                ):
                    p = pdir / name
                    if p.exists():
                        try:
                            p.unlink()
                        except Exception:
                            pass
                for tmp in pdir.glob("*.tmp*"):
                    try:
                        tmp.unlink()
                    except Exception:
                        pass
    # Clean any stale temp files
    for tmp in meeting_dir.glob("*.tmp*"):
        try:
            tmp.unlink()
        except Exception:
            pass


async def prepare_asr_m4a(
    source_audio: Path,
    out_m4a: Path,
    start_sec: Optional[float] = None,
    duration_sec: Optional[float] = None,
    on_proc: Optional[ProcCallback] = None,
) -> Path:
    """
    Prepare lightweight 16kHz mono 32kbps M4A for DashScope (natively supported by paraformer-v2).
    Supports optional slicing for >90m meetings.
    """
    aac_codec = default_aac_codec()
    cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error"]
    if start_sec is not None and start_sec > 0:
        cmd += ["-ss", f"{start_sec:.3f}"]
    if duration_sec is not None and duration_sec > 0:
        cmd += ["-t", f"{duration_sec:.3f}"]
    cmd += [
        "-i", str(source_audio),
        "-vn", "-ac", "1", "-ar", "16000",
        "-c:a", aac_codec, "-b:a", "32k",
        "-movflags", "+faststart",
        str(out_m4a),
    ]
    rc, _, err = await run_subprocess(cmd, on_proc=on_proc, timeout=300.0)
    if rc != 0 and aac_codec != "aac":
        cmd_fb = [c if c != aac_codec else "aac" for c in cmd]
        rc, _, err = await run_subprocess(cmd_fb, on_proc=on_proc, timeout=300.0)
    if rc != 0:
        raise RuntimeError(f"转写音频预处理失败: {err.decode('utf-8', errors='ignore')[:260]}")
    return out_m4a


async def extract_speaker_clip(
    source_audio: Path,
    begin_ms: int,
    end_ms: int,
    out_wav: Path,
    max_duration_sec: float = 5.0,
    on_proc: Optional[ProcCallback] = None,
) -> Path:
    """Extract a short clean WAV clip so the user can audition and rename speakers."""
    out_wav.parent.mkdir(parents=True, exist_ok=True)
    start_sec = max(0.0, begin_ms / 1000.0 - 0.15)
    dur_sec = min(max_duration_sec, max(1.5, (end_ms - begin_ms) / 1000.0 + 0.3))
    tmp_wav = out_wav.with_name(f"{out_wav.stem}.{uuid.uuid4().hex[:6]}.tmp.wav")
    cmd = [
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
        "-ss", f"{start_sec:.2f}",
        "-t", f"{dur_sec:.2f}",
        "-i", str(source_audio),
        "-vn", "-ac", "1", "-ar", "24000",
        "-af", "highpass=f=80,dynaudnorm=f=150:g=11:p=0.9:m=4:t=0.02",
        str(tmp_wav),
    ]
    try:
        rc, _, err = await run_subprocess(cmd, on_proc=on_proc, timeout=30.0)
        if rc != 0:
            raise RuntimeError(f"切取发言人试听片段失败: {err.decode('utf-8', errors='ignore')[:200]}")
        tmp_wav.replace(out_wav)
        return out_wav
    finally:
        if tmp_wav.exists():
            try:
                tmp_wav.unlink()
            except Exception:
                pass
