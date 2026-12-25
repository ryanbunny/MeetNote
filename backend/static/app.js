import { hydrateIcons, icon } from "./js/icons.js";
import {
  api,
  dateBucketLabel,
  escapeHtml,
  findNearestSegmentIndex,
  findSegmentIndexAtMs,
  fmtBytes,
  fmtDuration,
  fmtSidebarDateTime,
  highlightPlainText,
  patchDetail,
  persistPref,
  resolveCssColor,
  setSlice,
  speakerColorVar,
  stageInfo,
  stageMeta,
  store,
} from "./js/store.js";
import { SharedSSEClient } from "./js/sse.js";
import { renderMarkdown } from "./js/markdown.js";
import { SwimlaneTimeline } from "./js/timeline.js";
import { VirtualTranscriptList } from "./js/virtual-list.js";
import { ModelComboBoxManager } from "./js/model-combobox.js";

// ============================================================================
// DOM References & Component Instances
// ============================================================================

const $ = (id) => document.getElementById(id);

let sseClient = null;
let timeline = null;
let vlist = null;
let modelCombos = null;

// Media & Waveform Runtime
let liveWaveRaf = 0;
let liveWaveState = { mic: 0, remote: 0, targetMic: 0, targetRemote: 0, history: [] };
let lastLiveVideoIconName = "video";
let lastLivePauseIconName = "pause";
let liveVideoSwitchPending = false;
let livePausePending = false;
let micTestRaf = 0;
let micTestCountdownTimer = null;
let micTestWaveState = { level: 0, targetLevel: 0, peak: 0 };
let pendingImportFiles = [];
let miniDismissed = false;
let miniPipRaf = 0;
let currentMediaUrl = "";
let currentMediaVersion = "";
let mediaRecoveryAttempts = 0;
let mediaRecovering = false;
let mediaStallTimer = null;
const scrubState = {
  active: false,
  wasPlaying: false,
  lastSeekTs: 0,
  throttleTimer: null,
  pendingSec: null,
  lastTargetSec: null,
};

// Web Audio Audition Runtime
let audioCtx = null;
let auditionSource = null;
let auditionAnalyser = null;
let auditionRaf = 0;
let auditionClipCounts = new Map(); // speakerId -> clip count

// Debounce / Streaming / Skeleton Timers
let skeletonTimer = null;
let streamRenderRaf = 0;
let transcriptSearchTimer = null;
let transcriptComposing = false;
let cmdSearchTimer = null;
let cmdItems = [];
let cmdActiveIdx = 0;
let pendingDeleteTimers = new Map(); // meetingId -> { timer, meeting }
let confirmCallback = null;
let highlightRenamedName = null;
let highlightRenamedTimer = null;

// Local Rejoin Grace Countdown Runtime (single-shot setTimeout, zero polling)
let rejoinCountdownTimer = null;
let rejoinCountdownMeetingId = null;
const rejoinObservedInitialSec = new Map(); // meetingId -> { deadline, totalSec }

const SPEED_STEPS = [0.75, 1, 1.25, 1.5, 1.75, 2];

// ============================================================================
// Toast System (Animated + Optional Undo Action)
// ============================================================================

function toast(msg, type = "info", { actionLabel = null, onAction = null, duration = 3800 } = {}) {
  const container = $("toastContainer");
  if (!container) return;

  const el = document.createElement("div");
  el.className = `toast is-${type}`;
  el.innerHTML = `<span class="toast-dot"></span><span class="toast-msg">${escapeHtml(msg)}</span>`;

  let closed = false;
  const dismiss = () => {
    if (closed) return;
    closed = true;
    el.classList.add("is-leaving");
    setTimeout(() => el.remove(), 170);
  };

  if (actionLabel && typeof onAction === "function") {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "toast-action";
    btn.textContent = actionLabel;
    btn.addEventListener("click", () => {
      dismiss();
      onAction();
    });
    el.appendChild(btn);
  }

  container.appendChild(el);
  if (duration > 0) {
    setTimeout(dismiss, duration);
  }
  return dismiss;
}

// Clean Native <dialog> Confirm Helper (Zero window.confirm)
function openConfirmDialog({ title, body, okText = "确认", onConfirm }) {
  $("confirmTitle").textContent = title;
  $("confirmBody").textContent = body;
  $("confirmOkBtn").textContent = okText;
  confirmCallback = onConfirm;
  $("confirmDialog").showModal();
}

// ============================================================================
// Theme & Shell Layout Controllers
// ============================================================================

function applyTheme(theme, { persist = true, syncBackend = false } = {}) {
  const normalized = ["system", "light", "dark"].includes(theme) ? theme : "system";
  store.ui.theme = normalized;
  document.documentElement.setAttribute("data-theme", normalized);

  const iconName = normalized === "dark" ? "moon" : normalized === "light" ? "sun" : "monitor";
  const labelMap = { system: "跟随系统", light: "浅色瓷白", dark: "暗色石墨" };
  const host = $("themeIconHost");
  if (host) host.innerHTML = icon(iconName, "ico");
  const btn = $("themeToggleBtn");
  if (btn) btn.title = `当前外观：${labelMap[normalized]}（点击切换）`;

  if (persist) persistPref("theme", normalized);
  timeline?.refreshTheme();
  if (store.ui.activeSpeakerPopover && !store.ui.auditionPlaying) {
    drawIdleAuditionWave();
  }
  if ($("settingsDialog")?.open && !store.micTest.active) {
    drawIdleMicTestMeter();
  }

  if (syncBackend) {
    api("/api/settings", {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ theme: normalized }),
    }).catch(() => {});
  }
}

function cycleTheme() {
  const order = ["system", "light", "dark"];
  const next = order[(order.indexOf(store.ui.theme) + 1) % order.length];
  applyTheme(next, { persist: true, syncBackend: true });
  sseClient?.broadcastLocal("theme.changed", { theme: next });
}

function applySidebarState(collapsed) {
  store.ui.sidebarCollapsed = Boolean(collapsed);
  $("appShell").classList.toggle("sidebar-collapsed", store.ui.sidebarCollapsed);
  persistPref("sidebarCollapsed", store.ui.sidebarCollapsed ? "1" : "0");
  // Let CSS transition finish then crisp-resize canvas
  setTimeout(() => timeline?.resizeAndDraw(), 240);
}

function applyLayoutMode(mode) {
  const valid = ["split", "summary", "transcript"].includes(mode) ? mode : "split";
  store.ui.layoutMode = valid;
  const split = $("workbenchSplit");
  split.classList.remove("mode-summary", "mode-transcript");
  if (valid === "summary") split.classList.add("mode-summary");
  if (valid === "transcript") split.classList.add("mode-transcript");

  document.querySelectorAll("#layoutModeGroup .seg-opt").forEach((b) => {
    b.classList.toggle("is-active", b.dataset.layout === valid);
  });

  if (valid !== "summary") {
    requestAnimationFrame(() => vlist?.renderNow());
  }
}

function applySplitRatio(pct) {
  const clamped = Math.max(32, Math.min(72, Number(pct) || 55));
  store.ui.splitRatio = clamped;
  document.documentElement.style.setProperty("--split-left", `${clamped}%`);
  persistPref("splitRatio", clamped);
}

// ============================================================================
// Platform Adaptation (macOS zero-change default + Windows-native labels/keys)
// ============================================================================

function isWindowsPlatform() {
  const p = store.env?.platform || store.ui.systemHealth?.platform || "";
  if (p) return p === "windows";
  return /Windows/i.test(navigator.userAgent || "");
}

function applyPlatformAdaptations() {
  const isWin = isWindowsPlatform();
  const modSearch = isWin ? "Ctrl+K" : "⌘K";
  const modSidebar = isWin ? "Ctrl+\\" : "⌘\\";

  document.documentElement.dataset.platform = isWin ? "windows" : (store.env?.platform || "darwin");

  const sidebarBtn = $("sidebarToggleBtn");
  if (sidebarBtn) sidebarBtn.title = `折叠/展开会议列表 (${modSidebar})`;

  const cmdKbd = $("cmdTriggerKbd");
  if (cmdKbd) cmdKbd.textContent = modSearch;

  const step1 = $("homeStep1Desc");
  if (step1) {
    step1.textContent = isWin
      ? "从右上角或系统托盘手动录制。自动开录默认关闭。"
      : "从右上角或菜单栏手动录制。自动开录默认关闭。";
  }

  const step3 = $("homeStep3Desc");
  if (step3) {
    step3.textContent = `悬停或点击纪要时间戳秒跳原话与画面，支持 ${modSearch} 跨会议全文检索。`;
  }

  const revealBtn = $("revealDirBtn");
  if (revealBtn) {
    const revealLabel = isWin ? "在资源管理器中打开目录" : "在访达中打开目录";
    revealBtn.title = revealLabel;
    revealBtn.setAttribute("aria-label", revealLabel);
  }

  const themeSysOpt = $("setThemeSystemOpt");
  if (themeSysOpt) {
    themeSysOpt.textContent = isWin
      ? "跟随 Windows 系统外观（推荐）"
      : "跟随 macOS 系统外观（推荐）";
  }

  const exportDirInput = $("setExportDir");
  if (exportDirInput) {
    exportDirInput.placeholder = isWin
      ? "C:\\Users\\你的用户名\\Documents\\Obsidian\\Meetings"
      : "/Users/你的用户名/Documents/Obsidian/Meetings";
  }

  const permTitle = $("permDialogTitle");
  if (permTitle) {
    permTitle.textContent = isWin ? "Windows 音频与窗口捕获状态" : "macOS 录屏与麦克风权限引导";
  }

  const permLead = $("permDialogLead");
  if (permLead) {
    permLead.textContent = isWin
      ? "Windows 原生通过 WASAPI 与窗口捕获录制，无需 macOS 录屏弹窗；如麦克风无声请在 Windows 隐私设置中开启桌面应用访问权限。"
      : "一次性授权后，使用固定本机证书签名的 MeetNote 将持久保留权限，无需重复弹窗。";
  }

  const permOpenScreenBtn = $("permOpenScreenBtn");
  if (permOpenScreenBtn) {
    permOpenScreenBtn.classList.toggle("hidden", isWin);
    if (!isWin) {
      permOpenScreenBtn.textContent = "打开系统录屏设置";
      permOpenScreenBtn.title = "打开 macOS 录屏与系统录音设置，并同时弹出置顶可拖拽引导浮窗";
    }
  }

  const permMacGuideTip = $("permMacGuideTip");
  if (permMacGuideTip) {
    permMacGuideTip.classList.toggle("hidden", isWin);
  }

  const permOpenMicBtn = $("permOpenMicBtn");
  if (permOpenMicBtn) {
    permOpenMicBtn.textContent = isWin ? "打开 Windows 麦克风隐私设置" : "打开麦克风设置";
  }

  renderHomeOverview();
}

// ============================================================================
// Environment & Live Recording Topbar + 60fps Interpolated Micro-Waveform
// ============================================================================

function renderEnvironment() {
  applyPlatformAdaptations();
  const env = store.env || {};
  const isWin = isWindowsPlatform();
  const btn = $("envStatusBtn");
  const dot = $("envStatusDot");
  const lbl = $("envStatusLabel");
  const perms = env.permissions || {};
  const micBlocked =
    perms.microphone &&
    perms.microphone !== "authorized" &&
    perms.microphone !== "notDetermined" &&
    perms.microphone !== "unknown";
  const needPerm = isWin
    ? Boolean(micBlocked)
    : perms.screenRecording === false ||
      (perms.microphone && perms.microphone !== "authorized" && perms.microphone !== "notDetermined");

  btn.classList.remove("is-warn", "is-call", "is-clickable");
  dot.className = "status-dot";

  if (needPerm) {
    btn.classList.add("is-warn", "is-clickable");
    dot.classList.add("warn");
    lbl.textContent = isWin ? "麦克风受限" : "需授权限";
    btn.title =
      env.error ||
      (isWin ? "点击查看 Windows 音频与窗口捕获状态" : "点击查看 macOS 录屏与麦克风授权引导");
  } else if (env.tencentMeetingInCall) {
    btn.classList.add("is-call");
    dot.classList.add("live");
    lbl.textContent = "腾讯会议通话中";
    btn.title = env.tencentMeetingActiveWindow || "检测到腾讯会议正在通话";
  } else if (env.tencentMeetingRunning) {
    dot.classList.add("ok");
    lbl.textContent = "腾讯会议就绪";
    btn.title = env.tencentMeetingActiveWindow || "腾讯会议已运行";
  } else if (env.menubarConnected) {
    dot.classList.add("ok");
    lbl.textContent = "已就绪";
    btn.title = isWin
      ? "MeetNote 右下角系统托盘已连接，等待腾讯会议"
      : "MeetNoteBar 菜单栏已连接，等待腾讯会议";
  } else {
    lbl.textContent = "待机";
    btn.title = isWin
      ? "右下角系统托盘未连接，请先启动 MeetNote"
      : "菜单栏未连接，可先通过 ./start.sh 启动";
  }

  $("permBanner").classList.toggle("hidden", !needPerm);
  if (needPerm) {
    $("permBannerText").textContent =
      env.error ||
      (isWin
        ? "Windows 麦克风隐私权限被拒绝，请在「设置 → 隐私和安全性 → 麦克风」中允许桌面应用访问。"
        : "尚未授予 macOS 录屏或麦克风权限，授权并征得参会人同意后再录制。");
  }

  renderRecordModeMenu();
  if ($("settingsDialog")?.open) {
    populateMicDeviceOptions($("setMicDeviceUid")?.value ?? store.settings?.mic_device_uid ?? "");
  }
}

function resolveLiveVideoSourceMeta(live) {
  const kind = live?.activeVideoKind || "meeting_window";
  const targetTitle = String(live?.targetTitle || "").trim();
  switch (kind) {
    case "self_share_window": {
      const label = targetTitle.startsWith("自共享窗口：") ? targetTitle : "自共享窗口（自动）";
      return { label, iconName: "monitor", toneClass: "is-self-share" };
    }
    case "self_share_display":
      return { label: "自共享屏幕（自动）", iconName: "monitor", toneClass: "is-self-share" };
    case "manual_display":
      return { label: "当前屏幕（手动）", iconName: "monitor", toneClass: "is-manual-display" };
    case "display":
      return { label: "整个屏幕", iconName: "monitor", toneClass: "" };
    default:
      return live?.videoSourceMode === "meeting_window"
        ? { label: "会议室窗口（锁定）", iconName: "appWindow", toneClass: "" }
        : { label: "会议室窗口", iconName: "video", toneClass: "" };
  }
}

function renderRecordModeMenu() {
  const mode = store.ui.captureMode || "tencent_app";
  const selDisp = store.ui.captureDisplayId;
  const selWin = store.ui.captureWindowId;

  $("modeCheckTencent")?.classList.toggle("hidden", mode !== "tencent_app");
  $("modeCheckDisplay")?.classList.toggle("hidden", !(mode === "display" && !selDisp));
  document.querySelectorAll('#recordModeMenu > [data-action="select-capture-mode"]').forEach((item) => {
    const isDefaultDisp = item.dataset.mode === "display" && !item.dataset.displayId;
    const isSel =
      (item.dataset.mode === "tencent_app" && mode === "tencent_app") ||
      (isDefaultDisp && mode === "display" && !selDisp);
    item.classList.toggle("is-selected", isSel);
  });

  // Displays list (A7)
  const displays = Array.isArray(store.env?.displays) ? store.env.displays : [];
  const dispSec = $("recordDisplaysSection");
  const dispList = $("recordDisplaysList");
  const dispCount = $("recordDisplaysCount");
  if (dispSec && dispList) {
    dispSec.classList.toggle("hidden", displays.length === 0);
    if (dispCount) dispCount.textContent = String(displays.length);
    dispList.innerHTML = displays
      .map((d, idx) => {
        const did = d.displayId ?? d.display_id ?? "";
        const isMain = Boolean(d.isMain ?? d.is_main);
        const label = `显示器 ${idx + 1}`;
        const displayTitle = isMain ? `${label}（主屏）` : label;
        const dims = d.width && d.height ? `${d.width}×${d.height}` : "";
        const isSel = mode === "display" && selDisp !== null && String(selDisp) === String(did);
        return `
          <button type="button" class="menu-item${isSel ? " is-selected" : ""}" data-action="select-capture-mode" data-mode="display" data-display-id="${escapeHtml(did)}" data-target-label="${escapeHtml(displayTitle)}">
            <span class="menu-item-left">
              ${icon("monitor", "ico-xs")}
              <span class="menu-item-col">
                <span class="menu-item-title">${escapeHtml(displayTitle)}</span>
                ${dims ? `<span class="menu-item-sub mono">${escapeHtml(dims)}</span>` : ""}
              </span>
            </span>
            <span class="menu-check${isSel ? "" : " hidden"}">${icon("check", "ico-xs")}</span>
          </button>
        `;
      })
      .join("");
  }

  // Shareable Windows list (A7)
  const windows = Array.isArray(store.env?.shareableWindows) ? store.env.shareableWindows : [];
  const winSec = $("recordWindowsSection");
  const winList = $("recordWindowsList");
  const winCount = $("recordWindowsCount");
  if (winSec && winList) {
    winSec.classList.toggle("hidden", windows.length === 0);
    if (winCount) winCount.textContent = String(windows.length);
    winList.innerHTML = windows
      .map((w) => {
        const wid = w.windowId ?? w.window_id ?? "";
        const appName = String(w.appName || w.app_name || "应用窗口").trim();
        const title = String(w.title || "").trim();
        const displayTitle = title || appName;
        const dims = w.width && w.height ? `${w.width}×${w.height}` : "";
        const sub = title && title !== appName ? `${appName}${dims ? ` · ${dims}` : ""}` : dims;
        const isSel = mode === "window" && selWin !== null && String(selWin) === String(wid);
        return `
          <button type="button" class="menu-item${isSel ? " is-selected" : ""}" data-action="select-capture-mode" data-mode="window" data-window-id="${escapeHtml(wid)}" data-target-label="${escapeHtml(displayTitle)}" title="${escapeHtml(`${appName}: ${displayTitle}`)}">
            <span class="menu-item-left">
              ${icon("appWindow", "ico-xs")}
              <span class="menu-item-col">
                <span class="menu-item-title">${escapeHtml(displayTitle)}</span>
                ${sub ? `<span class="menu-item-sub">${escapeHtml(sub)}</span>` : ""}
              </span>
            </span>
            <span class="menu-check${isSel ? "" : " hidden"}">${icon("check", "ico-xs")}</span>
          </button>
        `;
      })
      .join("");
  }
}

function renderLiveRecording() {
  const live = store.live || {};
  const btn = $("recordToggleBtn");
  const caret = $("recordModeBtn");
  const txt = $("recordBtnText");
  const wave = $("liveWaveCanvas");
  const mutedChip = $("micMutedChip");
  const banner = $("liveRecBanner");

  if (live.isRecording) {
    const isPaused = Boolean(live.isPaused);
    btn.classList.add("is-recording");
    btn.classList.toggle("is-paused", isPaused);
    caret.classList.add("hidden");
    wave.classList.remove("hidden");
    txt.textContent = isPaused ? `已暂停 ${fmtDuration(live.elapsedSeconds)}` : `停止 ${fmtDuration(live.elapsedSeconds)}`;
    mutedChip.classList.toggle("hidden", isPaused || !live.micMutedWarning);

    if (store.micTest.active) {
      resetMicTestLocalState();
    }

    if (banner) {
      banner.classList.remove("hidden");
      banner.classList.toggle("is-paused", isPaused);
      const dot = $("liveRecDot");
      if (dot) dot.className = isPaused ? "status-dot warn" : "status-dot live";
      $("livePausedBadge")?.classList.toggle("hidden", !isPaused);

      const targetEl = $("liveRecTargetLabel");
      if (targetEl) {
        const fallbackLbl =
          live.mode === "tencent_app" ? "腾讯会议" : live.mode === "window" ? "共享窗口" : "整个屏幕";
        targetEl.textContent = formatTargetTitle(live.targetTitle, fallbackLbl) || "正在录制会议";
      }

      const pauseBtn = $("livePauseResumeBtn");
      const pauseLabel = $("livePauseResumeLabel");
      const pauseIcon = $("livePauseResumeIcon");
      if (pauseBtn) pauseBtn.classList.toggle("is-paused", isPaused);
      if (pauseLabel) pauseLabel.textContent = isPaused ? "继续录制" : "暂停";
      const nextPauseIco = isPaused ? "play" : "pause";
      if (pauseIcon && lastLivePauseIconName !== nextPauseIco) {
        lastLivePauseIconName = nextPauseIco;
        pauseIcon.innerHTML = icon(nextPauseIco, "ico-xs");
      }

      const srcMeta = resolveLiveVideoSourceMeta(live);
      const badge = $("liveVideoSourceBadge");
      const badgeLabel = $("liveVideoSourceLabel");
      const badgeIcon = $("liveVideoSourceIcon");
      if (badge) {
        badge.classList.toggle("is-self-share", srcMeta.toneClass === "is-self-share");
        badge.classList.toggle("is-manual-display", srcMeta.toneClass === "is-manual-display");
      }
      if (badgeLabel && badgeLabel.textContent !== srcMeta.label) {
        badgeLabel.textContent = srcMeta.label;
      }
      if (badgeIcon && lastLiveVideoIconName !== srcMeta.iconName) {
        lastLiveVideoIconName = srcMeta.iconName;
        badgeIcon.innerHTML = icon(srcMeta.iconName, "ico-xs");
      }

      const micChip = $("liveMicChip");
      const micNameEl = $("liveMicNameLabel");
      const micName = String(live.activeMicName || "").trim();
      if (micChip && micNameEl) {
        micChip.classList.toggle("hidden", !micName);
        if (micName && micNameEl.textContent !== micName) {
          micNameEl.textContent = micName;
        }
      }

      $("liveDiskWarnChip")?.classList.toggle("hidden", !live.lowDiskWarning);

      const switchWrap = $("liveSourceSwitch");
      const canHotSwitch = live.mode === "tencent_app";
      if (switchWrap) {
        switchWrap.classList.toggle("hidden", !canHotSwitch);
        const curSourceMode = ["auto", "meeting_window", "display"].includes(live.videoSourceMode)
          ? live.videoSourceMode
          : "auto";
        $("liveSrcAutoBtn")?.classList.toggle("is-active", curSourceMode === "auto");
        $("liveSrcRoomBtn")?.classList.toggle("is-active", curSourceMode === "meeting_window");
        $("liveSrcDisplayBtn")?.classList.toggle("is-active", curSourceMode === "display");
      }
    }

    liveWaveState.targetMic = isPaused ? 0 : Math.max(0, Math.min(1, Number(live.micLevel) || 0));
    liveWaveState.targetRemote = isPaused ? 0 : Math.max(0, Math.min(1, Number(live.remoteLevel) || 0));
    startLiveWaveLoop();
  } else {
    btn.classList.remove("is-recording", "is-paused");
    caret.classList.remove("hidden");
    wave.classList.add("hidden");
    mutedChip.classList.add("hidden");
    banner?.classList.add("hidden");
    banner?.classList.remove("is-paused");
    if (store.ui.captureMode === "window") {
      txt.textContent = "录制窗口";
    } else if (store.ui.captureMode === "display") {
      txt.textContent = store.ui.captureDisplayId ? "录制指定屏" : "录制全屏";
    } else {
      txt.textContent = "开始录制";
    }
    stopLiveWaveLoop();
  }

  renderRecordModeMenu();
  renderRecordRejoinMenu();
}

function startLiveWaveLoop() {
  if (liveWaveRaf) return;
  const canvas = $("liveWaveCanvas");
  const ctx = canvas?.getContext("2d");
  if (!ctx) return;

  const drawFrame = () => {
    if (!store.live.isRecording) {
      liveWaveRaf = 0;
      return;
    }
    // Smooth exponential interpolation (60fps from 12-15Hz SSE meters)
    liveWaveState.mic += (liveWaveState.targetMic - liveWaveState.mic) * 0.28;
    liveWaveState.remote += (liveWaveState.targetRemote - liveWaveState.remote) * 0.28;

    const W = canvas.width;
    const H = canvas.height;
    ctx.clearRect(0, 0, W, H);

    const cMic = store.live.isPaused ? resolveCssColor("--warn") || "orange" : resolveCssColor("--spk-0") || "lime";
    const cRem = store.live.isPaused ? resolveCssColor("--wave-idle") || "gray" : resolveCssColor("--spk-1") || "deepskyblue";
    const bars = 8;
    const gap = 3;
    const barW = Math.floor((W - (bars - 1) * gap) / bars);
    const t = performance.now() * 0.008;

    for (let i = 0; i < bars; i++) {
      const isMic = i < 4;
      const base = isMic ? liveWaveState.mic : liveWaveState.remote;
      const shimmer = store.live.isPaused ? 0.5 : 0.72 + 0.28 * Math.sin(t + i * 1.45);
      const norm = store.live.isPaused ? 0.18 : Math.min(1, Math.max(0.14, base * 1.65 * shimmer));
      const bh = Math.max(4, Math.round(norm * (H - 4)));
      const x = i * (barW + gap);
      const y = Math.round((H - bh) / 2);

      ctx.fillStyle = isMic ? cMic : cRem;
      ctx.beginPath();
      ctx.roundRect(x, y, barW, bh, 2);
      ctx.fill();
    }

    liveWaveRaf = requestAnimationFrame(drawFrame);
  };
  liveWaveRaf = requestAnimationFrame(drawFrame);
}

function stopLiveWaveLoop() {
  if (liveWaveRaf) {
    cancelAnimationFrame(liveWaveRaf);
    liveWaveRaf = 0;
  }
  liveWaveState.mic = 0;
  liveWaveState.remote = 0;
  liveWaveState.targetMic = 0;
  liveWaveState.targetRemote = 0;
}

// ============================================================================
// Sidebar: Keyed DOM Patching (Zero scroll jump / Zero hover/click drop)
// ============================================================================

let lastSidebarKeySeq = "";

function getFilteredMeetings() {
  const q = (store.ui.meetingQuery || "").trim().toLowerCase();
  const filter = store.ui.meetingFilter || "all";
  const list = store.meetings.filter((m) => {
    if (store.pendingDeletedIds.has(m.id)) return false;
    if (filter === "archived") {
      if (!m.archived) return false;
    } else if (filter === "pinned") {
      if (!m.pinned || m.archived) return false;
    } else {
      if (m.archived) return false;
    }
    if (!q) return true;
    const title = (m.title || "").toLowerCase();
    const tags = (m.tags || []).join(" ").toLowerCase();
    return title.includes(q) || tags.includes(q);
  });
  if (filter === "all") {
    list.sort((a, b) => {
      const pinDiff = (b.pinned ? 1 : 0) - (a.pinned ? 1 : 0);
      if (pinDiff !== 0) return pinDiff;
      return String(b.created_at || "").localeCompare(String(a.created_at || ""));
    });
  }
  return list;
}

function renderSidebarFilterBar() {
  const activeFilter = store.ui.meetingFilter || "all";
  const visible = (store.meetings || []).filter((m) => !store.pendingDeletedIds.has(m.id));
  const pinnedCount = visible.filter((m) => m.pinned && !m.archived).length;
  const archivedCount = visible.filter((m) => m.archived).length;

  const pinEl = $("sfPinnedCount");
  if (pinEl) {
    pinEl.textContent = String(pinnedCount);
    pinEl.classList.toggle("hidden", pinnedCount === 0);
  }
  const archEl = $("sfArchivedCount");
  if (archEl) {
    archEl.textContent = String(archivedCount);
    archEl.classList.toggle("hidden", archivedCount === 0);
  }

  document.querySelectorAll("#sidebarFilterBar .sf-tab").forEach((btn) => {
    const isAct = btn.dataset.filter === activeFilter;
    btn.classList.toggle("is-active", isAct);
    btn.setAttribute("aria-selected", isAct ? "true" : "false");
  });
}

function renderMeetingList({ forceRebuild = false } = {}) {
  renderSidebarFilterBar();
  const container = $("meetingList");
  const filtered = getFilteredMeetings();
  const filter = store.ui.meetingFilter || "all";

  if (filtered.length === 0) {
    lastSidebarKeySeq = `__empty__|${filter}`;
    const emptyMsg = store.ui.meetingQuery
      ? "未找到匹配的会议"
      : filter === "pinned"
        ? "暂无置顶会议"
        : filter === "archived"
          ? "暂无已归档会议"
          : "暂无会议记录";
    container.innerHTML = `<div class="vlist-empty">${emptyMsg}</div>`;
    renderRecordRejoinMenu();
    renderHomeOverview();
    if (store.ui.mergeMode) updateMergeSelectionUI();
    return;
  }

  const bucketOf = (m) => (filter === "all" && m.pinned ? "置顶" : dateBucketLabel(m.created_at));
  // Check if item ID order + active buckets + pin/archive state are unchanged -> Keyed in-place patch!
  const keySeq = `${filter}::` + filtered.map((m) => `${bucketOf(m)}|${m.id}|${m.pinned ? 1 : 0}|${m.archived ? 1 : 0}`).join("\n");
  if (!forceRebuild && keySeq === lastSidebarKeySeq) {
    for (const m of filtered) {
      patchSidebarItem(m, bucketOf(m));
    }
    renderRecordRejoinMenu();
    renderHomeOverview();
    if (store.ui.mergeMode) updateMergeSelectionUI();
    return;
  }

  lastSidebarKeySeq = keySeq;
  const scrollTop = container.scrollTop;
  let lastBucket = "";
  const parts = [];

  for (const m of filtered) {
    const bucket = bucketOf(m);
    if (bucket !== lastBucket) {
      lastBucket = bucket;
      parts.push(`<div class="date-bucket">${escapeHtml(bucket)}</div>`);
    }
    parts.push(buildSidebarItemHtml(m, bucket));
  }

  container.innerHTML = parts.join("");
  container.scrollTop = scrollTop;
  renderRecordRejoinMenu();
  renderHomeOverview();
  if (store.ui.mergeMode) updateMergeSelectionUI();
}

function buildSidebarItemHtml(m, bucket = "") {
  const st = stageInfo(m.stage);
  const isActive = m.id === store.selectedId ? " is-active" : "";
  const isArchived = m.archived ? " is-archived" : "";
  const isMergeSelected =
    store.ui.mergeMode && m.stage !== "recording" && store.ui.mergeSelectedIds.has(m.id) ? " is-merge-selected" : "";
  const isMergeDisabled = m.stage === "recording" ? " is-merge-disabled" : "";
  const timeText = fmtSidebarDateTime(m.created_at, bucket);
  const timeStr = escapeHtml(timeText);
  const fullTimeTitle = escapeHtml(m.created_at || "");
  const durVal = m.compression?.duration_seconds || m.duration_seconds;
  const byteVal = m.disk_bytes || m.compression?.final_bytes || 0;
  const metaItems = [`<span class="mi-time" title="${fullTimeTitle}">${timeStr}</span>`];
  if (durVal) metaItems.push(`<span class="mi-dur">${fmtDuration(durVal)}</span>`);
  if (byteVal) metaItems.push(`<span class="mi-size">${fmtBytes(byteVal)}</span>`);
  const metaHtml = metaItems.join('<span class="mi-dot" aria-hidden="true">·</span>');
  const partCount = Number(m.part_count) || 1;
  const showProg = st.active && m.stage !== "recording" && m.stage !== "waiting_rejoin";

  return `
    <button type="button" class="meeting-item${isActive}${isArchived}${isMergeSelected}${isMergeDisabled}" data-action="select-meeting" data-meeting-id="${escapeHtml(m.id)}">
      <div class="mi-row">
        <span class="mi-check-slot" aria-hidden="true">
          <span class="mi-checkbox">${icon("check", "ico-xs")}</span>
        </span>
        <div class="mi-content">
          <div class="mi-top">
            <span class="mi-pin-ico${m.pinned ? "" : " hidden"}" title="已置顶">${icon("pin", "ico-xs")}</span>
            <span class="mi-title" title="${escapeHtml(m.title)}">${escapeHtml(m.title)}</span>
            <span class="stage-badge ${st.cls}">${escapeHtml(st.label)}</span>
          </div>
          <div class="mi-meta">
            ${metaHtml}
            <span class="mi-parts-badge${partCount > 1 ? "" : " hidden"}">共 ${partCount} 段</span>
          </div>
          <div class="mi-progress-bar${showProg ? "" : " hidden"}">
            <div class="mi-progress-fill" style="width:${Math.max(0, Math.min(100, m.progress || 0))}%"></div>
          </div>
        </div>
      </div>
    </button>
  `;
}

