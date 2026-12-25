from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import mimetypes
import re
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Optional

import httpx

from backend.compressor import (
    MIC_SPEECH_FLOOR_DB,
    ProcCallback,
    detect_audio_activity_and_vad,
    find_compact_entry_index,
    find_track_files,
    load_capture_meta,
    prepare_asr_m4a,
    prepare_vad_compacted_audio,
    probe_media,
    remap_compact_ms,
    verify_mic_segment_energy,
)
from backend.config import (
    resolve_api_key,
    CONFIG_PATH,
    AppConfig,
    load_config,
    save_config,
    validate_and_normalize_http_url,
)
from backend.models import SampleClip, SpeakerInfo, TranscriptSegment
from backend.storage import atomic_write_text, storage

logger = logging.getLogger("meetnote.asr")

# Safe ceiling well below DashScope's 2-hour diarization limit
MAX_DIARIZATION_CHUNK_SEC = 90 * 60   # 90 min
CHUNK_OVERLAP_SEC = 90                # 90 s overlap anchor for speaker stitching
TASK_RESUME_TTL_SEC = 23 * 3600       # DashScope result URL valid 24h

_PUNCT_RE = re.compile(r"[\s，。！？、；：“”‘’\"'.,!?;:\-\(\)（）【】\[\]~～…·]+")
_CJK_CHAR_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")
_HOTWORD_WEIGHT_RE = re.compile(r"^(.+?)\s*[:：]\s*([1-5])$")
_HOTWORD_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
_HOTWORD_ZH_ALLOWED_RE = re.compile(r"^[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaffA-Za-z0-9\-\.\+\s]+$")
_HOTWORD_EN_ALLOWED_RE = re.compile(r"^[A-Za-z0-9\-\.\+\'\s]+$")


def _speaker_letter(index: int) -> str:
    """0 -> A, 1 -> B, ..., 25 -> Z, 26 -> AA."""
    chars = []
    n = index
    while True:
        chars.append(chr(ord("A") + (n % 26)))
        n = n // 26 - 1
        if n < 0:
            break
    return "".join(reversed(chars))


def _norm_text(text: str) -> str:
    return _PUNCT_RE.sub("", (text or "").strip().lower())


def _lcs_len(a: str, b: str) -> int:
    """Fast longest common substring length for unidirectional bleed coverage."""
    if not a or not b:
        return 0
    if len(a) > len(b):
        # For coverage we only care about common contiguous runs; keep DP O(min(m,n)) memory
        short, long_ = b, a
    else:
        short, long_ = a, b
    prev = [0] * (len(short) + 1)
    best = 0
    for ch_l in long_:
        cur = [0] * (len(short) + 1)
        for j, ch_s in enumerate(short, start=1):
            if ch_l == ch_s:
                val = prev[j - 1] + 1
                cur[j] = val
                if val > best:
                    best = val
        prev = cur
    return best


def _char_overlap_ratio(needle: str, haystack: str) -> float:
    """Unidirectional multiset character recall + contiguous substring boost (robust to ASR reverb)."""
    n = _norm_text(needle)
    h = _norm_text(haystack)
    if not n or not h:
        return 0.0
    if n in h:
        return 1.0
    lcs = _lcs_len(n, h)
    # Character bag recall (handles scattered homophone drift)
    h_counts: dict[str, int] = {}
    for ch in h:
        h_counts[ch] = h_counts.get(ch, 0) + 1
    hit = 0
    for ch in n:
        c = h_counts.get(ch, 0)
        if c > 0:
            hit += 1
            h_counts[ch] = c - 1
    bag_recall = hit / len(n)
    lcs_ratio = lcs / len(n)
    return max(lcs_ratio, 0.55 * bag_recall + 0.45 * lcs_ratio)


async def _request_with_retry(
    client: httpx.AsyncClient,
    method: str,
    url: str,
    max_attempts: int = 3,
    **kwargs: Any,
) -> httpx.Response:
    last_exc: Optional[Exception] = None
    for attempt in range(max_attempts):
        try:
            resp = await client.request(method, url, **kwargs)
            if resp.status_code in (429, 500, 502, 503, 504) and attempt + 1 < max_attempts:
                await asyncio.sleep(1.5 * (2 ** attempt))
                continue
            return resp
        except (httpx.TimeoutException, httpx.TransportError) as exc:
            last_exc = exc
            if attempt + 1 < max_attempts:
                await asyncio.sleep(1.5 * (2 ** attempt))
                continue
            raise
    if last_exc:
        raise last_exc
    raise RuntimeError("HTTP 请求失败")


async def test_aliyun_connection(
    cfg: AppConfig,
    api_key: Optional[str] = None,
    base_url: Optional[str] = None,
    model: Optional[str] = None,
) -> dict[str, Any]:
    t0 = time.monotonic()
    asr_model = (model or cfg.aliyun_asr_model).strip() or "paraformer-v2"
    key = resolve_api_key(api_key, cfg.aliyun_api_key, base_url or cfg.aliyun_base_url, cfg.aliyun_base_url)
    if not key:
        return {
            "ok": False,
            "provider": "aliyun_dashscope",
            "model": asr_model,
            "latency_ms": 0,
            "message": "未配置阿里云百炼 API Key",
        }
    try:
        base = validate_and_normalize_http_url(
            base_url or cfg.aliyun_base_url,
            label="阿里云百炼接口地址",
        )
    except ValueError as exc:
        return {
            "ok": False,
            "provider": "aliyun_dashscope",
            "model": asr_model,
            "latency_ms": 0,
            "message": str(exc),
        }
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.get(
                f"{base}/uploads",
                headers={"Authorization": f"Bearer {key}"},
                params={"action": "getPolicy", "model": asr_model},
            )
            latency_ms = int(round((time.monotonic() - t0) * 1000))
            if resp.status_code == 200:
                try:
                    payload = resp.json()
                except Exception:
                    payload = {}
                if isinstance(payload, dict) and "data" in payload:
                    return {
                        "ok": True,
                        "provider": "aliyun_dashscope",
                        "model": asr_model,
                        "latency_ms": latency_ms,
                        "message": f"阿里云百炼连通正常（模型：{asr_model}，临时上传通道可用，耗时 {latency_ms}ms）",
                    }
            if resp.status_code in (401, 403):
                return {
                    "ok": False,
                    "provider": "aliyun_dashscope",
                    "model": asr_model,
                    "latency_ms": latency_ms,
                    "message": f"阿里云百炼鉴权失败（HTTP {resp.status_code}），请检查 API Key 是否正确",
                }
            return {
                "ok": False,
                "provider": "aliyun_dashscope",
                "model": asr_model,
                "latency_ms": latency_ms,
                "message": f"HTTP {resp.status_code}: {resp.text[:240]}",
            }
    except Exception as exc:
        latency_ms = int(round((time.monotonic() - t0) * 1000))
        return {
            "ok": False,
            "provider": "aliyun_dashscope",
            "model": asr_model,
            "latency_ms": latency_ms,
            "message": f"连接异常: {exc}",
        }


