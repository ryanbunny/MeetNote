from __future__ import annotations

import html
import logging
import os
import re
import shutil
import sys
import tempfile
import uuid
import zipfile
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal, Optional
from xml.sax.saxutils import escape as xml_escape

from backend.compressor import (
    ProcCallback,
    default_aac_codec,
    find_track_files,
    probe_media,
    run_subprocess,
)
from backend.llm_minutes import format_ms_mmss, resolve_speaker_placeholders
from backend.models import ActionItem, Bookmark, MeetingMeta, TranscriptSegment

logger = logging.getLogger("meetnote.doc_export")

_BOOKMARK_KIND_ZH = {"highlight": "重点", "todo": "待办", "question": "疑问"}
_XML_ILLEGAL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff]")

# Strip internal segment anchors like `[seg_0012]`, `` `[seg_0012]` ``, `` `[04:18] [seg_0012]` ``
_BACKTICK_TS_SEG_RE = re.compile(
    r"`(\[\d{1,2}:\d{2}(?::\d{2})?\])(?:\s*\[seg_\d+\])+`"
)
_BACKTICK_SEG_ONLY_RE = re.compile(r"`\s*\[seg_\d+\]\s*`")
_PAREN_SEG_RE = re.compile(r"[（(]\s*(?:`?\[seg_\d+\]`?[\s,，、]*)+\s*[）)]")
_BARE_SEG_RE = re.compile(r"\s*\[seg_\d+\]")
_INLINE_TOKEN_RE = re.compile(r"(\*\*[^*\n]+?\*\*|`[^`\n]+?`|\*[^*\n]+?\*)")

CHROME_CANDIDATES = [
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Chromium.app/Contents/MacOS/Chromium",
    "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
]


def _xml_safe(text: str) -> str:
    return xml_escape(_XML_ILLEGAL_RE.sub("", text or ""))


def strip_internal_anchors(text: str, speakers_map: Optional[dict[str, str]] = None) -> str:
    """
    Resolve any remaining {{spk:...}} placeholders and thoroughly strip internal `[seg_XXXX]`
    anchors while preserving human-readable `[MM:SS]` / `[HH:MM:SS]` timestamps and structure.
    """
    if not text:
        return ""
    out = resolve_speaker_placeholders(text, speakers_map or {})
    # Replace `[04:18] [seg_0012]` wrapped in backticks -> `[04:18]`
    out = _BACKTICK_TS_SEG_RE.sub(r"\1", out)
    # Remove backtick-wrapped `[seg_XXXX]`
    out = _BACKTICK_SEG_ONLY_RE.sub("", out)
    # Remove parenthesized segment anchors `([seg_0012])`
    out = _PAREN_SEG_RE.sub("", out)
    # Remove bare `[seg_0012]`
    out = _BARE_SEG_RE.sub("", out)
    # Remove accidental empty parentheses or trailing spaces per line
    cleaned_lines: list[str] = []
    for line in out.splitlines():
        line = re.sub(r"\s*[（(]\s*[）)]", "", line)
        # Preserve table pipe cells while cleaning redundant multi-spaces outside leading indent
        lead_len = len(line) - len(line.lstrip(" "))
        lead = line[:lead_len]
        body = line[lead_len:]
        body = re.sub(r"[ \t]{2,}", " ", body)
        body = re.sub(r"\s+([，。！？；：、）)\]])", r"\1", body)
        cleaned_lines.append((lead + body).rstrip())
    res = "\n".join(cleaned_lines)
    res = re.sub(r"\n{3,}", "\n\n", res)
    return res.strip()


# ---------------- Lightweight Markdown AST ----------------

@dataclass
class _MdBlock:
    kind: str  # h1, h2, h3, p, ul, ol, quote, hr, table
    text: str = ""
    items: list[tuple[str, Optional[bool]]] | None = None  # (text, checkbox_done_or_None)
    headers: list[str] | None = None
    rows: list[list[str]] | None = None


def _is_table_sep_line(line: str) -> bool:
    s = line.strip()
    if not (s.startswith("|") and s.endswith("|")):
        return False
    cells = [c.strip() for c in s[1:-1].split("|")]
    return bool(cells) and all(re.fullmatch(r":?-{2,}:?", c) for c in cells)


def _split_table_row(line: str) -> list[str]:
    s = line.strip()
    if s.startswith("|"):
        s = s[1:]
    if s.endswith("|"):
        s = s[:-1]
    return [c.strip() for c in s.split("|")]


def _parse_markdown_blocks(md: str) -> list[_MdBlock]:
    blocks: list[_MdBlock] = []
    lines = (md or "").splitlines()
    i = 0
    n = len(lines)

    while i < n:
        raw = lines[i]
        s = raw.strip()
        if not s:
            i += 1
            continue

        # Horizontal rule
        if re.fullmatch(r"[-*_]{3,}", s):
            blocks.append(_MdBlock(kind="hr"))
            i += 1
            continue

        # Headings
        m_h = re.match(r"^(#{1,4})\s+(.+)$", s)
        if m_h:
            lvl = min(3, len(m_h.group(1)))
            blocks.append(_MdBlock(kind=f"h{lvl}", text=m_h.group(2).strip()))
            i += 1
            continue

        # Blockquote
        if s.startswith(">"):
            q_lines: list[str] = []
            while i < n and lines[i].strip().startswith(">"):
                q_lines.append(re.sub(r"^>\s?", "", lines[i].strip()))
                i += 1
            blocks.append(_MdBlock(kind="quote", text="\n".join(q_lines).strip()))
            continue

        # Markdown Table
        if s.startswith("|") and i + 1 < n and _is_table_sep_line(lines[i + 1]):
            headers = _split_table_row(s)
            i += 2
            rows: list[list[str]] = []
            while i < n and lines[i].strip().startswith("|") and "|" in lines[i].strip()[1:]:
                row = _split_table_row(lines[i])
                if len(row) < len(headers):
                    row.extend([""] * (len(headers) - len(row)))
                rows.append(row[: len(headers)])
                i += 1
            blocks.append(_MdBlock(kind="table", headers=headers, rows=rows))
            continue

        # Unordered / task list
        if re.match(r"^[-*•]\s+", s):
            items: list[tuple[str, Optional[bool]]] = []
            while i < n and re.match(r"^[-*•]\s+", lines[i].strip()):
                item_txt = re.sub(r"^[-*•]\s+", "", lines[i].strip())
                m_chk = re.match(r"^\[([ xX])\]\s*(.*)$", item_txt)
                if m_chk:
                    items.append((m_chk.group(2).strip(), m_chk.group(1).lower() == "x"))
                else:
                    items.append((item_txt, None))
                i += 1
            blocks.append(_MdBlock(kind="ul", items=items))
            continue

        # Ordered list
        if re.match(r"^\d+\.\s+", s):
            items = []
            while i < n and re.match(r"^\d+\.\s+", lines[i].strip()):
                item_txt = re.sub(r"^\d+\.\s+", "", lines[i].strip())
                items.append((item_txt, None))
                i += 1
            blocks.append(_MdBlock(kind="ol", items=items))
            continue

        # Paragraph (collect contiguous plain lines)
        p_lines = [s]
        i += 1
        while i < n:
            nxt = lines[i].strip()
            if (
                not nxt
                or re.fullmatch(r"[-*_]{3,}", nxt)
                or re.match(r"^#{1,4}\s+", nxt)
                or nxt.startswith(">")
                or re.match(r"^[-*•]\s+", nxt)
                or re.match(r"^\d+\.\s+", nxt)
                or (nxt.startswith("|") and i + 1 < n and _is_table_sep_line(lines[i + 1]))
            ):
                break
            p_lines.append(nxt)
            i += 1
        blocks.append(_MdBlock(kind="p", text=" ".join(p_lines)))

    return blocks


def _strip_inline_md(text: str) -> str:
    """Convert inline Markdown (**bold**, *italic*, `code`) into clean plain text."""
    out = re.sub(r"\*\*([^*\n]+?)\*\*", r"\1", text or "")
    out = re.sub(r"`([^`\n]+?)`", r"\1", out)
    out = re.sub(r"\*([^*\n]+?)\*", r"\1", out)
    return out