function patchSidebarItem(m, bucket = "") {
  const el = document.querySelector(`.meeting-item[data-meeting-id="${CSS.escape(m.id)}"]`);
  if (!el) return;
  el.classList.toggle("is-active", m.id === store.selectedId);
  el.classList.toggle("is-archived", Boolean(m.archived));
  el.classList.toggle(
    "is-merge-selected",
    Boolean(store.ui.mergeMode && m.stage !== "recording" && store.ui.mergeSelectedIds.has(m.id))
  );
  el.classList.toggle("is-merge-disabled", m.stage === "recording");

  const pinEl = el.querySelector(".mi-pin-ico");
  if (pinEl) pinEl.classList.toggle("hidden", !m.pinned);

  const titleEl = el.querySelector(".mi-title");
  if (titleEl && titleEl.textContent !== (m.title || "")) {
    titleEl.textContent = m.title || "";
    titleEl.title = m.title || "";
  }

  const timeEl = el.querySelector(".mi-time");
  const nextTime = fmtSidebarDateTime(m.created_at, bucket);
  if (timeEl && timeEl.textContent !== nextTime) {
    timeEl.textContent = nextTime;
    timeEl.title = m.created_at || "";
  }

  const st = stageInfo(m.stage);
  const badge = el.querySelector(".stage-badge");
  if (badge) {
    badge.textContent = st.label;
    badge.className = `stage-badge ${st.cls}`;
  }

  const partCount = Number(m.part_count) || 1;
  const partsBadge = el.querySelector(".mi-parts-badge");
  if (partsBadge) {
    partsBadge.classList.toggle("hidden", partCount <= 1);
    if (partCount > 1) {
      partsBadge.textContent = `共 ${partCount} 段`;
    }
  }

  const showProg = st.active && m.stage !== "recording" && m.stage !== "waiting_rejoin";
  const bar = el.querySelector(".mi-progress-bar");
  const fill = el.querySelector(".mi-progress-fill");
  if (bar && fill) {
    bar.classList.toggle("hidden", !showProg);
    if (showProg) {
      fill.style.width = `${Math.max(0, Math.min(100, m.progress || 0))}%`;
    }
  }
}

// ============================================================================
// Workbench Home & Detail View Loading / Fine-Grained Partial Rendering
// ============================================================================

function renderHomeOverview() {
  const hintEl = $("homeExistingHint");
  if (!hintEl) return;
  const activeCount = store.meetings.filter((m) => !store.pendingDeletedIds.has(m.id)).length;
  if (activeCount > 0) {
    const searchKbd = isWindowsPlatform() ? "Ctrl+K" : "⌘K";
    hintEl.textContent = `当前已有 ${activeCount} 场会议记录，请从左侧列表选择任意一场查看详情，或按 ${searchKbd} 跨会议搜索`;
    hintEl.classList.remove("hidden");
  } else {
    hintEl.textContent = "";
    hintEl.classList.add("hidden");
  }
}

function goHome({ updateHash = true, replaceHash = false } = {}) {
  closeAllPopovers();
  stopAudition();
  stopRejoinCountdown();
  clearTimeout(skeletonTimer);
  clearMediaStallTimer();
  clearTimeout(scrubState.throttleTimer);
  scrubState.throttleTimer = null;
  scrubState.active = false;
  scrubState.wasPlaying = false;
  scrubState.pendingSec = null;
  scrubState.lastTargetSec = null;

  const vid = $("videoPlayer");
  const aud = $("audioPlayer");
  if (vid) {
    vid.pause();
    if (vid.hasAttribute("src")) {
      vid.removeAttribute("src");
      vid.load();
    }
  }
  if (aud) {
    aud.pause();
    if (aud.hasAttribute("src")) {
      aud.removeAttribute("src");
      aud.load();
    }
  }
  currentMediaUrl = "";
  currentMediaVersion = "";

  store.selectedId = null;
  store.player.duration = 0;
  store.player.currentTime = 0;
  miniDismissed = false;
  setMiniPipActive(false);
  if ($("mediaAnchor")) $("mediaAnchor").style.minHeight = "";

  patchDetail(
    {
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
    ["home"]
  );

  document.querySelectorAll(".meeting-item.is-active").forEach((el) => {
    el.classList.remove("is-active");
  });

  $("detailSkeleton")?.classList.add("hidden");
  $("detailView")?.classList.add("hidden");
  $("emptyState")?.classList.remove("hidden");
  if ($("mainPanel")) $("mainPanel").scrollTop = 0;
  renderHomeOverview();

  if (updateHash && location.hash) {
    const cleanUrl = `${location.pathname}${location.search}`;
    if (replaceHash) history.replaceState(null, "", cleanUrl);
    else history.pushState(null, "", cleanUrl);
  }
}

async function selectMeeting(id, { seekSec = null, segId = null, updateHash = true } = {}) {
  if (!id) return;
  closeAllPopovers();
  stopAudition();

  const prevSelectedId = store.selectedId;
  const isSame = prevSelectedId === id && store.detail.meeting?.id === id;
  store.selectedId = id;
  miniDismissed = false;
  setMiniPipActive(false);
  $("mediaAnchor").style.minHeight = "";
  if (!isSame) {
    stopRejoinCountdown();
    mediaRecoveryAttempts = 0;
    clearMediaStallTimer();
    clearTimeout(scrubState.throttleTimer);
    scrubState.throttleTimer = null;
    scrubState.active = false;
    scrubState.wasPlaying = false;
    scrubState.pendingSec = null;
    scrubState.lastTargetSec = null;
    store.player.duration = 0;
    store.player.currentTime = 0;
    if ($("mainPanel")) $("mainPanel").scrollTop = 0;
  }

  // Highlight active item immediately without rebuilding sidebar
  document.querySelectorAll(".meeting-item").forEach((el) => {
    el.classList.toggle("is-active", el.dataset.meetingId === id);
  });

  if (updateHash) {
    const hash = seekSec !== null && seekSec > 0 ? `#meeting/${id}@${Math.floor(seekSec)}` : `#meeting/${id}`;
    if (location.hash !== hash) {
      if (prevSelectedId !== id) history.pushState(null, "", hash);
      else history.replaceState(null, "", hash);
    }
  }

  if (isSame) {
    if (segId || seekSec !== null) {
      jumpToEvidence({ sec: seekSec, segId, play: true });
    }
    return;
  }

  // Reset per-meeting view state
  store.ui.speakerFilter = "all";
  store.ui.transcriptQuery = "";
  store.ui.editingSegId = null;
  store.ui.editingActionId = null;
  store.ui.addingAction = false;
  store.ui.editingTags = false;
  if ($("transcriptSearch")) $("transcriptSearch").value = "";
  vlist?.setEditingId(null);

  // Anti-flash skeleton: only show if local fetch takes > 120ms
  clearTimeout(skeletonTimer);
  skeletonTimer = setTimeout(() => {
    if (store.detail.meeting?.id !== id) {
      $("emptyState").classList.add("hidden");
      $("detailView").classList.add("hidden");
      $("detailSkeleton").classList.remove("hidden");
    }
  }, 120);

  try {
    const res = await api(`/api/meetings/${encodeURIComponent(id)}`);
    clearTimeout(skeletonTimer);
    if (store.selectedId !== id) return; // User clicked another meeting in flight

    $("detailSkeleton").classList.add("hidden");
    $("emptyState").classList.add("hidden");
    $("detailView").classList.remove("hidden");

    const isStreamingSummary = res.meeting?.stage === "summarizing" && !res.summary_md;
    patchDetail(
      {
        meeting: res.meeting,
        segments: res.segments || [],
        summary_md: res.summary_md || "",
        summaryStreaming: isStreamingSummary,
        streamBuffer: isStreamingSummary ? "" : "",
        action_items: res.action_items || [],
        bookmarks: res.bookmarks || [],
        speaker_hints: res.speaker_hints || [],
        meeting_dir: res.meeting_dir || "",
      },
      ["detail-loaded"]
    );

    renderDetailAll({ reloadMedia: true });

    if (segId || seekSec !== null) {
      requestAnimationFrame(() => jumpToEvidence({ sec: seekSec, segId, play: true }));
    }
  } catch (e) {
    clearTimeout(skeletonTimer);
    $("detailSkeleton").classList.add("hidden");
    toast(e.message, "error");
  }
}

function renderDetailAll({ reloadMedia = false } = {}) {
  renderDetailHeader();
  renderPipelineBanner();
  if (reloadMedia) {
    loadMediaSource();
  }
  renderTimeline();
  renderBookmarksStrip();
  renderSpeakerStrip();
  renderActionItems();
  renderSummaryPane();
  renderTranscriptFilterBar();
  renderTranscriptList({ resetScroll: reloadMedia });
  syncSpeedButtons();
}

function formatTargetTitle(raw, fallback = "") {
  const s = String(raw || fallback || "").trim();
  const dup = s.match(/^(.+?)\s*\(\s*\1\s*\)$/);
  return dup ? dup[1].trim() : s;
}

function getEffectiveDurationSec(m = store.detail.meeting) {
  if (Number.isFinite(store.player.duration) && store.player.duration > 0) {
    return store.player.duration;
  }
  const compDur = Number(m?.compression?.duration_seconds);
  if (Number.isFinite(compDur) && compDur > 0) {
    return compDur;
  }
  return Math.max(0, Number(m?.duration_seconds) || 0);
}

function renderDetailHeader() {
  const m = store.detail.meeting;
  if (!m) return;

  // NEVER overwrite title input while user is actively typing!
  const titleInput = $("detailTitleInput");
  if (document.activeElement !== titleInput) {
    titleInput.value = m.title || "";
  }

  // Sync Pin / Archive header icon buttons
  const pinBtn = $("pinMeetingBtn");
  if (pinBtn) {
    const pinned = Boolean(m.pinned);
    pinBtn.classList.toggle("is-pinned", pinned);
    pinBtn.setAttribute("aria-pressed", pinned ? "true" : "false");
    pinBtn.title = pinned ? "取消置顶" : "置顶这场会议";
  }
  const archBtn = $("archiveMeetingBtn");
  if (archBtn) {
    const archived = Boolean(m.archived);
    archBtn.classList.toggle("is-archived", archived);
    archBtn.setAttribute("aria-pressed", archived ? "true" : "false");
    archBtn.title = archived ? "取消归档" : "归档这场会议";
  }

  // Sync Export & More menu availability
  const hasVideo = Boolean(m.has_video || m.video_ready);
  const hasAudio = Boolean(m.has_audio || hasVideo);
  const expVidBtn = $("exportVideoBtn");
  if (expVidBtn) expVidBtn.disabled = !hasVideo;
  const expAudBtn = $("exportAudioBtn");
  if (expAudBtn) expAudBtn.disabled = !hasAudio;
  const slimBtn = $("moreSlimBtn");
  if (slimBtn) {
    slimBtn.classList.toggle("hidden", !hasVideo);
    slimBtn.disabled = !hasVideo || m.stage === "recording";
  }

  const comp = m.compression || {};
  const durSec = getEffectiveDurationSec(m);
  const targetLabel = formatTargetTitle(m.target_title, m.mode);
  const chips = [
    `<span>${escapeHtml(m.created_at || "")}</span>`,
    `<span>时长 ${fmtDuration(durSec)}</span>`,
    targetLabel ? `<span>${escapeHtml(targetLabel)}</span>` : "",
  ].filter(Boolean);

  if (m.archived) {
    chips.push(`<span class="meta-chip is-accent">${icon("archive", "ico-xs")}已归档</span>`);
  }
  const partCount = Number(m.part_count) || 1;
  if (partCount > 1) {
    chips.push(`<span class="meta-chip is-parts">${icon("merge", "ico-xs")}共 ${partCount} 段</span>`);
  }
  if (m.auto_started) {
    chips.push(`<span class="meta-chip is-accent">自动录制</span>`);
  }
  if (comp.width && comp.height && hasVideo) {
    chips.push(`<span class="meta-chip">${comp.width}×${comp.height}</span>`);
  }
  if (comp.final_bytes && hasVideo) {
    const saved = comp.saved_percent > 0 ? ` · 省 ${Math.round(comp.saved_percent)}%` : "";
    const codec = comp.codec ? ` · ${escapeHtml(comp.codec)}` : "";
    chips.push(`<span class="meta-chip is-success">${fmtBytes(comp.final_bytes)}${saved}${codec}</span>`);
  } else if (m.disk_bytes) {
    chips.push(`<span class="meta-chip">${fmtBytes(m.disk_bytes)}</span>`);
  }
  if (m.archive_status === "archiving") {
    chips.push(`<span class="meta-chip is-accent">${icon("spinner", "ico-xs ico-spin")} 后台 AV1 归档中</span>`);
  }

  // Inline editable tag pills + "+ 标签"
  const tags = Array.isArray(m.tags) ? m.tags : [];
  for (const tag of tags) {
    chips.push(
      `<span class="tag-pill">${icon("tag", "ico-xs")}<span>${escapeHtml(tag)}</span><button type="button" class="tag-pill-del" data-action="remove-tag" data-tag="${escapeHtml(tag)}" title="移除标签" aria-label="移除标签">${icon("x", "ico-xs")}</button></span>`
    );
  }
  if (store.ui.editingTags) {
    chips.push(`<input type="text" class="tag-inline-input" id="inlineTagInput" placeholder="输入标签回车..." autocomplete="off" />`);
  } else {
    chips.push(
      `<button type="button" class="tag-add-btn" data-action="open-tag-input" title="添加会议标签">${icon("plus", "ico-xs")}<span>标签</span></button>`
    );
  }

  $("detailMetaRow").innerHTML = chips.join("");
  if (store.ui.editingTags) {
    const inp = $("inlineTagInput");
    if (inp) {
      inp.focus();
      inp.addEventListener("keydown", (e) => {
        if (e.key === "Enter" && !e.isComposing) {
          e.preventDefault();
          commitInlineTag(inp.value);
        } else if (e.key === "Escape") {
          e.preventDefault();
          store.ui.editingTags = false;
          renderDetailHeader();
        }
      });
      inp.addEventListener("blur", () => {
        if (!store.ui.editingTags) return;
        const val = inp.value.trim();
        if (val) {
          commitInlineTag(val);
        } else {
          store.ui.editingTags = false;
          renderDetailHeader();
        }
      });
    }
  }
}

async function patchCurrentMeetingFields(patch, successMsg = "") {
  const m = store.detail.meeting;
  if (!m) return null;
  try {
    const res = await api(`/api/meetings/${encodeURIComponent(m.id)}`, {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(patch),
    });
    const updated = res?.meeting || { ...m, ...patch };
    patchDetail({ meeting: updated }, ["detail"]);
    upsertMeetingInList(updated);
    renderDetailHeader();
    renderMeetingList({ forceRebuild: true });
    if (successMsg) toast(successMsg, "success");
    return updated;
  } catch (e) {
    toast(e.message, "error");
    return null;
  }
}

async function togglePinMeeting() {
  const m = store.detail.meeting;
  if (!m) return;
  const next = !m.pinned;
  await patchCurrentMeetingFields({ pinned: next }, next ? "已置顶该场会议" : "已取消置顶");
}

async function toggleArchiveMeeting() {
  const m = store.detail.meeting;
  if (!m) return;
  const next = !m.archived;
  await patchCurrentMeetingFields({ archived: next }, next ? "已归档该场会议（可在「已归档」查看）" : "已取消归档");
}

function openInlineTagInput() {
  if (!store.detail.meeting) return;
  store.ui.editingTags = true;
  renderDetailHeader();
}

async function commitInlineTag(rawTag) {
  const m = store.detail.meeting;
  store.ui.editingTags = false;
  if (!m) return;
  const clean = String(rawTag || "").trim();
  if (!clean) {
    renderDetailHeader();
    return;
  }
  const existing = Array.isArray(m.tags) ? m.tags : [];
  if (existing.includes(clean)) {
    renderDetailHeader();
    return;
  }
  await patchCurrentMeetingFields({ tags: [...existing, clean] });
}

async function removeMeetingTag(tag) {
  const m = store.detail.meeting;
  if (!m || !tag) return;
  const nextTags = (Array.isArray(m.tags) ? m.tags : []).filter((t) => t !== tag);
  await patchCurrentMeetingFields({ tags: nextTags });
}

function requestSlimMeeting(meetingId = null) {
  closeAllPopovers();
  const targetId = meetingId || store.detail.meeting?.id;
  if (!targetId) return;
  const item =
    (store.ui.storageSummary?.items || []).find((x) => x.id === targetId) ||
    store.meetings.find((x) => x.id === targetId) ||
    (store.detail.meeting?.id === targetId ? store.detail.meeting : null);
  const title = item?.title || targetId;
  const vidSizeHint = item?.video_bytes ? `（预计可释放约 ${fmtBytes(item.video_bytes)}）` : "";

  openConfirmDialog({
    title: "确认瘦身释放空间",
    body: `将删除「${title}」的录屏视频 (.mp4)${vidSizeHint}，同时保留独立可播音频 (.m4a)、完整逐字稿、智能纪要与待办事项。该操作不可恢复，确认继续吗？`,
    okText: "确认瘦身",
    onConfirm: () => executeSlimMeeting(targetId),
  });
}

async function executeSlimMeeting(meetingId) {
  try {
    toast("正在安全校验独立音频并清理录屏视频...", "info");
    const res = await api(`/api/meetings/${encodeURIComponent(meetingId)}/slim`, { method: "POST" });
    const updated = res?.meeting;
    if (updated) {
      upsertMeetingInList(updated);
      if (store.selectedId === meetingId) {
        patchDetail({ meeting: { ...store.detail.meeting, ...updated } }, ["detail"]);
        renderDetailHeader();
        loadMediaSource({ forceReload: true, cacheBust: true });
      }
    }
    const freed = fmtBytes(res?.freed_bytes || 0);
    toast(`瘦身完成，已释放 ${freed} 磁盘空间（保留音频与文字）`, "success");
    await refreshStorageSummaryBadge();
    if ($("settingsDialog")?.open) {
      await loadDiagnosticsAll();
    }
  } catch (e) {
    toast(e.message, "error");
  }
}

function parseDeadlineMs(isoStr) {
  if (!isoStr) return 0;
  const ms = Date.parse(String(isoStr).replace(" ", "T"));
  return Number.isFinite(ms) ? ms : 0;
}

function getRejoinRemainingSec(m) {
  const deadlineMs = parseDeadlineMs(m?.rejoin_deadline);
  if (!deadlineMs) return null;
  return Math.max(0, Math.ceil((deadlineMs - Date.now()) / 1000));
}

function stopRejoinCountdown() {
  if (rejoinCountdownTimer) {
    clearTimeout(rejoinCountdownTimer);
    rejoinCountdownTimer = null;
  }
  rejoinCountdownMeetingId = null;
}

function tickRejoinCountdown() {
  rejoinCountdownTimer = null;
  const m = store.detail.meeting;
  if (!m || m.stage !== "waiting_rejoin" || m.id !== rejoinCountdownMeetingId) {
    stopRejoinCountdown();
    return;
  }
  updateRejoinCountdownBanner(m);
}

function updateRejoinCountdownBanner(m) {
  const nextPart = (Number(m.part_count) || 1) + 1;
  const deadlineMs = parseDeadlineMs(m.rejoin_deadline);
  const msgEl = $("pipelineMessage");
  const pctEl = $("pipelinePct");
  const fillEl = $("pipelineProgressFill");

  if (!deadlineMs) {
    msgEl.textContent = m.stage_message || `等待续接腾讯会议（重连将自动续接为第 ${nextPart} 段）`;
    pctEl.textContent = "--:--";
    fillEl.style.width = "100%";
    return;
  }

  const remMs = Math.max(0, deadlineMs - Date.now());
  const remSec = Math.ceil(remMs / 1000);
  const cfgSec = Math.max(30, Number(store.settings?.rejoin_grace_seconds) || 180);
  const prevRec = rejoinObservedInitialSec.get(m.id);
  const prevTotal = prevRec && prevRec.deadline === m.rejoin_deadline ? prevRec.totalSec : 0;
  const totalSec = Math.max(cfgSec, prevTotal, remSec);
  if (!prevRec || prevRec.deadline !== m.rejoin_deadline || totalSec > prevTotal) {
    rejoinObservedInitialSec.set(m.id, { deadline: m.rejoin_deadline, totalSec });
  }

  if (remSec > 0) {
    const pct = Math.max(0, Math.min(100, (remMs / (totalSec * 1000)) * 100));
    msgEl.textContent = `剩余 ${fmtDuration(remSec)} 自动生成纪要（重连腾讯会议将自动续接为第 ${nextPart} 段）`;
    pctEl.textContent = fmtDuration(remSec);
    fillEl.style.width = `${pct.toFixed(1)}%`;

    const delay = Math.min(1000, Math.max(120, (remMs % 1000) + 30));
    rejoinCountdownTimer = setTimeout(tickRejoinCountdown, delay);
  } else {
    msgEl.textContent = "续场等待已到期，正在自动进入纪要生成流水线...";
    pctEl.textContent = "00:00";
    fillEl.style.width = "0%";
  }
}

function renderPipelineBanner() {
  const m = store.detail.meeting;
  if (!m) {
    stopRejoinCountdown();
    return;
  }
  const banner = $("pipelineBanner");
  const show = m.stage !== "completed";
  const isRejoin = m.stage === "waiting_rejoin";
  banner.classList.toggle("hidden", !show);
  banner.classList.toggle("is-failed", m.stage === "failed");
  banner.classList.toggle("is-recording", m.stage === "recording");
  banner.classList.toggle("is-rejoin", isRejoin);
  if (!show) {
    stopRejoinCountdown();
    return;
  }

  const st = stageMeta[m.stage] || stageInfo(m.stage);
  const badge = $("pipelineStageBadge");
  badge.textContent = st.label;
  badge.className = `stage-badge ${st.cls}`;
  $("pipelineRetryBtns").classList.toggle("hidden", m.stage !== "failed");
  $("pipelineRejoinBtns").classList.toggle("hidden", !isRejoin);

  if (isRejoin) {
    const finBtn = $("finalizeNowBtn");
    if (finBtn) finBtn.disabled = false;
    stopRejoinCountdown();
    rejoinCountdownMeetingId = m.id;
    updateRejoinCountdownBanner(m);
    return;
  }

  stopRejoinCountdown();
  rejoinObservedInitialSec.delete(m.id);
  $("pipelineMessage").textContent = m.error || m.stage_message || "";
  const pct = Math.max(0, Math.min(100, Math.round(m.progress || 0)));
  $("pipelinePct").textContent = `${pct}%`;
  $("pipelineProgressFill").style.width = `${pct}%`;
}

function findWaitingRejoinMeeting() {
  const fromList = (store.meetings || []).find(
    (m) => m.stage === "waiting_rejoin" && !store.pendingDeletedIds.has(m.id)
  );
  if (fromList) return fromList;
  if (
    store.detail.meeting?.stage === "waiting_rejoin" &&
    !store.pendingDeletedIds.has(store.detail.meeting.id)
  ) {
    return store.detail.meeting;
  }
  return null;
}

function renderRecordRejoinMenu() {
  const section = $("recordRejoinSection");
  const sub = $("recordRejoinHintSub");
  const btn = $("recordToggleBtn");
  const waiting = !store.live.isRecording ? findWaitingRejoinMeeting() : null;

  if (section) {
    section.classList.toggle("hidden", !waiting);
  }
  if (waiting) {
    const nextPart = (Number(waiting.part_count) || 1) + 1;
    const remSec = getRejoinRemainingSec(waiting);
    const remSuffix = remSec !== null && remSec > 0 ? ` · 剩余 ${fmtDuration(remSec)}` : "";
    if (sub) {
      sub.textContent = `续接「${waiting.title || waiting.id}」为第 ${nextPart} 段${remSuffix}`;
      sub.title = sub.textContent;
    }
    if (btn && !store.live.isRecording) {
      btn.title = `默认将自动续接「${waiting.title || waiting.id}」（第 ${nextPart} 段）；点击右侧箭头可开启全新会议`;
    }
  } else if (btn && !store.live.isRecording) {
    if (store.ui.captureMode === "window") {
      btn.title = `锁定窗口录制：${store.ui.captureTargetLabel || "已选应用窗口"}`;
    } else if (store.ui.captureMode === "display") {
      btn.title = store.ui.captureDisplayId
        ? `录制指定显示器：${store.ui.captureTargetLabel || store.ui.captureDisplayId}`
        : "录制整个屏幕（默认主屏）";
    } else {
      btn.title = "锁定腾讯会议窗口并开始录制";
    }
  }
}

// ============================================================================
// Cinema Media Player + Playback Speed Persistence + Mini PiP Docking
// ============================================================================

function buildMediaVersion(m) {
  if (!m) return "";
  return `${m.archive_status || ""}_${m.compression?.final_bytes || 0}`;
}

function setMiniPipActive(active) {
  const isOn = Boolean(active);
  $("cinemaStage")?.classList.toggle("is-mini", isOn);
  $("appShell")?.classList.toggle("has-mini-pip", isOn);
}

function clearMediaStallTimer() {
  if (mediaStallTimer) {
    clearTimeout(mediaStallTimer);
    mediaStallTimer = null;
  }
}

function updatePlayerTimeReadout(cur, dur) {
  const safeCur = Math.max(0, Number(cur) || 0);
  const safeDur = Number.isFinite(dur) && dur > 0 ? dur : getEffectiveDurationSec();
  $("playerTimeLabel").textContent = `${fmtDuration(safeCur)} / ${fmtDuration(safeDur)}`;
}

function getActiveMediaEl() {
  const vid = $("videoPlayer");
  if (!vid.classList.contains("hidden")) return vid;
  const aud = $("audioPlayer");
  if (!aud.classList.contains("hidden")) return aud;
  return null;
}

function loadMediaSource({ preserveTime = false, forceReload = false, cacheBust = false, resumeTime = null, resumePlaying = null } = {}) {
  const m = store.detail.meeting;
  if (!m) return;

  const stage = $("cinemaStage");
  const vid = $("videoPlayer");
  const aud = $("audioPlayer");
  const ph = $("noMediaPlaceholder");
  const phText = $("noMediaText");

  const prevMedia = getActiveMediaEl();
  const prevTime =
    resumeTime !== null && Number.isFinite(Number(resumeTime))
      ? Math.max(0, Number(resumeTime))
      : preserveTime && prevMedia
        ? prevMedia.currentTime || store.player.currentTime || 0
        : 0;
  const wasPlaying =
    resumePlaying !== null
      ? Boolean(resumePlaying)
      : preserveTime && prevMedia
        ? !prevMedia.paused || scrubState.wasPlaying
        : false;

  const videoAvailable = Boolean(m.has_video || m.video_ready);
  const version = buildMediaVersion(m);
  const vQuery = `?v=${encodeURIComponent(version)}`;

  const attachPreserveHandler = (mediaEl) => {
    if (!preserveTime && resumeTime === null && !wasPlaying) return;
    mediaEl.addEventListener(
      "loadedmetadata",
      () => {
        const dur = Number.isFinite(mediaEl.duration) && mediaEl.duration > 0 ? mediaEl.duration : prevTime;
        const clamped = dur > 0 ? Math.min(prevTime, Math.max(0, dur - 0.05)) : prevTime;
        if (clamped > 0) {
          mediaEl.currentTime = clamped;
          store.player.currentTime = clamped;
          timeline?.setPlayhead(clamped);
          updatePlayerTimeReadout(clamped, mediaEl.duration);
        }
        applyMediaRate(mediaEl);
        if (wasPlaying) {
          mediaEl.play().catch(() => {});
        } else {
          updatePlayPauseUI(true);
        }
      },
      { once: true }
    );
  };

  if (videoAvailable) {
    const nextUrl = `/api/meetings/${encodeURIComponent(m.id)}/video${vQuery}`;
    stage.classList.remove("is-audio-only");
    vid.classList.remove("hidden");
    aud.classList.add("hidden");
    ph.classList.add("hidden");
    if (aud.src) {
      aud.pause();
      aud.removeAttribute("src");
    }
    if (currentMediaUrl !== nextUrl || forceReload || cacheBust) {
      clearMediaStallTimer();
      currentMediaUrl = nextUrl;
      currentMediaVersion = version;
      vid.src = cacheBust ? `${nextUrl}&r=${Date.now()}` : nextUrl;
      attachPreserveHandler(vid);
      vid.load();
    }
    applyMediaRate(vid);
  } else if (m.has_audio) {
    const nextUrl = `/api/meetings/${encodeURIComponent(m.id)}/audio${vQuery}`;
    stage.classList.add("is-audio-only");
    vid.classList.add("hidden");
    vid.pause();
    vid.removeAttribute("src");
    aud.classList.remove("hidden");
    ph.classList.add("hidden");
    if (currentMediaUrl !== nextUrl || forceReload || cacheBust) {
      clearMediaStallTimer();
      currentMediaUrl = nextUrl;
      currentMediaVersion = version;
      aud.src = cacheBust ? `${nextUrl}&r=${Date.now()}` : nextUrl;
      attachPreserveHandler(aud);
      aud.load();
    }
    applyMediaRate(aud);
  } else {
    clearMediaStallTimer();
    currentMediaUrl = "";
    currentMediaVersion = "";
    stage.classList.remove("is-audio-only");
    vid.classList.add("hidden");
    vid.pause();
    vid.removeAttribute("src");
    aud.classList.add("hidden");
    aud.pause();
    aud.removeAttribute("src");
    ph.classList.remove("hidden");
    phText.textContent =
      m.stage === "recording"
        ? "正在录制画面与双轨人声，停止后 0.5 秒内即可回看..."
        : m.stage === "waiting_rejoin"
          ? "正在等待续接下一段，当前片段封装完成后即可回看..."
          : "暂无可播放媒体文件";
  }

  if (!preserveTime && resumeTime === null) {
    updatePlayPauseUI(true);
    updatePlayerTimeReadout(0, getEffectiveDurationSec(m));
  }
  scheduleMiniPipSync();
}

function applyMediaRate(media) {
  if (!media) return;
  try {
    media.playbackRate = store.player.rate;
  } catch {
    // ignore unsupported rate
  }
}

function setPlaybackRate(rate) {
  const r = Number(rate) || 1;
  store.player.rate = r;
  persistPref("playbackRate", r);
  applyMediaRate($("videoPlayer"));
  applyMediaRate($("audioPlayer"));
  syncSpeedButtons();
}

function syncSpeedButtons() {
  const cur = store.player.rate;
  document.querySelectorAll("#speedPills .speed-btn").forEach((btn) => {
    btn.classList.toggle("is-active", Number(btn.dataset.rate) === cur);
  });
}

function updatePlayPauseUI(paused) {
  store.player.paused = paused;
  $("playPauseIcon").innerHTML = icon(paused ? "play" : "pause", "ico-sm");
}

function seekToSeconds(sec, { play = true } = {}) {
  const media = getActiveMediaEl();
  const dur = media && Number.isFinite(media.duration) && media.duration > 0 ? media.duration : getEffectiveDurationSec();
  const raw = Math.max(0, Number(sec) || 0);
  const target = dur > 0 ? Math.min(dur, raw) : raw;

  scrubState.lastTargetSec = target;
  store.player.currentTime = target;
  updatePlayerTimeReadout(target, dur);
  timeline?.setPlayhead(target);

  const filtered = getFilteredSegments();
  const activeIdx = findSegmentIndexAtMs(filtered, target * 1000);
  store.player.activeSegIndex = activeIdx;
  vlist?.setActiveIndex(activeIdx);

  if (!media) return;
  stopAudition();
  media.currentTime = target;
  applyMediaRate(media);
  if (play) {
    media.play().catch(() => {});
  }
}

function handleTimelineScrubStart(sec) {
  const media = getActiveMediaEl();
  const dur = media && Number.isFinite(media.duration) && media.duration > 0 ? media.duration : getEffectiveDurationSec();
  const target = dur > 0 ? Math.max(0, Math.min(dur, Number(sec) || 0)) : Math.max(0, Number(sec) || 0);

  stopAudition();
  clearTimeout(scrubState.throttleTimer);
  scrubState.throttleTimer = null;
  scrubState.pendingSec = null;
  scrubState.active = true;
  scrubState.wasPlaying = Boolean(media && !media.paused);
  scrubState.lastTargetSec = target;

  if (media && !media.paused) {
    // Pause during drag to avoid 60-120Hz seek/decode contention without flickering pause icon
    media.pause();
  }

  store.player.currentTime = target;
  updatePlayerTimeReadout(target, dur);

  const filtered = getFilteredSegments();
  const activeIdx = findSegmentIndexAtMs(filtered, target * 1000);
  store.player.activeSegIndex = activeIdx;
  vlist?.setActiveIndex(activeIdx);

  if (media) {
    scrubState.lastSeekTs = performance.now();
    media.currentTime = target;
  }
}

function handleTimelineScrubMove(sec) {
  const media = getActiveMediaEl();
  const dur = media && Number.isFinite(media.duration) && media.duration > 0 ? media.duration : getEffectiveDurationSec();
  const target = dur > 0 ? Math.max(0, Math.min(dur, Number(sec) || 0)) : Math.max(0, Number(sec) || 0);

  scrubState.lastTargetSec = target;
  store.player.currentTime = target;
  updatePlayerTimeReadout(target, dur);

  const filtered = getFilteredSegments();
  const activeIdx = findSegmentIndexAtMs(filtered, target * 1000);
  store.player.activeSegIndex = activeIdx;
  vlist?.setActiveIndex(activeIdx);

  if (!media) return;
  const now = performance.now();
  const elapsed = now - scrubState.lastSeekTs;
  if (elapsed >= 100) {
    clearTimeout(scrubState.throttleTimer);
    scrubState.throttleTimer = null;
    scrubState.pendingSec = null;
    scrubState.lastSeekTs = now;
    media.currentTime = target;
  } else {
    scrubState.pendingSec = target;
    if (!scrubState.throttleTimer) {
      scrubState.throttleTimer = setTimeout(() => {
        scrubState.throttleTimer = null;
        if (!scrubState.active || scrubState.pendingSec === null) return;
        const mEl = getActiveMediaEl();
        if (mEl) {
          scrubState.lastSeekTs = performance.now();
          mEl.currentTime = scrubState.pendingSec;
        }
        scrubState.pendingSec = null;
      }, Math.max(16, 100 - elapsed));
    }
  }
}

function handleTimelineScrubEnd(sec) {
  clearTimeout(scrubState.throttleTimer);
  scrubState.throttleTimer = null;
  scrubState.pendingSec = null;

  const shouldResume = scrubState.wasPlaying;
  scrubState.active = false;
  scrubState.wasPlaying = false;

  const media = getActiveMediaEl();
  const dur = media && Number.isFinite(media.duration) && media.duration > 0 ? media.duration : getEffectiveDurationSec();
  const target = dur > 0 ? Math.max(0, Math.min(dur, Number(sec) || 0)) : Math.max(0, Number(sec) || 0);

  scrubState.lastTargetSec = target;
  store.player.currentTime = target;
  updatePlayerTimeReadout(target, dur);
  timeline?.setPlayhead(target);

  const filtered = getFilteredSegments();
  const activeIdx = findSegmentIndexAtMs(filtered, target * 1000);
  store.player.activeSegIndex = activeIdx;
  vlist?.setActiveIndex(activeIdx);

  if (!media) return;
  media.currentTime = target;
  applyMediaRate(media);
  if (shouldResume) {
    media.play().catch(() => {});
  } else {
    updatePlayPauseUI(true);
  }
}

async function recoverMediaPlayback(el, reason = "error") {
  if (!el || el.classList.contains("hidden") || !store.selectedId || mediaRecovering) return;
  if (mediaRecoveryAttempts >= 1) {
    if (reason === "error") {
      toast("媒体加载异常，请尝试刷新页面或重新打开会议", "warn");
    }
    return;
  }
  mediaRecovering = true;
  mediaRecoveryAttempts += 1;
  clearMediaStallTimer();

  const targetId = store.selectedId;
  const intendedTime =
    scrubState.lastTargetSec !== null && Number.isFinite(scrubState.lastTargetSec)
      ? scrubState.lastTargetSec
      : el.currentTime || store.player.currentTime || 0;
  const shouldPlay = !el.paused || scrubState.wasPlaying;

  try {
    const res = await api(`/api/meetings/${encodeURIComponent(targetId)}`);
    if (store.selectedId !== targetId) return;
    if (res?.meeting) {
      patchDetail({ meeting: { ...store.detail.meeting, ...res.meeting } }, ["detail-meta"]);
      renderDetailHeader();
    }
    loadMediaSource({
      preserveTime: true,
      forceReload: true,
      cacheBust: true,
      resumeTime: intendedTime,
      resumePlaying: shouldPlay,
    });
  } catch {
    if (reason === "error") {
      toast("媒体流恢复失败，请刷新重试", "error");
    }
  } finally {
    mediaRecovering = false;
  }
}

function togglePlayPause() {
  const media = getActiveMediaEl();
  if (!media) return;
  if (media.paused) {
    stopAudition();
    applyMediaRate(media);
    media.play().catch(() => {});
  } else {
    media.pause();
  }
}

function bindMediaEvents() {
  const vid = $("videoPlayer");
  const aud = $("audioPlayer");

  const armStallWatchdog = (el) => {
    if (el.classList.contains("hidden") || mediaRecovering) return;
    clearMediaStallTimer();
    mediaStallTimer = setTimeout(() => {
      mediaStallTimer = null;
      if (el.classList.contains("hidden") || scrubState.active) return;
      // Catch silent HTTP 416 / hot-swapped moov seek deadlocks (seeking=true && readyState<2)
      if ((el.seeking && el.readyState < 2) || (!el.paused && el.readyState < 2)) {
        recoverMediaPlayback(el, "stalled");
      }
    }, 3500);
  };

  const onTimeUpdate = (el) => {
    if (el.classList.contains("hidden") || scrubState.active) return;
    const cur = el.currentTime || 0;
    const dur = Number.isFinite(el.duration) && el.duration > 0 ? el.duration : getEffectiveDurationSec();
    store.player.currentTime = cur;
    store.player.duration = dur;

    updatePlayerTimeReadout(cur, dur);
    timeline?.setPlayhead(cur);

    // O(log N) binary search sync on currently filtered transcript items
    const filtered = getFilteredSegments();
    const activeIdx = findSegmentIndexAtMs(filtered, cur * 1000);
    store.player.activeSegIndex = activeIdx;
    vlist?.setActiveIndex(activeIdx);

    // Update live floating stage caption on video
    const allSegs = store.detail.segments || [];
    const capIdx = findSegmentIndexAtMs(allSegs, cur * 1000);
    const capWrap = $("stageCaption");
    const capPill = $("stageCaptionPill");
    if (capIdx >= 0 && !el.paused && el === vid) {
      const s = allSegs[capIdx];
      capWrap.classList.remove("hidden");
      capPill.innerHTML = `<i class="spk-dot-sm" style="background:${speakerColorVar(s.speaker_id)}"></i><strong>${escapeHtml(s.speaker_name)}</strong><span>${escapeHtml(s.text)}</span>`;
    } else {
      capWrap.classList.add("hidden");
    }
  };

  for (const el of [vid, aud]) {
    el.addEventListener("timeupdate", () => onTimeUpdate(el));
    el.addEventListener("loadedmetadata", () => {
      // Fix Bug 2: Re-apply saved playbackRate immediately when browser finishes loading new source!
      applyMediaRate(el);
      const dur = Number.isFinite(el.duration) ? el.duration : getEffectiveDurationSec();
      store.player.duration = dur;
      updatePlayerTimeReadout(el.currentTime, dur);
      renderDetailHeader();
      if (timeline && dur > 0) {
        renderTimeline();
      }
    });
    el.addEventListener("play", () => {
      applyMediaRate(el);
      updatePlayPauseUI(false);
    });
    el.addEventListener("playing", () => {
      clearMediaStallTimer();
      mediaRecoveryAttempts = 0;
    });
    el.addEventListener("seeked", () => {
      clearMediaStallTimer();
      mediaRecoveryAttempts = 0;
      if (!scrubState.active) {
        scrubState.lastTargetSec = null;
        onTimeUpdate(el);
      }
    });
    el.addEventListener("canplay", () => {
      clearMediaStallTimer();
    });
    el.addEventListener("seeking", () => {
      if (!scrubState.active) {
        armStallWatchdog(el);
      }
    });
    el.addEventListener("stalled", () => {
      if (!scrubState.active && (el.seeking || !el.paused)) {
        armStallWatchdog(el);
      }
    });
    el.addEventListener("error", () => {
      if (!el.getAttribute("src")) return;
      recoverMediaPlayback(el, "error");
    });
    el.addEventListener("pause", () => {
      clearMediaStallTimer();
      if (!scrubState.active) {
        updatePlayPauseUI(true);
      }
    });
    el.addEventListener("ended", () => {
      clearMediaStallTimer();
      updatePlayPauseUI(true);
    });
  }

  // Click video surface to play/pause
  vid.addEventListener("click", () => togglePlayPause());

  // Deterministic Sticky Mini PiP based on mainPanel-relative geometry (zero IntersectionObserver threshold deadzone)
  const mainPanel = $("mainPanel");
  mainPanel?.addEventListener("scroll", scheduleMiniPipSync, { passive: true });
  window.addEventListener("resize", scheduleMiniPipSync, { passive: true });
  vid.addEventListener("loadedmetadata", scheduleMiniPipSync);
}

function syncMiniPipState() {
  miniPipRaf = 0;
  const anchor = $("mediaAnchor");
  const stage = $("cinemaStage");
  const mainPanel = $("mainPanel");
  const detailView = $("detailView");
  if (!anchor || !stage || !mainPanel || !detailView) return;

  const m = store.detail.meeting;
  const hasVideo = Boolean(m && (m.has_video || m.video_ready));
  if (!hasVideo || detailView.classList.contains("hidden")) {
    miniDismissed = false;
    if (stage.classList.contains("is-mini")) setMiniPipActive(false);
    anchor.style.minHeight = "";
    return;
  }

  const rootRect = mainPanel.getBoundingClientRect();
  const anchorRect = anchor.getBoundingClientRect();
  if (anchorRect.height <= 0) return;

  // Visible portion of mediaAnchor below mainPanel's top viewport edge (handles topbar + live/perm banners automatically)
  const visibleBottom = anchorRect.bottom - rootRect.top;
  const DOCK_THRESHOLD = 12;   // Dock into floating PiP once <= 12px remains in view
  const RESET_THRESHOLD = 40;  // Undock & re-arm PiP once >= 40px scrolls back into view (28px hysteresis)

  if (visibleBottom <= DOCK_THRESHOLD) {
    if (!miniDismissed && !stage.classList.contains("is-mini")) {
      // Lock anchor height BEFORE docking to eliminate layout shift
      anchor.style.minHeight = `${Math.round(stage.offsetHeight)}px`;
      setMiniPipActive(true);
    }
  } else if (visibleBottom >= RESET_THRESHOLD) {
    miniDismissed = false;
    if (stage.classList.contains("is-mini")) {
      setMiniPipActive(false);
      anchor.style.minHeight = "";
    }
  }
}

function scheduleMiniPipSync() {
  if (miniPipRaf) return;
  miniPipRaf = requestAnimationFrame(syncMiniPipState);
}

// ============================================================================
// Timeline & Bookmarks
// ============================================================================

function renderTimeline() {
  if (!timeline || !store.detail.meeting) return;
  const m = store.detail.meeting;
  timeline.setData({
    durationSec: store.player.duration || m.duration_seconds || 1,
    speakerStats: m.speaker_stats || [],
    segments: store.detail.segments || [],
    bookmarks: store.detail.bookmarks || [],
    activeFilter: store.ui.speakerFilter,
  });
}

function renderBookmarksStrip() {
  const bms = store.detail.bookmarks || [];
  const strip = $("bookmarkStrip");
  if (!bms.length) {
    strip.innerHTML = `<span class="tiny tertiary">按 M 键或点击右侧「打点」在时间轴标记重点与待办</span>`;
    return;
  }

  const sorted = [...bms].sort((a, b) => (a.timestamp_ms || 0) - (b.timestamp_ms || 0));
  strip.innerHTML = sorted
    .map((bm) => {
      const ts = fmtDuration((bm.timestamp_ms || 0) / 1000);
      const kind = bm.kind || "highlight";
      const defaultLbl = kind === "todo" ? "待办" : kind === "question" ? "疑问" : "重点";
      const note = bm.note || defaultLbl;
      return `
        <span class="bm-chip" data-action="seek-bookmark" data-sec="${(bm.timestamp_ms || 0) / 1000}" title="${escapeHtml(note)}">
          <span class="bm-chip-kind kind-${escapeHtml(kind)}"></span>
          <span class="mono">${ts}</span>
          <span class="bm-chip-note">${escapeHtml(note)}</span>
          <button type="button" class="bm-chip-del" data-action="delete-bookmark" data-bm-id="${escapeHtml(bm.id)}" title="删除书签" aria-label="删除书签">${icon("x", "ico-xs")}</button>
        </span>
      `;
    })
    .join("");
}

function openBookmarkComposer() {
  const m = store.detail.meeting;
  if (!m) return;
  const curSec = store.live.isRecording && store.live.meetingId === m.id ? store.live.elapsedSeconds : store.player.currentTime || 0;
  $("bmTimePreview").textContent = fmtDuration(curSec);
  $("bmTimePreview").dataset.ms = String(Math.round(curSec * 1000));
  $("bookmarkComposer").classList.remove("hidden");
  $("bmNoteInput").value = "";
  $("bmNoteInput").focus();
}

function closeBookmarkComposer() {
  $("bookmarkComposer").classList.add("hidden");
}

async function saveBookmark() {
  const m = store.detail.meeting;
  if (!m) return;
  const ms = Number($("bmTimePreview").dataset.ms) || Math.round((store.player.currentTime || 0) * 1000);
  const kind = $("bmKindSelect").value || "highlight";
  const note = $("bmNoteInput").value.trim();
  try {
    const res = await api(`/api/meetings/${encodeURIComponent(m.id)}/bookmarks`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ timestamp_ms: ms, kind, note }),
    });
    const list = Array.isArray(res.bookmarks) ? res.bookmarks : [...(store.detail.bookmarks || []), res.bookmark || res];
    patchDetail({ bookmarks: list }, ["bookmarks"]);
    renderBookmarksStrip();
    renderTimeline();
    closeBookmarkComposer();
    toast(`已在 ${fmtDuration(ms / 1000)} 标记书签`, "success");
  } catch (e) {
    toast(e.message, "error");
  }
}

