from __future__ import annotations

import asyncio
import logging
import re
import shutil
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Optional

from backend.asr_router import get_active_asr_summary, transcribe_meeting
from backend.compressor import (
    archive_video_background,
    cleanup_raw_artifacts,
    extract_speaker_clip,
    fast_remux_playable_mp4,
    find_track_files,
    load_capture_meta,
    stitch_meeting_parts,
)
from backend.config import AppConfig, load_config
from backend.events import event_bus
from backend.exporter import (
    export_combined_markdown,
    load_transcript_segments,
    render_transcript_markdown,
    save_transcript_files,
)
from backend.llm_minutes import generate_meeting_minutes
from backend.models import MeetingMeta, TranscriptSegment
from backend.storage import (
    atomic_write_text,
    compute_meeting_disk_bytes,
    resolve_meeting_dir,
    storage,
)

logger = logging.getLogger("meetnote.pipeline")
_DEFAULT_TITLE_RE = re.compile(r"^(腾讯会议|导入会议|会议记录)\s+\d{2}-\d{2}\s+\d{2}:\d{2}$")
_PART_DIR_RE = re.compile(r"^part_(\d+)$")
_MEDIA_PROBE_NAMES = (
    "raw_video.mp4",
    "recording.mp4",
    "remote.m4a",
    "mic.m4a",
    "remote.wav",
    "mic.wav",
    "mixed.m4a",
)


def _dir_has_media(directory: Path, min_bytes: int = 64) -> bool:
    if not directory or not directory.is_dir():
        return False
    for name in _MEDIA_PROBE_NAMES:
        p = directory / name
        if p.exists() and p.stat().st_size > min_bytes:
            return True
    return False


def list_valid_part_dirs(meeting_dir: Path, min_bytes: int = 64) -> list[Path]:
    """Return sorted parts/part_XX directories that contain valid media files."""
    parts_root = meeting_dir / "parts"
    if not parts_root.is_dir():
        return []
    found: list[tuple[int, Path]] = []
    for child in parts_root.iterdir():
        if not child.is_dir():
            continue
        m = _PART_DIR_RE.fullmatch(child.name)
        if m and _dir_has_media(child, min_bytes=min_bytes):
            found.append((int(m.group(1)), child))
    found.sort(key=lambda x: x[0])
    return [p for _, p in found]


def _compute_parts_sig(part_dirs: list[Path]) -> list[str]:
    sigs: list[str] = []
    for pdir in part_dirs:
        total_sz = 0
        for name in _MEDIA_PROBE_NAMES:
            fp = pdir / name
            if fp.exists():
                try:
                    total_sz += fp.stat().st_size
                except Exception:
                    pass
        sigs.append(f"{pdir.name}:{total_sz}")
    return sigs


def _parse_deadline_dt(deadline_iso: Optional[str]) -> Optional[datetime]:
    if not deadline_iso or not deadline_iso.strip():
        return None
    try:
        dt = datetime.fromisoformat(deadline_iso.strip())
        if dt.tzinfo is None:
            local_tz = datetime.now().astimezone().tzinfo
            dt = dt.replace(tzinfo=local_tz)
        return dt
    except Exception:
        return None


def _merge_transcript_segments_and_speakers(
    sources_with_offsets: list[tuple[MeetingMeta, Path, int]],
) -> list[TranscriptSegment]:
    """
    Shift & concatenate existing transcript segments across multiple source meetings (retranscribe=False)
    while cleanly deduplicating speakers:
    - 'me' always unifies to 'me' (preserving any customized display name over default '我').
    - Matching display names across parts share the same speaker_id.
    - Colliding speaker_ids with different display names receive fresh non-colliding IDs.
    """
    name_to_sid: dict[str, str] = {}
    used_sids: set[str] = set()
    next_remote_idx = 0

    # Determine unified display name for 'me'
    me_display_name = "我"
    for src_meta, src_dir, _ in sources_with_offsets:
        cand_me = (src_meta.speakers or {}).get("me")
        if cand_me and cand_me.strip():
            if me_display_name == "我" or cand_me.strip() != "我":
                me_display_name = cand_me.strip()
                if me_display_name != "我":
                    break

    def _alloc_remote_id() -> str:
        nonlocal next_remote_idx
        while f"remote_{next_remote_idx}" in used_sids:
            next_remote_idx += 1
        sid = f"remote_{next_remote_idx}"
        next_remote_idx += 1
        used_sids.add(sid)
        return sid

    merged_segments: list[TranscriptSegment] = []

    for src_meta, src_dir, offset_ms in sources_with_offsets:
        segs = load_transcript_segments(src_dir)
        if not segs:
            continue

        # Build per-source speaker_id -> (unified_id, unified_name) mapping
        local_map: dict[str, tuple[str, str]] = {}
        for seg in segs:
            if seg.speaker_id in local_map:
                continue
            raw_sid = seg.speaker_id or "remote_0"
            raw_name = (
                (src_meta.speakers or {}).get(raw_sid) or seg.speaker_name or raw_sid
            ).strip()

            if raw_sid == "me" or seg.source == "mic":
                used_sids.add("me")
                local_map[raw_sid] = ("me", me_display_name)
                continue

            name_key = raw_name.lower()
            if name_key in name_to_sid:
                uid = name_to_sid[name_key]
                local_map[raw_sid] = (uid, raw_name)
            else:
                if raw_sid not in used_sids and raw_sid != "me":
                    uid = raw_sid
                    used_sids.add(uid)
                else:
                    uid = _alloc_remote_id()
                name_to_sid[name_key] = uid
                local_map[raw_sid] = (uid, raw_name)

        for seg in segs:
            uid, uname = local_map.get(seg.speaker_id, (seg.speaker_id, seg.speaker_name))
            b_ms = max(0, int(seg.begin_ms) + offset_ms)
            e_ms = max(b_ms, int(seg.end_ms) + offset_ms)
            merged_segments.append(
                TranscriptSegment(
                    id=seg.id,
                    speaker_id=uid,
                    speaker_name=uname,
                    source="mic" if uid == "me" else seg.source,
                    begin_ms=b_ms,
                    end_ms=e_ms,
                    text=seg.text,
                )
            )

    merged_segments.sort(key=lambda s: (s.begin_ms, s.end_ms))
    for idx, seg in enumerate(merged_segments, start=1):
        seg.id = f"seg_{idx:04d}"
    return merged_segments


