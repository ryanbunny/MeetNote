from __future__ import annotations

import asyncio
import hashlib
import logging
from logging.handlers import RotatingFileHandler
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import uuid
from collections import deque
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Optional
from urllib.parse import quote

from fastapi import Body, FastAPI, File, Form, HTTPException, Query, Request, Response, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from starlette.background import BackgroundTask

from backend.asr_dashscope import sync_hotwords_vocabulary, test_aliyun_connection
from backend.asr_router import get_active_asr_summary, test_asr_connection
from backend.compressor import extract_speaker_clip, find_track_files, probe_media, run_subprocess
from backend.config import (
    resolve_api_key,
    APP_VERSION,
    BACKEND_LOG_PATH,
    LOGS_DIR,
    MEET_NOTE_BAR_APP,
    MEETINGS_DIR,
    AppConfig,
    ensure_dirs,
    get_masked_settings_dict,
    get_platform_name,
    load_config,
    save_config,
    subprocess_no_window_kwargs,
    validate_and_normalize_http_url,
    validate_and_normalize_openai_asr_base_url,
)
from backend.doc_export import (
    build_clean_exports,
    ensure_downloadable_audio,
    generate_docx,
    generate_pdf,
    render_srt,
    render_vtt,
)
from backend.events import event_bus
from backend.exporter import (
    export_combined_markdown,
    load_transcript_segments,
    merge_speakers_in_meeting,
    rename_speaker_in_meeting,
    save_transcript_files,
)
from backend.llm_minutes import test_llm_connection
from backend.model_catalog import list_available_models
from backend.models import (
    CreateActionItemRequest,
    CreateBookmarkRequest,
    ListModelsRequest,
    ListModelsResponse,
    MeetingMeta,
    MergeMeetingsRequest,
    MergeSpeakersRequest,
    MicTestStartRequest,
    RegenerateSummaryRequest,
    RenameSpeakerRequest,
    SetVideoSourceRequest,
    StartRecordingRequest,
    StopRecordingRequest,
    TestAliyunRequest,
    TestAsrRequest,
    TestLlmRequest,
    UpdateActionItemRequest,
    UpdateMeetingRequest,
    UpdateSegmentRequest,
    UpdateSettingsRequest,
)
from backend.pipeline import PipelineRunner, list_valid_part_dirs
from backend.recorder_manager import RecorderManager
from backend.storage import (
    compute_meeting_disk_breakdown,
    compute_meeting_disk_bytes,
    resolve_meeting_dir,
    storage,
    validate_meeting_id,
)

STATIC_DIR = Path(__file__).resolve().parent / "static"
ALLOWED_LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1", "[::1]"}
_SECRET_SCRUB_RE = re.compile(
    r"(Bearer\s+[A-Za-z0-9_\-\.]{8,}|(?:sk|gsk)[\-_][A-Za-z0-9_\-\.]{10,})"
)


def _scrub_log_line(line: str) -> str:
    return _SECRET_SCRUB_RE.sub("sk-••••", line)


def _stderr_is_same_file(target: Path) -> bool:
    try:
        if sys.stderr is None or not target.exists():
            return False
        st_err = os.fstat(sys.stderr.fileno())
        st_log = target.stat()
        if st_err.st_ino == 0 or st_log.st_ino == 0:
            return False
        return st_err.st_ino == st_log.st_ino and st_err.st_dev == st_log.st_dev
    except Exception:
        return False


def _configure_logging() -> None:
    ensure_dirs()
    root_app_logger = logging.getLogger("meetnote")
    fmt = logging.Formatter("%(asctime)s %(levelname)s [%(name)s] %(message)s", "%Y-%m-%d %H:%M:%S")

    has_file_handler = any(isinstance(h, RotatingFileHandler) for h in root_app_logger.handlers)
    if not has_file_handler:
        try:
            fh = RotatingFileHandler(
                str(BACKEND_LOG_PATH),
                maxBytes=5 * 1024 * 1024,
                backupCount=3,
                encoding="utf-8",
            )
            fh.setFormatter(fmt)
            root_app_logger.addHandler(fh)
        except Exception:
            pass

    has_stream_handler = any(
        isinstance(h, logging.StreamHandler) and not isinstance(h, RotatingFileHandler)
        for h in root_app_logger.handlers
    )
    if sys.stderr is not None and not has_stream_handler and not _stderr_is_same_file(BACKEND_LOG_PATH):
        sh = logging.StreamHandler(sys.stderr)
        sh.setFormatter(fmt)
        root_app_logger.addHandler(sh)

    root_app_logger.setLevel(logging.INFO)
    root_app_logger.propagate = False


_configure_logging()
logger = logging.getLogger("meetnote.app")

recorder = RecorderManager()
pipeline = PipelineRunner()


@asynccontextmanager
async def lifespan(_: FastAPI):
    ensure_dirs()
    load_config()
    storage.init_db()
    storage.migrate_legacy_meetings()
    event_bus.bind_loop(asyncio.get_running_loop())
    recorder.start_meter_bridge()

    # Auto-recover interrupted recordings & post-meeting pipelines
    try:
        live = await recorder.get_live_status()
        live_id = live.get("meetingId") if live.get("isRecording") else None
        await pipeline.recover_interrupted_meetings(live_recording_id=live_id)
    except Exception:
        pass

    yield

    await recorder.close()
    await pipeline.shutdown()
    event_bus.close_all()


app = FastAPI(
    title="MeetNote 腾讯会议本机录屏与纪要助手",
    version=APP_VERSION,
    lifespan=lifespan,
)


def _extract_host(host_header: str) -> str:
    h = (host_header or "").strip().lower()
    if not h:
        return ""
    if h.startswith("["):
        end = h.find("]")
        return h[: end + 1] if end > 0 else h
    return h.split(":", 1)[0]


@app.middleware("http")
async def localhost_origin_guard(request: Request, call_next):
    """Strict localhost Host & Origin verification to prevent cross-site CSRF control."""
    host = _extract_host(request.headers.get("host", ""))
    if host not in ALLOWED_LOCAL_HOSTS:
        return JSONResponse({"detail": "禁止非本机 Host 访问"}, status_code=403)

    origin = (request.headers.get("origin") or "").strip()
    if origin and origin.lower() != str(request.base_url).rstrip("/").lower():
        return JSONResponse({"detail": "禁止跨站 Origin 访问本地服务"}, status_code=403)
    if request.headers.get("sec-fetch-site") in {"cross-site", "same-site"}:
        return JSONResponse({"detail": "禁止跨站访问本地服务"}, status_code=403)

    response = await call_next(request)
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["X-Content-Type-Options"] = "nosniff"
    if request.url.path.startswith("/api/"):
        response.headers["Cache-Control"] = "no-store"
    req_path = request.url.path
    if req_path.startswith("/static/") and req_path.endswith((".css", ".js", ".mjs", ".html")):
        response.headers["Cache-Control"] = "no-cache"
    return response


app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


def _compute_static_asset_version() -> str:
    """Fast content/mtime fingerprint so browsers never pair new HTML with stale cached CSS/JS."""
    h = hashlib.sha256()
    candidates = [STATIC_DIR / "styles.css", STATIC_DIR / "app.js"]
    js_dir = STATIC_DIR / "js"
    if js_dir.is_dir():
        candidates.extend(sorted(js_dir.glob("*.js")))
    for p in candidates:
        try:
            st = p.stat()
            h.update(f"{p.name}:{st.st_size}:{st.st_mtime_ns};".encode("utf-8"))
        except OSError:
            continue
    return h.hexdigest()[:12]


def _require_meeting_dir(meeting_id: str) -> Path:
    try:
        validate_meeting_id(meeting_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="无效的会议 ID")
    meeting_dir = resolve_meeting_dir(meeting_id, must_exist=True)
    if not meeting_dir:
        raise HTTPException(status_code=404, detail="未找到该会议记录")
    return meeting_dir


