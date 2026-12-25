// Streaming-safe, XSS-safe Markdown renderer with evidence timestamp/segment chips & {{spk:id}} live resolution.

import { escapeHtml, parseTimestampToSec, speakerColorVar } from "./store.js";
import { icon } from "./icons.js";

const META_MARKER = "---META_JSON---";

function stripStreamingMetaTail(md, streaming) {
  let text = String(md || "").replace(/\r\n/g, "\n");
  const idx = text.indexOf(META_MARKER);
  if (idx !== -1) {
    text = text.slice(0, idx);
  } else if (streaming) {
    // Hide partial "---META_JSON---" marker while tokens are still streaming in
    const partialMatch = text.match(/\n-{2,3}(?:M(?:E(?:T(?:A(?:_(?:J(?:S(?:O(?:N(?:-{0,3})?)?)?)?)?)?)?)?)?)?$/);
    if (partialMatch) {
      text = text.slice(0, partialMatch.index);
    }
  }
  return text.trimEnd();
}

function safeHref(url) {
  const trimmed = String(url || "").trim();
  if (/^(https?:\/\/|\/|#)/i.test(trimmed)) return trimmed;
  return "";
}

function formatInline(rawText, { speakers = {}, highlightSpeakerId = null } = {}) {
  // Step 1: Resolve {{spk:speaker_id}} placeholders via token placeholders before HTML escaping
  const tokens = [];
  const putToken = (html) => {
    const id = `\u0000TK${tokens.length}\u0000`;
    tokens.push(html);
    return id;
  };

  let s = String(rawText || "");

  // 1a. Inline code spans first so real code isn't mangled, while unwrapping backtick-wrapped evidence & speaker tokens
  const EVIDENCE_TOKEN_RE =
    /^(?:\s*(?:\[\d{1,2}:\d{2}(?::\d{2})?(?:\s*[|,]\s*#?(?:seg_)?[A-Za-z0-9_-]+)?\]|\[#?seg_[A-Za-z0-9_-]+\])[\s,，、]*)+$/;
  const SPK_PLACEHOLDER_RE = /^\{\{spk:([A-Za-z0-9_-]+)\}\}$/;
  const speakerNameToId = new Map();
  for (const [sid, sname] of Object.entries(speakers || {})) {
    const trimmedName = String(sname || "").trim();
    if (trimmedName && !speakerNameToId.has(trimmedName)) {
      speakerNameToId.set(trimmedName, sid);
    }
  }

  s = s.replace(/`([^`\n]+)`/g, (full, code) => {
    const trimmedCode = code.trim();
    if (EVIDENCE_TOKEN_RE.test(trimmedCode)) {
      return trimmedCode;
    }
    if (SPK_PLACEHOLDER_RE.test(trimmedCode)) {
      return trimmedCode;
    }
    if (speakerNameToId.has(trimmedCode)) {
      return `{{spk:${speakerNameToId.get(trimmedCode)}}}`;
    }
    return putToken(`<code>${escapeHtml(code)}</code>`);
  });

  // 1b. Speaker placeholders {{spk:id}}
  s = s.replace(/\{\{spk:([A-Za-z0-9_-]+)\}\}/g, (_, spkId) => {
    const name = speakers[spkId] || spkId;
    const flash = highlightSpeakerId && highlightSpeakerId === spkId ? " md-spk-flash" : "";
    const color = speakerColorVar(spkId);
    return putToken(
      `<span class="md-spk${flash}" data-speaker-id="${escapeHtml(spkId)}" style="--spk-c:${color}">${escapeHtml(name)}</span>`
    );
  });

  // 1c. Evidence anchors:
  // Fuse adjacent `[00:00] [seg_0001]` or `[seg_0001] [00:00]` into a SINGLE button carrying both data-sec & data-seg-id.
  const makeEvidenceChip = (ts, segId) => {
    const sec = parseTimestampToSec(ts);
    const segAttr = segId ? ` data-seg-id="${escapeHtml(segId)}"` : "";
    return putToken(
      `<button type="button" class="ts-chip" data-action="seek-evidence" data-sec="${sec}" data-ts="${escapeHtml(ts)}"${segAttr} title="点击定位原话与录屏 ${escapeHtml(ts)}">${escapeHtml(ts)}</button>`
    );
  };

  s = s.replace(
    /\[(\d{1,2}:\d{2}(?::\d{2})?)\]\s*\[#?(seg_[A-Za-z0-9_-]+)\]/g,
    (_, ts, segId) => makeEvidenceChip(ts, segId)
  );

  s = s.replace(
    /\[#?(seg_[A-Za-z0-9_-]+)\]\s*\[(\d{1,2}:\d{2}(?::\d{2})?)\]/g,
    (_, segId, ts) => makeEvidenceChip(ts, segId)
  );

  // Supports `[14:22]`, `[01:14:22]`, `[14:22|seg_12]`, `[14:22, #seg_12]`
  s = s.replace(
    /\[(\d{1,2}:\d{2}(?::\d{2})?)(?:\s*[|,]\s*#?([A-Za-z0-9_-]+))?\]/g,
    (_, ts, segId) => makeEvidenceChip(ts, segId)
  );

  // Standalone `[seg_12]` / `[#seg_12]` without adjacent timestamp
  s = s.replace(/\[#?(seg_[A-Za-z0-9_-]+)\]/g, (_, segId) => {
    return putToken(
      `<button type="button" class="ts-chip ts-chip-seg" data-action="seek-evidence" data-seg-id="${escapeHtml(segId)}" title="定位原话证据">原话</button>`
    );
  });

  // 1d. Markdown links [label](url)
  s = s.replace(/\[([^\]]+)\]\(([^)\s]+)\)/g, (_, label, url) => {
    const clean = safeHref(url);
    if (!clean) return escapeHtml(label);
    return putToken(
      `<a href="${escapeHtml(clean)}" target="_blank" rel="noopener noreferrer">${escapeHtml(label)}</a>`
    );
  });

  // Step 2: Escape remaining plain text
  s = escapeHtml(s);

  // Step 3: Bold, italic, strikethrough
  s = s.replace(/\*\*(.+?)\*\*/g, "<strong>$1</strong>");
  s = s.replace(/(^|[^*])\*([^*\n]+)\*(?!\*)/g, "$1<em>$2</em>");
  s = s.replace(/~~(.+?)~~/g, "<del>$1</del>");

  // Step 4: Restore tokenized HTML snippets
  s = s.replace(/\u0000TK(\d+)\u0000/g, (_, idx) => tokens[Number(idx)] || "");
  return s;
}

export function renderMarkdown(rawMd, options = {}) {
  const { speakers = {}, streaming = false, highlightSpeakerId = null, renamedName = null } = options;
  const cleaned = stripStreamingMetaTail(rawMd, streaming);

  if (!cleaned.trim()) {
    if (streaming) {
      return `<div class="stream-placeholder"><span class="stream-cursor"></span>正在流式生成结构化会议纪要...</div>`;
    }
    return "";
  }

  const lines = cleaned.split("\n");
  const out = [];
  let listType = null; // "ul" | "ol" | null
  let inTable = false;
  let inCode = false;
  let codeLang = "";
  let codeLines = [];

  const closeBlocks = () => {
    if (listType) {
      out.push(`</${listType}>`);
      listType = null;
    }
    if (inTable) {
      out.push("</tbody></table></div>");
      inTable = false;
    }
  };

  for (let i = 0; i < lines.length; i++) {
    const rawLine = lines[i];
    const trimmed = rawLine.trim();

    // Fenced code blocks ```lang
    if (trimmed.startsWith("```")) {
      if (!inCode) {
        closeBlocks();
        inCode = true;
        codeLang = trimmed.slice(3).trim();
        codeLines = [];
      } else {
        const codeContent = codeLines.join("\n");
        out.push(
          `<div class="md-code-block"><div class="md-code-head"><span>${escapeHtml(codeLang || "code")}</span><button type="button" class="btn-micro" data-action="copy-code">${icon("copy", "ico-xs")}<span>复制</span></button></div><pre><code>${escapeHtml(codeContent)}</code></pre></div>`
        );
        inCode = false;
        codeLang = "";
        codeLines = [];
      }
      continue;
    }

    if (inCode) {
      codeLines.push(rawLine);
      continue;
    }

    if (!trimmed) {
      closeBlocks();
      continue;
    }

    // Markdown table
    if (trimmed.startsWith("|") && trimmed.endsWith("|") && trimmed.length > 2) {
      if (listType) {
        out.push(`</${listType}>`);
        listType = null;
      }
      const cells = trimmed
        .slice(1, -1)
        .split("|")
        .map((c) => c.trim());
      if (cells.every((c) => /^:?-{2,}:?$/.test(c))) {
        continue;
      }
      if (!inTable) {
        inTable = true;
        out.push(
          `<div class="md-table-wrap"><table><thead><tr>${cells
            .map((c) => `<th>${formatInline(c, options)}</th>`)
            .join("")}</tr></thead><tbody>`
        );
      } else {
        out.push(
          `<tr>${cells.map((c) => `<td>${formatInline(c, options)}</td>`).join("")}</tr>`
        );
      }
      continue;
    } else if (inTable) {
      out.push("</tbody></table></div>");
      inTable = false;
    }

    // Headings
    const hMatch = trimmed.match(/^(#{1,4})\s+(.+)$/);
    if (hMatch) {
      closeBlocks();
      const lvl = hMatch[1].length;
      out.push(`<h${lvl}>${formatInline(hMatch[2], options)}</h${lvl}>`);
      continue;
    }

    // Horizontal rule
    if (/^(-{3,}|\*{3,})$/.test(trimmed)) {
      closeBlocks();
      out.push("<hr />");
      continue;
    }

    // Blockquote
    if (trimmed.startsWith("> ")) {
      closeBlocks();
      out.push(`<blockquote>${formatInline(trimmed.slice(2), options)}</blockquote>`);
      continue;
    }

    // Task list item: - [ ] or - [x]
    const taskMatch = trimmed.match(/^[-*+]\s+\[([ xX])\]\s+(.+)$/);
    if (taskMatch) {
      if (listType !== "ul") {
        closeBlocks();
        out.push('<ul class="md-task-list">');
        listType = "ul";
      }
      const checked = taskMatch[1].toLowerCase() === "x";
      out.push(
        `<li class="md-task-item${checked ? " is-done" : ""}"><span class="md-task-box">${checked ? icon("check", "ico-xs") : ""}</span><span>${formatInline(taskMatch[2], options)}</span></li>`
      );
      continue;
    }

    // Unordered list
    const ulMatch = trimmed.match(/^[-*+]\s+(.+)$/);
    if (ulMatch) {
      if (listType !== "ul") {
        closeBlocks();
        out.push("<ul>");
        listType = "ul";
      }
      out.push(`<li>${formatInline(ulMatch[1], options)}</li>`);
      continue;
    }

    // Ordered list (properly uses <ol> instead of <ul>!)
    const olMatch = trimmed.match(/^\d+\.\s+(.+)$/);
    if (olMatch) {
      if (listType !== "ol") {
        closeBlocks();
        out.push("<ol>");
        listType = "ol";
      }
      out.push(`<li>${formatInline(olMatch[1], options)}</li>`);
      continue;
    }

    // Plain paragraph
    closeBlocks();
    out.push(`<p>${formatInline(trimmed, options)}</p>`);
  }

  // Unclosed streaming code fence
  if (inCode) {
    out.push(
      `<div class="md-code-block"><div class="md-code-head"><span>${escapeHtml(codeLang || "code")}</span></div><pre><code>${escapeHtml(codeLines.join("\n"))}</code></pre></div>`
    );
  }
  closeBlocks();

  let html = out.join("\n");

  // Highlight recently renamed speaker text occurrences in plain rendered summary_md
  if (renamedName && renamedName.length >= 1) {
    const escapedName = escapeHtml(renamedName);
    const safePattern = escapedName.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
    // Only highlight inside text nodes (not inside HTML tags)
    html = html.replace(/(>[^<]+<)/g, (chunk) =>
      chunk.replace(new RegExp(safePattern, "g"), `<span class="md-spk-flash">${escapedName}</span>`)
    );
  }

  if (streaming) {
    html += `<span class="stream-cursor" aria-hidden="true"></span>`;
  }
  return html;
}
