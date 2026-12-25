from __future__ import annotations

import asyncio
import json
import logging
import re
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Optional
from urllib.parse import urlparse

import httpx

from backend.config import AppConfig, resolve_api_key, validate_and_normalize_http_url
from backend.models import ActionItem, Bookmark, SpeakerHint, TranscriptSegment

logger = logging.getLogger("meetnote.llm")

LOCAL_LLM_HOSTS = {"127.0.0.1", "localhost", "::1"}
STREAM_INTERRUPTED_ERROR = "大模型流式输出意外中断，请点击重试纪要"


def is_local_llm_url(base_url: str) -> bool:
    """Return True if base_url points to a loopback local LLM server (Ollama, LM Studio, vLLM, etc.)."""
    raw = (base_url or "").strip()
    if not raw:
        return False
    try:
        parsed = urlparse(raw if "://" in raw else f"http://{raw}")
        host = (parsed.hostname or "").strip().lower().strip("[]")
        return host in LOCAL_LLM_HOSTS
    except Exception:
        return False

META_DELIMITER = "---META_JSON---"
SINGLE_PASS_MAX_CHARS = 55_000
MAP_CHUNK_CHARS = 22_000
MAP_OVERLAP_LINES = 12

_SPK_TOKEN_RE = re.compile(r"\{\{spk:([A-Za-z0-9_-]+)\}\}")
_SPK_TOKEN_RENDER_RE = re.compile(r"`\{\{spk:([A-Za-z0-9_-]+)\}\}`|\{\{spk:([A-Za-z0-9_-]+)\}\}")
_NORM_ACTION_RE = re.compile(r"[\s，。！？、；：“”‘’\"'.,!?;:\-\(\)（）【】\[\]~～…·/]+")

COMMON_PROTOCOL_RULES = """
格式与溯源规范（务必严格遵守）：
1. 忠实于逐字稿事实，绝不编造数据、人名或截止时间；未明确项写「待明确」。
2. **发言人占位符规范**：正文中每次指代某位参会发言人时，直接裸写 {{spk:speaker_id}} 形式（例如 {{spk:me}}、{{spk:remote_0}}），**严禁给占位符加反引号（`）或代码格式**，也不要直接写「我」或「发言人 A」；普通代词（如「我们」「我方」「方案中」）按正常中文写即可；「参会发言人」列表中每位发言人只列一次，切勿重复列出同一发言人。
3. **时间戳与证据锚点规范**：保留关键观点、决策与待办对应的时间戳与片段编号，格式与逐字稿完全一致（1 小时以内用 `[MM:SS]`，1 小时及以上用 `[HH:MM:SS]`），并紧跟对应片段编号如 `[seg_0012]`（示例：`[04:18] [seg_0012]`）。
4. 修正语音识别中的明显口语重复或同音错字，保留专业术语与数字原意。
5. 如果输入中包含「会中重点书签」，务必优先在对应议题或待办中体现。
6. 正文 Markdown 全部写完后，另起一行单独输出 `---META_JSON---`，紧接着输出一段合法 JSON 对象（不要用 Markdown 代码块包裹），且 `action_items` 必须完整涵盖正文待办表格中的每一条事项，结构如下：
{"auto_title":"精炼中文会议标题(8-22字)","tags":["标签1","标签2"],"action_items":[{"text":"具体待办内容","assignee_speaker_id":"remote_0","assignee_name":"待明确","due_date":"周五前","timestamp_ms":258000,"segment_id":"seg_0042"}],"speaker_hints":[{"speaker_id":"remote_0","suggested_name":"张伟","confidence":0.9,"evidence_segment_id":"seg_0003","reason":"自我介绍或他人点名"}]}
注：若无法从语义高置信推断发言人真实姓名，`speaker_hints` 返回空数组 `[]`，切勿猜测编造；`action_items` 中若无明确待办也返回 `[]`。
""".strip()