def sanitize_hotwords_for_dashscope(
    raw_words: list[str],
    default_weight: int = 4,
    max_entries: int = 200,
) -> tuple[list[dict[str, Any]], list[str]]:
    """
    Pre-clean & validate hotwords for DashScope speech-biasing so a single invalid/overlong word
    never causes the entire vocabulary batch to fail.
    Supports optional `word:weight` syntax (weight 1..5). Returns (valid_entries, dropped_words).
    """
    entries: list[dict[str, Any]] = []
    dropped: list[str] = []
    seen_keys: set[str] = set()
    base_weight = max(1, min(5, int(default_weight)))

    for raw in raw_words or []:
        s = re.sub(r"\s+", " ", str(raw or "").strip())
        if not s:
            continue
        if _HOTWORD_CONTROL_RE.search(s):
            dropped.append(s)
            continue

        weight = base_weight
        m_w = _HOTWORD_WEIGHT_RE.match(s)
        if m_w:
            cand_text = m_w.group(1).strip()
            if cand_text:
                s = cand_text
                weight = max(1, min(5, int(m_w.group(2))))

        # Strip wrapping quotes/brackets/punctuation that DashScope rejects
        s = s.strip(" ,，。！？、；：\"'“”‘’()（）[]【】")
        if not s:
            dropped.append(str(raw))
            continue

        has_cjk = bool(_CJK_CHAR_RE.search(s))
        if has_cjk:
            # DashScope speech-biasing Chinese limit: <= 10 Chinese chars (or <= 30 UTF-8 bytes & <= 15 chars for mixed)
            cjk_cnt = len(_CJK_CHAR_RE.findall(s))
            if (
                not _HOTWORD_ZH_ALLOWED_RE.fullmatch(s)
                or cjk_cnt > 10
                or len(s) > 15
                or len(s.encode("utf-8")) > 30
            ):
                dropped.append(s)
                continue
            lang = "zh"
            dedup_key = f"zh:{s}"
        else:
            # Pure English / ASCII technical term: must include at least one letter, <= 5 words, <= 32 chars
            if (
                not _HOTWORD_EN_ALLOWED_RE.fullmatch(s)
                or not any(ch.isalpha() for ch in s)
                or len(s) > 32
                or len(s.split()) > 5
            ):
                dropped.append(s)
                continue
            lang = "en"
            dedup_key = f"en:{s.lower()}"

        if dedup_key in seen_keys:
            continue
        seen_keys.add(dedup_key)
        entries.append({"text": s, "weight": weight, "lang": lang})
        if len(entries) >= max_entries:
            break

    return entries, dropped


def _persist_hotwords_state(
    cfg: AppConfig,
    vocab_id: str,
    vocab_hash: str,
    status: str,
    error: Optional[str],
) -> None:
    cfg.asr_vocabulary_id = vocab_id
    cfg.asr_vocabulary_hash = vocab_hash
    cfg.asr_hotwords_status = status
    cfg.asr_hotwords_error = error
    try:
        target = load_config() if CONFIG_PATH.exists() else cfg.model_copy(deep=True)
        target.asr_vocabulary_id = vocab_id
        target.asr_vocabulary_hash = vocab_hash
        target.asr_hotwords_status = status
        target.asr_hotwords_error = error
        save_config(target)
    except Exception as exc:
        logger.warning("persist hotwords state failed: %s", exc)


def _extract_dashscope_error(resp: httpx.Response) -> str:
    try:
        data = resp.json()
        if isinstance(data, dict):
            code = data.get("code") or ""
            msg = data.get("message") or (data.get("output") or {}).get("message") or ""
            if code and msg:
                return f"{code}: {msg}"[:240]
            if msg:
                return str(msg)[:240]
    except Exception:
        pass
    return f"HTTP {resp.status_code}: {resp.text[:200]}"


async def sync_hotwords_vocabulary(
    cfg: AppConfig,
    force_recreate: bool = False,
) -> tuple[Optional[str], str, Optional[str]]:
    """
    Maintain long-term DashScope speech-biasing vocabulary from settings `asr_hotwords`.
    Returns `(vocab_id, status, error)` where status is `"idle" | "synced" | "error"` and persists state:
    - Clearing `asr_hotwords` actively deletes/unbinds the remote vocabulary and resets `asr_vocabulary_id`.
    - Changing `aliyun_asr_model` or `aliyun_api_key` rebuilds the vocabulary cleanly.
    - Pre-cleans & validates entries (weight/lang/length) so invalid terms never fail the entire batch.
    """
    raw_words = [str(w).strip() for w in (cfg.asr_hotwords or []) if w and str(w).strip()]
    base = (cfg.aliyun_base_url or "https://dashscope.aliyuncs.com/api/v1").rstrip("/")
    headers = {
        "Authorization": f"Bearer {cfg.aliyun_api_key}",
        "Content-Type": "application/json",
    }

    # Case 1: Hotwords cleared -> actively delete/unbind DashScope vocabulary & clear local ID
    if not raw_words:
        old_vid = (cfg.asr_vocabulary_id or "").strip()
        if old_vid and cfg.aliyun_api_key:
            try:
                async with httpx.AsyncClient(timeout=20.0) as client:
                    del_payload = {
                        "model": "speech-biasing",
                        "input": {
                            "action": "delete_vocabulary",
                            "vocabulary_id": old_vid,
                        },
                    }
                    r_del = await client.post(
                        f"{base}/services/audio/asr/customization",
                        headers=headers,
                        json=del_payload,
                    )
                    if r_del.status_code != 200:
                        logger.info(
                            "dashscope delete_vocabulary(%s) returned %s (still unbinding locally)",
                            old_vid,
                            r_del.status_code,
                        )
            except Exception as exc:
                logger.warning("dashscope delete_vocabulary(%s) exception (still unbinding): %s", old_vid, exc)
        _persist_hotwords_state(cfg, "", "", "idle", None)
        return None, "idle", None

    if not cfg.aliyun_api_key:
        err = "未配置阿里云百炼 API Key，热词暂未同步"
        _persist_hotwords_state(cfg, "", "", "error", err)
        return None, "error", err

    vocab_entries, dropped_words = sanitize_hotwords_for_dashscope(raw_words)
    if dropped_words:
        logger.info("hotwords pre-clean dropped %d invalid/overlong word(s): %s", len(dropped_words), dropped_words[:8])
    if not vocab_entries:
        err = f"已过滤 {len(dropped_words)} 条不合规/超长热词，当前无有效词条可同步（中文≤10字，英文≤5词）"
        _persist_hotwords_state(cfg, "", "", "error", err)
        return None, "error", err

    key_fp = hashlib.sha256(cfg.aliyun_api_key.encode("utf-8")).hexdigest()[:8]
    hash_payload = [
        base,
        key_fp,
        cfg.aliyun_asr_model,
        [(e["text"], e["weight"], e["lang"]) for e in vocab_entries],
    ]
    words_hash = hashlib.sha256(
        json.dumps(hash_payload, ensure_ascii=False).encode("utf-8")
    ).hexdigest()[:16]

    if (
        not force_recreate
        and cfg.asr_vocabulary_id
        and cfg.asr_vocabulary_hash == words_hash
        and cfg.asr_hotwords_status == "synced"
    ):
        return cfg.asr_vocabulary_id, "synced", None

    try:
        async with httpx.AsyncClient(timeout=20.0) as client:
            if cfg.asr_vocabulary_id and not force_recreate:
                upd_payload = {
                    "model": "speech-biasing",
                    "input": {
                        "action": "update_vocabulary",
                        "vocabulary_id": cfg.asr_vocabulary_id,
                        "vocabulary": vocab_entries,
                    },
                }
                r = await client.post(
                    f"{base}/services/audio/asr/customization",
                    headers=headers,
                    json=upd_payload,
                )
                if r.status_code == 200:
                    _persist_hotwords_state(cfg, cfg.asr_vocabulary_id, words_hash, "synced", None)
                    return cfg.asr_vocabulary_id, "synced", None
                logger.warning(
                    "dashscope update_vocabulary(%s) failed (%s), falling back to create_vocabulary",
                    cfg.asr_vocabulary_id,
                    _extract_dashscope_error(r),
                )

            create_payload = {
                "model": "speech-biasing",
                "input": {
                    "action": "create_vocabulary",
                    "target_model": cfg.aliyun_asr_model,
                    "prefix": "meetnote",
                    "vocabulary": vocab_entries,
                },
            }
            r = await client.post(
                f"{base}/services/audio/asr/customization",
                headers=headers,
                json=create_payload,
            )
            if r.status_code == 200:
                vid = (r.json().get("output") or {}).get("vocabulary_id")
                if vid:
                    old_vid = (cfg.asr_vocabulary_id or "").strip()
                    if force_recreate and old_vid and old_vid != vid:
                        # Best-effort cleanup of stale remote vocabulary
                        try:
                            await client.post(
                                f"{base}/services/audio/asr/customization",
                                headers=headers,
                                json={
                                    "model": "speech-biasing",
                                    "input": {"action": "delete_vocabulary", "vocabulary_id": old_vid},
                                },
                            )
                        except Exception:
                            pass
                    _persist_hotwords_state(cfg, vid, words_hash, "synced", None)
                    return vid, "synced", None
                err = f"阿里云热词接口未返回 vocabulary_id: {r.text[:180]}"
                _persist_hotwords_state(cfg, "" if force_recreate else cfg.asr_vocabulary_id, "", "error", err)
                return (None if force_recreate else (cfg.asr_vocabulary_id or None)), "error", err

            err = f"热词同步失败（{_extract_dashscope_error(r)}）"
            keep_vid = "" if force_recreate else (cfg.asr_vocabulary_id or "")
            _persist_hotwords_state(cfg, keep_vid, "", "error", err)
            return (keep_vid or None), "error", err
    except Exception as exc:
        err = f"热词同步网络异常：{exc}"
        keep_vid = "" if force_recreate else (cfg.asr_vocabulary_id or "")
        _persist_hotwords_state(cfg, keep_vid, "", "error", err)
        return (keep_vid or None), "error", err