def _require_meeting(meeting_id: str) -> tuple[Path, MeetingMeta]:
    meeting_dir = _require_meeting_dir(meeting_id)
    meta = storage.get_meeting(meeting_dir.name)
    if not meta:
        raise HTTPException(status_code=404, detail="会议元数据不存在")
    return meeting_dir, meta


@app.get("/", response_class=HTMLResponse)
async def index_page():
    index_file = STATIC_DIR / "index.html"
    if not index_file.exists():
        return HTMLResponse("<h1>MeetNote 前端文件未就绪</h1>")
    ver = _compute_static_asset_version()
    html = index_file.read_text(encoding="utf-8")
    html = html.replace('href="/static/styles.css"', f'href="/static/styles.css?v={ver}"')
    html = html.replace('src="/static/app.js"', f'src="/static/app.js?v={ver}"')
    return HTMLResponse(
        html,
        headers={"Cache-Control": "no-cache, must-revalidate"},
    )


@app.api_route("/favicon.ico", methods=["GET", "HEAD"], include_in_schema=False)
async def favicon_ico():
    ico_file = STATIC_DIR / "favicon.ico"
    if ico_file.exists():
        return FileResponse(
            str(ico_file),
            media_type="image/x-icon",
            headers={"Cache-Control": "public, max-age=86400"},
        )
    svg_file = STATIC_DIR / "favicon.svg"
    if svg_file.exists():
        return FileResponse(
            str(svg_file),
            media_type="image/svg+xml",
            headers={"Cache-Control": "public, max-age=86400"},
        )
    raise HTTPException(status_code=404, detail="favicon not found")


# ---------------- Unified SSE Stream ----------------

