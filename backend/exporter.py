from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Optional
from urllib.parse import quote

from backend.asr_dashscope import compute_speaker_stats
from backend.llm_minutes import format_ms_mmss, resolve_speaker_placeholders
from backend.models import ActionItem, MeetingMeta, SpeakerHint, TranscriptSegment
from backend.storage import atomic_write_text, storage


def format_bytes(num_bytes: int) -> str:
    if num_bytes < 1024:
        return f"{num_bytes} B"
    if num_bytes < 1024 * 1024:
        return f"{num_bytes / 1024:.1f} KB"
    if num_bytes < 1024 * 1024 * 1024:
        return f"{num_bytes / (1024 * 1024):.1f} MB"
    return f"{num_bytes / (1024 * 1024 * 1024):.2f} GB"


def render_transcript_markdown(meta: MeetingMeta, segments: list[TranscriptSegment]) -> str:
    dur_str = format_ms_mmss(int(meta.duration_seconds * 1000))
    lines = [
        f"# {meta.title} — 逐字稿",
        "",
        f"- **录制时间**：{meta.created_at}",
        f"- **会议时长**：{dur_str}",
        f"- **发言人数**：{len(meta.speakers)} 位（{'、'.join(meta.speakers.values()) if meta.speakers else '无'}）",
        "",
        "---",
        "",
    ]
    for seg in segments:
        ts = format_ms_mmss(seg.begin_ms)
        lines.append(f"**[{ts}] {seg.speaker_name}**")
        lines.append(seg.text)
        lines.append("")
    return "\n".join(lines).strip() + "\n"


def save_transcript_files(
    meeting_dir: Path,
    meta: MeetingMeta,
    segments: list[TranscriptSegment],
) -> MeetingMeta:
    """Persist transcript segments & speaker stats atomically to SQLite + human-readable Markdown/JSON."""
    speakers_map, stats = compute_speaker_stats(segments)
    meta.speakers = speakers_map
    meta.speaker_stats = stats
    meta.has_transcript = len(segments) > 0
    meta.word_count = sum(len(s.text) for s in segments)

    updated = storage.save_segments_and_speakers(meta.id, segments, stats)
    if updated:
        meta = updated

    atomic_write_text(
        meeting_dir / "transcript.json",
        json.dumps([s.model_dump() for s in segments], ensure_ascii=False, indent=2),
    )
    atomic_write_text(
        meeting_dir / "transcript.md",
        render_transcript_markdown(meta, segments),
    )
    return meta


def load_transcript_segments(meeting_dir: Path) -> list[TranscriptSegment]:
    segs = storage.get_segments(meeting_dir.name)
    if segs:
        return segs
    path = meeting_dir / "transcript.json"
    if not path.exists():
        return []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return [TranscriptSegment.model_validate(item) for item in raw]
    except Exception:
        return []


def _invalidate_speaker_clips(meeting_dir: Path, *speaker_ids: str) -> None:
    clips_dir = meeting_dir / ".clips"
    if not clips_dir.exists():
        return
    for sid in speaker_ids:
        if not sid:
            continue
        for f in clips_dir.glob(f"{sid}*.wav"):
            try:
                f.unlink()
            except Exception:
                pass


def _safe_legacy_replace_speaker(text: str, old_name: str, new_name: str) -> str:
    """
    Safe fallback for legacy summaries without {{spk:...}} templates.
    NEVER corrupts Chinese compound pronouns like '我们/我的/我司/自我' when old_name is single-char!
    """
    if not text or not old_name or old_name == new_name:
        return text
    esc = re.escape(old_name)
    if len(old_name) == 1:
        # Only replace inside explicit speaker-role delimiters (Markdown bold, table cell, list/colon)
        patterns = [
            (re.compile(rf"(\*\*){esc}(\*\*)"), rf"\1{new_name}\2"),
            (re.compile(rf"(\|\s*){esc}(\s*\|)"), rf"\1{new_name}\2"),
            (re.compile(rf"([：:、，,（(]\s*){esc}(?=\s*[：:、，,）)|])"), rf"\1{new_name}"),
            (re.compile(rf"(^|\n)(\s*[-*]\s*){esc}(?=[：:])"), rf"\1\2{new_name}"),
        ]
        out = text
        for pat, rep in patterns:
            out = pat.sub(rep, out)
        return out
    # Multi-character speaker name (e.g. '发言人 A'): safe boundary match
    return re.sub(rf"(?<![A-Za-z0-9_]){esc}(?![A-Za-z0-9_])", new_name, text)