async def _upload_to_dashscope_temp_oss(
    client: httpx.AsyncClient,
    cfg: AppConfig,
    audio_path: Path,
) -> str:
    """Stream-upload local audio file to DashScope temp OSS (zero full-file RAM buffering)."""
    base = cfg.aliyun_base_url.rstrip("/")
    policy_resp = await _request_with_retry(
        client,
        "GET",
        f"{base}/uploads",
        headers={"Authorization": f"Bearer {cfg.aliyun_api_key}"},
        params={"action": "getPolicy", "model": cfg.aliyun_asr_model},
        timeout=20.0,
    )
    if policy_resp.status_code != 200:
        raise RuntimeError(f"获取阿里云临时上传凭证失败 ({policy_resp.status_code}): {policy_resp.text[:300]}")

    payload = policy_resp.json()
    data = payload.get("data")
    if not data or "upload_host" not in data:
        raise RuntimeError(f"阿里云上传凭证返回异常: {payload}")

    upload_dir = data["upload_dir"].rstrip("/")
    unique_name = f"{uuid.uuid4().hex[:8]}_{audio_path.name}"
    obj_key = f"{upload_dir}/{unique_name}"
    mime, _ = mimetypes.guess_type(str(audio_path))
    mime = mime or ("audio/mp4" if audio_path.suffix.lower() == ".m4a" else "audio/mpeg")

    # Stream file handle directly instead of audio_path.read_bytes()
    with open(audio_path, "rb") as fp:
        files = {
            "OSSAccessKeyId": (None, data["oss_access_key_id"]),
            "Signature": (None, data["signature"]),
            "policy": (None, data["policy"]),
            "x-oss-object-acl": (None, data.get("x_oss_object_acl", "private")),
            "x-oss-forbid-overwrite": (None, data.get("x_oss_forbid_overwrite", "true")),
            "key": (None, obj_key),
            "success_action_status": (None, "200"),
            "file": (unique_name, fp, mime),
        }
        up_resp = await _request_with_retry(
            client,
            "POST",
            data["upload_host"],
            files=files,
            timeout=httpx.Timeout(300.0, connect=20.0),
        )
    if up_resp.status_code not in (200, 204):
        raise RuntimeError(f"上传音频到阿里云临时空间失败 ({up_resp.status_code}): {up_resp.text[:300]}")

    return f"oss://{obj_key}"