TEMPLATE_PROMPTS: dict[str, str] = {
    "standard": f"""你是一位专业、严谨、表达凝练的高级会议秘书。请根据带时间戳、片段编号和 speaker_id 的会议逐字稿，输出结构清晰、信息密度高、可直接归档的中文 Markdown 会议纪要。

{COMMON_PROTOCOL_RULES}

正文严格按以下结构输出 Markdown：

## 会议概览
- **一句话摘要**：用 1-2 句话高度概括本次会议主题与核心产出。
- **参会发言人**：直接裸写 {{{{spk:speaker_id}}}}（勿加反引号）列出各发言人及其主要角色/关注点，每位发言人仅列一次、不重复。

## 核心结论与决议
- 逐条列出本次会议达成的一致结论、拍板事项（每条附 `[MM:SS] [seg_XXXX]`）。

## 分议题讨论要点
按讨论主题分小节（`### 1. 议题名称`）：
- 说明议题背景、各发言人（直接裸写 {{{{spk:speaker_id}}}}，勿加反引号）的核心观点、关键数据、分歧点及最终收口结论（附 `[MM:SS] [seg_XXXX]`）。

## 待办事项（Action Items）
使用 Markdown 表格输出，若无明确待办则注明「本次会议暂无明确待办」：
| 待办事项 | 负责人 | 截止时间/节点 | 对应位置 |
| --- | --- | --- | --- |

## 遗留问题与风险提醒
- 列出尚未解决的问题、需要会后进一步确认的事项或潜在风险（附 `[MM:SS] [seg_XXXX]`）。
""",
    "tech_review": f"""你是一位资深系统架构师兼技术评审记录员。请根据下方会议逐字稿，生成精准的 Markdown 技术评审纪要。

{COMMON_PROTOCOL_RULES}

正文严格按以下结构输出 Markdown：

## 评审结论摘要
- **评审对象与总体结论**：通过 / 有条件通过 / 需补充调研。
- **核心架构与技术选型拍板**：逐条列出最终采纳方案、理由及提议人 {{{{spk:speaker_id}}}} `[MM:SS] [seg_XXXX]`。

## 关键技术议题与权衡
按模块分小节（`### 1. ...`），梳理方案对比、性能/成本/稳定性考量及各方意见 `[MM:SS] [seg_XXXX]`。

## 规范、边界条件与风险项
- 列出评审暴露的边界情况、依赖项与潜在坑点 `[MM:SS] [seg_XXXX]`。

## 后续开发与验证待办
| 任务内容 | 负责人 | 目标时间 | 对应位置 |
| --- | --- | --- | --- |
""",
    "weekly_sync": f"""你是一位高效的 PMO（项目管理负责人）。请根据下方会议逐字稿，整理成精炼的周会/进度同步纪要（Markdown 格式）。

{COMMON_PROTOCOL_RULES}

正文严格按以下结构输出 Markdown：

## 本周整体进展摘要
- 高度概括核心里程碑推进状态。

## 各模块 / 各成员进展同步
按人（直接裸写 {{{{spk:speaker_id}}}}，勿加反引号，每人不重复）或模块分条列出已完成事项、当前百分比/状态及关键数据 `[MM:SS] [seg_XXXX]`。

## 阻塞问题与需协调事项
- 明确卡点原因、涉及协作方及会上商定的解决路径 `[MM:SS] [seg_XXXX]`。

## 下周行动计划
| 行动项 | 负责人 | 预计完成时间 | 对应位置 |
| --- | --- | --- | --- |
""",
}


@dataclass
class MinutesResult:
    summary_template: str
    summary_md: str
    auto_title: Optional[str] = None
    tags: list[str] = field(default_factory=list)
    action_items: list[ActionItem] = field(default_factory=list)
    speaker_hints: list[SpeakerHint] = field(default_factory=list)


