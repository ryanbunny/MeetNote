// Lightweight slice-based reactive store & shared pure formatters (zero external dependencies)

const emitter = new EventTarget();

const savedTheme = (() => {
  try {
    return localStorage.getItem("meetnote.theme") || "system";
  } catch {
    return "system";
  }
})();

const savedSidebar = (() => {
  try {
    return localStorage.getItem("meetnote.sidebarCollapsed") === "1";
  } catch {
    return false;
  }
})();

const savedRate = (() => {
  try {
    const r = Number(localStorage.getItem("meetnote.playbackRate"));
    return Number.isFinite(r) && r >= 0.5 && r <= 3 ? r : 1;
  } catch {
    return 1;
  }
})();

const savedSplit = (() => {
  try {
    const v = Number(localStorage.getItem("meetnote.splitRatio"));
    return Number.isFinite(v) && v >= 32 && v <= 72 ? v : 55;
  } catch {
    return 55;
  }
})();

export const store = {
  env: {
    platform: "",
    menubarConnected: false,
    tencentMeetingRunning: false,
    tencentMeetingInCall: false,
    tencentMeetingActiveWindow: null,
    permissions: { screenRecording: true, microphone: "authorized" },
    displays: [],
    tencentWindows: [],
    audioInputs: [],
    shareableWindows: [],
    error: null,
  },
  live: {
    isRecording: false,
    isPaused: false,
    pausedSeconds: 0,
    meetingId: null,
    mode: "tencent_app",
    targetTitle: null,
    elapsedSeconds: 0,
    micLevel: 0,
    remoteLevel: 0,
    micMutedWarning: false,
    autoStarted: false,
    videoSourceMode: "auto",
    activeVideoKind: "meeting_window",
    activeMicName: null,
    micDeviceUid: null,
    micTestActive: false,
    micTestLevel: 0,
    micTestPeak: 0,
    lowDiskWarning: false,
  },
  micTest: {
    active: false,
    level: 0,
    peak: 0,
    deviceName: "",
    endsAt: 0,
  },
  meetings: [],
  pendingDeletedIds: new Set(),
  selectedId: null,
  detail: {
    meeting: null,
    segments: [],
    summary_md: "",
    summaryStreaming: false,
    streamBuffer: "",
    action_items: [],
    bookmarks: [],
    speaker_hints: [],
    meeting_dir: "",
  },
  player: {
    currentTime: 0,
    duration: 0,
    paused: true,
    rate: savedRate,
    activeSegIndex: -1,
    autoFollow: true,
    miniPinned: false,
    theater: false,
  },
  ui: {
    theme: savedTheme,
    sidebarCollapsed: savedSidebar,
    layoutMode: "split", // "split" | "summary" | "transcript"
    splitRatio: savedSplit,
    speakerFilter: "all",
    transcriptQuery: "",
    meetingQuery: "",
    meetingFilter: "all", // "all" | "pinned" | "archived"
    captureMode: "tencent_app",
    captureDisplayId: null,
    captureWindowId: null,
    captureTargetLabel: "",
    sseConnected: false,
    sseRole: "init",
    activeSpeakerPopover: null,
    editingSegId: null,
    editingActionId: null,
    addingAction: false,
    editingTags: false,
    auditionSpeakerId: null,
    auditionClipIndex: 0,
    auditionPlaying: false,
    showBookmarkComposer: false,
    mergeMode: false,
    mergeSelectedIds: new Set(),
    storageSummary: null,
    systemHealth: null,
    systemLogs: null,
  },
  settings: null,
};

export function subscribe(slice, handler) {
  const listener = (e) => handler(e.detail, store);
  emitter.addEventListener(slice, listener);
  return () => emitter.removeEventListener(slice, listener);
}

export function emit(slice, payload = null) {
  emitter.dispatchEvent(new CustomEvent(slice, { detail: payload }));
}

export function setSlice(slice, updater) {
  const prev = store[slice];
  const next = typeof updater === "function" ? updater(prev) : { ...prev, ...updater };
  store[slice] = next;
  emit(slice, next);
  return next;
}

export function patchDetail(patch, events = ["detail"]) {
  store.detail = { ...store.detail, ...patch };
  for (const ev of events) {
    emit(ev, store.detail);
  }
}

export function persistPref(key, value) {
  try {
    localStorage.setItem(`meetnote.${key}`, String(value));
  } catch {
    // ignore storage quota errors
  }
}

// ---------------- Pure Formatting & Safety Utilities ----------------

