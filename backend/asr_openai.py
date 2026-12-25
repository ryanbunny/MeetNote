from __future__ import annotations

import asyncio
import io
import json
import logging
import math
import mimetypes
import re
import shutil
import tempfile
import time
import wave
from pathlib import Path
from typing import Any, Callable, Optional

import httpx

from backend.asr_dashscope import (
    _filter_mic_echo_bleed,
    _merge_consecutive_segments,
    _speaker_letter,
    compute_speaker_stats,
    merge_ghost_remote_speakers,
    reproject_mic_sentence,
)
from backend.compressor import (
    MIC_SPEECH_FLOOR_DB,
    ProcCallback,
    default_aac_codec,
    detect_audio_activity_and_vad,
    find_track_files,
    load_capture_meta,
    prepare_vad_compacted_audio,
    probe_media,
    verify_mic_segment_energy,
)
from backend.config import (
    resolve_api_key,
    AppConfig,
    build_openai_transcriptions_url,
    get_ffmpeg_bin,
    is_local_asr_url,
    subprocess_no_window_kwargs,
)
from backend.models import SpeakerInfo, TranscriptSegment
from backend.storage import atomic_write_text

logger = logging.getLogger("meetnote.asr.openai")

# Safe chunking thresholds well below OpenAI / Groq 25 MiB hard ceiling
OPENAI_MAX_UPLOAD_BYTES = 20 * 1024 * 1024       # 20 MiB
OPENAI_MAX_SINGLE_DURATION_SEC = 900.0           # 15 min
OPENAI_TARGET_CHUNK_SEC = 660.0                  # 11 min (~10-12 min window)
OPENAI_MAX_CONCURRENCY = 2                       # Strictly bounded concurrency

# JSON-only fallback (e.g. SiliconFlow SenseVoiceSmall / gpt-4o-transcribe) window bounds
JSON_SLICE_TARGET_MIN_SEC = 28.0
JSON_SLICE_TARGET_MAX_SEC = 55.0
JSON_SLICE_LONG_DURATION_SEC = 45.0

DIRECT_UPLOAD_AUDIO_EXTS = {".m4a", ".mp3", ".wav", ".ogg", ".opus", ".flac", ".webm"}

_SENSEVOICE_TAG_RE = re.compile(r"<\|[^|>]+\|>")
_SENTENCE_BOUNDARY_RE = re.compile(r"(?<=[。！？!?\n])\s*|(?<=\.)\s+(?=[A-Z0-9\u4e00-\u9fff])")

_LANG_ALIAS_MAP: dict[str, str] = {
    "zh": "zh",
    "zh-cn": "zh",
    "zh_cn": "zh",
    "zh-hans": "zh",
    "zh-tw": "zh",
    "zh-hant": "zh",
    "chinese": "zh",
    "cmn": "zh",
    "yue": "zh",
    "en": "en",
    "en-us": "en",
    "en-gb": "en",
    "english": "en",
    "ja": "ja",
    "jp": "ja",
    "ja-jp": "ja",
    "japanese": "ja",
    "ko": "ko",
    "kr": "ko",
    "ko-kr": "ko",
    "korean": "ko",
    "fr": "fr",
    "fr-fr": "fr",
    "french": "fr",
    "de": "de",
    "de-de": "de",
    "german": "de",
    "es": "es",
    "es-es": "es",
    "spanish": "es",
    "ru": "ru",
    "ru-ru": "ru",
    "russian": "ru",
    "pt": "pt",
    "pt-br": "pt",
    "portuguese": "pt",
    "it": "it",
    "italian": "it",
    "ar": "ar",
    "arabic": "ar",
    "vi": "vi",
    "vietnamese": "vi",
    "th": "th",
    "thai": "th",
    "id": "id",
    "indonesian": "id",
}


def generate_silence_wav_bytes(duration_sec: float = 0.5, sample_rate: int = 16000) -> bytes:
    """Generate an in-memory 16kHz 16-bit mono silence WAV using Python standard library `wave`."""
    num_frames = max(1, int(round(duration_sec * sample_rate)))
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)  # 16-bit signed PCM
        wf.setframerate(sample_rate)
        wf.writeframes(b"\x00\x00" * num_frames)
    return buf.getvalue()


def map_language_hints_to_iso639_1(hints: Optional[list[str]]) -> Optional[str]:
    """
    Map MeetNote `asr_language_hints` to a single OpenAI ISO-639-1 `language` code:
    - Single language (e.g. ["zh"] or ["zh-CN"] or ["en"]) -> "zh" / "en"
    - Multiple languages (e.g. ["zh", "en"]) or empty / "auto" -> None (let model auto-detect code-switching)
    """
    if not hints:
        return None
    normalized: list[str] = []
    for raw in hints:
        tok = str(raw or "").strip().lower().replace("_", "-")
        if not tok:
            continue
        if tok in ("auto", "multi", "mixed"):
            return None
        code = _LANG_ALIAS_MAP.get(tok)
        if not code:
            prefix = tok.split("-", 1)[0]
            if prefix in _LANG_ALIAS_MAP:
                code = _LANG_ALIAS_MAP[prefix]
            elif len(prefix) == 2 and prefix.isalpha():
                code = prefix
        if code and code not in normalized:
            normalized.append(code)
    if len(normalized) == 1:
        return normalized[0]
    return None


def _clean_asr_text(text: str) -> str:
    if not text:
        return ""
    cleaned = _SENSEVOICE_TAG_RE.sub("", str(text))
    cleaned = re.sub(r"[ \t\r\n]+", " ", cleaned).strip()
    return cleaned


def _guess_audio_mime(path: Path) -> str:
    ext = path.suffix.lower()
    explicit = {
        ".m4a": "audio/mp4",
        ".mp4": "audio/mp4",
        ".mp3": "audio/mpeg",
        ".wav": "audio/wav",
        ".ogg": "audio/ogg",
        ".opus": "audio/ogg",
        ".flac": "audio/flac",
        ".webm": "audio/webm",
    }
    if ext in explicit:
        return explicit[ext]
    mime, _ = mimetypes.guess_type(str(path))
    return mime or "audio/mp4"


def _extract_openai_error(resp: httpx.Response) -> str:
    try:
        data = resp.json()
        if isinstance(data, dict):
            err = data.get("error")
            if isinstance(err, dict):
                msg = err.get("message") or err.get("code") or ""
                if msg:
                    return str(msg)[:240]
            elif isinstance(err, str) and err.strip():
                return err.strip()[:240]
            for key in ("message", "detail", "msg"):
                val = data.get(key)
                if isinstance(val, str) and val.strip():
                    return val.strip()[:240]
                if isinstance(val, list) and val:
                    return str(val[0])[:240]
    except Exception:
        pass
    txt = (resp.text or "").strip()
    return txt[:240] if txt else f"HTTP {resp.status_code}"


def _format_friendly_http_error(status_code: int, detail: str, model: str, endpoint: str) -> str:
    clean_detail = (detail or "").strip()
    if status_code in (401, 403):
        return f"ASR 鉴权失败（HTTP {status_code}），请检查 API Key 是否正确或已过期：{clean_detail}"
    if status_code == 404:
        return f"ASR 接口路径或模型不存在（HTTP 404，模型：{model}，地址：{endpoint}）：{clean_detail}"
    if status_code == 413:
        return f"上传音频体积超出服务端限制（HTTP 413）：{clean_detail}"
    if status_code == 429:
        return f"ASR 服务触发限流或配额不足（HTTP 429）：{clean_detail}"
    if status_code in (400, 422):
        return f"ASR 请求参数或模型名无效（HTTP {status_code}，模型：{model}）：{clean_detail}"
    if status_code >= 500:
        return f"ASR 服务端异常（HTTP {status_code}）：{clean_detail}"
    return f"ASR 请求失败（HTTP {status_code}）：{clean_detail}"


