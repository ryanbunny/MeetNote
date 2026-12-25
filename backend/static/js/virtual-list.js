// Dynamic-height virtualized list engine for 5,000+ transcript segments.
// Keeps mounted `.seg-row` DOM nodes strictly <= 42 while preserving inline-editor focus & smart auto-follow.

const ESTIMATED_ROW_H = 82;
const OVERSCAN = 5;
const HARD_MAX_MOUNTED = 42;

export class VirtualTranscriptList {
  constructor({ scrollEl, contentEl, renderRow, onFollowChange }) {
    this.scrollEl = scrollEl;
    this.contentEl = contentEl;
    this.renderRow = renderRow;
    this.onFollowChange = onFollowChange || (() => {});

    this.items = [];
    this.heights = new Map(); // id -> measured px height
    this.offsets = [0]; // prefix sums, length = items.length + 1
    this.mounted = new Map(); // index -> { el, id }

    this.activeIndex = -1;
    this.flashIndexTarget = -1;
    this.editingId = null;
    this.autoFollow = true;

    this._raf = 0;
    this._flashTimer = null;
    this._progScrollUntil = 0;
    this._userInteracting = false;

    this._ro = new ResizeObserver((entries) => {
      let dirty = false;
      for (const entry of entries) {
        const el = entry.target;
        const id = el.dataset.segId;
        if (!id) continue;
        const h = Math.ceil(entry.borderBoxSize?.[0]?.blockSize || el.getBoundingClientRect().height);
        if (h > 10 && Math.abs((this.heights.get(id) || 0) - h) >= 1) {
          this.heights.set(id, h);
          dirty = true;
        }
      }
      if (dirty) {
        this._rebuildOffsets();
        this._positionMounted();
      }
    });

    this._viewportRo = new ResizeObserver(() => this.scheduleRender());
    this._viewportRo.observe(this.scrollEl);

    this._bindScroll();
  }

  destroy() {
    this._ro.disconnect();
    this._viewportRo.disconnect();
    if (this._raf) cancelAnimationFrame(this._raf);
    if (this._flashTimer) clearTimeout(this._flashTimer);
  }

  setItems(items, { resetScroll = false, keepHeights = true } = {}) {
    this.items = items || [];
    if (!keepHeights) {
      this.heights.clear();
    }
    this._unmountAll();
    this._rebuildOffsets();
    if (resetScroll) {
      this._markProgrammatic();
      this.scrollEl.scrollTop = 0;
    }
    this.renderNow();
  }

  setEditingId(segId) {
    const prev = this.editingId;
    this.editingId = segId || null;
    if (prev === this.editingId) return;
    // Re-render only the affected mounted rows so other DOM nodes stay untouched
    for (const [idx, rec] of this.mounted.entries()) {
      if (rec.id === prev || rec.id === this.editingId) {
        this._remountIndex(idx);
      }
    }
  }

  setAutoFollow(enabled) {
    this.autoFollow = Boolean(enabled);
    if (this.autoFollow && this.activeIndex >= 0) {
      this.scrollToIndex(this.activeIndex, { align: "center", smooth: true });
    }
  }

  setActiveIndex(nextIdx) {
    if (nextIdx === this.activeIndex) return;
    const prevIdx = this.activeIndex;
    this.activeIndex = nextIdx;

    if (prevIdx >= 0 && this.mounted.has(prevIdx)) {
      this.mounted.get(prevIdx).el.classList.remove("active-playing");
    }
    if (nextIdx >= 0 && this.mounted.has(nextIdx)) {
      this.mounted.get(nextIdx).el.classList.add("active-playing");
    }

    if (this.autoFollow && nextIdx >= 0 && !this.editingId) {
      const top = this.offsets[nextIdx] || 0;
      const bottom = this.offsets[nextIdx + 1] || top + ESTIMATED_ROW_H;
      const viewTop = this.scrollEl.scrollTop;
      const viewH = this.scrollEl.clientHeight || 400;
      // Only scroll when active segment approaches upper/lower 18% edges
      if (top < viewTop + viewH * 0.14 || bottom > viewTop + viewH * 0.82) {
        this.scrollToIndex(nextIdx, { align: "upper-third", smooth: true });
      }
    }
  }

  flashIndex(idx) {
    if (idx < 0 || idx >= this.items.length) return;
    if (this._flashTimer) clearTimeout(this._flashTimer);
    if (this.flashIndexTarget >= 0 && this.mounted.has(this.flashIndexTarget)) {
      this.mounted.get(this.flashIndexTarget).el.classList.remove("evidence-flash");
    }
    this.flashIndexTarget = idx;
    this.scrollToIndex(idx, { align: "center", smooth: true });

    // Apply class on next frame once mounted
    requestAnimationFrame(() => {
      const rec = this.mounted.get(idx);
      if (rec) {
        rec.el.classList.remove("evidence-flash");
        void rec.el.offsetWidth;
        rec.el.classList.add("evidence-flash");
      }
    });

    this._flashTimer = setTimeout(() => {
      if (this.mounted.has(idx)) {
        this.mounted.get(idx).el.classList.remove("evidence-flash");
      }
      if (this.flashIndexTarget === idx) this.flashIndexTarget = -1;
    }, 2400);
  }

