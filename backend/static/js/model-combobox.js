// Searchable, anti-clip Model ComboBox for MeetNote Settings (zero external dependencies)
// Covers: asr_aliyun (curated), asr_openai (auto-fetch /models), llm (auto-fetch /models)

import { icon } from "./icons.js";
import { escapeHtml, highlightPlainText } from "./store.js";

const ALIYUN_CURATED_FALLBACK = [
  {
    id: "paraformer-v2",
    label: "paraformer-v2",
    description: "多语种 · 多人声纹分离 · 云端热词表",
    badge: "推荐",
  },
  {
    id: "fun-asr",
    label: "fun-asr",
    description: "通义新一代端到端语音识别模型",
    badge: "新一代",
  },
  {
    id: "paraformer-8k-v2",
    label: "paraformer-8k-v2",
    description: "8kHz 电话/低采样率音频优化",
    badge: "",
  },
  {
    id: "paraformer-mtl-v1",
    label: "paraformer-mtl-v1",
    description: "多语种混合识别模型",
    badge: "",
  },
  {
    id: "sensevoice-v1",
    label: "sensevoice-v1",
    description: "轻量高速多语种识别",
    badge: "",
  },
];

const GROUP_LABELS = {
  asr_aliyun: {
    recommended: "官方推荐语音模型",
    others: "其他模型",
  },
  asr_openai: {
    recommended: "推荐语音模型",
    others: "其他可用模型",
  },
  llm: {
    recommended: "推荐对话模型",
    others: "其他模型",
  },
};

function quickKeyDigest(raw) {
  const s = String(raw || "");
  if (!s) return "empty";
  let h = 2166136261;
  for (let i = 0; i < s.length; i += 1) {
    h ^= s.charCodeAt(i);
    h = Math.imul(h, 16777619);
  }
  return `k${s.length}_${(h >>> 0).toString(36)}`;
}

function normalizeModelItem(raw) {
  if (!raw) return null;
  if (typeof raw === "string") {
    const id = raw.trim();
    if (!id) return null;
    return { id, label: id, description: "", badge: "" };
  }
  const id = String(raw.id || raw.label || "").trim();
  if (!id) return null;
  return {
    id,
    label: String(raw.label || id).trim() || id,
    description: String(raw.description || "").trim(),
    badge: String(raw.badge || "").trim(),
  };
}

function normalizeList(items) {
  if (!Array.isArray(items)) return [];
  const seen = new Set();
  const out = [];
  for (const raw of items) {
    const item = normalizeModelItem(raw);
    if (!item || seen.has(item.id)) continue;
    seen.add(item.id);
    out.push(item);
  }
  return out;
}

function matchesQuery(item, tokens) {
  if (!tokens.length) return true;
  const hay = `${item.id} ${item.label} ${item.description} ${item.badge}`.toLowerCase();
  return tokens.every((t) => hay.includes(t));
}

function badgeToneClass(badge) {
  const b = String(badge || "").trim();
  if (!b) return "";
  if (b.includes("推荐") || b.includes("主力")) return "is-recommended";
  if (b.includes("新一代") || b.includes("新") || b.includes("高速")) return "is-new";
  return "is-neutral";
}

export class ModelComboBoxManager {
  /**
   * @param {object} opts
   * @param {HTMLDialogElement} opts.dialogEl - #settingsDialog
   * @param {HTMLElement} opts.popoverEl - #modelComboPopover (direct child of dialogEl)
   * @param {HTMLElement|null} opts.scrollContainerEl - .modal-body inside dialogEl
   */
  constructor({ dialogEl, popoverEl, scrollContainerEl = null }) {
    this.dialogEl = dialogEl;
    this.popoverEl = popoverEl;
    this.scrollContainerEl = scrollContainerEl;
    this.instances = new Map(); // kind -> config + state
    this.activeKind = null;
    this.renderedItems = [];
    this.activeIndex = -1;
    this.filterQuery = "";
    this._suppressInputEvent = false;
    this._suppressFocusOpen = false;
    this._bound = false;

    this._onDocPointerDown = this._handleDocPointerDown.bind(this);
    this._onWindowResize = () => {
      if (this.activeKind) this.reposition();
    };
    this._onScroll = () => {
      if (this.activeKind) this.reposition({ closeIfOutOfView: true });
    };
    this._onDialogCancel = (e) => {
      if (this.isOpen()) {
        e.preventDefault();
        this.close({ restoreFocus: true });
      }
    };
    this._onPopoverMouseDown = (e) => {
      // Prevent input blur when interacting with options or retry button
      e.preventDefault();
    };
    this._onPopoverClick = this._handlePopoverClick.bind(this);
    this._onPopoverMouseMove = this._handlePopoverMouseMove.bind(this);

    this._bindGlobal();
  }