async function deleteBookmark(bmId) {
  const m = store.detail.meeting;
  if (!m || !bmId) return;
  try {
    const res = await api(`/api/meetings/${encodeURIComponent(m.id)}/bookmarks/${encodeURIComponent(bmId)}`, {
      method: "DELETE",
    });
    const list = Array.isArray(res.bookmarks)
      ? res.bookmarks
      : (store.detail.bookmarks || []).filter((b) => b.id !== bmId);
    patchDetail({ bookmarks: list }, ["bookmarks"]);
    renderBookmarksStrip();
    renderTimeline();
  } catch (e) {
    toast(e.message, "error");
  }
}

// ============================================================================
// Compact Speaker Pills + AI Hint One-Click Accept + Web Audio Audition Popover
// ============================================================================

function isUnnamedSpeaker(name) {
  return /^(发言人|说话人|Speaker|remote_)/i.test(String(name || "").trim());
}

function renderSpeakerStrip() {
  const strip = $("speakerStrip");
  const m = store.detail.meeting;
  const stats = m?.speaker_stats || [];
  const hints = store.detail.speaker_hints || [];

  if (!stats.length) {
    strip.innerHTML = `<span class="speaker-strip-label">${icon("users", "ico-xs")}<span>转写完成后将列出每位发言人，支持声波试听与一键改名</span></span>`;
    return;
  }

  const totalDur = Math.max(1, stats.reduce((acc, s) => acc + (s.duration_ms || 0), 0));
  const hintMap = new Map();
  for (const h of hints) {
    if (h?.speaker_id && h?.suggested_name) {
      hintMap.set(h.speaker_id, h);
    }
  }

  const pillsHtml = stats
    .map((s) => {
      const pct = Math.round(((s.duration_ms || 0) / totalDur) * 100);
      const isOpen = store.ui.activeSpeakerPopover === s.speaker_id;
      const isFiltered = store.ui.speakerFilter === s.speaker_id;
      const unnamed = isUnnamedSpeaker(s.display_name);
      const hint = hintMap.get(s.speaker_id);
      const showHint = hint && hint.suggested_name !== s.display_name;

      return `
        <span class="spk-pill-group">
          <button type="button" class="spk-pill${isOpen ? " is-open" : ""}${isFiltered ? " is-filtered" : ""}"
            data-action="open-speaker-popover" data-speaker-id="${escapeHtml(s.speaker_id)}"
            title="点击试听原声、改名或合并（${s.segment_count} 段 · ${fmtDuration((s.duration_ms || 0) / 1000)}）">
            <span class="spk-dot-sm" style="background:${speakerColorVar(s.speaker_id)}"></span>
            <span>${escapeHtml(s.display_name)}</span>
            <span class="spk-pill-pct">${pct}%</span>
            ${unnamed ? '<span class="spk-pill-unnamed" title="尚未命名"></span>' : ""}
          </button>
          ${
            showHint
              ? `<button type="button" class="spk-hint-chip" data-action="accept-speaker-hint"
                  data-speaker-id="${escapeHtml(s.speaker_id)}" data-suggested="${escapeHtml(hint.suggested_name)}"
                  title="${escapeHtml(hint.reason || "大模型根据上下文推断")}">
                  ${icon("sparkle", "ico-xs")}
                  <span>采纳「${escapeHtml(hint.suggested_name)}」</span>
                </button>`
              : ""
          }
        </span>
      `;
    })
    .join("");

  strip.innerHTML = `<span class="speaker-strip-label">${icon("users", "ico-xs")}<span>发言人 (${stats.length})</span></span>${pillsHtml}`;
}

function getSpeakerClipsInfo(speakerId) {
  const m = store.detail.meeting;
  const spk = (m?.speaker_stats || []).find((s) => s.speaker_id === speakerId);
  if (spk && Array.isArray(spk.sample_clips) && spk.sample_clips.length > 0) {
    return spk.sample_clips;
  }
  // Fallback: pick top 3 longest non-trivial segments from transcript
  const segs = (store.detail.segments || [])
    .filter((s) => s.speaker_id === speakerId && (s.text || "").trim().length >= 4)
    .sort((a, b) => (b.end_ms - b.begin_ms) - (a.end_ms - a.begin_ms))
    .slice(0, 3);
  return segs.map((s) => ({ begin_ms: s.begin_ms, end_ms: s.end_ms, text: s.text }));
}

function openSpeakerPopover(speakerId, anchorEl) {
  if (store.ui.activeSpeakerPopover === speakerId) {
    closeSpeakerPopover();
    return;
  }
  closeAllPopovers();
  stopAudition();

  const m = store.detail.meeting;
  const stats = m?.speaker_stats || [];
  const spk = stats.find((s) => s.speaker_id === speakerId);
  if (!spk) return;

  store.ui.activeSpeakerPopover = speakerId;
  store.ui.auditionSpeakerId = speakerId;
  store.ui.auditionClipIndex = 0;
  renderSpeakerStrip();

  const clips = getSpeakerClipsInfo(speakerId);
  const clipCount = Math.max(1, Math.min(3, auditionClipCounts.get(speakerId) || clips.length || 3));
  const quoteText = clips[0]?.text || "点击播放试听该发言人原声片段";
  const srcLabel = spk.source === "mic" ? "本机麦" : spk.source === "remote" ? "会议音" : "混音";
  const mergeOpts = stats
    .filter((other) => other.speaker_id !== speakerId)
    .map((other) => `<option value="${escapeHtml(other.speaker_id)}">并入 ${escapeHtml(other.display_name)}</option>`)
    .join("");

  const pop = $("speakerPopover");
  pop.innerHTML = `
    <div class="spk-pop-head">
      <div class="spk-pop-title">
        <span class="spk-dot-sm" style="background:${speakerColorVar(speakerId)}"></span>
        <span>${escapeHtml(spk.display_name)}</span>
      </div>
      <span class="spk-pop-meta">${srcLabel} · ${spk.segment_count} 段 · ${fmtDuration((spk.duration_ms || 0) / 1000)}</span>
    </div>

    <div class="audition-box">
      <div class="audition-row">
        <button type="button" class="btn btn-sm btn-primary" id="auditionToggleBtn" data-action="toggle-audition" data-speaker-id="${escapeHtml(speakerId)}">
          <span id="auditionPlayIcon">${icon("play", "ico-xs")}</span>
          <span>试听</span>
        </button>
        <canvas class="audition-wave" id="auditionWaveCanvas" width="160" height="56"></canvas>
        <button type="button" class="btn-micro" id="auditionNextBtn" data-action="next-audition-clip" data-speaker-id="${escapeHtml(speakerId)}" title="切换到该发言人的另一段代表原声">
          换一句 <span class="tabular" id="auditionIdxLabel">1/${clipCount}</span>
        </button>
      </div>
      <div class="audition-quote" id="auditionQuoteText">“${escapeHtml(quoteText)}”</div>
    </div>

    <div class="spk-rename-row">
      <input type="text" class="input-clean" id="spkPopNameInput" value="${escapeHtml(spk.display_name)}" placeholder="输入真实姓名，按 Enter 保存..." />
      <button type="button" class="btn btn-sm btn-primary" data-action="commit-speaker-rename" data-speaker-id="${escapeHtml(speakerId)}">保存</button>
    </div>

    <div class="spk-pop-footer">
      <button type="button" class="btn-micro" data-action="toggle-speaker-filter" data-speaker-id="${escapeHtml(speakerId)}">
        ${store.ui.speakerFilter === speakerId ? "显示全部发言" : "仅看 TA 的发言"}
      </button>
      ${
        mergeOpts
          ? `<select class="select-clean select-sm" id="spkMergeSelect" data-speaker-id="${escapeHtml(speakerId)}">
              <option value="">合并至...</option>
              ${mergeOpts}
            </select>`
          : ""
      }
    </div>
  `;

  pop.classList.remove("hidden");
  // renderSpeakerStrip() replaced the DOM node, so re-query the live pill anchor!
  const freshAnchor =
    document.querySelector(`.spk-pill[data-speaker-id="${CSS.escape(speakerId)}"]`) || anchorEl;
  positionFloatingEl(pop, freshAnchor);
  drawIdleAuditionWave();

  const nameInput = $("spkPopNameInput");
  if (nameInput) {
    nameInput.focus();
    nameInput.select();
    nameInput.addEventListener("keydown", (e) => {
      if (e.key === "Enter") {
        e.preventDefault();
        renameSpeaker(speakerId, nameInput.value);
      }
    });
  }
  const mergeSel = $("spkMergeSelect");
  if (mergeSel) {
    mergeSel.addEventListener("change", () => {
      const targetId = mergeSel.value;
      mergeSel.value = "";
      if (targetId) mergeSpeaker(speakerId, targetId);
    });
  }
}

function closeSpeakerPopover() {
  if (!store.ui.activeSpeakerPopover) return;
  stopAudition();
  store.ui.activeSpeakerPopover = null;
  $("speakerPopover").classList.add("hidden");
  renderSpeakerStrip();
}

function ensureAuditionAnalyser() {
  const audio = $("auditionAudio");
  if (!audioCtx) {
    const AC = window.AudioContext || window.webkitAudioContext;
    if (!AC) return null;
    audioCtx = new AC();
    auditionSource = audioCtx.createMediaElementSource(audio);
    auditionAnalyser = audioCtx.createAnalyser();
    auditionAnalyser.fftSize = 64;
    auditionAnalyser.smoothingTimeConstant = 0.72;
    auditionSource.connect(auditionAnalyser);
    auditionAnalyser.connect(audioCtx.destination);
  }
  if (audioCtx.state === "suspended") {
    audioCtx.resume().catch(() => {});
  }
  return auditionAnalyser;
}

function drawIdleAuditionWave() {
  const canvas = $("auditionWaveCanvas");
  const ctx = canvas?.getContext("2d");
  if (!ctx) return;
  const W = canvas.width;
  const H = canvas.height;
  ctx.clearRect(0, 0, W, H);
  const cTrack = resolveCssColor("--wave-idle") || resolveCssColor("--timeline-track") || "gray";
  const bars = 22;
  const gap = 3;
  const bw = Math.max(2, Math.floor((W - (bars - 1) * gap) / bars));
  ctx.fillStyle = cTrack;
  for (let i = 0; i < bars; i++) {
    const h = 6 + Math.round(Math.abs(Math.sin(i * 0.65)) * 12);
    ctx.beginPath();
    ctx.roundRect(i * (bw + gap), Math.round((H - h) / 2), bw, h, 2);
    ctx.fill();
  }
}

function startAuditionWaveLoop() {
  cancelAnimationFrame(auditionRaf);
  const canvas = $("auditionWaveCanvas");
  const ctx = canvas?.getContext("2d");
  if (!ctx) return;
  const analyser = auditionAnalyser;
  const freqData = analyser ? new Uint8Array(analyser.frequencyBinCount) : null;
  const audio = $("auditionAudio");

  const tick = () => {
    if (!store.ui.auditionPlaying) {
      drawIdleAuditionWave();
      return;
    }
    const W = canvas.width;
    const H = canvas.height;
    ctx.clearRect(0, 0, W, H);

    const cAccent = resolveCssColor("--accent") || "blue";
    const cTrack = resolveCssColor("--wave-idle") || resolveCssColor("--timeline-track") || "gray";
    const progress = audio.duration > 0 ? audio.currentTime / audio.duration : 0;

    if (analyser && freqData) {
      analyser.getByteFrequencyData(freqData);
    }

    const bars = 22;
    const gap = 3;
    const bw = Math.max(2, Math.floor((W - (bars - 1) * gap) / bars));
    for (let i = 0; i < bars; i++) {
      const bin = freqData ? freqData[Math.min(freqData.length - 1, Math.floor((i / bars) * 18))] / 255 : 0.4;
      const bh = Math.max(6, Math.round((0.16 + bin * 0.84) * (H - 8)));
      const x = i * (bw + gap);
      const y = Math.round((H - bh) / 2);
      ctx.fillStyle = i / bars <= progress ? cAccent : cTrack;
      ctx.beginPath();
      ctx.roundRect(x, y, bw, bh, 2);
      ctx.fill();
    }
    auditionRaf = requestAnimationFrame(tick);
  };
  auditionRaf = requestAnimationFrame(tick);
}

async function playAuditionClip(speakerId, clipIndex = 0) {
  if (!store.selectedId || !speakerId) return;

  // Fix Bug 1: Always pause main video/audio before auditioning so tracks NEVER clash!
  const mainMedia = getActiveMediaEl();
  if (mainMedia && !mainMedia.paused) {
    mainMedia.pause();
  }

  const audio = $("auditionAudio");
  const url = `/api/meetings/${encodeURIComponent(store.selectedId)}/speaker-clip/${encodeURIComponent(speakerId)}?index=${clipIndex}`;

  // Fetch headers cleanly (to read X-Clip-Count / X-Clip-Text) & play blob URL
  try {
    ensureAuditionAnalyser();
    const res = await fetch(url);
    if (!res.ok) {
      throw new Error(`试听片段获取失败 (${res.status})`);
    }
    const hdrCount = Number(res.headers.get("X-Clip-Count"));
    const hdrText = res.headers.get("X-Clip-Text");
    if (Number.isFinite(hdrCount) && hdrCount > 0) {
      auditionClipCounts.set(speakerId, hdrCount);
    }

    const clips = getSpeakerClipsInfo(speakerId);
    const totalClips = auditionClipCounts.get(speakerId) || Math.max(1, clips.length);
    const decodedText = hdrText ? decodeURIComponent(hdrText) : clips[clipIndex]?.text || "";

    const idxLabel = $("auditionIdxLabel");
    if (idxLabel) idxLabel.textContent = `${(clipIndex % totalClips) + 1}/${totalClips}`;
    const quoteEl = $("auditionQuoteText");
    if (quoteEl && decodedText) quoteEl.textContent = `“${decodedText}”`;

    const blob = await res.blob();
    const prevUrl = audio.dataset.blobUrl;
    if (prevUrl) URL.revokeObjectURL(prevUrl);
    const blobUrl = URL.createObjectURL(blob);
    audio.dataset.blobUrl = blobUrl;
    audio.src = blobUrl;

    store.ui.auditionSpeakerId = speakerId;
    store.ui.auditionClipIndex = clipIndex;
    store.ui.auditionPlaying = true;
    const ico = $("auditionPlayIcon");
    if (ico) ico.innerHTML = icon("pause", "ico-xs");

    await audio.play();
    startAuditionWaveLoop();
  } catch (e) {
    stopAudition();
    toast(e.message || "试听失败", "error");
  }
}

function stopAudition() {
  const audio = $("auditionAudio");
  if (audio && !audio.paused) {
    audio.pause();
  }
  store.ui.auditionPlaying = false;
  cancelAnimationFrame(auditionRaf);
  const ico = $("auditionPlayIcon");
  if (ico) ico.innerHTML = icon("play", "ico-xs");
  drawIdleAuditionWave();
}

async function renameSpeaker(speakerId, newNameRaw, { isUndo = false } = {}) {
  const m = store.detail.meeting;
  if (!m) return;
  const newName = String(newNameRaw || "").trim();
  const oldName = m.speakers?.[speakerId] || (m.speaker_stats || []).find((s) => s.speaker_id === speakerId)?.display_name;
  if (!newName || newName === oldName) {
    closeSpeakerPopover();
    return;
  }

  try {
    const res = await api(`/api/meetings/${encodeURIComponent(m.id)}/speakers/rename`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ speaker_id: speakerId, new_name: newName }),
    });
    patchDetail(
      {
        meeting: res.meeting,
        segments: res.segments || store.detail.segments,
        summary_md: res.summary_md ?? store.detail.summary_md,
        action_items: res.action_items ?? store.detail.action_items,
        speaker_hints: res.speaker_hints ?? store.detail.speaker_hints,
      },
      ["detail"]
    );

    closeSpeakerPopover();
    triggerRenameHighlight(newName);
    renderDetailHeader();
    renderTimeline();
    renderSpeakerStrip();
    renderActionItems();
    renderSummaryPane();
    renderTranscriptFilterBar();
    renderTranscriptList({ resetScroll: false });

    if (!isUndo && oldName) {
      toast(`已将「${oldName}」更名为「${newName}」，全文已同步`, "success", {
        actionLabel: "撤销",
        duration: 5000,
        onAction: () => renameSpeaker(speakerId, oldName, { isUndo: true }),
      });
    } else {
      toast(`已恢复发言人名称为「${newName}」`, "info");
    }
  } catch (e) {
    toast(e.message, "error");
  }
}

function triggerRenameHighlight(name) {
  clearTimeout(highlightRenamedTimer);
  highlightRenamedName = name;
  highlightRenamedTimer = setTimeout(() => {
    highlightRenamedName = null;
  }, 2400);
}