@app.get("/api/events")
async def api_events():
    cfg = load_config()
    live = await recorder.get_live_status()
    env = await recorder.get_environment()
    initial = [
        ("settings.updated", get_masked_settings_dict(cfg)),
        ("recording.state", live),
        ("env.changed", env),
    ]
    return StreamingResponse(
        event_bus.subscribe(heartbeat_sec=25.0, initial_events=initial),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


# ---------------- Environment & Permissions ----------------

@app.get("/api/environment")
async def api_environment():
    return await recorder.get_environment()


@app.post("/api/permissions/request")
async def api_request_permissions():
    return await recorder.request_permissions()


@app.post("/api/permissions/open/{kind}")
async def api_open_permissions(kind: str):
    if kind not in ("screen", "mic"):
        raise HTTPException(status_code=400, detail="无效的权限类型")
    return await recorder.open_permission_settings(kind)


# ---------------- Live Recording Controls ----------------

@app.get("/api/recordings/status")
async def api_recording_status():
    return await recorder.get_live_status()


@app.post("/api/recordings/start")
async def api_start_recording(req: StartRecordingRequest = Body(default_factory=StartRecordingRequest)):
    cfg = load_config()
    try:
        meta, live_status, continued = await recorder.start_recording(
            req,
            cfg,
            on_before_continue=pipeline.cancel_meeting,
            on_continue_aborted=pipeline.restore_rejoin_grace,
        )
        return {"meeting": meta.model_dump(), "status": live_status, "continued": continued}
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/recordings/video-source")
async def api_set_video_source(req: SetVideoSourceRequest):
    if req.source not in ("auto", "meeting_window", "display"):
        raise HTTPException(status_code=400, detail="无效的视频源模式，仅支持 auto / meeting_window / display")
    try:
        status_data = await recorder.set_video_source(
            source=req.source,
            display_id=req.display_id,
        )
        return {"ok": True, "status": status_data}
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/recordings/pause")
async def api_pause_recording():
    try:
        status_data = await recorder.pause_recording()
        return {"ok": True, "status": status_data}
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/recordings/resume")
async def api_resume_recording():
    try:
        status_data = await recorder.resume_recording()
        return {"ok": True, "status": status_data}
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/mic-test/start")
async def api_start_mic_test(req: MicTestStartRequest = Body(default_factory=MicTestStartRequest)):
    try:
        return await recorder.start_mic_test(
            device_uid=req.device_uid,
            duration_sec=req.duration_sec,
        )
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/mic-test/stop")
async def api_stop_mic_test():
    try:
        return await recorder.stop_mic_test()
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/recordings/stop")
async def api_stop_recording(
    req: Optional[StopRecordingRequest] = Body(default=None),
):
    cfg = load_config()
    skip_grace = bool(req.skip_grace) if req else False
    try:
        meeting_dir, meta, capture_result = await recorder.stop_recording(defer_stage=True)
        use_grace = (
            cfg.rejoin_grace_enabled
            and meta.mode == "tencent_app"
            and not skip_grace
        )
        if use_grace:
            meta = await pipeline.schedule_rejoin_grace(meeting_dir, cfg)
            return {
                "meeting": meta.model_dump(),
                "capture": capture_result,
                "pipeline_started": False,
                "waiting_rejoin": True,
            }
        meta = await pipeline.finalize_meeting_now(meeting_dir)
        return {
            "meeting": meta.model_dump(),
            "capture": capture_result,
            "pipeline_started": True,
            "waiting_rejoin": False,
        }
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


# ---------------- Meetings CRUD & Search ----------------

@app.get("/api/meetings")
async def api_list_meetings():
    meetings = await asyncio.to_thread(storage.list_meetings)
    return {"meetings": [m.model_dump() for m in meetings]}


@app.get("/api/search")
async def api_search_meetings(
    q: str = Query(default="", max_length=200),
    limit: int = Query(default=30, ge=1, le=100),
):
    hits = await asyncio.to_thread(storage.search_knowledge, q, limit)
    return {"query": q, "hits": hits}


def _copy_upload_to_file(src_file, dst_path: Path) -> None:
    with open(dst_path, "wb") as out_f:
        shutil.copyfileobj(src_file, out_f, length=1024 * 1024)


@app.post("/api/meetings/import")
async def api_import_meeting(
    file: Optional[UploadFile] = File(default=None),
    files: Optional[list[UploadFile]] = File(default=None),
    title: Optional[str] = Form(default=None),
    language_hints: Optional[str] = Form(default=None),
    speaker_count_hint: Optional[str] = Form(default=None),
    minutes_template: Optional[str] = Form(default=None),
):
    ensure_dirs()
    uploads: list[UploadFile] = []
    if file is not None and (file.filename or "").strip():
        uploads.append(file)
    if files:
        for f in files:
            if f is not None and (f.filename or "").strip():
                uploads.append(f)
    if not uploads:
        raise HTTPException(status_code=400, detail="请至少选择一个音视频文件")

    # Parse optional per-import overrides
    import_opts: dict[str, object] = {}
    if language_hints is not None and language_hints.strip():
        parsed_langs = [
            x.strip()
            for x in re.split(r"[,，\s]+", language_hints.strip())
            if x.strip()
        ]
        if parsed_langs:
            import_opts["language_hints"] = list(dict.fromkeys(parsed_langs))
    if speaker_count_hint is not None and str(speaker_count_hint).strip():
        try:
            sc = int(str(speaker_count_hint).strip())
            if 2 <= sc <= 100:
                import_opts["speaker_count_hint"] = sc
        except Exception:
            pass
    if minutes_template is not None and minutes_template.strip() in (
        "standard",
        "tech_review",
        "weekly_sync",
        "custom",
    ):
        import_opts["minutes_template"] = minutes_template.strip()

    created_metas: list[MeetingMeta] = []
    base_title = (title or "").strip()

    for idx, up in enumerate(uploads):
        now = datetime.now()
        short_id = uuid.uuid4().hex[:8]
        folder_name = f"{now.strftime('%Y-%m-%d_%H-%M-%S')}_{short_id}"
        meeting_dir = MEETINGS_DIR / folder_name
        meeting_dir.mkdir(parents=True, exist_ok=True)

        orig_name = Path(up.filename or "imported_meeting.mp4").name
        ext = re.sub(r"[^A-Za-z0-9.]", "", Path(orig_name).suffix.lower()) or ".mp4"
        saved_src = meeting_dir / f"imported_source{ext}"
        try:
            await asyncio.to_thread(_copy_upload_to_file, up.file, saved_src)
        except Exception as exc:
            shutil.rmtree(meeting_dir, ignore_errors=True)
            raise HTTPException(status_code=500, detail=f"导入文件写入失败 ({orig_name}): {exc}")
        finally:
            await up.close()

        if base_title:
            clean_title = base_title if len(uploads) == 1 else f"{base_title} ({idx + 1})"
        else:
            clean_title = Path(orig_name).stem or f"导入会议 {now.strftime('%m-%d %H:%M')}"

        extra_dict = {"import_options": import_opts} if import_opts else {}
        meta = MeetingMeta(
            id=folder_name,
            title=clean_title,
            created_at=now.strftime("%Y-%m-%d %H:%M:%S"),
            stopped_at=now.strftime("%Y-%m-%d %H:%M:%S"),
            mode="imported",
            target_title=f"导入文件 ({orig_name})",
            stage="queued",
            stage_message="已导入文件，正在并发启动快速封装与转写...",
            progress=5,
            disk_bytes=compute_meeting_disk_bytes(meeting_dir),
            extra=extra_dict,
        )
        meta = await asyncio.to_thread(storage.upsert_meeting, meta)
        event_bus.publish("meeting.upsert", meta.model_dump())
        pipeline.schedule_full_pipeline(meeting_dir, imported_source=saved_src)
        created_metas.append(meta)

    return {
        "meeting": created_metas[0].model_dump(),
        "meetings": [m.model_dump() for m in created_metas],
    }


@app.post("/api/meetings/merge")
async def api_merge_meetings(req: MergeMeetingsRequest):
    unique_ids: list[str] = []
    for raw_id in req.meeting_ids:
        mid = (raw_id or "").strip()
        if not mid:
            continue
        try:
            validate_meeting_id(mid)
        except ValueError:
            raise HTTPException(status_code=400, detail=f"无效的会议 ID: {mid}")
        if mid not in unique_ids:
            unique_ids.append(mid)

    if len(unique_ids) < 2:
        raise HTTPException(status_code=400, detail="至少需要选择 2 场不同的会议进行合并")

    live = await recorder.get_live_status()
    live_id = live.get("meetingId") if live.get("isRecording") else None

    items: list[tuple[MeetingMeta, Path]] = []
    for mid in unique_ids:
        mdir = resolve_meeting_dir(mid, must_exist=True)
        if not mdir:
            raise HTTPException(status_code=404, detail=f"未找到会议记录: {mid}")
        meta = await asyncio.to_thread(storage.get_meeting, mdir.name)
        if not meta:
            raise HTTPException(status_code=404, detail=f"会议元数据不存在: {mid}")
        if meta.stage == "recording" or (live_id and meta.id == live_id):
            raise HTTPException(status_code=400, detail=f"不能合并正在录制中的会议: {meta.title}")
        if pipeline.is_running(meta.id):
            raise HTTPException(status_code=400, detail=f"会议仍在后台处理中，请稍后再合并: {meta.title}")
        items.append((meta, mdir))

    # Chronological order by created_at ascending
    items.sort(key=lambda pair: (pair[0].created_at, pair[0].id))
    sources = [m for m, _ in items]
    source_dirs = [d for _, d in items]

    ensure_dirs()
    now = datetime.now()
    short_id = uuid.uuid4().hex[:8]
    folder_name = f"{now.strftime('%Y-%m-%d_%H-%M-%S')}_{short_id}"
    target_dir = MEETINGS_DIR / folder_name
    target_dir.mkdir(parents=True, exist_ok=True)

    merged_title = (req.title or "").strip() or sources[0].title or f"合并会议 {now.strftime('%m-%d %H:%M')}"
    total_parts = sum(max(1, int(s.part_count or 1)) for s in sources)
    total_dur = round(sum(float(s.duration_seconds or 0.0) for s in sources), 2)

    target_meta = MeetingMeta(
        id=folder_name,
        title=merged_title,
        created_at=sources[0].created_at,
        stopped_at=sources[-1].stopped_at or now.strftime("%Y-%m-%d %H:%M:%S"),
        mode=sources[0].mode,
        target_title=sources[0].target_title,
        stage="queued",
        stage_message=f"正在合并 {len(sources)} 场会议的音视频与记录...",
        progress=5,
        duration_seconds=total_dur,
        part_count=total_parts,
        rejoin_deadline=None,
        extra={
            "merged_from": [s.id for s in sources],
            "merged_titles": [s.title for s in sources],
        },
    )
    target_meta = await asyncio.to_thread(storage.upsert_meeting, target_meta)
    event_bus.publish("meeting.upsert", target_meta.model_dump())

    pipeline.schedule_merge_meetings(
        target_dir=target_dir,
        sources=sources,
        source_dirs=source_dirs,
        retranscribe=bool(req.retranscribe),
        delete_sources=bool(req.delete_sources),
    )
    return {"ok": True, "meeting": target_meta.model_dump()}


@app.post("/api/meetings/{meeting_id}/finalize-now")
async def api_finalize_meeting_now(meeting_id: str):
    meeting_dir, meta = _require_meeting(meeting_id)
    live = await recorder.get_live_status()
    if meta.stage == "recording" or (live.get("isRecording") and live.get("meetingId") == meta.id):
        raise HTTPException(status_code=400, detail="会议正在录制中，请先停止录制")
    try:
        updated = await pipeline.finalize_meeting_now(meeting_dir)
        return {"ok": True, "meeting": updated.model_dump()}
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.get("/api/meetings/{meeting_id}")
async def api_get_meeting(meeting_id: str):
    meeting_dir, meta = _require_meeting(meeting_id)
    segments = await asyncio.to_thread(load_transcript_segments, meeting_dir)
    _, summary_md = await asyncio.to_thread(storage.get_summary_texts, meta.id)
    if not summary_md:
        summary_path = meeting_dir / "summary.md"
        if summary_path.exists():
            summary_md = await asyncio.to_thread(summary_path.read_text, "utf-8")
    action_items = await asyncio.to_thread(storage.get_action_items, meta.id)
    bookmarks = await asyncio.to_thread(storage.get_bookmarks, meta.id)
    speaker_hints = await asyncio.to_thread(storage.get_speaker_hints, meta.id)
    return {
        "meeting": meta.model_dump(),
        "segments": [s.model_dump() for s in segments],
        "summary_md": summary_md,
        "action_items": [a.model_dump() for a in action_items],
        "bookmarks": [b.model_dump() for b in bookmarks],
        "speaker_hints": [h.model_dump() for h in speaker_hints],
        "meeting_dir": str(meeting_dir),
    }


@app.patch("/api/meetings/{meeting_id}")
async def api_update_meeting(meeting_id: str, req: UpdateMeetingRequest):
    meeting_dir, meta = _require_meeting(meeting_id)
    updates: dict[str, object] = {}
    title_changed = False

    if req.title is not None:
        clean_title = req.title.strip()
        if not clean_title:
            raise HTTPException(status_code=400, detail="会议标题不能为空")
        updates["title"] = clean_title
        title_changed = clean_title != meta.title

    if req.tags is not None:
        clean_tags = list(dict.fromkeys(str(t).strip()[:32] for t in req.tags if str(t).strip()))[:20]
        updates["tags"] = clean_tags

    if req.pinned is not None:
        updates["pinned"] = bool(req.pinned)

    if req.archived is not None:
        updates["archived"] = bool(req.archived)

    if updates:
        meta = await asyncio.to_thread(storage.update_meeting_fields, meta.id, **updates) or meta
        if title_changed:
            segs = await asyncio.to_thread(load_transcript_segments, meeting_dir)
            if segs:
                meta = await asyncio.to_thread(save_transcript_files, meeting_dir, meta, segs)
        event_bus.publish("meeting.upsert", meta.model_dump())
    return {"meeting": meta.model_dump()}


@app.post("/api/meetings/{meeting_id}/slim")
async def api_slim_meeting(meeting_id: str):
    """
    One-click meeting slimming:
    1. Guarantee standalone playable `audio.m4a` and verify with `ffprobe`.
    2. Only after verified, delete bulky `recording.mp4`, `raw_video.mp4`, `imported_source.*` and `parts/` media.
    3. Update SQLite (`has_video=False, video_ready=False, has_audio=True, disk_bytes`) and return freed bytes.
    """
    meeting_dir, meta = _require_meeting(meeting_id)
    live = await recorder.get_live_status()
    if meta.stage == "recording" or (live.get("isRecording") and live.get("meetingId") == meta.id):
        raise HTTPException(status_code=400, detail="不能瘦身正在录制中的会议")
    if pipeline.is_running(meta.id):
        raise HTTPException(status_code=400, detail="会议仍在后台处理中，请等待处理完成后再瘦身")

    before_bytes = await asyncio.to_thread(compute_meeting_disk_bytes, meeting_dir)

    try:
        audio_path = await ensure_downloadable_audio(meeting_dir, force_audio_m4a=True)
    except FileNotFoundError:
        raise HTTPException(status_code=400, detail="该会议不含可用音轨，无法提取纯音频，已中止瘦身以防丢失内容")
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"提取纯音频失败，已中止瘦身：{exc}")

    probe = await probe_media(audio_path)
    if not audio_path.exists() or audio_path.stat().st_size <= 128 or not probe.get("has_audio"):
        raise HTTPException(status_code=500, detail="校验生成的 audio.m4a 不可播，已中止瘦身以保护原视频")

    def _delete_video_and_parts() -> None:
        for name in ("recording.mp4", "raw_video.mp4", "mixed.m4a", "remote.wav", "mic.wav"):
            p = meeting_dir / name
            if p.exists():
                try:
                    p.unlink()
                except Exception:
                    pass
        for imp in meeting_dir.glob("imported_source.*"):
            if imp.is_file():
                try:
                    imp.unlink()
                except Exception:
                    pass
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
                try:
                    if not any(pdir.iterdir()):
                        pdir.rmdir()
                except Exception:
                    pass
            try:
                if not any(parts_dir.iterdir()):
                    parts_dir.rmdir()
            except Exception:
                pass

    await asyncio.to_thread(_delete_video_and_parts)
    after_bytes = await asyncio.to_thread(compute_meeting_disk_bytes, meeting_dir)
    freed_bytes = max(0, before_bytes - after_bytes)

    updated = await asyncio.to_thread(
        storage.update_meeting_fields,
        meta.id,
        has_video=False,
        video_ready=False,
        has_audio=True,
        archive_status="idle",
        disk_bytes=after_bytes,
    ) or meta
    event_bus.publish("meeting.upsert", updated.model_dump())
    return {"ok": True, "freed_bytes": freed_bytes, "meeting": updated.model_dump()}