def _render_inline_html(text: str) -> str:
    parts: list[str] = []
    pos = 0
    for m in _INLINE_TOKEN_RE.finditer(text or ""):
        if m.start() > pos:
            parts.append(html.escape(text[pos : m.start()]))
        tok = m.group(0)
        if tok.startswith("**") and tok.endswith("**"):
            parts.append(f'<strong style="font-weight:600;color:#111827;">{html.escape(tok[2:-2])}</strong>')
        elif tok.startswith("`") and tok.endswith("`"):
            parts.append(
                f'<code style="font-family:Menlo,Consolas,monospace;font-size:0.9em;'
                f'background:#f1f5f9;color:#0f172a;padding:1px 5px;border-radius:4px;">'
                f"{html.escape(tok[1:-1])}</code>"
            )
        elif tok.startswith("*") and tok.endswith("*"):
            parts.append(f"<em>{html.escape(tok[1:-1])}</em>")
        else:
            parts.append(html.escape(tok))
        pos = m.end()
    if pos < len(text or ""):
        parts.append(html.escape((text or "")[pos:]))
    return "".join(parts)


def _split_inline_runs(text: str) -> list[tuple[str, bool, bool, bool]]:
    """Parse inline Markdown into list of (text, bold, italic, code) tuples for OOXML runs."""
    runs: list[tuple[str, bool, bool, bool]] = []
    pos = 0
    for m in _INLINE_TOKEN_RE.finditer(text or ""):
        if m.start() > pos:
            runs.append((text[pos : m.start()], False, False, False))
        tok = m.group(0)
        if tok.startswith("**") and tok.endswith("**"):
            runs.append((tok[2:-2], True, False, False))
        elif tok.startswith("`") and tok.endswith("`"):
            runs.append((tok[1:-1], False, False, True))
        elif tok.startswith("*") and tok.endswith("*"):
            runs.append((tok[1:-1], False, True, False))
        else:
            runs.append((tok, False, False, False))
        pos = m.end()
    if pos < len(text or ""):
        runs.append(((text or "")[pos:], False, False, False))
    return runs or [("", False, False, False)]


# ---------------- Clean Copy / Export (Plain Text, Clean Markdown, Rich HTML) ----------------

def _build_clean_markdown_doc(
    meta: MeetingMeta,
    summary_md: str,
    segments: list[TranscriptSegment],
    action_items: list[ActionItem],
    bookmarks: list[Bookmark],
    scope: Literal["summary", "transcript", "both"],
) -> str:
    dur_str = format_ms_mmss(int((meta.duration_seconds or 0.0) * 1000))
    speakers_str = "、".join(meta.speakers.values()) if meta.speakers else "无"
    tags_str = "、".join(meta.tags) if meta.tags else ""

    lines: list[str] = [f"# {meta.title}", ""]
    meta_parts = [f"时间：{meta.created_at}", f"时长：{dur_str}", f"参会人：{speakers_str}"]
    if tags_str:
        meta_parts.append(f"标签：{tags_str}")
    lines.append(f"> {' ｜ '.join(meta_parts)}")
    lines.append("")

    if scope in ("summary", "both"):
        clean_sum = strip_internal_anchors(summary_md, meta.speakers)
        if clean_sum:
            lines.append(clean_sum)
            lines.append("")
        elif not action_items:
            lines.append("（暂无会议纪要）")
            lines.append("")

        if action_items:
            lines.append("## 待办清单")
            lines.append("")
            for a in action_items:
                chk = "x" if a.done else " "
                ts = format_ms_mmss(a.timestamp_ms)
                extra_bits = [f"负责人：{a.assignee_name or '待明确'}"]
                if a.due_date and a.due_date != "待明确":
                    extra_bits.append(f"截止：{a.due_date}")
                if a.timestamp_ms > 0:
                    extra_bits.append(f"[{ts}]")
                lines.append(f"- [{chk}] {strip_internal_anchors(a.text, meta.speakers)}（{'，'.join(extra_bits)}）")
            lines.append("")

        if bookmarks:
            lines.append("## 会中书签")
            lines.append("")
            for bm in bookmarks:
                ts = format_ms_mmss(bm.timestamp_ms)
                kl = _BOOKMARK_KIND_ZH.get(bm.kind, bm.kind)
                lines.append(f"- [{ts}] **【{kl}】** {bm.note or '重点标记'}")
            lines.append("")

    if scope in ("transcript", "both"):
        if scope == "both":
            lines.extend(["---", "", "## 完整发言逐字稿", ""])
        else:
            lines.extend(["## 发言逐字稿", ""])
        if segments:
            for seg in segments:
                ts = format_ms_mmss(seg.begin_ms)
                lines.append(f"**[{ts}] {seg.speaker_name}**：{seg.text}")
                lines.append("")
        else:
            lines.append("（暂无逐字稿内容）")
            lines.append("")

    return "\n".join(lines).strip() + "\n"


def _markdown_to_plain_text(clean_md: str) -> str:
    blocks = _parse_markdown_blocks(clean_md)
    out: list[str] = []
    for blk in blocks:
        if blk.kind == "h1":
            out.append(f"【{_strip_inline_md(blk.text)}】")
            out.append("")
        elif blk.kind == "h2":
            out.append(f"【{_strip_inline_md(blk.text)}】")
        elif blk.kind == "h3":
            out.append(f"▸ {_strip_inline_md(blk.text)}")
        elif blk.kind == "quote":
            for ql in blk.text.splitlines():
                out.append(_strip_inline_md(ql))
            out.append("")
        elif blk.kind == "hr":
            out.append("──────────")
        elif blk.kind == "ul" and blk.items:
            for txt, done in blk.items:
                clean = _strip_inline_md(txt)
                if done is True:
                    out.append(f"☑ {clean}")
                elif done is False:
                    out.append(f"☐ {clean}")
                else:
                    out.append(f"• {clean}")
            out.append("")
        elif blk.kind == "ol" and blk.items:
            for idx, (txt, _) in enumerate(blk.items, start=1):
                out.append(f"{idx}. {_strip_inline_md(txt)}")
            out.append("")
        elif blk.kind == "table" and blk.headers:
            hdrs = [_strip_inline_md(h) for h in blk.headers]
            for row in blk.rows or []:
                cells = [_strip_inline_md(c) for c in row]
                if not any(cells):
                    continue
                first = cells[0]
                rest = [
                    f"{h}：{c}"
                    for h, c in zip(hdrs[1:], cells[1:])
                    if c and c != "-"
                ]
                if rest:
                    out.append(f"• {first}（{' ｜ '.join(rest)}）")
                else:
                    out.append(f"• {first}")
            out.append("")
        elif blk.kind == "p":
            out.append(_strip_inline_md(blk.text))
            out.append("")

    txt = "\n".join(out)
    txt = re.sub(r"\n{3,}", "\n\n", txt).strip()
    return txt


