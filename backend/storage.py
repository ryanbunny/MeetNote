from __future__ import annotations

import json
import re
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any, Iterator, Optional

from backend.config import DB_PATH, MEETINGS_DIR, atomic_replace_file, ensure_dirs
from backend.models import (
    ActionItem,
    Bookmark,
    CompressionStats,
    MeetingMeta,
    SampleClip,
    SpeakerHint,
    SpeakerInfo,
    TranscriptSegment,
)

MEETING_ID_RE = re.compile(r"^[A-Za-z0-9_-]{4,64}$")
_CJK_RUN_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]+")
_ASCII_WORD_RE = re.compile(r"[A-Za-z0-9_.-]+")
_NORM_ACTION_RE = re.compile(r"[\s，。！？、；：“”‘’\"'.,!?;:\-\(\)（）【】\[\]~～…·/]+")
_VIDEO_EXTS = {".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v"}
_AUDIO_EXTS = {".m4a", ".wav", ".mp3", ".aac", ".ogg", ".opus", ".flac"}
_BOOKMARK_KIND_ZH = {"highlight": "重点", "todo": "待办", "question": "疑问"}
_UNSET: Any = object()


def compute_meeting_disk_breakdown(meeting_dir: Path) -> dict[str, int]:
    """Compute real-time disk usage breakdown (video/audio/other/total bytes) for a meeting folder."""
    video_bytes = 0
    audio_bytes = 0
    other_bytes = 0
    if not meeting_dir or not meeting_dir.is_dir():
        return {"video_bytes": 0, "audio_bytes": 0, "other_bytes": 0, "total_bytes": 0}
    try:
        for p in meeting_dir.rglob("*"):
            try:
                if p.is_symlink() or not p.is_file():
                    continue
                sz = p.stat().st_size
            except OSError:
                continue
            ext = p.suffix.lower()
            if ext in _VIDEO_EXTS:
                video_bytes += sz
            elif ext in _AUDIO_EXTS:
                audio_bytes += sz
            else:
                other_bytes += sz
    except OSError:
        pass
    return {
        "video_bytes": video_bytes,
        "audio_bytes": audio_bytes,
        "other_bytes": other_bytes,
        "total_bytes": video_bytes + audio_bytes + other_bytes,
    }


def compute_meeting_disk_bytes(meeting_dir: Path) -> int:
    return compute_meeting_disk_breakdown(meeting_dir)["total_bytes"]


def _norm_action_text(text: str) -> str:
    return _NORM_ACTION_RE.sub("", (text or "").strip().lower())


def action_text_similarity(a: str, b: str) -> float:
    """Normalized text similarity in [0.0, 1.0] for matching regenerated action items to preserve done state."""
    na = _norm_action_text(a)
    nb = _norm_action_text(b)
    if not na or not nb:
        return 0.0
    if na == nb:
        return 1.0
    seq_sim = SequenceMatcher(None, na, nb).ratio()
    sa, sb = set(na), set(nb)
    jaccard = len(sa & sb) / float(len(sa | sb)) if (sa or sb) else 0.0
    short, long_ = (na, nb) if len(na) <= len(nb) else (nb, na)
    if len(short) >= 4 and short in long_ and (len(short) / float(len(long_))) >= 0.6:
        return max(seq_sim, jaccard, 0.85)
    return max(seq_sim, jaccard)