  _bindGlobal() {
    if (this._bound) return;
    this._bound = true;

    document.addEventListener("pointerdown", this._onDocPointerDown, true);
    window.addEventListener("resize", this._onWindowResize, { passive: true });
    this.scrollContainerEl?.addEventListener("scroll", this._onScroll, { passive: true });
    this.dialogEl?.addEventListener("cancel", this._onDialogCancel);
    this.dialogEl?.addEventListener("close", () => this.close({ restoreFocus: false }));

    if (this.popoverEl) {
      this.popoverEl.addEventListener("mousedown", this._onPopoverMouseDown);
      this.popoverEl.addEventListener("click", this._onPopoverClick);
      this.popoverEl.addEventListener("mousemove", this._onPopoverMouseMove);
    }
  }

  /**
   * Register one model combo box.
   * @param {object} cfg
   * @param {string} cfg.kind - "asr_aliyun" | "asr_openai" | "llm"
   * @param {HTMLElement} cfg.rootEl - .model-combo element
   * @param {HTMLInputElement} cfg.inputEl - text input element
   * @param {HTMLElement|null} cfg.metaEl - optional status badge in field label
   * @param {boolean} cfg.supportsRemote - true for asr_openai / llm
   * @param {function} cfg.getParams - () => { baseUrl, apiKey, hasSavedKey, keyCleared, isLocal }
   * @param {function|null} cfg.onSelect - optional callback(modelId)
   */
  register(cfg) {
    const { kind, rootEl, inputEl, metaEl = null, supportsRemote = true, getParams, onSelect = null } = cfg;
    if (!kind || !rootEl || !inputEl) return;

    const toggleBtn = rootEl.querySelector(".model-combo-toggle");
    const refreshBtn = rootEl.querySelector(".model-combo-refresh");
    const initialRecommended = kind === "asr_aliyun" ? ALIYUN_CURATED_FALLBACK.slice() : [];

    const inst = {
      kind,
      rootEl,
      inputEl,
      metaEl,
      toggleBtn,
      refreshBtn,
      supportsRemote,
      getParams,
      onSelect,
      loading: false,
      loaded: false,
      ok: true,
      source: kind === "asr_aliyun" ? "curated" : "idle",
      latencyMs: null,
      message: kind === "asr_aliyun" ? `阿里云百炼官方精选 ${initialRecommended.length} 个语音模型` : "",
      recommended: initialRecommended,
      others: [],
      total: initialRecommended.length,
      signature: "",
      seq: 0,
      debounceTimer: null,
      abortController: null,
    };

    this.instances.set(kind, inst);

    // Input interactions
    inputEl.addEventListener("focus", () => {
      if (this._suppressFocusOpen) return;
      this.open(kind, { filter: false, fetchIfNeeded: true });
    });

    inputEl.addEventListener("click", () => {
      if (this.activeKind !== kind) {
        this.open(kind, { filter: false, fetchIfNeeded: true });
      }
    });

    inputEl.addEventListener("input", () => {
      if (this._suppressInputEvent) return;
      const q = inputEl.value.trim();
      if (this.activeKind !== kind) {
        this.open(kind, { filter: true, fetchIfNeeded: true });
      }
      this.filterQuery = q;
      this.renderPopover({ resetActive: true, scrollSelected: false });
      this.reposition();
    });

    inputEl.addEventListener("keydown", (e) => {
      this._handleInputKeydown(kind, e);
    });

    // Toggle chevron button: prevent blur, toggle open/close
    if (toggleBtn) {
      toggleBtn.addEventListener("mousedown", (e) => {
        e.preventDefault();
      });
      toggleBtn.addEventListener("click", (e) => {
        e.preventDefault();
        e.stopPropagation();
        if (this.activeKind === kind) {
          this.close({ restoreFocus: true });
        } else {
          this._focusWithoutOpen(inputEl);
          this.open(kind, { filter: false, fetchIfNeeded: true });
        }
      });
    }

    // Inline refresh button: prevent blur, force re-fetch and open list so user sees live progress & result
    if (refreshBtn) {
      refreshBtn.addEventListener("mousedown", (e) => {
        e.preventDefault();
      });
      refreshBtn.addEventListener("click", (e) => {
        e.preventDefault();
        e.stopPropagation();
        this._focusWithoutOpen(inputEl);
        if (this.activeKind !== kind) {
          this.open(kind, { filter: false, fetchIfNeeded: false });
        }
        this.fetchModels(kind, { force: true, debounceMs: 0 });
      });
    }

    // Clicking label status pill opens dropdown (especially handy on error)
    if (metaEl) {
      metaEl.addEventListener("click", (e) => {
        e.preventDefault();
        e.stopPropagation();
        this._focusWithoutOpen(inputEl);
        this.open(kind, { filter: false, fetchIfNeeded: !inst.loaded });
      });
    }

    this._renderControlState(inst);
  }