def _markdown_to_rich_html(clean_md: str) -> str:
    blocks = _parse_markdown_blocks(clean_md)
    parts: list[str] = [
        '<div style="font-family:-apple-system,BlinkMacSystemFont,\'PingFang SC\',\'Microsoft YaHei\',sans-serif;'
        'font-size:14px;line-height:1.7;color:#1f2937;">'
    ]
    for blk in blocks:
        if blk.kind == "h1":
            parts.append(
                f'<h1 style="font-size:20px;font-weight:700;color:#111827;margin:0 0 10px 0;'
                f'padding-bottom:6px;border-bottom:2px solid #e2e8f0;">{_render_inline_html(blk.text)}</h1>'
            )
        elif blk.kind == "h2":
            parts.append(
                f'<h2 style="font-size:16px;font-weight:700;color:#1e3a8a;margin:18px 0 8px 0;">'
                f"{_render_inline_html(blk.text)}</h2>"
            )
        elif blk.kind == "h3":
            parts.append(
                f'<h3 style="font-size:14.5px;font-weight:600;color:#334155;margin:14px 0 6px 0;">'
                f"{_render_inline_html(blk.text)}</h3>"
            )
        elif blk.kind == "quote":
            q_html = "<br/>".join(_render_inline_html(ql) for ql in blk.text.splitlines())
            parts.append(
                f'<blockquote style="margin:8px 0 14px 0;padding:8px 12px;background:#f8fafc;'
                f'border-left:3px solid #2563eb;color:#475569;font-size:13px;">{q_html}</blockquote>'
            )
        elif blk.kind == "hr":
            parts.append('<hr style="border:none;border-top:1px solid #e2e8f0;margin:16px 0;"/>')
        elif blk.kind == "ul" and blk.items:
            parts.append('<ul style="margin:6px 0 12px 0;padding-left:20px;">')
            for txt, done in blk.items:
                prefix = ""
                if done is True:
                    prefix = '<span style="color:#15803d;font-weight:700;margin-right:6px;">☑</span>'
                elif done is False:
                    prefix = '<span style="color:#64748b;margin-right:6px;">☐</span>'
                style_li = "list-style:none;margin-left:-16px;margin-bottom:5px;" if done is not None else "margin-bottom:5px;"
                parts.append(f'<li style="{style_li}">{prefix}{_render_inline_html(txt)}</li>')
            parts.append("</ul>")
        elif blk.kind == "ol" and blk.items:
            parts.append('<ol style="margin:6px 0 12px 0;padding-left:22px;">')
            for txt, _ in blk.items:
                parts.append(f'<li style="margin-bottom:5px;">{_render_inline_html(txt)}</li>')
            parts.append("</ol>")
        elif blk.kind == "table" and blk.headers:
            parts.append(
                '<table style="border-collapse:collapse;width:100%;margin:10px 0 14px 0;font-size:13px;">'
                "<thead><tr>"
            )
            for h in blk.headers:
                parts.append(
                    f'<th style="background:#f1f5f9;border:1px solid #cbd5e1;padding:7px 10px;'
                    f'text-align:left;font-weight:600;color:#1e293b;">{_render_inline_html(h)}</th>'
                )
            parts.append("</tr></thead><tbody>")
            for row in blk.rows or []:
                parts.append("<tr>")
                for c in row:
                    parts.append(
                        f'<td style="border:1px solid #cbd5e1;padding:6px 10px;vertical-align:top;">'
                        f"{_render_inline_html(c)}</td>"
                    )
                parts.append("</tr>")
            parts.append("</tbody></table>")
        elif blk.kind == "p":
            parts.append(f'<p style="margin:6px 0 10px 0;">{_render_inline_html(blk.text)}</p>')
    parts.append("</div>")
    return "".join(parts)


def build_clean_exports(
    meta: MeetingMeta,
    summary_md: str,
    segments: list[TranscriptSegment],
    action_items: list[ActionItem],
    bookmarks: list[Bookmark],
    scope: Literal["summary", "transcript", "both"] = "summary",
) -> dict[str, str]:
    """
    Build clean, anchor-free export payloads for one-click copy:
    - plain_text: WeChat / IM friendly plain text without Markdown symbols or [seg_XXXX]
    - clean_markdown: readable Markdown without [seg_XXXX]
    - rich_html: inline-styled semantic HTML for Feishu / Word / Mail clipboard paste
    """
    use_scope: Literal["summary", "transcript", "both"] = (
        scope if scope in ("summary", "transcript", "both") else "summary"
    )
    clean_md = _build_clean_markdown_doc(meta, summary_md, segments, action_items, bookmarks, use_scope)
    plain_text = _markdown_to_plain_text(clean_md)
    rich_html = _markdown_to_rich_html(clean_md)
    return {
        "plain_text": plain_text,
        "clean_markdown": clean_md,
        "rich_html": rich_html,
    }


# ---------------- SRT & VTT Subtitles ----------------

def _format_subtitle_ts(ms: int, sep: str) -> str:
    total_ms = max(0, int(ms))
    hours = total_ms // 3_600_000
    rem = total_ms % 3_600_000
    mins = rem // 60_000
    rem %= 60_000
    secs = rem // 1_000
    millis = rem % 1_000
    return f"{hours:02d}:{mins:02d}:{secs:02d}{sep}{millis:03d}"


def render_srt(segments: list[TranscriptSegment]) -> str:
    """Render standard SubRip (.srt) subtitles with HH:MM:SS,mmm timestamps and [Speaker] prefix."""
    cues: list[str] = []
    for idx, seg in enumerate(segments, start=1):
        b_ms = max(0, int(seg.begin_ms))
        e_ms = max(b_ms + 500, int(seg.end_ms))
        start_s = _format_subtitle_ts(b_ms, ",")
        end_s = _format_subtitle_ts(e_ms, ",")
        text = re.sub(r"\s+", " ", (seg.text or "").strip())
        speaker = (seg.speaker_name or seg.speaker_id or "发言人").strip()
        cues.append(f"{idx}\n{start_s} --> {end_s}\n[{speaker}] {text}")
    return ("\n\n".join(cues) + "\n") if cues else ""


def render_vtt(segments: list[TranscriptSegment]) -> str:
    """Render standard WebVTT (.vtt) subtitles with HH:MM:SS.mmm timestamps and [Speaker] prefix."""
    cues: list[str] = ["WEBVTT"]
    for idx, seg in enumerate(segments, start=1):
        b_ms = max(0, int(seg.begin_ms))
        e_ms = max(b_ms + 500, int(seg.end_ms))
        start_s = _format_subtitle_ts(b_ms, ".")
        end_s = _format_subtitle_ts(e_ms, ".")
        text = re.sub(r"\s+", " ", (seg.text or "").strip())
        speaker = (seg.speaker_name or seg.speaker_id or "发言人").strip()
        cues.append(f"{idx}\n{start_s} --> {end_s}\n[{speaker}] {text}")
    return "\n\n".join(cues) + "\n"


# ---------------- Standalone Pure Audio (.m4a) ----------------