@app.delete("/api/meetings/{meeting_id}")
async def api_delete_meeting(meeting_id: str):
    meeting_dir = _require_meeting_dir(meeting_id)
    live = await recorder.get_live_status()
    if live.get("isRecording") and live.get("meetingId") == meeting_dir.name:
        raise HTTPException(status_code=400, detail="不能删除正在录制中的会议")

    # Cancel any in-flight pipeline & kill child ffmpeg processes BEFORE removing directory
    await pipeline.cancel_meeting(meeting_dir.name)
    await asyncio.to_thread(storage.delete_meeting, meeting_dir.name)
    await asyncio.to_thread(shutil.rmtree, meeting_dir, True)
    event_bus.publish("meeting.deleted", {"id": meeting_dir.name})
    return {"ok": True}


# ---------------- Media Streaming (Native Starlette RFC 9110 Range) ----------------

@app.api_route("/api/meetings/{meeting_id}/video", methods=["GET", "HEAD"])
async def api_stream_video(meeting_id: str):
    meeting_dir = _require_meeting_dir(meeting_id)
    vid = meeting_dir / "recording.mp4"
    if not vid.exists():
        vid = meeting_dir / "raw_video.mp4"
    if not vid.exists():
        for pdir in reversed(list_valid_part_dirs(meeting_dir)):
            for cand in (pdir / "recording.mp4", pdir / "raw_video.mp4"):
                if cand.exists():
                    vid = cand
                    break
            if vid.exists():
                break
    if not vid.exists():
        raise HTTPException(status_code=404, detail="视频文件不存在")
    return FileResponse(
        str(vid),
        media_type="video/mp4",
        headers={"Cache-Control": "no-cache"},
    )


@app.api_route("/api/meetings/{meeting_id}/audio", methods=["GET", "HEAD"])
async def api_stream_audio(meeting_id: str):
    meeting_dir = _require_meeting_dir(meeting_id)
    candidates = [
        (meeting_dir / "audio.m4a", "audio/mp4"),
        (meeting_dir / "mixed.m4a", "audio/mp4"),
        (meeting_dir / "recording.mp4", "audio/mp4"),
        (meeting_dir / "remote.m4a", "audio/mp4"),
        (meeting_dir / "mic.m4a", "audio/mp4"),
        (meeting_dir / "remote.wav", "audio/wav"),
        (meeting_dir / "mic.wav", "audio/wav"),
    ]
    for path, mime in candidates:
        if path.exists():
            return FileResponse(
                str(path),
                media_type=mime,
                headers={"Cache-Control": "no-cache"},
            )
    for pdir in reversed(list_valid_part_dirs(meeting_dir)):
        for name, mime in (
            ("mixed.m4a", "audio/mp4"),
            ("recording.mp4", "audio/mp4"),
            ("remote.m4a", "audio/mp4"),
            ("mic.m4a", "audio/mp4"),
        ):
            p = pdir / name
            if p.exists():
                return FileResponse(
                    str(p),
                    media_type=mime,
                    headers={"Cache-Control": "no-cache"},
                )
    raise HTTPException(status_code=404, detail="音频文件不存在")


@app.api_route("/api/meetings/{meeting_id}/speaker-clip/{speaker_id}", methods=["GET", "HEAD"])
async def api_speaker_clip(
    meeting_id: str,
    speaker_id: str,
    index: int = Query(default=0, ge=0, le=5),
):
    meeting_dir, meta = _require_meeting(meeting_id)
    spk = next((s for s in meta.speaker_stats if s.speaker_id == speaker_id), None)
    if not spk:
        raise HTTPException(status_code=404, detail="未找到该发言人信息")

    clips = spk.sample_clips
    if clips:
        idx = min(index, len(clips) - 1)
        b_ms = clips[idx].begin_ms
        e_ms = clips[idx].end_ms
        clip_text = clips[idx].text
        clip_count = len(clips)
    else:
        idx = 0
        b_ms = spk.sample_begin_ms
        e_ms = spk.sample_end_ms
        clip_text = ""
        clip_count = 1

    clips_dir = meeting_dir / ".clips"
    clips_dir.mkdir(exist_ok=True)
    clip_path = clips_dir / f"{speaker_id}_{idx}.wav"

    if not clip_path.exists():
        tracks = find_track_files(meeting_dir)
        if spk.source == "mic" and tracks["mic"]:
            src = tracks["mic"]
        elif spk.source == "remote" and tracks["remote"]:
            src = tracks["remote"]
        else:
            src = (
                (meeting_dir / "recording.mp4")
                if (meeting_dir / "recording.mp4").exists()
                else (
                    (meeting_dir / "audio.m4a")
                    if (meeting_dir / "audio.m4a").exists()
                    else (tracks["mixed"] or tracks["remote"] or tracks["mic"])
                )
            )
        if not src or not src.exists():
            raise HTTPException(status_code=404, detail="未找到音频源文件")
        await extract_speaker_clip(src, b_ms, e_ms, clip_path)

    return FileResponse(
        str(clip_path),
        media_type="audio/wav",
        headers={
            "X-Clip-Count": str(clip_count),
            "X-Clip-Index": str(idx),
            "X-Clip-Text": quote(clip_text, safe=""),
            "Cache-Control": "no-cache",
        },
    )