async function mergeSpeaker(sourceId, targetId) {
  const m = store.detail.meeting;
  if (!m || !sourceId || !targetId || sourceId === targetId) return;
  try {
    const res = await api(`/api/meetings/${encodeURIComponent(m.id)}/speakers/merge`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ source_speaker_id: sourceId, target_speaker_id: targetId }),
    });
    // Fix Bug 3: Reset or remap speakerFilter if user was filtering on the merged-away source speaker!
    if (store.ui.speakerFilter === sourceId) {
      store.ui.speakerFilter = targetId;
    }
    patchDetail(
      {
        meeting: res.meeting,
        segments: res.segments || store.detail.segments,
        summary_md: res.summary_md ?? store.detail.summary_md,
        action_items: res.action_items ?? store.detail.action_items,
        speaker_hints: res.speaker_hints ?? store.detail.speaker_hints,
      },
      ["detail"]
    );

    closeSpeakerPopover();
    renderTimeline();
    renderSpeakerStrip();
    renderActionItems();
    renderSummaryPane();
    renderTranscriptFilterBar();
    renderTranscriptList({ resetScroll: false });
    toast("已合并发言人并同步全文", "success");
  } catch (e) {
    toast(e.message, "error");
  }
}

// ============================================================================
// Summary Pane, Action Items Checklist & Evidence Hover Preview
// ============================================================================

function buildAssigneeSelectOptions(selectedId, fallbackName = "") {
  const speakers = store.detail.meeting?.speakers || {};
  const entries = Object.entries(speakers);
  let matched = false;
  const opts = [`<option value="">待明确</option>`];
  for (const [sid, sname] of entries) {
    const isSel = selectedId && sid === selectedId;
    if (isSel) matched = true;
    opts.push(`<option value="${escapeHtml(sid)}"${isSel ? " selected" : ""}>${escapeHtml(sname)}</option>`);
  }
  if (!matched && fallbackName && fallbackName !== "待明确") {
    opts.push(`<option value="__custom__:${escapeHtml(fallbackName)}" selected>${escapeHtml(fallbackName)}</option>`);
  }
  return opts.join("");
}

function parseAssigneeChoice(val) {
  const speakers = store.detail.meeting?.speakers || {};
  if (!val) {
    return { assignee_speaker_id: null, assignee_name: "待明确" };
  }
  if (val.startsWith("__custom__:")) {
    return { assignee_speaker_id: null, assignee_name: val.slice("__custom__:".length) || "待明确" };
  }
  return { assignee_speaker_id: val, assignee_name: speakers[val] || val };
}

function renderActionItems() {
  const panel = $("actionItemsPanel");
  const m = store.detail.meeting;
  if (!m) {
    panel.classList.add("hidden");
    panel.innerHTML = "";
    return;
  }

  const items = store.detail.action_items || [];
  const doneCount = items.filter((a) => a.done).length;
  panel.classList.remove("hidden");

  const addFormHtml = store.ui.addingAction
    ? `
      <div class="action-composer" id="newActionComposer">
        <div class="action-composer-row">
          <input type="text" class="input-clean" id="newActionTextInput" placeholder="输入待办事项内容（按 Enter 保存）..." autocomplete="off" />
        </div>
        <div class="action-composer-foot">
          <div class="action-composer-fields">
            <select class="select-clean select-sm" id="newActionAssigneeSelect" aria-label="负责人">
              ${buildAssigneeSelectOptions("", "")}
            </select>
            <input type="text" class="input-clean action-due-input" id="newActionDueInput" placeholder="截止日期（如 本周五）" autocomplete="off" />
          </div>
          <div class="topbar-right">
            <button type="button" class="btn btn-sm btn-ghost" data-action="cancel-add-action">取消</button>
            <button type="button" class="btn btn-sm btn-primary" data-action="submit-add-action">添加</button>
          </div>
        </div>
      </div>
    `
    : "";

  const rowsHtml = items
    .map((a) => {
      if (store.ui.editingActionId === a.id) {
        const dueVal = a.due_date && a.due_date !== "待明确" ? a.due_date : "";
        return `
          <div class="action-composer is-row-edit" data-edit-action-id="${escapeHtml(a.id)}">
            <div class="action-composer-row">
              <input type="text" class="input-clean action-edit-text" value="${escapeHtml(a.text)}" placeholder="待办内容..." autocomplete="off" />
            </div>
            <div class="action-composer-foot">
              <div class="action-composer-fields">
                <select class="select-clean select-sm action-edit-assignee" aria-label="负责人">
                  ${buildAssigneeSelectOptions(a.assignee_speaker_id, a.assignee_name)}
                </select>
                <input type="text" class="input-clean action-due-input action-edit-due" value="${escapeHtml(dueVal)}" placeholder="截止日期（如 本周五）" autocomplete="off" />
              </div>
              <div class="topbar-right">
                <button type="button" class="btn btn-sm btn-ghost" data-action="cancel-edit-action">取消</button>
                <button type="button" class="btn btn-sm btn-primary" data-action="save-edit-action" data-action-id="${escapeHtml(a.id)}">保存</button>
              </div>
            </div>
          </div>
        `;
      }

      const ts = a.timestamp_ms ? fmtDuration(a.timestamp_ms / 1000) : "";
      const sec = a.timestamp_ms ? a.timestamp_ms / 1000 : 0;
      const segAttr = a.segment_id ? ` data-seg-id="${escapeHtml(a.segment_id)}"` : "";
      return `
        <div class="action-row${a.done ? " is-done" : ""}">
          <button type="button" class="action-check" data-action="toggle-action-item" data-action-id="${escapeHtml(a.id)}" aria-label="切换完成状态">
            ${a.done ? icon("check", "ico-xs") : ""}
          </button>
          <div class="action-body">
            <div class="action-text is-editable" data-action="edit-action-item" data-action-id="${escapeHtml(a.id)}" title="点击编辑内容、负责人或截止日期">${escapeHtml(a.text)}</div>
            <div class="action-meta">
              ${a.assignee_name ? `<span>负责人：<strong>${escapeHtml(a.assignee_name)}</strong></span>` : ""}
              ${a.due_date ? `<span>节点：${escapeHtml(a.due_date)}</span>` : ""}
              ${
                ts
                  ? `<button type="button" class="ts-chip" data-action="seek-evidence" data-sec="${sec}" data-ts="${ts}"${segAttr}>${ts}</button>`
                  : ""
              }
            </div>
          </div>
          <div class="action-row-ops">
            <button type="button" class="icon-btn" data-action="edit-action-item" data-action-id="${escapeHtml(a.id)}" title="编辑待办" aria-label="编辑待办">
              ${icon("edit", "ico-xs")}
            </button>
            <button type="button" class="icon-btn" data-action="delete-action-item" data-action-id="${escapeHtml(a.id)}" title="删除待办" aria-label="删除待办">
              ${icon("trash", "ico-xs")}
            </button>
          </div>
        </div>
      `;
    })
    .join("");

  panel.innerHTML = `
    <div class="actions-panel-head">
      <span class="actions-panel-head-left">
        <span>待办行动项</span>
        <span class="count-pill tabular">${doneCount} / ${items.length}</span>
      </span>
      <button type="button" class="btn-micro actions-add-btn" data-action="open-add-action">
        ${icon("plus", "ico-xs")}
        <span>添加待办</span>
      </button>
    </div>
    ${addFormHtml}
    <div class="action-item-list">
      ${rowsHtml || (!store.ui.addingAction ? '<div class="actions-empty-hint">暂无待办事项，点击右上角「+ 添加待办」快速记录</div>' : "")}
    </div>
  `;

  if (store.ui.addingAction) {
    requestAnimationFrame(() => $("newActionTextInput")?.focus());
  } else if (store.ui.editingActionId) {
    requestAnimationFrame(() => {
      const inp = panel.querySelector(`.action-composer[data-edit-action-id="${CSS.escape(store.ui.editingActionId)}"] .action-edit-text`);
      if (inp) {
        inp.focus();
        inp.setSelectionRange(inp.value.length, inp.value.length);
      }
    });
  }
}

function openAddAction() {
  if (!store.detail.meeting) return;
  store.ui.editingActionId = null;
  store.ui.addingAction = true;
  renderActionItems();
}

function cancelAddAction() {
  store.ui.addingAction = false;
  renderActionItems();
}

async function submitAddAction() {
  const m = store.detail.meeting;
  if (!m) return;
  const text = ($("newActionTextInput")?.value || "").trim();
  if (!text) {
    toast("请输入待办内容", "warn");
    $("newActionTextInput")?.focus();
    return;
  }
  const { assignee_speaker_id, assignee_name } = parseAssigneeChoice($("newActionAssigneeSelect")?.value || "");
  const due_date = ($("newActionDueInput")?.value || "").trim();

  try {
    const res = await api(`/api/meetings/${encodeURIComponent(m.id)}/actions`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        text,
        assignee_speaker_id,
        assignee_name,
        due_date,
        timestamp_ms: Math.round((store.player.currentTime || 0) * 1000),
        segment_id: null,
      }),
    });
    store.ui.addingAction = false;
    const list = Array.isArray(res.action_items)
      ? res.action_items
      : res.action_item
        ? [...(store.detail.action_items || []), res.action_item]
        : store.detail.action_items;
    patchDetail({ action_items: list }, ["actions"]);
    renderActionItems();
    toast("已添加待办事项", "success");
  } catch (e) {
    toast(e.message, "error");
  }
}

function openEditAction(actionId) {
  if (!store.detail.meeting || !actionId) return;
  store.ui.addingAction = false;
  store.ui.editingActionId = actionId;
  renderActionItems();
}

function cancelEditAction() {
  if (!store.ui.editingActionId) return;
  store.ui.editingActionId = null;
  renderActionItems();
}

async function saveEditAction(actionId) {
  const m = store.detail.meeting;
  if (!m || !actionId) return;
  const wrap = document.querySelector(`.action-composer[data-edit-action-id="${CSS.escape(actionId)}"]`);
  if (!wrap) return;

  const text = (wrap.querySelector(".action-edit-text")?.value || "").trim();
  if (!text) {
    toast("待办内容不能为空", "warn");
    wrap.querySelector(".action-edit-text")?.focus();
    return;
  }
  const { assignee_speaker_id, assignee_name } = parseAssigneeChoice(wrap.querySelector(".action-edit-assignee")?.value || "");
  const due_date = (wrap.querySelector(".action-edit-due")?.value || "").trim();

  try {
    const res = await api(`/api/meetings/${encodeURIComponent(m.id)}/actions/${encodeURIComponent(actionId)}`, {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ text, assignee_speaker_id, assignee_name, due_date }),
    });
    store.ui.editingActionId = null;
    if (Array.isArray(res.action_items)) {
      patchDetail({ action_items: res.action_items }, ["actions"]);
    }
    renderActionItems();
    toast("已更新待办事项", "success");
  } catch (e) {
    toast(e.message, "error");
  }
}

async function deleteActionItem(actionId) {
  const m = store.detail.meeting;
  if (!m || !actionId) return;
  const items = store.detail.action_items || [];
  const snapshot = items.find((a) => a.id === actionId);
  if (!snapshot) return;

  const optimistic = items.filter((a) => a.id !== actionId);
  if (store.ui.editingActionId === actionId) store.ui.editingActionId = null;
  patchDetail({ action_items: optimistic }, ["actions"]);
  renderActionItems();

  try {
    const res = await api(`/api/meetings/${encodeURIComponent(m.id)}/actions/${encodeURIComponent(actionId)}`, {
      method: "DELETE",
    });
    if (Array.isArray(res.action_items)) {
      patchDetail({ action_items: res.action_items }, ["actions"]);
      renderActionItems();
    }
    const meetingId = m.id;
    toast("已删除待办事项", "info", {
      actionLabel: "撤销",
      duration: 4500,
      onAction: async () => {
        try {
          const restored = await api(`/api/meetings/${encodeURIComponent(meetingId)}/actions`, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
              text: snapshot.text,
              assignee_speaker_id: snapshot.assignee_speaker_id || null,
              assignee_name: snapshot.assignee_name || null,
              due_date: snapshot.due_date || "",
              timestamp_ms: snapshot.timestamp_ms || 0,
              segment_id: snapshot.segment_id || null,
            }),
          });
          if (store.selectedId === meetingId && Array.isArray(restored.action_items)) {
            patchDetail({ action_items: restored.action_items }, ["actions"]);
            renderActionItems();
          }
          toast("已恢复待办事项", "success");
        } catch (err) {
          toast(err.message, "error");
        }
      },
    });
  } catch (e) {
    patchDetail({ action_items: items }, ["actions"]);
    renderActionItems();
    toast(e.message, "error");
  }
}

async function toggleActionItem(actionId) {
  const m = store.detail.meeting;
  if (!m) return;
  const items = store.detail.action_items || [];
  const target = items.find((a) => a.id === actionId);
  if (!target) return;

  const nextDone = !target.done;
  const optimistic = items.map((a) => (a.id === actionId ? { ...a, done: nextDone } : a));
  patchDetail({ action_items: optimistic }, ["actions"]);
  renderActionItems();

  try {
    const res = await api(`/api/meetings/${encodeURIComponent(m.id)}/actions/${encodeURIComponent(actionId)}`, {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ done: nextDone }),
    });
    if (Array.isArray(res.action_items)) {
      patchDetail({ action_items: res.action_items }, ["actions"]);
      renderActionItems();
    }
  } catch (e) {
    // Rollback on failure
    patchDetail({ action_items: items }, ["actions"]);
    renderActionItems();
    toast(e.message, "error");
  }
}

function renderSummaryStaleBanner() {
  const el = $("summaryStaleBanner");
  if (!el) return;
  const m = store.detail.meeting;
  const show = Boolean(m && m.transcript_edited && !store.detail.summaryStreaming);
  el.classList.toggle("hidden", !show);
}

function renderSummaryPane() {
  const pane = $("summaryPane");
  const badge = $("summaryStreamBadge");
  const isStreaming = Boolean(store.detail.summaryStreaming);
  badge.classList.toggle("hidden", !isStreaming);
  renderSummaryStaleBanner();

  const raw = isStreaming ? store.detail.streamBuffer : store.detail.summary_md;
  const html = renderMarkdown(raw, {
    speakers: store.detail.meeting?.speakers || {},
    streaming: isStreaming,
    renamedName: highlightRenamedName,
  });

  if (!html) {
    pane.innerHTML = `<div class="vlist-empty">暂无会议纪要。录制完成后将自动流式生成，或点击上方「重新生成」。</div>`;
    return;
  }
  pane.innerHTML = html;
}

function jumpToEvidence({ sec = null, segId = null, play = true } = {}) {
  const allSegs = store.detail.segments || [];
  let targetSeg = null;

  if (segId) {
    targetSeg = allSegs.find((s) => s.id === segId) || null;
  }
  if (!targetSeg && sec !== null && Number.isFinite(Number(sec))) {
    const idx = findNearestSegmentIndex(allSegs, Number(sec) * 1000);
    if (idx >= 0) targetSeg = allSegs[idx];
  }

  const parsedSec = sec !== null && Number.isFinite(Number(sec)) ? Number(sec) : null;
  let seekTarget = parsedSec ?? 0;
  if (targetSeg) {
    const segBegin = (targetSeg.begin_ms || 0) / 1000;
    const segEnd = (targetSeg.end_ms || targetSeg.begin_ms || 0) / 1000;
    if (parsedSec !== null && parsedSec >= segBegin - 1 && parsedSec <= segEnd + 1) {
      seekTarget = Math.max(segBegin, segEnd > segBegin ? Math.min(segEnd, parsedSec) : parsedSec);
    } else {
      seekTarget = segBegin;
    }
  }
  seekToSeconds(seekTarget, { play });

  if (targetSeg) {
    // Ensure transcript column is visible on wide screen so user immediately sees evidence highlight
    if (store.ui.layoutMode === "summary" && window.innerWidth >= 1100) {
      applyLayoutMode("split");
    }

    // Clear filter if the target evidence segment would otherwise be hidden
    let filtered = getFilteredSegments();
    let fIdx = filtered.findIndex((s) => s.id === targetSeg.id);
    if (fIdx === -1 && (store.ui.speakerFilter !== "all" || store.ui.transcriptQuery)) {
      store.ui.speakerFilter = "all";
      store.ui.transcriptQuery = "";
      if ($("transcriptSearch")) $("transcriptSearch").value = "";
      renderTranscriptFilterBar();
      renderTranscriptList({ resetScroll: false });
      filtered = getFilteredSegments();
      fIdx = filtered.findIndex((s) => s.id === targetSeg.id);
    }

    if (fIdx >= 0) {
      vlist?.flashIndex(fIdx);
    }
  }
}

function showEvidencePreview(chipEl) {
  const sec = chipEl.dataset.sec !== undefined ? Number(chipEl.dataset.sec) : null;
  const segId = chipEl.dataset.segId || null;
  const allSegs = store.detail.segments || [];
  if (!allSegs.length) return;

  let seg = segId ? allSegs.find((s) => s.id === segId) : null;
  if (!seg && sec !== null) {
    const idx = findNearestSegmentIndex(allSegs, sec * 1000);
    if (idx >= 0) seg = allSegs[idx];
  }
  if (!seg) return;

  const preview = $("evidencePreview");
  preview.innerHTML = `
    <div class="tl-tip-head">
      <span class="tl-tip-spk"><i class="spk-dot-sm" style="background:${speakerColorVar(seg.speaker_id)}"></i>${escapeHtml(seg.speaker_name)}</span>
      <span class="mono">${fmtDuration((seg.begin_ms || 0) / 1000)}</span>
    </div>
    <div class="tl-tip-text">${escapeHtml(seg.text.length > 140 ? `${seg.text.slice(0, 140)}…` : seg.text)}</div>
  `;
  preview.classList.remove("hidden");
  positionFloatingEl(preview, chipEl, { preferAbove: true });
}

function hideEvidencePreview() {
  $("evidencePreview").classList.add("hidden");
}

// ============================================================================
// Virtualized Transcript List + Inline Editor + Smart Auto-Follow
// ============================================================================

let cachedFilteredKey = "";
let cachedFilteredSegments = [];

function getFilteredSegments() {
  const segs = store.detail.segments || [];
  const spk = store.ui.speakerFilter || "all";
  const q = (store.ui.transcriptQuery || "").trim().toLowerCase();
  const key = `${store.detail.meeting?.id || ""}|${segs.length}|${spk}|${q}`;
  if (key === cachedFilteredKey && cachedFilteredSegments._ref === segs) {
    return cachedFilteredSegments;
  }

  const out = segs.filter((s) => {
    if (spk !== "all" && s.speaker_id !== spk) return false;
    if (q) {
      const inText = (s.text || "").toLowerCase().includes(q);
      const inSpk = (s.speaker_name || "").toLowerCase().includes(q);
      if (!inText && !inSpk) return false;
    }
    return true;
  });
  out._ref = segs;
  cachedFilteredKey = key;
  cachedFilteredSegments = out;
  return out;
}

function updateFilterBarFade() {
  const bar = $("speakerFilterBar");
  if (!bar) return;
  const maxScroll = bar.scrollWidth - bar.clientWidth;
  if (maxScroll <= 2) {
    bar.classList.remove("fade-left", "fade-right", "fade-both");
    return;
  }
  const hasLeft = bar.scrollLeft > 4;
  const hasRight = bar.scrollLeft < maxScroll - 4;
  bar.classList.toggle("fade-both", hasLeft && hasRight);
  bar.classList.toggle("fade-left", hasLeft && !hasRight);
  bar.classList.toggle("fade-right", !hasLeft && hasRight);
}

function renderTranscriptFilterBar() {
  const segs = store.detail.segments || [];
  $("segCountBadge").textContent = String(segs.length);
  const speakers = store.detail.meeting?.speaker_stats || [];
  const bar = $("speakerFilterBar");

  bar.innerHTML = [
    `<button type="button" class="filter-chip${store.ui.speakerFilter === "all" ? " is-active" : ""}" data-action="set-speaker-filter" data-speaker-id="all">全部 (${segs.length})</button>`,
    ...speakers.map(
      (s) =>
        `<button type="button" class="filter-chip${store.ui.speakerFilter === s.speaker_id ? " is-active" : ""}" data-action="set-speaker-filter" data-speaker-id="${escapeHtml(s.speaker_id)}">
          <span class="spk-dot-sm" style="background:${speakerColorVar(s.speaker_id)}"></span>
          <span>${escapeHtml(s.display_name)} (${s.segment_count})</span>
        </button>`
    ),
  ].join("");
  requestAnimationFrame(updateFilterBarFade);
}

function renderTranscriptRow(seg, idx, { active, editing, flash }) {
  const ts = fmtDuration((seg.begin_ms || 0) / 1000);
  const cls = `seg-row${active ? " active-playing" : ""}${flash ? " evidence-flash" : ""}`;

  if (editing) {
    const speakers = store.detail.meeting?.speakers || {};
    const spkOptions = Object.entries(speakers)
      .map(
        ([sid, sname]) =>
          `<option value="${escapeHtml(sid)}"${sid === seg.speaker_id ? " selected" : ""}>${escapeHtml(sname)}</option>`
      )
      .join("");

    return `
      <div class="${cls}" data-seg-id="${escapeHtml(seg.id)}" data-idx="${idx}">
        <div class="seg-editor">
          <textarea class="seg-edit-textarea" data-seg-id="${escapeHtml(seg.id)}">${escapeHtml(seg.text)}</textarea>
          <div class="seg-editor-foot">
            <select class="select-clean seg-edit-speaker" aria-label="归属发言人">${spkOptions}</select>
            <div class="topbar-right">
              <span class="tiny tertiary">${isWindowsPlatform() ? "Ctrl+Enter" : "⌘Enter"} 保存 · Esc 取消</span>
              <button type="button" class="btn btn-sm btn-ghost" data-action="cancel-seg-edit">取消</button>
              <button type="button" class="btn btn-sm btn-primary" data-action="save-seg-edit" data-seg-id="${escapeHtml(seg.id)}">保存</button>
            </div>
          </div>
        </div>
      </div>
    `;
  }

  // Fix Bug 5: highlightPlainText slices RAW text first, then escapeHtml each slice -> zero entity breakage!
  const displayHtml = highlightPlainText(seg.text, store.ui.transcriptQuery);

  return `
    <div class="${cls}" data-seg-id="${escapeHtml(seg.id)}" data-idx="${idx}">
      <div class="seg-gutter">
        <button type="button" class="seg-spk-btn" data-action="edit-segment" data-seg-id="${escapeHtml(seg.id)}" title="点击修改该段归属发言人或文本">
          <span class="spk-dot-sm" style="background:${speakerColorVar(seg.speaker_id)}"></span>
          <span class="seg-spk-name">${escapeHtml(seg.speaker_name)}</span>
        </button>
        <button type="button" class="ts-chip" data-action="seek-segment" data-sec="${(seg.begin_ms || 0) / 1000}">${ts}</button>
      </div>
      <div class="seg-body">
        <div class="seg-text" data-action="seek-segment" data-sec="${(seg.begin_ms || 0) / 1000}" data-seg-id="${escapeHtml(seg.id)}">${displayHtml}</div>
      </div>
      <div class="seg-actions">
        <button type="button" class="icon-btn" data-action="edit-segment" data-seg-id="${escapeHtml(seg.id)}" title="原地编辑文字与发言人">
          ${icon("edit", "ico-xs")}
        </button>
      </div>
    </div>
  `;
}

function renderTranscriptList({ resetScroll = false } = {}) {
  cachedFilteredKey = ""; // invalidate filter cache
  const filtered = getFilteredSegments();
  $("transcriptEmpty").classList.toggle("hidden", filtered.length > 0);
  vlist?.setItems(filtered, { resetScroll, keepHeights: !resetScroll });

  const curIdx = findSegmentIndexAtMs(filtered, (store.player.currentTime || 0) * 1000);
  vlist?.setActiveIndex(curIdx);
}

function startInlineEditSegment(segId) {
  store.ui.editingSegId = segId;
  vlist?.setEditingId(segId);
  requestAnimationFrame(() => {
    const ta = document.querySelector(`.seg-edit-textarea[data-seg-id="${CSS.escape(segId)}"]`);
    if (ta) {
      ta.focus();
      ta.setSelectionRange(ta.value.length, ta.value.length);
    }
  });
}

function cancelInlineEditSegment() {
  if (!store.ui.editingSegId) return;
  store.ui.editingSegId = null;
  vlist?.setEditingId(null);
}

async function saveInlineEditSegment(segId) {
  const m = store.detail.meeting;
  if (!m) return;
  const row = document.querySelector(`.seg-row[data-seg-id="${CSS.escape(segId)}"]`);
  if (!row) return;

  const ta = row.querySelector(".seg-edit-textarea");
  const spkSel = row.querySelector(".seg-edit-speaker");
  const nextText = (ta?.value || "").trim();
  const nextSpeakerId = spkSel?.value || undefined;
  if (!nextText) {
    toast("逐字稿内容不能为空", "warn");
    return;
  }

  try {
    const res = await api(`/api/meetings/${encodeURIComponent(m.id)}/segments/${encodeURIComponent(segId)}`, {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ text: nextText, speaker_id: nextSpeakerId }),
    });
    store.ui.editingSegId = null;
    vlist?.setEditingId(null);
    const updatedMeeting = res.meeting ? { ...res.meeting, transcript_edited: res.meeting.transcript_edited ?? true } : { ...m, transcript_edited: true };
    patchDetail(
      {
        meeting: updatedMeeting,
        segments: res.segments || store.detail.segments,
      },
      ["detail"]
    );
    upsertMeetingInList(updatedMeeting);
    renderTimeline();
    renderSpeakerStrip();
    renderSummaryStaleBanner();
    renderTranscriptFilterBar();
    renderTranscriptList({ resetScroll: false });
    toast("已保存逐字稿修正，可点击纪要顶部更新纪要", "success");
  } catch (e) {
    toast(e.message, "error");
  }
}

// ============================================================================
// Cmd+K Global Command Palette & Cross-Meeting FTS5 Search (<dialog>)
// ============================================================================

function openCmdPalette() {
  closeAllPopovers();
  const dlg = $("cmdDialog");
  if (!dlg.open) dlg.showModal();
  const input = $("cmdInput");
  input.value = "";
  cmdActiveIdx = 0;
  renderCmdResults("");
  input.focus();
}

function closeCmdPalette() {
  const dlg = $("cmdDialog");
  if (dlg.open) dlg.close();
}

function getQuickCommands(query) {
  const m = store.detail.meeting;
  const unnamedSpk = (m?.speaker_stats || []).find((s) => isUnnamedSpeaker(s.display_name));
  const cmds = [
    {
      group: "快捷命令",
      title: store.live.isRecording ? "停止当前录制并生成纪要" : "开始录制腾讯会议",
      sub: "录制控制",
      icon: store.live.isRecording ? "stop" : "record",
      run: () => toggleRecording(),
    },
    ...(store.live.isRecording
      ? [
          {
            group: "快捷命令",
            title: store.live.isPaused ? "继续当前会议录制" : "暂停当前会议录制",
            sub: "录制控制（无断层衔接）",
            icon: store.live.isPaused ? "play" : "pause",
            run: () => togglePauseRecording(),
          },
        ]
      : []),
    {
      group: "快捷命令",
      title: "切换外观主题（跟随系统 / 浅色 / 暗色）",
      sub: `当前：${store.ui.theme}`,
      icon: "moon",
      run: () => cycleTheme(),
    },
    {
      group: "快捷命令",
      title: store.ui.sidebarCollapsed
        ? `展开左侧会议列表 (${isWindowsPlatform() ? "Ctrl+\\" : "⌘\\"})`
        : `折叠左侧会议列表 (${isWindowsPlatform() ? "Ctrl+\\" : "⌘\\"})`,
      sub: "视图布局",
      icon: "sidebar",
      run: () => applySidebarState(!store.ui.sidebarCollapsed),
    },
    {
      group: "快捷命令",
      title: "打开工作台设置（语音识别 ASR / 大模型 / 自动开录 / 试音）",
      sub: getAsrEngineMeta(store.settings).detail,
      icon: "settings",
      run: () => openSettings("asr"),
    },
    {
      group: "快捷命令",
      title: "打开存储占用、瘦身与系统体检",
      sub: "存储与体检",
      icon: "hardDrive",
      run: () => openSettings("storage"),
    },
  ];
  if (m) {
    if (m.stage === "waiting_rejoin") {
      cmds.push({
        group: "快捷命令",
        title: "立即结束续场等待并生成纪要",
        sub: m.title,
        icon: "sparkle",
        run: () => finalizeCurrentMeetingNow(),
      });
    }
    cmds.push({
      group: "快捷命令",
      title: "洁净复制当前纪要（纯文本发群聊）",
      sub: m.title,
      icon: "copy",
      run: () => cleanCopy("plain"),
    });
    cmds.push({
      group: "快捷命令",
      title: "打印 / 另存当前会议为 PDF",
      sub: m.title,
      icon: "printer",
      run: () => printCurrentMeeting(),
    });
    cmds.push({
      group: "快捷命令",
      title: "导出当前会议合并 Markdown 笔记",
      sub: m.title,
      icon: "external",
      run: () => exportToFolder(),
    });
    cmds.push({
      group: "快捷命令",
      title: "在当前播放时刻标记重点书签 (M)",
      sub: fmtDuration(store.player.currentTime || 0),
      icon: "bookmark",
      run: () => openBookmarkComposer(),
    });
  }
  if (store.meetings.length >= 2) {
    cmds.push({
      group: "快捷命令",
      title: store.ui.mergeMode ? "退出侧边栏多选合并模式" : "多选合并多场会议",
      sub: "会议整理",
      icon: "merge",
      run: () => {
        if (store.ui.sidebarCollapsed) applySidebarState(false);
        setMergeMode(!store.ui.mergeMode);
      },
    });
  }
  if (unnamedSpk) {
    cmds.push({
      group: "快捷命令",
      title: `认人：试听并命名「${unnamedSpk.display_name}」`,
      sub: `${unnamedSpk.segment_count} 段发言待命名`,
      icon: "users",
      run: () => {
        const pill = document.querySelector(`.spk-pill[data-speaker-id="${CSS.escape(unnamedSpk.speaker_id)}"]`);
        if (pill) openSpeakerPopover(unnamedSpk.speaker_id, pill);
      },
    });
  }

  const q = query.trim().toLowerCase();
  if (!q) return cmds;
  return cmds.filter((c) => c.title.toLowerCase().includes(q) || c.sub.toLowerCase().includes(q));
}