async def _run_ffmpeg_slice_m4a(
    source_audio: Path,
    out_m4a: Path,
    start_sec: Optional[float] = None,
    duration_sec: Optional[float] = None,
    on_proc: Optional[ProcCallback] = None,
    timeout: float = 300.0,
) -> Path:
    """
    Slice/transcode audio to compact 16kHz mono 32kbps M4A via cross-platform ffmpeg
    (reuses get_ffmpeg_bin() + subprocess_no_window_kwargs() for zero Windows console flash).
    """
    ffmpeg_bin = get_ffmpeg_bin()
    aac_codec = default_aac_codec()

    async def _exec(codec_name: str) -> tuple[int, bytes]:
        cmd: list[str] = [ffmpeg_bin, "-y", "-hide_banner", "-loglevel", "error"]
        if start_sec is not None and start_sec > 0.0:
            cmd += ["-ss", f"{start_sec:.3f}"]
        cmd += ["-i", str(source_audio)]
        if duration_sec is not None and duration_sec > 0.0:
            cmd += ["-t", f"{duration_sec:.3f}"]
        cmd += [
            "-vn",
            "-ac", "1",
            "-ar", "16000",
            "-c:a", codec_name,
            "-b:a", "32k",
            "-movflags", "+faststart",
            str(out_m4a),
        ]
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            **subprocess_no_window_kwargs(),
        )
        if on_proc:
            on_proc(proc)
        try:
            _, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
            return proc.returncode or 0, stderr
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
            raise RuntimeError(f"音频切片转码超时 ({timeout}s)")

    rc, err = await _exec(aac_codec)
    if rc != 0 and aac_codec != "aac":
        rc, err = await _exec("aac")
    if rc != 0 or not out_m4a.exists() or out_m4a.stat().st_size <= 0:
        raise RuntimeError(f"OpenAI ASR 音频切片失败: {err.decode('utf-8', errors='ignore')[:260]}")
    return out_m4a


def compute_openai_chunk_plan(
    file_size_bytes: int,
    duration_sec: float,
    speech_segments: Optional[list[dict[str, int]]] = None,
    max_upload_bytes: int = OPENAI_MAX_UPLOAD_BYTES,
    max_single_duration_sec: float = OPENAI_MAX_SINGLE_DURATION_SEC,
    target_chunk_sec: float = OPENAI_TARGET_CHUNK_SEC,
) -> list[tuple[float, float]]:
    """
    Plan non-overlapping chunks when audio exceeds size (>20 MiB) or duration (>900s).
    Prefers splitting at silence valley midpoints when VAD intervals are available.
    """
    if duration_sec <= 0.05:
        return []

    needs_size_split = file_size_bytes > max_upload_bytes
    needs_dur_split = duration_sec > max_single_duration_sec
    if not needs_size_split and not needs_dur_split:
        return [(0.0, duration_sec)]

    chunk_len = float(target_chunk_sec)
    min_chunks = 1
    if needs_size_split:
        # Target <= 75% of max_upload_bytes per slice (at least 2 slices)
        safe_slice_bytes = max(1, int(max_upload_bytes * 0.75))
        min_chunks = max(2, int(math.ceil(file_size_bytes / float(safe_slice_bytes))))
        chunk_len = min(chunk_len, max(1.0, duration_sec / float(min_chunks)))

    # Collect silence valley midpoints (>= 400ms gaps)
    valleys: list[float] = []
    if speech_segments and len(speech_segments) >= 2:
        ordered = sorted(speech_segments, key=lambda x: x["start_ms"])
        for a, b in zip(ordered, ordered[1:]):
            gap_ms = b["start_ms"] - a["end_ms"]
            if gap_ms >= 400:
                valleys.append(((a["end_ms"] + b["start_ms"]) / 2.0) / 1000.0)

    chunks: list[tuple[float, float]] = []
    start = 0.0
    lookback_floor_ratio = 0.65
    tail_absorb = min(20.0, chunk_len * 0.15)

    while start < duration_sec - 0.1:
        remaining = duration_sec - start
        # Avoid tiny final sliver unless size split still requires >= min_chunks
        if remaining <= chunk_len + (0.0 if (len(chunks) + 1 < min_chunks) else tail_absorb):
            chunks.append((start, duration_sec))
            break

        ideal_end = min(duration_sec, start + chunk_len)
        best_end = ideal_end
        if valleys:
            win_low = max(start + chunk_len * lookback_floor_ratio, ideal_end - 120.0)
            cands = [v for v in valleys if win_low <= v <= ideal_end]
            if cands:
                best_end = cands[-1]
        if best_end <= start + 0.2:
            best_end = ideal_end
        chunks.append((start, best_end))
        start = best_end

    return chunks


def _slice_vad_segments_for_chunk(
    vad_segments: Optional[list[dict[str, int]]],
    chunk_start_sec: float,
    chunk_end_sec: float,
) -> list[dict[str, int]]:
    if not vad_segments:
        return []
    c_start_ms = int(round(chunk_start_sec * 1000))
    c_end_ms = int(round(chunk_end_sec * 1000))
    local: list[dict[str, int]] = []
    for seg in vad_segments:
        s = int(seg.get("start_ms", 0))
        e = int(seg.get("end_ms", 0))
        if e <= c_start_ms or s >= c_end_ms:
            continue
        ls = max(0, s - c_start_ms)
        le = min(c_end_ms - c_start_ms, e - c_start_ms)
        if le - ls >= 150:
            local.append({"start_ms": ls, "end_ms": le})
    return local


def _subdivide_interval(start_ms: int, end_ms: int, max_ms: int) -> list[tuple[int, int]]:
    span = end_ms - start_ms
    if span <= max_ms:
        return [(start_ms, end_ms)]
    parts = max(2, int(math.ceil(span / float(max_ms))))
    step = span / float(parts)
    out: list[tuple[int, int]] = []
    for i in range(parts):
        ps = start_ms + int(round(i * step))
        pe = end_ms if i == parts - 1 else start_ms + int(round((i + 1) * step))
        if pe - ps >= 150:
            out.append((ps, pe))
    return out


def plan_json_fallback_windows(
    duration_sec: float,
    vad_segments: Optional[list[dict[str, int]]] = None,
    target_min_sec: float = JSON_SLICE_TARGET_MIN_SEC,
    target_max_sec: float = JSON_SLICE_TARGET_MAX_SEC,
    preserve_disjoint_cuts: bool = False,
) -> list[tuple[int, int]]:
    """
    Build natural speech windows (start_ms, end_ms) for JSON-only OpenAI endpoints
    (such as SiliconFlow SenseVoiceSmall or gpt-4o-transcribe) so transcripts always have
    accurate, clickable timestamps.
    """
    dur_ms = max(0, int(round(duration_sec * 1000)))
    if dur_ms < 150:
        return []

    min_ms = int(round(target_min_sec * 1000))
    max_ms = int(round(target_max_sec * 1000))

    cleaned: list[tuple[int, int]] = []
    if vad_segments:
        for seg in sorted(vad_segments, key=lambda x: int(x.get("start_ms", 0))):
            s = max(0, min(dur_ms, int(seg.get("start_ms", 0))))
            e = max(0, min(dur_ms, int(seg.get("end_ms", 0))))
            if e - s >= 150:
                if cleaned and s <= cleaned[-1][1]:
                    cleaned[-1] = (cleaned[-1][0], max(cleaned[-1][1], e))
                else:
                    cleaned.append((s, e))

    if not cleaned:
        if dur_ms <= max_ms:
            return [(0, dur_ms)]
        return _subdivide_interval(0, dur_ms, min(max_ms, 45_000))

    # For VAD-compacted mic audio, keep disjoint original cuts separate so reprojection stays exact
    if preserve_disjoint_cuts:
        windows: list[tuple[int, int]] = []
        for s, e in cleaned:
            windows.extend(_subdivide_interval(s, e, max_ms))
        return windows

    # Short audio (<= 60s) with clear multi-turn silence gaps (>= 800ms): keep individual turns
    if duration_sec <= 60.0 and len(cleaned) <= 8:
        merged_short: list[tuple[int, int]] = []
        for s, e in cleaned:
            if merged_short and (s - merged_short[-1][1]) < 800 and (e - merged_short[-1][0]) <= max_ms:
                merged_short[-1] = (merged_short[-1][0], max(merged_short[-1][1], e))
            else:
                merged_short.append((s, e))
        windows = []
        for s, e in merged_short:
            windows.extend(_subdivide_interval(s, e, max_ms))
        return windows

    # Standard meeting audio: coalesce speech bursts into ~30-55s natural pause-bounded windows
    windows = []
    cur_s, cur_e = cleaned[0]
    for s, e in cleaned[1:]:
        gap = s - cur_e
        cur_dur = cur_e - cur_s
        proposed_dur = e - cur_s
        if proposed_dur > max_ms or (cur_dur >= min_ms and gap >= 1000):
            windows.extend(_subdivide_interval(cur_s, cur_e, max_ms))
            cur_s, cur_e = s, e
        else:
            cur_e = max(cur_e, e)
    windows.extend(_subdivide_interval(cur_s, cur_e, max_ms))
    return windows