def atomic_write_text(path: Path, content: str, encoding: str = "utf-8") -> None:
    """Crash-safe, race-free atomic text write using unique temp suffix."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        tmp.write_text(content, encoding=encoding)
        atomic_replace_file(tmp, path)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except Exception:
                pass


def validate_meeting_id(meeting_id: str) -> str:
    """Strict whitelist preventing path traversal (including %2e%2e / .. / slashes)."""
    if not meeting_id or not MEETING_ID_RE.fullmatch(meeting_id):
        raise ValueError("无效的会议 ID")
    return meeting_id


def resolve_meeting_dir(meeting_id: str, must_exist: bool = True) -> Optional[Path]:
    """Safely resolve a meeting directory strictly inside MEETINGS_DIR."""
    ensure_dirs()
    try:
        clean_id = validate_meeting_id(meeting_id)
    except ValueError:
        return None

    base = MEETINGS_DIR.resolve()
    candidate = (base / clean_id).resolve()
    if not candidate.is_relative_to(base) or candidate == base:
        return None
    if candidate.is_dir():
        return candidate

    if not must_exist:
        return candidate

    # Suffix fallback for short id lookups, still strictly validated inside base
    for d in base.iterdir():
        if d.is_dir() and d.name.endswith(f"_{clean_id}"):
            resolved = d.resolve()
            if resolved.is_relative_to(base) and resolved != base:
                return resolved
    return None


def cjk_tokenize_text(text: str) -> str:
    """Pre-tokenize Chinese (unigram + bigram) + ASCII words for SQLite FTS5 unicode61."""
    if not text:
        return ""
    tokens: list[str] = []
    for m in _ASCII_WORD_RE.finditer(text.lower()):
        tok = m.group(0).strip("._-")
        if tok:
            tokens.append(tok)
    for m in _CJK_RUN_RE.finditer(text):
        run = m.group(0)
        # Single chars (1-char lookup)
        tokens.extend(run)
        # Overlapping bigrams (2-char & N-char phrase lookup)
        if len(run) >= 2:
            tokens.extend(run[i : i + 2] for i in range(len(run) - 1))
    return " ".join(tokens)


def cjk_build_fts_query(query: str) -> tuple[str, list[str]]:
    """Build an FTS5 MATCH expression + raw lowercase terms for exact snippet/filter checks."""
    raw_terms = [t.strip() for t in re.split(r"\s+", (query or "").strip()) if t.strip()]
    if not raw_terms:
        return "", []

    fts_parts: list[str] = []
    for term in raw_terms:
        for m in _ASCII_WORD_RE.finditer(term.lower()):
            tok = m.group(0).strip("._-")
            if tok:
                safe = tok.replace('"', "")
                fts_parts.append(f'"{safe}"*')
        for m in _CJK_RUN_RE.finditer(term):
            run = m.group(0)
            if len(run) == 1:
                fts_parts.append(f'"{run}"')
            elif len(run) == 2:
                fts_parts.append(f'"{run}"')
            else:
                for i in range(len(run) - 1):
                    fts_parts.append(f'"{run[i:i+2]}"')

    if not fts_parts:
        return "", []
    # Deduplicate preserving order
    dedup = list(dict.fromkeys(fts_parts))
    return " AND ".join(dedup), [t.lower() for t in raw_terms]


def _make_snippet(content: str, lower_terms: list[str], radius: int = 44) -> str:
    txt = re.sub(r"\s+", " ", (content or "").strip())
    if not txt:
        return ""
    low = txt.lower()
    pos = -1
    for t in lower_terms:
        idx = low.find(t)
        if idx >= 0 and (pos < 0 or idx < pos):
            pos = idx
    if pos < 0:
        return txt[: radius * 2] + ("…" if len(txt) > radius * 2 else "")
    start = max(0, pos - radius)
    end = min(len(txt), pos + radius + max(len(t) for t in lower_terms))
    prefix = "…" if start > 0 else ""
    suffix = "…" if end < len(txt) else ""
    return f"{prefix}{txt[start:end]}{suffix}"


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS meetings (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    created_at TEXT NOT NULL,
    stopped_at TEXT,
    mode TEXT NOT NULL DEFAULT 'tencent_app',
    target_title TEXT NOT NULL DEFAULT '',
    stage TEXT NOT NULL DEFAULT 'recording',
    stage_message TEXT NOT NULL DEFAULT '',
    progress INTEGER NOT NULL DEFAULT 0,
    error TEXT,
    duration_seconds REAL NOT NULL DEFAULT 0.0,
    has_video INTEGER NOT NULL DEFAULT 0,
    video_ready INTEGER NOT NULL DEFAULT 0,
    archive_status TEXT NOT NULL DEFAULT 'idle',
    has_audio INTEGER NOT NULL DEFAULT 0,
    has_transcript INTEGER NOT NULL DEFAULT 0,
    has_summary INTEGER NOT NULL DEFAULT 0,
    compression_json TEXT NOT NULL DEFAULT '{}',
    tags_json TEXT NOT NULL DEFAULT '[]',
    word_count INTEGER NOT NULL DEFAULT 0,
    exported_path TEXT,
    auto_started INTEGER NOT NULL DEFAULT 0,
    part_count INTEGER NOT NULL DEFAULT 1,
    rejoin_deadline TEXT,
    pinned INTEGER NOT NULL DEFAULT 0,
    archived INTEGER NOT NULL DEFAULT 0,
    transcript_edited INTEGER NOT NULL DEFAULT 0,
    disk_bytes INTEGER NOT NULL DEFAULT 0,
    extra_json TEXT NOT NULL DEFAULT '{}',
    summary_template TEXT NOT NULL DEFAULT '',
    summary_md TEXT NOT NULL DEFAULT '',
    updated_at REAL NOT NULL DEFAULT 0.0
);

CREATE INDEX IF NOT EXISTS idx_meetings_created_at ON meetings(created_at DESC);

CREATE TABLE IF NOT EXISTS speakers (
    meeting_id TEXT NOT NULL,
    speaker_id TEXT NOT NULL,
    display_name TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT 'remote',
    segment_count INTEGER NOT NULL DEFAULT 0,
    duration_ms INTEGER NOT NULL DEFAULT 0,
    sample_begin_ms INTEGER NOT NULL DEFAULT 0,
    sample_end_ms INTEGER NOT NULL DEFAULT 0,
    sample_clips_json TEXT NOT NULL DEFAULT '[]',
    sort_order INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (meeting_id, speaker_id),
    FOREIGN KEY (meeting_id) REFERENCES meetings(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS segments (
    meeting_id TEXT NOT NULL,
    seg_id TEXT NOT NULL,
    seq INTEGER NOT NULL,
    speaker_id TEXT NOT NULL,
    speaker_name TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT 'remote',
    begin_ms INTEGER NOT NULL,
    end_ms INTEGER NOT NULL,
    text TEXT NOT NULL,
    PRIMARY KEY (meeting_id, seg_id),
    FOREIGN KEY (meeting_id) REFERENCES meetings(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_segments_meeting_seq ON segments(meeting_id, seq);

CREATE TABLE IF NOT EXISTS bookmarks (
    id TEXT PRIMARY KEY,
    meeting_id TEXT NOT NULL,
    timestamp_ms INTEGER NOT NULL,
    kind TEXT NOT NULL DEFAULT 'highlight',
    note TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    FOREIGN KEY (meeting_id) REFERENCES meetings(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_bookmarks_meeting_ts ON bookmarks(meeting_id, timestamp_ms);

CREATE TABLE IF NOT EXISTS action_items (
    id TEXT PRIMARY KEY,
    meeting_id TEXT NOT NULL,
    seq INTEGER NOT NULL DEFAULT 0,
    text TEXT NOT NULL,
    assignee_speaker_id TEXT,
    assignee_name TEXT NOT NULL DEFAULT '待明确',
    due_date TEXT NOT NULL DEFAULT '待明确',
    timestamp_ms INTEGER NOT NULL DEFAULT 0,
    segment_id TEXT,
    done INTEGER NOT NULL DEFAULT 0,
    FOREIGN KEY (meeting_id) REFERENCES meetings(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_actions_meeting_seq ON action_items(meeting_id, seq);

CREATE TABLE IF NOT EXISTS speaker_hints (
    meeting_id TEXT NOT NULL,
    speaker_id TEXT NOT NULL,
    suggested_name TEXT NOT NULL,
    confidence REAL NOT NULL DEFAULT 0.7,
    evidence_segment_id TEXT,
    reason TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (meeting_id, speaker_id),
    FOREIGN KEY (meeting_id) REFERENCES meetings(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS pipeline_jobs (
    meeting_id TEXT NOT NULL,
    step TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    external_task_id TEXT,
    oss_url TEXT,
    payload_json TEXT NOT NULL DEFAULT '{}',
    attempts INTEGER NOT NULL DEFAULT 0,
    error TEXT,
    updated_at REAL NOT NULL DEFAULT 0.0,
    PRIMARY KEY (meeting_id, step),
    FOREIGN KEY (meeting_id) REFERENCES meetings(id) ON DELETE CASCADE
);

CREATE VIRTUAL TABLE IF NOT EXISTS knowledge_fts USING fts5(
    meeting_id UNINDEXED,
    kind UNINDEXED,
    ref_id UNINDEXED,
    speaker_name UNINDEXED,
    timestamp_ms UNINDEXED,
    raw_content UNINDEXED,
    tokens,
    tokenize='unicode61'
);
"""