  _focusWithoutOpen(inputEl) {
    if (!inputEl) return;
    this._suppressFocusOpen = true;
    try {
      inputEl.focus();
    } catch {
      // ignore
    } finally {
      this._suppressFocusOpen = false;
    }
  }

  isOpen() {
    return Boolean(this.activeKind && this.popoverEl && !this.popoverEl.classList.contains("hidden"));
  }

  resetAll() {
    this.close({ restoreFocus: false });
    for (const inst of this.instances.values()) {
      clearTimeout(inst.debounceTimer);
      inst.debounceTimer = null;
      if (inst.abortController) {
        inst.abortController.abort();
        inst.abortController = null;
      }
      inst.seq += 1;
      inst.loading = false;
      inst.loaded = false;
      inst.signature = "";
      inst.ok = true;
      inst.latencyMs = null;
      if (inst.kind === "asr_aliyun") {
        inst.source = "curated";
        inst.recommended = ALIYUN_CURATED_FALLBACK.slice();
        inst.others = [];
        inst.total = inst.recommended.length;
        inst.message = `阿里云百炼官方精选 ${inst.total} 个语音模型`;
      } else {
        inst.source = "idle";
        inst.recommended = [];
        inst.others = [];
        inst.total = 0;
        inst.message = "";
      }
      this._renderControlState(inst);
    }
  }

  invalidate(kind) {
    const inst = this.instances.get(kind);
    if (!inst) return;
    inst.loaded = false;
    inst.signature = "";
    if (inst.kind !== "asr_aliyun") {
      inst.source = "idle";
      inst.ok = true;
      inst.latencyMs = null;
      inst.message = "";
      inst.recommended = [];
      inst.others = [];
      inst.total = 0;
    }
    this._renderControlState(inst);
    if (this.activeKind === kind) {
      this.renderPopover({ resetActive: true, scrollSelected: false });
    }
  }

  open(kind, { filter = false, fetchIfNeeded = true } = {}) {
    const inst = this.instances.get(kind);
    if (!inst || !this.popoverEl) return;

    if (this.activeKind && this.activeKind !== kind) {
      const prev = this.instances.get(this.activeKind);
      if (prev) {
        prev.rootEl.classList.remove("is-open");
        prev.inputEl.setAttribute("aria-expanded", "false");
      }
    }

    this.activeKind = kind;
    this.filterQuery = filter ? inst.inputEl.value.trim() : "";

    inst.rootEl.classList.add("is-open");
    inst.inputEl.setAttribute("aria-expanded", "true");
    inst.inputEl.setAttribute("aria-controls", this.popoverEl.id || "modelComboPopover");

    this.popoverEl.classList.remove("hidden");
    this.renderPopover({ resetActive: true, scrollSelected: true });
    this.reposition();

    if (fetchIfNeeded) {
      const sig = this._computeSignature(inst);
      if (!inst.loaded || inst.signature !== sig) {
        this.fetchModels(kind, { force: false, debounceMs: 0 });
      }
    }
  }

  close({ restoreFocus = false } = {}) {
    if (!this.activeKind) return;
    const inst = this.instances.get(this.activeKind);
    this.activeKind = null;
    this.renderedItems = [];
    this.activeIndex = -1;
    this.filterQuery = "";

    if (inst) {
      inst.rootEl.classList.remove("is-open");
      inst.inputEl.setAttribute("aria-expanded", "false");
      inst.inputEl.removeAttribute("aria-activedescendant");
      if (restoreFocus) {
        this._focusWithoutOpen(inst.inputEl);
      }
    }
    if (this.popoverEl) {
      this.popoverEl.classList.add("hidden");
      this.popoverEl.classList.remove("is-above");
    }
  }