def _split_long_plain_text_into_sentences(
    text: str,
    win_start_ms: int,
    win_end_ms: int,
) -> list[dict[str, Any]]:
    """
    For long (>=15s) JSON-only windows that contain multiple sentences, proportionally distribute
    timestamps across sentence boundaries within [win_start_ms, win_end_ms] for finer click-to-seek.
    """
    clean = _clean_asr_text(text)
    if not clean:
        return []
    win_end_ms = max(win_start_ms + 100, win_end_ms)
    span_ms = win_end_ms - win_start_ms
    if span_ms < 15_000:
        return [{"begin_time": win_start_ms, "end_time": win_end_ms, "text": clean, "speaker_id": None}]

    raw_parts = [p.strip() for p in _SENTENCE_BOUNDARY_RE.split(clean) if p and p.strip()]
    if len(raw_parts) <= 1:
        return [{"begin_time": win_start_ms, "end_time": win_end_ms, "text": clean, "speaker_id": None}]

    # Merge tiny fragments (<10 chars) into adjacent sentence so we don't emit jittery 1-word items
    grouped: list[str] = []
    for part in raw_parts:
        if grouped and len(grouped[-1]) < 10:
            joiner = "" if ord(grouped[-1][-1]) > 127 else " "
            grouped[-1] = f"{grouped[-1]}{joiner}{part}"
        else:
            grouped.append(part)
    if len(grouped) > 1 and len(grouped[-1]) < 10:
        tail = grouped.pop()
        joiner = "" if ord(grouped[-1][-1]) > 127 else " "
        grouped[-1] = f"{grouped[-1]}{joiner}{tail}"

    if len(grouped) <= 1:
        return [{"begin_time": win_start_ms, "end_time": win_end_ms, "text": clean, "speaker_id": None}]

    total_weight = sum(max(1, len(p)) for p in grouped)
    out: list[dict[str, Any]] = []
    cursor = win_start_ms
    for idx, part in enumerate(grouped):
        if idx == len(grouped) - 1:
            end_ms = win_end_ms
        else:
            frac = max(1, len(part)) / float(total_weight)
            end_ms = min(win_end_ms, max(cursor + 200, cursor + int(round(span_ms * frac))))
        out.append({"begin_time": cursor, "end_time": max(cursor + 100, end_ms), "text": part, "speaker_id": None})
        cursor = end_ms
    return out