async def _poll_dashscope_task(
    client: httpx.AsyncClient,
    cfg: AppConfig,
    task_id: str,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Poll DashScope async task with transient error retries; returns (sentences, raw_json)."""
    base = cfg.aliyun_base_url.rstrip("/")
    poll_url = f"{base}/tasks/{task_id}"
    headers = {"Authorization": f"Bearer {cfg.aliyun_api_key}"}

    for attempt in range(420):  # up to ~20 min max
        await asyncio.sleep(1.5 if attempt < 20 else 3.0)
        q_resp = await _request_with_retry(client, "GET", poll_url, headers=headers, timeout=20.0)
        if q_resp.status_code != 200:
            raise RuntimeError(f"查询识别进度失败 ({q_resp.status_code}): {q_resp.text[:300]}")

        q_data = q_resp.json()
        output = q_data.get("output", {})
        status = output.get("task_status", "")
        if status == "SUCCEEDED":
            results = output.get("results") or []
            if not results:
                return [], {}
            sub = results[0]
            if sub.get("subtask_status") == "FAILED":
                raise RuntimeError(f"音频转写子任务失败: {sub.get('message') or sub}")
            t_url = sub.get("transcription_url")
            if not t_url:
                return [], {}
            t_resp = await _request_with_retry(client, "GET", t_url, timeout=60.0)
            if t_resp.status_code != 200:
                raise RuntimeError(f"下载转写结果失败 ({t_resp.status_code})")
            t_json = t_resp.json()
            sentences: list[dict[str, Any]] = []
            for tr in t_json.get("transcripts", []):
                sentences.extend(tr.get("sentences", []))
            return sentences, t_json
        if status in ("FAILED", "CANCELED"):
            msg = output.get("message") or q_data.get("message") or str(output)
            raise RuntimeError(f"阿里云语音识别任务失败: {msg}")

    raise RuntimeError("阿里云语音识别任务轮询超时")


async def _run_single_transcription_job(
    client: httpx.AsyncClient,
    cfg: AppConfig,
    audio_file: Path,
    diarization: bool,
    meeting_id: str,
    job_step: str,
    speaker_count_hint: Optional[int] = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """
    Crash-resilient idempotent transcription job:
    1. Checks SQLite `pipeline_jobs` for a live <23h `external_task_id` and resumes polling without re-billing!
    2. Otherwise uploads (streamed) & submits with disfluency removal, timestamp alignment & optional vocabulary_id.
    """
    existing_job = storage.get_pipeline_job(meeting_id, job_step)
    if (
        existing_job
        and existing_job.get("external_task_id")
        and (time.time() - existing_job.get("updated_at", 0.0)) < TASK_RESUME_TTL_SEC
        and existing_job.get("status") in ("running", "submitted", "failed")
    ):
        try:
            task_id = existing_job["external_task_id"]
            sentences, raw_json = await _poll_dashscope_task(client, cfg, task_id)
            storage.upsert_pipeline_job(meeting_id, job_step, "succeeded", external_task_id=task_id)
            return sentences, raw_json
        except Exception:
            # If cached task failed/expired on DashScope, fall through to fresh submission
            pass

    oss_url = await _upload_to_dashscope_temp_oss(client, cfg, audio_file)
    base = cfg.aliyun_base_url.rstrip("/")
    params: dict[str, Any] = {
        "language_hints": cfg.asr_language_hints or ["zh", "en"],
        "diarization_enabled": diarization,
        "disfluency_removal_enabled": True,
        "timestamp_alignment_enabled": True,
    }
    if diarization and speaker_count_hint and speaker_count_hint >= 2:
        params["speaker_count"] = int(speaker_count_hint)
    if cfg.asr_vocabulary_id:
        params["vocabulary_id"] = cfg.asr_vocabulary_id

    submit_resp = await _request_with_retry(
        client,
        "POST",
        f"{base}/services/audio/asr/transcription",
        headers={
            "Authorization": f"Bearer {cfg.aliyun_api_key}",
            "Content-Type": "application/json",
            "X-DashScope-Async": "enable",
            "X-DashScope-OssResourceResolve": "enable",
        },
        json={
            "model": cfg.aliyun_asr_model,
            "input": {"file_urls": [oss_url]},
            "parameters": params,
        },
        timeout=30.0,
    )
    # On HTTP 400 with vocabulary_id, strip ONLY vocabulary_id while preserving disfluency & timestamp alignment!
    if submit_resp.status_code == 400 and "vocabulary_id" in params:
        logger.warning(
            "dashscope submit returned 400 with vocabulary_id=%s; retrying without vocabulary_id (keeping disfluency_removal & timestamp_alignment)",
            params.get("vocabulary_id"),
        )
        params.pop("vocabulary_id", None)
        submit_resp = await _request_with_retry(
            client,
            "POST",
            f"{base}/services/audio/asr/transcription",
            headers={
                "Authorization": f"Bearer {cfg.aliyun_api_key}",
                "Content-Type": "application/json",
                "X-DashScope-Async": "enable",
                "X-DashScope-OssResourceResolve": "enable",
            },
            json={
                "model": cfg.aliyun_asr_model,
                "input": {"file_urls": [oss_url]},
                "parameters": params,
            },
            timeout=30.0,
        )

    if submit_resp.status_code != 200:
        raise RuntimeError(f"提交阿里云语音识别任务失败 ({submit_resp.status_code}): {submit_resp.text[:300]}")

    submit_data = submit_resp.json()
    task_id = submit_data.get("output", {}).get("task_id")
    if not task_id:
        raise RuntimeError(f"阿里云未返回 task_id: {submit_data}")

    # Persist task_id & oss_url immediately for zero-rebill crash recovery
    storage.upsert_pipeline_job(
        meeting_id,
        job_step,
        "running",
        external_task_id=task_id,
        oss_url=oss_url,
        increment_attempts=True,
    )

    try:
        sentences, raw_json = await _poll_dashscope_task(client, cfg, task_id)
        storage.upsert_pipeline_job(meeting_id, job_step, "succeeded", external_task_id=task_id)
        return sentences, raw_json
    except Exception as exc:
        storage.upsert_pipeline_job(
            meeting_id, job_step, "failed", external_task_id=task_id, error=str(exc)
        )
        raise


def _solve_max_weight_bipartite(scores: dict[str, dict[str, float]]) -> dict[str, str]:
    """
    Optimal one-to-one bipartite assignment (chunk_next speaker -> chunk_prev speaker).
    Uses exact backtracking/branch-and-bound for <=10 speakers, greedy sorted fallback for >10.
    """
    left_nodes = [k for k, v in scores.items() if v]
    if not left_nodes:
        return {}

    if len(left_nodes) <= 10:
        best_val = -1.0
        best_map: dict[str, str] = {}

        def dfs(idx: int, used_right: set[str], cur_val: float, cur_map: dict[str, str]) -> None:
            nonlocal best_val, best_map
            if idx == len(left_nodes):
                if cur_val > best_val:
                    best_val = cur_val
                    best_map = dict(cur_map)
                return
            ln = left_nodes[idx]
            # Option 1: match with an unused right node
            for rn, w in sorted(scores[ln].items(), key=lambda kv: -kv[1]):
                if rn not in used_right and w > 0:
                    used_right.add(rn)
                    cur_map[ln] = rn
                    dfs(idx + 1, used_right, cur_val + w, cur_map)
                    del cur_map[ln]
                    used_right.remove(rn)
            # Option 2: leave unmatched (new speaker appeared in later chunk)
            dfs(idx + 1, used_right, cur_val, cur_map)

        dfs(0, set(), 0.0, {})
        return best_map

    # Greedy descending weight fallback for large conference rooms (>10 active overlap speakers)
    edges = []
    for ln, rdict in scores.items():
        for rn, w in rdict.items():
            if w > 0:
                edges.append((w, ln, rn))
    edges.sort(reverse=True)
    mapping: dict[str, str] = {}
    used_r: set[str] = set()
    for _, ln, rn in edges:
        if ln not in mapping and rn not in used_r:
            mapping[ln] = rn
            used_r.add(rn)
    return mapping


def stitch_chunked_sentences(
    chunks: list[tuple[int, int, list[dict[str, Any]]]],
) -> list[dict[str, Any]]:
    """
    Stitch multiple overlapping ASR chunks (for >90 min meetings) into one continuous timeline
    with globally consistent speaker IDs via bipartite overlap matching.
    Each chunk tuple: (chunk_start_ms, chunk_end_ms, raw_sentences_in_chunk_local_time).
    """
    if not chunks:
        return []
    if len(chunks) == 1:
        off0, _, sents0 = chunks[0]
        out: list[dict[str, Any]] = []
        for s in sents0:
            item = dict(s)
            item["begin_time"] = int(s.get("begin_time", 0)) + off0
            item["end_time"] = int(s.get("end_time", 0)) + off0
            item["speaker_id"] = str(s.get("speaker_id") if s.get("speaker_id") is not None else "0")
            out.append(item)
        return out

    stitched: list[dict[str, Any]] = []
    next_global_spk_idx = 0
    prev_chunk_end_ms = 0

    for chunk_idx, (c_start_ms, c_end_ms, raw_sents) in enumerate(chunks):
        shifted: list[dict[str, Any]] = []
        for s in raw_sents:
            txt = (s.get("text") or "").strip()
            if not txt:
                continue
            item = dict(s)
            item["begin_time"] = int(s.get("begin_time", 0)) + c_start_ms
            item["end_time"] = int(s.get("end_time", 0)) + c_start_ms
            item["speaker_id"] = str(s.get("speaker_id") if s.get("speaker_id") is not None else "0")
            shifted.append(item)

        if chunk_idx == 0:
            local_to_global: dict[str, str] = {}
            for item in shifted:
                lsid = item["speaker_id"]
                if lsid not in local_to_global:
                    local_to_global[lsid] = f"g_{next_global_spk_idx}"
                    next_global_spk_idx += 1
                item["speaker_id"] = local_to_global[lsid]
            stitched.extend(shifted)
            prev_chunk_end_ms = c_end_ms
            continue

        # Overlap window: [c_start_ms, prev_chunk_end_ms]
        overlap_start = c_start_ms
        overlap_end = max(c_start_ms, prev_chunk_end_ms)
        midpoint_ms = (overlap_start + overlap_end) // 2

        prev_overlap = [
            p for p in stitched if p["end_time"] >= overlap_start - 1000 and p["begin_time"] <= overlap_end + 1000
        ]
        cur_overlap = [
            c for c in shifted if c["end_time"] >= overlap_start - 1000 and c["begin_time"] <= overlap_end + 1000
        ]

        # Build speaker affinity matrix across overlap sentences (time overlap + text similarity)
        affinity: dict[str, dict[str, float]] = {}
        for cs in cur_overlap:
            c_sid = cs["speaker_id"]
            c_dur = max(1, cs["end_time"] - cs["begin_time"])
            for ps in prev_overlap:
                ov = min(cs["end_time"], ps["end_time"]) - max(cs["begin_time"], ps["begin_time"])
                if ov <= 0:
                    continue
                time_iou = ov / float(max(c_dur, ps["end_time"] - ps["begin_time"]))
                text_sim = _char_overlap_ratio(cs.get("text", ""), ps.get("text", ""))
                weight = time_iou * (0.4 + 0.6 * text_sim) * (ov / 1000.0)
                if weight > 0.15:
                    p_sid = ps["speaker_id"]
                    affinity.setdefault(c_sid, {})
                    affinity[c_sid][p_sid] = affinity[c_sid].get(p_sid, 0.0) + weight

        matched = _solve_max_weight_bipartite(affinity)

        # Assign new global IDs for any speaker introduced after the overlap
        for item in shifted:
            lsid = item["speaker_id"]
            if lsid not in matched:
                matched[lsid] = f"g_{next_global_spk_idx}"
                next_global_spk_idx += 1
            item["speaker_id"] = matched[lsid]

        # Clean splice at overlap midpoint to eliminate duplicate boundary sentences
        stitched = [p for p in stitched if ((p["begin_time"] + p["end_time"]) // 2) < midpoint_ms]
        stitched.extend(
            c for c in shifted if ((c["begin_time"] + c["end_time"]) // 2) >= midpoint_ms
        )
        prev_chunk_end_ms = c_end_ms

    stitched.sort(key=lambda s: (s["begin_time"], s["end_time"]))
    return stitched


def compute_chunk_plan(
    duration_sec: float,
    speech_segments: Optional[list[dict[str, int]]] = None,
    max_chunk_sec: int = MAX_DIARIZATION_CHUNK_SEC,
    overlap_sec: int = CHUNK_OVERLAP_SEC,
) -> list[tuple[float, float]]:
    """
    Plan chunks <= 90 min each with 90s overlap for long meetings (>90 min).
    Prefers splitting near silence valleys when VAD intervals are available.
    """
    if duration_sec <= max_chunk_sec:
        return [(0.0, duration_sec)]

    # Compute silence valley midpoints from speech_segments if available
    valleys: list[float] = []
    if speech_segments and len(speech_segments) >= 2:
        ordered = sorted(speech_segments, key=lambda x: x["start_ms"])
        for a, b in zip(ordered, ordered[1:]):
            gap_ms = b["start_ms"] - a["end_ms"]
            if gap_ms >= 500:
                valleys.append(((a["end_ms"] + b["start_ms"]) / 2.0) / 1000.0)

    chunks: list[tuple[float, float]] = []
    start = 0.0
    while start < duration_sec - 1.0:
        ideal_end = min(duration_sec, start + max_chunk_sec)
        if ideal_end >= duration_sec - 60.0:
            chunks.append((start, duration_sec))
            break
        # Snap end to nearest silence valley within [ideal_end - 300s, ideal_end]
        best_end = ideal_end
        if valleys:
            cands = [v for v in valleys if ideal_end - 300.0 <= v <= ideal_end]
            if cands:
                best_end = cands[-1]
        chunks.append((start, best_end))
        start = max(start + 60.0, best_end - overlap_sec)
    return chunks


async def _transcribe_possibly_chunked(
    client: httpx.AsyncClient,
    cfg: AppConfig,
    audio_path: Path,
    duration_sec: float,
    diarization: bool,
    meeting_dir: Path,
    meeting_id: str,
    track_label: str,
    speech_segments: Optional[list[dict[str, int]]] = None,
    temp_files: Optional[list[Path]] = None,
    on_proc: Optional[ProcCallback] = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Run direct upload (<=90m) or overlapping chunked upload (>90m) with bipartite stitching."""
    plan = compute_chunk_plan(duration_sec, speech_segments) if diarization else [(0.0, duration_sec)]

    if len(plan) == 1:
        # Direct upload .m4a without wasteful MP3 transcode; convert only if raw WAV/other
        upload_file = audio_path
        if audio_path.suffix.lower() not in (".m4a", ".mp3", ".opus", ".ogg"):
            upload_file = meeting_dir / f"_asr_{track_label}.m4a"
            await prepare_asr_m4a(audio_path, upload_file, on_proc=on_proc)
            if temp_files is not None:
                temp_files.append(upload_file)
        sents, raw_json = await _run_single_transcription_job(
            client,
            cfg,
            upload_file,
            diarization=diarization,
            meeting_id=meeting_id,
            job_step=f"asr_{track_label}",
            speaker_count_hint=cfg.asr_speaker_count_hint if diarization else None,
        )
        return sents, [raw_json]

    # >90 min meeting: slice chunks + run up to 3 concurrently + stitch speaker IDs
    sem = asyncio.Semaphore(3)

    async def run_chunk(idx: int, s_sec: float, e_sec: float) -> tuple[int, int, list[dict[str, Any]], dict[str, Any]]:
        chunk_file = meeting_dir / f"_asr_{track_label}_c{idx}.m4a"
        if temp_files is not None:
            temp_files.append(chunk_file)
        await prepare_asr_m4a(
            audio_path,
            chunk_file,
            start_sec=s_sec,
            duration_sec=max(1.0, e_sec - s_sec),
            on_proc=on_proc,
        )
        async with sem:
            sents, raw = await _run_single_transcription_job(
                client,
                cfg,
                chunk_file,
                diarization=diarization,
                meeting_id=meeting_id,
                job_step=f"asr_{track_label}_c{idx}",
                speaker_count_hint=cfg.asr_speaker_count_hint if diarization else None,
            )
        return int(round(s_sec * 1000)), int(round(e_sec * 1000)), sents, raw

    chunk_results = await asyncio.gather(
        *(run_chunk(i, s, e) for i, (s, e) in enumerate(plan))
    )
    stitched = stitch_chunked_sentences([(cs, ce, ss) for cs, ce, ss, _ in chunk_results])
    raw_list = [raw for _, _, _, raw in chunk_results]
    return stitched, raw_list


def _filter_mic_echo_bleed(
    remote_segs: list[TranscriptSegment],
    mic_segs: list[TranscriptSegment],
    acoustic_echo_detected: bool = False,
) -> list[TranscriptSegment]:
    """
    2nd-layer O(N+M) sliding-window echo bleed filter (backstop after acoustic echo gate).
    Uses unidirectional LCS/bag coverage against concatenated remote text in [begin-600ms, end+600ms],
    solving sentence boundary split & clock drift, while protecting genuine short backchannels
    (e.g. '好的/没问题') unless acoustic bleed was confirmed!
    """
    if not remote_segs or not mic_segs:
        return mic_segs

    rem_sorted = sorted(remote_segs, key=lambda s: s.begin_ms)
    mic_sorted = sorted(mic_segs, key=lambda s: s.begin_ms)

    kept: list[TranscriptSegment] = []
    r_left = 0
    n_rem = len(rem_sorted)
    margin_ms = 650

    for m in mic_sorted:
        win_start = m.begin_ms - margin_ms
        win_end = m.end_ms + margin_ms
        while r_left < n_rem and rem_sorted[r_left].end_ms < win_start:
            r_left += 1

        window_texts: list[str] = []
        r_idx = r_left
        while r_idx < n_rem and rem_sorted[r_idx].begin_ms <= win_end:
            window_texts.append(rem_sorted[r_idx].text)
            r_idx += 1

        if not window_texts:
            kept.append(m)
            continue

        m_clean = _norm_text(m.text)
        if not m_clean:
            continue

        combined_remote = " ".join(window_texts)
        cov = _char_overlap_ratio(m.text, combined_remote)

        # Protect genuine 1-3 char close-talk backchannels ('好的', '嗯', '对') when no acoustic bleed;
        # for 4-5 char utterances still drop near-exact bleed (>=0.85), for >=6 char use 0.78.
        if not acoustic_echo_detected:
            if len(m_clean) <= 3:
                kept.append(m)
                continue
            threshold = 0.85 if len(m_clean) <= 5 else 0.78
            if cov >= threshold:
                continue
        else:
            if cov >= 0.62 and (len(m_clean) >= 2 or cov >= 0.99):
                continue
        kept.append(m)
    return kept


def _join_word_tokens(parts: list[str]) -> str:
    out: list[str] = []
    for tok in parts:
        if not tok:
            continue
        if (
            out
            and out[-1][-1].isascii()
            and out[-1][-1].isalnum()
            and tok[0].isascii()
            and tok[0].isalnum()
        ):
            out.append(" ")
        out.append(tok)
    return "".join(out).strip()


def reproject_mic_sentence(
    sentence: dict[str, Any],
    timeline_map: list[tuple[int, int, int]],
    speaker_name: str,
    max_orig_gap_ms: int = 2500,
) -> list[TranscriptSegment]:
    """
    Reproject a DashScope mic sentence from VAD-compacted audio back to original meeting timestamps.
    - Uses word-level timestamps (`words`) to split any sentence glued across disjoint VAD cuts
      (where the original timeline gap exceeds `max_orig_gap_ms`), guaranteeing a 1s utterance can
      NEVER stretch across minutes of silence.
    - Falls back safely with entry-bound clamping when `words` are unavailable.
    """
    text = (sentence.get("text") or "").strip()
    if not text:
        return []

    raw_b = int(sentence.get("begin_time", 0))
    raw_e = int(sentence.get("end_time", raw_b))

    if not timeline_map:
        b_ms = max(0, raw_b)
        e_ms = max(b_ms + 100, raw_e)
        return [
            TranscriptSegment(
                id="",
                speaker_id="me",
                speaker_name=speaker_name,
                source="mic",
                begin_ms=b_ms,
                end_ms=e_ms,
                text=text,
            )
        ]

    words = sentence.get("words")
    if isinstance(words, list) and words:
        mapped_words: list[tuple[int, int, int, str]] = []
        for w in words:
            if not isinstance(w, dict):
                continue
            wtxt = f"{w.get('text') or ''}{w.get('punctuation') or ''}"
            if not wtxt.strip():
                continue
            wb = int(w.get("begin_time", raw_b))
            we = int(w.get("end_time", wb))
            mid = (wb + we) // 2
            entry_idx = find_compact_entry_index(mid, timeline_map, is_end=True)
            entry_idx = max(0, min(len(timeline_map) - 1, entry_idx))
            ecs, ece, eos = timeline_map[entry_idx]
            e_orig_end = eos + max(0, ece - ecs)

            ob = remap_compact_ms(wb, timeline_map, is_end=False)
            oe = remap_compact_ms(we, timeline_map, is_end=True)

            # If word landed wholly in separator gap or crossed huge disjoint cut, clamp to owning entry
            if oe < ob or (oe - ob) > max(2000, max(100, we - wb) * 3):
                ob = max(eos, min(e_orig_end, ob if eos <= ob <= e_orig_end else eos))
                oe = max(ob + 40, min(e_orig_end, ob + max(40, we - wb)))
            mapped_words.append((entry_idx, ob, max(ob + 20, oe), wtxt))

        if mapped_words:
            groups: list[list[tuple[int, int, int, str]]] = [[mapped_words[0]]]
            for item in mapped_words[1:]:
                prev = groups[-1][-1]
                e_idx, ob, _, _ = item
                prev_e_idx, prev_ob, prev_oe, _ = prev
                orig_gap = ob - prev_oe
                if (e_idx != prev_e_idx and orig_gap > max_orig_gap_ms) or orig_gap > max_orig_gap_ms or ob < prev_ob:
                    groups.append([item])
                else:
                    groups[-1].append(item)

            out_segs: list[TranscriptSegment] = []
            for grp in groups:
                g_text = _join_word_tokens([x[3] for x in grp])
                if not g_text:
                    continue
                g_begin = grp[0][1]
                g_end = max(g_begin + 100, max(x[2] for x in grp))
                out_segs.append(
                    TranscriptSegment(
                        id="",
                        speaker_id="me",
                        speaker_name=speaker_name,
                        source="mic",
                        begin_ms=g_begin,
                        end_ms=g_end,
                        text=g_text,
                    )
                )
            if out_segs:
                return out_segs

    # Fallback when `words` is absent: gap-aware remap + disjoint-cut safety clamp
    b_ms = remap_compact_ms(raw_b, timeline_map, is_end=False)
    e_ms = remap_compact_ms(raw_e, timeline_map, is_end=True)
    b_idx = find_compact_entry_index(raw_b, timeline_map, is_end=False)
    e_idx = find_compact_entry_index(raw_e, timeline_map, is_end=True)
    if e_ms < b_ms:
        e_ms = b_ms + max(100, raw_e - raw_b)
    elif b_idx != e_idx and (e_ms - b_ms) > max(3500, max(200, raw_e - raw_b) * 3):
        b_cs, b_ce, b_os = timeline_map[max(0, min(len(timeline_map) - 1, b_idx))]
        b_orig_end = b_os + max(0, b_ce - b_cs)
        e_ms = max(b_ms + 100, min(b_orig_end, b_ms + max(200, raw_e - raw_b)))
    else:
        e_ms = max(b_ms + 100, e_ms)

    return [
        TranscriptSegment(
            id="",
            speaker_id="me",
            speaker_name=speaker_name,
            source="mic",
            begin_ms=b_ms,
            end_ms=e_ms,
            text=text,
        )
    ]


def merge_ghost_remote_speakers(
    remote_segs: list[TranscriptSegment],
    max_duration_ms: int = 1500,
    max_segments: int = 2,
    max_chars: int = 6,
    id_prefix: str = "remote",
) -> tuple[list[TranscriptSegment], int]:
    """
    Absorb spurious diarization micro-speakers (duration < 1500ms, <= 2 segments, <= 6 chars)
    into the temporally nearest dominant remote speaker, then compact remote speaker labels (A, B, C...).
    """
    if not remote_segs:
        return [], 0

    by_spk: dict[str, list[TranscriptSegment]] = {}
    for seg in remote_segs:
        by_spk.setdefault(seg.speaker_id, []).append(seg)

    ghost_ids: set[str] = set()
    for sid, lst in by_spk.items():
        total_ms = sum(max(0, s.end_ms - s.begin_ms) for s in lst)
        total_chars = sum(len((s.text or "").strip()) for s in lst)
        if total_ms < max_duration_ms and len(lst) <= max_segments and total_chars <= max_chars:
            ghost_ids.add(sid)

    if not ghost_ids or len(ghost_ids) >= len(by_spk):
        return remote_segs, 0

    ordered = sorted((s.model_copy() for s in remote_segs), key=lambda s: (s.begin_ms, s.end_ms))
    non_ghost_indices = [i for i, s in enumerate(ordered) if s.speaker_id not in ghost_ids]
    if not non_ghost_indices:
        return remote_segs, 0

    for i, seg in enumerate(ordered):
        if seg.speaker_id not in ghost_ids:
            continue
        prev_seg = None
        for p in range(i - 1, -1, -1):
            if ordered[p].speaker_id not in ghost_ids:
                prev_seg = ordered[p]
                break
        next_seg = None
        for q in range(i + 1, len(ordered)):
            if ordered[q].speaker_id not in ghost_ids:
                next_seg = ordered[q]
                break

        if prev_seg is not None and next_seg is not None:
            d_prev = max(0, seg.begin_ms - prev_seg.end_ms)
            d_next = max(0, next_seg.begin_ms - seg.end_ms)
            target = prev_seg if d_prev <= d_next else next_seg
        else:
            target = prev_seg or next_seg

        if target is not None:
            seg.speaker_id = target.speaker_id
            seg.speaker_name = target.speaker_name

    # Re-index surviving speaker IDs contiguously ({id_prefix}_0 -> 发言人 A, {id_prefix}_1 -> 发言人 B, ...)
    remap: dict[str, tuple[str, str]] = {}
    for seg in ordered:
        if seg.speaker_id not in remap:
            ord_idx = len(remap)
            remap[seg.speaker_id] = (f"{id_prefix}_{ord_idx}", f"发言人 {_speaker_letter(ord_idx)}")
        new_sid, new_name = remap[seg.speaker_id]
        seg.speaker_id = new_sid
        seg.speaker_name = new_name

    return ordered, len(ghost_ids)


def _ends_with_cjk_or_punct(text: str) -> bool:
    if not text:
        return True
    ch = text[-1]
    return ord(ch) > 127 or ch in ".,!?;:，。！？；："


def _merge_consecutive_segments(segments: list[TranscriptSegment]) -> list[TranscriptSegment]:
    """Merge consecutive utterances by the same speaker separated by <= 1.2s for readable paragraphs."""
    if not segments:
        return []
    ordered = sorted(segments, key=lambda s: (s.begin_ms, s.end_ms))
    merged: list[TranscriptSegment] = [ordered[0].model_copy()]
    for seg in ordered[1:]:
        prev = merged[-1]
        gap = seg.begin_ms - prev.end_ms
        if (
            seg.speaker_id == prev.speaker_id
            and gap <= 1200
            and (len(prev.text) + len(seg.text)) <= 180
        ):
            joiner = "" if _ends_with_cjk_or_punct(prev.text) else " "
            prev.text = (prev.text + joiner + seg.text).strip()
            prev.end_ms = max(prev.end_ms, seg.end_ms)
        else:
            merged.append(seg.model_copy())

    for idx, s in enumerate(merged, start=1):
        s.id = f"seg_{idx:04d}"
    return merged


def _pick_sample_clips(segs: list[TranscriptSegment], max_clips: int = 3) -> list[SampleClip]:
    """Select up to 3 diverse, clear ~3-5s audition segments for a speaker."""
    if not segs:
        return []

    def score(s: TranscriptSegment) -> float:
        dur = max(0.2, (s.end_ms - s.begin_ms) / 1000.0)
        text_bonus = 0.8 if len(s.text) >= 12 else (0.3 if len(s.text) >= 6 else 0.0)
        return abs(dur - 4.0) - text_bonus

    ranked = sorted(segs, key=score)
    chosen: list[TranscriptSegment] = []
    for cand in ranked:
        # Ensure diversity (at least 6 seconds apart when possible)
        if all(abs(cand.begin_ms - c.begin_ms) >= 6000 for c in chosen):
            chosen.append(cand)
        if len(chosen) >= max_clips:
            break
    if len(chosen) < max_clips:
        for cand in ranked:
            if cand not in chosen:
                chosen.append(cand)
            if len(chosen) >= max_clips:
                break

    return [
        SampleClip(begin_ms=s.begin_ms, end_ms=s.end_ms, text=s.text[:120])
        for s in chosen
    ]


def compute_speaker_stats(segments: list[TranscriptSegment]) -> tuple[dict[str, str], list[SpeakerInfo]]:
    """Aggregate per-speaker speaking duration and select up to 3 best audition sample clips."""
    by_spk: dict[str, list[TranscriptSegment]] = {}
    for seg in segments:
        by_spk.setdefault(seg.speaker_id, []).append(seg)

    speakers_map: dict[str, str] = {}
    stats: list[SpeakerInfo] = []

    def sort_key(item: tuple[str, list[TranscriptSegment]]):
        sid, segs = item
        total_ms = sum(max(0, s.end_ms - s.begin_ms) for s in segs)
        return (0 if sid == "me" else 1, -total_ms)

    for sid, segs in sorted(by_spk.items(), key=sort_key):
        display_name = segs[0].speaker_name
        speakers_map[sid] = display_name
        total_ms = sum(max(0, s.end_ms - s.begin_ms) for s in segs)
        clips = _pick_sample_clips(segs, max_clips=3)
        best = clips[0] if clips else SampleClip(begin_ms=segs[0].begin_ms, end_ms=segs[0].end_ms, text=segs[0].text[:120])
        stats.append(
            SpeakerInfo(
                speaker_id=sid,
                display_name=display_name,
                source=segs[0].source,
                segment_count=len(segs),
                duration_ms=total_ms,
                sample_begin_ms=best.begin_ms,
                sample_end_ms=best.end_ms,
                sample_clips=clips,
            )
        )

    return speakers_map, stats


async def transcribe_meeting(
    meeting_dir: Path,
    cfg: AppConfig,
    on_progress: Optional[Callable[[int, str], None]] = None,
    on_proc: Optional[ProcCallback] = None,
) -> tuple[list[TranscriptSegment], dict[str, str], list[SpeakerInfo]]:
    """
    Transcribe meeting audio using Aliyun DashScope paraformer-v2 with speaker diarization.
    - Fully async (never blocks FastAPI event loop)
    - Supports new segmented .m4a tracks AND legacy .wav tracks
    - Non-destructive acoustic echo gate + local VAD compaction for mic track (saves 60-90% ASR cost)
    - >90 min overlap chunking + bipartite speaker stitching
    - Persists task_id in SQLite pipeline_jobs for crash resume without double billing
    """
    if not cfg.aliyun_api_key:
        raise RuntimeError("未配置阿里云百炼 API Key，请在「设置」中填入后再试")

    meeting_id = meeting_dir.name
    capture_meta = load_capture_meta(meeting_dir)
    tracks = find_track_files(meeting_dir)
    remote_audio = tracks["remote"]
    mic_audio = tracks["mic"]
    mixed_audio = tracks["mixed"]
    recording_mp4 = meeting_dir / "recording.mp4"

    use_dual = (
        cfg.asr_track_mode == "dual_track"
        and (remote_audio is not None or mic_audio is not None)
    )

    t_start = time.monotonic()
    temp_files: list[Path] = []
    raw_dump: dict[str, Any] = {"mode": "dual_track" if use_dual else "mixed_single"}

    try:
        async with httpx.AsyncClient() as client:
            if use_dual:
                if on_progress:
                    on_progress(10, "正在快速分析双轨语音活跃度与回声门控...")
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
                        _transcribe_possibly_chunked(
                            client=client,
                            cfg=cfg,
                            audio_path=remote_audio,
                            duration_sec=float(rem_act["duration"]),
                            diarization=True,
                            meeting_dir=meeting_dir,
                            meeting_id=meeting_id,
                            track_label="remote",
                            speech_segments=rem_act.get("speech_segments"),
                            temp_files=temp_files,
                            on_proc=on_proc,
                        )
                    )
                    task_labels.append("remote")

                if mic_act["has_signal"] and mic_audio is not None:
                    compact_m4a = meeting_dir / "_asr_mic_compact.m4a"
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
                    if mic_upload_path == compact_m4a and compact_m4a.exists():
                        temp_files.append(compact_m4a)

                    if not mic_diag.get("all_bleed") and not mic_diag.get("no_speech"):
                        mic_dur_for_job = (
                            (mic_diag.get("compact_ms", 0) / 1000.0)
                            if mic_diag.get("compacted")
                            else float(mic_act["duration"])
                        )
                        tasks.append(
                            _transcribe_possibly_chunked(
                                client=client,
                                cfg=cfg,
                                audio_path=mic_upload_path,
                                duration_sec=max(1.0, mic_dur_for_job),
                                diarization=False,
                                meeting_dir=meeting_dir,
                                meeting_id=meeting_id,
                                track_label="mic",
                                temp_files=temp_files,
                                on_proc=on_proc,
                            )
                        )
                        task_labels.append("mic")
                    else:
                        logger.info(
                            "asr_mic skipped after echo/vad gate: meeting=%s diag=%s",
                            meeting_id,
                            mic_diag,
                        )
                elif mic_audio is not None:
                    logger.info(
                        "asr_mic skipped (no speech-band activity): meeting=%s gate=%s",
                        meeting_id,
                        raw_dump["mic_speech_gate"],
                    )

                if not tasks:
                    if mixed_audio is not None or recording_mp4.exists():
                        use_dual = False
                    else:
                        return [], {}, []

                if use_dual:
                    if on_progress:
                        track_desc = " + ".join(
                            "参会人音轨(说话人分离)" if t == "remote" else "我的麦克风音轨(VAD精简)"
                            for t in task_labels
                        )
                        on_progress(45, f"已上传至阿里云百炼，正在并行转写：{track_desc}...")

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
                                                "asr_mic dropped low-energy hallucination: meeting=%s span=%d..%dms peak=%.1fdB text=%r",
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
                    logger.info(
                        "asr_dual done: meeting=%s tracks=%s remote_segs=%d mic_segs=%d mic_energy_drop=%d mic_echo_drop=%d ghost_merged=%d final_segs=%d speakers=%d elapsed=%.2fs",
                        meeting_id,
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
                        on_progress(100, f"语音转写完成，共识别 {len(speakers_map)} 位发言人、{len(combined)} 段发言")
                    return combined, speakers_map, stats

            # Single-track mixed diarization mode (or imported audio/video)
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

            # Extract mono m4a if source is video container or uncompressed wav
            if src_audio.suffix.lower() not in (".m4a", ".mp3", ".opus", ".ogg"):
                extracted = meeting_dir / "_asr_mixed.m4a"
                await prepare_asr_m4a(src_audio, extracted, on_proc=on_proc)
                temp_files.append(extracted)
                asr_src = extracted
            else:
                asr_src = src_audio

            if on_progress:
                on_progress(45, "已上传音频至阿里云百炼，正在进行语音识别与说话人分离...")

            act = await detect_audio_activity_and_vad(asr_src, on_proc=on_proc) if dur_sec > MAX_DIARIZATION_CHUNK_SEC else {}
            raw_sentences, raw_json_list = await _transcribe_possibly_chunked(
                client=client,
                cfg=cfg,
                audio_path=asr_src,
                duration_sec=dur_sec,
                diarization=True,
                meeting_dir=meeting_dir,
                meeting_id=meeting_id,
                track_label="mixed",
                speech_segments=act.get("speech_segments") if act else None,
                temp_files=temp_files,
                on_proc=on_proc,
            )
            raw_dump["mixed"] = raw_json_list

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
                "asr_single done: meeting=%s raw_segs=%d ghost_merged=%d final_segs=%d speakers=%d elapsed=%.2fs",
                meeting_id,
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
                on_progress(100, f"语音转写完成，共识别 {len(speakers_map)} 位发言人、{len(merged)} 段发言")
            return merged, speakers_map, stats
    finally:
        for tf in temp_files:
            try:
                if tf.exists():
                    tf.unlink()
            except Exception:
                pass