# ---------------- Speakers, Segments, Bookmarks & Action Items ----------------

@app.post("/api/meetings/{meeting_id}/speakers/rename")
async def api_rename_speaker(meeting_id: str, req: RenameSpeakerRequest):
    meeting_dir, meta = _require_meeting(meeting_id)
    try:
        meta, segments, summary_md, action_items, hints = await asyncio.to_thread(
            rename_speaker_in_meeting, meeting_dir, meta, req.speaker_id, req.new_name
        )
        event_bus.publish("meeting.upsert", meta.model_dump())
        event_bus.publish(
            "action.changed",
            {"id": meta.id, "action_items": [a.model_dump() for a in action_items]},
        )
        return {
            "meeting": meta.model_dump(),
            "segments": [s.model_dump() for s in segments],
            "summary_md": summary_md,
            "action_items": [a.model_dump() for a in action_items],
            "speaker_hints": [h.model_dump() for h in hints],
        }
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/meetings/{meeting_id}/speakers/merge")
async def api_merge_speakers(meeting_id: str, req: MergeSpeakersRequest):
    meeting_dir, meta = _require_meeting(meeting_id)
    try:
        meta, segments, summary_md, action_items, hints = await asyncio.to_thread(
            merge_speakers_in_meeting,
            meeting_dir,
            meta,
            req.source_speaker_id,
            req.target_speaker_id,
        )
        event_bus.publish("meeting.upsert", meta.model_dump())
        event_bus.publish(
            "action.changed",
            {"id": meta.id, "action_items": [a.model_dump() for a in action_items]},
        )
        return {
            "meeting": meta.model_dump(),
            "segments": [s.model_dump() for s in segments],
            "summary_md": summary_md,
            "action_items": [a.model_dump() for a in action_items],
            "speaker_hints": [h.model_dump() for h in hints],
        }
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.patch("/api/meetings/{meeting_id}/segments/{seg_id}")
async def api_update_segment(meeting_id: str, seg_id: str, req: UpdateSegmentRequest):
    meeting_dir, meta = _require_meeting(meeting_id)
    segments = await asyncio.to_thread(load_transcript_segments, meeting_dir)
    target = next((s for s in segments if s.id == seg_id), None)
    if not target:
        raise HTTPException(status_code=404, detail="发言片段不存在")

    if req.text is not None:
        target.text = req.text.strip()
    if req.speaker_id is not None and req.speaker_id in meta.speakers:
        target.speaker_id = req.speaker_id
        target.speaker_name = meta.speakers[req.speaker_id]

    meta = await asyncio.to_thread(save_transcript_files, meeting_dir, meta, segments)
    meta = await asyncio.to_thread(
        storage.update_meeting_fields, meta.id, transcript_edited=True
    ) or meta
    event_bus.publish("meeting.upsert", meta.model_dump())
    return {"meeting": meta.model_dump(), "segments": [s.model_dump() for s in segments]}


@app.post("/api/meetings/{meeting_id}/bookmarks")
async def api_add_bookmark(meeting_id: str, req: CreateBookmarkRequest):
    _, meta = _require_meeting(meeting_id)
    bm = await asyncio.to_thread(
        storage.add_bookmark, meta.id, req.timestamp_ms, req.kind, req.note
    )
    all_bms = await asyncio.to_thread(storage.get_bookmarks, meta.id)
    bm_dicts = [b.model_dump() for b in all_bms]
    event_bus.publish("bookmark.changed", {"id": meta.id, "bookmarks": bm_dicts})
    return {"bookmark": bm.model_dump(), "bookmarks": bm_dicts}


@app.delete("/api/meetings/{meeting_id}/bookmarks/{bm_id}")
async def api_delete_bookmark(meeting_id: str, bm_id: str):
    _, meta = _require_meeting(meeting_id)
    ok = await asyncio.to_thread(storage.delete_bookmark, meta.id, bm_id)
    if not ok:
        raise HTTPException(status_code=404, detail="书签不存在")
    all_bms = await asyncio.to_thread(storage.get_bookmarks, meta.id)
    bm_dicts = [b.model_dump() for b in all_bms]
    event_bus.publish("bookmark.changed", {"id": meta.id, "bookmarks": bm_dicts})
    return {"ok": True, "bookmarks": bm_dicts}


@app.post("/api/meetings/{meeting_id}/actions")
async def api_create_action_item(meeting_id: str, req: CreateActionItemRequest):
    _, meta = _require_meeting(meeting_id)
    clean_text = req.text.strip()
    if not clean_text:
        raise HTTPException(status_code=400, detail="待办内容不能为空")

    sid = (req.assignee_speaker_id or "").strip() or None
    if sid and sid in meta.speakers:
        aname = (req.assignee_name or "").strip() or meta.speakers[sid]
    else:
        sid = None
        aname = (req.assignee_name or "").strip() or "待明确"

    created = await asyncio.to_thread(
        storage.add_action_item,
        meta.id,
        text=clean_text,
        assignee_speaker_id=sid,
        assignee_name=aname,
        due_date=req.due_date,
        timestamp_ms=req.timestamp_ms,
        segment_id=req.segment_id,
    )
    all_actions = await asyncio.to_thread(storage.get_action_items, meta.id)
    act_dicts = [a.model_dump() for a in all_actions]
    event_bus.publish("action.changed", {"id": meta.id, "action_items": act_dicts})
    return {"action_item": created.model_dump(), "action_items": act_dicts}