def _group_words_into_sentences(words: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Fallback when server returns word timestamps without `segments`."""
    valid_words: list[dict[str, Any]] = []
    for w in words:
        if not isinstance(w, dict):
            continue
        wtxt = _clean_asr_text(str(w.get("word") or w.get("text") or ""))
        if not wtxt:
            continue
        wb = int(round(float(w.get("start", 0.0)) * 1000))
        we = int(round(float(w.get("end", w.get("start", 0.0))) * 1000))
        spk = w.get("speaker") or w.get("speaker_id")
        valid_words.append(
            {
                "begin_time": max(0, wb),
                "end_time": max(max(0, wb) + 20, we),
                "text": wtxt,
                "speaker_id": str(spk) if spk is not None and str(spk).strip() else None,
            }
        )
    if not valid_words:
        return []

    groups: list[list[dict[str, Any]]] = [[valid_words[0]]]
    for w in valid_words[1:]:
        prev_grp = groups[-1]
        prev_w = prev_grp[-1]
        gap = w["begin_time"] - prev_w["end_time"]
        span = w["end_time"] - prev_grp[0]["begin_time"]
        same_spk = w["speaker_id"] == prev_grp[0]["speaker_id"]
        ends_sent = prev_w["text"][-1] in "。！？.!?"
        if (not same_spk) or gap >= 900 or ends_sent or span >= 15_000:
            groups.append([w])
        else:
            prev_grp.append(w)

    out: list[dict[str, Any]] = []
    for grp in groups:
        pieces: list[str] = []
        for item in grp:
            t = item["text"]
            if pieces and pieces[-1][-1].isascii() and pieces[-1][-1].isalnum() and t[0].isascii() and t[0].isalnum():
                pieces.append(" ")
            pieces.append(t)
        sent_text = "".join(pieces).strip()
        if not sent_text:
            continue
        out.append(
            {
                "begin_time": grp[0]["begin_time"],
                "end_time": max(grp[0]["begin_time"] + 100, grp[-1]["end_time"]),
                "text": sent_text,
                "speaker_id": grp[0]["speaker_id"],
                "words": [
                    {"text": x["text"], "begin_time": x["begin_time"], "end_time": x["end_time"]}
                    for x in grp
                ],
            }
        )
    return out


def parse_openai_transcription_payload(
    payload: Any,
    fallback_duration_ms: int = 1000,
) -> tuple[list[dict[str, Any]], bool]:
    """
    Parse OpenAI-compatible transcription JSON/text payload into DashScope-compatible sentence dicts.
    Returns (sentences, has_timestamps).
    """
    if isinstance(payload, str):
        cleaned = _clean_asr_text(payload)
        if not cleaned:
            return [], False
        return (
            [{"begin_time": 0, "end_time": max(100, fallback_duration_ms), "text": cleaned, "speaker_id": None}],
            False,
        )

    if not isinstance(payload, dict):
        return [], False

    raw_segments = payload.get("segments")
    if isinstance(raw_segments, list) and raw_segments:
        sents: list[dict[str, Any]] = []
        for seg in raw_segments:
            if not isinstance(seg, dict):
                continue
            txt = _clean_asr_text(str(seg.get("text") or ""))
            if not txt:
                continue
            if seg.get("start") is not None:
                b_ms = max(0, int(round(float(seg.get("start", 0.0)) * 1000)))
                e_val = seg.get("end")
                e_ms = max(b_ms + 100, int(round(float(e_val if e_val is not None else seg.get("start", 0.0)) * 1000)))
            elif seg.get("begin_time") is not None:
                b_ms = max(0, int(seg.get("begin_time", 0)))
                e_ms = max(b_ms + 100, int(seg.get("end_time", b_ms)))
            else:
                b_ms = 0
                e_ms = max(100, fallback_duration_ms)

            raw_spk = seg.get("speaker")
            if raw_spk is None:
                raw_spk = seg.get("speaker_id")
            if raw_spk is None:
                raw_spk = seg.get("speaker_label")
            spk_str = str(raw_spk).strip() if raw_spk is not None and str(raw_spk).strip() else None

            item: dict[str, Any] = {
                "begin_time": b_ms,
                "end_time": e_ms,
                "text": txt,
                "speaker_id": spk_str,
            }
            seg_words = seg.get("words")
            if isinstance(seg_words, list) and seg_words:
                norm_words = []
                for w in seg_words:
                    if not isinstance(w, dict):
                        continue
                    wt = str(w.get("word") or w.get("text") or "").strip()
                    if not wt:
                        continue
                    wb = max(0, int(round(float(w.get("start", b_ms / 1000.0)) * 1000)))
                    we = max(wb + 20, int(round(float(w.get("end", wb / 1000.0)) * 1000)))
                    norm_words.append({"text": wt, "begin_time": wb, "end_time": we})
                if norm_words:
                    item["words"] = norm_words
            sents.append(item)
        if sents:
            return sents, True

    raw_words = payload.get("words")
    if isinstance(raw_words, list) and raw_words:
        grouped = _group_words_into_sentences(raw_words)
        if grouped:
            return grouped, True

    raw_text = payload.get("text")
    if isinstance(raw_text, str):
        cleaned = _clean_asr_text(raw_text)
        if not cleaned:
            return [], False
        return (
            [{"begin_time": 0, "end_time": max(100, fallback_duration_ms), "text": cleaned, "speaker_id": None}],
            False,
        )

    return [], False


def _decode_response_payload(resp: httpx.Response) -> Any:
    ctype = (resp.headers.get("content-type") or "").lower()
    if "application/json" in ctype or "+json" in ctype:
        return resp.json()
    try:
        return resp.json()
    except Exception:
        return resp.text


async def _post_transcription_with_retry(
    client: httpx.AsyncClient,
    http_sem: asyncio.Semaphore,
    endpoint_url: str,
    api_key: str,
    audio_path: Path,
    model: str,
    response_format: str,
    include_timestamp_granularities: bool = False,
    language: Optional[str] = None,
    prompt: Optional[str] = None,
    max_attempts: int = 3,
) -> httpx.Response:
    headers: dict[str, str] = {}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    data: dict[str, str] = {
        "model": model,
        "response_format": response_format,
    }
    if response_format == "verbose_json" and include_timestamp_granularities:
        data["timestamp_granularities[]"] = "segment"
    if language:
        data["language"] = language
    if prompt:
        data["prompt"] = prompt

    mime = _guess_audio_mime(audio_path)
    timeout = httpx.Timeout(connect=20.0, read=180.0, write=120.0, pool=20.0)
    last_exc: Optional[Exception] = None

    for attempt in range(max_attempts):
        try:
            async with http_sem:
                with open(audio_path, "rb") as fp:
                    files = {"file": (audio_path.name, fp, mime)}
                    resp = await client.post(
                        endpoint_url,
                        headers=headers,
                        data=data,
                        files=files,
                        timeout=timeout,
                    )
            if resp.status_code in (429, 500, 502, 503, 504) and attempt + 1 < max_attempts:
                retry_after = 0.0
                ra_hdr = (resp.headers.get("retry-after") or "").strip()
                if ra_hdr:
                    try:
                        retry_after = min(15.0, max(0.5, float(ra_hdr)))
                    except Exception:
                        retry_after = 0.0
                delay = retry_after if retry_after > 0 else 1.5 * (2 ** attempt)
                logger.warning(
                    "openai_asr transient HTTP %d (attempt %d/%d), retrying in %.1fs",
                    resp.status_code,
                    attempt + 1,
                    max_attempts,
                    delay,
                )
                await asyncio.sleep(delay)
                continue
            return resp
        except (httpx.TimeoutException, httpx.TransportError) as exc:
            last_exc = exc
            if attempt + 1 < max_attempts:
                delay = 1.5 * (2 ** attempt)
                logger.warning(
                    "openai_asr transport error %s (attempt %d/%d), retrying in %.1fs",
                    exc,
                    attempt + 1,
                    max_attempts,
                    delay,
                )
                await asyncio.sleep(delay)
                continue
            raise

    if last_exc is not None:
        raise last_exc
    raise RuntimeError("OpenAI 兼容 ASR HTTP 请求失败")


async def _transcribe_windows_json_only(
    client: httpx.AsyncClient,
    http_sem: asyncio.Semaphore,
    endpoint_url: str,
    api_key: str,
    model: str,
    chunk_audio: Path,
    chunk_dur_sec: float,
    windows_ms: list[tuple[int, int]],
    language: Optional[str],
    prompt: Optional[str],
    format_state: dict[str, Any],
    tmp_dir: Path,
    slice_prefix: str,
    on_proc: Optional[ProcCallback] = None,
) -> tuple[list[dict[str, Any]], list[Any]]:
    """Slice chunk along natural speech windows and transcribe each window via response_format='json'."""
    if not windows_ms:
        return [], []

    async def _run_window(sub_idx: int, ws_ms: int, we_ms: int) -> tuple[list[dict[str, Any]], Any]:
        span_sec = max(0.2, (we_ms - ws_ms) / 1000.0)
        # If single window covers essentially the whole chunk and file is direct-uploadable, skip redundant re-slice
        if (
            len(windows_ms) == 1
            and ws_ms <= 200
            and abs(chunk_dur_sec - (we_ms / 1000.0)) <= 0.5
            and chunk_audio.suffix.lower() in DIRECT_UPLOAD_AUDIO_EXTS
            and chunk_audio.stat().st_size <= OPENAI_MAX_UPLOAD_BYTES
        ):
            target_file = chunk_audio
        else:
            target_file = tmp_dir / f"{slice_prefix}_sub{sub_idx:03d}.m4a"
            await _run_ffmpeg_slice_m4a(
                chunk_audio,
                target_file,
                start_sec=ws_ms / 1000.0,
                duration_sec=span_sec,
                on_proc=on_proc,
            )

        use_prompt = None if format_state.get("drop_prompt") else prompt
        resp = await _post_transcription_with_retry(
            client=client,
            http_sem=http_sem,
            endpoint_url=endpoint_url,
            api_key=api_key,
            audio_path=target_file,
            model=model,
            response_format="json",
            include_timestamp_granularities=False,
            language=language,
            prompt=use_prompt,
        )
        if resp.status_code in (400, 422) and use_prompt:
            err_txt = _extract_openai_error(resp).lower()
            if "prompt" in err_txt:
                format_state["drop_prompt"] = True
                resp = await _post_transcription_with_retry(
                    client=client,
                    http_sem=http_sem,
                    endpoint_url=endpoint_url,
                    api_key=api_key,
                    audio_path=target_file,
                    model=model,
                    response_format="json",
                    include_timestamp_granularities=False,
                    language=language,
                    prompt=None,
                )

        if resp.status_code != 200:
            raise RuntimeError(
                _format_friendly_http_error(resp.status_code, _extract_openai_error(resp), model, endpoint_url)
            )

        payload = _decode_response_payload(resp)
        parsed, has_ts = parse_openai_transcription_payload(payload, fallback_duration_ms=max(100, we_ms - ws_ms))
        if not parsed:
            return [], payload

        if has_ts:
            shifted: list[dict[str, Any]] = []
            for s in parsed:
                item = dict(s)
                b = max(0, int(s.get("begin_time", 0))) + ws_ms
                e = max(b + 100, min(we_ms + 1000, int(s.get("end_time", 0)) + ws_ms))
                item["begin_time"] = b
                item["end_time"] = e
                shifted.append(item)
            return shifted, payload

        combined_text = " ".join(s["text"] for s in parsed if s.get("text"))
        return _split_long_plain_text_into_sentences(combined_text, ws_ms, we_ms), payload

    results: list[tuple[list[dict[str, Any]], Any]] = []
    if len(windows_ms) > 1 and not format_state.get("json_verified"):
        first_res = await _run_window(0, windows_ms[0][0], windows_ms[0][1])
        format_state["json_verified"] = True
        results.append(first_res)
        rest_res = await asyncio.gather(
            *(_run_window(i, ws, we) for i, (ws, we) in enumerate(windows_ms[1:], start=1))
        )
        results.extend(rest_res)
    else:
        results = await asyncio.gather(
            *(_run_window(i, ws, we) for i, (ws, we) in enumerate(windows_ms))
        )
        format_state["json_verified"] = True
    all_sents: list[dict[str, Any]] = []
    raw_payloads: list[Any] = []
    for sents, raw in results:
        all_sents.extend(sents)
        raw_payloads.append(raw)
    all_sents.sort(key=lambda x: (x["begin_time"], x["end_time"]))
    return all_sents, raw_payloads


async def _ensure_vad_for_chunk(
    chunk_audio: Path,
    chunk_dur_sec: float,
    existing_vad: Optional[list[dict[str, int]]],
    on_proc: Optional[ProcCallback] = None,
) -> list[dict[str, int]]:
    if existing_vad:
        return existing_vad
    act = await detect_audio_activity_and_vad(
        chunk_audio,
        silence_db=-40.0,
        min_silence_sec=0.8,
        on_proc=on_proc,
    )
    return list(act.get("speech_segments") or [])


async def _transcribe_single_chunk_openai(
    client: httpx.AsyncClient,
    http_sem: asyncio.Semaphore,
    endpoint_url: str,
    api_key: str,
    model: str,
    chunk_audio: Path,
    chunk_dur_sec: float,
    language: Optional[str],
    prompt: Optional[str],
    format_state: dict[str, Any],
    tmp_dir: Path,
    slice_prefix: str,
    vad_segments: Optional[list[dict[str, int]]] = None,
    preserve_disjoint_cuts: bool = False,
    on_proc: Optional[ProcCallback] = None,
) -> tuple[list[dict[str, Any]], list[Any]]:
    """
    Transcribe one <=20MiB / <=15min chunk with intelligent response_format negotiation:
    1. Prefer `verbose_json` + `timestamp_granularities[]=segment`.
    2. Fallback to `verbose_json` without granularities if only granularities is rejected.
    3. Fallback to `json` + VAD/silence-segmented slicing when server is JSON-only
       (e.g. SiliconFlow FunAudioLLM/SenseVoiceSmall, OpenAI gpt-4o-transcribe).
    """
    dur_ms = max(100, int(round(chunk_dur_sec * 1000)))
    mode = format_state.get("mode", "auto")

    if mode == "json":
        eff_vad = await _ensure_vad_for_chunk(chunk_audio, chunk_dur_sec, vad_segments, on_proc=on_proc)
        windows = plan_json_fallback_windows(
            chunk_dur_sec,
            eff_vad,
            preserve_disjoint_cuts=preserve_disjoint_cuts,
        )
        return await _transcribe_windows_json_only(
            client=client,
            http_sem=http_sem,
            endpoint_url=endpoint_url,
            api_key=api_key,
            model=model,
            chunk_audio=chunk_audio,
            chunk_dur_sec=chunk_dur_sec,
            windows_ms=windows,
            language=language,
            prompt=prompt,
            format_state=format_state,
            tmp_dir=tmp_dir,
            slice_prefix=slice_prefix,
            on_proc=on_proc,
        )

    use_prompt = None if format_state.get("drop_prompt") else prompt
    include_gran = mode != "verbose"
    resp = await _post_transcription_with_retry(
        client=client,
        http_sem=http_sem,
        endpoint_url=endpoint_url,
        api_key=api_key,
        audio_path=chunk_audio,
        model=model,
        response_format="verbose_json",
        include_timestamp_granularities=include_gran,
        language=language,
        prompt=use_prompt,
    )

    # If rejected solely due to `timestamp_granularities[]`, retry verbose_json without granularities
    if resp.status_code in (400, 422) and include_gran:
        err_lower = _extract_openai_error(resp).lower()
        if "granularit" in err_lower or "timestamp" in err_lower:
            logger.info("openai_asr: timestamp_granularities[] unsupported, retrying verbose_json without it")
            resp2 = await _post_transcription_with_retry(
                client=client,
                http_sem=http_sem,
                endpoint_url=endpoint_url,
                api_key=api_key,
                audio_path=chunk_audio,
                model=model,
                response_format="verbose_json",
                include_timestamp_granularities=False,
                language=language,
                prompt=use_prompt,
            )
            if resp2.status_code == 200:
                format_state["mode"] = "verbose"
                resp = resp2
            else:
                resp = resp2

    # If rejected solely due to `prompt`, retry verbose_json without prompt
    if resp.status_code in (400, 422) and use_prompt:
        err_lower = _extract_openai_error(resp).lower()
        if "prompt" in err_lower and "format" not in err_lower and "verbose" not in err_lower:
            format_state["drop_prompt"] = True
            resp = await _post_transcription_with_retry(
                client=client,
                http_sem=http_sem,
                endpoint_url=endpoint_url,
                api_key=api_key,
                audio_path=chunk_audio,
                model=model,
                response_format="verbose_json",
                include_timestamp_granularities=(format_state.get("mode") != "verbose"),
                language=language,
                prompt=None,
            )

    # Fallback to JSON + silence/VAD slicing when server rejects verbose_json (400/422)
    if resp.status_code in (400, 422):
        err_detail = _extract_openai_error(resp)
        err_lower = err_detail.lower()
        fatal_markers = (
            "model_not_found",
            "does not exist",
            "invalid_api_key",
            "insufficient_quota",
            "account_deactivated",
        )
        if any(m in err_lower for m in fatal_markers) and "format" not in err_lower and "verbose" not in err_lower:
            raise RuntimeError(
                _format_friendly_http_error(resp.status_code, err_detail, model, endpoint_url)
            )
        logger.info(
            "openai_asr: verbose_json rejected (HTTP %d: %s), falling back to response_format=json with silence/VAD segmentation",
            resp.status_code,
            err_detail,
        )
        format_state["mode"] = "json"
        eff_vad = await _ensure_vad_for_chunk(chunk_audio, chunk_dur_sec, vad_segments, on_proc=on_proc)
        windows = plan_json_fallback_windows(
            chunk_dur_sec,
            eff_vad,
            preserve_disjoint_cuts=preserve_disjoint_cuts,
        )
        return await _transcribe_windows_json_only(
            client=client,
            http_sem=http_sem,
            endpoint_url=endpoint_url,
            api_key=api_key,
            model=model,
            chunk_audio=chunk_audio,
            chunk_dur_sec=chunk_dur_sec,
            windows_ms=windows,
            language=language,
            prompt=prompt,
            format_state=format_state,
            tmp_dir=tmp_dir,
            slice_prefix=slice_prefix,
            on_proc=on_proc,
        )

    if resp.status_code != 200:
        raise RuntimeError(
            _format_friendly_http_error(resp.status_code, _extract_openai_error(resp), model, endpoint_url)
        )

    payload = _decode_response_payload(resp)
    parsed, has_ts = parse_openai_transcription_payload(payload, fallback_duration_ms=dur_ms)
    if has_ts:
        if format_state.get("mode") == "auto":
            format_state["mode"] = "verbose_gran" if include_gran else "verbose"
        return parsed, [payload]

    # Server returned HTTP 200 but omitted segment timestamps (silently ignored verbose_json)
    format_state["mode"] = "json"
    if not parsed:
        return [], [payload]

    eff_vad = await _ensure_vad_for_chunk(chunk_audio, chunk_dur_sec, vad_segments, on_proc=on_proc)
    windows = plan_json_fallback_windows(
        chunk_dur_sec,
        eff_vad,
        preserve_disjoint_cuts=preserve_disjoint_cuts,
    )
    if len(windows) > 1:
        logger.info(
            "openai_asr: server returned plain text without timestamps for %.1fs audio; re-transcribing across %d speech windows",
            chunk_dur_sec,
            len(windows),
        )
        return await _transcribe_windows_json_only(
            client=client,
            http_sem=http_sem,
            endpoint_url=endpoint_url,
            api_key=api_key,
            model=model,
            chunk_audio=chunk_audio,
            chunk_dur_sec=chunk_dur_sec,
            windows_ms=windows,
            language=language,
            prompt=prompt,
            format_state=format_state,
            tmp_dir=tmp_dir,
            slice_prefix=slice_prefix,
            on_proc=on_proc,
        )

    win_s, win_e = windows[0] if windows else (0, dur_ms)
    combined_text = " ".join(s["text"] for s in parsed if s.get("text"))
    return _split_long_plain_text_into_sentences(combined_text, win_s, win_e), [payload]


async def _transcribe_track_openai(
    client: httpx.AsyncClient,
    http_sem: asyncio.Semaphore,
    endpoint_url: str,
    api_key: str,
    model: str,
    audio_path: Path,
    duration_sec: float,
    language: Optional[str],
    prompt: Optional[str],
    format_state: dict[str, Any],
    tmp_dir: Path,
    track_label: str,
    vad_segments: Optional[list[dict[str, int]]] = None,
    preserve_disjoint_cuts: bool = False,
    on_proc: Optional[ProcCallback] = None,
) -> tuple[list[dict[str, Any]], list[Any]]:
    """
    Transcribe one audio track via OpenAI-compatible API with automatic >20MiB / >900s chunking,
    max-2 concurrency, and exact timestamp offset merging.
    """
    src_path = audio_path
    if src_path.suffix.lower() not in DIRECT_UPLOAD_AUDIO_EXTS:
        extracted = tmp_dir / f"extract_{track_label}.m4a"
        await _run_ffmpeg_slice_m4a(src_path, extracted, on_proc=on_proc)
        src_path = extracted

    file_size = src_path.stat().st_size if src_path.exists() else 0
    eff_dur = float(duration_sec or 0.0)
    if eff_dur <= 0.05:
        probe = await probe_media(src_path, on_proc=on_proc)
        eff_dur = float(probe.get("duration") or 0.0)
    if eff_dur <= 0.05:
        return [], []

    chunk_plan = compute_openai_chunk_plan(
        file_size_bytes=file_size,
        duration_sec=eff_dur,
        speech_segments=vad_segments,
    )
    if not chunk_plan:
        return [], []

    if len(chunk_plan) == 1:
        return await _transcribe_single_chunk_openai(
            client=client,
            http_sem=http_sem,
            endpoint_url=endpoint_url,
            api_key=api_key,
            model=model,
            chunk_audio=src_path,
            chunk_dur_sec=eff_dur,
            language=language,
            prompt=prompt,
            format_state=format_state,
            tmp_dir=tmp_dir,
            slice_prefix=f"{track_label}_c0",
            vad_segments=vad_segments,
            preserve_disjoint_cuts=preserve_disjoint_cuts,
            on_proc=on_proc,
        )

    logger.info(
        "openai_asr chunking track=%s size=%.2fMiB dur=%.1fs -> %d chunks",
        track_label,
        file_size / (1024.0 * 1024.0),
        eff_dur,
        len(chunk_plan),
    )

    async def _run_chunk(idx: int, c_start: float, c_end: float) -> tuple[list[dict[str, Any]], list[Any]]:
        c_dur = max(0.2, c_end - c_start)
        chunk_file = tmp_dir / f"chunk_{track_label}_{idx:03d}.m4a"
        await _run_ffmpeg_slice_m4a(
            src_path,
            chunk_file,
            start_sec=c_start,
            duration_sec=c_dur,
            on_proc=on_proc,
        )
        local_vad = _slice_vad_segments_for_chunk(vad_segments, c_start, c_end)
        sents, raws = await _transcribe_single_chunk_openai(
            client=client,
            http_sem=http_sem,
            endpoint_url=endpoint_url,
            api_key=api_key,
            model=model,
            chunk_audio=chunk_file,
            chunk_dur_sec=c_dur,
            language=language,
            prompt=prompt,
            format_state=format_state,
            tmp_dir=tmp_dir,
            slice_prefix=f"{track_label}_c{idx}",
            vad_segments=local_vad or None,
            preserve_disjoint_cuts=preserve_disjoint_cuts,
            on_proc=on_proc,
        )
        offset_ms = int(round(c_start * 1000))
        chunk_end_ms = int(round(c_end * 1000))
        shifted: list[dict[str, Any]] = []
        for s in sents:
            item = dict(s)
            b = max(0, int(s.get("begin_time", 0))) + offset_ms
            e = max(b + 100, min(chunk_end_ms + 1000, int(s.get("end_time", 0)) + offset_ms))
            item["begin_time"] = b
            item["end_time"] = e
            if isinstance(s.get("words"), list):
                item["words"] = [
                    {
                        "text": w["text"],
                        "begin_time": max(0, int(w.get("begin_time", 0))) + offset_ms,
                        "end_time": max(0, int(w.get("end_time", 0))) + offset_ms,
                    }
                    for w in s["words"]
                ]
            shifted.append(item)
        return shifted, raws

    # Probe chunk 0 first when format_state is still "auto" so remaining chunks inherit negotiated format cleanly
    all_sents: list[dict[str, Any]] = []
    all_raws: list[Any] = []
    if format_state.get("mode") == "auto" and len(chunk_plan) > 1:
        s0, r0 = await _run_chunk(0, chunk_plan[0][0], chunk_plan[0][1])
        all_sents.extend(s0)
        all_raws.extend(r0)
        rest_results = await asyncio.gather(
            *(_run_chunk(i, s, e) for i, (s, e) in enumerate(chunk_plan[1:], start=1))
        )
        for ss, rr in rest_results:
            all_sents.extend(ss)
            all_raws.extend(rr)
    else:
        chunk_results = await asyncio.gather(
            *(_run_chunk(i, s, e) for i, (s, e) in enumerate(chunk_plan))
        )
        for ss, rr in chunk_results:
            all_sents.extend(ss)
            all_raws.extend(rr)

    all_sents.sort(key=lambda x: (x["begin_time"], x["end_time"]))
    return all_sents, all_raws


async def test_openai_asr_connection(
    cfg: AppConfig,
    base_url: Optional[str] = None,
    api_key: Optional[str] = None,
    model: Optional[str] = None,
    prompt: Optional[str] = None,
) -> dict[str, Any]:
    """
    Validate OpenAI-compatible ASR connectivity, authentication and model validity by sending
    an in-memory 0.5s 16kHz mono silence WAV to POST .../audio/transcriptions.
    """
    t0 = time.monotonic()
    use_model = (model if model and model.strip() else cfg.openai_asr_model).strip() or "whisper-1"
    raw_base = base_url.strip() if isinstance(base_url, str) and base_url.strip() else cfg.openai_asr_base_url

    try:
        endpoint_url = build_openai_transcriptions_url(raw_base)
    except ValueError as exc:
        return {
            "ok": False,
            "provider": "openai_compatible",
            "model": use_model,
            "latency_ms": 0,
            "message": str(exc),
        }

    local_srv = is_local_asr_url(raw_base)
    use_key = resolve_api_key(api_key, cfg.openai_asr_api_key, raw_base, cfg.openai_asr_base_url)

    if not use_key and not local_srv:
        return {
            "ok": False,
            "provider": "openai_compatible",
            "model": use_model,
            "latency_ms": 0,
            "message": "未配置 OpenAI 兼容 ASR API Key（本机 127.0.0.1 / localhost 服务可留空）",
        }

    wav_bytes = generate_silence_wav_bytes(duration_sec=0.5, sample_rate=16000)
    headers: dict[str, str] = {}
    if use_key:
        headers["Authorization"] = f"Bearer {use_key}"

    data: dict[str, str] = {
        "model": use_model,
        "response_format": "json",
    }
    use_prompt = prompt.strip() if isinstance(prompt, str) and prompt.strip() else ""
    if use_prompt:
        data["prompt"] = use_prompt[:500]

    timeout = httpx.Timeout(connect=10.0, read=25.0, write=15.0, pool=10.0)
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.post(
                endpoint_url,
                headers=headers,
                data=data,
                files={"file": ("test_silence.wav", wav_bytes, "audio/wav")},
            )
            if resp.status_code in (400, 422) and "prompt" in data:
                err_txt = _extract_openai_error(resp).lower()
                if "prompt" in err_txt:
                    data.pop("prompt", None)
                    resp = await client.post(
                        endpoint_url,
                        headers=headers,
                        data=data,
                        files={"file": ("test_silence.wav", wav_bytes, "audio/wav")},
                    )

        latency_ms = int(round((time.monotonic() - t0) * 1000))
        if resp.status_code == 200:
            payload = _decode_response_payload(resp)
            if isinstance(payload, dict) and payload.get("error"):
                return {
                    "ok": False,
                    "provider": "openai_compatible",
                    "model": use_model,
                    "latency_ms": latency_ms,
                    "message": _format_friendly_http_error(400, _extract_openai_error(resp), use_model, endpoint_url),
                }
            local_note = "，本机免 Key 模式" if (local_srv and not use_key) else ""
            return {
                "ok": True,
                "provider": "openai_compatible",
                "model": use_model,
                "latency_ms": latency_ms,
                "message": f"OpenAI 兼容 ASR 连通正常（模型：{use_model}{local_note}，耗时 {latency_ms}ms）",
            }

        return {
            "ok": False,
            "provider": "openai_compatible",
            "model": use_model,
            "latency_ms": latency_ms,
            "message": _format_friendly_http_error(
                resp.status_code, _extract_openai_error(resp), use_model, endpoint_url
            ),
        }
    except httpx.TimeoutException:
        latency_ms = int(round((time.monotonic() - t0) * 1000))
        return {
            "ok": False,
            "provider": "openai_compatible",
            "model": use_model,
            "latency_ms": latency_ms,
            "message": f"连接 OpenAI 兼容 ASR 超时（{endpoint_url}），请检查网络或服务响应速度",
        }
    except httpx.ConnectError as exc:
        latency_ms = int(round((time.monotonic() - t0) * 1000))
        hint = "请确认本机 Whisper 服务已启动且端口正确" if local_srv else "请检查接口地址与网络连接"
        return {
            "ok": False,
            "provider": "openai_compatible",
            "model": use_model,
            "latency_ms": latency_ms,
            "message": f"无法连接到 ASR 服务（{endpoint_url}），{hint}：{exc}",
        }
    except Exception as exc:
        latency_ms = int(round((time.monotonic() - t0) * 1000))
        return {
            "ok": False,
            "provider": "openai_compatible",
            "model": use_model,
            "latency_ms": latency_ms,
            "message": f"测试 ASR 连接异常：{exc}",
        }


async def transcribe_meeting_openai(
    meeting_dir: Path,
    cfg: AppConfig,
    on_progress: Optional[Callable[[int, str], None]] = None,
    on_proc: Optional[ProcCallback] = None,
) -> tuple[list[TranscriptSegment], dict[str, str], list[SpeakerInfo]]:
    """
    Transcribe meeting audio using an OpenAI-compatible `/audio/transcriptions` endpoint.
    - Supports OpenAI Whisper, SiliconFlow SenseVoiceSmall, Groq Whisper, Faster-Whisper, Speaches, whisper.cpp.
    - Full dual-track echo gate & VAD compaction parity with DashScope ("我" vs "参会人").
    - Automatic >20MiB / >900s slicing into temp dir (auto-cleaned) with max-2 concurrency & exact offsets.
    - Automatic `verbose_json` -> `json` + VAD/silence segmentation fallback.
    """
    endpoint_url = build_openai_transcriptions_url(cfg.openai_asr_base_url)
    api_key = (cfg.openai_asr_api_key or "").strip()
    model = (cfg.openai_asr_model or "").strip() or "whisper-1"
    if not api_key and not is_local_asr_url(cfg.openai_asr_base_url):
        raise RuntimeError(
            "未配置 OpenAI 兼容 ASR API Key，请在「设置 → 语音识别 (ASR)」中填入后再试（本机 127.0.0.1/localhost 服务可留空）"
        )

    language = map_language_hints_to_iso639_1(cfg.asr_language_hints)
    prompt = (cfg.openai_asr_prompt or "").strip() or None

    meeting_id = meeting_dir.name
    capture_meta = load_capture_meta(meeting_dir)
    tracks = find_track_files(meeting_dir)
    remote_audio = tracks["remote"]
    mic_audio = tracks["mic"]
    mixed_audio = tracks["mixed"]
    recording_mp4 = meeting_dir / "recording.mp4"

    use_dual = cfg.asr_track_mode == "dual_track" and (remote_audio is not None or mic_audio is not None)

    t_start = time.monotonic()
    tmp_dir = Path(tempfile.mkdtemp(prefix=f"meetnote_asr_openai_{meeting_id[:16]}_"))
    format_state: dict[str, Any] = {"mode": "auto", "drop_prompt": False}
    http_sem = asyncio.Semaphore(OPENAI_MAX_CONCURRENCY)
    raw_dump: dict[str, Any] = {
        "provider": "openai_compatible",
        "model": model,
        "endpoint": endpoint_url,
        "language": language,
        "mode": "dual_track" if use_dual else "mixed_single",
    }

    try:
        async with httpx.AsyncClient() as client:
            if use_dual:
                if on_progress:
                    on_progress(10, f"正在分析双轨语音活跃度与回声门控（OpenAI 兼容 · {model}）...")
                rem_act, mic_act = await asyncio.gather(
                    detect_audio_activity_and_vad(remote_audio, "remote", capture_meta, on_proc=on_proc),
                    detect_audio_activity_and_vad(mic_audio, "mic", capture_meta, on_proc=on_proc),
                )

                tasks = []
                task_labels: list[str] = []
                mic_timeline_map: list[tuple[int, int, int]] = []
                acoustic_echo_detected = False
                mic_env_20ms: list[float] = list(mic_act.get("env_20ms") or [])
                mic_speech_diag: dict[str, Any] = dict(mic_act.get("speech_diag") or {})
                mic_thresh_lin: float = float(
                    mic_speech_diag.get("threshold_lin") or (10.0 ** (MIC_SPEECH_FLOOR_DB / 20.0))
                )
                raw_dump["mic_speech_gate"] = {
                    k: v for k, v in mic_speech_diag.items() if k != "speech_segments"
                }

                if rem_act["has_signal"] and remote_audio is not None:
                    tasks.append(
                        _transcribe_track_openai(
                            client=client,
                            http_sem=http_sem,
                            endpoint_url=endpoint_url,
                            api_key=api_key,
                            model=model,
                            audio_path=remote_audio,
                            duration_sec=float(rem_act["duration"]),
                            language=language,
                            prompt=prompt,
                            format_state=format_state,
                            tmp_dir=tmp_dir,
                            track_label="remote",
                            vad_segments=rem_act.get("speech_segments") or None,
                            preserve_disjoint_cuts=False,
                            on_proc=on_proc,
                        )
                    )
                    task_labels.append("remote")

                if mic_act["has_signal"] and mic_audio is not None:
                    compact_m4a = tmp_dir / "_asr_mic_compact.m4a"
                    mic_upload_path, mic_timeline_map, mic_diag = await prepare_vad_compacted_audio(
                        mic_path=mic_audio,
                        remote_path=remote_audio if rem_act["has_signal"] else None,
                        out_m4a=compact_m4a,
                        base_vad_segments=mic_act.get("speech_segments"),
                        total_duration_sec=float(mic_act["duration"]),
                        mic_env=mic_env_20ms or None,
                        on_proc=on_proc,
                    )
                    raw_dump["mic_vad_diag"] = mic_diag
                    acoustic_echo_detected = bool(mic_diag.get("echo_gate", {}).get("echo_detected"))

                    if not mic_diag.get("all_bleed") and not mic_diag.get("no_speech"):
                        mic_dur_for_job = (
                            (mic_diag.get("compact_ms", 0) / 1000.0)
                            if mic_diag.get("compacted")
                            else float(mic_act["duration"])
                        )
                        compact_vad = (
                            [{"start_ms": cs, "end_ms": ce} for cs, ce, _ in mic_timeline_map]
                            if mic_timeline_map
                            else (mic_act.get("speech_segments") or None)
                        )
                        tasks.append(
                            _transcribe_track_openai(
                                client=client,
                                http_sem=http_sem,
                                endpoint_url=endpoint_url,
                                api_key=api_key,
                                model=model,
                                audio_path=mic_upload_path,
                                duration_sec=max(0.2, mic_dur_for_job),
                                language=language,
                                prompt=prompt,
                                format_state=format_state,
                                tmp_dir=tmp_dir,
                                track_label="mic",
                                vad_segments=compact_vad,
                                preserve_disjoint_cuts=bool(mic_timeline_map),
                                on_proc=on_proc,
                            )
                        )
                        task_labels.append("mic")
                    else:
                        logger.info(
                            "openai_asr mic skipped after echo/vad gate: meeting=%s diag=%s",
                            meeting_id,
                            mic_diag,
                        )

                if not tasks:
                    if mixed_audio is not None or recording_mp4.exists():
                        use_dual = False
                    else:
                        return [], {}, []

                if use_dual:
                    if on_progress:
                        track_desc = " + ".join(
                            "参会人音轨" if t == "remote" else "我的麦克风音轨(VAD精简)"
                            for t in task_labels
                        )
                        on_progress(45, f"正在调用 OpenAI 兼容 ASR（{model}）转写：{track_desc}...")

                    results = await asyncio.gather(*tasks)
                    remote_segs: list[TranscriptSegment] = []
                    mic_segs: list[TranscriptSegment] = []
                    remote_id_order: dict[str, int] = {}
                    mic_energy_dropped = 0

                    for label, (raw_sentences, raw_json_list) in zip(task_labels, results):
                        raw_dump[label] = raw_json_list
                        if label == "remote":
                            for s in raw_sentences:
                                text = (s.get("text") or "").strip()
                                if not text:
                                    continue
                                raw_sid = str(s.get("speaker_id") if s.get("speaker_id") is not None else "0")
                                if raw_sid not in remote_id_order:
                                    remote_id_order[raw_sid] = len(remote_id_order)
                                ord_idx = remote_id_order[raw_sid]
                                remote_segs.append(
                                    TranscriptSegment(
                                        id="",
                                        speaker_id=f"remote_{ord_idx}",
                                        speaker_name=f"发言人 {_speaker_letter(ord_idx)}",
                                        source="remote",
                                        begin_ms=int(s.get("begin_time", 0)),
                                        end_ms=int(s.get("end_time", 0)),
                                        text=text,
                                    )
                                )
                        else:
                            my_name = cfg.my_display_name or "我"
                            for s in raw_sentences:
                                projected = reproject_mic_sentence(s, mic_timeline_map, speaker_name=my_name)
                                for seg in projected:
                                    if mic_env_20ms:
                                        ok, peak_db = verify_mic_segment_energy(
                                            seg.begin_ms,
                                            seg.end_ms,
                                            mic_env_20ms,
                                            mic_thresh_lin,
                                            frame_ms=20,
                                        )
                                        if not ok:
                                            mic_energy_dropped += 1
                                            logger.info(
                                                "openai_asr mic dropped low-energy hallucination: meeting=%s span=%d..%dms peak=%.1fdB text=%r",
                                                meeting_id,
                                                seg.begin_ms,
                                                seg.end_ms,
                                                peak_db,
                                                seg.text[:40],
                                            )
                                            continue
                                    mic_segs.append(seg)

                    before_echo = len(mic_segs)
                    mic_segs = _filter_mic_echo_bleed(
                        remote_segs,
                        mic_segs,
                        acoustic_echo_detected=acoustic_echo_detected,
                    )
                    mic_echo_dropped = before_echo - len(mic_segs)

                    remote_segs, ghost_merged = merge_ghost_remote_speakers(remote_segs)
                    combined = _merge_consecutive_segments(remote_segs + mic_segs)
                    speakers_map, stats = compute_speaker_stats(combined)
                    raw_dump["negotiated_format"] = format_state.get("mode")
                    logger.info(
                        "openai_asr dual done: meeting=%s model=%s format=%s tracks=%s remote_segs=%d mic_segs=%d mic_energy_drop=%d mic_echo_drop=%d ghost_merged=%d final_segs=%d speakers=%d elapsed=%.2fs",
                        meeting_id,
                        model,
                        format_state.get("mode"),
                        task_labels,
                        len(remote_segs),
                        len(mic_segs),
                        mic_energy_dropped,
                        mic_echo_dropped,
                        ghost_merged,
                        len(combined),
                        len(speakers_map),
                        time.monotonic() - t_start,
                    )
                    try:
                        atomic_write_text(
                            meeting_dir / "asr_raw.json",
                            json.dumps(raw_dump, ensure_ascii=False),
                        )
                    except Exception:
                        pass
                    if on_progress:
                        on_progress(
                            100,
                            f"OpenAI 兼容 ASR（{model}）转写完成，共识别 {len(speakers_map)} 位发言人、{len(combined)} 段发言",
                        )
                    return combined, speakers_map, stats

            # Single-track mixed / imported mode
            src_audio = (
                mixed_audio
                if mixed_audio is not None
                else (
                    recording_mp4
                    if recording_mp4.exists()
                    else (remote_audio or mic_audio)
                )
            )
            if src_audio is None or not src_audio.exists():
                raise RuntimeError("未找到可转写的音频文件")

            probe = await probe_media(src_audio, on_proc=on_proc)
            if not probe.get("has_audio"):
                return [], {}, []
            dur_sec = float(probe.get("duration") or 0.0)
            file_size = src_audio.stat().st_size if src_audio.exists() else 0

            if on_progress:
                on_progress(45, f"正在调用 OpenAI 兼容 ASR（{model}）转写音频...")

            # Pre-run VAD when large/long so chunk splits align cleanly to silence valleys
            pre_vad: Optional[list[dict[str, int]]] = None
            if file_size > OPENAI_MAX_UPLOAD_BYTES or dur_sec > OPENAI_MAX_SINGLE_DURATION_SEC:
                act = await detect_audio_activity_and_vad(src_audio, silence_db=-40.0, min_silence_sec=0.8, on_proc=on_proc)
                pre_vad = list(act.get("speech_segments") or []) or None

            raw_sentences, raw_json_list = await _transcribe_track_openai(
                client=client,
                http_sem=http_sem,
                endpoint_url=endpoint_url,
                api_key=api_key,
                model=model,
                audio_path=src_audio,
                duration_sec=dur_sec,
                language=language,
                prompt=prompt,
                format_state=format_state,
                tmp_dir=tmp_dir,
                track_label="mixed",
                vad_segments=pre_vad,
                preserve_disjoint_cuts=False,
                on_proc=on_proc,
            )
            raw_dump["mixed"] = raw_json_list
            raw_dump["negotiated_format"] = format_state.get("mode")

            spk_order: dict[str, int] = {}
            segs: list[TranscriptSegment] = []
            for s in raw_sentences:
                text = (s.get("text") or "").strip()
                if not text:
                    continue
                raw_sid = str(s.get("speaker_id") if s.get("speaker_id") is not None else "0")
                if raw_sid not in spk_order:
                    spk_order[raw_sid] = len(spk_order)
                ord_idx = spk_order[raw_sid]
                segs.append(
                    TranscriptSegment(
                        id="",
                        speaker_id=f"speaker_{ord_idx}",
                        speaker_name=f"发言人 {_speaker_letter(ord_idx)}",
                        source="mixed",
                        begin_ms=int(s.get("begin_time", 0)),
                        end_ms=int(s.get("end_time", 0)),
                        text=text,
                    )
                )

            segs, ghost_merged = merge_ghost_remote_speakers(segs, id_prefix="speaker")
            merged = _merge_consecutive_segments(segs)
            speakers_map, stats = compute_speaker_stats(merged)
            logger.info(
                "openai_asr single done: meeting=%s model=%s format=%s raw_segs=%d ghost_merged=%d final_segs=%d speakers=%d elapsed=%.2fs",
                meeting_id,
                model,
                format_state.get("mode"),
                len(segs),
                ghost_merged,
                len(merged),
                len(speakers_map),
                time.monotonic() - t_start,
            )
            try:
                atomic_write_text(
                    meeting_dir / "asr_raw.json",
                    json.dumps(raw_dump, ensure_ascii=False),
                )
            except Exception:
                pass
            if on_progress:
                on_progress(
                    100,
                    f"OpenAI 兼容 ASR（{model}）转写完成，共识别 {len(speakers_map)} 位发言人、{len(merged)} 段发言",
                )
            return merged, speakers_map, stats
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