async def ensure_downloadable_audio(
    meeting_dir: Path,
    force_audio_m4a: bool = False,
    output_path: Optional[Path] = None,
    on_proc: Optional[ProcCallback] = None,
) -> Path:
    """
    Guarantee a standalone playable `.m4a` audio file:
    1. Reuse existing `audio.m4a` (or `mixed.m4a` when `force_audio_m4a=False`).
    2. Otherwise stream-copy audio from `recording.mp4` (`ffmpeg -vn -c:a copy`) in milliseconds,
       or mix dual tracks (`remote` + `mic`), or convert single track / `raw_video.mp4`.
    When `output_path` is provided (used by read-only `GET/HEAD /download/audio`), newly extracted
    audio is written to `output_path` without modifying `meeting_dir`!
    Verifies output with `ffprobe` before atomically committing the target file.
    """
    audio_m4a = meeting_dir / "audio.m4a"
    mixed_m4a = meeting_dir / "mixed.m4a"
    target_m4a = output_path if output_path is not None else audio_m4a

    if audio_m4a.exists() and audio_m4a.stat().st_size > 128:
        pr = await probe_media(audio_m4a, on_proc=on_proc)
        if pr.get("has_audio"):
            return audio_m4a

    if not force_audio_m4a and mixed_m4a.exists() and mixed_m4a.stat().st_size > 128:
        pr = await probe_media(mixed_m4a, on_proc=on_proc)
        if pr.get("has_audio"):
            return mixed_m4a

    target_m4a.parent.mkdir(parents=True, exist_ok=True)
    tmp_m4a = target_m4a.with_name(f"{target_m4a.stem}.extract.{uuid.uuid4().hex[:8]}.tmp.m4a")
    try:
        # Priority A: Copy/remux from existing mixed.m4a when force_audio_m4a=True
        if force_audio_m4a and mixed_m4a.exists() and mixed_m4a.stat().st_size > 128:
            pr = await probe_media(mixed_m4a, on_proc=on_proc)
            if pr.get("has_audio"):
                shutil.copy2(mixed_m4a, tmp_m4a)
                tmp_m4a.replace(target_m4a)
                return target_m4a

        # Priority B: Fast zero-reencode extract from recording.mp4 (or raw_video.mp4)
        for v_cand in (meeting_dir / "recording.mp4", meeting_dir / "raw_video.mp4"):
            if not v_cand.exists() or v_cand.stat().st_size <= 256:
                continue
            v_probe = await probe_media(v_cand, on_proc=on_proc)
            if not v_probe.get("has_audio"):
                continue
            acodec = (v_probe.get("audio_codec") or "").lower()
            if acodec == "aac":
                cmd = [
                    "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                    "-i", str(v_cand),
                    "-vn", "-c:a", "copy",
                    "-movflags", "+faststart",
                    str(tmp_m4a),
                ]
                rc, _, _ = await run_subprocess(cmd, on_proc=on_proc, timeout=60.0)
                if rc == 0 and tmp_m4a.exists() and tmp_m4a.stat().st_size > 128:
                    pr = await probe_media(tmp_m4a, on_proc=on_proc)
                    if pr.get("has_audio"):
                        tmp_m4a.replace(target_m4a)
                        return target_m4a
            # Fallback transcode to clean AAC
            aac_codec = default_aac_codec()
            cmd_enc = [
                "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                "-i", str(v_cand),
                "-vn", "-c:a", aac_codec, "-b:a", "64k", "-ac", "1", "-ar", "24000",
                "-movflags", "+faststart",
                str(tmp_m4a),
            ]
            rc, _, err = await run_subprocess(cmd_enc, on_proc=on_proc, timeout=180.0)
            if rc != 0 and aac_codec != "aac":
                cmd_fb = [c if c != aac_codec else "aac" for c in cmd_enc]
                rc, _, err = await run_subprocess(cmd_fb, on_proc=on_proc, timeout=180.0)
            if rc != 0:
                raise RuntimeError(f"提取纯音频失败: {err.decode('utf-8', errors='ignore')[:240]}")
            pr = await probe_media(tmp_m4a, on_proc=on_proc)
            if pr.get("has_audio"):
                tmp_m4a.replace(target_m4a)
                return target_m4a

        # Priority C: Mix dual tracks (remote + mic) or convert single track
        tracks = find_track_files(meeting_dir)
        remote_p = tracks["remote"]
        mic_p = tracks["mic"]
        if remote_p and mic_p:
            aac_codec = default_aac_codec()
            cmd = [
                "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                "-i", str(remote_p), "-i", str(mic_p),
                "-filter_complex",
                "[0:a]aresample=24000,highpass=f=80[r];[1:a]aresample=24000,highpass=f=80[m];"
                "[r][m]amix=inputs=2:duration=longest:normalize=0,alimiter=limit=0.95[aout]",
                "-map", "[aout]",
                "-c:a", aac_codec, "-b:a", "64k", "-ac", "1", "-ar", "24000",
                "-movflags", "+faststart",
                str(tmp_m4a),
            ]
            rc, _, err = await run_subprocess(cmd, on_proc=on_proc, timeout=180.0)
            if rc != 0 and aac_codec != "aac":
                cmd_fb = [c if c != aac_codec else "aac" for c in cmd]
                rc, _, err = await run_subprocess(cmd_fb, on_proc=on_proc, timeout=180.0)
            if rc != 0:
                raise RuntimeError(f"双轨混音导出失败: {err.decode('utf-8', errors='ignore')[:240]}")
            pr = await probe_media(tmp_m4a, on_proc=on_proc)
            if pr.get("has_audio"):
                tmp_m4a.replace(target_m4a)
                return target_m4a

        single = remote_p or mic_p
        if single and single.exists():
            aac_codec = default_aac_codec()
            if single.suffix.lower() == ".m4a":
                cmd = [
                    "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                    "-i", str(single),
                    "-vn", "-c:a", "copy",
                    "-movflags", "+faststart",
                    str(tmp_m4a),
                ]
            else:
                cmd = [
                    "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                    "-i", str(single),
                    "-vn", "-c:a", aac_codec, "-b:a", "64k", "-ac", "1", "-ar", "24000",
                    "-movflags", "+faststart",
                    str(tmp_m4a),
                ]
            rc, _, err = await run_subprocess(cmd, on_proc=on_proc, timeout=120.0)
            if rc != 0 and aac_codec != "aac" and aac_codec in cmd:
                cmd_fb = [c if c != aac_codec else "aac" for c in cmd]
                rc, _, err = await run_subprocess(cmd_fb, on_proc=on_proc, timeout=120.0)
            if rc != 0:
                raise RuntimeError(f"单轨音频导出失败: {err.decode('utf-8', errors='ignore')[:240]}")
            pr = await probe_media(tmp_m4a, on_proc=on_proc)
            if pr.get("has_audio"):
                tmp_m4a.replace(target_m4a)
                return target_m4a

        raise FileNotFoundError("暂无可下载或可提取的音频文件")
    finally:
        if tmp_m4a.exists():
            try:
                tmp_m4a.unlink()
            except Exception:
                pass


# ---------------- Zero-Dependency Native OOXML Word (.docx) ----------------

_DOCX_CONTENT_TYPES = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
  <Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
  <Default Extension="xml" ContentType="application/xml"/>
  <Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>
  <Override PartName="/word/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.styles+xml"/>
  <Override PartName="/word/settings.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.settings+xml"/>
  <Override PartName="/docProps/core.xml" ContentType="application/vnd.openxmlformats-package.core-properties+xml"/>
  <Override PartName="/docProps/app.xml" ContentType="application/vnd.openxmlformats-officedocument.extended-properties+xml"/>
</Types>
"""

_DOCX_ROOT_RELS = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
  <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>
  <Relationship Id="rId2" Type="http://schemas.openxmlformats.org/package/2006/relationships/metadata/core-properties" Target="docProps/core.xml"/>
  <Relationship Id="rId3" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/extended-properties" Target="docProps/app.xml"/>
</Relationships>
"""

_DOCX_DOC_RELS = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
  <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>
  <Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/settings" Target="settings.xml"/>
</Relationships>
"""

_DOCX_SETTINGS_XML = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<w:settings xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">
  <w:defaultTabStop w:val="420"/>
  <w:characterSpacingControl w:val="doNotCompress"/>
</w:settings>
"""