@app.patch("/api/meetings/{meeting_id}/actions/{action_id}")
async def api_update_action_item(meeting_id: str, action_id: str, req: UpdateActionItemRequest):
    _, meta = _require_meeting(meeting_id)
    if req.text is not None and not req.text.strip():
        raise HTTPException(status_code=400, detail="待办内容不能为空")

    update_kwargs: dict[str, object] = {
        "done": req.done,
        "text": req.text,
        "due_date": req.due_date,
    }
    fields_set = req.model_fields_set
    if "assignee_speaker_id" in fields_set:
        sid = (req.assignee_speaker_id or "").strip() or None
        if sid and sid in meta.speakers:
            update_kwargs["assignee_speaker_id"] = sid
            if "assignee_name" in fields_set and (req.assignee_name or "").strip():
                update_kwargs["assignee_name"] = req.assignee_name.strip()
            else:
                update_kwargs["assignee_name"] = meta.speakers[sid]
        else:
            update_kwargs["assignee_speaker_id"] = None
            if "assignee_name" in fields_set:
                update_kwargs["assignee_name"] = (req.assignee_name or "").strip() or "待明确"
            else:
                update_kwargs["assignee_name"] = "待明确"
    elif "assignee_name" in fields_set:
        update_kwargs["assignee_name"] = (req.assignee_name or "").strip() or "待明确"

    try:
        updated = await asyncio.to_thread(
            storage.update_action_item,
            meta.id,
            action_id,
            **update_kwargs,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    if not updated:
        raise HTTPException(status_code=404, detail="待办事项不存在")
    all_actions = await asyncio.to_thread(storage.get_action_items, meta.id)
    act_dicts = [a.model_dump() for a in all_actions]
    event_bus.publish("action.changed", {"id": meta.id, "action_items": act_dicts})
    return {"action_item": updated.model_dump(), "action_items": act_dicts}


@app.delete("/api/meetings/{meeting_id}/actions/{action_id}")
async def api_delete_action_item(meeting_id: str, action_id: str):
    _, meta = _require_meeting(meeting_id)
    ok = await asyncio.to_thread(storage.delete_action_item, meta.id, action_id)
    if not ok:
        raise HTTPException(status_code=404, detail="待办事项不存在")
    all_actions = await asyncio.to_thread(storage.get_action_items, meta.id)
    act_dicts = [a.model_dump() for a in all_actions]
    event_bus.publish("action.changed", {"id": meta.id, "action_items": act_dicts})
    return {"ok": True, "action_items": act_dicts}


# ---------------- Reprocess & Streaming Summary Regenerate ----------------

@app.post("/api/meetings/{meeting_id}/reprocess")
async def api_reprocess_meeting(meeting_id: str, from_stage: str = "transcribing"):
    meeting_dir, _ = _require_meeting(meeting_id)
    imported_candidates = list(meeting_dir.glob("imported_source.*"))
    imported_src = imported_candidates[0] if imported_candidates else None

    if from_stage == "archiving":
        pipeline.schedule_full_pipeline(meeting_dir, archive_only=True)
    elif from_stage == "compressing":
        pipeline.schedule_full_pipeline(
            meeting_dir, imported_source=imported_src, skip_compress=False, skip_transcribe=False
        )
    elif from_stage == "transcribing":
        pipeline.schedule_full_pipeline(
            meeting_dir, imported_source=imported_src, skip_compress=True, skip_transcribe=False
        )
    else:
        pipeline.schedule_full_pipeline(
            meeting_dir, imported_source=imported_src, skip_compress=True, skip_transcribe=True
        )
    return {"ok": True, "stage": from_stage}


@app.post("/api/meetings/{meeting_id}/summary/regenerate")
async def api_regenerate_summary(
    meeting_id: str,
    req: RegenerateSummaryRequest = Body(default_factory=RegenerateSummaryRequest),
):
    meeting_dir, _ = _require_meeting(meeting_id)
    segments = await asyncio.to_thread(load_transcript_segments, meeting_dir)
    if not segments:
        raise HTTPException(status_code=400, detail="当前没有逐字稿，无法生成纪要")

    task = pipeline.schedule_regenerate_summary(
        meeting_dir=meeting_dir,
        template=req.template,
        custom_prompt=req.custom_prompt,
        model_override=req.model,
    )
    if req.sync:
        try:
            res = await task
            return {
                "meeting": res["meeting"].model_dump(),
                "summary_md": res["summary_md"],
                "action_items": [a.model_dump() for a in res["action_items"]],
                "speaker_hints": [h.model_dump() for h in res["speaker_hints"]],
            }
        except Exception as exc:
            raise HTTPException(status_code=500, detail=str(exc))

    return {"ok": True, "streaming": True}


# ---------------- Export, Download & Reveal ----------------

@app.post("/api/meetings/{meeting_id}/export")
async def api_export_meeting(meeting_id: str):
    """Strictly locked to configured cfg.export_dir (no arbitrary query path override)."""
    meeting_dir, meta = _require_meeting(meeting_id)
    cfg = load_config()
    target_dir = (cfg.export_dir or "").strip()
    if not target_dir:
        raise HTTPException(status_code=400, detail="请先在「设置」中配置导出目录（例如 Obsidian 笔记目录）")

    out_file = await asyncio.to_thread(export_combined_markdown, meeting_dir, meta, target_dir)
    await asyncio.to_thread(storage.update_meeting_fields, meta.id, exported_path=str(out_file))
    return {"ok": True, "path": str(out_file)}


def _content_disposition(filename: str) -> str:
    ascii_fallback = re.sub(r"[^A-Za-z0-9._-]", "_", filename) or "download"
    return f'attachment; filename="{ascii_fallback}"; filename*=UTF-8\'\'{quote(filename)}'


def _safe_unlink(path: Path) -> None:
    try:
        if path.exists():
            path.unlink()
    except Exception:
        pass


def _load_meeting_export_bundle(meeting_dir: Path, meta: MeetingMeta):
    segments = load_transcript_segments(meeting_dir)
    _, summary_md = storage.get_summary_texts(meta.id)
    if not summary_md:
        summary_path = meeting_dir / "summary.md"
        if summary_path.exists():
            summary_md = summary_path.read_text(encoding="utf-8")
    action_items = storage.get_action_items(meta.id)
    bookmarks = storage.get_bookmarks(meta.id)
    return summary_md, segments, action_items, bookmarks


@app.get("/api/meetings/{meeting_id}/clean-export")
async def api_clean_export(
    meeting_id: str,
    scope: str = Query(default="summary"),
):
    if scope not in ("summary", "transcript", "both"):
        raise HTTPException(status_code=400, detail="无效的 scope，仅支持 summary / transcript / both")
    meeting_dir, meta = _require_meeting(meeting_id)
    summary_md, segments, action_items, bookmarks = await asyncio.to_thread(
        _load_meeting_export_bundle, meeting_dir, meta
    )
    return await asyncio.to_thread(
        build_clean_exports, meta, summary_md, segments, action_items, bookmarks, scope  # type: ignore[arg-type]
    )


@app.api_route("/api/meetings/{meeting_id}/download/{kind}", methods=["GET", "HEAD"])
async def api_download_artifact(meeting_id: str, kind: str):
    meeting_dir, meta = _require_meeting(meeting_id)
    safe_name = re.sub(r'[\\/:*?"<>|\r\n]+', "_", meta.title or meeting_id).strip(" ._") or meeting_id

    if kind == "summary":
        p = meeting_dir / "summary.md"
        if p.exists():
            return FileResponse(str(p), media_type="text/markdown; charset=utf-8", filename=f"{safe_name}_会议纪要.md")
        _, summary_md = await asyncio.to_thread(storage.get_summary_texts, meta.id)
        if not summary_md:
            raise HTTPException(status_code=404, detail="暂无纪要文件")
        return Response(
            content=summary_md.encode("utf-8"),
            media_type="text/markdown; charset=utf-8",
            headers={"Content-Disposition": _content_disposition(f"{safe_name}_会议纪要.md")},
        )

    if kind == "transcript":
        p = meeting_dir / "transcript.md"
        if not p.exists():
            raise HTTPException(status_code=404, detail="暂无逐字稿文件")
        return FileResponse(str(p), media_type="text/markdown; charset=utf-8", filename=f"{safe_name}_逐字稿.md")

    if kind == "video":
        p = meeting_dir / "recording.mp4"
        if not p.exists():
            p = meeting_dir / "raw_video.mp4"
        if not p.exists():
            raise HTTPException(status_code=404, detail="暂无录屏文件")
        return FileResponse(str(p), media_type="video/mp4", filename=f"{safe_name}.mp4")

    if kind == "audio":
        tmp_audio = Path(tempfile.gettempdir()) / f"meetnote_{meta.id}_{uuid.uuid4().hex[:8]}.m4a"
        try:
            audio_p = await ensure_downloadable_audio(meeting_dir, output_path=tmp_audio)
        except FileNotFoundError as exc:
            _safe_unlink(tmp_audio)
            raise HTTPException(status_code=404, detail=str(exc))
        except Exception as exc:
            _safe_unlink(tmp_audio)
            raise HTTPException(status_code=500, detail=f"生成纯音频失败：{exc}")
        bg = BackgroundTask(_safe_unlink, tmp_audio) if audio_p == tmp_audio else None
        return FileResponse(str(audio_p), media_type="audio/mp4", filename=f"{safe_name}.m4a", background=bg)

    if kind == "srt":
        segments = await asyncio.to_thread(load_transcript_segments, meeting_dir)
        if not segments:
            raise HTTPException(status_code=404, detail="暂无逐字稿可导出 SRT 字幕")
        srt_text = await asyncio.to_thread(render_srt, segments)
        return Response(
            content=srt_text.encode("utf-8"),
            media_type="application/x-subrip; charset=utf-8",
            headers={"Content-Disposition": _content_disposition(f"{safe_name}.srt")},
        )

    if kind == "vtt":
        segments = await asyncio.to_thread(load_transcript_segments, meeting_dir)
        if not segments:
            raise HTTPException(status_code=404, detail="暂无逐字稿可导出 VTT 字幕")
        vtt_text = await asyncio.to_thread(render_vtt, segments)
        return Response(
            content=vtt_text.encode("utf-8"),
            media_type="text/vtt; charset=utf-8",
            headers={"Content-Disposition": _content_disposition(f"{safe_name}.vtt")},
        )

    if kind == "docx":
        summary_md, segments, action_items, bookmarks = await asyncio.to_thread(
            _load_meeting_export_bundle, meeting_dir, meta
        )
        if not summary_md and not segments and not action_items:
            raise HTTPException(status_code=404, detail="暂无纪要或逐字稿可导出 Word 文档")
        tmp_docx = Path(tempfile.gettempdir()) / f"meetnote_{meta.id}_{uuid.uuid4().hex[:8]}.docx"
        try:
            await asyncio.to_thread(
                generate_docx, meta, summary_md, segments, action_items, bookmarks, tmp_docx
            )
        except Exception as exc:
            _safe_unlink(tmp_docx)
            raise HTTPException(status_code=500, detail=f"导出 Word 文档失败：{exc}")
        return FileResponse(
            str(tmp_docx),
            media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            filename=f"{safe_name}_会议纪要.docx",
            background=BackgroundTask(_safe_unlink, tmp_docx),
        )

    if kind == "pdf":
        summary_md, segments, action_items, bookmarks = await asyncio.to_thread(
            _load_meeting_export_bundle, meeting_dir, meta
        )
        if not summary_md and not segments and not action_items:
            raise HTTPException(status_code=404, detail="暂无纪要或逐字稿可导出 PDF 文档")
        tmp_pdf = Path(tempfile.gettempdir()) / f"meetnote_{meta.id}_{uuid.uuid4().hex[:8]}.pdf"
        try:
            await generate_pdf(meta, summary_md, segments, action_items, bookmarks, tmp_pdf)
        except Exception as exc:
            _safe_unlink(tmp_pdf)
            raise HTTPException(status_code=503, detail=str(exc))
        return FileResponse(
            str(tmp_pdf),
            media_type="application/pdf",
            filename=f"{safe_name}_会议纪要.pdf",
            background=BackgroundTask(_safe_unlink, tmp_pdf),
        )

    raise HTTPException(status_code=400, detail="不支持的下载类型")


@app.post("/api/meetings/{meeting_id}/reveal")
async def api_reveal_in_finder(meeting_id: str):
    meeting_dir = _require_meeting_dir(meeting_id)
    if sys.platform == "win32":
        subprocess.Popen(["explorer", str(meeting_dir)], **subprocess_no_window_kwargs())
    elif sys.platform == "darwin":
        subprocess.Popen(["open", str(meeting_dir)], **subprocess_no_window_kwargs())
    else:
        subprocess.Popen(["xdg-open", str(meeting_dir)], **subprocess_no_window_kwargs())
    return {"ok": True}


# ---------------- Storage Summary, System Health & Logs ----------------

@app.get("/api/storage/summary")
async def api_storage_summary():
    def _collect() -> dict:
        ensure_dirs()
        meetings = storage.list_meetings()
        items = []
        total_bytes = 0
        for m in meetings:
            mdir = resolve_meeting_dir(m.id, must_exist=True)
            bd = compute_meeting_disk_breakdown(mdir) if mdir else {
                "video_bytes": 0,
                "audio_bytes": 0,
                "other_bytes": 0,
                "total_bytes": 0,
            }
            total_bytes += bd["total_bytes"]
            items.append(
                {
                    "id": m.id,
                    "title": m.title,
                    "created_at": m.created_at,
                    "pinned": m.pinned,
                    "archived": m.archived,
                    "has_video": m.has_video,
                    "video_bytes": bd["video_bytes"],
                    "audio_bytes": bd["audio_bytes"],
                    "other_bytes": bd["other_bytes"],
                    "total_bytes": bd["total_bytes"],
                }
            )
        items.sort(key=lambda x: x["total_bytes"], reverse=True)
        try:
            free_disk_bytes = int(shutil.disk_usage(MEETINGS_DIR).free)
        except Exception:
            free_disk_bytes = 0
        return {
            "total_bytes": total_bytes,
            "free_disk_bytes": free_disk_bytes,
            "meeting_count": len(items),
            "items": items,
        }

    return await asyncio.to_thread(_collect)


async def _probe_ffmpeg_health() -> tuple[bool, str, bool]:
    ffmpeg_ok = False
    ffmpeg_version = ""
    svtav1_ok = False
    try:
        rc, out, _ = await run_subprocess(["ffmpeg", "-version"], timeout=5.0)
        if rc == 0 and out:
            ffmpeg_ok = True
            first = out.decode("utf-8", errors="ignore").splitlines()[0].strip()
            ffmpeg_version = first
    except Exception:
        return False, "", False

    if ffmpeg_ok:
        try:
            rc2, out2, _ = await run_subprocess(["ffmpeg", "-hide_banner", "-encoders"], timeout=5.0)
            if rc2 == 0 and out2:
                svtav1_ok = "libsvtav1" in out2.decode("utf-8", errors="ignore")
        except Exception:
            pass
    return ffmpeg_ok, ffmpeg_version, svtav1_ok


async def _probe_codesign_authority() -> str:
    if sys.platform != "darwin":
        return ""
    app_path = MEET_NOTE_BAR_APP
    if not app_path.exists():
        return "未找到 MeetNote.app"
    try:
        rc, out, err = await run_subprocess(["codesign", "-dvv", str(app_path)], timeout=5.0)
        combined = (out + err).decode("utf-8", errors="ignore")
        authorities = [
            line.split("=", 1)[1].strip()
            for line in combined.splitlines()
            if line.startswith("Authority=")
        ]
        if authorities:
            return authorities[0]
        if "Signature=adhoc" in combined:
            return "ad-hoc (临时签名)"
        return "未签名" if rc != 0 else "已签名"
    except Exception:
        return "检测失败"


@app.get("/api/system/health")
async def api_system_health():
    (ffmpeg_ok, ffmpeg_version, svtav1_ok), codesign_auth, env, sqlite_ok = await asyncio.gather(
        _probe_ffmpeg_health(),
        _probe_codesign_authority(),
        recorder.get_environment(),
        asyncio.to_thread(storage.check_health),
    )
    try:
        log_size_bytes = BACKEND_LOG_PATH.stat().st_size if BACKEND_LOG_PATH.exists() else 0
    except Exception:
        log_size_bytes = 0
    platform_name = str(env.get("platform") or get_platform_name())
    asr_info = get_active_asr_summary(load_config())
    return {
        "version": APP_VERSION,
        "platform": platform_name,
        "control_channel": recorder.control_channel_kind(),
        "ffmpeg_ok": ffmpeg_ok,
        "ffmpeg_version": ffmpeg_version,
        "svtav1_ok": svtav1_ok,
        "sqlite_ok": sqlite_ok,
        "codesign_authority": codesign_auth,
        "menubar_connected": bool(env.get("menubarConnected")),
        "permissions": env.get("permissions") or {},
        "log_size_bytes": log_size_bytes,
        "asr_provider": asr_info["provider"],
        "asr_model": asr_info["model"],
    }


@app.get("/api/system/logs")
async def api_system_logs(lines: int = Query(default=200, ge=10, le=2000)):
    def _read_tail() -> dict:
        if not BACKEND_LOG_PATH.exists():
            return {"lines": [], "log_path": str(BACKEND_LOG_PATH), "size_bytes": 0}
        size = BACKEND_LOG_PATH.stat().st_size
        tail: deque[str] = deque(maxlen=lines)
        with open(BACKEND_LOG_PATH, "r", encoding="utf-8", errors="replace") as fp:
            for ln in fp:
                tail.append(_scrub_log_line(ln.rstrip("\r\n")))
        return {
            "lines": list(tail),
            "log_path": str(BACKEND_LOG_PATH),
            "size_bytes": size,
        }

    return await asyncio.to_thread(_read_tail)


@app.get("/api/system/logs/download")
async def api_download_system_logs():
    def _read_all() -> bytes:
        if not BACKEND_LOG_PATH.exists():
            return b""
        text = BACKEND_LOG_PATH.read_text(encoding="utf-8", errors="replace")
        return _scrub_log_line(text).encode("utf-8")

    data = await asyncio.to_thread(_read_all)
    return Response(
        content=data,
        media_type="text/plain; charset=utf-8",
        headers={"Content-Disposition": _content_disposition("meetnote_backend.log")},
    )


# ---------------- Settings & System Lifecycle ----------------

@app.get("/api/settings")
async def api_get_settings():
    return get_masked_settings_dict(load_config())


async def _sync_hotwords_and_broadcast(cfg: AppConfig, force_recreate: bool = False) -> None:
    try:
        await sync_hotwords_vocabulary(cfg, force_recreate=force_recreate)
    except Exception as exc:
        logger.warning("background hotwords sync failed: %s", exc)
    finally:
        event_bus.publish("settings.updated", get_masked_settings_dict(load_config()))


@app.put("/api/settings")
async def api_update_settings(req: UpdateSettingsRequest):
    current = load_config()
    merged = current.model_dump()
    patch = req.model_dump(exclude_unset=True)

    hotwords_changed = False
    model_changed = False
    base_changed = False
    provider_changed = False

    clear_openai_key = bool(patch.pop("clear_openai_asr_api_key", False))
    target_provider = patch.get("asr_provider") or merged.get("asr_provider") or "aliyun_dashscope"

    for k, v in patch.items():
        if k not in merged:
            continue
        if k == "asr_provider" and v is not None:
            if v != merged.get("asr_provider"):
                provider_changed = True
                merged[k] = v
        elif k in ("aliyun_api_key", "llm_api_key", "openai_asr_api_key"):
            # Resolve credentials once all URLs have been normalized, independent of field order.
            continue
        elif k == "llm_base_url" and v is not None:
            try:
                merged[k] = validate_and_normalize_http_url(v, label="大模型接口地址")
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc))
        elif k == "openai_asr_base_url" and v is not None:
            raw_url = str(v).strip()
            if not raw_url:
                if target_provider == "openai_compatible":
                    raise HTTPException(status_code=400, detail="OpenAI 兼容 ASR 接口地址不能为空")
            else:
                try:
                    merged[k] = validate_and_normalize_openai_asr_base_url(raw_url)
                except ValueError as exc:
                    raise HTTPException(status_code=400, detail=str(exc))
        elif k == "openai_asr_model" and v is not None:
            new_model = str(v).strip()
            if new_model:
                merged[k] = new_model
            elif target_provider == "openai_compatible":
                raise HTTPException(status_code=400, detail="OpenAI 兼容 ASR 模型名称不能为空")
        elif k == "openai_asr_prompt" and v is not None:
            merged[k] = str(v).strip()[:2000]
        elif k == "asr_hotwords" and isinstance(v, list):
            cleaned = [str(w).strip() for w in v if str(w).strip()]
            if cleaned != merged.get("asr_hotwords"):
                hotwords_changed = True
            merged[k] = cleaned
        elif k == "aliyun_asr_model" and v is not None:
            new_model = str(v).strip()
            if new_model and new_model != merged.get("aliyun_asr_model"):
                model_changed = True
                merged[k] = new_model
        elif k == "aliyun_base_url" and v is not None:
            new_base = str(v).strip()
            if new_base:
                try:
                    norm_ali = validate_and_normalize_http_url(new_base, label="阿里云百炼接口地址")
                except ValueError as exc:
                    raise HTTPException(status_code=400, detail=str(exc))
                if norm_ali != merged.get("aliyun_base_url"):
                    base_changed = True
                    merged[k] = norm_ali
        elif k == "mic_device_uid":
            merged[k] = (str(v).strip() or None) if v is not None else None
        elif v is not None or k == "asr_speaker_count_hint":
            merged[k] = v

    for provider in ("aliyun", "openai_asr", "llm"):
        key_field = f"{provider}_api_key"
        url_field = f"{provider}_base_url"
        merged[key_field] = resolve_api_key(
            patch.get(key_field), getattr(current, key_field), merged[url_field], getattr(current, url_field)
        )
    key_changed = merged["aliyun_api_key"] != current.aliyun_api_key
    if clear_openai_key:
        merged["openai_asr_api_key"] = ""

    updated = AppConfig.model_validate(merged)
    save_config(updated)
    masked = get_masked_settings_dict(updated)
    event_bus.publish("settings.updated", masked)

    # Sync/delete/rebuild DashScope vocabulary ONLY when active provider is aliyun_dashscope
    # (Switching to openai_compatible never errors and preserves existing asr_vocabulary_id!)
    needs_rebuild = model_changed or key_changed or base_changed
    switched_to_aliyun = provider_changed and updated.asr_provider == "aliyun_dashscope"
    if updated.asr_provider == "aliyun_dashscope" and (
        hotwords_changed
        or (needs_rebuild and (updated.asr_hotwords or updated.asr_vocabulary_id))
        or (switched_to_aliyun and updated.asr_hotwords)
    ):
        asyncio.create_task(_sync_hotwords_and_broadcast(updated, force_recreate=needs_rebuild))

    return masked