def format_ms_mmss(ms: int) -> str:
    total_sec = max(0, int(ms // 1000))
    hours = total_sec // 3600
    mins = (total_sec % 3600) // 60
    secs = total_sec % 60
    if hours > 0:
        return f"{hours:02d}:{mins:02d}:{secs:02d}"
    return f"{mins:02d}:{secs:02d}"


def resolve_speaker_placeholders(text: str, speakers_map: dict[str, str]) -> str:
    """Losslessly render {{spk:speaker_id}} (stripping accidental surrounding backticks) into display names."""
    if not text:
        return ""
    return _SPK_TOKEN_RENDER_RE.sub(
        lambda m: speakers_map.get(m.group(1) or m.group(2), m.group(1) or m.group(2)),
        text,
    )


def build_transcript_text(segments: list[TranscriptSegment]) -> str:
    lines = []
    for seg in segments:
        ts = format_ms_mmss(seg.begin_ms)
        lines.append(f"[{ts}] [{seg.id}] {{{{spk:{seg.speaker_id}}}}}({seg.speaker_name}): {seg.text}")
    return "\n".join(lines)


def _build_bookmarks_context(bookmarks: Optional[list[Bookmark]]) -> str:
    if not bookmarks:
        return ""
    kind_label = {"highlight": "重点", "todo": "待办", "question": "疑问"}
    lines = ["会中手动标记书签（请重点关注并纳入纪要）："]
    for bm in bookmarks:
        ts = format_ms_mmss(bm.timestamp_ms)
        kl = kind_label.get(bm.kind, bm.kind)
        note = bm.note or "（未填写备注，请结合该时间点上下文提炼）"
        lines.append(f"- [{ts}] 【{kl}】{note}")
    return "\n".join(lines) + "\n\n"


def _parse_ts_to_ms(ts_str: str) -> int:
    m = re.search(r"(\d{1,2}):(\d{2})(?::(\d{2}))?", ts_str or "")
    if not m:
        return 0
    a, b, c = m.group(1), m.group(2), m.group(3)
    if c is not None:
        return (int(a) * 3600 + int(b) * 60 + int(c)) * 1000
    return (int(a) * 60 + int(b)) * 1000


def _norm_action_text(text: str) -> str:
    return _NORM_ACTION_RE.sub("", (text or "").strip().lower())


def _is_duplicate_action(cand: ActionItem, existing: list[ActionItem]) -> bool:
    cn = _norm_action_text(cand.text)
    if not cn:
        return True
    c_set = set(cn)
    for item in existing:
        en = _norm_action_text(item.text)
        if not en:
            continue
        if cn == en:
            return True
        short, long_ = (cn, en) if len(cn) <= len(en) else (en, cn)
        if len(short) >= 4 and short in long_:
            return True
        inter = len(c_set & set(en))
        union = len(c_set | set(en))
        if union > 0 and (inter / float(union)) >= 0.72:
            return True
    return False


def _calibrate_action_timestamp(
    ts_ms: int,
    seg_id: Optional[str],
    seg_range_map: dict[str, tuple[int, int]],
) -> int:
    """If segment_id is valid and timestamp_ms falls outside [begin_ms, end_ms], calibrate to begin_ms."""
    if seg_id and seg_id in seg_range_map:
        b_ms, e_ms = seg_range_map[seg_id]
        if ts_ms < b_ms or ts_ms > e_ms:
            return b_ms
        return ts_ms
    return max(0, ts_ms)


def _fallback_parse_actions_from_markdown(
    template_md: str,
    speakers_map: dict[str, str],
    seg_range_map: dict[str, tuple[int, int]],
) -> list[ActionItem]:
    items: list[ActionItem] = []
    in_action_section = False
    for raw in template_md.splitlines():
        line = raw.strip()
        if line.startswith("## "):
            in_action_section = any(k in line for k in ("待办", "行动", "Action"))
            continue
        if not in_action_section:
            continue
        if line.startswith("|") and line.endswith("|"):
            cells = [c.strip() for c in line[1:-1].split("|")]
            if len(cells) < 3:
                continue
            if all(re.fullmatch(r":?-{2,}:?", c) for c in cells):
                continue
            if any(h in cells[0] for h in ("待办事项", "任务内容", "行动项")):
                continue
            text_cell = resolve_speaker_placeholders(cells[0], speakers_map)
            if not text_cell or "暂无" in text_cell:
                continue
            assignee_raw = cells[1]
            m_spk = _SPK_TOKEN_RE.search(assignee_raw)
            assignee_sid = m_spk.group(1) if m_spk else None
            if assignee_sid and assignee_sid not in speakers_map:
                assignee_sid = None
            assignee_name = resolve_speaker_placeholders(assignee_raw, speakers_map).strip("` ") or "待明确"
            if not assignee_sid and assignee_name:
                # Reverse lookup display name -> speaker_id if model wrote literal display name
                for sid, dname in speakers_map.items():
                    if dname == assignee_name:
                        assignee_sid = sid
                        break
            due_date = cells[2] or "待明确"
            loc_cell = cells[3] if len(cells) > 3 else ""
            m_seg = re.search(r"(seg_\d+)", loc_cell)
            seg_id = m_seg.group(1) if (m_seg and m_seg.group(1) in seg_range_map) else None
            parsed_ts = _parse_ts_to_ms(loc_cell)
            ts_ms = _calibrate_action_timestamp(parsed_ts, seg_id, seg_range_map)
            items.append(
                ActionItem(
                    id=f"act_{uuid.uuid4().hex[:8]}",
                    text=text_cell,
                    assignee_speaker_id=assignee_sid,
                    assignee_name=assignee_name,
                    due_date=due_date,
                    timestamp_ms=ts_ms,
                    segment_id=seg_id,
                    done=False,
                )
            )
    return items


def parse_minutes_output(
    full_text: str,
    speakers_map: dict[str, str],
    segments: list[TranscriptSegment],
) -> MinutesResult:
    """Split streamed output into (summary_template, summary_md) + structured metadata."""
    seg_range_map = {s.id: (s.begin_ms, s.end_ms) for s in segments}

    if META_DELIMITER in full_text:
        md_part, _, meta_part = full_text.partition(META_DELIMITER)
    else:
        md_part, meta_part = full_text, ""

    summary_template = md_part.strip()
    summary_md = resolve_speaker_placeholders(summary_template, speakers_map)

    auto_title: Optional[str] = None
    tags: list[str] = []
    action_items: list[ActionItem] = []
    speaker_hints: list[SpeakerHint] = []

    meta_raw = meta_part.strip()
    if meta_raw:
        # Strip accidental ```json fences if model added them
        meta_raw = re.sub(r"^```(?:json)?\s*", "", meta_raw)
        meta_raw = re.sub(r"\s*```$", "", meta_raw)
        start_brace = meta_raw.find("{")
        end_brace = meta_raw.rfind("}")
        if start_brace >= 0 and end_brace > start_brace:
            try:
                obj = json.loads(meta_raw[start_brace : end_brace + 1])
                if isinstance(obj, dict):
                    t = str(obj.get("auto_title") or "").strip()
                    if 2 <= len(t) <= 60:
                        auto_title = t
                    raw_tags = obj.get("tags")
                    if isinstance(raw_tags, list):
                        tags = [str(x).strip() for x in raw_tags if str(x).strip()][:8]

                    raw_actions = obj.get("action_items")
                    if isinstance(raw_actions, list):
                        for a in raw_actions:
                            if not isinstance(a, dict):
                                continue
                            txt = resolve_speaker_placeholders(str(a.get("text") or "").strip(), speakers_map)
                            if not txt:
                                continue
                            sid = a.get("assignee_speaker_id")
                            if sid is not None:
                                sid = str(sid).strip() or None
                                if sid and sid not in speakers_map:
                                    sid = None
                            aname = str(a.get("assignee_name") or "").strip()
                            if sid and sid in speakers_map:
                                aname = speakers_map[sid]
                            else:
                                aname = resolve_speaker_placeholders(aname, speakers_map).strip("` ") or "待明确"
                            seg_id = str(a.get("segment_id") or "").strip() or None
                            if seg_id and seg_id not in seg_range_map:
                                seg_id = None
                            raw_ts = int(a.get("timestamp_ms") or 0)
                            ts_ms = _calibrate_action_timestamp(raw_ts, seg_id, seg_range_map)
                            cand = ActionItem(
                                id=f"act_{uuid.uuid4().hex[:8]}",
                                text=txt,
                                assignee_speaker_id=sid,
                                assignee_name=aname,
                                due_date=str(a.get("due_date") or "待明确").strip() or "待明确",
                                timestamp_ms=max(0, ts_ms),
                                segment_id=seg_id,
                                done=False,
                            )
                            if not _is_duplicate_action(cand, action_items):
                                action_items.append(cand)

                    raw_hints = obj.get("speaker_hints")
                    if isinstance(raw_hints, list):
                        seen_spk: set[str] = set()
                        for h in raw_hints:
                            if not isinstance(h, dict):
                                continue
                            sid = str(h.get("speaker_id") or "").strip()
                            sug = str(h.get("suggested_name") or "").strip()
                            if not sid or sid not in speakers_map or not sug or sid in seen_spk:
                                continue
                            if sug == speakers_map.get(sid) or sug.startswith("发言人"):
                                continue
                            conf = float(h.get("confidence") or 0.7)
                            if conf < 0.5:
                                continue
                            ev_seg = str(h.get("evidence_segment_id") or "").strip() or None
                            if ev_seg and ev_seg not in seg_range_map:
                                ev_seg = None
                            seen_spk.add(sid)
                            speaker_hints.append(
                                SpeakerHint(
                                    speaker_id=sid,
                                    suggested_name=sug,
                                    confidence=min(1.0, max(0.0, conf)),
                                    evidence_segment_id=ev_seg,
                                    reason=str(h.get("reason") or "").strip()[:120],
                                )
                            )
            except Exception as exc:
                logger.warning("llm_minutes META_JSON parse failed: %s", exc)

    # Always merge Markdown Action Items table rows so items omitted from META_JSON are never lost
    json_cnt = len(action_items)
    md_actions = _fallback_parse_actions_from_markdown(summary_template, speakers_map, seg_range_map)
    for ma in md_actions:
        if not _is_duplicate_action(ma, action_items):
            action_items.append(ma)
    if len(action_items) > json_cnt:
        logger.info(
            "llm_minutes merged %d missing action item(s) from Markdown table (json=%d, total=%d)",
            len(action_items) - json_cnt,
            json_cnt,
            len(action_items),
        )

    return MinutesResult(
        summary_template=summary_template,
        summary_md=summary_md,
        auto_title=auto_title,
        tags=tags,
        action_items=action_items,
        speaker_hints=speaker_hints,
    )


async def _stream_chat_completion(
    cfg: AppConfig,
    messages: list[dict[str, str]],
    model_override: Optional[str] = None,
    max_tokens: Optional[int] = None,
    on_raw_delta: Optional[Callable[[str], None]] = None,
    api_key_override: Optional[str] = None,
    base_url_override: Optional[str] = None,
    enable_thinking_override: Optional[bool] = None,
) -> tuple[str, str]:
    """
    Streaming OpenAI-compatible chat completion with exponential backoff retries.
    Returns (accumulated_text, finish_reason).
    """
    base = validate_and_normalize_http_url(base_url_override or cfg.llm_base_url, "大模型接口地址")
    key = resolve_api_key(api_key_override, cfg.llm_api_key, base, cfg.llm_base_url)
    local_llm = is_local_llm_url(base)
    if not key and not local_llm:
        raise RuntimeError("未配置大模型 API Key，请在「设置」中填入后再试（本机 Ollama/LM Studio 地址可免填）")

    url = base if base.endswith("/chat/completions") else f"{base}/chat/completions"
    model = (model_override or cfg.llm_model).strip()
    thinking = cfg.llm_enable_thinking if enable_thinking_override is None else bool(enable_thinking_override)
    budget = max_tokens or cfg.llm_max_tokens or 8192
    if thinking and budget < 8192:
        budget = 8192

    headers: dict[str, str] = {
        "Content-Type": "application/json",
    }
    if key:
        headers["Authorization"] = f"Bearer {key}"

    payload: dict[str, Any] = {
        "model": model,
        "stream": True,
        "max_tokens": budget,
        "temperature": cfg.llm_temperature,
        "messages": messages,
    }
    if "siliconflow" in base.lower() or "qwen3" in model.lower():
        payload["enable_thinking"] = thinking

    timeout = httpx.Timeout(connect=20.0, read=180.0, write=30.0, pool=20.0)
    last_err: Optional[Exception] = None

    for attempt in range(3):
        chunks: list[str] = []
        finish_reason = ""
        try:
            async with httpx.AsyncClient(timeout=timeout) as client:
                async with client.stream("POST", url, json=payload, headers=headers) as resp:
                    if resp.status_code == 400 and "enable_thinking" in payload:
                        payload.pop("enable_thinking", None)
                        continue
                    if resp.status_code in (429, 500, 502, 503, 504) and attempt < 2:
                        await resp.aread()
                        await asyncio.sleep(1.5 * (2 ** attempt))
                        continue
                    if resp.status_code != 200:
                        body = (await resp.aread()).decode("utf-8", errors="ignore")
                        raise RuntimeError(f"大模型调用失败 (HTTP {resp.status_code}): {body[:400]}")

                    async for raw_line in resp.aiter_lines():
                        line = raw_line.strip()
                        if not line or not line.startswith("data:"):
                            continue
                        data_str = line[5:].strip()
                        if data_str == "[DONE]":
                            break
                        try:
                            obj = json.loads(data_str)
                        except Exception:
                            continue
                        choices = obj.get("choices") or []
                        if not choices:
                            continue
                        c0 = choices[0]
                        if c0.get("finish_reason"):
                            finish_reason = str(c0["finish_reason"])
                        delta = c0.get("delta") or {}
                        content = delta.get("content")
                        if content:
                            chunks.append(content)
                            if on_raw_delta:
                                on_raw_delta(content)
            return "".join(chunks), finish_reason
        except (httpx.TimeoutException, httpx.TransportError) as exc:
            last_err = exc
            if attempt < 2 and not chunks:
                await asyncio.sleep(1.5 * (2 ** attempt))
                continue
            if chunks:
                return "".join(chunks), "interrupted"
            raise
    if last_err:
        raise last_err
    raise RuntimeError("大模型流式生成失败")


async def test_llm_connection(
    cfg: AppConfig,
    api_key: Optional[str] = None,
    base_url: Optional[str] = None,
    model: Optional[str] = None,
    enable_thinking: Optional[bool] = None,
) -> dict[str, Any]:
    use_base = (base_url or cfg.llm_base_url).rstrip("/")
    key = resolve_api_key(api_key, cfg.llm_api_key, use_base, cfg.llm_base_url)
    if not key and not is_local_llm_url(use_base):
        return {"ok": False, "message": "未配置大模型 API Key（本机 Ollama/LM Studio 地址可免填）"}
    use_model = (model or cfg.llm_model).strip()
    try:
        reply, finish_reason = await _stream_chat_completion(
            cfg,
            messages=[
                {"role": "system", "content": "你是一个测试助手。"},
                {"role": "user", "content": "请仅回复：连接成功"},
            ],
            model_override=use_model,
            max_tokens=32,
            api_key_override=key or None,
            base_url_override=use_base,
            enable_thinking_override=False if enable_thinking is None else enable_thinking,
        )
        if finish_reason == "interrupted":
            return {"ok": False, "message": STREAM_INTERRUPTED_ERROR}
        return {
            "ok": True,
            "message": f"大模型连通正常（{use_model}）→ {reply.strip()[:40]}",
        }
    except Exception as exc:
        return {"ok": False, "message": str(exc)}


async def _call_single_pass_streaming(
    cfg: AppConfig,
    system_prompt: str,
    user_content: str,
    speakers_map: dict[str, str],
    model_override: Optional[str] = None,
    on_markdown_delta: Optional[Callable[[str], None]] = None,
) -> str:
    """
    Stream Markdown chunks in real time (resolving {{spk:...}} cleanly & hiding trailing ---META_JSON---),
    and auto-continue once if `finish_reason == "length"`.
    """
    pending_buf = ""
    hit_delimiter = False
    guard_len = max(len(META_DELIMITER) + 2, 24)

    def emit_safe(text_to_emit: str) -> None:
        if text_to_emit and on_markdown_delta:
            on_markdown_delta(resolve_speaker_placeholders(text_to_emit, speakers_map))

    def handle_raw_chunk(chunk: str) -> None:
        nonlocal pending_buf, hit_delimiter
        if hit_delimiter:
            return
        pending_buf += chunk
        idx = pending_buf.find(META_DELIMITER)
        if idx >= 0:
            emit_safe(pending_buf[:idx])
            pending_buf = ""
            hit_delimiter = True
            return
        # Hold back trailing bytes that might start META_DELIMITER or an incomplete {{spk:...}} token
        if len(pending_buf) > guard_len:
            cut = len(pending_buf) - guard_len
            # Avoid splitting in the middle of `{{spk:...}}`
            open_tok = pending_buf.rfind("{{", 0, cut + 12)
            if open_tok >= 0 and "}}" not in pending_buf[open_tok:cut]:
                cut = open_tok
            if cut > 0:
                emit_safe(pending_buf[:cut])
                pending_buf = pending_buf[cut:]

    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_content},
    ]
    full_text = ""
    finish_reason = ""
    for stream_attempt in range(2):
        pending_buf = ""
        hit_delimiter = False
        full_text, finish_reason = await _stream_chat_completion(
            cfg,
            messages=messages,
            model_override=model_override,
            on_raw_delta=handle_raw_chunk,
        )
        if finish_reason != "interrupted":
            break
        if stream_attempt == 0:
            logger.warning(
                "llm_minutes stream interrupted (chars=%d), auto-retrying once...",
                len(full_text),
            )
            await asyncio.sleep(1.0)
        else:
            raise RuntimeError(STREAM_INTERRUPTED_ERROR)

    if finish_reason == "interrupted" or not full_text.strip():
        raise RuntimeError(STREAM_INTERRUPTED_ERROR)

    # Auto-continue once if model hit max_tokens before finishing META_JSON
    if finish_reason == "length" and META_DELIMITER not in full_text:
        cont_messages = messages + [
            {"role": "assistant", "content": full_text},
            {
                "role": "user",
                "content": "刚才输出被长度截断，请紧接上文末尾继续补全剩余纪要与 `---META_JSON---` 结构块，不要重复前文。",
            },
        ]
        cont_text = ""
        cont_reason = ""
        for cont_attempt in range(2):
            cont_text, cont_reason = await _stream_chat_completion(
                cfg,
                messages=cont_messages,
                model_override=model_override,
                max_tokens=4096,
                on_raw_delta=handle_raw_chunk,
            )
            if cont_reason != "interrupted":
                break
            if cont_attempt == 0:
                logger.warning("llm_minutes continuation stream interrupted, auto-retrying once...")
                await asyncio.sleep(1.0)
            else:
                raise RuntimeError(STREAM_INTERRUPTED_ERROR)
        if cont_reason == "interrupted":
            raise RuntimeError(STREAM_INTERRUPTED_ERROR)
        full_text += cont_text

    if pending_buf and not hit_delimiter:
        idx = pending_buf.find(META_DELIMITER)
        emit_safe(pending_buf[:idx] if idx >= 0 else pending_buf)
        pending_buf = ""

    return full_text