  reposition({ closeIfOutOfView = false } = {}) {
    if (!this.activeKind || !this.popoverEl) return;
    const inst = this.instances.get(this.activeKind);
    if (!inst) return;

    const anchorRect = inst.rootEl.getBoundingClientRect();
    if (anchorRect.width === 0 && anchorRect.height === 0) {
      this.close({ restoreFocus: false });
      return;
    }

    if (closeIfOutOfView && this.scrollContainerEl) {
      const bodyRect = this.scrollContainerEl.getBoundingClientRect();
      if (anchorRect.bottom < bodyRect.top + 8 || anchorRect.top > bodyRect.bottom - 8) {
        this.close({ restoreFocus: false });
        return;
      }
    }

    const vw = window.innerWidth;
    const vh = window.innerHeight;
    const margin = 12;
    const gap = 6;

    const desiredWidth = Math.min(vw - margin * 2, Math.max(anchorRect.width, 340));
    let left = anchorRect.left;
    if (left + desiredWidth > vw - margin) {
      left = Math.max(margin, anchorRect.right - desiredWidth);
    }
    if (left < margin) left = margin;

    this.popoverEl.style.width = `${Math.round(desiredWidth)}px`;
    this.popoverEl.style.left = `${Math.round(left)}px`;

    const spaceBelow = Math.max(0, vh - anchorRect.bottom - gap - margin);
    const spaceAbove = Math.max(0, anchorRect.top - gap - margin);

    // Measure natural height after width is applied
    const listEl = this.popoverEl.querySelector(".model-combo-list");
    if (listEl) listEl.style.maxHeight = "";
    const naturalHeight = this.popoverEl.offsetHeight || 260;

    const openAbove = spaceBelow < Math.min(naturalHeight, 250) && spaceAbove > spaceBelow;
    const availableSpace = openAbove ? spaceAbove : spaceBelow;
    const chromeHeight = 78; // status bar + footer + paddings
    const maxListH = Math.max(120, Math.min(280, Math.floor(availableSpace - chromeHeight)));
    if (listEl) {
      listEl.style.maxHeight = `${maxListH}px`;
    }

    const finalHeight = this.popoverEl.offsetHeight || Math.min(naturalHeight, availableSpace);
    let top;
    if (openAbove) {
      top = Math.max(margin, anchorRect.top - finalHeight - gap);
    } else {
      top = Math.min(vh - finalHeight - margin, anchorRect.bottom + gap);
      if (top < margin) top = margin;
    }

    this.popoverEl.classList.toggle("is-above", openAbove);
    this.popoverEl.style.top = `${Math.round(top)}px`;
  }

  _computeSignature(inst) {
    const p = inst.getParams ? inst.getParams() : {};
    const baseUrl = String(p.baseUrl || "").trim();
    const apiKey = String(p.apiKey || "").trim();
    const hasSavedKey = Boolean(p.hasSavedKey);
    const keyCleared = Boolean(p.keyCleared);
    return `${inst.kind}|${baseUrl}|${quickKeyDigest(apiKey)}|${hasSavedKey ? 1 : 0}|${keyCleared ? 1 : 0}`;
  }

  /**
   * Trigger backend POST /api/settings/list-models with debounce + sequence anti-race protection.
   */
  fetchModels(kind, { force = false, debounceMs = 0 } = {}) {
    const inst = this.instances.get(kind);
    if (!inst) return;

    clearTimeout(inst.debounceTimer);
    inst.debounceTimer = null;

    if (debounceMs > 0) {
      inst.debounceTimer = setTimeout(() => {
        inst.debounceTimer = null;
        this._executeFetch(inst, { force });
      }, debounceMs);
      return;
    }

    this._executeFetch(inst, { force });
  }