def _rerender_summary_for_speakers(
    meeting_dir: Path,
    meta: MeetingMeta,
    old_name: Optional[str] = None,
    new_name: Optional[str] = None,
    merged_source_id: Optional[str] = None,
    merged_target_id: Optional[str] = None,
) -> str:
    """Losslessly re-render summary.md from placeholder template {{spk:id}} + current speakers map."""
    tpl, cur_md = storage.get_summary_texts(meta.id)
    summary_path = meeting_dir / "summary.md"
    if not cur_md and summary_path.exists():
        cur_md = summary_path.read_text(encoding="utf-8")

    if tpl:
        if merged_source_id and merged_target_id:
            tpl = tpl.replace(f"{{{{spk:{merged_source_id}}}}}", f"{{{{spk:{merged_target_id}}}}}")
        rendered = resolve_speaker_placeholders(tpl, meta.speakers)
        storage.save_summary_bundle(meta.id, summary_template=tpl, summary_md=rendered)
        atomic_write_text(summary_path, rendered)
        return rendered

    if cur_md and old_name and new_name and old_name != new_name:
        updated = _safe_legacy_replace_speaker(cur_md, old_name, new_name)
        storage.save_summary_bundle(meta.id, summary_template="", summary_md=updated)
        atomic_write_text(summary_path, updated)
        return updated

    return cur_md


def rename_speaker_in_meeting(
    meeting_dir: Path,
    meta: MeetingMeta,
    speaker_id: str,
    new_name: str,
) -> tuple[MeetingMeta, list[TranscriptSegment], str, list[ActionItem], list[SpeakerHint]]:
    clean_name = new_name.strip()
    if not clean_name:
        raise ValueError("发言人名称不能为空")
    if speaker_id not in meta.speakers:
        raise ValueError(f"发言人不存在: {speaker_id}")

    old_name = meta.speakers.get(speaker_id)
    segments = load_transcript_segments(meeting_dir)
    for seg in segments:
        if seg.speaker_id == speaker_id:
            seg.speaker_name = clean_name

    meta = save_transcript_files(meeting_dir, meta, segments)
    storage.dismiss_speaker_hint(meta.id, speaker_id)
    action_items = storage.sync_action_items_speaker_name(meta.id, speaker_id, clean_name)
    summary_md = _rerender_summary_for_speakers(
        meeting_dir, meta, old_name=old_name, new_name=clean_name
    )
    hints = storage.get_speaker_hints(meta.id)
    return meta, segments, summary_md, action_items, hints


def merge_speakers_in_meeting(
    meeting_dir: Path,
    meta: MeetingMeta,
    source_speaker_id: str,
    target_speaker_id: str,
) -> tuple[MeetingMeta, list[TranscriptSegment], str, list[ActionItem], list[SpeakerHint]]:
    if source_speaker_id == target_speaker_id:
        _, md = storage.get_summary_texts(meta.id)
        return (
            meta,
            load_transcript_segments(meeting_dir),
            md,
            storage.get_action_items(meta.id),
            storage.get_speaker_hints(meta.id),
        )

    target_name = meta.speakers.get(target_speaker_id)
    if not target_name:
        raise ValueError(f"目标发言人不存在: {target_speaker_id}")
    old_source_name = meta.speakers.get(source_speaker_id)

    segments = load_transcript_segments(meeting_dir)
    for seg in segments:
        if seg.speaker_id == source_speaker_id:
            seg.speaker_id = target_speaker_id
            seg.speaker_name = target_name

    meta = save_transcript_files(meeting_dir, meta, segments)
    storage.dismiss_speaker_hint(meta.id, source_speaker_id)
    _invalidate_speaker_clips(meeting_dir, source_speaker_id, target_speaker_id)
    action_items = storage.sync_action_items_speaker_name(
        meta.id, source_speaker_id, target_name, reassigned_to_id=target_speaker_id
    )
    summary_md = _rerender_summary_for_speakers(
        meeting_dir,
        meta,
        old_name=old_source_name,
        new_name=target_name,
        merged_source_id=source_speaker_id,
        merged_target_id=target_speaker_id,
    )
    hints = storage.get_speaker_hints(meta.id)
    return meta, segments, summary_md, action_items, hints