_DOCX_STYLES_XML = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<w:styles xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">
  <w:docDefaults>
    <w:rPrDefault>
      <w:rPr>
        <w:rFonts w:ascii="PingFang SC" w:hAnsi="PingFang SC" w:eastAsia="PingFang SC" w:cs="Microsoft YaHei"/>
        <w:color w:val="1F2937"/>
        <w:sz w:val="21"/>
        <w:szCs w:val="21"/>
        <w:lang w:val="en-US" w:eastAsia="zh-CN"/>
      </w:rPr>
    </w:rPrDefault>
    <w:pPrDefault>
      <w:pPr>
        <w:spacing w:after="100" w:line="320" w:lineRule="auto"/>
      </w:pPr>
    </w:pPrDefault>
  </w:docDefaults>
  <w:style w:type="paragraph" w:default="1" w:styleId="Normal">
    <w:name w:val="Normal"/>
    <w:qFormat/>
  </w:style>
  <w:style w:type="paragraph" w:styleId="TitleDoc">
    <w:name w:val="Title"/>
    <w:basedOn w:val="Normal"/>
    <w:pPr>
      <w:keepNext/>
      <w:spacing w:before="0" w:after="140" w:line="280" w:lineRule="auto"/>
    </w:pPr>
    <w:rPr>
      <w:b/>
      <w:color w:val="0F172A"/>
      <w:sz w:val="40"/>
      <w:szCs w:val="40"/>
    </w:rPr>
  </w:style>
  <w:style w:type="paragraph" w:styleId="Heading1">
    <w:name w:val="heading 1"/>
    <w:basedOn w:val="Normal"/>
    <w:next w:val="Normal"/>
    <w:qFormat/>
    <w:pPr>
      <w:keepNext/>
      <w:pBdr>
        <w:bottom w:val="single" w:sz="6" w:space="4" w:color="CBD5E1"/>
      </w:pBdr>
      <w:spacing w:before="280" w:after="120" w:line="280" w:lineRule="auto"/>
      <w:outlineLvl w:val="0"/>
    </w:pPr>
    <w:rPr>
      <w:b/>
      <w:color w:val="1E3A8A"/>
      <w:sz w:val="30"/>
      <w:szCs w:val="30"/>
    </w:rPr>
  </w:style>
  <w:style w:type="paragraph" w:styleId="Heading2">
    <w:name w:val="heading 2"/>
    <w:basedOn w:val="Normal"/>
    <w:next w:val="Normal"/>
    <w:qFormat/>
    <w:pPr>
      <w:keepNext/>
      <w:spacing w:before="240" w:after="100" w:line="280" w:lineRule="auto"/>
      <w:outlineLvl w:val="1"/>
    </w:pPr>
    <w:rPr>
      <w:b/>
      <w:color w:val="1E40AF"/>
      <w:sz w:val="26"/>
      <w:szCs w:val="26"/>
    </w:rPr>
  </w:style>
  <w:style w:type="paragraph" w:styleId="Heading3">
    <w:name w:val="heading 3"/>
    <w:basedOn w:val="Normal"/>
    <w:next w:val="Normal"/>
    <w:qFormat/>
    <w:pPr>
      <w:keepNext/>
      <w:spacing w:before="180" w:after="80" w:line="280" w:lineRule="auto"/>
      <w:outlineLvl w:val="2"/>
    </w:pPr>
    <w:rPr>
      <w:b/>
      <w:color w:val="334155"/>
      <w:sz w:val="23"/>
      <w:szCs w:val="23"/>
    </w:rPr>
  </w:style>