async def generate_meeting_minutes(
    title: str,
    created_at: str,
    duration_seconds: float,
    segments: list[TranscriptSegment],
    cfg: AppConfig,
    speakers_map: Optional[dict[str, str]] = None,
    bookmarks: Optional[list[Bookmark]] = None,
    template: Optional[str] = None,
    custom_prompt: Optional[str] = None,
    model_override: Optional[str] = None,
    on_progress: Optional[Callable[[int, str], None]] = None,
    on_delta: Optional[Callable[[str], None]] = None,
) -> MinutesResult:
    """
    Generate streaming Markdown meeting minutes + structured metadata (auto title, tags, action items,
    semantic speaker name hints).
    - Single-pass up to 55,000 chars (covers ~2.5-3h meetings cleanly)
    - Parallel Map-Reduce for >55,000 chars with overlap
    - First token streamed to UI within ~1.5-2.5s
    """
    spk_map = dict(speakers_map or {})
    for s in segments:
        spk_map.setdefault(s.speaker_id, s.speaker_name)

    if not segments:
        empty_md = "## 会议概览\n\n本次录制未检测到有效人声发言内容，暂无可提炼的会议纪要。\n"
        if on_delta:
            on_delta(empty_md)
        return MinutesResult(summary_template=empty_md, summary_md=empty_md)

    tpl = template or cfg.minutes_template or "standard"
    if tpl == "custom" and (custom_prompt or cfg.custom_minutes_prompt).strip():
        sys_prompt = f"{(custom_prompt or cfg.custom_minutes_prompt).strip()}\n\n{COMMON_PROTOCOL_RULES}"
    else:
        sys_prompt = TEMPLATE_PROMPTS.get(tpl, TEMPLATE_PROMPTS["standard"])

    transcript_text = build_transcript_text(segments)
    dur_str = format_ms_mmss(int(duration_seconds * 1000))
    spk_legend = "、".join(f"{{{{spk:{sid}}}}}={name}" for sid, name in spk_map.items())
    hotwords_ctx = (
        f"领域专有词汇参考（纠偏同音错字用）：{'、'.join(cfg.asr_hotwords[:80])}\n"
        if cfg.asr_hotwords
        else ""
    )
    header_ctx = (
        f"当前会议标题：{title}\n"
        f"录制时间：{created_at}\n"
        f"会议时长：{dur_str}\n"
        f"发言段数：{len(segments)}\n"
        f"发言人对照表：{spk_legend}\n"
        f"{hotwords_ctx}\n"
        f"{_build_bookmarks_context(bookmarks)}"
    )

    if len(transcript_text) <= SINGLE_PASS_MAX_CHARS:
        t0 = time.monotonic()
        if on_progress:
            on_progress(30, f"正在流式调用 {model_override or cfg.llm_model} 生成结构化会议纪要...")
        user_msg = f"{header_ctx}以下是完整会议逐字稿：\n\n{transcript_text}"
        full_text = await _call_single_pass_streaming(
            cfg=cfg,
            system_prompt=sys_prompt,
            user_content=user_msg,
            speakers_map=spk_map,
            model_override=model_override,
            on_markdown_delta=on_delta,
        )
        result = parse_minutes_output(full_text, spk_map, segments)
        logger.info(
            "llm_minutes single_pass done: model=%s chars_in=%d chars_out=%d actions=%d hints=%d auto_title=%r elapsed=%.2fs",
            model_override or cfg.llm_model,
            len(transcript_text),
            len(result.summary_md),
            len(result.action_items),
            len(result.speaker_hints),
            result.auto_title,
            time.monotonic() - t0,
        )
        if on_progress:
            on_progress(100, "会议纪要生成完成")
        return result

    # Parallel Map-Reduce for ultra-long meetings (> 55,000 chars)
    lines = transcript_text.splitlines()
    chunks: list[str] = []
    idx_line = 0
    while idx_line < len(lines):
        cur: list[str] = []
        cur_len = 0
        start_line = idx_line
        while idx_line < len(lines) and (cur_len + len(lines[idx_line]) <= MAP_CHUNK_CHARS or not cur):
            cur.append(lines[idx_line])
            cur_len += len(lines[idx_line]) + 1
            idx_line += 1
        chunks.append("\n".join(cur))
        if idx_line < len(lines):
            idx_line = max(start_line + 1, idx_line - MAP_OVERLAP_LINES)

    map_sys = (
        "你是会议纪要提炼专家。请把下方这一段会议逐字稿提炼成高密度要点，"
        "务必保留发言人占位符 `{{spk:speaker_id}}`、关键数据、结论、待办事项、自报人名线索、"
        "时间戳和 `[seg_XXXX]` 片段编号，不遗漏重要细节。"
    )
    if on_progress:
        on_progress(25, f"超长会议，正在并发提炼 {len(chunks)} 个阶段要点...")

    sem = asyncio.Semaphore(3)
    done_cnt = 0

    async def map_one(ci: int, chunk_str: str) -> str:
        nonlocal done_cnt
        async with sem:
            part = ""
            part_reason = ""
            for map_attempt in range(2):
                part, part_reason = await _stream_chat_completion(
                    cfg,
                    messages=[
                        {"role": "system", "content": map_sys},
                        {"role": "user", "content": f"发言人对照表：{spk_legend}\n第 {ci}/{len(chunks)} 段逐字稿：\n\n{chunk_str}"},
                    ],
                    model_override=model_override,
                    max_tokens=2500,
                )
                if part_reason != "interrupted":
                    break
                if map_attempt == 0:
                    logger.warning("llm_minutes map chunk %d/%d interrupted, retrying once...", ci, len(chunks))
                    await asyncio.sleep(1.0)
                else:
                    raise RuntimeError(STREAM_INTERRUPTED_ERROR)
            if part_reason == "interrupted" or not part.strip():
                raise RuntimeError(STREAM_INTERRUPTED_ERROR)
            done_cnt += 1
            if on_progress:
                pct = int(25 + (done_cnt / len(chunks)) * 45)
                on_progress(pct, f"超长会议分段提炼完成 {done_cnt}/{len(chunks)}...")
            return f"### 第 {ci} 阶段提炼\n{part.strip()}"

    partials = await asyncio.gather(*(map_one(i, ch) for i, ch in enumerate(chunks, start=1)))

    if on_progress:
        on_progress(78, "正在汇总各阶段要点并流式输出最终会议纪要...")

    combined_notes = "\n\n".join(partials)
    full_text = await _call_single_pass_streaming(
        cfg=cfg,
        system_prompt=sys_prompt,
        user_content=f"{header_ctx}以下是整场会议的分段详细提炼，请整合并去重为一份完整的最终会议纪要：\n\n{combined_notes}",
        speakers_map=spk_map,
        model_override=model_override,
        on_markdown_delta=on_delta,
    )
    result = parse_minutes_output(full_text, spk_map, segments)
    if on_progress:
        on_progress(100, "会议纪要生成完成")
    return result