def _yaml_quote(val: str) -> str:
    """Safely encode a string as a YAML double-quoted scalar (escapes quotes, backslashes, newlines)."""
    return json.dumps(str(val or "").replace("\r", " ").replace("\n", " "), ensure_ascii=False)


def export_combined_markdown(
    meeting_dir: Path,
    meta: MeetingMeta,
    export_dir: str,
) -> Path:
    """Export an Obsidian-friendly Markdown note with safe YAML frontmatter, no overwrites, and encoded file:// link."""
    out_dir = Path(export_dir).expanduser().resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    safe_title = re.sub(r'[\\/:*?"<>|\r\n]+', "_", meta.title).strip(" ._") or meta.id
    date_prefix = meta.created_at[:10] if len(meta.created_at) >= 10 else "meeting"
    base_name = f"{date_prefix}_{safe_title}"
    out_file = out_dir / f"{base_name}.md"

    # Avoid silently overwriting a different same-day same-title meeting
    if out_file.exists():
        try:
            existing_head = out_file.read_text(encoding="utf-8", errors="ignore")[:512]
        except Exception:
            existing_head = ""
        if f"meeting_id: {_yaml_quote(meta.id)}" not in existing_head:
            short_id = meta.id.split("_")[-1][:8]
            out_file = out_dir / f"{base_name}_{short_id}.md"

    _, summary_md = storage.get_summary_texts(meta.id)
    if not summary_md:
        summary_path = meeting_dir / "summary.md"
        summary_md = summary_path.read_text(encoding="utf-8").strip() if summary_path.exists() else "（暂无会议纪要）"

    segments = load_transcript_segments(meeting_dir)
    bookmarks = storage.get_bookmarks(meta.id)
    action_items = storage.get_action_items(meta.id)
    dur_str = format_ms_mmss(int(meta.duration_seconds * 1000))
    video_path = meeting_dir / "recording.mp4"

    speakers_yaml = ", ".join(_yaml_quote(v) for v in meta.speakers.values())
    all_tags = list(dict.fromkeys(["会议纪要", "腾讯会议", *meta.tags]))
    tags_yaml = ", ".join(_yaml_quote(t) for t in all_tags)
    video_link = f" ｜ [本地录屏]({video_path.resolve().as_uri()})" if video_path.exists() else ""

    parts = [
        "---",
        f"meeting_id: {_yaml_quote(meta.id)}",
        f"title: {_yaml_quote(meta.title)}",
        f"date: {_yaml_quote(meta.created_at)}",
        f"duration: {_yaml_quote(dur_str)}",
        f"speakers: [{speakers_yaml}]",
        f"recording_size: {_yaml_quote(format_bytes(meta.compression.final_bytes))}",
        f"tags: [{tags_yaml}]",
        "---",
        "",
        f"# {meta.title}",
        "",
        f"> 录制时间：{meta.created_at} ｜ 时长：{dur_str} ｜ 体积：{format_bytes(meta.compression.final_bytes)}{video_link}",
        "",
        summary_md.strip(),
        "",
    ]

    if action_items:
        parts.append("## 可执行待办清单")
        parts.append("")
        for a in action_items:
            chk = "x" if a.done else " "
            ts = format_ms_mmss(a.timestamp_ms)
            parts.append(f"- [{chk}] {a.text}（负责人：{a.assignee_name}，截止：{a.due_date}，`[{ts}]`）")
        parts.append("")

    if bookmarks:
        kind_zh = {"highlight": "重点", "todo": "待办", "question": "疑问"}
        parts.append("## 会中书签标记")
        parts.append("")
        for bm in bookmarks:
            ts = format_ms_mmss(bm.timestamp_ms)
            parts.append(f"- `[{ts}]` **[{kind_zh.get(bm.kind, bm.kind)}]** {bm.note or '重点标记'}")
        parts.append("")

    parts.extend(
        [
            "---",
            "",
            "<details>",
            f"<summary>完整发言逐字稿（共 {len(segments)} 段，点击展开）</summary>",
            "",
        ]
    )
    for seg in segments:
        ts = format_ms_mmss(seg.begin_ms)
        parts.append(f"- **[{ts}] {seg.speaker_name}**：{seg.text}")
    parts.extend(["", "</details>", ""])

    atomic_write_text(out_file, "\n".join(parts))
    return out_file