</w:styles>
"""


def _w_run(
    text: str,
    bold: bool = False,
    italic: bool = False,
    code: bool = False,
    color: Optional[str] = None,
    sz: Optional[int] = None,
) -> str:
    rpr_parts: list[str] = []
    if code:
        rpr_parts.append(
            '<w:rFonts w:ascii="Menlo" w:hAnsi="Menlo" w:eastAsia="PingFang SC" w:cs="Consolas"/>'
        )
        rpr_parts.append('<w:shd w:val="clear" w:color="auto" w:fill="F1F5F9"/>')
        rpr_parts.append(f'<w:color w:val="{color or "0F172A"}"/>')
        rpr_parts.append(f'<w:sz w:val="{sz or 19}"/>')
        rpr_parts.append(f'<w:szCs w:val="{sz or 19}"/>')
    else:
        if bold:
            rpr_parts.append("<w:b/>")
        if italic:
            rpr_parts.append("<w:i/>")
        if color:
            rpr_parts.append(f'<w:color w:val="{color}"/>')
        if sz:
            rpr_parts.append(f'<w:sz w:val="{sz}"/><w:szCs w:val="{sz}"/>')
    rpr = f"<w:rPr>{''.join(rpr_parts)}</w:rPr>" if rpr_parts else ""
    return f'<w:r>{rpr}<w:t xml:space="preserve">{_xml_safe(text)}</w:t></w:r>'


def _w_inline_runs(text: str, base_color: Optional[str] = None, sz: Optional[int] = None) -> str:
    return "".join(
        _w_run(t, bold=b, italic=it, code=cd, color=base_color, sz=sz)
        for t, b, it, cd in _split_inline_runs(text)
    )


def _w_para(
    runs_xml: str,
    style: Optional[str] = None,
    ppr_extra: str = "",
) -> str:
    ppr_items: list[str] = []
    if style:
        ppr_items.append(f'<w:pStyle w:val="{style}"/>')
    if ppr_extra:
        ppr_items.append(ppr_extra)
    ppr = f"<w:pPr>{''.join(ppr_items)}</w:pPr>" if ppr_items else ""
    return f"<w:p>{ppr}{runs_xml}</w:p>"


def _w_table(
    headers: list[str],
    rows: list[list[str]],
    col_widths_dxa: Optional[list[int]] = None,
    header_fill: str = "EEF2F7",
) -> str:
    ncols = max(1, len(headers))
    total_w = 9026  # A4 (11906) - 2 * 1440 margins
    if not col_widths_dxa or len(col_widths_dxa) != ncols:
        each = total_w // ncols
        widths = [each] * ncols
        widths[-1] += total_w - sum(widths)
    else:
        widths = col_widths_dxa

    grid_xml = "".join(f'<w:gridCol w:w="{w}"/>' for w in widths)
    tbl_pr = (
        "<w:tblPr>"
        f'<w:tblW w:w="{total_w}" w:type="dxa"/>'
        "<w:tblBorders>"
        '<w:top w:val="single" w:sz="4" w:space="0" w:color="CBD5E1"/>'
        '<w:left w:val="single" w:sz="4" w:space="0" w:color="CBD5E1"/>'
        '<w:bottom w:val="single" w:sz="4" w:space="0" w:color="CBD5E1"/>'
        '<w:right w:val="single" w:sz="4" w:space="0" w:color="CBD5E1"/>'
        '<w:insideH w:val="single" w:sz="4" w:space="0" w:color="E2E8F0"/>'
        '<w:insideV w:val="single" w:sz="4" w:space="0" w:color="E2E8F0"/>'
        "</w:tblBorders>"
        "<w:tblCellMar>"
        '<w:top w:w="90" w:type="dxa"/>'
        '<w:left w:w="130" w:type="dxa"/>'
        '<w:bottom w:w="90" w:type="dxa"/>'
        '<w:right w:w="130" w:type="dxa"/>'
        "</w:tblCellMar>"
        "</w:tblPr>"
    )

    def _cell(content_xml: str, width: int, fill: Optional[str] = None) -> str:
        shd = f'<w:shd w:val="clear" w:color="auto" w:fill="{fill}"/>' if fill else ""
        return (
            f'<w:tc><w:tcPr><w:tcW w:w="{width}" w:type="dxa"/>{shd}'
            f'<w:vAlign w:val="center"/></w:tcPr>{content_xml}</w:tc>'
        )

    tr_list: list[str] = []
    # Header row
    h_cells = "".join(
        _cell(
            _w_para(
                _w_run(_strip_inline_md(h), bold=True, color="1E293B", sz=19),
                ppr_extra='<w:spacing w:before="20" w:after="20" w:line="260" w:lineRule="auto"/>',
            ),
            widths[idx],
            fill=header_fill,
        )
        for idx, h in enumerate(headers)
    )
    tr_list.append(f"<w:tr><w:trPr><w:tblHeader/><w:cantSplit/></w:trPr>{h_cells}</w:tr>")

    # Data rows
    for r_idx, row in enumerate(rows):
        padded = list(row[:ncols]) + [""] * max(0, ncols - len(row))
        zebra = "F8FAFC" if (r_idx % 2 == 1) else None
        r_cells: list[str] = []
        for idx, val in enumerate(padded):
            if val == "☑":
                p_xml = _w_para(
                    _w_run("☑", bold=True, color="15803D", sz=21),
                    ppr_extra='<w:jc w:val="center"/><w:spacing w:before="20" w:after="20"/>',
                )
            elif val == "☐":
                p_xml = _w_para(
                    _w_run("☐", bold=False, color="64748B", sz=21),
                    ppr_extra='<w:jc w:val="center"/><w:spacing w:before="20" w:after="20"/>',
                )
            else:
                p_xml = _w_para(
                    _w_inline_runs(val, sz=19),
                    ppr_extra='<w:spacing w:before="20" w:after="20" w:line="260" w:lineRule="auto"/>',
                )
            r_cells.append(_cell(p_xml, widths[idx], fill=zebra))
        tr_list.append(f"<w:tr><w:trPr><w:cantSplit/></w:trPr>{''.join(r_cells)}</w:tr>")

    return f"<w:tbl>{tbl_pr}<w:tblGrid>{grid_xml}</w:tblGrid>{''.join(tr_list)}</w:tbl>"


def generate_docx(
    meta: MeetingMeta,
    summary_md: str,
    segments: list[TranscriptSegment],
    action_items: list[ActionItem],
    bookmarks: list[Bookmark],
    out_path: Path,
) -> Path:
    """
    Generate a 100% standards-compliant OOXML Word `.docx` document using Python stdlib `zipfile` only.
    Features PingFang SC / Microsoft YaHei typography, cover metadata card, styled H1/H2/H3,
    bordered action-items table with ☑/☐ checkboxes, bookmarks, and appendix full transcript.
    """
    out_path.parent.mkdir(parents=True, exist_ok=True)
    dur_str = format_ms_mmss(int((meta.duration_seconds or 0.0) * 1000))
    speakers_str = "、".join(meta.speakers.values()) if meta.speakers else "无"
    tags_str = "、".join(meta.tags) if meta.tags else "无"

    body_parts: list[str] = []

    # Cover Title
    body_parts.append(_w_para(_w_run(meta.title or "会议纪要", bold=True, color="0F172A", sz=40), style="TitleDoc"))

    # Cover Metadata Card (shaded paragraph with left blue accent bar)
    card_ppr = (
        '<w:shd w:val="clear" w:color="auto" w:fill="F4F7FB"/>'
        "<w:pBdr>"
        '<w:left w:val="single" w:sz="24" w:space="12" w:color="2563EB"/>'
        '<w:top w:val="single" w:sz="4" w:space="6" w:color="E2E8F0"/>'
        '<w:right w:val="single" w:sz="4" w:space="8" w:color="E2E8F0"/>'
        '<w:bottom w:val="single" w:sz="4" w:space="6" w:color="E2E8F0"/>'
        "</w:pBdr>"
        '<w:ind w:left="140" w:right="120"/>'
        '<w:spacing w:before="40" w:after="200" w:line="320" w:lineRule="auto"/>'
    )
    meta_runs = (
        _w_run("录制时间：", bold=True, color="334155", sz=19)
        + _w_run(f"{meta.created_at}    ", color="475569", sz=19)
        + _w_run("会议时长：", bold=True, color="334155", sz=19)
        + _w_run(f"{dur_str}", color="475569", sz=19)
        + "<w:r><w:br/></w:r>"
        + _w_run("参会发言人：", bold=True, color="334155", sz=19)
        + _w_run(speakers_str, color="475569", sz=19)
    )
    if meta.tags:
        meta_runs += (
            "<w:r><w:br/></w:r>"
            + _w_run("会议标签：", bold=True, color="334155", sz=19)
            + _w_run(tags_str, color="475569", sz=19)
        )
    body_parts.append(_w_para(meta_runs, ppr_extra=card_ppr))

    # Summary Markdown Body
    clean_sum = strip_internal_anchors(summary_md, meta.speakers)
    if clean_sum:
        for blk in _parse_markdown_blocks(clean_sum):
            if blk.kind == "h1":
                body_parts.append(_w_para(_w_run(_strip_inline_md(blk.text), bold=True), style="Heading1"))
            elif blk.kind == "h2":
                body_parts.append(_w_para(_w_run(_strip_inline_md(blk.text), bold=True), style="Heading2"))
            elif blk.kind == "h3":
                body_parts.append(_w_para(_w_run(_strip_inline_md(blk.text), bold=True), style="Heading3"))
            elif blk.kind == "quote":
                q_ppr = (
                    '<w:shd w:val="clear" w:color="auto" w:fill="F8FAFC"/>'
                    '<w:pBdr><w:left w:val="single" w:sz="16" w:space="10" w:color="94A3B8"/></w:pBdr>'
                    '<w:ind w:left="160"/>'
                )
                body_parts.append(_w_para(_w_inline_runs(blk.text, base_color="475569", sz=20), ppr_extra=q_ppr))
            elif blk.kind == "hr":
                body_parts.append(
                    _w_para(
                        "",
                        ppr_extra='<w:pBdr><w:bottom w:val="single" w:sz="4" w:space="4" w:color="E2E8F0"/></w:pBdr>'
                        '<w:spacing w:before="100" w:after="100"/>',
                    )
                )
            elif blk.kind == "ul" and blk.items:
                for txt, done in blk.items:
                    if done is True:
                        bullet = _w_run("☑ ", bold=True, color="15803D")
                    elif done is False:
                        bullet = _w_run("☐ ", color="64748B")
                    else:
                        bullet = _w_run("• ", bold=True, color="2563EB")
                    body_parts.append(
                        _w_para(
                            bullet + _w_inline_runs(txt),
                            ppr_extra='<w:ind w:left="360" w:hanging="180"/>'
                            '<w:spacing w:after="70" w:line="310" w:lineRule="auto"/>',
                        )
                    )
            elif blk.kind == "ol" and blk.items:
                for idx, (txt, _) in enumerate(blk.items, start=1):
                    body_parts.append(
                        _w_para(
                            _w_run(f"{idx}. ", bold=True, color="2563EB") + _w_inline_runs(txt),
                            ppr_extra='<w:ind w:left="360" w:hanging="220"/>'
                            '<w:spacing w:after="70" w:line="310" w:lineRule="auto"/>',
                        )
                    )
            elif blk.kind == "table" and blk.headers:
                body_parts.append(_w_table(blk.headers, blk.rows or []))
                body_parts.append(_w_para("", ppr_extra='<w:spacing w:before="0" w:after="80"/>'))
            elif blk.kind == "p":
                body_parts.append(_w_para(_w_inline_runs(blk.text)))

    # Dedicated Action Items Table (with live ☑/☐ state)
    if action_items:
        body_parts.append(_w_para(_w_run("可执行待办清单", bold=True), style="Heading2"))
        act_rows: list[list[str]] = []
        for a in action_items:
            chk = "☑" if a.done else "☐"
            ts = f"[{format_ms_mmss(a.timestamp_ms)}]" if a.timestamp_ms > 0 else "-"
            act_rows.append([
                chk,
                strip_internal_anchors(a.text, meta.speakers),
                a.assignee_name or "待明确",
                a.due_date or "待明确",
                ts,
            ])
        body_parts.append(
            _w_table(
                headers=["状态", "待办事项", "负责人", "截止时间", "时间点"],
                rows=act_rows,
                col_widths_dxa=[700, 4426, 1450, 1450, 1000],
                header_fill="EFF6FF",
            )
        )
        body_parts.append(_w_para("", ppr_extra='<w:spacing w:before="0" w:after="100"/>'))

    # Bookmarks Section
    if bookmarks:
        body_parts.append(_w_para(_w_run("会中书签标记", bold=True), style="Heading2"))
        for bm in bookmarks:
            ts = format_ms_mmss(bm.timestamp_ms)
            kl = _BOOKMARK_KIND_ZH.get(bm.kind, bm.kind)
            runs = (
                _w_run(f"[{ts}] ", bold=True, color="2563EB", sz=20)
                + _w_run(f"【{kl}】", bold=True, color="1E293B", sz=20)
                + _w_run(bm.note or "重点标记", color="334155", sz=20)
            )
            body_parts.append(
                _w_para(runs, ppr_extra='<w:ind w:left="240"/><w:spacing w:after="70" w:line="300" w:lineRule="auto"/>')
            )

    # Appendix: Full Transcript
    if segments:
        if clean_sum or action_items or bookmarks:
            body_parts.append('<w:p><w:r><w:br w:type="page"/></w:r></w:p>')
        body_parts.append(_w_para(_w_run(f"附录：完整发言逐字稿（共 {len(segments)} 段）", bold=True), style="Heading1"))
        for seg in segments:
            ts = format_ms_mmss(seg.begin_ms)
            runs = (
                _w_run(f"[{ts}] ", bold=True, color="2563EB", sz=19)
                + _w_run(f"{seg.speaker_name}：", bold=True, color="0F172A", sz=20)
                + _w_run(seg.text, color="1F2937", sz=20)
            )
            body_parts.append(_w_para(runs, ppr_extra='<w:spacing w:after="80" w:line="310" w:lineRule="auto"/>'))

    sect_pr = (
        "<w:sectPr>"
        '<w:pgSz w:w="11906" w:h="16838"/>'
        '<w:pgMar w:top="1440" w:right="1440" w:bottom="1440" w:left="1440" w:header="720" w:footer="720" w:gutter="0"/>'
        "</w:sectPr>"
    )
    document_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">\n'
        f"  <w:body>{''.join(body_parts)}{sect_pr}</w:body>\n"
        "</w:document>\n"
    )

    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    core_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        '<cp:coreProperties xmlns:cp="http://schemas.openxmlformats.org/package/2006/metadata/core-properties"'
        ' xmlns:dc="http://purl.org/dc/elements/1.1/"'
        ' xmlns:dcterms="http://purl.org/dc/terms/"'
        ' xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">\n'
        f"  <dc:title>{_xml_safe(meta.title or '会议纪要')}</dc:title>\n"
        "  <dc:creator>MeetNote</dc:creator>\n"
        f'  <dcterms:created xsi:type="dcterms:W3CDTF">{now_iso}</dcterms:created>\n'
        f'  <dcterms:modified xsi:type="dcterms:W3CDTF">{now_iso}</dcterms:modified>\n'
        "</cp:coreProperties>\n"
    )
    app_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        '<Properties xmlns="http://schemas.openxmlformats.org/officeDocument/2006/extended-properties">\n'
        "  <Application>MeetNote v2.3.0</Application>\n"
        "</Properties>\n"
    )

    tmp_path = out_path.with_name(f"{out_path.stem}.{uuid.uuid4().hex[:8]}.tmp.docx")
    try:
        with zipfile.ZipFile(tmp_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("[Content_Types].xml", _DOCX_CONTENT_TYPES)
            zf.writestr("_rels/.rels", _DOCX_ROOT_RELS)
            zf.writestr("word/_rels/document.xml.rels", _DOCX_DOC_RELS)
            zf.writestr("word/styles.xml", _DOCX_STYLES_XML)
            zf.writestr("word/settings.xml", _DOCX_SETTINGS_XML)
            zf.writestr("word/document.xml", document_xml)
            zf.writestr("docProps/core.xml", core_xml)
            zf.writestr("docProps/app.xml", app_xml)
        tmp_path.replace(out_path)
        return out_path
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except Exception:
                pass


# ---------------- Publication-Grade Chinese PDF via Local Headless Edge/Chrome ----------------

def get_windows_browser_candidates(env: Optional[Mapping[str, str]] = None) -> list[Path]:
    """Return ordered Windows headless-capable browser paths (Microsoft Edge first, then Chrome)."""
    e = env if env is not None else os.environ
    pf_x86 = (e.get("ProgramFiles(x86)") or r"C:\Program Files (x86)").strip()
    pf = (e.get("ProgramFiles") or r"C:\Program Files").strip()
    local_app = (e.get("LOCALAPPDATA") or "").strip()

    raw_paths: list[Path] = [
        Path(pf_x86) / "Microsoft" / "Edge" / "Application" / "msedge.exe",
        Path(pf) / "Microsoft" / "Edge" / "Application" / "msedge.exe",
    ]
    if local_app:
        raw_paths.append(Path(local_app) / "Microsoft" / "Edge" / "Application" / "msedge.exe")

    raw_paths.extend(
        [
            Path(pf) / "Google" / "Chrome" / "Application" / "chrome.exe",
            Path(pf_x86) / "Google" / "Chrome" / "Application" / "chrome.exe",
        ]
    )
    if local_app:
        raw_paths.append(Path(local_app) / "Google" / "Chrome" / "Application" / "chrome.exe")

    dedup: list[Path] = []
    seen: set[str] = set()
    for p in raw_paths:
        key = str(p).lower()
        if key not in seen:
            seen.add(key)
            dedup.append(p)
    return dedup


def find_chrome_binary(env: Optional[Mapping[str, str]] = None) -> Optional[str]:
    e = env if env is not None else os.environ
    override = (e.get("MEETNOTE_BROWSER_BIN") or "").strip()
    if override and Path(override).is_file():
        return override

    if sys.platform == "win32":
        for cand in get_windows_browser_candidates(e):
            if cand.is_file():
                return str(cand)
        for name in ("msedge", "msedge.exe", "chrome", "chrome.exe", "chromium"):
            found = shutil.which(name)
            if found:
                return found
        return None

    for cand in CHROME_CANDIDATES:
        if Path(cand).is_file():
            return cand
    for name in ("google-chrome", "chromium", "chromium-browser", "microsoft-edge"):
        found = shutil.which(name)
        if found:
            return found
    return None


def build_printable_html(
    meta: MeetingMeta,
    summary_md: str,
    segments: list[TranscriptSegment],
    action_items: list[ActionItem],
    bookmarks: list[Bookmark],
) -> str:
    dur_str = format_ms_mmss(int((meta.duration_seconds or 0.0) * 1000))
    speakers_str = "、".join(meta.speakers.values()) if meta.speakers else "无"
    clean_sum = strip_internal_anchors(summary_md, meta.speakers)

    summary_html = _markdown_to_rich_html(clean_sum) if clean_sum else '<p class="muted">（暂无会议纪要）</p>'

    tags_html = ""
    if meta.tags:
        pills = "".join(f'<span class="tag">{html.escape(t)}</span>' for t in meta.tags)
        tags_html = f'<div class="meta-row"><span class="meta-label">标签</span><span>{pills}</span></div>'

    actions_html = ""
    if action_items:
        rows_html: list[str] = []
        for a in action_items:
            chk = '<span class="chk-done">☑</span>' if a.done else '<span class="chk-open">☐</span>'
            ts = f"[{format_ms_mmss(a.timestamp_ms)}]" if a.timestamp_ms > 0 else "-"
            rows_html.append(
                f"<tr>"
                f'<td class="c-center">{chk}</td>'
                f"<td>{html.escape(strip_internal_anchors(a.text, meta.speakers))}</td>"
                f"<td>{html.escape(a.assignee_name or '待明确')}</td>"
                f"<td>{html.escape(a.due_date or '待明确')}</td>"
                f'<td class="c-mono">{html.escape(ts)}</td>'
                f"</tr>"
            )
        actions_html = (
            '<section class="section">'
            "<h2>可执行待办清单</h2>"
            '<table class="data-table"><thead><tr>'
            '<th style="width:46px;text-align:center;">状态</th>'
            "<th>待办事项</th>"
            '<th style="width:96px;">负责人</th>'
            '<th style="width:104px;">截止时间</th>'
            '<th style="width:72px;">时间点</th>'
            "</tr></thead>"
            f"<tbody>{''.join(rows_html)}</tbody></table></section>"
        )

    bookmarks_html = ""
    if bookmarks:
        bm_lis = []
        for bm in bookmarks:
            ts = format_ms_mmss(bm.timestamp_ms)
            kl = _BOOKMARK_KIND_ZH.get(bm.kind, bm.kind)
            bm_lis.append(
                f'<li><span class="ts">[{html.escape(ts)}]</span> '
                f'<span class="bm-kind">【{html.escape(kl)}】</span> '
                f"{html.escape(bm.note or '重点标记')}</li>"
            )
        bookmarks_html = (
            '<section class="section"><h2>会中书签标记</h2>'
            f'<ul class="bm-list">{"".join(bm_lis)}</ul></section>'
        )

    transcript_html = ""
    if segments:
        seg_rows = []
        for seg in segments:
            ts = format_ms_mmss(seg.begin_ms)
            seg_rows.append(
                '<div class="seg-item">'
                f'<span class="ts">[{html.escape(ts)}]</span> '
                f'<strong class="spk">{html.escape(seg.speaker_name)}：</strong>'
                f"<span>{html.escape(seg.text)}</span>"
                "</div>"
            )
        page_break_cls = " page-break" if (clean_sum or action_items or bookmarks) else ""
        transcript_html = (
            f'<section class="section{page_break_cls}">'
            f'<h2 class="appendix-title">附录：完整发言逐字稿（共 {len(segments)} 段）</h2>'
            f"{''.join(seg_rows)}</section>"
        )

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8"/>
<title>{html.escape(meta.title or '会议纪要')}</title>
<style>
  @page {{
    size: A4;
    margin: 18mm 16mm 18mm 16mm;
  }}
  * {{ box-sizing: border-box; }}
  body {{
    font-family: "PingFang SC", "Hiragino Sans GB", "Microsoft YaHei", -apple-system, BlinkMacSystemFont, sans-serif;
    color: #1f2937;
    font-size: 10.5pt;
    line-height: 1.65;
    margin: 0;
    padding: 0;
    -webkit-print-color-adjust: exact;
    print-color-adjust: exact;
  }}
  .cover {{
    margin-bottom: 18px;
  }}
  .doc-title {{
    font-size: 20pt;
    font-weight: 700;
    color: #0f172a;
    margin: 0 0 12px 0;
    line-height: 1.3;
  }}
  .meta-card {{
    background: #f4f7fb;
    border: 1px solid #e2e8f0;
    border-left: 4px solid #2563eb;
    border-radius: 6px;
    padding: 10px 14px;
    font-size: 9.5pt;
    color: #475569;
  }}
  .meta-row {{
    margin: 3px 0;
    display: flex;
    gap: 10px;
    align-items: baseline;
  }}
  .meta-label {{
    font-weight: 600;
    color: #334155;
    min-width: 68px;
    flex-shrink: 0;
  }}
  .tag {{
    display: inline-block;
    background: #e0ecff;
    color: #1d4ed8;
    border-radius: 4px;
    padding: 1px 7px;
    font-size: 8.5pt;
    margin-right: 6px;
  }}
  .section {{
    margin-top: 16px;
  }}
  .page-break {{
    page-break-before: always;
    break-before: page;
  }}
  h1, h2, h3 {{
    page-break-after: avoid;
    break-after: avoid;
  }}
  .section > h2 {{
    font-size: 13pt;
    font-weight: 700;
    color: #1e3a8a;
    border-bottom: 1px solid #e2e8f0;
    padding-bottom: 4px;
    margin: 16px 0 10px 0;
  }}
  .appendix-title {{
    font-size: 14pt;
    color: #0f172a;
  }}
  .data-table {{
    width: 100%;
    border-collapse: collapse;
    font-size: 9.5pt;
    margin: 8px 0 12px 0;
  }}
  .data-table thead {{
    display: table-header-group;
  }}
  .data-table tr {{
    page-break-inside: avoid;
    break-inside: avoid;
  }}
  .data-table th {{
    background: #eff6ff;
    color: #1e293b;
    font-weight: 600;
    text-align: left;
    border: 1px solid #cbd5e1;
    padding: 6px 8px;
  }}
  .data-table td {{
    border: 1px solid #cbd5e1;
    padding: 6px 8px;
    vertical-align: top;
  }}
  .data-table tbody tr:nth-child(even) {{
    background: #f8fafc;
  }}
  .c-center {{ text-align: center; }}
  .c-mono {{ font-family: Menlo, Consolas, monospace; font-size: 8.5pt; color: #475569; }}
  .chk-done {{ color: #15803d; font-weight: 700; font-size: 11pt; }}
  .chk-open {{ color: #64748b; font-size: 11pt; }}
  .bm-list {{
    margin: 6px 0;
    padding-left: 18px;
  }}
  .bm-list li {{
    margin-bottom: 5px;
    page-break-inside: avoid;
  }}
  .bm-kind {{
    font-weight: 600;
    color: #1e293b;
  }}
  .ts {{
    font-family: Menlo, Consolas, monospace;
    font-size: 9pt;
    color: #2563eb;
    font-weight: 600;
  }}
  .seg-item {{
    margin-bottom: 7px;
    page-break-inside: avoid;
    break-inside: avoid;
  }}
  .spk {{
    color: #0f172a;
  }}
  .muted {{
    color: #64748b;
  }}
  .footer-note {{
    margin-top: 22px;
    padding-top: 8px;
    border-top: 1px solid #e2e8f0;
    font-size: 8.5pt;
    color: #94a3b8;
    text-align: right;
  }}
</style>
</head>
<body>
  <header class="cover">
    <h1 class="doc-title">{html.escape(meta.title or '会议纪要')}</h1>
    <div class="meta-card">
      <div class="meta-row"><span class="meta-label">录制时间</span><span>{html.escape(meta.created_at)} ｜ 时长 {html.escape(dur_str)}</span></div>
      <div class="meta-row"><span class="meta-label">参会发言人</span><span>{html.escape(speakers_str)}</span></div>
      {tags_html}
    </div>
  </header>
  <main>
    {summary_html}
    {actions_html}
    {bookmarks_html}
    {transcript_html}
  </main>
  <footer class="footer-note">由 MeetNote v2.3.0 生成 · {html.escape(datetime.now().strftime('%Y-%m-%d %H:%M'))}</footer>
</body>
</html>
"""