  scrollToIndex(idx, { align = "center", smooth = true } = {}) {
    if (idx < 0 || idx >= this.items.length) return;
    const itemTop = this.offsets[idx] || 0;
    const itemH = (this.offsets[idx + 1] || itemTop + ESTIMATED_ROW_H) - itemTop;
    const viewH = this.scrollEl.clientHeight || 400;

    let targetTop = itemTop;
    if (align === "center") {
      targetTop = Math.max(0, itemTop - viewH / 2 + itemH / 2);
    } else if (align === "upper-third") {
      targetTop = Math.max(0, itemTop - viewH * 0.28);
    }

    this._markProgrammatic(smooth ? 550 : 120);
    this.scrollEl.scrollTo({
      top: targetTop,
      behavior: smooth && !window.matchMedia("(prefers-reduced-motion: reduce)").matches ? "smooth" : "auto",
    });
    this.scheduleRender();
  }

  refreshVisible() {
    for (const [idx] of this.mounted.entries()) {
      this._remountIndex(idx);
    }
  }

  scheduleRender() {
    if (this._raf) return;
    this._raf = requestAnimationFrame(() => {
      this._raf = 0;
      this.renderNow();
    });
  }

  renderNow() {
    const count = this.items.length;
    if (count === 0) {
      this._unmountAll();
      this.contentEl.style.height = "0px";
      return;
    }

    const totalH = this.offsets[count] || 0;
    this.contentEl.style.height = `${totalH}px`;

    const viewTop = this.scrollEl.scrollTop;
    const viewH = this.scrollEl.clientHeight || 560;
    const firstVisible = this._findIndexAtOffset(viewTop);
    const lastVisible = this._findIndexAtOffset(viewTop + viewH);

    let start = Math.max(0, firstVisible - OVERSCAN);
    let end = Math.min(count - 1, lastVisible + OVERSCAN);

    // Enforce strict DOM upper bound (<= HARD_MAX_MOUNTED)
    if (end - start + 1 > HARD_MAX_MOUNTED) {
      end = Math.min(count - 1, start + HARD_MAX_MOUNTED - 1);
    }

    // Unmount out-of-range rows (never unmount the row currently being inline-edited)
    for (const [idx, rec] of this.mounted.entries()) {
      if ((idx < start || idx > end) && rec.id !== this.editingId) {
        this._ro.unobserve(rec.el);
        rec.el.remove();
        this.mounted.delete(idx);
      }
    }

    // Mount missing rows inside [start, end]
    const frag = document.createDocumentFragment();
    for (let idx = start; idx <= end; idx++) {
      if (!this.mounted.has(idx)) {
        const el = this._createRowEl(idx);
        this.mounted.set(idx, { el, id: this.items[idx].id });
        frag.appendChild(el);
        this._ro.observe(el);
      }
    }
    if (frag.childNodes.length) {
      this.contentEl.appendChild(frag);
    }

    this._positionMounted();
  }

  _createRowEl(idx) {
    const item = this.items[idx];
    const isEditing = this.editingId === item.id;
    const html = this.renderRow(item, idx, {
      active: idx === this.activeIndex,
      editing: isEditing,
      flash: idx === this.flashIndexTarget,
    });
    const wrapper = document.createElement("div");
    wrapper.innerHTML = html.trim();
    const el = wrapper.firstElementChild;
    el.style.position = "absolute";
    el.style.left = "0";
    el.style.right = "0";
    el.style.top = "0";
    el.style.transform = `translate3d(0, ${this.offsets[idx] || 0}px, 0)`;
    return el;
  }

  _remountIndex(idx) {
    const existing = this.mounted.get(idx);
    if (!existing || !this.items[idx]) return;
    this._ro.unobserve(existing.el);
    const nextEl = this._createRowEl(idx);
    existing.el.replaceWith(nextEl);
    this.mounted.set(idx, { el: nextEl, id: this.items[idx].id });
    this._ro.observe(nextEl);
  }

  _unmountAll() {
    for (const [, rec] of this.mounted.entries()) {
      this._ro.unobserve(rec.el);
      rec.el.remove();
    }
    this.mounted.clear();
  }

  _rebuildOffsets() {
    const n = this.items.length;
    const offsets = new Float64Array(n + 1);
    let acc = 0;
    for (let i = 0; i < n; i++) {
      offsets[i] = acc;
      acc += this.heights.get(this.items[i].id) || ESTIMATED_ROW_H;
    }
    offsets[n] = acc;
    this.offsets = offsets;
    this.contentEl.style.height = `${acc}px`;
  }

  _positionMounted() {
    for (const [idx, rec] of this.mounted.entries()) {
      const y = this.offsets[idx] || 0;
      rec.el.style.transform = `translate3d(0, ${y}px, 0)`;
    }
  }

  _findIndexAtOffset(px) {
    const n = this.items.length;
    if (n === 0) return 0;
    let lo = 0;
    let hi = n - 1;
    while (lo < hi) {
      const mid = (lo + hi + 1) >> 1;
      if (this.offsets[mid] <= px) lo = mid;
      else hi = mid - 1;
    }
    return lo;
  }

  _markProgrammatic(ms = 320) {
    this._progScrollUntil = performance.now() + ms;
  }

  _bindScroll() {
    const markUser = () => {
      this._userInteracting = true;
    };
    this.scrollEl.addEventListener("wheel", markUser, { passive: true });
    this.scrollEl.addEventListener("touchstart", markUser, { passive: true });
    this.scrollEl.addEventListener("pointerdown", markUser, { passive: true });

    this.scrollEl.addEventListener(
      "scroll",
      () => {
        this.scheduleRender();
        if (this._userInteracting && performance.now() > this._progScrollUntil) {
          this._userInteracting = false;
          if (this.autoFollow && this.activeIndex >= 0) {
            this.autoFollow = false;
            this.onFollowChange(false);
          }
        }
      },
      { passive: true }
    );
  }
}