@app.post("/api/settings/test-asr")
async def api_test_asr(req: Optional[TestAsrRequest] = Body(default=None)):
    cfg = load_config()
    return await test_asr_connection(cfg, req)


@app.post("/api/settings/test-aliyun")
async def api_test_aliyun(req: Optional[TestAliyunRequest] = Body(default=None)):
    cfg = load_config()
    return await test_aliyun_connection(
        cfg,
        api_key=req.api_key if req else None,
        base_url=req.base_url if req else None,
        model=req.model if req else None,
    )


@app.post("/api/settings/test-llm")
async def api_test_llm(req: Optional[TestLlmRequest] = Body(default=None)):
    cfg = load_config()
    return await test_llm_connection(
        cfg,
        api_key=req.api_key if req else None,
        base_url=req.base_url if req else None,
        model=req.model if req else None,
        enable_thinking=req.enable_thinking if req else None,
    )


@app.post("/api/settings/list-models", response_model=ListModelsResponse)
async def api_list_models(req: ListModelsRequest):
    cfg = load_config()
    return await list_available_models(
        cfg=cfg,
        kind=req.kind,
        base_url=req.base_url,
        api_key=req.api_key,
    )


@app.post("/api/system/shutdown")
async def api_system_shutdown():
    """Gracefully stop any active recording, notify MeetNoteBar, and exit backend cleanly."""
    try:
        live = await recorder.get_live_status()
        if live.get("isRecording"):
            await recorder.stop_recording()
    except Exception:
        pass

    async def _delayed_exit() -> None:
        await asyncio.sleep(0.35)
        try:
            await recorder.shutdown_menubar()
        except Exception:
            pass
        if sys.platform == "win32":
            try:
                await recorder.close()
                await pipeline.shutdown()
                event_bus.close_all()
            except Exception:
                pass
        os.kill(os.getpid(), signal.SIGTERM)

    asyncio.create_task(_delayed_exit())
    return {"ok": True, "message": "MeetNote 正在优雅退出..."}