function cleanSearchSnippet(raw) {
  return String(raw || "")
    .replace(/\{\{spk:([A-Za-z0-9_-]+)\}\}/g, (_, sid) => store.detail.meeting?.speakers?.[sid] || sid)
    .replace(/`?\[(?:\d{1,2}:\d{2}(?::\d{2})?|#?seg_[A-Za-z0-9_-]+)(?:\s*[|,]\s*#?[A-Za-z0-9_-]+)?\]`?/g, "")
    .replace(/`?\[(?:#?seg_[A-Za-z0-9_-]*|\d{1,2}:\d{0,2}(?::\d{0,2})?)(?:\.{1,3}|\u2026)?$/g, "")
    .replace(/^#{1,6}\s+/gm, "")
    .replace(/^[-*+]\s+(?:\[[ xX]\]\s+)?/gm, "")
    .replace(/\*\*([^*]+)\*\*/g, "$1")
    .replace(/__([^_]+)__/g, "$1")
    .replace(/~~([^~]+)~~/g, "$1")
    .replace(/`([^`]+)`/g, "$1")
    .replace(/`+/g, "")
    .replace(/\|/g, " · ")
    .replace(/(?:\s*·\s*){2,}/g, " · ")
    .replace(/^\s*·\s*|\s*·\s*$/g, "")
    .replace(/\s+([。，、；：！？\u2026])/g, "$1")
    .replace(/\s+/g, " ")
    .trim();
}

async function renderCmdResults(query) {
  const q = String(query || "").trim();
  const localMeetings = store.meetings
    .filter((m) => !store.pendingDeletedIds.has(m.id))
    .filter((m) => !q || (m.title || "").toLowerCase().includes(q.toLowerCase()))
    .slice(0, 6)
    .map((m) => ({
      group: "切换会议",
      title: m.title || m.id,
      sub: `${(m.created_at || "").slice(0, 16)} · ${fmtDuration(m.compression?.duration_seconds || m.duration_seconds)}`,
      icon: "fileText",
      run: () => selectMeeting(m.id),
    }));

  const quickCmds = getQuickCommands(q);
  cmdItems = [...localMeetings, ...quickCmds];
  cmdActiveIdx = 0;
  paintCmdList(q);

  // Trigger live backend FTS5 cross-meeting search when query has >= 1 non-space char
  if (q.length >= 1) {
    $("cmdStatusText").textContent = "检索全部会议中...";
    try {
      const res = await api(`/api/search?q=${encodeURIComponent(q)}&limit=24`);
      if ($("cmdInput").value.trim() !== q) return; // stale response
      const hits = (res.hits || []).map((h) => {
        const ts = h.timestamp_ms ? fmtDuration(h.timestamp_ms / 1000) : "";
        const kindLbl = h.kind === "action" ? "待办" : h.kind === "summary" ? "纪要" : "原话";
        const cleanSnippet = cleanSearchSnippet(h.snippet || "");
        return {
          group: "跨会议全文命中 (FTS5)",
          title: `${h.meeting_title || h.meeting_id}${ts ? ` · ${ts}` : ""}`,
          subHtml: `<span class="count-pill">${kindLbl}</span> ${h.speaker_name ? `<strong>${escapeHtml(h.speaker_name)}</strong>: ` : ""}${highlightPlainText(cleanSnippet, q)}`,
          icon: "search",
          run: () =>
            selectMeeting(h.meeting_id, {
              seekSec: h.timestamp_ms ? h.timestamp_ms / 1000 : null,
              segId: h.kind === "segment" ? h.ref_id : null,
            }),
        };
      });
      cmdItems = [...hits, ...localMeetings, ...quickCmds];
      cmdActiveIdx = 0;
      $("cmdStatusText").textContent = hits.length ? `命中 ${hits.length} 条跨会议证据` : "无跨会议原文命中";
      paintCmdList(q);
    } catch {
      $("cmdStatusText").textContent = "本地会议与快捷命令";
    }
  } else {
    $("cmdStatusText").textContent = "全局 FTS5 检索 · 支持 2 字中文";
  }
}

function paintCmdList(q) {
  const host = $("cmdResults");
  if (!cmdItems.length) {
    host.innerHTML = `<div class="vlist-empty">没有找到与「${escapeHtml(q)}」相关的结果</div>`;
    return;
  }

  let lastGroup = "";
  const html = [];
  cmdItems.forEach((item, idx) => {
    if (item.group !== lastGroup) {
      lastGroup = item.group;
      html.push(`<div class="cmd-group-label">${escapeHtml(item.group)}</div>`);
    }
    const subHtml = item.subHtml || escapeHtml(item.sub || "");
    html.push(`
      <button type="button" class="cmd-item${idx === cmdActiveIdx ? " is-selected" : ""}" data-action="run-cmd-item" data-cmd-idx="${idx}">
        <span class="menu-item-left" style="min-width:0;flex:1;">
          ${icon(item.icon || "search", "ico-sm")}
          <span class="cmd-item-main">
            <span class="cmd-item-title">${highlightPlainText(item.title, q)}</span>
            <span class="cmd-item-sub">${subHtml}</span>
          </span>
        </span>
      </button>
    `);
  });
  host.innerHTML = html.join("");
}

function executeCmdIndex(idx) {
  const item = cmdItems[idx];
  if (!item) return;
  closeCmdPalette();
  item.run();
}

// ============================================================================
// Meeting Actions (Recording, Import, Title, Summary, Export, Soft-Delete Undo)
// ============================================================================

async function toggleRecording({ forceNew = false } = {}) {
  try {
    if (store.live.isRecording) {
      toast("正在停止录制并封存双轨音视频...");
      const res = await api("/api/recordings/stop", { method: "POST" });
      if (res?.meeting?.stage === "waiting_rejoin") {
        toast("录制已暂停并进入续场缓冲，重连腾讯会议将自动续接", "info");
      } else {
        toast("录制已停止，正在快速封装并并行转写", "success");
      }
      await refreshMeetingsList();
      if (res.meeting) selectMeeting(res.meeting.id);
    } else {
      if (store.micTest.active) {
        await stopMicTest({ silent: true });
      }
      const mode = store.ui.captureMode || "tencent_app";
      const body = { mode };
      if (mode === "display" && store.ui.captureDisplayId) {
        body.display_id = Number(store.ui.captureDisplayId);
      } else if (mode === "window" && store.ui.captureWindowId) {
        body.window_id = Number(store.ui.captureWindowId);
      }
      if (store.settings?.mic_device_uid) {
        body.mic_device_uid = store.settings.mic_device_uid;
      }
      if (typeof store.settings?.capture_mic === "boolean") {
        body.capture_mic = store.settings.capture_mic;
      }
      if (typeof store.settings?.capture_system_audio === "boolean") {
        body.capture_system_audio = store.settings.capture_system_audio;
      }
      if (forceNew) body.force_new = true;
      const res = await api("/api/recordings/start", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      });
      if (res?.continued) {
        const partNum = Number(res.meeting?.part_count) || 2;
        toast(`已自动续接上一场会议（第 ${partNum} 段）`, "success");
      } else {
        toast(forceNew ? "已开启全新会议双轨录制" : "已开始双轨录制", "success");
      }
      await refreshMeetingsList();
      if (res.meeting) selectMeeting(res.meeting.id);
    }
  } catch (e) {
    toast(e.message, "error");
    if (String(e.message).includes("权限")) openPermDialog();
  }
}

async function togglePauseRecording() {
  if (!store.live.isRecording || livePausePending) return;
  const isPaused = Boolean(store.live.isPaused);
  const endpoint = isPaused ? "/api/recordings/resume" : "/api/recordings/pause";
  livePausePending = true;
  const btn = $("livePauseResumeBtn");
  if (btn) btn.disabled = true;

  try {
    const res = await api(endpoint, { method: "POST" });
    const status = res?.status || res;
    if (status && typeof status === "object") {
      setSlice("live", { ...store.live, ...status });
      renderLiveRecording();
    }
    toast(isPaused ? "录制已恢复，时间轴已无缝衔接" : "录制已暂停（期间不写入画面与静音）", "info");
  } catch (e) {
    toast(e.message, "error");
  } finally {
    livePausePending = false;
    if (btn) btn.disabled = false;
  }
}

async function switchLiveVideoSource(source) {
  if (!store.live.isRecording || liveVideoSwitchPending) return;
  const normalized = ["auto", "meeting_window", "display"].includes(source) ? source : "auto";
  const currentMode = store.live.videoSourceMode || "auto";
  if (normalized === currentMode) return;

  liveVideoSwitchPending = true;
  const autoBtn = $("liveSrcAutoBtn");
  const roomBtn = $("liveSrcRoomBtn");
  const dispBtn = $("liveSrcDisplayBtn");
  if (autoBtn) autoBtn.disabled = true;
  if (roomBtn) roomBtn.disabled = true;
  if (dispBtn) dispBtn.disabled = true;

  try {
    const res = await api("/api/recordings/video-source", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ source: normalized }),
    });
    if (res?.status) {
      setSlice("live", { ...store.live, ...res.status });
      renderLiveRecording();
    }
    const toastMsg =
      normalized === "display"
        ? "已切录当前屏幕（音频仍仅录腾讯会议与麦克风）"
        : normalized === "meeting_window"
          ? "已锁定仅录制腾讯会议室窗口（切桌面不切全屏）"
          : "已切回自动追踪会议室与自共享画面";
    toast(toastMsg, "info");
  } catch (e) {
    toast(e.message, "error");
  } finally {
    liveVideoSwitchPending = false;
    if (autoBtn) autoBtn.disabled = false;
    if (roomBtn) roomBtn.disabled = false;
    if (dispBtn) dispBtn.disabled = false;
  }
}

async function finalizeCurrentMeetingNow() {
  const m = store.detail.meeting;
  if (!m || m.stage !== "waiting_rejoin") return;
  const btn = $("finalizeNowBtn");
  if (btn) btn.disabled = true;
  try {
    const res = await api(`/api/meetings/${encodeURIComponent(m.id)}/finalize-now`, {
      method: "POST",
    });
    stopRejoinCountdown();
    rejoinObservedInitialSec.delete(m.id);
    if (res?.meeting) {
      patchDetail({ meeting: { ...store.detail.meeting, ...res.meeting } }, ["detail-meta"]);
      upsertMeetingInList(res.meeting);
      renderDetailHeader();
      renderPipelineBanner();
      renderRecordRejoinMenu();
    }
    toast("已结束续场等待，立即开始生成纪要", "success");
  } catch (e) {
    if (btn) btn.disabled = false;
    toast(e.message, "error");
  }
}

// ============================================================================
// Sidebar Multi-Select Merge Mode & Merge Confirmation <dialog>
// ============================================================================

function setMergeMode(active) {
  const next = Boolean(active);
  store.ui.mergeMode = next;
  if (!next) {
    store.ui.mergeSelectedIds.clear();
  } else {
    for (const id of [...store.ui.mergeSelectedIds]) {
      const m = store.meetings.find((x) => x.id === id);
      if (!m || m.stage === "recording" || store.pendingDeletedIds.has(id)) {
        store.ui.mergeSelectedIds.delete(id);
      }
    }
  }

  $("sidebar")?.classList.toggle("is-merge-mode", next);
  const toggleBtn = $("mergeModeToggleBtn");
  if (toggleBtn) {
    toggleBtn.classList.toggle("is-active", next);
    toggleBtn.setAttribute("aria-pressed", next ? "true" : "false");
    toggleBtn.title = next ? "退出多选合并模式" : "多选合并多场会议";
  }
  $("sidebarMergeBar")?.setAttribute("aria-hidden", next ? "false" : "true");
  updateMergeSelectionUI();
  renderMeetingList();
}

function toggleMergeSelection(meetingId) {
  if (!meetingId) return;
  const m = store.meetings.find((x) => x.id === meetingId);
  if (!m) return;
  if (m.stage === "recording") {
    toast("录制中的会议暂不可参与合并", "warn");
    return;
  }
  if (store.ui.mergeSelectedIds.has(meetingId)) {
    store.ui.mergeSelectedIds.delete(meetingId);
  } else {
    store.ui.mergeSelectedIds.add(meetingId);
  }
  patchSidebarItem(m);
  updateMergeSelectionUI();
}

function updateMergeSelectionUI() {
  for (const id of [...store.ui.mergeSelectedIds]) {
    const m = store.meetings.find((x) => x.id === id);
    if (!m || m.stage === "recording" || store.pendingDeletedIds.has(id)) {
      store.ui.mergeSelectedIds.delete(id);
    }
  }
  const count = store.ui.mergeSelectedIds.size;
  const countEl = $("mergeSelectedCount");
  if (countEl) countEl.textContent = `已选 ${count} 场`;
  const openBtn = $("openMergeDialogBtn");
  if (openBtn) openBtn.disabled = count < 2;
}

function getOrderedMergeMeetings() {
  return store.meetings
    .filter(
      (m) =>
        store.ui.mergeSelectedIds.has(m.id) &&
        m.stage !== "recording" &&
        !store.pendingDeletedIds.has(m.id)
    )
    .sort((a, b) => String(a.created_at || "").localeCompare(String(b.created_at || "")));
}

function openMergeDialog() {
  const ordered = getOrderedMergeMeetings();
  if (ordered.length < 2) {
    toast("请至少选择 2 场非录制中的会议", "warn");
    return;
  }
  closeAllPopovers();

  const totalSec = ordered.reduce(
    (sum, m) => sum + (Number(m.compression?.duration_seconds || m.duration_seconds) || 0),
    0
  );
  $("mergeSummaryLabel").textContent = `将按时间顺序依次拼接以下 ${ordered.length} 场会议`;
  $("mergeTotalDuration").textContent = `预计总时长 ${fmtDuration(totalSec)}`;

  $("mergeMeetingList").innerHTML = ordered
    .map((m, idx) => {
      const dur = Number(m.compression?.duration_seconds || m.duration_seconds) || 0;
      const timeStr = (m.created_at || "").slice(5, 16) || m.created_at || "";
      const parts = Number(m.part_count) || 1;
      return `
        <div class="merge-preview-row">
          <span class="merge-seq-badge tabular">${idx + 1}</span>
          <div class="merge-preview-main">
            <div class="merge-preview-title" title="${escapeHtml(m.title || m.id)}">${escapeHtml(m.title || m.id)}</div>
            <div class="merge-preview-meta">
              <span class="tabular">${escapeHtml(timeStr)}</span>
              ${parts > 1 ? `<span class="mi-parts-badge">共 ${parts} 段</span>` : ""}
            </div>
          </div>
          <span class="merge-preview-dur mono">${fmtDuration(dur)}</span>
        </div>
      `;
    })
    .join("");

  const titleInput = $("mergeTitleInput");
  titleInput.value = ordered[0]?.title || "";
  $("mergeRetranscribe").checked = true;
  $("mergeDeleteSources").checked = true;

  const submitBtn = $("confirmMergeBtn");
  submitBtn.disabled = false;
  submitBtn.innerHTML = `${icon("merge", "ico-xs")}<span>确认合并</span>`;

  const dlg = $("mergeDialog");
  if (!dlg.open) dlg.showModal();
  titleInput.focus();
  titleInput.select();
}

async function submitMergeMeetings() {
  const ordered = getOrderedMergeMeetings();
  if (ordered.length < 2) {
    toast("待合并会议不足 2 场或包含正在录制的会议", "warn");
    return;
  }

  const btn = $("confirmMergeBtn");
  btn.disabled = true;
  btn.innerHTML = `${icon("spinner", "ico-xs ico-spin")}<span>正在合并...</span>`;

  const title = ($("mergeTitleInput").value || "").trim() || null;
  const retranscribe = $("mergeRetranscribe").checked;
  const delete_sources = $("mergeDeleteSources").checked;

  try {
    const res = await api("/api/meetings/merge", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        meeting_ids: ordered.map((m) => m.id),
        title,
        retranscribe,
        delete_sources,
      }),
    });
    $("mergeDialog").close();
    setMergeMode(false);
    toast(
      retranscribe
        ? "已创建合并会议，后台正在拼接音视频并统一重新转写与生成纪要"
        : "已创建合并会议，后台正在拼接音视频与逐字稿并生成统一纪要",
      "success"
    );
    if (res?.meeting) {
      upsertMeetingInList(res.meeting);
    }
    await refreshMeetingsList();
    if (res?.meeting?.id) {
      await selectMeeting(res.meeting.id);
    }
  } catch (e) {
    btn.disabled = false;
    btn.innerHTML = `${icon("merge", "ico-xs")}<span>确认合并</span>`;
    toast(e.message, "error");
  }
}

function handleImportFile(event) {
  const files = Array.from(event.target.files || []);
  event.target.value = "";
  if (!files.length) return;
  openImportDialog(files);
}

function openImportDialog(files) {
  closeAllPopovers();
  pendingImportFiles = [...files];
  renderImportDialogFiles();

  const titleInput = $("importTitleInput");
  if (titleInput) {
    titleInput.value = "";
    titleInput.placeholder =
      pendingImportFiles.length === 1
        ? `留空自动使用「${pendingImportFiles[0].name.replace(/\.[^.]+$/, "")}」`
        : "批量导入时留空将自动使用各文件名";
  }

  const defaultLangs =
    Array.isArray(store.settings?.asr_language_hints) && store.settings.asr_language_hints.length
      ? store.settings.asr_language_hints
      : ["zh", "en"];
  setLangPills("importLangHints", defaultLangs);
  if ($("importSpeakerHint")) {
    $("importSpeakerHint").value = store.settings?.asr_speaker_count_hint || "";
  }
  if ($("importTemplateSelect")) {
    $("importTemplateSelect").value = store.settings?.minutes_template || "standard";
  }

  const importAsrChip = $("importAsrSummary");
  if (importAsrChip) {
    const asrMeta = getAsrEngineMeta(store.settings);
    importAsrChip.classList.remove("hidden", "is-warn");
    if (!asrMeta.configured) {
      importAsrChip.classList.add("is-warn");
      importAsrChip.innerHTML = `${icon("alertTriangle", "ico-xs")}<span>ASR：${escapeHtml(asrMeta.shortLabel)} · 待配置 Key</span>`;
    } else {
      importAsrChip.innerHTML = `${icon(asrMeta.provider === "openai_compatible" ? "globe" : "cloud", "ico-xs")}<span>ASR：${escapeHtml(asrMeta.detail)}</span>`;
    }
  }

  const btn = $("confirmImportBtn");
  if (btn) {
    btn.disabled = pendingImportFiles.length === 0;
    btn.innerHTML = `${icon("upload", "ico-xs")}<span>开始导入</span>`;
  }

  const dlg = $("importDialog");
  if (dlg && !dlg.open) dlg.showModal();
}

function renderImportDialogFiles() {
  const totalBytes = pendingImportFiles.reduce((acc, f) => acc + (f.size || 0), 0);
  if ($("importSummaryLabel")) {
    $("importSummaryLabel").textContent = `已选 ${pendingImportFiles.length} 个音视频文件`;
  }
  if ($("importTotalSize")) {
    $("importTotalSize").textContent = fmtBytes(totalBytes);
  }
  const listEl = $("importFileList");
  if (listEl) {
    listEl.innerHTML = pendingImportFiles
      .map(
        (f, idx) => `
          <div class="merge-preview-row">
            <span class="merge-seq-badge tabular">${idx + 1}</span>
            <div class="merge-preview-main">
              <div class="merge-preview-title" title="${escapeHtml(f.name)}">${escapeHtml(f.name)}</div>
              <div class="merge-preview-meta"><span class="mono">${fmtBytes(f.size)}</span></div>
            </div>
            <button type="button" class="icon-btn import-file-remove" data-action="remove-import-file" data-file-idx="${idx}" title="移除该文件" aria-label="移除该文件">
              ${icon("x", "ico-xs")}
            </button>
          </div>
        `
      )
      .join("");
  }
  const btn = $("confirmImportBtn");
  if (btn) btn.disabled = pendingImportFiles.length === 0;
}

function removePendingImportFile(idx) {
  if (!Number.isInteger(idx) || idx < 0 || idx >= pendingImportFiles.length) return;
  pendingImportFiles.splice(idx, 1);
  if (!pendingImportFiles.length) {
    $("importDialog")?.close();
    return;
  }
  renderImportDialogFiles();
}

async function submitBatchImport() {
  if (!pendingImportFiles.length) return;

  const btn = $("confirmImportBtn");
  if (btn) {
    btn.disabled = true;
    btn.innerHTML = `${icon("spinner", "ico-xs ico-spin")}<span>正在上传导入...</span>`;
  }

  const form = new FormData();
  if (pendingImportFiles.length === 1) {
    form.append("file", pendingImportFiles[0]);
  } else {
    for (const f of pendingImportFiles) {
      form.append("files", f);
    }
  }
  const title = ($("importTitleInput")?.value || "").trim();
  if (title) form.append("title", title);

  const langs = getLangPills("importLangHints");
  if (langs.length) form.append("language_hints", langs.join(","));

  const spkHint = ($("importSpeakerHint")?.value || "").trim();
  if (spkHint) form.append("speaker_count_hint", spkHint);

  const tpl = $("importTemplateSelect")?.value || "";
  if (tpl) form.append("minutes_template", tpl);

  const count = pendingImportFiles.length;
  try {
    toast(count > 1 ? `正在批量导入 ${count} 个文件...` : `正在导入「${pendingImportFiles[0].name}」...`);
    const res = await api("/api/meetings/import", { method: "POST", body: form });
    pendingImportFiles = [];
    $("importDialog")?.close();
    const created = Array.isArray(res?.meetings) && res.meetings.length ? res.meetings : res?.meeting ? [res.meeting] : [];
    toast(
      created.length > 1 ? `成功导入 ${created.length} 个音视频文件，后台处理已启动` : "导入成功，并行处理已启动",
      "success"
    );
    await refreshMeetingsList();
    refreshStorageSummaryBadge();
    if (created[0]?.id) {
      await selectMeeting(created[0].id);
    }
  } catch (e) {
    if (btn) {
      btn.disabled = false;
      btn.innerHTML = `${icon("upload", "ico-xs")}<span>开始导入</span>`;
    }
    toast(e.message, "error");
  }
}

async function saveMeetingTitle() {
  const m = store.detail.meeting;
  if (!m) return;
  const title = $("detailTitleInput").value.trim();
  if (!title || title === m.title) return;
  try {
    const res = await api(`/api/meetings/${encodeURIComponent(m.id)}`, {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ title }),
    });
    patchDetail({ meeting: res.meeting }, ["detail"]);
    upsertMeetingInList(res.meeting);
    toast("会议标题已更新", "success");
  } catch (e) {
    toast(e.message, "error");
  }
}

async function regenerateSummary() {
  const m = store.detail.meeting;
  if (!m) return;
  const tpl = $("regenTemplateSelect").value;
  const btn = $("regenBtn");
  btn.disabled = true;

  patchDetail({ summaryStreaming: true, streamBuffer: "" }, ["summary"]);
  renderSummaryPane();

  try {
    const res = await api(`/api/meetings/${encodeURIComponent(m.id)}/summary/regenerate`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ template: tpl }),
    });
    // Support both default streaming ({ok:true, streaming:true}) and sync fallback ({summary_md})
    if (res.summary_md !== undefined) {
      patchDetail(
        {
          meeting: res.meeting || store.detail.meeting,
          summary_md: res.summary_md,
          action_items: res.action_items ?? store.detail.action_items,
          speaker_hints: res.speaker_hints ?? store.detail.speaker_hints,
          summaryStreaming: false,
          streamBuffer: "",
        },
        ["summary"]
      );
      renderDetailHeader();
      renderSpeakerStrip();
      renderActionItems();
      renderSummaryPane();
      toast("会议纪要已重新生成", "success");
    } else {
      toast("正在流式重新生成会议纪要...", "info");
    }
  } catch (e) {
    patchDetail({ summaryStreaming: false }, ["summary"]);
    renderSummaryPane();
    toast(e.message, "error");
  } finally {
    btn.disabled = false;
  }
}

async function reprocessCurrent(fromStage) {
  const m = store.detail.meeting;
  if (!m) return;
  try {
    await api(`/api/meetings/${encodeURIComponent(m.id)}/reprocess?from_stage=${encodeURIComponent(fromStage)}`, {
      method: "POST",
    });
    toast("已重新启动后台处理流水线", "success");
  } catch (e) {
    const msg = String(e?.message || "重启流水线失败");
    const needsAsrSetup = /key|密钥|asr|语音识别|百炼|openai|接口地址/i.test(msg);
    toast(
      msg,
      "error",
      needsAsrSetup
        ? {
            actionLabel: "前往设置",
            onAction: () => openSettings("asr"),
            duration: 5500,
          }
        : {}
    );
  }
}

// Soft Delete with 5s Undo Toast (Zero window.confirm!)
function requestDeleteCurrentMeeting() {
  closeAllPopovers();
  const m = store.detail.meeting;
  if (!m) return;

  const targetId = m.id;
  const targetTitle = m.title || targetId;

  store.pendingDeletedIds.add(targetId);
  renderMeetingList({ forceRebuild: true });

  // Return cleanly to workbench home instead of forcibly jumping to another meeting
  goHome({ updateHash: true, replaceHash: true });

  const timer = setTimeout(async () => {
    pendingDeleteTimers.delete(targetId);
    try {
      await api(`/api/meetings/${encodeURIComponent(targetId)}`, { method: "DELETE" });
      store.meetings = store.meetings.filter((x) => x.id !== targetId);
      store.pendingDeletedIds.delete(targetId);
      renderMeetingList({ forceRebuild: true });
      refreshStorageSummaryBadge();
    } catch (e) {
      store.pendingDeletedIds.delete(targetId);
      renderMeetingList({ forceRebuild: true });
      toast(`删除失败：${e.message}`, "error");
    }
  }, 5000);

  pendingDeleteTimers.set(targetId, { timer, meeting: m });

  toast(`已删除「${targetTitle}」`, "warn", {
    actionLabel: "撤销",
    duration: 5000,
    onAction: () => {
      const rec = pendingDeleteTimers.get(targetId);
      if (rec) {
        clearTimeout(rec.timer);
        pendingDeleteTimers.delete(targetId);
      }
      store.pendingDeletedIds.delete(targetId);
      renderMeetingList({ forceRebuild: true });
      selectMeeting(targetId);
      toast("已撤销删除", "success");
    },
  });
}

async function exportToFolder() {
  const m = store.detail.meeting;
  if (!m) return;
  try {
    const res = await api(`/api/meetings/${encodeURIComponent(m.id)}/export`, { method: "POST" });
    toast(`已导出到：${res.path}`, "success");
  } catch (e) {
    toast(e.message, "error");
    if (String(e.message).includes("设置")) {
      openSettings("export");
    }
  }
}

function downloadArtifact(kind) {
  if (!store.selectedId) return;
  window.open(`/api/meetings/${encodeURIComponent(store.selectedId)}/download/${encodeURIComponent(kind)}`, "_blank");
}

async function revealInFinder() {
  if (!store.selectedId) return;
  try {
    await api(`/api/meetings/${encodeURIComponent(store.selectedId)}/reveal`, { method: "POST" });
  } catch (e) {
    toast(e.message, "error");
  }
}

async function copyText(kind) {
  if (!store.detail.meeting) return;
  const txt =
    kind === "summary"
      ? store.detail.summary_md || ""
      : (store.detail.segments || [])
          .map((s) => `[${fmtDuration((s.begin_ms || 0) / 1000)}] ${s.speaker_name}: ${s.text}`)
          .join("\n");
  try {
    await navigator.clipboard.writeText(txt);
    toast(kind === "summary" ? "已复制会议纪要 Markdown" : "已复制完整逐字稿", "success");
  } catch {
    toast("剪贴板写入失败", "error");
  }
}

async function cleanCopy(format = "plain") {
  closeAllPopovers();
  const m = store.detail.meeting;
  if (!m) return;
  const scope = store.detail.summary_md ? "summary" : "transcript";
  try {
    const res = await api(`/api/meetings/${encodeURIComponent(m.id)}/clean-export?scope=${encodeURIComponent(scope)}`);
    const plain = res?.plain_text || res?.clean_markdown || "";
    const rich = res?.rich_html || "";

    if (format === "rich" && rich && typeof ClipboardItem !== "undefined" && navigator.clipboard?.write) {
      try {
        const item = new ClipboardItem({
          "text/html": new Blob([rich], { type: "text/html" }),
          "text/plain": new Blob([plain], { type: "text/plain" }),
        });
        await navigator.clipboard.write([item]);
        toast("已复制洁净富文本，可直接粘贴至飞书 / Word", "success");
        return;
      } catch {
        // Fallback to plain text if ClipboardItem write is denied
      }
    }

    await navigator.clipboard.writeText(plain);
    toast(
      format === "rich"
        ? "已复制洁净文本（已回退纯文本模式）"
        : "已复制洁净纯文本（已去除内部锚点，适合发群聊）",
      "success"
    );
  } catch (e) {
    toast(e.message || "洁净复制失败", "error");
  }
}

function preparePrintTranscript() {
  const host = $("printTranscriptSection");
  if (!host) return;
  const segs = store.detail.segments || [];
  if (!segs.length) {
    host.innerHTML = "";
    return;
  }
  host.innerHTML = `
    <h2 class="print-transcript-heading">完整发言逐字稿（共 ${segs.length} 段）</h2>
    ${segs
      .map(
        (s) => `
          <div class="print-seg-row">
            <span class="print-seg-ts">${fmtDuration((s.begin_ms || 0) / 1000)}</span>
            <span class="print-seg-spk">${escapeHtml(s.speaker_name)}</span>
            <span class="print-seg-text">${escapeHtml(s.text)}</span>
          </div>
        `
      )
      .join("")}
  `;
}

function printCurrentMeeting() {
  closeAllPopovers();
  if (!store.detail.meeting) return;
  preparePrintTranscript();
  window.print();
}

// ============================================================================
// Tabbed Settings Dialog (4+1 Tabs), Mic Test & System Diagnostics
// ============================================================================

const OPENAI_ASR_PRESETS = [
  {
    id: "openai",
    label: "OpenAI Whisper",
    baseUrl: "https://api.openai.com/v1",
    model: "whisper-1",
    requiresKey: true,
  },
  {
    id: "siliconflow",
    label: "硅基流动 SenseVoice",
    baseUrl: "https://api.siliconflow.cn/v1",
    model: "FunAudioLLM/SenseVoiceSmall",
    requiresKey: true,
  },
  {
    id: "groq",
    label: "Groq Whisper",
    baseUrl: "https://api.groq.com/openai/v1",
    model: "whisper-large-v3-turbo",
    requiresKey: true,
  },
  {
    id: "local",
    label: "本机 Whisper",
    baseUrl: "http://127.0.0.1:8000/v1",
    model: "Systran/faster-whisper-large-v3",
    requiresKey: false,
  },
];

let activeAsrProvider = "aliyun_dashscope";
let openaiAsrKeyClearRequested = false;
let asrTestPending = false;
let llmTestPending = false;

function normalizeAsrProvider(raw) {
  return String(raw || "").trim() === "openai_compatible" ? "openai_compatible" : "aliyun_dashscope";
}

function isLocalhostUrl(rawUrl) {
  const trimmed = String(rawUrl || "").trim();
  if (!trimmed) return false;
  try {
    const parsed = new URL(trimmed);
    const host = String(parsed.hostname || "").toLowerCase();
    return host === "localhost" || host === "127.0.0.1" || host === "::1" || host === "[::1]";
  } catch {
    return /^https?:\/\/(localhost|127\.0\.0\.1|\[::1\]|::1)(:\d+)?(\/|$)/i.test(trimmed);
  }
}

function normalizeBaseUrlForMatch(rawUrl) {
  return String(rawUrl || "")
    .trim()
    .replace(/\/+$/, "")
    .replace(/\/audio\/transcriptions$/i, "")
    .replace(/\/+$/, "")
    .toLowerCase();
}

function getAsrEngineMeta(settings, health = null) {
  const s = settings || {};
  const provider = normalizeAsrProvider(health?.asr_provider || s.asr_provider);
  if (provider === "openai_compatible") {
    const baseUrl = String(s.openai_asr_base_url || "https://api.openai.com/v1").trim();
    const model = String(health?.asr_model || s.openai_asr_model || "whisper-1").trim() || "whisper-1";
    const isLocal = isLocalhostUrl(baseUrl);
    const keySet = Boolean(s.openai_asr_api_key_set);
    const configured = keySet || isLocal || !settings;
    const shortLabel = isLocal ? "OpenAI 兼容（本机）" : "OpenAI 兼容";
    return {
      provider,
      providerLabel: isLocal ? "OpenAI 兼容（本机免 Key）" : "OpenAI 兼容接口",
      shortLabel,
      model,
      isLocal,
      configured,
      detail: `${shortLabel} · ${model}`,
      badge: !settings ? "OpenAI 兼容" : configured ? (isLocal ? "本机免 Key" : "OpenAI 兼容") : "待配置 Key",
    };
  }
  const model = String(health?.asr_model || s.aliyun_asr_model || "paraformer-v2").trim() || "paraformer-v2";
  const keySet = Boolean(s.has_aliyun_key);
  const configured = keySet || !settings;
  return {
    provider: "aliyun_dashscope",
    providerLabel: "阿里云百炼 DashScope",
    shortLabel: "阿里云百炼",
    model,
    isLocal: false,
    configured,
    detail: `阿里云百炼 DashScope · ${model}`,
    badge: !settings ? "阿里云百炼" : configured ? "百炼就绪" : "待配置 Key",
  };
}

function getLlmEngineMeta(settings) {
  const s = settings || {};
  const baseUrl = String(s.llm_base_url || "https://api.siliconflow.cn/v1").trim();
  const model = String(s.llm_model || "Qwen/Qwen3.5-27B").trim() || "Qwen/Qwen3.5-27B";
  const isLocal = isLocalhostUrl(baseUrl);
  const keySet = Boolean(s.has_llm_key);
  const configured = keySet || isLocal || !settings;
  return {
    model,
    isLocal,
    configured,
    detail: isLocal ? `${model}（本机）` : model,
    badge: !settings ? "已配置" : configured ? (isLocal ? "本机免 Key" : "已就绪") : "待配置 Key",
  };
}

function resetConnectivityTestResult(elId) {
  const el = $(elId);
  if (!el) return;
  el.className = "asr-test-result hidden";
  el.innerHTML = "";
}

function renderConnectivityTestResult(elId, state, message, latencyMs = null) {
  const el = $(elId);
  if (!el) return;
  const clsState = state === "ok" ? "is-ok" : state === "error" ? "is-error" : "is-loading";
  const icoHtml =
    state === "ok"
      ? icon("checkCircle", "ico-xs")
      : state === "error"
        ? icon("alertCircle", "ico-xs")
        : icon("spinner", "ico-xs ico-spin");
  const hasLatency = latencyMs !== null && latencyMs !== undefined && Number.isFinite(Number(latencyMs));
  const latencyHtml = hasLatency
    ? `<span class="asr-test-latency mono tabular">${Math.max(0, Math.round(Number(latencyMs)))} ms</span>`
    : "";

  el.className = `asr-test-result ${clsState}`;
  el.innerHTML = `
    <span class="asr-test-result-main">
      ${icoHtml}
      <span class="asr-test-result-text">${escapeHtml(message)}</span>
    </span>
    ${latencyHtml}
  `;
  el.scrollIntoView({ behavior: "smooth", block: "nearest" });
}

function resetAsrTestResult() {
  resetConnectivityTestResult("testAsrRes");
}

function renderAsrTestResult(state, message, latencyMs = null) {
  renderConnectivityTestResult("testAsrRes", state, message, latencyMs);
}

function resetLlmTestResult() {
  resetConnectivityTestResult("testLlmRes");
}

function renderLlmTestResult(state, message, latencyMs = null) {
  renderConnectivityTestResult("testLlmRes", state, message, latencyMs);
}

function syncOpenaiAsrPresetHighlight() {
  const bar = $("openaiAsrPresetBar");
  if (!bar) return;
  const baseNorm = normalizeBaseUrlForMatch($("setOpenaiAsrBase")?.value || "");
  const modelVal = String($("setOpenaiAsrModel")?.value || "").trim();
  bar.querySelectorAll(".asr-preset-pill").forEach((btn) => {
    const preset = OPENAI_ASR_PRESETS.find((p) => p.id === btn.dataset.preset);
    const matched =
      Boolean(preset) &&
      normalizeBaseUrlForMatch(preset.baseUrl) === baseNorm &&
      preset.model === modelVal;
    btn.classList.toggle("is-active", matched);
    btn.setAttribute("aria-pressed", matched ? "true" : "false");
  });
}

function syncOpenaiAsrKeyUi() {
  const s = store.settings || {};
  const hasSavedKey = Boolean(s.openai_asr_api_key_set);
  const effectiveKeySet = hasSavedKey && !openaiAsrKeyClearRequested;
  const masked = effectiveKeySet ? String(s.openai_asr_api_key_masked || "***") : "";
  const isLocal = isLocalhostUrl($("setOpenaiAsrBase")?.value || "");

  const statusEl = $("openaiAsrKeyStatus");
  if (statusEl) {
    statusEl.classList.remove("is-empty", "is-local", "is-warn");
    if (openaiAsrKeyClearRequested) {
      statusEl.textContent = "保存后清空";
      statusEl.classList.add("is-warn");
    } else if (effectiveKeySet) {
      statusEl.textContent = `已配置 (${masked})`;
    } else if (isLocal) {
      statusEl.textContent = "本机免填";
      statusEl.classList.add("is-local");
    } else {
      statusEl.textContent = "未配置";
      statusEl.classList.add("is-empty");
    }
  }

  const keyInput = $("setOpenaiAsrKey");
  if (keyInput) {
    if (effectiveKeySet && masked) {
      keyInput.placeholder = `${masked}（地址不变时留空保留原 Key）`;
    } else if (isLocal) {
      keyInput.placeholder = "本机地址可留空，无需填写 API Key";
    } else {
      keyInput.placeholder = "请输入 OpenAI 兼容接口 API Key（sk-...）";
    }
  }

  const clearBtn = $("clearOpenaiAsrKeyBtn");
  if (clearBtn) {
    clearBtn.classList.toggle("hidden", !hasSavedKey);
    clearBtn.classList.toggle("is-armed", openaiAsrKeyClearRequested);
    clearBtn.textContent = openaiAsrKeyClearRequested ? "撤销清空" : "清空已存 Key";
  }

  const hintEl = $("openaiAsrKeyHint");
  if (hintEl) {
    hintEl.classList.toggle("is-local", isLocal && !openaiAsrKeyClearRequested);
    if (openaiAsrKeyClearRequested) {
      hintEl.textContent = "已标记清除已保存密钥，点击下方「保存设置」后生效。";
    } else if (isLocal) {
      hintEl.textContent = "检测到本机地址（localhost / 127.0.0.1），API Key 可留空直接免密调用。";
    } else if (effectiveKeySet) {
      hintEl.textContent = "密钥保存在本机。更换接口地址时请重新填写。";
    } else {
      hintEl.textContent = "填写服务商 API Key；支持填 /v1 基地址或完整 /audio/transcriptions 路径。";
    }
  }
}

function initModelComboBoxes() {
  const dlg = $("settingsDialog");
  const pop = $("modelComboPopover");
  if (!dlg || !pop) return;

  modelCombos = new ModelComboBoxManager({
    dialogEl: dlg,
    popoverEl: pop,
    scrollContainerEl: dlg.querySelector(".modal-body"),
  });

  modelCombos.register({
    kind: "asr_aliyun",
    rootEl: $("comboAliyunModel"),
    inputEl: $("setAliyunModel"),
    metaEl: $("aliyunModelMeta"),
    supportsRemote: false,
    getParams: () => ({
      baseUrl: ($("setAliyunBase")?.value || "").trim(),
      apiKey: ($("setAliyunKey")?.value || "").trim(),
      hasSavedKey: Boolean(store.settings?.has_aliyun_key),
      keyCleared: false,
      isLocal: false,
    }),
    onSelect: () => {
      resetAsrTestResult();
    },
  });

  modelCombos.register({
    kind: "asr_openai",
    rootEl: $("comboOpenaiAsrModel"),
    inputEl: $("setOpenaiAsrModel"),
    metaEl: $("openaiAsrModelMeta"),
    supportsRemote: true,
    getParams: () => {
      const baseUrl = ($("setOpenaiAsrBase")?.value || "").trim();
      return {
        baseUrl,
        apiKey: ($("setOpenaiAsrKey")?.value || "").trim(),
        hasSavedKey: Boolean(store.settings?.openai_asr_api_key_set),
        keyCleared: Boolean(openaiAsrKeyClearRequested),
        isLocal: isLocalhostUrl(baseUrl),
      };
    },
    onSelect: () => {
      syncOpenaiAsrPresetHighlight();
      resetAsrTestResult();
    },
  });

  modelCombos.register({
    kind: "llm",
    rootEl: $("comboLlmModel"),
    inputEl: $("setLlmModel"),
    metaEl: $("llmModelMeta"),
    supportsRemote: true,
    getParams: () => {
      const baseUrl = ($("setLlmBase")?.value || "").trim();
      return {
        baseUrl,
        apiKey: ($("setLlmKey")?.value || "").trim(),
        hasSavedKey: Boolean(store.settings?.has_llm_key),
        keyCleared: false,
        isLocal: isLocalhostUrl(baseUrl),
      };
    },
    onSelect: () => {
      resetLlmTestResult();
    },
  });
}

function maybeAutoFetchModels(kind, { debounceMs = 0, force = false } = {}) {
  if (!modelCombos) return;
  if (kind === "asr_aliyun") {
    modelCombos.fetchModels("asr_aliyun", { force, debounceMs });
    return;
  }
  if (kind === "asr_openai") {
    const baseUrl = ($("setOpenaiAsrBase")?.value || "").trim();
    const typedKey = ($("setOpenaiAsrKey")?.value || "").trim();
    const hasSavedKey = Boolean(store.settings?.openai_asr_api_key_set) && !openaiAsrKeyClearRequested;
    if (isLocalhostUrl(baseUrl) || Boolean(typedKey) || hasSavedKey) {
      modelCombos.fetchModels("asr_openai", { force, debounceMs });
    }
    return;
  }
  if (kind === "llm") {
    const baseUrl = ($("setLlmBase")?.value || "").trim();
    const typedKey = ($("setLlmKey")?.value || "").trim();
    const hasSavedKey = Boolean(store.settings?.has_llm_key);
    if (isLocalhostUrl(baseUrl) || Boolean(typedKey) || hasSavedKey) {
      modelCombos.fetchModels("llm", { force, debounceMs });
    }
  }
}

function selectAsrProvider(provider, { resetTest = true } = {}) {
  const next = normalizeAsrProvider(provider);
  activeAsrProvider = next;
  modelCombos?.close({ restoreFocus: false });

  document.querySelectorAll("#asrProviderSwitch .asr-provider-opt").forEach((btn) => {
    const isAct = btn.dataset.provider === next;
    btn.classList.toggle("is-active", isAct);
    btn.setAttribute("aria-checked", isAct ? "true" : "false");
  });

  $("asrPaneAliyun")?.classList.toggle("hidden", next !== "aliyun_dashscope");
  $("asrPaneOpenai")?.classList.toggle("hidden", next !== "openai_compatible");

  const langNote = $("asrLangHintNote");
  if (langNote) {
    langNote.textContent =
      next === "openai_compatible"
        ? "单选锁定 ISO 语种，多选由模型自动识别中英混说"
        : "用于优化中英混说与方言/多语种识别";
  }

  syncOpenaiAsrPresetHighlight();
  syncOpenaiAsrKeyUi();
  if (resetTest) resetAsrTestResult();
  if ($("settingsDialog")?.open) {
    maybeAutoFetchModels(next === "openai_compatible" ? "asr_openai" : "asr_aliyun", { debounceMs: 60 });
  }
}

function applyOpenaiAsrPreset(presetId) {
  const preset = OPENAI_ASR_PRESETS.find((p) => p.id === presetId);
  if (!preset) return;
  if ($("setOpenaiAsrBase")) $("setOpenaiAsrBase").value = preset.baseUrl;
  if ($("setOpenaiAsrModel")) $("setOpenaiAsrModel").value = preset.model;

  const noteEl = $("openaiPresetHint");
  if (noteEl) {
    noteEl.classList.toggle("is-local", !preset.requiresKey);
    noteEl.textContent = preset.requiresKey
      ? `已填入「${preset.label}」· 需对应服务商 API Key`
      : `已填入「${preset.label}」· 本机地址可留空 API Key`;
  }

  syncOpenaiAsrPresetHighlight();
  syncOpenaiAsrKeyUi();
  resetAsrTestResult();

  const typedKey = ($("setOpenaiAsrKey")?.value || "").trim();
  const hasSavedKey = Boolean(store.settings?.openai_asr_api_key_set) && !openaiAsrKeyClearRequested;
  if (!preset.requiresKey || typedKey || hasSavedKey) {
    modelCombos?.fetchModels("asr_openai", { force: true, debounceMs: 120 });
  } else {
    modelCombos?.invalidate("asr_openai");
  }
}

function toggleClearOpenaiAsrKey() {
  if (!store.settings?.openai_asr_api_key_set) return;
  openaiAsrKeyClearRequested = !openaiAsrKeyClearRequested;
  if (openaiAsrKeyClearRequested && $("setOpenaiAsrKey")) {
    $("setOpenaiAsrKey").value = "";
  }
  syncOpenaiAsrKeyUi();
  resetAsrTestResult();
  modelCombos?.invalidate("asr_openai");
}

function setLangPills(containerId, langs) {
  const host = $(containerId);
  if (!host) return;
  const set = new Set(Array.isArray(langs) && langs.length ? langs : ["zh", "en"]);
  host.querySelectorAll(".lang-pill").forEach((btn) => {
    const active = set.has(btn.dataset.lang);
    btn.classList.toggle("is-active", active);
    btn.setAttribute("aria-pressed", active ? "true" : "false");
  });
}

function getLangPills(containerId) {
  const host = $(containerId);
  if (!host) return ["zh", "en"];
  const selected = [];
  host.querySelectorAll(".lang-pill.is-active").forEach((btn) => {
    if (btn.dataset.lang) selected.push(btn.dataset.lang);
  });
  return selected.length ? selected : ["zh"];
}

function toggleLangPill(btn) {
  if (!btn) return;
  const host = btn.closest(".lang-pills");
  if (!host) return;
  const isAct = btn.classList.contains("is-active");
  const activeCount = host.querySelectorAll(".lang-pill.is-active").length;
  if (isAct && activeCount <= 1) {
    toast("至少保留 1 个识别语种提示", "warn", { duration: 2000 });
    return;
  }
  btn.classList.toggle("is-active", !isAct);
  btn.setAttribute("aria-pressed", !isAct ? "true" : "false");
}

function renderHotwordsStatus(s) {
  const badge = $("hotwordsStatusBadge");
  const errEl = $("hotwordsStatusError");
  if (!badge) return;
  const status = String(s?.asr_hotwords_status || "idle").toLowerCase();
  const hasWords = Array.isArray(s?.asr_hotwords) && s.asr_hotwords.length > 0;
  const errMsg = String(s?.asr_hotwords_error || "").trim();

  badge.classList.remove("is-idle", "is-synced", "is-error");
  if (status === "synced") {
    badge.classList.add("is-synced");
    badge.textContent = hasWords ? `已同步 ${s.asr_hotwords.length} 个热词至百炼词表` : "热词已同步";
  } else if (status === "error") {
    badge.classList.add("is-error");
    badge.textContent = "热词同步失败";
  } else {
    badge.classList.add("is-idle");
    badge.textContent = hasWords ? "等待保存并同步热词表" : "热词未配置";
  }

  if (errEl) {
    errEl.textContent = errMsg;
    errEl.classList.toggle("hidden", !errMsg);
  }
}

function syncCustomPromptVisibility() {
  const wrap = $("customPromptWrap");
  const sel = $("setMinutesTemplate");
  if (!wrap || !sel) return;
  const isCustom = sel.value === "custom";
  wrap.classList.toggle("is-open", isCustom);
  wrap.setAttribute("aria-hidden", isCustom ? "false" : "true");
}

function populateMicDeviceOptions(selectedUid = "") {
  const sel = $("setMicDeviceUid");
  if (!sel) return;
  const targetUid = String(selectedUid || "");
  const inputs = Array.isArray(store.env?.audioInputs) ? store.env.audioInputs : [];
  let matched = !targetUid;
  const opts = [`<option value="">跟随系统默认</option>`];
  for (const dev of inputs) {
    const uid = String(dev.uid || "");
    const name = String(dev.name || uid || "麦克风");
    const isDef = Boolean(dev.isDefault ?? dev.is_default);
    const isSel = Boolean(targetUid && uid === targetUid);
    if (isSel) matched = true;
    opts.push(
      `<option value="${escapeHtml(uid)}"${isSel ? " selected" : ""}>${escapeHtml(name)}${isDef ? "（系统默认）" : ""}</option>`
    );
  }
  if (!matched && targetUid) {
    opts.push(`<option value="${escapeHtml(targetUid)}" selected>已保存设备（当前未连接）</option>`);
  }
  sel.innerHTML = opts.join("");
  sel.value = targetUid;
}

// --- Pre-Meeting Mic Test Meter (15s auto-stop, zero polling) ---

function drawIdleMicTestMeter() {
  const canvas = $("micTestCanvas");
  const ctx = canvas?.getContext("2d");
  if (!ctx) return;
  const W = canvas.width;
  const H = canvas.height;
  ctx.clearRect(0, 0, W, H);
  const cTrack = resolveCssColor("--wave-idle") || resolveCssColor("--timeline-track") || "gray";
  const bars = 36;
  const gap = 3;
  const bw = Math.max(3, Math.floor((W - (bars - 1) * gap) / bars));
  ctx.fillStyle = cTrack;
  for (let i = 0; i < bars; i++) {
    const bh = 6;
    const x = i * (bw + gap);
    const y = Math.round((H - bh) / 2);
    ctx.beginPath();
    ctx.roundRect(x, y, bw, bh, 2);
    ctx.fill();
  }
}

function renderMicTestControls() {
  const active = Boolean(store.micTest.active);
  const btn = $("micTestBtn");
  const lbl = $("micTestBtnLabel");
  const ico = $("micTestBtnIcon");
  const hint = $("micTestDeviceHint");
  const readout = $("micTestReadout");

  if (btn) btn.classList.toggle("is-testing", active);
  if (ico) ico.innerHTML = icon(active ? "stop" : "volume", "ico-xs");

  if (active) {
    const remSec = Math.max(0, Math.ceil((store.micTest.endsAt - Date.now()) / 1000));
    if (lbl) lbl.textContent = remSec > 0 ? `停止试音 (${remSec}s)` : "停止试音";
    if (hint) {
      hint.textContent = store.micTest.deviceName ? `正在试音：${store.micTest.deviceName}` : "正在监听麦克风输入...";
    }
    if (readout) {
      const pct = Math.min(100, Math.round((store.micTest.level || 0) * 100));
      const peakPct = Math.min(100, Math.round((store.micTest.peak || 0) * 100));
      readout.textContent = `${pct}% · 峰 ${peakPct}%`;
    }
  } else {
    if (lbl) lbl.textContent = "试音 15 秒";
    if (hint) hint.textContent = "待机零 CPU 占用";
    if (readout) readout.textContent = "未开始";
    drawIdleMicTestMeter();
  }
}

function scheduleMicTestCountdownTick() {
  clearTimeout(micTestCountdownTimer);
  micTestCountdownTimer = null;
  if (!store.micTest.active) return;
  const remMs = store.micTest.endsAt - Date.now();
  renderMicTestControls();
  if (remMs <= 0) {
    resetMicTestLocalState();
    return;
  }
  micTestCountdownTimer = setTimeout(scheduleMicTestCountdownTick, Math.min(1000, Math.max(150, (remMs % 1000) + 40)));
}

function startMicTestWaveLoop() {
  if (micTestRaf) return;
  const canvas = $("micTestCanvas");
  const ctx = canvas?.getContext("2d");
  if (!ctx) return;

  const drawFrame = () => {
    if (!store.micTest.active) {
      micTestRaf = 0;
      drawIdleMicTestMeter();
      return;
    }
    micTestWaveState.level += (micTestWaveState.targetLevel - micTestWaveState.level) * 0.34;
    const lvl = Math.max(0, Math.min(1, micTestWaveState.level));
    const peak = Math.max(lvl, Math.min(1, micTestWaveState.peak || 0));

    const W = canvas.width;
    const H = canvas.height;
    ctx.clearRect(0, 0, W, H);

    const cTrack = resolveCssColor("--wave-idle") || resolveCssColor("--timeline-track") || "gray";
    const cGood = resolveCssColor("--success") || "green";
    const cWarn = resolveCssColor("--warn") || "orange";
    const cHot = resolveCssColor("--danger") || "red";

    const bars = 36;
    const gap = 3;
    const bw = Math.max(3, Math.floor((W - (bars - 1) * gap) / bars));
    const litCount = Math.round(lvl * bars);
    const peakIdx = Math.min(bars - 1, Math.max(0, Math.round(peak * bars) - 1));

    for (let i = 0; i < bars; i++) {
      const ratio = i / bars;
      const isLit = i < litCount;
      const isPeak = peak > 0.04 && i === peakIdx;
      const bh = isLit ? Math.max(10, Math.round((0.45 + 0.55 * (1 - Math.abs(ratio - 0.5))) * (H - 6))) : 8;
      const x = i * (bw + gap);
      const y = Math.round((H - bh) / 2);

      if (isLit || isPeak) {
        ctx.fillStyle = ratio > 0.82 ? cHot : ratio > 0.62 ? cWarn : cGood;
      } else {
        ctx.fillStyle = cTrack;
      }
      ctx.beginPath();
      ctx.roundRect(x, y, bw, bh, 2);
      ctx.fill();
    }

    micTestRaf = requestAnimationFrame(drawFrame);
  };
  micTestRaf = requestAnimationFrame(drawFrame);
}

function resetMicTestLocalState() {
  clearTimeout(micTestCountdownTimer);
  micTestCountdownTimer = null;
  if (micTestRaf) {
    cancelAnimationFrame(micTestRaf);
    micTestRaf = 0;
  }
  store.micTest = { active: false, level: 0, peak: 0, deviceName: "", endsAt: 0 };
  micTestWaveState = { level: 0, targetLevel: 0, peak: 0 };
  renderMicTestControls();
}

async function startMicTest() {
  if (store.live.isRecording) {
    toast("当前正在录制会议，请先停止录制后再试音", "warn");
    return;
  }
  const deviceUid = ($("setMicDeviceUid")?.value || "").trim() || null;
  const btn = $("micTestBtn");
  if (btn) btn.disabled = true;
  try {
    const res = await api("/api/mic-test/start", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ device_uid: deviceUid }),
    });
    store.micTest = {
      active: true,
      level: 0,
      peak: 0,
      deviceName: res?.deviceName || res?.device_name || "",
      endsAt: Date.now() + 15000,
    };
    micTestWaveState = { level: 0, targetLevel: 0, peak: 0 };
    renderMicTestControls();
    startMicTestWaveLoop();
    scheduleMicTestCountdownTick();
  } catch (e) {
    resetMicTestLocalState();
    toast(e.message || "启动试音失败", "error");
  } finally {
    if (btn) btn.disabled = false;
  }
}

async function stopMicTest({ silent = false } = {}) {
  const wasActive = store.micTest.active;
  resetMicTestLocalState();
  if (!wasActive && silent) return;
  try {
    await api("/api/mic-test/stop", { method: "POST" });
  } catch (e) {
    if (!silent) toast(e.message, "error");
  }
}

function toggleMicTest() {
  if (store.micTest.active) {
    stopMicTest();
  } else {
    startMicTest();
  }
}

// --- Tab 5: Storage Summary, System Health & Logs ---

async function refreshStorageSummaryBadge() {
  try {
    const summary = await api("/api/storage/summary");
    store.ui.storageSummary = summary;
    const sizeEl = $("sidebarStorageSize");
    if (sizeEl) sizeEl.textContent = fmtBytes(summary?.total_bytes || 0);
    const bar = $("sidebarStorageBar");
    if (bar && summary) {
      bar.title = `会议总占用 ${fmtBytes(summary.total_bytes || 0)} · 磁盘可用 ${fmtBytes(summary.free_disk_bytes || 0)}（点击打开存储与体检）`;
    }
    return summary;
  } catch {
    return null;
  }
}

function renderStorageDiagnostics(summary) {
  if (!summary) return;
  if ($("diagTotalBytes")) $("diagTotalBytes").textContent = fmtBytes(summary.total_bytes || 0);
  if ($("diagFreeBytes")) $("diagFreeBytes").textContent = fmtBytes(summary.free_disk_bytes || 0);
  if ($("diagMeetingCount")) $("diagMeetingCount").textContent = `${summary.meeting_count ?? (summary.items || []).length} 场`;

  const listEl = $("diagStorageList");
  if (!listEl) return;
  const items = [...(summary.items || [])].sort((a, b) => (b.total_bytes || 0) - (a.total_bytes || 0));
  if (!items.length) {
    listEl.innerHTML = `<div class="tiny tertiary">暂无本地会议存储记录</div>`;
    return;
  }

  listEl.innerHTML = items
    .map((it) => {
      const vidStr = it.video_bytes ? `视频 ${fmtBytes(it.video_bytes)}` : "";
      const audStr = it.audio_bytes ? `音频 ${fmtBytes(it.audio_bytes)}` : "";
      const breakdown = [vidStr, audStr].filter(Boolean).join(" · ") || "文本与元数据";
      return `
        <div class="diag-storage-row">
          <div class="diag-storage-main">
            <div class="diag-storage-title" title="${escapeHtml(it.title || it.id)}">${escapeHtml(it.title || it.id)}</div>
            <div class="diag-storage-meta">
              <span class="tabular">${escapeHtml((it.created_at || "").slice(0, 16))}</span>
              <span>${escapeHtml(breakdown)}</span>
            </div>
          </div>
          <div class="diag-storage-right">
            <span class="mono small">${fmtBytes(it.total_bytes || 0)}</span>
            ${
              it.has_video
                ? `<button type="button" class="btn-micro" data-action="request-slim-meeting" data-meeting-id="${escapeHtml(it.id)}" title="删除录屏视频，保留音频、逐字稿与纪要">
                    ${icon("slim", "ico-xs")}
                    <span>瘦身</span>
                  </button>`
                : `<span class="meta-chip">已瘦身</span>`
            }
          </div>
        </div>
      `;
    })
    .join("");
}

function renderHealthDiagnostics(health) {
  if (!health) return;
  if ($("diagVersionChip")) {
    $("diagVersionChip").textContent = `v${health.version || "1.0.0"}`;
  }
  const grid = $("diagHealthGrid");
  if (!grid) return;

  const isWin = health.platform ? health.platform === "windows" : isWindowsPlatform();
  const perms = health.permissions || {};
  const ffmpegRaw = String(health.ffmpeg_version || "").trim();
  const ffmpegVerMatch = ffmpegRaw.match(/^ffmpeg\s+version\s+([^\s]+)/i);
  const ffmpegSummary = ffmpegVerMatch
    ? `ffmpeg ${ffmpegVerMatch[1]} · 音视频转码就绪`
    : ffmpegRaw || "未检测到 ffmpeg";
  const checks = [
    {
      name: "ffmpeg 工具链",
      ok: Boolean(health.ffmpeg_ok),
      badge: health.ffmpeg_ok ? "正常" : "缺失",
      detail: ffmpegSummary,
      title: ffmpegRaw || "未检测到 ffmpeg",
    },
    {
      name: "AV1 编码器 (libsvtav1)",
      ok: Boolean(health.svtav1_ok),
      badge: health.svtav1_ok ? "可用" : "降级 H.265",
      detail: health.svtav1_ok ? "支持 AV1-SCM 极小归档" : "将自动回退 H.265 归档",
    },
    {
      name: "SQLite / FTS5 数据库",
      ok: Boolean(health.sqlite_ok),
      badge: health.sqlite_ok ? "正常" : "异常",
      detail: "WAL 模式与跨会议全文索引",
    },
  ];

  if (isWin) {
    const micReady =
      perms.microphone === "authorized" ||
      (Boolean(health.menubar_connected) && perms.microphone !== "denied" && perms.microphone !== "restricted");
    const winCaptureOk = perms.screenRecording !== false && micReady;
    const micStateText =
      perms.microphone === "authorized"
        ? "已就绪"
        : perms.microphone === "denied" || perms.microphone === "restricted"
          ? "隐私受限"
          : "待检测";
    checks.push(
      {
        name: "Windows 原生运行环境",
        ok: true,
        badge: "免签名弹窗",
        detail: "WASAPI 双轨音频 + 窗口/屏幕捕获，无需 macOS TCC 授权",
      },
      {
        name: "右下角系统托盘服务",
        ok: Boolean(health.menubar_connected),
        badge: health.menubar_connected ? "已连接" : "未连接",
        detail: health.menubar_connected ? "MeetNote 系统托盘本地通道在线" : "请先启动 MeetNote.exe",
      },
      {
        name: "Windows 音频与窗口捕获",
        ok: winCaptureOk,
        badge: winCaptureOk ? "采集就绪" : "待检查",
        detail: `窗口捕获：免弹窗就绪 · 麦克风：${micStateText}`,
      }
    );
  } else {
    const permOk = Boolean(perms.screenRecording) && perms.microphone === "authorized";
    const permDetail = `录屏：${perms.screenRecording ? "已授权" : "未授权"} · 麦：${perms.microphone === "authorized" ? "已授权" : perms.microphone || "未授权"}`;
    checks.push(
      {
        name: "代码签名证书",
        ok: Boolean(health.codesign_authority),
        badge: health.codesign_authority ? "固定签名" : "临时签名",
        detail: health.codesign_authority || "建议配置本机证书持久保留权限",
      },
      {
        name: "菜单栏常驻服务",
        ok: Boolean(health.menubar_connected),
        badge: health.menubar_connected ? "已连接" : "未连接",
        detail: health.menubar_connected ? "MeetNoteBar UDS 通道在线" : "可通过 ./start.sh 拉起",
      },
      {
        name: "系统录屏与麦克风权限",
        ok: permOk,
        badge: permOk ? "双权限就绪" : "待授权",
        detail: permDetail,
      }
    );
  }

  const asrMeta = getAsrEngineMeta(store.settings, health);
  const llmMeta = getLlmEngineMeta(store.settings);
  checks.push(
    {
      name: "语音识别引擎 (ASR)",
      ok: asrMeta.configured,
      badge: asrMeta.badge,
      detail: asrMeta.detail,
    },
    {
      name: "纪要大模型 (LLM)",
      ok: llmMeta.configured,
      badge: llmMeta.badge,
      detail: llmMeta.detail,
    }
  );

  grid.innerHTML = checks
    .map(
      (c) => `
        <div class="diag-health-item">
          <div class="diag-health-left">
            <span class="diag-health-name">${escapeHtml(c.name)}</span>
            <span class="diag-health-detail" title="${escapeHtml(c.title || c.detail)}">${escapeHtml(c.detail)}</span>
          </div>
          <span class="stage-badge ${c.ok ? "stage-completed" : "stage-failed"}">${escapeHtml(c.badge)}</span>
        </div>
      `
    )
    .join("");
}

function renderLogsDiagnostics(logsData) {
  if (!logsData) return;
  if ($("diagLogSize")) {
    $("diagLogSize").textContent = logsData.size_bytes ? `(${fmtBytes(logsData.size_bytes)})` : "";
  }
  const pre = $("diagLogsPre");
  if (!pre) return;
  const lines = Array.isArray(logsData.lines) ? logsData.lines : [];
  pre.textContent = lines.length ? lines.join("\n") : "暂无最近运行日志";
  pre.scrollTop = pre.scrollHeight;
}

async function refreshDiagnosticsLogs() {
  try {
    const logs = await api("/api/system/logs?lines=200");
    store.ui.systemLogs = logs;
    renderLogsDiagnostics(logs);
  } catch (e) {
    if ($("diagLogsPre")) $("diagLogsPre").textContent = `日志加载失败：${e.message}`;
  }
}

async function loadDiagnosticsAll() {
  const [storageRes, healthRes, logsRes, settingsRes] = await Promise.allSettled([
    api("/api/storage/summary"),
    api("/api/system/health"),
    api("/api/system/logs?lines=200"),
    api("/api/settings"),
  ]);

  if (settingsRes.status === "fulfilled" && settingsRes.value) {
    store.settings = settingsRes.value;
  }
  if (storageRes.status === "fulfilled" && storageRes.value) {
    store.ui.storageSummary = storageRes.value;
    renderStorageDiagnostics(storageRes.value);
    const sizeEl = $("sidebarStorageSize");
    if (sizeEl) sizeEl.textContent = fmtBytes(storageRes.value.total_bytes || 0);
  }
  if (healthRes.status === "fulfilled" && healthRes.value) {
    store.ui.systemHealth = healthRes.value;
    renderHealthDiagnostics(healthRes.value);
  }
  if (logsRes.status === "fulfilled" && logsRes.value) {
    store.ui.systemLogs = logsRes.value;
    renderLogsDiagnostics(logsRes.value);
  }
}

function downloadSystemLogs() {
  window.open("/api/system/logs/download", "_blank");
}

function switchSettingsTab(tabName) {
  modelCombos?.close({ restoreFocus: false });
  const isStorage = tabName === "storage";
  document.querySelectorAll("#settingsTabs .settings-tab").forEach((b) => {
    b.classList.toggle("is-active", b.dataset.tab === tabName);
  });
  document.querySelectorAll("[data-settings-pane]").forEach((p) => {
    p.classList.toggle("hidden", p.dataset.settingsPane !== tabName);
  });
  const modalBody = $("settingsDialog")?.querySelector(".modal-body");
  if (modalBody) modalBody.scrollTop = 0;
  const saveBtn = $("saveSettingsBtn");
  if (saveBtn) saveBtn.classList.toggle("hidden", isStorage);
  const cancelBtn = $("settingsModalFoot")?.querySelector('[data-action="close-dialog"]');
  if (cancelBtn) cancelBtn.textContent = isStorage ? "关闭" : "取消";
  if (tabName === "capture") {
    populateMicDeviceOptions($("setMicDeviceUid")?.value ?? store.settings?.mic_device_uid ?? "");
    renderMicTestControls();
  } else if (tabName === "asr" && $("settingsDialog")?.open) {
    maybeAutoFetchModels(activeAsrProvider === "openai_compatible" ? "asr_openai" : "asr_aliyun", { debounceMs: 60 });
  } else if (tabName === "llm" && $("settingsDialog")?.open) {
    maybeAutoFetchModels("llm", { debounceMs: 60 });
  }
  if (isStorage) {
    loadDiagnosticsAll();
  }
}

async function openSettings(initialTab = "asr") {
  closeAllPopovers();
  switchSettingsTab(initialTab);
  try {
    const [s, env] = await Promise.all([api("/api/settings"), api("/api/environment").catch(() => null)]);
    store.settings = s;
    if (env) {
      setSlice("env", env);
      renderEnvironment();
    }
    populateSettingsForm(s);
    modelCombos?.resetAll();
    resetAsrTestResult();
    resetLlmTestResult();
    const dlg = $("settingsDialog");
    if (!dlg.open) dlg.showModal();
    const modalBody = dlg?.querySelector(".modal-body");
    if (modalBody) modalBody.scrollTop = 0;
    if (initialTab === "storage") {
      loadDiagnosticsAll();
    } else if (initialTab === "capture") {
      renderMicTestControls();
    } else if (initialTab === "asr") {
      maybeAutoFetchModels(activeAsrProvider === "openai_compatible" ? "asr_openai" : "asr_aliyun", { debounceMs: 0 });
    } else if (initialTab === "llm") {
      maybeAutoFetchModels("llm", { debounceMs: 0 });
    }
  } catch (e) {
    toast(e.message, "error");
  }
}

function populateSettingsForm(s) {
  openaiAsrKeyClearRequested = false;

  $("setAliyunKey").value = "";
  const aliyunStatusEl = $("aliyunKeyStatus");
  if (aliyunStatusEl) {
    aliyunStatusEl.textContent = s.has_aliyun_key ? `已配置 (${s.aliyun_api_key_masked})` : "未配置";
    aliyunStatusEl.classList.toggle("is-empty", !s.has_aliyun_key);
  }
  $("setAliyunKey").placeholder = s.has_aliyun_key && s.aliyun_api_key_masked
    ? `${s.aliyun_api_key_masked}（地址不变时留空保留原 Key）`
    : "地址不变时留空保留原 Key";
  $("setAliyunModel").value = s.aliyun_asr_model || "paraformer-v2";
  $("setAliyunBase").value = s.aliyun_base_url || "https://dashscope.aliyuncs.com/api/v1";
  $("setAsrTrackMode").value = s.asr_track_mode || "dual_track";
  $("setMyName").value = s.my_display_name || "我";
  $("setSpeakerHint").value = s.asr_speaker_count_hint || "";
  setLangPills("setAsrLangHints", s.asr_language_hints || ["zh", "en"]);
  $("setAsrHotwords").value = Array.isArray(s.asr_hotwords) ? s.asr_hotwords.join(", ") : "";
  renderHotwordsStatus(s);

  if ($("setOpenaiAsrBase")) $("setOpenaiAsrBase").value = s.openai_asr_base_url || "https://api.openai.com/v1";
  if ($("setOpenaiAsrModel")) $("setOpenaiAsrModel").value = s.openai_asr_model || "whisper-1";
  if ($("setOpenaiAsrKey")) $("setOpenaiAsrKey").value = "";
  if ($("setOpenaiAsrPrompt")) $("setOpenaiAsrPrompt").value = s.openai_asr_prompt || "";
  const presetNote = $("openaiPresetHint");
  if (presetNote) {
    const isLocal = isLocalhostUrl(s.openai_asr_base_url || "");
    presetNote.classList.toggle("is-local", isLocal);
    presetNote.textContent = isLocal
      ? "当前为本机接口地址，API Key 可留空"
      : "点击填入地址与推荐模型，可自由修改";
  }
  selectAsrProvider(s.asr_provider || "aliyun_dashscope", { resetTest: true });

  $("setLlmKey").value = "";
  const llmStatusEl = $("llmKeyStatus");
  if (llmStatusEl) {
    llmStatusEl.textContent = s.has_llm_key ? `已配置 (${s.llm_api_key_masked})` : "未配置";
    llmStatusEl.classList.toggle("is-empty", !s.has_llm_key);
  }
  $("setLlmModel").value = s.llm_model || "Qwen/Qwen3.5-27B";
  $("setLlmBase").value = s.llm_base_url || "https://api.siliconflow.cn/v1";
  $("setMinutesTemplate").value = s.minutes_template || "standard";
  $("setCustomMinutesPrompt").value = s.custom_minutes_prompt || "";
  syncCustomPromptVisibility();
  $("setLlmThinking").checked = Boolean(s.llm_enable_thinking);
  $("setLlmTemperature").value = s.llm_temperature !== undefined && s.llm_temperature !== null ? String(s.llm_temperature) : "0.3";
  $("setLlmMaxTokens").value = s.llm_max_tokens !== undefined && s.llm_max_tokens !== null ? String(s.llm_max_tokens) : "4096";

  $("setCaptureMic").checked = s.capture_mic !== false;
  $("setCaptureSystemAudio").checked = s.capture_system_audio !== false;
  populateMicDeviceOptions(s.mic_device_uid || "");
  renderMicTestControls();

  $("setTencentVideoSourceMode").value =
    s.tencent_video_source_mode === "meeting_window" ? "meeting_window" : "auto";
  $("setAutoRecordTencent").checked = s.auto_record_tencent === true;
  $("setAutoStopOnLeave").checked = s.auto_stop_on_leave !== false;
  $("setAutoRecordDelay").value = String(s.auto_record_delay_sec ?? 3);
  $("setAutoStopDelay").value = String(s.auto_stop_delay_sec ?? 15);
  $("setRejoinGraceEnabled").checked = s.rejoin_grace_enabled !== false;
  $("setRejoinGraceSeconds").value = String(s.rejoin_grace_seconds ?? 180);
  $("setRejoinAutoMergeWindow").value = String(s.rejoin_auto_merge_window_minutes ?? 15);
  $("setCompressionPreset").value = s.compression_preset || "av1_ultra";
  $("setFps").value = String(s.capture_fps || 5);
  $("setMaxRes").value = `${s.capture_max_width || 1920}x${s.capture_max_height || 1080}`;
  $("setDeleteRaw").checked = s.delete_raw_after_compress !== false;

  $("setThemePref").value = s.theme || store.ui.theme || "system";
  $("setExportDir").value = s.export_dir || "";
  $("setAutoExport").checked = Boolean(s.auto_export_markdown);
}

async function saveSettings() {
  const [maxW, maxH] = $("setMaxRes").value.split("x").map(Number);
  const hintRaw = $("setSpeakerHint").value.trim();
  const hotwords = $("setAsrHotwords")
    .value.split(/[,，\n]+/)
    .map((w) => w.trim())
    .filter(Boolean);

  const tempVal = Number($("setLlmTemperature").value);
  const maxTokVal = Math.round(Number($("setLlmMaxTokens").value));
  const micUidRaw = ($("setMicDeviceUid")?.value || "").trim();
  const openaiBaseRaw = ($("setOpenaiAsrBase")?.value || "").trim();
  const openaiKeyRaw = ($("setOpenaiAsrKey")?.value || "").trim();
  const openaiModelRaw = ($("setOpenaiAsrModel")?.value || "").trim();
  const openaiPromptRaw = ($("setOpenaiAsrPrompt")?.value || "").trim();

  const payload = {
    asr_provider: activeAsrProvider,
    openai_asr_base_url: openaiBaseRaw || "https://api.openai.com/v1",
    openai_asr_api_key: openaiKeyRaw,
    clear_openai_asr_api_key: Boolean(openaiAsrKeyClearRequested && !openaiKeyRaw),
    openai_asr_model: openaiModelRaw || "whisper-1",
    openai_asr_prompt: openaiPromptRaw,

    aliyun_api_key: $("setAliyunKey").value.trim(),
    aliyun_asr_model: $("setAliyunModel").value.trim() || "paraformer-v2",
    aliyun_base_url: $("setAliyunBase").value.trim(),
    asr_track_mode: $("setAsrTrackMode").value,
    asr_language_hints: getLangPills("setAsrLangHints"),
    my_display_name: $("setMyName").value.trim() || "我",
    asr_speaker_count_hint: hintRaw ? Number(hintRaw) : null,
    asr_hotwords: hotwords,

    llm_api_key: $("setLlmKey").value.trim(),
    llm_model: $("setLlmModel").value.trim(),
    llm_base_url: $("setLlmBase").value.trim(),
    minutes_template: $("setMinutesTemplate").value,
    custom_minutes_prompt: $("setCustomMinutesPrompt").value,
    llm_enable_thinking: $("setLlmThinking").checked,
    llm_temperature: Number.isFinite(tempVal) ? Math.max(0, Math.min(2, tempVal)) : 0.3,
    llm_max_tokens: Number.isFinite(maxTokVal) && maxTokVal >= 256 ? Math.min(32768, maxTokVal) : 4096,

    capture_mic: $("setCaptureMic").checked,
    capture_system_audio: $("setCaptureSystemAudio").checked,
    mic_device_uid: micUidRaw || null,
    tencent_video_source_mode:
      $("setTencentVideoSourceMode").value === "meeting_window" ? "meeting_window" : "auto",
    auto_record_tencent: $("setAutoRecordTencent").checked,
    auto_stop_on_leave: $("setAutoStopOnLeave").checked,
    auto_record_delay_sec: Math.max(1, Number($("setAutoRecordDelay").value) || 3),
    auto_stop_delay_sec: Math.max(5, Number($("setAutoStopDelay").value) || 15),
    rejoin_grace_enabled: $("setRejoinGraceEnabled").checked,
    rejoin_grace_seconds: Math.max(30, Math.min(900, Math.round(Number($("setRejoinGraceSeconds").value) || 180))),
    rejoin_auto_merge_window_minutes: Math.max(
      1,
      Math.min(60, Math.round(Number($("setRejoinAutoMergeWindow").value) || 15))
    ),
    compression_preset: $("setCompressionPreset").value,
    capture_fps: Number($("setFps").value),
    capture_max_width: maxW || 1920,
    capture_max_height: maxH || 1080,
    delete_raw_after_compress: $("setDeleteRaw").checked,

    theme: $("setThemePref").value,
    export_dir: $("setExportDir").value.trim(),
    auto_export_markdown: $("setAutoExport").checked,
  };

  try {
    const saved = await api("/api/settings", {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    store.settings = saved;
    openaiAsrKeyClearRequested = false;
    renderHotwordsStatus(saved);
    if (store.ui.systemHealth) {
      store.ui.systemHealth = {
        ...store.ui.systemHealth,
        asr_provider: saved.asr_provider,
        asr_model: saved.asr_provider === "openai_compatible" ? saved.openai_asr_model : saved.aliyun_asr_model,
      };
      renderHealthDiagnostics(store.ui.systemHealth);
    }
    applyTheme(saved.theme || payload.theme, { persist: true, syncBackend: false });
    $("settingsDialog").close();
    if (saved.asr_provider !== "openai_compatible" && saved.asr_hotwords_status === "error" && saved.asr_hotwords_error) {
      toast(`设置已保存，但热词同步失败：${saved.asr_hotwords_error}`, "warn", { duration: 5500 });
    } else {
      toast("设置已保存", "success");
    }
  } catch (e) {
    toast(e.message, "error");
  }
}

// Unified ASR connection test (supports unsaved form values for both Aliyun DashScope and OpenAI-compatible)
async function testAsr() {
  if (asrTestPending) return;
  asrTestPending = true;

  const btn = $("testAsrBtn");
  const ico = $("testAsrBtnIcon");
  const lbl = $("testAsrBtnLabel");
  const provider = activeAsrProvider;

  if (btn) btn.disabled = true;
  if (ico) ico.innerHTML = icon("spinner", "ico-xs ico-spin");
  if (lbl) lbl.textContent = "测试中...";

  renderAsrTestResult(
    "loading",
    provider === "openai_compatible"
      ? "正在测试 OpenAI 兼容 ASR 接口连通性与模型..."
      : "正在测试阿里云百炼 DashScope 连通性..."
  );

  const body = { asr_provider: provider };
  if (provider === "openai_compatible") {
    const base = ($("setOpenaiAsrBase")?.value || "").trim();
    const key = ($("setOpenaiAsrKey")?.value || "").trim();
    const model = ($("setOpenaiAsrModel")?.value || "").trim();
    const prompt = ($("setOpenaiAsrPrompt")?.value || "").trim();
    if (base) body.openai_asr_base_url = base;
    if (key) body.openai_asr_api_key = key;
    if (model) body.openai_asr_model = model;
    if (prompt) body.openai_asr_prompt = prompt;
  } else {
    const k = ($("setAliyunKey")?.value || "").trim();
    const b = ($("setAliyunBase")?.value || "").trim();
    const m = ($("setAliyunModel")?.value || "").trim();
    if (k) body.aliyun_api_key = k;
    if (b) body.aliyun_base_url = b;
    if (m) body.aliyun_asr_model = m;
  }

  const startedAt = performance.now();
  try {
    const r = await api("/api/settings/test-asr", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    const latencyMs = Number.isFinite(Number(r?.latency_ms))
      ? Number(r.latency_ms)
      : Math.round(performance.now() - startedAt);
    if (r?.ok) {
      renderAsrTestResult("ok", r.message || "ASR 连接测试通过", latencyMs);
    } else {
      renderAsrTestResult("error", r?.message || "ASR 连接测试失败", latencyMs);
    }
  } catch (e) {
    const elapsedMs = Math.round(performance.now() - startedAt);
    renderAsrTestResult("error", e?.message || "ASR 连接测试请求失败", elapsedMs);
  } finally {
    asrTestPending = false;
    if (btn) btn.disabled = false;
    if (ico) ico.innerHTML = icon("zap", "ico-xs");
    if (lbl) lbl.textContent = "测试 ASR 连接";
  }
}

async function testLlm() {
  if (llmTestPending) return;
  llmTestPending = true;

  const btn = $("testLlmBtn");
  const ico = $("testLlmBtnIcon");
  const lbl = $("testLlmBtnLabel");
  if (btn) btn.disabled = true;
  if (ico) ico.innerHTML = icon("spinner", "ico-xs ico-spin");
  if (lbl) lbl.textContent = "测试中...";

  renderLlmTestResult("loading", "正在测试大模型接口连通性与鉴权...");

  const body = {};
  const k = $("setLlmKey").value.trim();
  const b = $("setLlmBase").value.trim();
  const m = $("setLlmModel").value.trim();
  if (k) body.api_key = k;
  if (b) body.base_url = b;
  if (m) body.model = m;

  const startedAt = performance.now();
  try {
    const r = await api("/api/settings/test-llm", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    const latencyMs = Number.isFinite(Number(r?.latency_ms))
      ? Number(r.latency_ms)
      : Math.round(performance.now() - startedAt);
    if (r?.ok) {
      renderLlmTestResult("ok", `连通正常：${r.message || "模型已就绪"}`, latencyMs);
    } else {
      renderLlmTestResult("error", r?.message || "大模型连接测试失败", latencyMs);
    }
  } catch (e) {
    const elapsedMs = Math.round(performance.now() - startedAt);
    renderLlmTestResult("error", e?.message || "大模型连接测试请求失败", elapsedMs);
  } finally {
    llmTestPending = false;
    if (btn) btn.disabled = false;
    if (ico) ico.innerHTML = icon("zap", "ico-xs");
    if (lbl) lbl.textContent = "测试大模型连接";
  }
}

function openPermDialog() {
  closeAllPopovers();
  applyPlatformAdaptations();
  const isWin = isWindowsPlatform();
  const perms = store.env?.permissions || {};
  const micStatusMap = isWin
    ? {
        authorized: "已就绪",
        denied: "已拒绝",
        restricted: "受系统限制",
        notDetermined: "待检测",
        unknown: "待检测",
      }
    : {
        authorized: "已授权",
        denied: "已拒绝",
        restricted: "受系统限制",
        notDetermined: "未授权",
      };
  const micAuthorized = perms.microphone === "authorized";
  const micLabel = micStatusMap[perms.microphone] || (isWin ? "待检测" : "未授权");
  if (isWin) {
    $("permDetailList").innerHTML = `
      <div class="perm-item">
        <span>窗口与屏幕捕获（Windows 原生捕获，无需系统授权弹窗）</span>
        <span class="stage-badge stage-completed">免授权就绪</span>
      </div>
      <div class="perm-item">
        <span>麦克风音频输入（WASAPI 独立捕获你的发言音轨）</span>
        <span class="stage-badge ${micAuthorized ? "stage-completed" : "stage-failed"}">${escapeHtml(micLabel)}</span>
      </div>
    `;
  } else {
    $("permDetailList").innerHTML = `
      <div class="perm-item">
        <span>录屏与系统录音（捕获腾讯会议画面和声音）</span>
        <span class="stage-badge ${perms.screenRecording ? "stage-completed" : "stage-failed"}">${perms.screenRecording ? "已授权" : "未授权"}</span>
      </div>
      <div class="perm-item">
        <span>麦克风（独立捕获你的发言音轨）</span>
        <span class="stage-badge ${micAuthorized ? "stage-completed" : "stage-failed"}">${escapeHtml(micLabel)}</span>
      </div>
    `;
  }
  const dlg = $("permDialog");
  if (!dlg.open) dlg.showModal();
}

// ============================================================================
// SSE Event Handling (Zero Polling!)
// ============================================================================

function upsertMeetingInList(meta) {
  if (!meta || !meta.id) return;
  const idx = store.meetings.findIndex((m) => m.id === meta.id);
  if (idx >= 0) {
    store.meetings[idx] = { ...store.meetings[idx], ...meta };
  } else {
    store.meetings.unshift(meta);
    store.meetings.sort((a, b) => String(b.created_at || "").localeCompare(String(a.created_at || "")));
  }
  renderMeetingList();
}

function handleSSEEvent(event, data) {
  switch (event) {
    case "env.changed":
      if (data) {
        setSlice("env", data);
        renderEnvironment();
      }
      break;

    case "recording.state":
      if (data) {
        const wasRec = store.live.isRecording;
        const prevKind = store.live.activeVideoKind || "meeting_window";
        setSlice("live", data);
        renderLiveRecording();
        if (wasRec && data.isRecording && data.videoSourceMode === "auto") {
          const nextKind = data.activeVideoKind || "meeting_window";
          if (nextKind !== prevKind) {
            if (nextKind === "self_share_window") {
              toast(`已自动切录${data.targetTitle || "共享窗口"}（音频仅录腾讯会议）`, "info");
            } else if (nextKind === "self_share_display") {
              toast("检测到自共享屏幕，已自动切录当前屏幕（音频仅录腾讯会议）", "info");
            } else if (
              (prevKind === "self_share_window" || prevKind === "self_share_display") &&
              nextKind === "meeting_window"
            ) {
              toast("共享已结束，已自动切回腾讯会议室窗口", "success");
            }
          }
        }
        if (!wasRec && data.isRecording && data.meetingId) {
          refreshMeetingsList().then(() => {
            if (!store.selectedId || data.autoStarted) {
              selectMeeting(data.meetingId);
            }
          });
        }
      }
      break;

    case "recording.meter":
      if (data) {
        store.live = { ...store.live, ...data };
        if (typeof data.tencentMeetingInCall === "boolean" && store.env.tencentMeetingInCall !== data.tencentMeetingInCall) {
          store.env = { ...store.env, tencentMeetingInCall: data.tencentMeetingInCall };
          renderEnvironment();
        }
        renderLiveRecording();
      }
      break;

    case "mic.test":
      if (data) {
        const active = Boolean(data.active);
        if (!active) {
          resetMicTestLocalState();
        } else {
          const prevActive = store.micTest.active;
          const level = Math.max(0, Math.min(1, Number(data.level) || 0));
          const peak = Math.max(0, Math.min(1, Number(data.peak) || 0));
          store.micTest = {
            active: true,
            level,
            peak,
            deviceName: data.deviceName || store.micTest.deviceName || "",
            endsAt: prevActive && store.micTest.endsAt ? store.micTest.endsAt : Date.now() + 15000,
          };
          micTestWaveState.targetLevel = level;
          micTestWaveState.peak = peak;
          renderMicTestControls();
          if (!prevActive) {
            startMicTestWaveLoop();
            scheduleMicTestCountdownTick();
          }
        }
      }
      break;

    case "meeting.upsert":
      if (data?.id) {
        upsertMeetingInList(data);
        if (store.selectedId === data.id && store.detail.meeting) {
          const prevMeta = store.detail.meeting;
          const prevVideoReady = Boolean(prevMeta.has_video || prevMeta.video_ready);
          const prevVersion = buildMediaVersion(prevMeta);
          const mergedMeta = { ...prevMeta, ...data };
          const nextVideoReady = Boolean(mergedMeta.has_video || mergedMeta.video_ready);
          const nextVersion = buildMediaVersion(mergedMeta);
          patchDetail({ meeting: mergedMeta }, ["detail-meta"]);
          renderDetailHeader();
          renderPipelineBanner();
          renderSummaryStaleBanner();
          if (!prevVideoReady && nextVideoReady) {
            loadMediaSource({ preserveTime: false });
          } else if (
            nextVideoReady &&
            nextVersion !== prevVersion &&
            nextVersion !== currentMediaVersion &&
            (mergedMeta.archive_status === "done" ||
              (mergedMeta.compression?.final_bytes || 0) !== (prevMeta.compression?.final_bytes || 0))
          ) {
            loadMediaSource({ preserveTime: true });
          }
          // If transcript just became ready, fetch segments once without touching title input
          if (data.has_transcript && !(store.detail.segments || []).length) {
            refreshSelectedMeetingSilent();
          }
        }
      }
      break;

    case "meeting.deleted":
      if (data?.id) {
        store.meetings = store.meetings.filter((m) => m.id !== data.id);
        store.ui.mergeSelectedIds.delete(data.id);
        rejoinObservedInitialSec.delete(data.id);
        renderMeetingList({ forceRebuild: true });
        refreshStorageSummaryBadge();
        if (store.selectedId === data.id) {
          goHome({ updateHash: true, replaceHash: true });
        }
      }
      break;

    case "meeting.progress":
      if (data?.id) {
        const idx = store.meetings.findIndex((m) => m.id === data.id);
        if (idx >= 0) {
          const prevListMeta = store.meetings[idx];
          store.meetings[idx] = {
            ...prevListMeta,
            stage: data.stage ?? prevListMeta.stage,
            progress: data.progress ?? prevListMeta.progress,
            stage_message: data.stage_message ?? prevListMeta.stage_message,
            video_ready: data.video_ready ?? prevListMeta.video_ready,
            archive_status: data.archive_status ?? prevListMeta.archive_status,
            part_count: data.part_count ?? prevListMeta.part_count,
            rejoin_deadline:
              data.rejoin_deadline !== undefined ? data.rejoin_deadline : prevListMeta.rejoin_deadline,
            error: data.error !== undefined ? data.error : prevListMeta.error,
          };
          if (store.meetings[idx].stage === "recording" && store.ui.mergeSelectedIds.has(data.id)) {
            store.ui.mergeSelectedIds.delete(data.id);
            updateMergeSelectionUI();
          }
          patchSidebarItem(store.meetings[idx]);
          if (
            prevListMeta.stage !== store.meetings[idx].stage ||
            prevListMeta.rejoin_deadline !== store.meetings[idx].rejoin_deadline ||
            prevListMeta.part_count !== store.meetings[idx].part_count
          ) {
            renderRecordRejoinMenu();
          }
        }

        if (store.selectedId === data.id && store.detail.meeting) {
          const prev = store.detail.meeting;
          const prevVideoReady = Boolean(prev.has_video || prev.video_ready);
          const prevVersion = buildMediaVersion(prev);
          const nextMeta = {
            ...prev,
            stage: data.stage ?? prev.stage,
            progress: data.progress ?? prev.progress,
            stage_message: data.stage_message ?? prev.stage_message,
            video_ready: data.video_ready ?? prev.video_ready,
            archive_status: data.archive_status ?? prev.archive_status,
            part_count: data.part_count ?? prev.part_count,
            rejoin_deadline: data.rejoin_deadline !== undefined ? data.rejoin_deadline : prev.rejoin_deadline,
            compression: data.compression ?? prev.compression,
            error: data.error !== undefined ? data.error : prev.error,
          };
          const nextVersion = buildMediaVersion(nextMeta);
          store.detail.meeting = nextMeta;

          // Keyed DOM update ONLY: never destroys inputs, scroll position, or selections!
          renderPipelineBanner();
          if (prev.archive_status !== nextMeta.archive_status || prev.part_count !== nextMeta.part_count) {
            renderDetailHeader();
          }
          if (!prevVideoReady && nextMeta.video_ready) {
            loadMediaSource({ preserveTime: false });
          } else if (nextMeta.video_ready && nextMeta.archive_status === "done" && prev.archive_status !== "done") {
            if (data.compression && nextVersion !== prevVersion && nextVersion !== currentMediaVersion) {
              loadMediaSource({ preserveTime: true });
            } else {
              // Give paired meeting.upsert a brief beat; if version still hasn't refreshed, fetch latest metadata once
              const expectedId = data.id;
              const snapVersion = currentMediaVersion;
              setTimeout(() => {
                if (store.selectedId === expectedId && currentMediaVersion === snapVersion) {
                  refreshSelectedMeetingSilent();
                }
              }, 160);
            }
          }
          if (data.stage === "summarizing" && !(store.detail.segments || []).length) {
            refreshSelectedMeetingSilent();
          }
          if (data.stage === "completed" && prev.stage !== "completed") {
            refreshSelectedMeetingSilent();
          }
        }
      }
      break;

    case "summary.delta":
      if (data?.id && store.selectedId === data.id) {
        if (!store.detail.summaryStreaming) {
          store.detail.summaryStreaming = true;
          store.detail.streamBuffer = "";
        }
        store.detail.streamBuffer += String(data.chunk || "");
        if (!streamRenderRaf) {
          streamRenderRaf = requestAnimationFrame(() => {
            streamRenderRaf = 0;
            renderSummaryPane();
          });
        }
      }
      break;

    case "summary.done":
      if (data?.id) {
        if (data.meeting) upsertMeetingInList(data.meeting);
        if (store.selectedId === data.id) {
          patchDetail(
            {
              meeting: data.meeting || store.detail.meeting,
              summary_md: data.summary_md ?? store.detail.summary_md,
              action_items: data.action_items ?? store.detail.action_items,
              speaker_hints: data.speaker_hints ?? store.detail.speaker_hints,
              summaryStreaming: false,
              streamBuffer: "",
            },
            ["summary"]
          );
          renderDetailHeader();
          renderPipelineBanner();
          renderSpeakerStrip();
          renderActionItems();
          renderSummaryPane();
          toast("会议纪要已生成", "success");
        }
      }
      break;

    case "bookmark.changed":
      if (data?.id && store.selectedId === data.id && Array.isArray(data.bookmarks)) {
        patchDetail({ bookmarks: data.bookmarks }, ["bookmarks"]);
        renderBookmarksStrip();
        renderTimeline();
      }
      break;

    case "action.changed":
      if (data?.id && store.selectedId === data.id && Array.isArray(data.action_items)) {
        patchDetail({ action_items: data.action_items }, ["actions"]);
        renderActionItems();
      }
      break;

    case "settings.updated":
      if (data) {
        store.settings = data;
        if ($("settingsDialog")?.open) {
          renderHotwordsStatus(data);
          syncOpenaiAsrKeyUi();
          if (store.ui.systemHealth) {
            store.ui.systemHealth = {
              ...store.ui.systemHealth,
              asr_provider: data.asr_provider,
              asr_model: data.asr_provider === "openai_compatible" ? data.openai_asr_model : data.aliyun_asr_model,
            };
            renderHealthDiagnostics(store.ui.systemHealth);
          }
        }
        if (data.theme && data.theme !== store.ui.theme) {
          applyTheme(data.theme, { persist: true, syncBackend: false });
        }
      }
      break;

    case "theme.changed":
      if (data?.theme) {
        applyTheme(data.theme, { persist: false, syncBackend: false });
      }
      break;

    case "sse.reconnected":
      // One-shot resync after network/server restart
      syncInitialState({ autoSelect: false });
      break;
  }
}

async function refreshSelectedMeetingSilent() {
  const id = store.selectedId;
  if (!id) return;
  try {
    const res = await api(`/api/meetings/${encodeURIComponent(id)}`);
    if (store.selectedId !== id) return;
    const prevMeta = store.detail.meeting;
    const prevHadMedia = Boolean(prevMeta?.has_video || prevMeta?.video_ready || prevMeta?.has_audio);
    const prevVersion = buildMediaVersion(prevMeta);
    const nextHasMedia = Boolean(res.meeting?.has_video || res.meeting?.video_ready || res.meeting?.has_audio);
    const nextVersion = buildMediaVersion(res.meeting);

    patchDetail(
      {
        meeting: res.meeting,
        segments: res.segments || [],
        summary_md: res.summary_md || store.detail.summary_md,
        action_items: res.action_items || [],
        bookmarks: res.bookmarks || [],
        speaker_hints: res.speaker_hints || [],
        summaryStreaming: res.meeting?.stage === "summarizing" ? store.detail.summaryStreaming : false,
      },
      ["detail"]
    );
    renderDetailHeader();
    renderPipelineBanner();
    renderTimeline();
    renderBookmarksStrip();
    renderSpeakerStrip();
    renderActionItems();
    if (!store.detail.summaryStreaming) renderSummaryPane();
    renderTranscriptFilterBar();
    renderTranscriptList({ resetScroll: false });
    if (!prevHadMedia && nextHasMedia) {
      loadMediaSource({ preserveTime: false });
    } else if (nextHasMedia && prevVersion && nextVersion !== prevVersion && nextVersion !== currentMediaVersion) {
      loadMediaSource({ preserveTime: true });
    }
  } catch {
    // ignore transient error
  }
}

async function refreshMeetingsList() {
  try {
    const res = await api("/api/meetings");
    store.meetings = res.meetings || [];
    renderMeetingList();
  } catch {
    // ignore
  }
}

// ============================================================================
// Floating Popover Positioning & Global Event Delegation (Zero inline onclick!)
// ============================================================================

function positionFloatingEl(el, anchorEl, { preferAbove = false, align = "start" } = {}) {
  if (!el || !anchorEl) return;
  const aRect = anchorEl.getBoundingClientRect();
  const eRect = el.getBoundingClientRect();
  const vw = window.innerWidth;
  const vh = window.innerHeight;
  const pad = 10;

  let left = align === "end" ? aRect.right - eRect.width : aRect.left;
  if (left + eRect.width > vw - pad) {
    left = Math.max(pad, vw - eRect.width - pad);
  }
  if (left < pad) left = pad;

  let top;
  if (preferAbove && aRect.top - eRect.height - 8 > pad) {
    top = aRect.top - eRect.height - 8;
  } else if (aRect.bottom + eRect.height + 8 <= vh - pad) {
    top = aRect.bottom + 8;
  } else {
    top = Math.max(pad, aRect.top - eRect.height - 8);
  }

  el.style.left = `${Math.round(left)}px`;
  el.style.top = `${Math.round(top)}px`;
}

function togglePopoverMenu(menuId, anchorEl, opts = {}) {
  const menu = $(menuId);
  const wasHidden = menu.classList.contains("hidden");
  closeAllPopovers();
  if (wasHidden) {
    if (menuId === "recordModeMenu") {
      renderRecordModeMenu();
      renderRecordRejoinMenu();
    } else if (menuId === "exportMenu" || menuId === "moreActionsMenu") {
      renderDetailHeader();
    }
    menu.classList.remove("hidden");
    positionFloatingEl(menu, anchorEl, opts);
  }
}

function closeAllPopovers() {
  $("recordModeMenu")?.classList.add("hidden");
  $("exportMenu")?.classList.add("hidden");
  $("moreActionsMenu")?.classList.add("hidden");
  hideEvidencePreview();
  closeSpeakerPopover();
}

function bindGlobalDelegation() {
  // Unified click delegation via data-action
  document.addEventListener("click", (e) => {
    // Close floating menus when clicking outside them
    const insidePopover = e.target.closest(
      ".popover-menu, .speaker-popover, #recordModeBtn, #exportMenuBtn, #moreActionsBtn, .spk-pill"
    );
    if (!insidePopover) {
      $("recordModeMenu")?.classList.add("hidden");
      $("exportMenu")?.classList.add("hidden");
      $("moreActionsMenu")?.classList.add("hidden");
      if (store.ui.activeSpeakerPopover) closeSpeakerPopover();
    }

    // Backdrop click closes native <dialog>
    if (e.target.tagName === "DIALOG") {
      const rect = e.target.getBoundingClientRect();
      const inside =
        e.clientX >= rect.left &&
        e.clientX <= rect.right &&
        e.clientY >= rect.top &&
        e.clientY <= rect.bottom;
      if (!inside) e.target.close();
      return;
    }

    const actEl = e.target.closest("[data-action]");
    if (!actEl) return;
    const action = actEl.dataset.action;

    switch (action) {
      case "go-home":
        goHome({ updateHash: true });
        break;
      case "toggle-sidebar":
        applySidebarState(!store.ui.sidebarCollapsed);
        break;
      case "open-cmd":
        openCmdPalette();
        break;
      case "env-click":
        if (actEl.classList.contains("is-warn")) openPermDialog();
        break;
      case "toggle-record":
        toggleRecording();
        break;
      case "toggle-record-menu":
        e.stopPropagation();
        togglePopoverMenu("recordModeMenu", $("recordSplit") || actEl, { align: "end" });
        break;
      case "select-capture-mode": {
        const nextMode = actEl.dataset.mode || "tencent_app";
        store.ui.captureMode = nextMode;
        if (nextMode === "display") {
          store.ui.captureDisplayId = actEl.dataset.displayId ? Number(actEl.dataset.displayId) : null;
          store.ui.captureWindowId = null;
          store.ui.captureTargetLabel = actEl.dataset.targetLabel || "";
        } else if (nextMode === "window") {
          store.ui.captureWindowId = actEl.dataset.windowId ? Number(actEl.dataset.windowId) : null;
          store.ui.captureDisplayId = null;
          store.ui.captureTargetLabel = actEl.dataset.targetLabel || "";
        } else {
          store.ui.captureDisplayId = null;
          store.ui.captureWindowId = null;
          store.ui.captureTargetLabel = "";
        }
        renderLiveRecording();
        closeAllPopovers();
        break;
      }
      case "toggle-pause-record":
        togglePauseRecording();
        break;
      case "start-record-force-new":
        closeAllPopovers();
        toggleRecording({ forceNew: true });
        break;
      case "set-video-source":
        switchLiveVideoSource(actEl.dataset.source || "auto");
        break;
      case "finalize-now":
        finalizeCurrentMeetingNow();
        break;
      case "set-meeting-filter":
        store.ui.meetingFilter = actEl.dataset.filter || "all";
        renderMeetingList({ forceRebuild: true });
        break;
      case "open-settings-storage":
        openSettings("storage");
        break;
      case "toggle-merge-mode":
        setMergeMode(!store.ui.mergeMode);
        break;
      case "cancel-merge-mode":
        setMergeMode(false);
        break;
      case "open-merge-dialog":
        openMergeDialog();
        break;
      case "submit-merge":
        submitMergeMeetings();
        break;
      case "trigger-import":
        $("importFileInput").click();
        break;
      case "remove-import-file":
        removePendingImportFile(Number(actEl.dataset.fileIdx));
        break;
      case "submit-import":
        submitBatchImport();
        break;
      case "cycle-theme":
        cycleTheme();
        break;
      case "open-settings":
        openSettings("asr");
        break;
      case "open-perm-modal":
        openPermDialog();
        break;
      case "select-meeting":
        if (store.ui.mergeMode) {
          toggleMergeSelection(actEl.dataset.meetingId);
        } else {
          selectMeeting(actEl.dataset.meetingId);
        }
        break;
      case "toggle-pin-meeting":
        togglePinMeeting();
        break;
      case "toggle-archive-meeting":
        toggleArchiveMeeting();
        break;
      case "open-tag-input":
        openInlineTagInput();
        break;
      case "remove-tag":
        e.stopPropagation();
        removeMeetingTag(actEl.dataset.tag);
        break;
      case "toggle-export-menu":
        e.stopPropagation();
        togglePopoverMenu("exportMenu", actEl, { align: "end" });
        break;
      case "clean-copy":
        cleanCopy(actEl.dataset.format || "plain");
        break;
      case "print-meeting":
        printCurrentMeeting();
        break;
      case "export-folder":
        closeAllPopovers();
        exportToFolder();
        break;
      case "reveal-finder":
        revealInFinder();
        break;
      case "toggle-more-menu":
        e.stopPropagation();
        togglePopoverMenu("moreActionsMenu", actEl, { align: "end" });
        break;
      case "request-slim-meeting":
        requestSlimMeeting(actEl.dataset.meetingId || null);
        break;
      case "download-artifact":
        closeAllPopovers();
        downloadArtifact(actEl.dataset.kind);
        break;
      case "reprocess":
        closeAllPopovers();
        reprocessCurrent(actEl.dataset.stage || "transcribing");
        break;
      case "request-delete-meeting":
        requestDeleteCurrentMeeting();
        break;
      case "play-pause":
        togglePlayPause();
        break;
      case "seek-delta": {
        const media = getActiveMediaEl();
        if (media) seekToSeconds((media.currentTime || 0) + Number(actEl.dataset.delta || 0), { play: !media.paused });
        break;
      }
      case "set-rate":
        setPlaybackRate(Number(actEl.dataset.rate));
        break;
      case "toggle-fullscreen": {
        const vid = $("videoPlayer");
        if (document.fullscreenElement) document.exitFullscreen().catch(() => {});
        else if (!vid.classList.contains("hidden")) vid.requestFullscreen?.().catch(() => {});
        break;
      }
      case "scroll-to-cinema":
        miniDismissed = false;
        setMiniPipActive(false);
        $("mediaAnchor").style.minHeight = "";
        $("mainPanel").scrollTo({ top: 0, behavior: "smooth" });
        break;
      case "dismiss-mini":
        miniDismissed = true;
        setMiniPipActive(false);
        $("mediaAnchor").style.minHeight = "";
        break;
      case "toggle-bookmark-composer":
        if ($("bookmarkComposer").classList.contains("hidden")) openBookmarkComposer();
        else closeBookmarkComposer();
        break;
      case "close-bookmark-composer":
        closeBookmarkComposer();
        break;
      case "save-bookmark":
        saveBookmark();
        break;
      case "delete-bookmark":
        e.stopPropagation();
        deleteBookmark(actEl.dataset.bmId);
        break;
      case "seek-bookmark":
        seekToSeconds(Number(actEl.dataset.sec), { play: true });
        break;
      case "open-speaker-popover":
        e.stopPropagation();
        openSpeakerPopover(actEl.dataset.speakerId, actEl);
        break;
      case "accept-speaker-hint":
        renameSpeaker(actEl.dataset.speakerId, actEl.dataset.suggested);
        break;
      case "toggle-audition":
        if (store.ui.auditionPlaying) stopAudition();
        else playAuditionClip(actEl.dataset.speakerId, store.ui.auditionClipIndex || 0);
        break;
      case "next-audition-clip": {
        const sid = actEl.dataset.speakerId;
        const clips = getSpeakerClipsInfo(sid);
        const total = auditionClipCounts.get(sid) || Math.max(1, clips.length) || 3;
        const nextIdx = ((store.ui.auditionClipIndex || 0) + 1) % total;
        playAuditionClip(sid, nextIdx);
        break;
      }
      case "commit-speaker-rename":
        renameSpeaker(actEl.dataset.speakerId, $("spkPopNameInput")?.value || "");
        break;
      case "toggle-speaker-filter": {
        const sid = actEl.dataset.speakerId;
        store.ui.speakerFilter = store.ui.speakerFilter === sid ? "all" : sid;
        closeSpeakerPopover();
        renderSpeakerStrip();
        timeline?.setFilter(store.ui.speakerFilter);
        renderTranscriptFilterBar();
        renderTranscriptList({ resetScroll: true });
        break;
      }
      case "set-speaker-filter":
        store.ui.speakerFilter = actEl.dataset.speakerId || "all";
        renderSpeakerStrip();
        timeline?.setFilter(store.ui.speakerFilter);
        renderTranscriptFilterBar();
        renderTranscriptList({ resetScroll: true });
        break;
      case "set-layout":
        applyLayoutMode(actEl.dataset.layout);
        break;
      case "regenerate-summary":
        regenerateSummary();
        break;
      case "copy-text":
        copyText(actEl.dataset.kind);
        break;
      case "copy-code": {
        const code = actEl.closest(".md-code-block")?.querySelector("pre code")?.textContent || "";
        navigator.clipboard.writeText(code).then(() => toast("已复制代码片段", "success")).catch(() => {});
        break;
      }
      case "toggle-action-item":
        toggleActionItem(actEl.dataset.actionId);
        break;
      case "open-add-action":
        openAddAction();
        break;
      case "cancel-add-action":
        cancelAddAction();
        break;
      case "submit-add-action":
        submitAddAction();
        break;
      case "edit-action-item":
        openEditAction(actEl.dataset.actionId);
        break;
      case "cancel-edit-action":
        cancelEditAction();
        break;
      case "save-edit-action":
        saveEditAction(actEl.dataset.actionId);
        break;
      case "delete-action-item":
        e.stopPropagation();
        deleteActionItem(actEl.dataset.actionId);
        break;
      case "seek-evidence":
        hideEvidencePreview();
        jumpToEvidence({
          sec: actEl.dataset.sec !== undefined ? Number(actEl.dataset.sec) : null,
          segId: actEl.dataset.segId || null,
          play: true,
        });
        break;
      case "seek-segment":
        seekToSeconds(Number(actEl.dataset.sec), { play: true });
        break;
      case "edit-segment":
        startInlineEditSegment(actEl.dataset.segId);
        break;
      case "cancel-seg-edit":
        cancelInlineEditSegment();
        break;
      case "save-seg-edit":
        saveInlineEditSegment(actEl.dataset.segId);
        break;
      case "resume-follow":
        store.player.autoFollow = true;
        $("resumeFollowBtn").classList.add("hidden");
        vlist?.setAutoFollow(true);
        break;
      case "run-cmd-item":
        executeCmdIndex(Number(actEl.dataset.cmdIdx));
        break;
      case "switch-settings-tab":
        switchSettingsTab(actEl.dataset.tab);
        break;
      case "select-asr-provider":
        selectAsrProvider(actEl.dataset.provider);
        break;
      case "apply-openai-asr-preset":
        applyOpenaiAsrPreset(actEl.dataset.preset);
        break;
      case "toggle-clear-openai-asr-key":
        toggleClearOpenaiAsrKey();
        break;
      case "open-settings-from-import":
        $("importDialog")?.close();
        openSettings("asr");
        break;
      case "toggle-lang-hint":
        toggleLangPill(actEl);
        break;
      case "toggle-mic-test":
        toggleMicTest();
        break;
      case "refresh-diagnostics":
        loadDiagnosticsAll();
        break;
      case "refresh-logs":
        refreshDiagnosticsLogs();
        break;
      case "download-logs":
        downloadSystemLogs();
        break;
      case "test-asr":
      case "test-aliyun":
        testAsr();
        break;
      case "test-llm":
        testLlm();
        break;
      case "save-settings":
        saveSettings();
        break;
      case "close-dialog":
        $(actEl.dataset.target)?.close();
        break;
      case "open-sys-perm": {
        const kind = actEl.dataset.kind;
        api(`/api/permissions/open/${encodeURIComponent(kind)}`, { method: "POST" })
          .then(() => {
            if (!isWindowsPlatform() && kind === "screen") {
              toast("已打开系统录屏设置并弹出置顶引导浮窗，可直接拖入 MeetNote 图标", "info", { duration: 4500 });
            }
          })
          .catch(() => {});
        break;
      }
      case "request-perms":
        api("/api/permissions/request", { method: "POST" })
          .then(() => api("/api/environment"))
          .then((env) => {
            setSlice("env", env);
            renderEnvironment();
            openPermDialog();
          })
          .catch((err) => toast(err.message, "error"));
        break;
      case "confirm-ok":
        $("confirmDialog").close();
        if (typeof confirmCallback === "function") {
          const fn = confirmCallback;
          confirmCallback = null;
          fn();
        }
        break;
    }
  });

  // Double-click transcript text -> inline edit
  $("transcriptViewport").addEventListener("dblclick", (e) => {
    const txt = e.target.closest(".seg-text");
    if (txt?.dataset.segId) {
      startInlineEditSegment(txt.dataset.segId);
    }
  });

  // Hover evidence timestamp chips in Summary / Action Items -> floating quote preview
  const summaryScroll = $("summaryScroll");
  summaryScroll.addEventListener("pointerover", (e) => {
    const chip = e.target.closest('.ts-chip[data-action="seek-evidence"]');
    if (chip) showEvidencePreview(chip);
  });
  summaryScroll.addEventListener("pointerout", (e) => {
    const chip = e.target.closest('.ts-chip[data-action="seek-evidence"]');
    if (chip) hideEvidencePreview();
  });

  // Inline segment editor Cmd+Enter / Esc
  $("transcriptViewport").addEventListener("keydown", (e) => {
    const ta = e.target.closest(".seg-edit-textarea");
    if (!ta) return;
    if ((e.metaKey || e.ctrlKey) && e.key === "Enter") {
      e.preventDefault();
      saveInlineEditSegment(ta.dataset.segId);
    } else if (e.key === "Escape") {
      e.preventDefault();
      cancelInlineEditSegment();
    }
  });

  // Input listeners (zero inline oninput/onchange)
  $("importFileInput").addEventListener("change", handleImportFile);
  $("detailTitleInput").addEventListener("change", saveMeetingTitle);
  $("detailTitleInput").addEventListener("keydown", (e) => {
    if (e.key === "Enter") {
      e.preventDefault();
      $("detailTitleInput").blur();
    }
  });

  $("meetingSearch").addEventListener("input", (e) => {
    store.ui.meetingQuery = e.target.value;
    renderMeetingList({ forceRebuild: true });
  });

  // Transcript search with 120ms debounce + IME Chinese composition protection!
  const tSearch = $("transcriptSearch");
  tSearch.addEventListener("compositionstart", () => {
    transcriptComposing = true;
  });
  tSearch.addEventListener("compositionend", (e) => {
    transcriptComposing = false;
    scheduleTranscriptSearch(e.target.value);
  });
  tSearch.addEventListener("input", (e) => {
    if (transcriptComposing) return;
    scheduleTranscriptSearch(e.target.value);
  });

  // Bookmark composer Enter / Esc
  $("bmNoteInput").addEventListener("keydown", (e) => {
    if (e.key === "Enter") {
      e.preventDefault();
      saveBookmark();
    } else if (e.key === "Escape") {
      e.preventDefault();
      closeBookmarkComposer();
    }
  });

  // Merge dialog title Enter -> submit
  $("mergeTitleInput").addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.isComposing) {
      e.preventDefault();
      submitMergeMeetings();
    }
  });

  // Import dialog title Enter -> submit
  $("importTitleInput")?.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.isComposing) {
      e.preventDefault();
      submitBatchImport();
    }
  });

  // Settings: template change -> smooth custom prompt reveal; OpenAI ASR inputs -> live preset/localhost hint; dialog close -> auto-stop mic test
  $("setMinutesTemplate")?.addEventListener("change", syncCustomPromptVisibility);
  $("setOpenaiAsrBase")?.addEventListener("input", () => {
    syncOpenaiAsrPresetHighlight();
    syncOpenaiAsrKeyUi();
    const noteEl = $("openaiPresetHint");
    if (noteEl) {
      const isLocal = isLocalhostUrl($("setOpenaiAsrBase").value);
      noteEl.classList.toggle("is-local", isLocal);
      noteEl.textContent = isLocal
        ? "检测到本机地址，API Key 可留空"
        : "点击填入地址与推荐模型，可自由修改";
    }
  });
  $("setOpenaiAsrBase")?.addEventListener("blur", () => {
    maybeAutoFetchModels("asr_openai", { debounceMs: 80 });
  });
  $("setOpenaiAsrModel")?.addEventListener("input", syncOpenaiAsrPresetHighlight);
  $("setOpenaiAsrKey")?.addEventListener("input", () => {
    if ($("setOpenaiAsrKey").value.trim() && openaiAsrKeyClearRequested) {
      openaiAsrKeyClearRequested = false;
    }
    syncOpenaiAsrKeyUi();
  });
  $("setOpenaiAsrKey")?.addEventListener("blur", () => {
    if ($("setOpenaiAsrKey")?.value.trim()) {
      modelCombos?.fetchModels("asr_openai", { force: true, debounceMs: 80 });
    }
  });
  $("setOpenaiAsrKey")?.addEventListener("paste", () => {
    setTimeout(() => {
      if ($("setOpenaiAsrKey")?.value.trim()) {
        modelCombos?.fetchModels("asr_openai", { force: true, debounceMs: 260 });
      }
    }, 0);
  });
  $("setLlmKey")?.addEventListener("blur", () => {
    if ($("setLlmKey")?.value.trim()) {
      modelCombos?.fetchModels("llm", { force: true, debounceMs: 80 });
    }
  });
  $("setLlmKey")?.addEventListener("paste", () => {
    setTimeout(() => {
      if ($("setLlmKey")?.value.trim()) {
        modelCombos?.fetchModels("llm", { force: true, debounceMs: 260 });
      }
    }, 0);
  });
  $("setLlmBase")?.addEventListener("blur", () => {
    maybeAutoFetchModels("llm", { debounceMs: 80 });
  });
  $("settingsDialog")?.addEventListener("close", () => {
    modelCombos?.close({ restoreFocus: false });
    if (store.micTest.active) {
      stopMicTest({ silent: true });
    }
  });

  // Action items inline composer Enter / Esc keyboard support
  $("actionItemsPanel")?.addEventListener("keydown", (e) => {
    const addBox = e.target.closest("#newActionComposer");
    if (addBox) {
      if (e.key === "Enter" && !e.isComposing) {
        e.preventDefault();
        submitAddAction();
      } else if (e.key === "Escape") {
        e.preventDefault();
        cancelAddAction();
      }
      return;
    }
    const editBox = e.target.closest(".action-composer[data-edit-action-id]");
    if (editBox) {
      if (e.key === "Enter" && !e.isComposing) {
        e.preventDefault();
        saveEditAction(editBox.dataset.editActionId);
      } else if (e.key === "Escape") {
        e.preventDefault();
        cancelEditAction();
      }
    }
  });

  // Print lifecycle: populate complete non-virtualized transcript right before print
  window.addEventListener("beforeprint", preparePrintTranscript);
  window.addEventListener("afterprint", () => {
    const host = $("printTranscriptSection");
    if (host) host.innerHTML = "";
  });

  // Command Palette input & keyboard navigation
  const cmdInput = $("cmdInput");
  cmdInput.addEventListener("input", () => {
    clearTimeout(cmdSearchTimer);
    const val = cmdInput.value;
    cmdSearchTimer = setTimeout(() => renderCmdResults(val), 130);
  });
  cmdInput.addEventListener("keydown", (e) => {
    if (e.key === "ArrowDown") {
      e.preventDefault();
      if (cmdItems.length) {
        cmdActiveIdx = (cmdActiveIdx + 1) % cmdItems.length;
        paintCmdList(cmdInput.value.trim());
        document.querySelector(".cmd-item.is-selected")?.scrollIntoView({ block: "nearest" });
      }
    } else if (e.key === "ArrowUp") {
      e.preventDefault();
      if (cmdItems.length) {
        cmdActiveIdx = (cmdActiveIdx - 1 + cmdItems.length) % cmdItems.length;
        paintCmdList(cmdInput.value.trim());
        document.querySelector(".cmd-item.is-selected")?.scrollIntoView({ block: "nearest" });
      }
    } else if (e.key === "Enter") {
      e.preventDefault();
      executeCmdIndex(cmdActiveIdx);
    }
  });

  // Audition audio ended event
  $("auditionAudio").addEventListener("ended", () => stopAudition());

  // Transcript speaker filter strip scroll & resize fade affordance
  const spkBar = $("speakerFilterBar");
  if (spkBar) {
    spkBar.addEventListener("scroll", updateFilterBarFade, { passive: true });
    new ResizeObserver(updateFilterBarFade).observe(spkBar);
  }
}

function scheduleTranscriptSearch(val) {
  clearTimeout(transcriptSearchTimer);
  transcriptSearchTimer = setTimeout(() => {
    store.ui.transcriptQuery = val;
    renderTranscriptList({ resetScroll: true });
  }, 120);
}

// ============================================================================
// Draggable Split Resizer
// ============================================================================

function bindSplitResizer() {
  const handle = $("splitResizer");
  const container = $("workbenchSplit");
  if (!handle || !container) return;

  let dragging = false;
  handle.addEventListener("pointerdown", (e) => {
    dragging = true;
    handle.classList.add("is-dragging");
    handle.setPointerCapture(e.pointerId);
    e.preventDefault();
  });

  handle.addEventListener("pointermove", (e) => {
    if (!dragging) return;
    const rect = container.getBoundingClientRect();
    if (rect.width < 200) return;
    const pct = ((e.clientX - rect.left) / rect.width) * 100;
    applySplitRatio(Math.round(pct * 10) / 10);
  });

  const end = (e) => {
    if (!dragging) return;
    dragging = false;
    handle.classList.remove("is-dragging");
    try {
      handle.releasePointerCapture(e.pointerId);
    } catch {
      // ignore
    }
  };
  handle.addEventListener("pointerup", end);
  handle.addEventListener("pointercancel", end);
}

// ============================================================================
// Global Keyboard Shortcuts (Space/K, J/L, ←/→, [/], M, /, ⌘K, ⌘\, Esc)
// ============================================================================

function bindKeyboardShortcuts() {
  document.addEventListener("keydown", (e) => {
    // 1. Cmd+K / Ctrl+K always opens Command Palette
    if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "k") {
      e.preventDefault();
      if ($("cmdDialog").open) closeCmdPalette();
      else openCmdPalette();
      return;
    }

    // 2. Cmd+\ / Ctrl+\ toggles sidebar
    if ((e.metaKey || e.ctrlKey) && e.key === "\\") {
      e.preventDefault();
      applySidebarState(!store.ui.sidebarCollapsed);
      return;
    }

    // 3. Esc closes popovers / composers / inline edit / merge mode
    if (e.key === "Escape") {
      if (document.querySelector("dialog[open]")) return;
      if (store.ui.editingSegId) {
        cancelInlineEditSegment();
        return;
      }
      if (store.ui.addingAction) {
        cancelAddAction();
        return;
      }
      if (store.ui.editingActionId) {
        cancelEditAction();
        return;
      }
      if (store.ui.editingTags) {
        store.ui.editingTags = false;
        renderDetailHeader();
        return;
      }
      if (!$("bookmarkComposer").classList.contains("hidden")) {
        closeBookmarkComposer();
        return;
      }
      if (store.ui.mergeMode) {
        setMergeMode(false);
        return;
      }
      closeAllPopovers();
      return;
    }

    // Skip single-key playback shortcuts when typing or modal open
    const active = document.activeElement;
    const inInput =
      active &&
      (active.tagName === "INPUT" ||
        active.tagName === "TEXTAREA" ||
        active.tagName === "SELECT" ||
        active.isContentEditable);
    const anyDialogOpen = Boolean(document.querySelector("dialog[open]"));
    if (inInput || anyDialogOpen || e.metaKey || e.ctrlKey || e.altKey) return;
    if (!store.detail.meeting) return;

    const key = e.key.toLowerCase();
    const media = getActiveMediaEl();

    if (e.code === "Space" || key === "k") {
      e.preventDefault();
      togglePlayPause();
    } else if (key === "j") {
      e.preventDefault();
      if (media) seekToSeconds((media.currentTime || 0) - 5, { play: !media.paused });
    } else if (key === "l") {
      e.preventDefault();
      if (media) seekToSeconds((media.currentTime || 0) + 5, { play: !media.paused });
    } else if (e.key === "ArrowLeft") {
      e.preventDefault();
      if (media) seekToSeconds((media.currentTime || 0) - 2, { play: !media.paused });
    } else if (e.key === "ArrowRight") {
      e.preventDefault();
      if (media) seekToSeconds((media.currentTime || 0) + 2, { play: !media.paused });
    } else if (e.key === "[") {
      e.preventDefault();
      const idx = SPEED_STEPS.findIndex((r) => r >= store.player.rate);
      const next = SPEED_STEPS[Math.max(0, (idx === -1 ? 1 : idx) - 1)];
      setPlaybackRate(next);
      toast(`播放速度 ${next}x`, "info", { duration: 1400 });
    } else if (e.key === "]") {
      e.preventDefault();
      const idx = SPEED_STEPS.findIndex((r) => r >= store.player.rate);
      const next = SPEED_STEPS[Math.min(SPEED_STEPS.length - 1, (idx === -1 ? 1 : idx) + 1)];
      setPlaybackRate(next);
      toast(`播放速度 ${next}x`, "info", { duration: 1400 });
    } else if (key === "m") {
      e.preventDefault();
      openBookmarkComposer();
    } else if (e.key === "/") {
      e.preventDefault();
      if (store.ui.layoutMode === "summary") applyLayoutMode("split");
      $("transcriptSearch")?.focus();
    }
  });
}

// ============================================================================
// URL Hash Deep-Linking (#meeting/<id> or #meeting/<id>@<sec>)
// ============================================================================

function parseLocationHash() {
  const m = location.hash.match(/^#meeting\/([A-Za-z0-9_-]+)(?:@(\d+(?:\.\d+)?))?$/);
  if (!m) return null;
  return { id: m[1], sec: m[2] !== undefined ? Number(m[2]) : null };
}

function handleHashChange() {
  const target = parseLocationHash();
  if (target && store.meetings.some((m) => m.id === target.id)) {
    if (store.selectedId === target.id && target.sec === null) return;
    selectMeeting(target.id, { seekSec: target.sec, updateHash: false });
  } else if (!target && store.selectedId) {
    goHome({ updateHash: false });
  }
}

// ============================================================================
// Bootstrap (Zero setInterval Polling — 100% SSE Push Driven)
// ============================================================================

async function syncInitialState({ autoSelect = true } = {}) {
  const [envRes, liveRes, meetingsRes, settingsRes] = await Promise.allSettled([
    api("/api/environment"),
    api("/api/recordings/status"),
    api("/api/meetings"),
    api("/api/settings"),
  ]);

  if (settingsRes.status === "fulfilled" && settingsRes.value) {
    const cfg = settingsRes.value;
    store.settings = cfg;
    store.ui.captureMode = cfg.capture_mode || "tencent_app";
    if (cfg.theme && !localStorage.getItem("meetnote.theme")) {
      applyTheme(cfg.theme, { persist: true, syncBackend: false });
    }
  }
  if (envRes.status === "fulfilled" && envRes.value) {
    setSlice("env", envRes.value);
    renderEnvironment();
  }
  if (liveRes.status === "fulfilled" && liveRes.value) {
    setSlice("live", liveRes.value);
    renderLiveRecording();
  }
  if (meetingsRes.status === "fulfilled" && meetingsRes.value) {
    store.meetings = meetingsRes.value.meetings || [];
    renderMeetingList({ forceRebuild: true });
  }
  refreshStorageSummaryBadge();

  if (autoSelect) {
    const deep = parseLocationHash();
    if (deep && store.meetings.some((m) => m.id === deep.id)) {
      await selectMeeting(deep.id, { seekSec: deep.sec, updateHash: false });
    } else if (!store.selectedId) {
      goHome({ updateHash: false });
    }
  }
}

window.addEventListener("DOMContentLoaded", async () => {
  hydrateIcons(document);
  applyPlatformAdaptations();
  applyTheme(store.ui.theme, { persist: false, syncBackend: false });
  applySidebarState(store.ui.sidebarCollapsed);
  applySplitRatio(store.ui.splitRatio);
  applyLayoutMode("split");

  // Listen to OS theme change & data-theme mutations so Canvases redraw immediately
  window.matchMedia("(prefers-color-scheme: dark)").addEventListener("change", () => {
    if (store.ui.theme === "system") {
      timeline?.refreshTheme();
      if (store.ui.activeSpeakerPopover && !store.ui.auditionPlaying) drawIdleAuditionWave();
      if ($("settingsDialog")?.open && !store.micTest.active) drawIdleMicTestMeter();
    }
  });
  new MutationObserver(() => {
    if (store.ui.activeSpeakerPopover && !store.ui.auditionPlaying) drawIdleAuditionWave();
    if ($("settingsDialog")?.open && !store.micTest.active) drawIdleMicTestMeter();
  }).observe(document.documentElement, { attributes: true, attributeFilter: ["data-theme"] });

  // Mount Canvas Multi-Speaker Swimlane Timeline
  timeline = new SwimlaneTimeline({
    canvas: $("timelineCanvas"),
    tooltipEl: $("timelineTooltip"),
    onSeek: (sec, startPlay) => seekToSeconds(sec, { play: startPlay }),
    onScrubStart: handleTimelineScrubStart,
    onScrub: handleTimelineScrubMove,
    onScrubEnd: handleTimelineScrubEnd,
    onSpeakerToggle: (sid) => {
      store.ui.speakerFilter = store.ui.speakerFilter === sid ? "all" : sid;
      renderSpeakerStrip();
      timeline.setFilter(store.ui.speakerFilter);
      renderTranscriptFilterBar();
      renderTranscriptList({ resetScroll: true });
    },
  });

  // Mount Dynamic-Height Virtualized Transcript List (<= 42 mounted .seg-row)
  vlist = new VirtualTranscriptList({
    scrollEl: $("transcriptViewport"),
    contentEl: $("transcriptContent"),
    renderRow: renderTranscriptRow,
    onFollowChange: (following) => {
      store.player.autoFollow = following;
      $("resumeFollowBtn").classList.toggle("hidden", following);
    },
  });

  bindMediaEvents();
  bindGlobalDelegation();
  initModelComboBoxes();
  bindSplitResizer();
  bindKeyboardShortcuts();
  window.addEventListener("hashchange", handleHashChange);
  window.addEventListener("popstate", handleHashChange);

  // Initial one-shot state hydration
  await syncInitialState({ autoSelect: true });

  // Start leader-elected single-connection SSE (shared across all tabs via BroadcastChannel)
  sseClient = new SharedSSEClient("/api/events", {
    onEvent: handleSSEEvent,
    onStatus: ({ connected, role }) => {
      store.ui.sseConnected = connected;
      store.ui.sseRole = role;
    },
  });
  sseClient.start();
});