  async _executeFetch(inst, { force = false } = {}) {
    const params = inst.getParams ? inst.getParams() : {};
    const baseUrl = String(params.baseUrl || "").trim();
    const apiKey = String(params.apiKey || "").trim();
    const keyCleared = Boolean(params.keyCleared);
    const isLocal = Boolean(params.isLocal);
    const sig = this._computeSignature(inst);

    if (!force && inst.loaded && inst.signature === sig && inst.ok) {
      return;
    }

    // If user explicitly armed "清空已存 Key" and hasn't typed a new key on a remote endpoint,
    // do not call backend with empty api_key (which would silently fall back to the still-saved key).
    if (inst.kind === "asr_openai" && keyCleared && !apiKey && !isLocal) {
      if (inst.abortController) {
        inst.abortController.abort();
        inst.abortController = null;
      }
      inst.seq += 1;
      inst.loading = false;
      inst.loaded = true;
      inst.signature = sig;
      inst.ok = true;
      inst.source = "fallback";
      inst.latencyMs = null;
      inst.recommended = [];
      inst.others = [];
      inst.total = 0;
      inst.message = "已标记清空密钥，填入新 API Key 后可自动拉取可用模型";
      this._renderControlState(inst);
      if (this.activeKind === inst.kind) {
        this.renderPopover({ resetActive: true, scrollSelected: false });
        this.reposition();
      }
      return;
    }

    if (inst.abortController) {
      inst.abortController.abort();
    }
    const controller = new AbortController();
    inst.abortController = controller;
    const seq = ++inst.seq;

    inst.loading = true;
    this._renderControlState(inst);
    if (this.activeKind === inst.kind) {
      this.renderPopover({ resetActive: false, scrollSelected: false });
      this.reposition();
    }

    const startedAt = performance.now();
    try {
      const resp = await fetch("/api/settings/list-models", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          kind: inst.kind,
          base_url: baseUrl,
          api_key: apiKey,
        }),
        signal: controller.signal,
      });

      let data = null;
      try {
        data = await resp.json();
      } catch {
        data = null;
      }

      if (seq !== inst.seq) return;

      if (!resp.ok || !data || typeof data !== "object") {
        const detail = data?.detail || data?.message || `请求模型列表失败 (${resp.status})`;
        throw new Error(String(detail));
      }

      const recommended = normalizeList(data.recommended);
      const others = normalizeList(data.others);
      const total =
        Number.isFinite(Number(data.total)) && Number(data.total) >= 0
          ? Number(data.total)
          : recommended.length + others.length;
      const latencyMs = Number.isFinite(Number(data.latency_ms))
        ? Math.max(0, Math.round(Number(data.latency_ms)))
        : Math.max(0, Math.round(performance.now() - startedAt));

      inst.loading = false;
      inst.loaded = true;
      inst.signature = sig;
      inst.ok = Boolean(data.ok);
      inst.source = String(data.source || (inst.kind === "asr_aliyun" ? "curated" : "remote"));
      inst.latencyMs = latencyMs;
      inst.recommended =
        inst.kind === "asr_aliyun" && inst.ok && recommended.length === 0
          ? ALIYUN_CURATED_FALLBACK.slice()
          : recommended;
      inst.others = others;
      inst.total = inst.recommended.length + inst.others.length || total;
      inst.message = String(data.message || "").trim();
    } catch (err) {
      if (err && err.name === "AbortError") return;
      if (seq !== inst.seq) return;

      inst.loading = false;
      inst.loaded = true;
      inst.signature = sig;
      inst.latencyMs = Math.max(0, Math.round(performance.now() - startedAt));

      if (inst.kind === "asr_aliyun") {
        inst.ok = true;
        inst.source = "curated";
        inst.recommended = ALIYUN_CURATED_FALLBACK.slice();
        inst.others = [];
        inst.total = inst.recommended.length;
        inst.message = `阿里云百炼官方精选 ${inst.total} 个语音模型`;
      } else {
        inst.ok = false;
        inst.source = "remote";
        inst.recommended = [];
        inst.others = [];
        inst.total = 0;
        inst.message = String(err?.message || "拉取模型列表失败，请检查网络或配置");
      }
    } finally {
      if (inst.abortController === controller) {
        inst.abortController = null;
      }
      if (seq === inst.seq) {
        this._renderControlState(inst);
        if (this.activeKind === inst.kind) {
          this.renderPopover({ resetActive: true, scrollSelected: true });
          this.reposition();
        }
      }
    }
  }

  _renderControlState(inst) {
    inst.rootEl.classList.toggle("is-loading", inst.loading);
    inst.rootEl.classList.toggle("is-error", !inst.loading && !inst.ok);

    if (inst.refreshBtn) {
      const icoHost = inst.refreshBtn.querySelector(".model-combo-refresh-ico");
      inst.refreshBtn.classList.toggle("is-loading", inst.loading);
      inst.refreshBtn.disabled = inst.loading;
      inst.refreshBtn.title = inst.loading ? "正在拉取模型列表..." : "重新拉取可用模型列表";
      if (icoHost) {
        icoHost.innerHTML = inst.loading ? icon("spinner", "ico-xs ico-spin") : icon("refresh", "ico-xs");
      }
    }

    if (inst.metaEl) {
      inst.metaEl.classList.remove("hidden", "is-loading", "is-remote", "is-error", "is-muted");
      if (inst.loading) {
        inst.metaEl.textContent = "拉取中...";
        inst.metaEl.classList.add("is-loading");
      } else if (!inst.ok) {
        inst.metaEl.textContent = "拉取失败";
        inst.metaEl.classList.add("is-error");
      } else if (inst.source === "remote" && inst.total > 0) {
        inst.metaEl.textContent = `已拉取 ${inst.total} 个`;
        inst.metaEl.classList.add("is-remote");
      } else if (inst.source === "curated" && inst.total > 0) {
        inst.metaEl.textContent = `官方 ${inst.total} 项`;
        inst.metaEl.classList.add("is-muted");
      } else if (inst.source === "fallback" && inst.loaded) {
        inst.metaEl.textContent = inst.total > 0 ? `常用预设` : "待填 Key";
        inst.metaEl.classList.add("is-muted");
      } else {
        inst.metaEl.textContent = "";
        inst.metaEl.classList.add("hidden");
      }
    }
  }

  _buildStatusBarHtml(inst) {
    let tone = "is-muted";
    let icoName = "sparkle";
    let icoCls = "ico-xs";
    let text = "";
    let rightHtml = "";

    if (inst.loading) {
      tone = "is-loading";
      icoName = "spinner";
      icoCls = "ico-xs ico-spin";
      text = "正在从接口拉取可用模型列表...";
    } else if (!inst.ok) {
      tone = "is-error";
      icoName = "alertCircle";
      text = inst.message || "拉取模型列表失败，请检查 API Key 或地址";
      rightHtml = `<button type="button" class="model-combo-retry-btn" data-combo-action="retry">${icon("refresh", "ico-xs")}<span>重试</span></button>`;
    } else if (inst.source === "remote") {
      tone = "is-remote";
      icoName = "checkCircle";
      text = inst.message || `已从接口拉取 ${inst.total} 个可用模型`;
      const lat = inst.latencyMs !== null ? `<span class="model-combo-latency mono tabular">${inst.latencyMs}ms</span>` : "";
      rightHtml = `${lat}`;
    } else if (inst.source === "curated") {
      tone = "is-curated";
      icoName = "cloud";
      text = inst.message || `阿里云百炼官方精选 ${inst.total} 个语音模型`;
    } else if (inst.source === "fallback") {
      tone = "is-fallback";
      icoName = "alertCircle";
      text = inst.message || "已提供常用模型预设，也可直接手动输入模型名";
      if (inst.supportsRemote) {
        rightHtml = `<button type="button" class="model-combo-retry-btn is-subtle" data-combo-action="retry">${icon("refresh", "ico-xs")}<span>拉取</span></button>`;
      }
    } else {
      tone = "is-muted";
      icoName = "sparkle";
      text = "点击刷新或配置 API Key 后自动拉取模型";
      if (inst.supportsRemote) {
        rightHtml = `<button type="button" class="model-combo-retry-btn is-subtle" data-combo-action="retry">${icon("refresh", "ico-xs")}<span>拉取</span></button>`;
      }
    }

    return `
      <div class="model-combo-status ${tone}">
        <span class="model-combo-status-main">
          ${icon(icoName, icoCls)}
          <span class="model-combo-status-text">${escapeHtml(text)}</span>
        </span>
        ${rightHtml ? `<span class="model-combo-status-right">${rightHtml}</span>` : ""}
      </div>
    `;
  }

  renderPopover({ resetActive = false, scrollSelected = false } = {}) {
    if (!this.activeKind || !this.popoverEl) return;
    const inst = this.instances.get(this.activeKind);
    if (!inst) return;

    const currentVal = inst.inputEl.value.trim();
    const query = this.filterQuery.trim();
    const tokens = query ? query.toLowerCase().split(/\s+/).filter(Boolean) : [];

    const recFiltered = inst.recommended.filter((item) => matchesQuery(item, tokens));
    const othFiltered = inst.others.filter((item) => matchesQuery(item, tokens));

    const allKnownIds = new Set([...inst.recommended, ...inst.others].map((x) => x.id));
    const showCustomRow = Boolean(query && !allKnownIds.has(query));

    const items = [];
    const groups = GROUP_LABELS[inst.kind] || { recommended: "推荐模型", others: "其他可用模型" };
    const listParts = [];

    if (inst.loading && recFiltered.length === 0 && othFiltered.length === 0) {
      listParts.push(`
        <div class="model-combo-empty is-loading">
          ${icon("spinner", "ico-sm ico-spin")}
          <span>正在获取可用模型列表...</span>
        </div>
      `);
    } else if (!inst.ok && recFiltered.length === 0 && othFiltered.length === 0) {
      listParts.push(`
        <div class="model-combo-empty is-error">
          <div class="model-combo-empty-title">无法获取远端模型列表</div>
          <div class="model-combo-empty-sub">请核对 API Key / Base URL 后点击重试，或直接在输入框中手输自定义模型名。</div>
        </div>
      `);
    } else {
      if (recFiltered.length > 0) {
        listParts.push(
          `<div class="model-combo-group-head"><span>${escapeHtml(groups.recommended)}</span><span class="model-combo-group-count tabular">${recFiltered.length}</span></div>`
        );
        for (const item of recFiltered) {
          const idx = items.length;
          items.push({ type: "option", ...item });
          listParts.push(this._renderOptionHtml(item, idx, currentVal, query));
        }
      }

      if (othFiltered.length > 0) {
        listParts.push(
          `<div class="model-combo-group-head"><span>${escapeHtml(groups.others)}</span><span class="model-combo-group-count tabular">${othFiltered.length}</span></div>`
        );
        for (const item of othFiltered) {
          const idx = items.length;
          items.push({ type: "option", ...item });
          listParts.push(this._renderOptionHtml(item, idx, currentVal, query));
        }
      }

      if (recFiltered.length === 0 && othFiltered.length === 0 && !showCustomRow) {
        listParts.push(`
          <div class="model-combo-empty">
            <div class="model-combo-empty-title">暂无可选预设模型</div>
            <div class="model-combo-empty-sub">可直接手动输入模型名称，或填入 API Key 后点击右侧刷新拉取。</div>
          </div>
        `);
      }
    }

    if (showCustomRow) {
      const idx = items.length;
      items.push({ type: "custom", id: query, label: query, description: "使用当前输入的自定义模型名", badge: "自定义" });
      if (recFiltered.length === 0 && othFiltered.length === 0 && inst.ok && !inst.loading) {
        listParts.push(
          `<div class="model-combo-no-match">未匹配到「${escapeHtml(query)}」</div>`
        );
      }
      listParts.push(`
        <button
          type="button"
          class="model-combo-option is-custom"
          id="modelComboOpt-${idx}"
          role="option"
          aria-selected="false"
          data-combo-idx="${idx}"
        >
          <span class="model-combo-opt-main">
            <span class="model-combo-opt-top">
              <span class="model-combo-opt-title">使用自定义模型「<span class="mono">${escapeHtml(query)}</span>」</span>
              <span class="model-combo-badge is-neutral">自定义</span>
            </span>
          </span>
          <span class="model-combo-opt-check">${icon("check", "ico-xs")}</span>
        </button>
      `);
    }

    this.renderedItems = items;

    if (resetActive) {
      if (!query && currentVal) {
        const matchIdx = items.findIndex((it) => it.id === currentVal);
        this.activeIndex = matchIdx >= 0 ? matchIdx : items.length ? 0 : -1;
      } else {
        this.activeIndex = items.length ? 0 : -1;
      }
    } else if (this.activeIndex >= items.length) {
      this.activeIndex = items.length ? items.length - 1 : -1;
    }

    this.popoverEl.innerHTML = `
      ${this._buildStatusBarHtml(inst)}
      <div class="model-combo-list" role="presentation">
        ${listParts.join("")}
      </div>
      <div class="model-combo-foot">
        <span>↑↓ 选择 · Enter 确认 · Esc 关闭</span>
        <span>支持筛选或手动输入</span>
      </div>
    `;

    this._syncActiveRow({ scrollIntoView: scrollSelected });
  }

  _renderOptionHtml(item, idx, currentVal, query) {
    const isSelected = item.id === currentVal;
    const labelHtml = query ? highlightPlainText(item.label, query) : escapeHtml(item.label);
    const descHtml = item.description
      ? query
        ? highlightPlainText(item.description, query)
        : escapeHtml(item.description)
      : "";
    const badgeHtml = item.badge
      ? `<span class="model-combo-badge ${badgeToneClass(item.badge)}">${escapeHtml(item.badge)}</span>`
      : "";

    return `
      <button
        type="button"
        class="model-combo-option${isSelected ? " is-selected" : ""}"
        id="modelComboOpt-${idx}"
        role="option"
        aria-selected="${isSelected ? "true" : "false"}"
        data-combo-idx="${idx}"
        title="${escapeHtml(item.id)}"
      >
        <span class="model-combo-opt-main">
          <span class="model-combo-opt-top">
            <span class="model-combo-opt-title mono">${labelHtml}</span>
            ${badgeHtml}
          </span>
          ${descHtml ? `<span class="model-combo-opt-desc">${descHtml}</span>` : ""}
        </span>
        <span class="model-combo-opt-check">${icon("check", "ico-xs")}</span>
      </button>
    `;
  }

  _syncActiveRow({ scrollIntoView = false } = {}) {
    if (!this.popoverEl) return;
    const inst = this.activeKind ? this.instances.get(this.activeKind) : null;
    const buttons = this.popoverEl.querySelectorAll(".model-combo-option");
    let activeEl = null;
    buttons.forEach((btn) => {
      const idx = Number(btn.dataset.comboIdx);
      const isAct = idx === this.activeIndex;
      btn.classList.toggle("is-active", isAct);
      if (isAct) activeEl = btn;
    });
    if (inst) {
      if (activeEl?.id) {
        inst.inputEl.setAttribute("aria-activedescendant", activeEl.id);
      } else {
        inst.inputEl.removeAttribute("aria-activedescendant");
      }
    }
    if (scrollIntoView && activeEl) {
      activeEl.scrollIntoView({ block: "nearest" });
    }
  }

  _selectIndex(idx) {
    if (!this.activeKind) return;
    const inst = this.instances.get(this.activeKind);
    const item = this.renderedItems[idx];
    if (!inst || !item) return;

    this._suppressInputEvent = true;
    try {
      inst.inputEl.value = item.id;
      this.filterQuery = "";
      inst.inputEl.dispatchEvent(new Event("input", { bubbles: true }));
      inst.inputEl.dispatchEvent(new Event("change", { bubbles: true }));
    } finally {
      this._suppressInputEvent = false;
    }
    if (typeof inst.onSelect === "function") {
      inst.onSelect(item.id, item);
    }
    this.close({ restoreFocus: true });
  }

  _handleInputKeydown(kind, e) {
    if (e.isComposing) return;
    const isThisOpen = this.activeKind === kind;

    if (e.key === "ArrowDown") {
      e.preventDefault();
      if (!isThisOpen) {
        this.open(kind, { filter: false, fetchIfNeeded: true });
        return;
      }
      if (this.renderedItems.length) {
        this.activeIndex = (this.activeIndex + 1) % this.renderedItems.length;
        this._syncActiveRow({ scrollIntoView: true });
      }
    } else if (e.key === "ArrowUp") {
      e.preventDefault();
      if (!isThisOpen) {
        this.open(kind, { filter: false, fetchIfNeeded: true });
        return;
      }
      if (this.renderedItems.length) {
        this.activeIndex = (this.activeIndex - 1 + this.renderedItems.length) % this.renderedItems.length;
        this._syncActiveRow({ scrollIntoView: true });
      }
    } else if (e.key === "Enter") {
      if (isThisOpen) {
        e.preventDefault();
        if (this.activeIndex >= 0 && this.renderedItems[this.activeIndex]) {
          this._selectIndex(this.activeIndex);
        } else {
          this.close({ restoreFocus: true });
        }
      }
    } else if (e.key === "Escape") {
      if (isThisOpen) {
        e.preventDefault();
        e.stopPropagation();
        this.close({ restoreFocus: true });
      }
    } else if (e.key === "Tab") {
      if (isThisOpen) {
        this.close({ restoreFocus: false });
      }
    }
  }

  _handlePopoverClick(e) {
    const retryBtn = e.target.closest('[data-combo-action="retry"]');
    if (retryBtn && this.activeKind) {
      e.preventDefault();
      e.stopPropagation();
      this.fetchModels(this.activeKind, { force: true, debounceMs: 0 });
      return;
    }

    const optBtn = e.target.closest(".model-combo-option");
    if (optBtn) {
      e.preventDefault();
      e.stopPropagation();
      const idx = Number(optBtn.dataset.comboIdx);
      if (Number.isInteger(idx)) {
        this._selectIndex(idx);
      }
    }
  }

  _handlePopoverMouseMove(e) {
    const optBtn = e.target.closest(".model-combo-option");
    if (!optBtn) return;
    const idx = Number(optBtn.dataset.comboIdx);
    if (Number.isInteger(idx) && idx !== this.activeIndex) {
      this.activeIndex = idx;
      this._syncActiveRow({ scrollIntoView: false });
    }
  }

  _handleDocPointerDown(e) {
    if (!this.activeKind) return;
    const inst = this.instances.get(this.activeKind);
    if (!inst) return;
    if (this.popoverEl?.contains(e.target)) return;
    if (inst.rootEl.contains(e.target)) return;
    if (inst.metaEl && inst.metaEl.contains(e.target)) return;
    if (e.target.closest?.(`label[for="${CSS.escape(inst.inputEl.id)}"]`)) return;
    this.close({ restoreFocus: false });
  }
}