async def generate_pdf(
    meta: MeetingMeta,
    summary_md: str,
    segments: list[TranscriptSegment],
    action_items: list[ActionItem],
    bookmarks: list[Bookmark],
    out_path: Path,
    timeout_sec: float = 20.0,
) -> Path:
    """
    Render a publication-grade Chinese-typeset PDF via local headless Google Chrome (`--headless=new`).
    Uses an isolated temporary profile directory so it never steals focus or conflicts with open Chrome windows.
    """
    chrome_bin = find_chrome_binary()
    if not chrome_bin:
        if sys.platform == "win32":
            raise RuntimeError(
                "本机未检测到 Microsoft Edge 或 Google Chrome，无法直接导出 PDF；请改用「打印 / 另存 PDF」或导出 Word (.docx)"
            )
        raise RuntimeError(
            "本机未检测到 Google Chrome，无法直接导出 PDF；请改用「打印 / 另存 PDF」或导出 Word (.docx)"
        )

    out_path.parent.mkdir(parents=True, exist_ok=True)
    html_content = build_printable_html(meta, summary_md, segments, action_items, bookmarks)

    work_dir = Path(tempfile.mkdtemp(prefix="meetnote_pdf_"))
    tmp_html = work_dir / "document.html"
    tmp_pdf = work_dir / "output.pdf"
    profile_dir = work_dir / "chrome_profile"
    profile_dir.mkdir(exist_ok=True)

    try:
        tmp_html.write_text(html_content, encoding="utf-8")
        cmd = [
            chrome_bin,
            "--headless=new",
            "--disable-gpu",
            "--no-sandbox",
            "--disable-extensions",
            "--disable-background-networking",
            "--disable-sync",
            "--metrics-recording-only",
            "--no-first-run",
            "--no-default-browser-check",
            "--no-pdf-header-footer",
            f"--user-data-dir={profile_dir}",
            f"--print-to-pdf={tmp_pdf}",
            tmp_html.resolve().as_uri(),
        ]
        rc, _, stderr = await run_subprocess(cmd, timeout=timeout_sec)
        if rc != 0 or not tmp_pdf.exists() or tmp_pdf.stat().st_size < 256:
            err_msg = stderr.decode("utf-8", errors="ignore")[:240]
            browser_label = "Edge/Chrome" if sys.platform == "win32" else "Chrome"
            raise RuntimeError(f"PDF 渲染失败（{browser_label} 退出码 {rc}）：{err_msg}")
        with open(tmp_pdf, "rb") as fp:
            magic = fp.read(5)
        if magic != b"%PDF-":
            raise RuntimeError("生成的 PDF 文件头异常，请改用「打印 / 另存 PDF」")

        stage_pdf = out_path.with_name(f"{out_path.stem}.{uuid.uuid4().hex[:8]}.tmp.pdf")
        try:
            shutil.copy2(tmp_pdf, stage_pdf)
            stage_pdf.replace(out_path)
        finally:
            if stage_pdf.exists():
                try:
                    stage_pdf.unlink()
                except Exception:
                    pass
        return out_path
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)