class Storage:
    """Single-file SQLite WAL repository + FTS5 CJK bigram search engine."""

    def __init__(self, db_path: Optional[Path] = None, meetings_dir: Optional[Path] = None) -> None:
        self.db_path = db_path or DB_PATH
        self.meetings_dir = meetings_dir
        self._lock = threading.RLock()
        self._initialized = False

    def _effective_meetings_dir(self) -> Path:
        return self.meetings_dir or MEETINGS_DIR

    def init_db(self) -> None:
        with self._lock:
            ensure_dirs()
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            with self._connect() as conn:
                conn.executescript(SCHEMA_SQL)
                cols = {r["name"] for r in conn.execute("PRAGMA table_info(meetings)").fetchall()}
                migrations = [
                    ("part_count", "ALTER TABLE meetings ADD COLUMN part_count INTEGER NOT NULL DEFAULT 1"),
                    ("rejoin_deadline", "ALTER TABLE meetings ADD COLUMN rejoin_deadline TEXT"),
                    ("pinned", "ALTER TABLE meetings ADD COLUMN pinned INTEGER NOT NULL DEFAULT 0"),
                    ("archived", "ALTER TABLE meetings ADD COLUMN archived INTEGER NOT NULL DEFAULT 0"),
                    ("transcript_edited", "ALTER TABLE meetings ADD COLUMN transcript_edited INTEGER NOT NULL DEFAULT 0"),
                    ("disk_bytes", "ALTER TABLE meetings ADD COLUMN disk_bytes INTEGER NOT NULL DEFAULT 0"),
                ]
                for col_name, alter_sql in migrations:
                    if col_name not in cols:
                        conn.execute(alter_sql)
                self._backfill_fts_if_needed(conn)
            self._initialized = True

    def _backfill_fts_if_needed(self, conn: sqlite3.Connection) -> None:
        """Ensure existing meetings have title, tags, and bookmark rows indexed in knowledge_fts."""
        rows = conn.execute("SELECT id, title, tags_json FROM meetings").fetchall()
        if not rows:
            return
        indexed_titles = {
            r["meeting_id"]
            for r in conn.execute("SELECT DISTINCT meeting_id FROM knowledge_fts WHERE kind = 'title'").fetchall()
        }
        indexed_bms = {
            (r["meeting_id"], r["ref_id"])
            for r in conn.execute("SELECT meeting_id, ref_id FROM knowledge_fts WHERE kind = 'bookmark'").fetchall()
        }
        missing_meta = [r for r in rows if r["id"] not in indexed_titles]
        bm_rows = conn.execute("SELECT * FROM bookmarks").fetchall()
        missing_bms = [b for b in bm_rows if (b["meeting_id"], b["id"]) not in indexed_bms]
        if not missing_meta and not missing_bms:
            return
        conn.execute("BEGIN IMMEDIATE")
        try:
            for r in missing_meta:
                try:
                    tags = json.loads(r["tags_json"] or "[]")
                    if not isinstance(tags, list):
                        tags = []
                except Exception:
                    tags = []
                self._sync_meeting_meta_fts_tx(conn, r["id"], r["title"] or "", [str(t) for t in tags])
            for b in missing_bms:
                bm = Bookmark(
                    id=b["id"],
                    timestamp_ms=int(b["timestamp_ms"]),
                    kind=b["kind"] if b["kind"] in ("highlight", "todo", "question") else "highlight",
                    note=b["note"] or "",
                    created_at=b["created_at"] or "",
                )
                self._insert_bookmark_fts_tx(conn, b["meeting_id"], bm)
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise

    def check_health(self) -> bool:
        try:
            self._ensure_init()
            with self._connect() as conn:
                row = conn.execute("SELECT 1").fetchone()
                return bool(row and row[0] == 1)
        except Exception:
            return False

    def _sync_meeting_meta_fts_tx(
        self,
        conn: sqlite3.Connection,
        meeting_id: str,
        title: str,
        tags: list[str],
    ) -> None:
        conn.execute(
            "DELETE FROM knowledge_fts WHERE meeting_id = ? AND kind IN ('title', 'tag')",
            (meeting_id,),
        )
        clean_title = (title or "").strip()
        if clean_title:
            conn.execute(
                """
                INSERT INTO knowledge_fts (
                    meeting_id, kind, ref_id, speaker_name, timestamp_ms, raw_content, tokens
                ) VALUES (?,?,?,?,?,?,?)
                """,
                (
                    meeting_id,
                    "title",
                    "title",
                    "",
                    0,
                    clean_title,
                    cjk_tokenize_text(clean_title),
                ),
            )
        clean_tags = [str(t).strip() for t in (tags or []) if str(t).strip()]
        if clean_tags:
            tag_display = "、".join(clean_tags)
            conn.execute(
                """
                INSERT INTO knowledge_fts (
                    meeting_id, kind, ref_id, speaker_name, timestamp_ms, raw_content, tokens
                ) VALUES (?,?,?,?,?,?,?)
                """,
                (
                    meeting_id,
                    "tag",
                    "tags",
                    "",
                    0,
                    tag_display,
                    cjk_tokenize_text(" ".join(clean_tags)),
                ),
            )

    def _insert_bookmark_fts_tx(
        self,
        conn: sqlite3.Connection,
        meeting_id: str,
        bm: Bookmark,
    ) -> None:
        kind_zh = _BOOKMARK_KIND_ZH.get(bm.kind, bm.kind)
        raw_content = bm.note.strip() or kind_zh
        conn.execute(
            "DELETE FROM knowledge_fts WHERE meeting_id = ? AND kind = 'bookmark' AND ref_id = ?",
            (meeting_id, bm.id),
        )
        conn.execute(
            """
            INSERT INTO knowledge_fts (
                meeting_id, kind, ref_id, speaker_name, timestamp_ms, raw_content, tokens
            ) VALUES (?,?,?,?,?,?,?)
            """,
            (
                meeting_id,
                "bookmark",
                bm.id,
                kind_zh,
                bm.timestamp_ms,
                raw_content,
                cjk_tokenize_text(f"{kind_zh} {bm.note}"),
            ),
        )

    def _sync_action_items_fts_tx(
        self,
        conn: sqlite3.Connection,
        meeting_id: str,
        action_items: list[ActionItem],
    ) -> None:
        conn.execute(
            "DELETE FROM knowledge_fts WHERE meeting_id = ? AND kind = 'action'",
            (meeting_id,),
        )
        if not action_items:
            return
        conn.executemany(
            """
            INSERT INTO knowledge_fts (
                meeting_id, kind, ref_id, speaker_name, timestamp_ms, raw_content, tokens
            ) VALUES (?,?,?,?,?,?,?)
            """,
            [
                (
                    meeting_id,
                    "action",
                    a.id,
                    a.assignee_name,
                    a.timestamp_ms,
                    a.text,
                    cjk_tokenize_text(f"{a.assignee_name} {a.text} {a.due_date}"),
                )
                for a in action_items
            ],
        )

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(
            str(self.db_path),
            timeout=10.0,
            isolation_level=None,  # explicit transactions
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA busy_timeout=5000")
            conn.execute("PRAGMA foreign_keys=ON")
            yield conn
        finally:
            conn.close()

    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            if not self._initialized:
                self.init_db()
            with self._connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    yield conn
                    conn.execute("COMMIT")
                except Exception:
                    conn.execute("ROLLBACK")
                    raise

    def _ensure_init(self) -> None:
        if not self._initialized:
            self.init_db()

    # ---------------- Meetings CRUD ----------------

    def _row_to_meta(
        self,
        row: sqlite3.Row,
        speakers_rows: list[sqlite3.Row],
    ) -> MeetingMeta:
        speakers_map: dict[str, str] = {}
        speaker_stats: list[SpeakerInfo] = []
        for sr in speakers_rows:
            sid = sr["speaker_id"]
            dname = sr["display_name"]
            speakers_map[sid] = dname
            try:
                clips_raw = json.loads(sr["sample_clips_json"] or "[]")
                clips = [SampleClip.model_validate(c) for c in clips_raw]
            except Exception:
                clips = []
            speaker_stats.append(
                SpeakerInfo(
                    speaker_id=sid,
                    display_name=dname,
                    source=sr["source"] or "remote",
                    segment_count=int(sr["segment_count"] or 0),
                    duration_ms=int(sr["duration_ms"] or 0),
                    sample_begin_ms=int(sr["sample_begin_ms"] or 0),
                    sample_end_ms=int(sr["sample_end_ms"] or 0),
                    sample_clips=clips,
                )
            )
        try:
            comp = CompressionStats.model_validate(json.loads(row["compression_json"] or "{}"))
        except Exception:
            comp = CompressionStats()
        try:
            tags = json.loads(row["tags_json"] or "[]")
            if not isinstance(tags, list):
                tags = []
        except Exception:
            tags = []
        try:
            extra = json.loads(row["extra_json"] or "{}")
            if not isinstance(extra, dict):
                extra = {}
        except Exception:
            extra = {}

        row_keys = set(row.keys())
        raw_part_count = row["part_count"] if "part_count" in row_keys else 1
        raw_deadline = row["rejoin_deadline"] if "rejoin_deadline" in row_keys else None
        raw_pinned = bool(row["pinned"]) if "pinned" in row_keys else False
        raw_archived = bool(row["archived"]) if "archived" in row_keys else False
        raw_edited = bool(row["transcript_edited"]) if "transcript_edited" in row_keys else False
        raw_disk_bytes = int(row["disk_bytes"] or 0) if "disk_bytes" in row_keys else 0

        mdir = self._effective_meetings_dir() / row["id"]
        live_disk_bytes = compute_meeting_disk_bytes(mdir) if mdir.is_dir() else raw_disk_bytes

        return MeetingMeta(
            id=row["id"],
            title=row["title"],
            created_at=row["created_at"],
            stopped_at=row["stopped_at"],
            mode=row["mode"],
            target_title=row["target_title"],
            stage=row["stage"],
            stage_message=row["stage_message"],
            progress=int(row["progress"] or 0),
            error=row["error"],
            duration_seconds=float(row["duration_seconds"] or 0.0),
            has_video=bool(row["has_video"]),
            video_ready=bool(row["video_ready"]),
            archive_status=row["archive_status"] or "idle",
            has_audio=bool(row["has_audio"]),
            has_transcript=bool(row["has_transcript"]),
            has_summary=bool(row["has_summary"]),
            compression=comp,
            speakers=speakers_map,
            speaker_stats=speaker_stats,
            tags=[str(t) for t in tags],
            word_count=int(row["word_count"] or 0),
            exported_path=row["exported_path"],
            auto_started=bool(row["auto_started"]),
            part_count=max(1, int(raw_part_count or 1)),
            rejoin_deadline=raw_deadline,
            pinned=raw_pinned,
            archived=raw_archived,
            transcript_edited=raw_edited,
            disk_bytes=live_disk_bytes,
            extra=extra,
        )

    def upsert_meeting(self, meta: MeetingMeta) -> MeetingMeta:
        now = time.time()
        mdir = self._effective_meetings_dir() / meta.id
        disk_bytes = compute_meeting_disk_bytes(mdir) if mdir.is_dir() else int(meta.disk_bytes or 0)
        with self._tx() as conn:
            conn.execute(
                """
                INSERT INTO meetings (
                    id, title, created_at, stopped_at, mode, target_title,
                    stage, stage_message, progress, error, duration_seconds,
                    has_video, video_ready, archive_status, has_audio, has_transcript,
                    has_summary, compression_json, tags_json, word_count,
                    exported_path, auto_started, part_count, rejoin_deadline,
                    pinned, archived, transcript_edited, disk_bytes,
                    extra_json, updated_at
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(id) DO UPDATE SET
                    title=excluded.title,
                    stopped_at=excluded.stopped_at,
                    mode=excluded.mode,
                    target_title=excluded.target_title,
                    stage=excluded.stage,
                    stage_message=excluded.stage_message,
                    progress=excluded.progress,
                    error=excluded.error,
                    duration_seconds=excluded.duration_seconds,
                    has_video=excluded.has_video,
                    video_ready=excluded.video_ready,
                    archive_status=excluded.archive_status,
                    has_audio=excluded.has_audio,
                    has_transcript=excluded.has_transcript,
                    has_summary=excluded.has_summary,
                    compression_json=excluded.compression_json,
                    tags_json=excluded.tags_json,
                    word_count=excluded.word_count,
                    exported_path=excluded.exported_path,
                    auto_started=excluded.auto_started,
                    part_count=excluded.part_count,
                    rejoin_deadline=excluded.rejoin_deadline,
                    pinned=excluded.pinned,
                    archived=excluded.archived,
                    transcript_edited=excluded.transcript_edited,
                    disk_bytes=excluded.disk_bytes,
                    extra_json=excluded.extra_json,
                    updated_at=excluded.updated_at
                """,
                (
                    meta.id,
                    meta.title,
                    meta.created_at,
                    meta.stopped_at,
                    meta.mode,
                    meta.target_title,
                    meta.stage,
                    meta.stage_message,
                    meta.progress,
                    meta.error,
                    meta.duration_seconds,
                    int(meta.has_video),
                    int(meta.video_ready),
                    meta.archive_status,
                    int(meta.has_audio),
                    int(meta.has_transcript),
                    int(meta.has_summary),
                    meta.compression.model_dump_json(),
                    json.dumps(meta.tags, ensure_ascii=False),
                    meta.word_count,
                    meta.exported_path,
                    int(meta.auto_started),
                    max(1, int(meta.part_count or 1)),
                    meta.rejoin_deadline,
                    int(meta.pinned),
                    int(meta.archived),
                    int(meta.transcript_edited),
                    disk_bytes,
                    json.dumps(meta.extra, ensure_ascii=False),
                    now,
                ),
            )
            if meta.speaker_stats:
                self._replace_speakers_tx(conn, meta.id, meta.speaker_stats)
            self._sync_meeting_meta_fts_tx(conn, meta.id, meta.title, meta.tags)
        return self.get_meeting(meta.id) or meta

    def update_meeting_fields(self, meeting_id: str, **fields: Any) -> Optional[MeetingMeta]:
        """Atomic partial-column update: never overwrites concurrent title or unrelated fields."""
        allowed_col_map = {
            "title": ("title", lambda v: str(v)),
            "stopped_at": ("stopped_at", lambda v: v),
            "mode": ("mode", lambda v: str(v)),
            "target_title": ("target_title", lambda v: str(v)),
            "stage": ("stage", lambda v: str(v)),
            "stage_message": ("stage_message", lambda v: str(v)),
            "progress": ("progress", lambda v: int(v)),
            "error": ("error", lambda v: v),
            "duration_seconds": ("duration_seconds", lambda v: float(v)),
            "has_video": ("has_video", lambda v: int(bool(v))),
            "video_ready": ("video_ready", lambda v: int(bool(v))),
            "archive_status": ("archive_status", lambda v: str(v)),
            "has_audio": ("has_audio", lambda v: int(bool(v))),
            "has_transcript": ("has_transcript", lambda v: int(bool(v))),
            "has_summary": ("has_summary", lambda v: int(bool(v))),
            "compression": (
                "compression_json",
                lambda v: v.model_dump_json() if isinstance(v, CompressionStats) else json.dumps(v, ensure_ascii=False),
            ),
            "tags": ("tags_json", lambda v: json.dumps(list(v), ensure_ascii=False)),
            "word_count": ("word_count", lambda v: int(v)),
            "exported_path": ("exported_path", lambda v: v),
            "auto_started": ("auto_started", lambda v: int(bool(v))),
            "part_count": ("part_count", lambda v: max(1, int(v))),
            "rejoin_deadline": ("rejoin_deadline", lambda v: v),
            "pinned": ("pinned", lambda v: int(bool(v))),
            "archived": ("archived", lambda v: int(bool(v))),
            "transcript_edited": ("transcript_edited", lambda v: int(bool(v))),
            "disk_bytes": ("disk_bytes", lambda v: max(0, int(v))),
            "extra": ("extra_json", lambda v: json.dumps(dict(v), ensure_ascii=False)),
            "summary_template": ("summary_template", lambda v: str(v)),
            "summary_md": ("summary_md", lambda v: str(v)),
        }
        sets: list[str] = []
        vals: list[Any] = []
        for k, v in fields.items():
            if k in allowed_col_map:
                col, conv = allowed_col_map[k]
                sets.append(f"{col} = ?")
                vals.append(conv(v))
        if not sets:
            return self.get_meeting(meeting_id)

        sets.append("updated_at = ?")
        vals.append(time.time())
        vals.append(meeting_id)

        with self._tx() as conn:
            conn.execute(f"UPDATE meetings SET {', '.join(sets)} WHERE id = ?", vals)
            if "title" in fields or "tags" in fields:
                row = conn.execute(
                    "SELECT title, tags_json FROM meetings WHERE id = ?",
                    (meeting_id,),
                ).fetchone()
                if row:
                    try:
                        cur_tags = json.loads(row["tags_json"] or "[]")
                        if not isinstance(cur_tags, list):
                            cur_tags = []
                    except Exception:
                        cur_tags = []
                    self._sync_meeting_meta_fts_tx(
                        conn, meeting_id, row["title"] or "", [str(t) for t in cur_tags]
                    )
        return self.get_meeting(meeting_id)

    def get_meeting(self, meeting_id: str) -> Optional[MeetingMeta]:
        self._ensure_init()
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM meetings WHERE id = ?", (meeting_id,)).fetchone()
            if not row:
                return None
            spk_rows = conn.execute(
                "SELECT * FROM speakers WHERE meeting_id = ? ORDER BY sort_order ASC",
                (meeting_id,),
            ).fetchall()
            return self._row_to_meta(row, spk_rows)

    def list_meetings(self) -> list[MeetingMeta]:
        self._ensure_init()
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM meetings ORDER BY pinned DESC, created_at DESC"
            ).fetchall()
            if not rows:
                return []
            spk_rows = conn.execute(
                "SELECT * FROM speakers ORDER BY meeting_id, sort_order ASC"
            ).fetchall()
            by_m: dict[str, list[sqlite3.Row]] = {}
            for sr in spk_rows:
                by_m.setdefault(sr["meeting_id"], []).append(sr)
            return [self._row_to_meta(r, by_m.get(r["id"], [])) for r in rows]

    def delete_meeting(self, meeting_id: str) -> None:
        with self._tx() as conn:
            conn.execute("DELETE FROM knowledge_fts WHERE meeting_id = ?", (meeting_id,))
            conn.execute("DELETE FROM meetings WHERE id = ?", (meeting_id,))

    # ---------------- Speakers & Segments ----------------

    def _replace_speakers_tx(
        self,
        conn: sqlite3.Connection,
        meeting_id: str,
        speaker_stats: list[SpeakerInfo],
    ) -> None:
        conn.execute("DELETE FROM speakers WHERE meeting_id = ?", (meeting_id,))
        conn.executemany(
            """
            INSERT INTO speakers (
                meeting_id, speaker_id, display_name, source,
                segment_count, duration_ms, sample_begin_ms, sample_end_ms,
                sample_clips_json, sort_order
            ) VALUES (?,?,?,?,?,?,?,?,?,?)
            """,
            [
                (
                    meeting_id,
                    s.speaker_id,
                    s.display_name,
                    s.source,
                    s.segment_count,
                    s.duration_ms,
                    s.sample_begin_ms,
                    s.sample_end_ms,
                    json.dumps([c.model_dump() for c in s.sample_clips], ensure_ascii=False),
                    idx,
                )
                for idx, s in enumerate(speaker_stats)
            ],
        )

    def save_segments_and_speakers(
        self,
        meeting_id: str,
        segments: list[TranscriptSegment],
        speaker_stats: list[SpeakerInfo],
    ) -> Optional[MeetingMeta]:
        word_count = sum(len(s.text) for s in segments)
        with self._tx() as conn:
            self._replace_speakers_tx(conn, meeting_id, speaker_stats)
            conn.execute("DELETE FROM segments WHERE meeting_id = ?", (meeting_id,))
            conn.executemany(
                """
                INSERT INTO segments (
                    meeting_id, seg_id, seq, speaker_id, speaker_name,
                    source, begin_ms, end_ms, text
                ) VALUES (?,?,?,?,?,?,?,?,?)
                """,
                [
                    (
                        meeting_id,
                        s.id,
                        idx,
                        s.speaker_id,
                        s.speaker_name,
                        s.source,
                        s.begin_ms,
                        s.end_ms,
                        s.text,
                    )
                    for idx, s in enumerate(segments)
                ],
            )
            conn.execute(
                """
                UPDATE meetings
                SET has_transcript = ?, word_count = ?, updated_at = ?
                WHERE id = ?
                """,
                (int(len(segments) > 0), word_count, time.time(), meeting_id),
            )
            # Rebuild segment FTS rows for this meeting
            conn.execute(
                "DELETE FROM knowledge_fts WHERE meeting_id = ? AND kind = 'segment'",
                (meeting_id,),
            )
            conn.executemany(
                """
                INSERT INTO knowledge_fts (
                    meeting_id, kind, ref_id, speaker_name, timestamp_ms, raw_content, tokens
                ) VALUES (?,?,?,?,?,?,?)
                """,
                [
                    (
                        meeting_id,
                        "segment",
                        s.id,
                        s.speaker_name,
                        s.begin_ms,
                        s.text,
                        cjk_tokenize_text(f"{s.speaker_name} {s.text}"),
                    )
                    for s in segments
                ],
            )
        return self.get_meeting(meeting_id)

    def get_segments(self, meeting_id: str) -> list[TranscriptSegment]:
        self._ensure_init()
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM segments WHERE meeting_id = ? ORDER BY seq ASC",
                (meeting_id,),
            ).fetchall()
            return [
                TranscriptSegment(
                    id=r["seg_id"],
                    speaker_id=r["speaker_id"],
                    speaker_name=r["speaker_name"],
                    source=r["source"] or "remote",
                    begin_ms=int(r["begin_ms"]),
                    end_ms=int(r["end_ms"]),
                    text=r["text"],
                )
                for r in rows
            ]

    # ---------------- Summary, Action Items & Speaker Hints ----------------

    def get_summary_texts(self, meeting_id: str) -> tuple[str, str]:
        """Returns (summary_template, summary_md)."""
        self._ensure_init()
        with self._connect() as conn:
            row = conn.execute(
                "SELECT summary_template, summary_md FROM meetings WHERE id = ?",
                (meeting_id,),
            ).fetchone()
            if not row:
                return "", ""
            return row["summary_template"] or "", row["summary_md"] or ""

    def _replace_action_items_tx(
        self,
        conn: sqlite3.Connection,
        meeting_id: str,
        action_items: list[ActionItem],
        similarity_threshold: float = 0.72,
    ) -> list[ActionItem]:
        """Replace action items while preserving done=True for matching previous items (>=0.72 similarity)."""
        old_rows = conn.execute(
            "SELECT id, text, done FROM action_items WHERE meeting_id = ?",
            (meeting_id,),
        ).fetchall()
        old_done_texts = [
            str(r["text"] or "")
            for r in old_rows
            if bool(r["done"]) and str(r["text"] or "").strip()
        ]
        if old_done_texts and action_items:
            scored_pairs: list[tuple[float, int, int]] = []
            for ni, item in enumerate(action_items):
                if item.done:
                    continue
                for oi, old_txt in enumerate(old_done_texts):
                    sim = action_text_similarity(item.text, old_txt)
                    if sim >= similarity_threshold:
                        scored_pairs.append((sim, ni, oi))
            scored_pairs.sort(key=lambda t: t[0], reverse=True)
            matched_new: set[int] = set()
            matched_old: set[int] = set()
            for _, ni, oi in scored_pairs:
                if ni in matched_new or oi in matched_old:
                    continue
                action_items[ni].done = True
                matched_new.add(ni)
                matched_old.add(oi)

        conn.execute("DELETE FROM action_items WHERE meeting_id = ?", (meeting_id,))
        conn.executemany(
            """
            INSERT INTO action_items (
                id, meeting_id, seq, text, assignee_speaker_id,
                assignee_name, due_date, timestamp_ms, segment_id, done
            ) VALUES (?,?,?,?,?,?,?,?,?,?)
            """,
            [
                (
                    a.id,
                    meeting_id,
                    idx,
                    a.text,
                    a.assignee_speaker_id,
                    a.assignee_name,
                    a.due_date,
                    a.timestamp_ms,
                    a.segment_id,
                    int(a.done),
                )
                for idx, a in enumerate(action_items)
            ],
        )
        self._sync_action_items_fts_tx(conn, meeting_id, action_items)
        return action_items

    def replace_action_items(
        self,
        meeting_id: str,
        action_items: list[ActionItem],
        similarity_threshold: float = 0.72,
    ) -> list[ActionItem]:
        """Replace a meeting's action items, inheriting done=True from previously checked items (>=0.72 similarity)."""
        with self._tx() as conn:
            return self._replace_action_items_tx(
                conn,
                meeting_id,
                action_items,
                similarity_threshold=similarity_threshold,
            )

    def save_summary_bundle(
        self,
        meeting_id: str,
        summary_template: str,
        summary_md: str,
        action_items: Optional[list[ActionItem]] = None,
        speaker_hints: Optional[list[SpeakerHint]] = None,
        tags: Optional[list[str]] = None,
        auto_title: Optional[str] = None,
        clear_transcript_edited: bool = False,
    ) -> Optional[MeetingMeta]:
        with self._tx() as conn:
            sets = [
                "summary_template = ?",
                "summary_md = ?",
                "has_summary = ?",
                "updated_at = ?",
            ]
            vals: list[Any] = [summary_template, summary_md, int(bool(summary_md.strip())), time.time()]
            if clear_transcript_edited:
                sets.append("transcript_edited = 0")
            if tags is not None:
                sets.append("tags_json = ?")
                vals.append(json.dumps(tags, ensure_ascii=False))
            if auto_title and auto_title.strip():
                sets.append("title = ?")
                vals.append(auto_title.strip())
            vals.append(meeting_id)
            conn.execute(f"UPDATE meetings SET {', '.join(sets)} WHERE id = ?", vals)

            if tags is not None or (auto_title and auto_title.strip()):
                mrow = conn.execute(
                    "SELECT title, tags_json FROM meetings WHERE id = ?",
                    (meeting_id,),
                ).fetchone()
                if mrow:
                    try:
                        cur_tags = json.loads(mrow["tags_json"] or "[]")
                        if not isinstance(cur_tags, list):
                            cur_tags = []
                    except Exception:
                        cur_tags = []
                    self._sync_meeting_meta_fts_tx(
                        conn, meeting_id, mrow["title"] or "", [str(t) for t in cur_tags]
                    )

            # Re-index summary lines in FTS
            conn.execute(
                "DELETE FROM knowledge_fts WHERE meeting_id = ? AND kind = 'summary'",
                (meeting_id,),
            )
            if summary_md.strip():
                # Split by paragraphs / bullets so snippets stay crisp
                blocks = [b.strip() for b in re.split(r"\n+", summary_md) if b.strip() and not b.strip().startswith("| ---")]
                conn.executemany(
                    """
                    INSERT INTO knowledge_fts (
                        meeting_id, kind, ref_id, speaker_name, timestamp_ms, raw_content, tokens
                    ) VALUES (?,?,?,?,?,?,?)
                    """,
                    [
                        (
                            meeting_id,
                            "summary",
                            f"sum_{idx:03d}",
                            "",
                            _extract_first_ts_ms(blk),
                            blk,
                            cjk_tokenize_text(blk),
                        )
                        for idx, blk in enumerate(blocks)
                    ],
                )

            if action_items is not None:
                self._replace_action_items_tx(conn, meeting_id, action_items)

            if speaker_hints is not None:
                conn.execute("DELETE FROM speaker_hints WHERE meeting_id = ?", (meeting_id,))
                conn.executemany(
                    """
                    INSERT OR REPLACE INTO speaker_hints (
                        meeting_id, speaker_id, suggested_name,
                        confidence, evidence_segment_id, reason
                    ) VALUES (?,?,?,?,?,?)
                    """,
                    [
                        (
                            meeting_id,
                            h.speaker_id,
                            h.suggested_name,
                            float(h.confidence),
                            h.evidence_segment_id,
                            h.reason,
                        )
                        for h in speaker_hints
                    ],
                )
        return self.get_meeting(meeting_id)

    def get_action_items(self, meeting_id: str) -> list[ActionItem]:
        self._ensure_init()
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM action_items WHERE meeting_id = ? ORDER BY seq ASC",
                (meeting_id,),
            ).fetchall()
            return [
                ActionItem(
                    id=r["id"],
                    text=r["text"],
                    assignee_speaker_id=r["assignee_speaker_id"],
                    assignee_name=r["assignee_name"] or "待明确",
                    due_date=r["due_date"] or "待明确",
                    timestamp_ms=int(r["timestamp_ms"] or 0),
                    segment_id=r["segment_id"],
                    done=bool(r["done"]),
                )
                for r in rows
            ]

    def add_action_item(
        self,
        meeting_id: str,
        text: str,
        assignee_speaker_id: Optional[str] = None,
        assignee_name: Optional[str] = None,
        due_date: str = "",
        timestamp_ms: int = 0,
        segment_id: Optional[str] = None,
        done: bool = False,
    ) -> ActionItem:
        clean_text = (text or "").strip()
        if not clean_text:
            raise ValueError("待办内容不能为空")
        item = ActionItem(
            id=f"act_{uuid.uuid4().hex[:8]}",
            text=clean_text,
            assignee_speaker_id=(assignee_speaker_id or "").strip() or None,
            assignee_name=(assignee_name or "").strip() or "待明确",
            due_date=(due_date or "").strip() or "待明确",
            timestamp_ms=max(0, int(timestamp_ms or 0)),
            segment_id=(segment_id or "").strip() or None,
            done=bool(done),
        )
        with self._tx() as conn:
            row = conn.execute(
                "SELECT COALESCE(MAX(seq), -1) + 1 AS next_seq FROM action_items WHERE meeting_id = ?",
                (meeting_id,),
            ).fetchone()
            next_seq = int(row["next_seq"]) if row else 0
            conn.execute(
                """
                INSERT INTO action_items (
                    id, meeting_id, seq, text, assignee_speaker_id,
                    assignee_name, due_date, timestamp_ms, segment_id, done
                ) VALUES (?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    item.id,
                    meeting_id,
                    next_seq,
                    item.text,
                    item.assignee_speaker_id,
                    item.assignee_name,
                    item.due_date,
                    item.timestamp_ms,
                    item.segment_id,
                    int(item.done),
                ),
            )
            conn.execute(
                """
                INSERT INTO knowledge_fts (
                    meeting_id, kind, ref_id, speaker_name, timestamp_ms, raw_content, tokens
                ) VALUES (?,?,?,?,?,?,?)
                """,
                (
                    meeting_id,
                    "action",
                    item.id,
                    item.assignee_name,
                    item.timestamp_ms,
                    item.text,
                    cjk_tokenize_text(f"{item.assignee_name} {item.text} {item.due_date}"),
                ),
            )
        return item

    def delete_action_item(self, meeting_id: str, action_id: str) -> bool:
        with self._tx() as conn:
            cur = conn.execute(
                "DELETE FROM action_items WHERE meeting_id = ? AND id = ?",
                (meeting_id, action_id),
            )
            conn.execute(
                "DELETE FROM knowledge_fts WHERE meeting_id = ? AND kind = 'action' AND ref_id = ?",
                (meeting_id, action_id),
            )
            return cur.rowcount > 0

    def update_action_item(
        self,
        meeting_id: str,
        action_id: str,
        done: Optional[bool] = None,
        text: Optional[str] = None,
        due_date: Optional[str] = None,
        assignee_speaker_id: Any = _UNSET,
        assignee_name: Any = _UNSET,
    ) -> Optional[ActionItem]:
        sets: list[str] = []
        vals: list[Any] = []
        if done is not None:
            sets.append("done = ?")
            vals.append(int(done))
        if text is not None:
            clean_text = text.strip()
            if not clean_text:
                raise ValueError("待办内容不能为空")
            sets.append("text = ?")
            vals.append(clean_text)
        if due_date is not None:
            sets.append("due_date = ?")
            vals.append(due_date.strip() or "待明确")
        if assignee_speaker_id is not _UNSET:
            sets.append("assignee_speaker_id = ?")
            vals.append((str(assignee_speaker_id).strip() or None) if assignee_speaker_id is not None else None)
        if assignee_name is not _UNSET:
            sets.append("assignee_name = ?")
            vals.append((str(assignee_name).strip() or "待明确") if assignee_name is not None else "待明确")

        if not sets:
            return next((a for a in self.get_action_items(meeting_id) if a.id == action_id), None)

        vals.extend([meeting_id, action_id])
        with self._tx() as conn:
            cur = conn.execute(
                f"UPDATE action_items SET {', '.join(sets)} WHERE meeting_id = ? AND id = ?",
                vals,
            )
            if cur.rowcount == 0:
                return None
            row = conn.execute(
                "SELECT * FROM action_items WHERE meeting_id = ? AND id = ?",
                (meeting_id, action_id),
            ).fetchone()
            if not row:
                return None
            item = ActionItem(
                id=row["id"],
                text=row["text"],
                assignee_speaker_id=row["assignee_speaker_id"],
                assignee_name=row["assignee_name"] or "待明确",
                due_date=row["due_date"] or "待明确",
                timestamp_ms=int(row["timestamp_ms"] or 0),
                segment_id=row["segment_id"],
                done=bool(row["done"]),
            )
            conn.execute(
                "DELETE FROM knowledge_fts WHERE meeting_id = ? AND kind = 'action' AND ref_id = ?",
                (meeting_id, action_id),
            )
            conn.execute(
                """
                INSERT INTO knowledge_fts (
                    meeting_id, kind, ref_id, speaker_name, timestamp_ms, raw_content, tokens
                ) VALUES (?,?,?,?,?,?,?)
                """,
                (
                    meeting_id,
                    "action",
                    item.id,
                    item.assignee_name,
                    item.timestamp_ms,
                    item.text,
                    cjk_tokenize_text(f"{item.assignee_name} {item.text} {item.due_date}"),
                ),
            )
            return item

    def sync_action_items_speaker_name(
        self,
        meeting_id: str,
        speaker_id: str,
        new_name: str,
        reassigned_to_id: Optional[str] = None,
    ) -> list[ActionItem]:
        with self._tx() as conn:
            if reassigned_to_id:
                conn.execute(
                    """
                    UPDATE action_items
                    SET assignee_speaker_id = ?, assignee_name = ?
                    WHERE meeting_id = ? AND assignee_speaker_id = ?
                    """,
                    (reassigned_to_id, new_name, meeting_id, speaker_id),
                )
            else:
                conn.execute(
                    """
                    UPDATE action_items
                    SET assignee_name = ?
                    WHERE meeting_id = ? AND assignee_speaker_id = ?
                    """,
                    (new_name, meeting_id, speaker_id),
                )
            rows = conn.execute(
                "SELECT * FROM action_items WHERE meeting_id = ? ORDER BY seq ASC",
                (meeting_id,),
            ).fetchall()
            items = [
                ActionItem(
                    id=r["id"],
                    text=r["text"],
                    assignee_speaker_id=r["assignee_speaker_id"],
                    assignee_name=r["assignee_name"] or "待明确",
                    due_date=r["due_date"] or "待明确",
                    timestamp_ms=int(r["timestamp_ms"] or 0),
                    segment_id=r["segment_id"],
                    done=bool(r["done"]),
                )
                for r in rows
            ]
            self._sync_action_items_fts_tx(conn, meeting_id, items)
        return items

    def get_speaker_hints(self, meeting_id: str) -> list[SpeakerHint]:
        self._ensure_init()
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM speaker_hints WHERE meeting_id = ? ORDER BY confidence DESC",
                (meeting_id,),
            ).fetchall()
            return [
                SpeakerHint(
                    speaker_id=r["speaker_id"],
                    suggested_name=r["suggested_name"],
                    confidence=float(r["confidence"] or 0.7),
                    evidence_segment_id=r["evidence_segment_id"],
                    reason=r["reason"] or "",
                )
                for r in rows
            ]

    def dismiss_speaker_hint(self, meeting_id: str, speaker_id: str) -> None:
        with self._tx() as conn:
            conn.execute(
                "DELETE FROM speaker_hints WHERE meeting_id = ? AND speaker_id = ?",
                (meeting_id, speaker_id),
            )

    # ---------------- Bookmarks ----------------

    def add_bookmark(
        self,
        meeting_id: str,
        timestamp_ms: int,
        kind: str = "highlight",
        note: str = "",
        created_at: Optional[str] = None,
    ) -> Bookmark:
        bm = Bookmark(
            id=f"bm_{uuid.uuid4().hex[:8]}",
            timestamp_ms=max(0, int(timestamp_ms)),
            kind=kind if kind in ("highlight", "todo", "question") else "highlight",
            note=(note or "").strip(),
            created_at=(created_at or "").strip() or datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        )
        with self._tx() as conn:
            conn.execute(
                """
                INSERT INTO bookmarks (id, meeting_id, timestamp_ms, kind, note, created_at)
                VALUES (?,?,?,?,?,?)
                """,
                (bm.id, meeting_id, bm.timestamp_ms, bm.kind, bm.note, bm.created_at),
            )
            self._insert_bookmark_fts_tx(conn, meeting_id, bm)
        return bm

    def get_bookmarks(self, meeting_id: str) -> list[Bookmark]:
        self._ensure_init()
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM bookmarks WHERE meeting_id = ? ORDER BY timestamp_ms ASC",
                (meeting_id,),
            ).fetchall()
            return [
                Bookmark(
                    id=r["id"],
                    timestamp_ms=int(r["timestamp_ms"]),
                    kind=r["kind"],
                    note=r["note"] or "",
                    created_at=r["created_at"] or "",
                )
                for r in rows
            ]

    def delete_bookmark(self, meeting_id: str, bookmark_id: str) -> bool:
        with self._tx() as conn:
            cur = conn.execute(
                "DELETE FROM bookmarks WHERE meeting_id = ? AND id = ?",
                (meeting_id, bookmark_id),
            )
            conn.execute(
                "DELETE FROM knowledge_fts WHERE meeting_id = ? AND kind = 'bookmark' AND ref_id = ?",
                (meeting_id, bookmark_id),
            )
            return cur.rowcount > 0

    # ---------------- Pipeline Jobs (Idempotency & Resume) ----------------

    def upsert_pipeline_job(
        self,
        meeting_id: str,
        step: str,
        status: str,
        external_task_id: Optional[str] = None,
        oss_url: Optional[str] = None,
        payload: Optional[dict[str, Any]] = None,
        error: Optional[str] = None,
        increment_attempts: bool = False,
    ) -> None:
        now = time.time()
        with self._tx() as conn:
            existing = conn.execute(
                "SELECT * FROM pipeline_jobs WHERE meeting_id = ? AND step = ?",
                (meeting_id, step),
            ).fetchone()
            attempts = int(existing["attempts"]) if existing else 0
            if increment_attempts:
                attempts += 1
            keep_task = external_task_id if external_task_id is not None else (existing["external_task_id"] if existing else None)
            keep_oss = oss_url if oss_url is not None else (existing["oss_url"] if existing else None)
            keep_payload = (
                json.dumps(payload, ensure_ascii=False)
                if payload is not None
                else (existing["payload_json"] if existing else "{}")
            )
            conn.execute(
                """
                INSERT INTO pipeline_jobs (
                    meeting_id, step, status, external_task_id, oss_url,
                    payload_json, attempts, error, updated_at
                ) VALUES (?,?,?,?,?,?,?,?,?)
                ON CONFLICT(meeting_id, step) DO UPDATE SET
                    status=excluded.status,
                    external_task_id=excluded.external_task_id,
                    oss_url=excluded.oss_url,
                    payload_json=excluded.payload_json,
                    attempts=excluded.attempts,
                    error=excluded.error,
                    updated_at=excluded.updated_at
                """,
                (meeting_id, step, status, keep_task, keep_oss, keep_payload, attempts, error, now),
            )

    def get_pipeline_job(self, meeting_id: str, step: str) -> Optional[dict[str, Any]]:
        self._ensure_init()
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM pipeline_jobs WHERE meeting_id = ? AND step = ?",
                (meeting_id, step),
            ).fetchone()
            if not row:
                return None
            return {
                "meeting_id": row["meeting_id"],
                "step": row["step"],
                "status": row["status"],
                "external_task_id": row["external_task_id"],
                "oss_url": row["oss_url"],
                "payload": json.loads(row["payload_json"] or "{}"),
                "attempts": int(row["attempts"] or 0),
                "error": row["error"],
                "updated_at": float(row["updated_at"] or 0.0),
            }

    def list_incomplete_meetings(self) -> list[MeetingMeta]:
        self._ensure_init()
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM meetings
                WHERE stage IN ('recording', 'waiting_rejoin', 'queued', 'compressing', 'transcribing', 'summarizing')
                   OR archive_status = 'archiving'
                ORDER BY created_at DESC
                """
            ).fetchall()
            out: list[MeetingMeta] = []
            for r in rows:
                spk = conn.execute(
                    "SELECT * FROM speakers WHERE meeting_id = ? ORDER BY sort_order ASC",
                    (r["id"],),
                ).fetchall()
                out.append(self._row_to_meta(r, spk))
            return out

    # ---------------- FTS5 CJK Bigram Cross-Meeting Search ----------------

    def search_knowledge(self, query: str, limit: int = 30) -> list[dict[str, Any]]:
        self._ensure_init()
        fts_expr, lower_terms = cjk_build_fts_query(query)
        if not fts_expr:
            return []
        fetch_limit = max(limit * 4, 80)
        with self._connect() as conn:
            try:
                rows = conn.execute(
                    """
                    SELECT
                        f.meeting_id,
                        m.title AS meeting_title,
                        f.kind,
                        f.ref_id,
                        f.speaker_name,
                        f.timestamp_ms,
                        f.raw_content,
                        bm25(knowledge_fts) AS score
                    FROM knowledge_fts f
                    JOIN meetings m ON m.id = f.meeting_id
                    WHERE knowledge_fts MATCH ?
                    ORDER BY score ASC
                    LIMIT ?
                    """,
                    (fts_expr, fetch_limit),
                ).fetchall()
            except sqlite3.OperationalError:
                return []

        hits: list[dict[str, Any]] = []
        for r in rows:
            raw = r["raw_content"] or ""
            haystack = f"{r['speaker_name'] or ''} {raw}".lower()
            # Filter false-positive non-contiguous bigram collisions for >=3-char terms
            if not all(t in haystack for t in lower_terms):
                continue
            hits.append(
                {
                    "meeting_id": r["meeting_id"],
                    "meeting_title": r["meeting_title"] or r["meeting_id"],
                    "kind": r["kind"],
                    "ref_id": r["ref_id"],
                    "speaker_name": r["speaker_name"] or "",
                    "timestamp_ms": int(r["timestamp_ms"] or 0),
                    "snippet": _make_snippet(raw, lower_terms),
                }
            )
            if len(hits) >= limit:
                break
        return hits

    # ---------------- One-Time Legacy JSON Migration ----------------

    def migrate_legacy_meetings(self) -> int:
        """Import any legacy meta.json/transcript.json/summary.md folders not yet in SQLite."""
        self._ensure_init()
        ensure_dirs()
        migrated = 0
        eff_dir = self._effective_meetings_dir()
        eff_dir.mkdir(parents=True, exist_ok=True)
        for d in sorted(eff_dir.iterdir()):
            if not d.is_dir():
                continue
            if not MEETING_ID_RE.fullmatch(d.name):
                continue
            if self.get_meeting(d.name) is not None:
                continue
            meta_file = d / "meta.json"
            if not meta_file.exists():
                continue
            try:
                raw_meta = json.loads(meta_file.read_text(encoding="utf-8"))
                meta = MeetingMeta.model_validate(raw_meta)
                if (d / "recording.mp4").exists():
                    meta.has_video = True
                    meta.video_ready = True
                    if meta.stage == "completed":
                        meta.archive_status = "done"
                self.upsert_meeting(meta)

                tr_file = d / "transcript.json"
                if tr_file.exists():
                    raw_segs = json.loads(tr_file.read_text(encoding="utf-8"))
                    segs = [TranscriptSegment.model_validate(x) for x in raw_segs]
                    self.save_segments_and_speakers(meta.id, segs, meta.speaker_stats)

                sum_file = d / "summary.md"
                if sum_file.exists():
                    sum_md = sum_file.read_text(encoding="utf-8")
                    self.save_summary_bundle(meta.id, summary_template="", summary_md=sum_md)
                migrated += 1
            except Exception:
                continue
        return migrated


def _extract_first_ts_ms(text: str) -> int:
    m = re.search(r"\[(\d{1,2}):(\d{2})(?::(\d{2}))?\]", text or "")
    if not m:
        return 0
    a, b, c = m.group(1), m.group(2), m.group(3)
    if c is not None:
        return (int(a) * 3600 + int(b) * 60 + int(c)) * 1000
    return (int(a) * 60 + int(b)) * 1000


storage = Storage()