class PipelineRunner:
    """
    DAG Dual-Lane Parallel Post-Meeting Orchestrator:
    - t=0s: Fast zero-reencode remux (<0.5s) makes recording.mp4 immediately playable.
    - Immediately fans out in parallel:
        Lane A (Fast User-Value Path): DashScope ASR -> Pre-extract audition clips -> Streaming LLM Minutes (SSE)
        Lane B (Background Archive):   SVT-AV1 scm=1 (<=10s KF) behind global Semaphore(1)
    - Post-DAG finalizer cleans raw_video.mp4 & legacy WAVs ONLY after BOTH lanes finish.
    - Every ffmpeg subprocess is registered so cancel/delete terminates orphans immediately.
    """

    def __init__(self) -> None:
        self._fast_tasks: dict[str, asyncio.Task] = {}
        self._archive_tasks: dict[str, asyncio.Task] = {}
        self._grace_tasks: dict[str, asyncio.Task] = {}
        self._active_procs: dict[str, set[asyncio.subprocess.Process]] = {}
        self._meeting_locks: dict[str, asyncio.Lock] = {}
        self._archive_sem = asyncio.Semaphore(1)
        self._fast_sem = asyncio.Semaphore(3)

    def _lock_for(self, meeting_id: str) -> asyncio.Lock:
        lock = self._meeting_locks.get(meeting_id)
        if lock is None:
            lock = asyncio.Lock()
            self._meeting_locks[meeting_id] = lock
        return lock

    def _register_proc(self, meeting_id: str, proc: asyncio.subprocess.Process) -> None:
        procs = self._active_procs.setdefault(meeting_id, set())
        procs.add(proc)

    def _prune_procs(self, meeting_id: str) -> None:
        procs = self._active_procs.get(meeting_id)
        if not procs:
            return
        alive = {p for p in procs if p.returncode is None}
        if alive:
            self._active_procs[meeting_id] = alive
        else:
            self._active_procs.pop(meeting_id, None)

    async def _terminate_procs(self, meeting_id: str) -> None:
        procs = list(self._active_procs.pop(meeting_id, set()))
        for proc in procs:
            if proc.returncode is None:
                try:
                    proc.terminate()
                except Exception:
                    pass
        for proc in procs:
            if proc.returncode is None:
                try:
                    await asyncio.wait_for(proc.wait(), timeout=2.0)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass

    def is_running(self, meeting_id: str) -> bool:
        ft = self._fast_tasks.get(meeting_id)
        at = self._archive_tasks.get(meeting_id)
        return (ft is not None and not ft.done()) or (at is not None and not at.done())

    def cancel_grace_timer(self, meeting_id: str) -> None:
        cur = asyncio.current_task()
        gt = self._grace_tasks.pop(meeting_id, None)
        if gt and not gt.done() and gt is not cur:
            gt.cancel()

    async def restore_rejoin_grace(self, meeting_dir: Path, orig_meta: MeetingMeta) -> None:
        """Re-arm waiting_rejoin countdown if an auto-continue /start attempt aborted before taking effect."""
        if orig_meta.stage != "waiting_rejoin":
            return
        cur = storage.get_meeting(meeting_dir.name)
        if not cur or cur.stage != "waiting_rejoin":
            return
        deadline_dt = _parse_deadline_dt(cur.rejoin_deadline)
        if deadline_dt is None:
            return
        remaining = (deadline_dt - datetime.now().astimezone()).total_seconds()
        if remaining <= 0.5:
            await self.finalize_meeting_now(meeting_dir)
        else:
            await self.schedule_rejoin_grace(
                meeting_dir,
                grace_seconds=remaining,
                deadline_iso=cur.rejoin_deadline,
            )

    async def cancel_meeting(self, meeting_id: str) -> None:
        """Cancel waiting_rejoin timer, all in-flight fast & archive tasks, and kill active ffmpeg subprocesses."""
        cur = asyncio.current_task()
        tasks: list[asyncio.Task] = []
        for store in (self._grace_tasks, self._fast_tasks, self._archive_tasks):
            t = store.pop(meeting_id, None)
            if t and not t.done() and t is not cur:
                t.cancel()
                tasks.append(t)
        await self._terminate_procs(meeting_id)
        for t in tasks:
            try:
                await t
            except (asyncio.CancelledError, Exception):
                pass

    async def shutdown(self) -> None:
        all_ids = (
            set(self._grace_tasks.keys())
            | set(self._fast_tasks.keys())
            | set(self._archive_tasks.keys())
            | set(self._active_procs.keys())
        )
        for mid in list(all_ids):
            await self.cancel_meeting(mid)

    def _emit_progress(self, meta: MeetingMeta) -> None:
        event_bus.publish(
            "meeting.progress",
            {
                "id": meta.id,
                "stage": meta.stage,
                "progress": meta.progress,
                "stage_message": meta.stage_message,
                "video_ready": meta.video_ready,
                "archive_status": meta.archive_status,
                "part_count": meta.part_count,
                "rejoin_deadline": meta.rejoin_deadline,
                "compression": meta.compression.model_dump() if meta.compression else None,
                "error": meta.error,
            },
        )

    def _update_stage(
        self,
        meeting_id: str,
        stage: str,
        progress: int,
        message: str,
        error: Optional[str] = None,
        **extra_fields: Any,
    ) -> Optional[MeetingMeta]:
        meta = storage.update_meeting_fields(
            meeting_id,
            stage=stage,
            progress=progress,
            stage_message=message,
            error=error,
            **extra_fields,
        )
        if meta:
            self._emit_progress(meta)
        return meta

    def _maybe_cleanup_raw(self, meeting_dir: Path, cfg: AppConfig) -> None:
        """Clean raw_video.mp4 & legacy WAVs only when BOTH fast lane & archive lane are finished."""
        mid = meeting_dir.name
        cur = asyncio.current_task()
        ft = self._fast_tasks.get(mid)
        at = self._archive_tasks.get(mid)
        fast_done = ft is None or ft.done() or ft is cur
        arch_done = at is None or at.done() or at is cur
        meta = storage.get_meeting(mid)
        if not meta:
            return
        if fast_done and arch_done and meta.stage == "completed" and meta.archive_status in ("done", "idle"):
            cleanup_raw_artifacts(meeting_dir, delete_raw=cfg.delete_raw_after_compress)
            new_disk = compute_meeting_disk_bytes(meeting_dir)
            updated = storage.update_meeting_fields(mid, disk_bytes=new_disk)
            if updated:
                event_bus.publish("meeting.upsert", updated.model_dump())

    def schedule_full_pipeline(
        self,
        meeting_dir: Path,
        imported_source: Optional[Path] = None,
        skip_compress: bool = False,
        skip_transcribe: bool = False,
        archive_only: bool = False,
        skip_remux: bool = False,
        stitch_parts: bool = False,
    ) -> asyncio.Task:
        meeting_id = meeting_dir.name
        if archive_only:
            old_a = self._archive_tasks.get(meeting_id)
            if old_a and not old_a.done():
                old_a.cancel()
            task = asyncio.create_task(
                self._run_archive_lane(meeting_dir, load_config(), raw_bytes_baseline=0)
            )
            self._archive_tasks[meeting_id] = task
            return task

        self.cancel_grace_timer(meeting_id)
        old_f = self._fast_tasks.get(meeting_id)
        if old_f and not old_f.done():
            old_f.cancel()

        task = asyncio.create_task(
            self._run_dag_pipeline(
                meeting_dir=meeting_dir,
                imported_source=imported_source,
                skip_compress=skip_compress,
                skip_transcribe=skip_transcribe,
                skip_remux=skip_remux,
                stitch_parts=stitch_parts,
            )
        )
        self._fast_tasks[meeting_id] = task
        return task

    async def schedule_rejoin_grace(
        self,
        meeting_dir: Path,
        cfg: Optional[AppConfig] = None,
        grace_seconds: Optional[float] = None,
        deadline_iso: Optional[str] = None,
    ) -> MeetingMeta:
        """
        Enter 'waiting_rejoin' grace buffer after a Tencent Meeting stop:
        - Single part: run <0.5s fast remux immediately so the clip is playable while waiting.
        - Multi-part: confirm latest part_0N files are safely flushed on disk.
        - Set stage='waiting_rejoin' + ISO-8601 rejoin_deadline, emit SSE, and arm cancellable timer
          that automatically invokes finalize_meeting_now(meeting_dir) on expiry.
        """
        meeting_id = meeting_dir.name
        c = cfg or load_config()
        self.cancel_grace_timer(meeting_id)

        meta = storage.get_meeting(meeting_id)
        if not meta:
            raise RuntimeError("会议元数据不存在")

        part_dirs = list_valid_part_dirs(meeting_dir)
        part_count = max(1, int(meta.part_count or 1), len(part_dirs))
        updates: dict[str, Any] = {"part_count": part_count}

        if len(part_dirs) <= 1 and part_count == 1:
            rec_mp4 = meeting_dir / "recording.mp4"
            raw_vid = meeting_dir / "raw_video.mp4"
            if raw_vid.exists() and not rec_mp4.exists():
                try:
                    capture_meta = load_capture_meta(meeting_dir)
                    remux_stats = await fast_remux_playable_mp4(
                        meeting_dir=meeting_dir,
                        capture_meta=capture_meta,
                        on_proc=lambda p: self._register_proc(meeting_id, p),
                    )
                    has_vid = rec_mp4.exists()
                    tracks = find_track_files(meeting_dir)
                    has_aud = bool(has_vid or tracks["mixed"] or tracks["remote"] or tracks["mic"])
                    updates.update(
                        {
                            "compression": remux_stats,
                            "has_video": has_vid,
                            "video_ready": has_vid,
                            "has_audio": has_aud,
                        }
                    )
                    if remux_stats.duration_seconds > 0:
                        updates["duration_seconds"] = remux_stats.duration_seconds
                except Exception as exc:
                    logger.warning("waiting_rejoin fast remux failed for %s: %s", meeting_id, exc)
            else:
                tracks = find_track_files(meeting_dir)
                has_vid = rec_mp4.exists()
                updates["has_video"] = has_vid or raw_vid.exists()
                updates["video_ready"] = has_vid
                updates["has_audio"] = bool(
                    has_vid or tracks["mixed"] or tracks["remote"] or tracks["mic"]
                )
        else:
            # Multi-part: verify all part_01..part_0N are safely on disk
            any_vid = any(
                (p / "raw_video.mp4").exists() or (p / "recording.mp4").exists()
                for p in part_dirs
            )
            any_aud = any(
                any(v is not None for v in find_track_files(p).values())
                for p in part_dirs
            )
            updates["has_video"] = any_vid or (meeting_dir / "recording.mp4").exists()
            updates["has_audio"] = any_aud or any_vid

        wait_sec = max(
            1.0,
            float(grace_seconds if grace_seconds is not None else c.rejoin_grace_seconds),
        )
        deadline_str = (
            deadline_iso
            or (datetime.now().astimezone() + timedelta(seconds=wait_sec)).isoformat(
                timespec="seconds"
            )
        )
        updates.update(
            {
                "stage": "waiting_rejoin",
                "rejoin_deadline": deadline_str,
                "stage_message": f"已录制 {part_count} 段，等待 40 分钟重连续接（到期自动生成纪要）",
                "progress": 5,
                "error": None,
            }
        )
        meta = storage.update_meeting_fields(meeting_id, **updates) or meta
        event_bus.publish("meeting.upsert", meta.model_dump())
        self._emit_progress(meta)

        self._grace_tasks[meeting_id] = asyncio.create_task(
            self._rejoin_grace_waiter(meeting_dir, wait_sec, deadline_str)
        )
        logger.info(
            "rejoin_grace scheduled: meeting=%s parts=%d wait=%.1fs deadline=%s",
            meeting_id,
            part_count,
            wait_sec,
            deadline_str,
        )
        return meta

    async def _rejoin_grace_waiter(
        self,
        meeting_dir: Path,
        wait_sec: float,
        expected_deadline: str,
    ) -> None:
        meeting_id = meeting_dir.name
        try:
            await asyncio.sleep(max(0.0, wait_sec))
            cur = storage.get_meeting(meeting_id)
            if not cur or cur.stage != "waiting_rejoin":
                return
            if cur.rejoin_deadline and cur.rejoin_deadline != expected_deadline:
                return
            logger.info("rejoin_grace expired -> auto-finalizing meeting=%s", meeting_id)
            await self.finalize_meeting_now(meeting_dir)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("rejoin_grace_waiter failed: meeting=%s", meeting_id)
        finally:
            if self._grace_tasks.get(meeting_id) is asyncio.current_task():
                self._grace_tasks.pop(meeting_id, None)

    async def finalize_meeting_now(
        self,
        meeting_dir: Path,
        skip_transcribe: bool = False,
    ) -> MeetingMeta:
        """
        Immediately cancel any waiting_rejoin countdown and start post-processing:
        - If multiple parts exist in parts/part_01..0N, stitches video & dual audio tracks,
          auto-inserts splice bookmarks, and runs the full DAG dual-lane pipeline.
        - If single part (already fast-remuxed during grace), launches DAG pipeline without repeating remux.
        """
        meeting_id = meeting_dir.name
        self.cancel_grace_timer(meeting_id)

        meta = storage.get_meeting(meeting_id)
        if not meta:
            raise RuntimeError("会议元数据不存在")
        if meta.stage == "recording":
            raise RuntimeError("会议正在录制中，请先停止录制")

        part_dirs = list_valid_part_dirs(meeting_dir)
        parts_sig = _compute_parts_sig(part_dirs) if len(part_dirs) > 1 else []
        needs_stitch = len(part_dirs) > 1 and (meta.extra or {}).get("stitched_parts_sig") != parts_sig
        skip_remux = (not needs_stitch) and bool(
            meta.video_ready and (meeting_dir / "recording.mp4").exists()
        )

        msg = (
            f"正在无缝拼接 {len(part_dirs)} 段录屏与语音，随后启动转写流水线..."
            if needs_stitch
            else "正在启动语音转写与结构化纪要流水线..."
        )
        meta = (
            storage.update_meeting_fields(
                meeting_id,
                stage="queued",
                rejoin_deadline=None,
                stage_message=msg,
                progress=5,
                error=None,
                part_count=max(1, int(meta.part_count or 1), len(part_dirs)),
            )
            or meta
        )
        event_bus.publish("meeting.upsert", meta.model_dump())
        self._emit_progress(meta)

        self.schedule_full_pipeline(
            meeting_dir=meeting_dir,
            skip_compress=False,
            skip_transcribe=skip_transcribe,
            skip_remux=skip_remux,
            stitch_parts=needs_stitch,
        )
        return meta

    def schedule_merge_meetings(
        self,
        target_dir: Path,
        sources: list[MeetingMeta],
        source_dirs: list[Path],
        retranscribe: bool = True,
        delete_sources: bool = True,
    ) -> asyncio.Task:
        target_id = target_dir.name
        old_f = self._fast_tasks.get(target_id)
        if old_f and not old_f.done():
            old_f.cancel()
        task = asyncio.create_task(
            self._run_merge_meetings(
                target_dir=target_dir,
                sources=sources,
                source_dirs=source_dirs,
                retranscribe=retranscribe,
                delete_sources=delete_sources,
            )
        )
        self._fast_tasks[target_id] = task
        return task

    async def _run_merge_meetings(
        self,
        target_dir: Path,
        sources: list[MeetingMeta],
        source_dirs: list[Path],
        retranscribe: bool = True,
        delete_sources: bool = True,
    ) -> None:
        target_id = target_dir.name
        cfg = load_config()
        async with self._lock_for(target_id):
            t_merge = time.monotonic()
            logger.info(
                "merge_meetings start: target=%s sources=%s retranscribe=%s delete_sources=%s",
                target_id,
                [s.id for s in sources],
                retranscribe,
                delete_sources,
            )
            try:
                # 1. Cancel any waiting_rejoin timers on source meetings and build ordered part list
                all_part_dirs: list[Path] = []
                source_part_counts: list[int] = []
                for src_meta, src_dir in zip(sources, source_dirs):
                    self.cancel_grace_timer(src_meta.id)
                    if _dir_has_media(src_dir):
                        all_part_dirs.append(src_dir)
                        source_part_counts.append(1)
                    else:
                        sub_parts = list_valid_part_dirs(src_dir)
                        if sub_parts:
                            all_part_dirs.extend(sub_parts)
                            source_part_counts.append(len(sub_parts))
                        else:
                            source_part_counts.append(0)

                if not all_part_dirs:
                    raise RuntimeError("所选源会议缺少可合并的音视频媒体文件")

                self._update_stage(
                    target_id,
                    "compressing",
                    8,
                    f"正在无缝拼接 {len(sources)} 场会议的录屏与双轨语音...",
                )
                stitch_info = await stitch_meeting_parts(
                    meeting_dir=target_dir,
                    part_dirs=all_part_dirs,
                    max_width=cfg.capture_max_width,
                    max_height=cfg.capture_max_height,
                    proc_registry=lambda p: self._register_proc(target_id, p),
                )

                # 2. Compute exact start offset (ms) for each source meeting in the merged timeline
                part_durs_ms = stitch_info.get("part_durations_ms") or []
                src_offsets_ms: list[int] = []
                p_cursor = 0
                ms_cursor = 0
                for count in source_part_counts:
                    src_offsets_ms.append(ms_cursor)
                    for _ in range(count):
                        if p_cursor < len(part_durs_ms):
                            ms_cursor += int(part_durs_ms[p_cursor])
                            p_cursor += 1

                # 3. Insert splice bookmarks + migrate & shift existing bookmarks from every source
                for idx, (src_meta, offset_ms) in enumerate(zip(sources, src_offsets_ms)):
                    if idx > 0:
                        storage.add_bookmark(
                            target_id,
                            offset_ms,
                            kind="highlight",
                            note=f"第 {idx + 1} 段合并 · 原《{src_meta.title}》",
                        )
                    for bm in storage.get_bookmarks(src_meta.id):
                        storage.add_bookmark(
                            target_id,
                            bm.timestamp_ms + offset_ms,
                            kind=bm.kind,
                            note=bm.note,
                            created_at=bm.created_at,
                        )
                all_bms = storage.get_bookmarks(target_id)
                event_bus.publish(
                    "bookmark.changed",
                    {"id": target_id, "bookmarks": [b.model_dump() for b in all_bms]},
                )

                cur_meta = storage.get_meeting(target_id)
                if not cur_meta:
                    raise RuntimeError("目标合并会议元数据丢失")
                new_extra = dict(cur_meta.extra or {})
                new_extra["splice_offsets_ms"] = stitch_info.get("splice_offsets_ms") or []
                new_extra["part_durations_ms"] = part_durs_ms
                new_extra["source_offsets_ms"] = src_offsets_ms
                cur_meta = (
                    storage.update_meeting_fields(
                        target_id,
                        duration_seconds=float(stitch_info.get("duration_seconds") or cur_meta.duration_seconds),
                        part_count=max(len(sources), len(all_part_dirs)),
                        extra=new_extra,
                    )
                    or cur_meta
                )
                event_bus.publish("meeting.upsert", cur_meta.model_dump())

                if retranscribe:
                    # Full DAG dual-lane: fast remux -> parallel AV1 archive + unified ASR + unified LLM summary
                    await self._execute_dag_body(
                        meeting_dir=target_dir,
                        cfg=cfg,
                        imported_source=None,
                        skip_compress=False,
                        skip_transcribe=False,
                        skip_remux=False,
                        stitch_parts=False,
                    )
                else:
                    # Zero-ASR-cost fast merge: shift & merge existing transcripts + deduplicate speakers + remux + LLM summary
                    merged_segments = _merge_transcript_segments_and_speakers(
                        list(zip(sources, source_dirs, src_offsets_ms))
                    )
                    cur_meta = storage.get_meeting(target_id) or cur_meta
                    if merged_segments:
                        cur_meta = save_transcript_files(target_dir, cur_meta, merged_segments)
                        event_bus.publish("meeting.upsert", cur_meta.model_dump())

                    # Fast remux playable mp4 + launch background AV1 archive lane
                    self._update_stage(target_id, "compressing", 20, "正在快速封装合并后的可播放录屏...")
                    remux_stats = await fast_remux_playable_mp4(
                        meeting_dir=target_dir,
                        capture_meta={},
                        on_proc=lambda p: self._register_proc(target_id, p),
                    )
                    has_vid = (target_dir / "recording.mp4").exists()
                    tracks = find_track_files(target_dir)
                    has_aud = bool(has_vid or tracks["mixed"] or tracks["remote"] or tracks["mic"])
                    upd: dict[str, Any] = {
                        "compression": remux_stats,
                        "has_video": has_vid,
                        "video_ready": has_vid,
                        "has_audio": has_aud,
                    }
                    if remux_stats.duration_seconds > 0:
                        upd["duration_seconds"] = remux_stats.duration_seconds
                    cur_meta = storage.update_meeting_fields(target_id, **upd) or cur_meta
                    event_bus.publish("meeting.upsert", cur_meta.model_dump())
                    self._emit_progress(cur_meta)

                    if has_vid:
                        old_a = self._archive_tasks.get(target_id)
                        if old_a and not old_a.done():
                            old_a.cancel()
                        self._archive_tasks[target_id] = asyncio.create_task(
                            self._run_archive_lane(
                                target_dir,
                                cfg,
                                raw_bytes_baseline=remux_stats.raw_bytes or 0,
                            )
                        )

                    if merged_segments:
                        await self._pre_extract_primary_clips(target_dir, cur_meta)
                        async with self._fast_sem:
                            cur_meta = storage.get_meeting(target_id) or cur_meta
                            await self._generate_and_persist_summary(
                                meeting_dir=target_dir,
                                meta=cur_meta,
                                segments=merged_segments,
                                cfg=cfg,
                            )
                    else:
                        cur_meta = (
                            self._update_stage(
                                target_id,
                                "completed",
                                100,
                                "音视频合并完成（原会议暂无逐字稿，可点击「重新转写」生成纪要）",
                                error=None,
                            )
                            or cur_meta
                        )
                        event_bus.publish("meeting.upsert", cur_meta.model_dump())

                    self._maybe_cleanup_raw(target_dir, cfg)

                # 4. Only after merged meeting persisted & succeeded, optionally clean up source fragments
                final_meta = storage.get_meeting(target_id)
                if delete_sources and final_meta and final_meta.stage == "completed":
                    for src_meta, src_dir in zip(sources, source_dirs):
                        if src_meta.id == target_id:
                            continue
                        try:
                            await self.cancel_meeting(src_meta.id)
                            storage.delete_meeting(src_meta.id)
                            shutil.rmtree(src_dir, ignore_errors=True)
                            event_bus.publish("meeting.deleted", {"id": src_meta.id})
                        except Exception as exc:
                            logger.warning("failed deleting merged source %s: %s", src_meta.id, exc)
                if final_meta:
                    event_bus.publish("meeting.upsert", final_meta.model_dump())
                logger.info(
                    "merge_meetings done: target=%s elapsed=%.2fs",
                    target_id,
                    time.monotonic() - t_merge,
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.exception("merge_meetings failed: target=%s", target_id)
                cur = storage.get_meeting(target_id)
                prog = cur.progress if cur else 0
                self._update_stage(target_id, "failed", prog, f"合并会议失败：{exc}", error=str(exc))
            finally:
                self._prune_procs(target_id)

    def schedule_regenerate_summary(
        self,
        meeting_dir: Path,
        template: Optional[str] = None,
        custom_prompt: Optional[str] = None,
        model_override: Optional[str] = None,
    ) -> asyncio.Task:
        meeting_id = meeting_dir.name
        old_f = self._fast_tasks.get(meeting_id)
        if old_f and not old_f.done():
            old_f.cancel()
        task = asyncio.create_task(
            self._run_summary_only(
                meeting_dir=meeting_dir,
                template=template,
                custom_prompt=custom_prompt,
                model_override=model_override,
            )
        )
        self._fast_tasks[meeting_id] = task
        return task

    async def _pre_extract_primary_clips(self, meeting_dir: Path, meta: MeetingMeta) -> None:
        """Best-effort pre-extract primary audition clip (index=0) while original tracks exist."""
        tracks = find_track_files(meeting_dir)
        clips_dir = meeting_dir / ".clips"
        clips_dir.mkdir(exist_ok=True)
        for spk in meta.speaker_stats:
            if not spk.sample_clips and spk.sample_end_ms <= spk.sample_begin_ms:
                continue
            clip_info = spk.sample_clips[0] if spk.sample_clips else None
            b_ms = clip_info.begin_ms if clip_info else spk.sample_begin_ms
            e_ms = clip_info.end_ms if clip_info else spk.sample_end_ms
            out_wav = clips_dir / f"{spk.speaker_id}_0.wav"
            if out_wav.exists():
                continue
            if spk.source == "mic" and tracks["mic"]:
                src = tracks["mic"]
            elif spk.source == "remote" and tracks["remote"]:
                src = tracks["remote"]
            else:
                src = (
                    (meeting_dir / "recording.mp4")
                    if (meeting_dir / "recording.mp4").exists()
                    else (tracks["mixed"] or tracks["remote"] or tracks["mic"])
                )
            if not src or not src.exists():
                continue
            try:
                await extract_speaker_clip(
                    src,
                    b_ms,
                    e_ms,
                    out_wav,
                    on_proc=lambda p: self._register_proc(meta.id, p),
                )
            except Exception:
                pass

    async def _run_archive_lane(
        self,
        meeting_dir: Path,
        cfg: AppConfig,
        raw_bytes_baseline: int = 0,
    ) -> None:
        meeting_id = meeting_dir.name
        if not (meeting_dir / "recording.mp4").exists():
            storage.update_meeting_fields(meeting_id, archive_status="idle")
            return
        try:
            meta = storage.update_meeting_fields(meeting_id, archive_status="archiving")
            if meta:
                self._emit_progress(meta)
            storage.upsert_pipeline_job(meeting_id, "video_archive", "running", increment_attempts=True)

            async with self._archive_sem:
                stats = await archive_video_background(
                    meeting_dir=meeting_dir,
                    preset=cfg.compression_preset,
                    max_width=cfg.capture_max_width,
                    max_height=cfg.capture_max_height,
                    raw_bytes_baseline=raw_bytes_baseline,
                    on_proc=lambda p: self._register_proc(meeting_id, p),
                )

            storage.upsert_pipeline_job(meeting_id, "video_archive", "succeeded")
            meta = storage.update_meeting_fields(
                meeting_id,
                archive_status="done",
                compression=stats,
                has_video=True,
                video_ready=True,
            )
            if meta:
                # Emit both upsert & progress with updated archive_status="done" and compression.final_bytes
                event_bus.publish("meeting.upsert", meta.model_dump())
                self._emit_progress(meta)
            logger.info(
                "archive_lane succeeded: meeting=%s preset=%s final_bytes=%d saved=%.1f%% encode=%.2fs",
                meeting_id,
                stats.preset,
                stats.final_bytes,
                stats.saved_percent,
                stats.encode_seconds,
            )
            self._maybe_cleanup_raw(meeting_dir, cfg)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.exception("archive_lane failed: meeting=%s", meeting_id)
            storage.upsert_pipeline_job(meeting_id, "video_archive", "failed", error=str(exc))
            meta = storage.update_meeting_fields(meeting_id, archive_status="failed")
            if meta:
                self._emit_progress(meta)
        finally:
            self._prune_procs(meeting_id)

    async def _run_dag_pipeline(
        self,
        meeting_dir: Path,
        imported_source: Optional[Path] = None,
        skip_compress: bool = False,
        skip_transcribe: bool = False,
        skip_remux: bool = False,
        stitch_parts: bool = False,
    ) -> None:
        meeting_id = meeting_dir.name
        cfg: AppConfig = load_config()
        if not storage.get_meeting(meeting_id):
            return

        async with self._lock_for(meeting_id):
            await self._execute_dag_body(
                meeting_dir=meeting_dir,
                cfg=cfg,
                imported_source=imported_source,
                skip_compress=skip_compress,
                skip_transcribe=skip_transcribe,
                skip_remux=skip_remux,
                stitch_parts=stitch_parts,
            )

    async def _execute_dag_body(
        self,
        meeting_dir: Path,
        cfg: AppConfig,
        imported_source: Optional[Path] = None,
        skip_compress: bool = False,
        skip_transcribe: bool = False,
        skip_remux: bool = False,
        stitch_parts: bool = False,
    ) -> None:
        meeting_id = meeting_dir.name
        meta = storage.get_meeting(meeting_id)
        if not meta:
            return

        # Apply any per-meeting import parameter overrides (language_hints, speaker_count_hint, minutes_template)
        eff_cfg = cfg.model_copy(deep=True)
        import_opts = (meta.extra or {}).get("import_options")
        if isinstance(import_opts, dict):
            if isinstance(import_opts.get("language_hints"), list) and import_opts["language_hints"]:
                eff_cfg.asr_language_hints = [str(x) for x in import_opts["language_hints"] if str(x).strip()]
            if import_opts.get("speaker_count_hint") is not None:
                try:
                    sc = int(import_opts["speaker_count_hint"])
                    if 2 <= sc <= 100:
                        eff_cfg.asr_speaker_count_hint = sc
                except Exception:
                    pass
            tpl_opt = import_opts.get("minutes_template")
            if tpl_opt in ("standard", "tech_review", "weekly_sync", "custom"):
                eff_cfg.minutes_template = tpl_opt

        t_pipe = time.monotonic()
        asr_info = get_active_asr_summary(eff_cfg)
        logger.info(
            "dag_pipeline start: meeting=%s asr_provider=%s asr_model=%s skip_compress=%s skip_remux=%s stitch_parts=%s skip_transcribe=%s imported=%s",
            meeting_id,
            asr_info["provider"],
            asr_info["model"],
            skip_compress,
            skip_remux,
            stitch_parts,
            skip_transcribe,
            bool(imported_source),
        )
        try:
            # Step -1: Stitch multiple parts if needed (40-min rejoin continuation)
            part_dirs = list_valid_part_dirs(meeting_dir)
            parts_sig = _compute_parts_sig(part_dirs) if len(part_dirs) > 1 else []
            already_stitched = bool(parts_sig and (meta.extra or {}).get("stitched_parts_sig") == parts_sig)
            if (stitch_parts or (not skip_compress and len(part_dirs) > 1 and not already_stitched)) and len(part_dirs) > 1:
                self._update_stage(
                    meeting_id,
                    "compressing",
                    8,
                    f"正在无缝拼接 {len(part_dirs)} 段录屏与双轨音频...",
                )
                stitch_info = await stitch_meeting_parts(
                    meeting_dir=meeting_dir,
                    part_dirs=part_dirs,
                    max_width=cfg.capture_max_width,
                    max_height=cfg.capture_max_height,
                    proc_registry=lambda p: self._register_proc(meeting_id, p),
                )

                # Auto-insert splice bookmarks at every rejoin boundary (deduplicated on retry)
                existing_bms = storage.get_bookmarks(meeting_id)
                added_bm = False
                for idx, offset_ms in enumerate(stitch_info.get("splice_offsets_ms") or []):
                    note = f"第 {idx + 2} 段续接（40 分钟重连）"
                    dup = any(
                        bm.note == note and abs(bm.timestamp_ms - int(offset_ms)) <= 1000
                        for bm in existing_bms
                    )
                    if not dup:
                        storage.add_bookmark(meeting_id, int(offset_ms), kind="highlight", note=note)
                        added_bm = True
                if added_bm:
                    all_bms = storage.get_bookmarks(meeting_id)
                    event_bus.publish(
                        "bookmark.changed",
                        {"id": meeting_id, "bookmarks": [b.model_dump() for b in all_bms]},
                    )

                new_extra = dict(meta.extra or {})
                new_extra["splice_offsets_ms"] = stitch_info.get("splice_offsets_ms") or []
                new_extra["part_durations_ms"] = stitch_info.get("part_durations_ms") or []
                new_extra["stitched_parts_sig"] = parts_sig
                meta = (
                    storage.update_meeting_fields(
                        meeting_id,
                        duration_seconds=float(stitch_info.get("duration_seconds") or meta.duration_seconds),
                        part_count=max(int(meta.part_count or 1), len(part_dirs)),
                        video_ready=False,
                        rejoin_deadline=None,
                        extra=new_extra,
                    )
                    or meta
                )
                event_bus.publish("meeting.upsert", meta.model_dump())
                skip_remux = False

            capture_meta = load_capture_meta(meeting_dir)
            raw_bytes_baseline = meta.compression.raw_bytes or 0

            # Step 0: Fast zero-reencode playable remux (<0.5s!) — skipped if already done during grace wait
            if not skip_compress:
                rec_mp4 = meeting_dir / "recording.mp4"
                if skip_remux and rec_mp4.exists() and meta.video_ready:
                    has_vid = True
                    raw_bytes_baseline = meta.compression.raw_bytes or rec_mp4.stat().st_size
                else:
                    self._update_stage(meeting_id, "compressing", 10, "正在快速封装可播放录屏（<1秒）...")
                    remux_stats = await fast_remux_playable_mp4(
                        meeting_dir=meeting_dir,
                        imported_source=imported_source,
                        capture_meta=capture_meta,
                        on_proc=lambda p: self._register_proc(meeting_id, p),
                    )
                    raw_bytes_baseline = remux_stats.raw_bytes or raw_bytes_baseline
                    has_vid = rec_mp4.exists()
                    tracks = find_track_files(meeting_dir)
                    has_aud = bool(has_vid or tracks["mixed"] or tracks["remote"] or tracks["mic"])
                    upd: dict[str, Any] = {
                        "compression": remux_stats,
                        "has_video": has_vid,
                        "video_ready": has_vid,
                        "has_audio": has_aud,
                    }
                    if remux_stats.duration_seconds > 0:
                        upd["duration_seconds"] = remux_stats.duration_seconds
                    meta = storage.update_meeting_fields(meeting_id, **upd) or meta
                    event_bus.publish("meeting.upsert", meta.model_dump())
                    self._emit_progress(meta)

                # Immediately fan out Background AV1-SCM Archive Lane in parallel with ASR!
                if has_vid and meta.archive_status != "done":
                    old_a = self._archive_tasks.get(meeting_id)
                    if old_a and not old_a.done():
                        old_a.cancel()
                    self._archive_tasks[meeting_id] = asyncio.create_task(
                        self._run_archive_lane(meeting_dir, cfg, raw_bytes_baseline=raw_bytes_baseline)
                    )

            # Fast Lane Step 1: Switchable ASR (Aliyun DashScope or OpenAI-compatible; runs IN PARALLEL with AV1 archive!)
            async with self._fast_sem:
                if not skip_transcribe:
                    self._update_stage(
                        meeting_id,
                        "transcribing",
                        25,
                        f"录屏已可播；正在使用 {asr_info['provider_label']}（{asr_info['model']}）进行语音转写...",
                    )
                    segments, _, _ = await transcribe_meeting(
                        meeting_dir=meeting_dir,
                        cfg=eff_cfg,
                        on_progress=lambda pct, msg: self._update_stage(
                            meeting_id, "transcribing", 25 + int(pct * 0.45), msg
                        ),
                        on_proc=lambda p: self._register_proc(meeting_id, p),
                    )
                    meta = storage.get_meeting(meeting_id) or meta
                    meta = save_transcript_files(meeting_dir, meta, segments)
                    await self._pre_extract_primary_clips(meeting_dir, meta)
                    event_bus.publish("meeting.upsert", meta.model_dump())
                else:
                    segments = load_transcript_segments(meeting_dir)

                # Fast Lane Step 2: Streaming SiliconFlow LLM Structured Minutes
                meta = storage.get_meeting(meeting_id) or meta
                await self._generate_and_persist_summary(
                    meeting_dir=meeting_dir,
                    meta=meta,
                    segments=segments,
                    cfg=eff_cfg,
                )

            self._maybe_cleanup_raw(meeting_dir, cfg)
            logger.info(
                "dag_pipeline done: meeting=%s elapsed=%.2fs",
                meeting_id,
                time.monotonic() - t_pipe,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.exception("dag_pipeline failed: meeting=%s", meeting_id)
            cur = storage.get_meeting(meeting_id)
            prog = cur.progress if cur else 0
            self._update_stage(meeting_id, "failed", prog, f"处理中断：{exc}", error=str(exc))
        finally:
            self._prune_procs(meeting_id)

    async def _run_summary_only(
        self,
        meeting_dir: Path,
        template: Optional[str] = None,
        custom_prompt: Optional[str] = None,
        model_override: Optional[str] = None,
    ) -> dict[str, Any]:
        meeting_id = meeting_dir.name
        cfg = load_config()
        async with self._lock_for(meeting_id):
            meta = storage.get_meeting(meeting_id)
            if not meta:
                raise RuntimeError("会议元数据不存在")
            segments = load_transcript_segments(meeting_dir)
            if not segments:
                raise RuntimeError("当前没有逐字稿，无法生成纪要")
            try:
                return await self._generate_and_persist_summary(
                    meeting_dir=meeting_dir,
                    meta=meta,
                    segments=segments,
                    cfg=cfg,
                    template=template,
                    custom_prompt=custom_prompt,
                    model_override=model_override,
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.exception("summary_only failed: meeting=%s", meeting_id)
                self._update_stage(meeting_id, "failed", meta.progress, f"生成纪要失败：{exc}", error=str(exc))
                raise

    async def _generate_and_persist_summary(
        self,
        meeting_dir: Path,
        meta: MeetingMeta,
        segments: list,
        cfg: AppConfig,
        template: Optional[str] = None,
        custom_prompt: Optional[str] = None,
        model_override: Optional[str] = None,
    ) -> dict[str, Any]:
        meeting_id = meta.id
        model_name = (model_override or cfg.llm_model).strip()
        self._update_stage(meeting_id, "summarizing", 75, f"正在流式调用 {model_name} 生成结构化会议纪要...")

        bookmarks = storage.get_bookmarks(meeting_id)
        result = await generate_meeting_minutes(
            title=meta.title,
            created_at=meta.created_at,
            duration_seconds=meta.duration_seconds,
            segments=segments,
            cfg=cfg,
            speakers_map=meta.speakers,
            bookmarks=bookmarks,
            template=template,
            custom_prompt=custom_prompt,
            model_override=model_override,
            on_progress=lambda pct, msg: self._update_stage(
                meeting_id, "summarizing", 75 + int(pct * 0.22), msg
            ),
            on_delta=lambda chunk: event_bus.publish(
                "summary.delta", {"id": meeting_id, "chunk": chunk}
            ),
        )

        # Re-read latest title from DB so we never clobber a manual title edit!
        latest_meta = storage.get_meeting(meeting_id) or meta
        use_auto_title: Optional[str] = None
        if result.auto_title and _DEFAULT_TITLE_RE.match(latest_meta.title.strip()):
            use_auto_title = result.auto_title

        atomic_write_text(meeting_dir / "summary.md", result.summary_md)
        updated_meta = (
            storage.save_summary_bundle(
                meeting_id=meeting_id,
                summary_template=result.summary_template,
                summary_md=result.summary_md,
                action_items=result.action_items,
                speaker_hints=result.speaker_hints,
                tags=result.tags,
                auto_title=use_auto_title,
                clear_transcript_edited=True,
            )
            or latest_meta
        )
        # Re-read persisted action items so inherited done=True flags are reflected in events & responses
        persisted_actions = storage.get_action_items(meeting_id)

        # Keep disk transcript.md title synced when LLM auto_title updates the meeting title
        if use_auto_title and updated_meta.title != latest_meta.title and segments:
            try:
                atomic_write_text(
                    meeting_dir / "transcript.md",
                    render_transcript_markdown(updated_meta, segments),
                )
            except Exception as exc:
                logger.warning("failed to refresh transcript.md title for %s: %s", meeting_id, exc)

        # Optional auto-export to configured Obsidian/Markdown directory
        if cfg.auto_export_markdown and cfg.export_dir.strip():
            try:
                exported = export_combined_markdown(meeting_dir, updated_meta, cfg.export_dir)
                updated_meta = storage.update_meeting_fields(meeting_id, exported_path=str(exported)) or updated_meta
            except Exception:
                pass

        updated_meta = (
            self._update_stage(
                meeting_id,
                "completed",
                100,
                "转写与结构化纪要已完成"
                + ("（后台正在静默归档极小 AV1 视频）" if updated_meta.archive_status == "archiving" else ""),
                error=None,
            )
            or updated_meta
        )

        action_dicts = [a.model_dump() for a in persisted_actions]
        hint_dicts = [h.model_dump() for h in result.speaker_hints]
        event_bus.publish("meeting.upsert", updated_meta.model_dump())
        event_bus.publish(
            "summary.done",
            {
                "id": meeting_id,
                "meeting": updated_meta.model_dump(),
                "summary_md": result.summary_md,
                "action_items": action_dicts,
                "speaker_hints": hint_dicts,
            },
        )
        return {
            "meeting": updated_meta,
            "summary_md": result.summary_md,
            "action_items": persisted_actions,
            "speaker_hints": result.speaker_hints,
        }

    async def recover_interrupted_meetings(self, live_recording_id: Optional[str] = None) -> int:
        """
        Startup crash recovery:
        1. Resume or auto-finalize 'waiting_rejoin' meetings according to rejoin_deadline.
        2. Salvage interrupted 'recording' directories containing valid segmented media (root or parts/).
        3. Resume interrupted 'queued'/'compressing'/'transcribing'/'summarizing'/'archiving' meetings
           (reusing persisted DashScope task_id to avoid re-billing!).
        """
        incomplete = storage.list_incomplete_meetings()
        recovered = 0
        now_tz = datetime.now().astimezone()
        for meta in incomplete:
            if live_recording_id and meta.id == live_recording_id:
                continue
            meeting_dir = resolve_meeting_dir(meta.id)
            if not meeting_dir:
                storage.update_meeting_fields(meta.id, stage="failed", error="会议目录不存在")
                continue

            # Clean stale tmp files left by abrupt crash
            for tmp in meeting_dir.glob("*.tmp*"):
                try:
                    tmp.unlink()
                except Exception:
                    pass

            if meta.stage == "waiting_rejoin":
                deadline_dt = _parse_deadline_dt(meta.rejoin_deadline)
                remaining_sec = (
                    (deadline_dt - now_tz).total_seconds() if deadline_dt is not None else -1.0
                )
                if remaining_sec <= 0.5:
                    logger.info(
                        "recover waiting_rejoin expired -> finalize_meeting_now: meeting=%s",
                        meta.id,
                    )
                    await self.finalize_meeting_now(meeting_dir)
                else:
                    logger.info(
                        "recover waiting_rejoin active -> resume countdown %.1fs: meeting=%s",
                        remaining_sec,
                        meta.id,
                    )
                    await self.schedule_rejoin_grace(
                        meeting_dir,
                        grace_seconds=remaining_sec,
                        deadline_iso=meta.rejoin_deadline,
                    )
                recovered += 1
                continue

            if meta.stage == "recording":
                # Salvage multi-part recordings (discard any empty trailing part_XX)
                parts_root = meeting_dir / "parts"
                if parts_root.is_dir():
                    for pdir in list(parts_root.iterdir()):
                        if pdir.is_dir() and _PART_DIR_RE.fullmatch(pdir.name):
                            if not _dir_has_media(pdir, min_bytes=1024):
                                shutil.rmtree(pdir, ignore_errors=True)
                valid_parts = list_valid_part_dirs(meeting_dir, min_bytes=1024)
                if len(valid_parts) > 1:
                    storage.update_meeting_fields(
                        meta.id,
                        stage="queued",
                        rejoin_deadline=None,
                        part_count=len(valid_parts),
                        stage_message="检测到上次异常中断的多段录制，已自动恢复并启动拼接与后处理...",
                        progress=5,
                        error=None,
                    )
                    await self.finalize_meeting_now(meeting_dir)
                    recovered += 1
                    continue
                if len(valid_parts) == 1 and not _dir_has_media(meeting_dir, min_bytes=1024):
                    # Move salvaged single part files back to root so single-part DAG handles cleanly
                    for fp in valid_parts[0].iterdir():
                        if fp.is_file():
                            try:
                                shutil.move(str(fp), str(meeting_dir / fp.name))
                            except Exception:
                                pass
                    shutil.rmtree(parts_root, ignore_errors=True)

                tracks = find_track_files(meeting_dir)
                raw_vid = meeting_dir / "raw_video.mp4"
                rec_mp4 = meeting_dir / "recording.mp4"
                has_media = any(
                    p is not None and p.exists() and p.stat().st_size > 1024
                    for p in (raw_vid, rec_mp4, tracks["remote"], tracks["mic"], tracks["mixed"])
                )
                if has_media:
                    storage.update_meeting_fields(
                        meta.id,
                        stage="queued",
                        rejoin_deadline=None,
                        stage_message="检测到上次异常中断的录制，已自动恢复并启动后处理...",
                        progress=5,
                        error=None,
                    )
                    self.schedule_full_pipeline(meeting_dir, skip_compress=rec_mp4.exists() and not raw_vid.exists())
                    recovered += 1
                else:
                    storage.update_meeting_fields(
                        meta.id,
                        stage="failed",
                        rejoin_deadline=None,
                        stage_message="录制异常中断，未检测到有效音视频数据",
                        error="录制异常中断",
                    )
                continue

            if meta.stage in ("queued", "compressing", "transcribing", "summarizing"):
                rec_mp4 = meeting_dir / "recording.mp4"
                imported_candidates = list(meeting_dir.glob("imported_source.*"))
                imported_src = imported_candidates[0] if imported_candidates else None
                valid_parts = list_valid_part_dirs(meeting_dir)
                parts_sig = _compute_parts_sig(valid_parts) if len(valid_parts) > 1 else []
                needs_stitch = len(valid_parts) > 1 and (meta.extra or {}).get("stitched_parts_sig") != parts_sig
                skip_compress = (not needs_stitch) and bool(meta.video_ready and rec_mp4.exists())
                skip_transcribe = (not needs_stitch) and bool(
                    meta.has_transcript and len(storage.get_segments(meta.id)) > 0
                )
                self.schedule_full_pipeline(
                    meeting_dir,
                    imported_source=imported_src,
                    skip_compress=skip_compress,
                    skip_transcribe=skip_transcribe,
                    stitch_parts=needs_stitch,
                )
                recovered += 1
            elif meta.stage == "completed" and meta.archive_status == "archiving":
                self.schedule_full_pipeline(meeting_dir, archive_only=True)
                recovered += 1
        return recovered