export function escapeHtml(str) {
  return String(str ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

/**
 * Highlights query matches on RAW plain text BEFORE escaping HTML.
 * Guarantees searching "amp", "lt", "quot", or "<tag>" never corrupts HTML entities or opens XSS.
 */
export function highlightPlainText(rawText, query) {
  const text = String(rawText ?? "");
  const q = String(query ?? "").trim();
  if (!q) return escapeHtml(text);

  const lowerText = text.toLowerCase();
  const lowerQ = q.toLowerCase();
  const len = lowerQ.length;
  if (!len) return escapeHtml(text);

  let out = "";
  let cursor = 0;
  let idx = lowerText.indexOf(lowerQ, cursor);
  while (idx !== -1) {
    if (idx > cursor) {
      out += escapeHtml(text.slice(cursor, idx));
    }
    out += `<mark>${escapeHtml(text.slice(idx, idx + len))}</mark>`;
    cursor = idx + len;
    idx = lowerText.indexOf(lowerQ, cursor);
  }
  if (cursor < text.length) {
    out += escapeHtml(text.slice(cursor));
  }
  return out;
}

export function fmtDuration(sec) {
  const s = Math.max(0, Math.floor(Number(sec) || 0));
  const h = Math.floor(s / 3600);
  const m = Math.floor((s % 3600) / 60);
  const r = s % 60;
  const pad = (n) => String(n).padStart(2, "0");
  return h > 0 ? `${pad(h)}:${pad(m)}:${pad(r)}` : `${pad(m)}:${pad(r)}`;
}

export function fmtBytes(bytes) {
  const b = Number(bytes) || 0;
  if (b <= 0) return "0 B";
  if (b < 1024) return `${b} B`;
  if (b < 1024 * 1024) return `${(b / 1024).toFixed(1)} KB`;
  if (b < 1024 * 1024 * 1024) return `${(b / (1024 * 1024)).toFixed(1)} MB`;
  return `${(b / (1024 * 1024 * 1024)).toFixed(2)} GB`;
}

export function parseTimestampToSec(ts) {
  const parts = String(ts || "")
    .trim()
    .split(":")
    .map(Number);
  if (parts.some((n) => !Number.isFinite(n))) return 0;
  if (parts.length === 3) return parts[0] * 3600 + parts[1] * 60 + parts[2];
  if (parts.length === 2) return parts[0] * 60 + parts[1];
  return Number(parts[0]) || 0;
}

/**
 * Deterministic speaker palette index (0..7). "me" always maps to 0 (emerald).
 */
export function speakerColorIndex(speakerId) {
  if (!speakerId || speakerId === "me") return 0;
  let hash = 0;
  for (let i = 0; i < speakerId.length; i++) {
    hash = (hash * 31 + speakerId.charCodeAt(i)) | 0;
  }
  return 1 + (Math.abs(hash) % 7);
}

export function speakerColorVar(speakerId) {
  return `var(--spk-${speakerColorIndex(speakerId)})`;
}

export function speakerSoftVar(speakerId) {
  return `var(--spk-${speakerColorIndex(speakerId)}-soft)`;
}

export function resolveCssColor(varName) {
  const raw = varName.startsWith("var(") ? varName.slice(4, -1) : varName;
  return getComputedStyle(document.documentElement).getPropertyValue(raw).trim();
}

export const stageMeta = {
  recording: { label: "录制中", tone: "recording", cls: "stage-recording", active: true },
  waiting_rejoin: { label: "等待续接", tone: "rejoin", cls: "stage-rejoin", active: true },
  queued: { label: "排队中", tone: "working", cls: "stage-working", active: true },
  compressing: { label: "封装中", tone: "working", cls: "stage-working", active: true },
  transcribing: { label: "转写中", tone: "working", cls: "stage-working", active: true },
  summarizing: { label: "写纪要", tone: "working", cls: "stage-working", active: true },
  completed: { label: "已完成", tone: "completed", cls: "stage-completed", active: false },
  failed: { label: "待重试", tone: "failed", cls: "stage-failed", active: false },
};

export function stageInfo(stage) {
  return stageMeta[stage] || { label: stage || "处理中", tone: "working", cls: "stage-working", active: true };
}

export function dateBucketLabel(isoStr) {
  if (!isoStr) return "更早";
  const d = new Date(String(isoStr).replace(" ", "T"));
  if (Number.isNaN(d.getTime())) return "更早";
  const now = new Date();
  const startOfToday = new Date(now.getFullYear(), now.getMonth(), now.getDate()).getTime();
  const target = new Date(d.getFullYear(), d.getMonth(), d.getDate()).getTime();
  const diffDays = Math.round((startOfToday - target) / 86400000);
  if (diffDays <= 0) return "今天";
  if (diffDays === 1) return "昨天";
  if (diffDays <= 7) return "近 7 天";
  return `${d.getFullYear()} 年 ${d.getMonth() + 1} 月`;
}

export function fmtSidebarDateTime(isoStr, bucket = "") {
  const raw = String(isoStr || "").trim();
  if (!raw) return "";
  const d = new Date(raw.replace(" ", "T"));
  if (Number.isNaN(d.getTime())) {
    return raw.slice(5, 16) || raw.slice(0, 16);
  }
  const pad = (n) => String(n).padStart(2, "0");
  const now = new Date();
  const startOfToday = new Date(now.getFullYear(), now.getMonth(), now.getDate()).getTime();
  const targetDay = new Date(d.getFullYear(), d.getMonth(), d.getDate()).getTime();
  const diffDays = Math.round((startOfToday - targetDay) / 86400000);
  const hhmm = `${pad(d.getHours())}:${pad(d.getMinutes())}`;

  if (diffDays <= 0) {
    return bucket === "今天" ? hhmm : `今天 ${hhmm}`;
  }
  const mmdd = `${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
  if (d.getFullYear() === now.getFullYear()) {
    return `${mmdd} ${hhmm}`;
  }
  return `${d.getFullYear()}-${mmdd} ${hhmm}`;
}

/**
 * O(log N) binary search for segment covering `ms` (with 220ms tail tolerance).
 * When overlapping segments exist (e.g. a long background/crosstalk segment spanning shorter turns),
 * prefers exact containment over tail tolerance, then the shortest (most specific) covering segment,
 * breaking ties by latest start time. Returns index in `segments`, or -1 if none active.
 */
export function findSegmentIndexAtMs(segments, ms) {
  if (!segments || !segments.length) return -1;
  let lo = 0;
  let hi = segments.length - 1;
  let rightIdx = -1;
  while (lo <= hi) {
    const mid = (lo + hi) >> 1;
    const seg = segments[mid];
    if (seg.begin_ms <= ms) {
      rightIdx = mid;
      lo = mid + 1;
    } else {
      hi = mid - 1;
    }
  }
  if (rightIdx === -1) return -1;

  const scanFloor = Math.max(0, rightIdx - 64);
  let bestExactIdx = -1;
  let bestExactDur = Infinity;
  let bestTailIdx = -1;
  let bestTailDur = Infinity;

  for (let i = rightIdx; i >= scanFloor; i--) {
    const s = segments[i];
    const endMs = s.end_ms ?? s.begin_ms;
    const dur = Math.max(0, endMs - s.begin_ms);
    if (ms <= endMs) {
      if (dur < bestExactDur) {
        bestExactDur = dur;
        bestExactIdx = i;
      }
    } else if (ms <= endMs + 220) {
      if (dur < bestTailDur) {
        bestTailDur = dur;
        bestTailIdx = i;
      }
    }
  }

  return bestExactIdx !== -1 ? bestExactIdx : bestTailIdx;
}

/**
 * Finds nearest segment index to `ms` (even in silence gaps, useful for timeline hover or jump).
 */
export function findNearestSegmentIndex(segments, ms) {
  if (!segments || !segments.length) return -1;
  const exact = findSegmentIndexAtMs(segments, ms);
  if (exact !== -1) return exact;
  let lo = 0;
  let hi = segments.length - 1;
  while (lo < hi) {
    const mid = (lo + hi) >> 1;
    if (segments[mid].begin_ms < ms) lo = mid + 1;
    else hi = mid;
  }
  if (lo > 0) {
    const prevDist = Math.abs(ms - segments[lo - 1].begin_ms);
    const curDist = Math.abs(segments[lo].begin_ms - ms);
    if (prevDist < curDist) return lo - 1;
  }
  return lo;
}

export async function api(url, opts = {}) {
  const res = await fetch(url, opts);
  const ct = res.headers.get("content-type") || "";
  const data = ct.includes("application/json") ? await res.json() : await res.text();
  if (!res.ok) {
    let err = "";
    if (typeof data === "object" && data) {
      if (typeof data.detail === "string") err = data.detail;
      else if (Array.isArray(data.detail)) err = data.detail.map((d) => d.msg || JSON.stringify(d)).join("; ");
      else if (data.error) err = String(data.error);
    }
    throw new Error(err || String(data) || `HTTP ${res.status}`);
  }
  return data;
}
