// High-DPI Canvas multi-speaker swimlane timeline with bookmark pins, drag-scrub & live hover preview.

import {
  escapeHtml,
  findSegmentIndexAtMs,
  fmtDuration,
  resolveCssColor,
  speakerColorIndex,
  speakerColorVar,
} from "./store.js";

const LABEL_COL_W = 88;
const RIGHT_PAD = 12;
const TOP_TRACK_H = 26;
const LANE_H = 20;
const BOTTOM_PAD = 10;
const MAX_LANES = 6;
const EDGE_HIT_SLOP = 10;

const BOOKMARK_KIND_META = {
  highlight: { label: "重点", token: "--warn" },
  todo: { label: "待办", token: "--accent" },
  question: { label: "疑问", token: "--spk-3" },
};

export class SwimlaneTimeline {
  constructor({ canvas, tooltipEl, onSeek, onScrubStart, onScrub, onScrubEnd, onSpeakerToggle, onBookmarkHover }) {
    this.canvas = canvas;
    this.ctx = canvas.getContext("2d");
    this.tooltipEl = tooltipEl;
    this.onSeek = onSeek || (() => {});
    this.onScrubStart = onScrubStart || null;
    this.onScrub = onScrub || null;
    this.onScrubEnd = onScrubEnd || null;
    this.onSpeakerToggle = onSpeakerToggle || (() => {});
    this.onBookmarkHover = onBookmarkHover || (() => {});

    this.durationSec = 1;
    this.segments = [];
    this.bookmarks = [];
    this.lanes = [];
    this.laneMap = new Map();
    this.activeFilter = "all";

    this.playheadSec = 0;
    this.hoverX = null;
    this.hoverLaneIdx = -1;
    this.dragging = false;

    this._width = 600;
    this._height = 56;
    this._raf = 0;

    this._bindEvents();
    this._ro = new ResizeObserver(() => this.resizeAndDraw());
    this._ro.observe(this.canvas.parentElement || this.canvas);
    this._themeMo = new MutationObserver(() => this.refreshTheme());
    this._themeMo.observe(document.documentElement, {
      attributes: true,
      attributeFilter: ["data-theme"],
    });
  }

  destroy() {
    this._ro.disconnect();
    this._themeMo?.disconnect();
    if (this._raf) cancelAnimationFrame(this._raf);
  }

  setData({ durationSec = 0, speakerStats = [], segments = [], bookmarks = [], activeFilter = "all" }) {
    this.segments = segments || [];
    this.bookmarks = bookmarks || [];
    this.activeFilter = activeFilter || "all";

    const maxSegSec = this.segments.length ? (this.segments[this.segments.length - 1].end_ms || 0) / 1000 : 0;
    const maxBmSec = this.bookmarks.reduce((m, b) => Math.max(m, (b.timestamp_ms || 0) / 1000), 0);
    this.durationSec = Math.max(1, Number(durationSec) || 0, maxSegSec, maxBmSec);

    // Sort speakers by speaking duration desc, cap at MAX_LANES
    const sorted = [...(speakerStats || [])].sort((a, b) => (b.duration_ms || 0) - (a.duration_ms || 0));
    this.lanes = [];
    this.laneMap.clear();

    if (sorted.length <= MAX_LANES) {
      sorted.forEach((s, idx) => {
        this.lanes.push({
          id: s.speaker_id,
          name: s.display_name || s.speaker_id,
          colorIdx: speakerColorIndex(s.speaker_id),
          isOther: false,
        });
        this.laneMap.set(s.speaker_id, idx);
      });
    } else {
      const head = sorted.slice(0, MAX_LANES - 1);
      head.forEach((s, idx) => {
        this.lanes.push({
          id: s.speaker_id,
          name: s.display_name || s.speaker_id,
          colorIdx: speakerColorIndex(s.speaker_id),
          isOther: false,
        });
        this.laneMap.set(s.speaker_id, idx);
      });
      const otherIdx = this.lanes.length;
      this.lanes.push({
        id: "__other__",
        name: `其他 ${sorted.length - head.length} 人`,
        colorIdx: -1,
        isOther: true,
      });
      sorted.slice(MAX_LANES - 1).forEach((s) => this.laneMap.set(s.speaker_id, otherIdx));
    }

    this.resizeAndDraw();
  }

  setPlayhead(sec) {
    if (this.dragging) return;
    const next = Math.max(0, Math.min(this.durationSec, Number(sec) || 0));
    if (Math.abs(next - this.playheadSec) < 0.04) return;
    this.playheadSec = next;
    this.scheduleDraw();
  }

  setFilter(speakerId) {
    this.activeFilter = speakerId || "all";
    this.scheduleDraw();
  }

  refreshTheme() {
    this.scheduleDraw();
  }

  resizeAndDraw() {
    const host = this.canvas.parentElement;
    const rectW = host ? host.clientWidth : this.canvas.clientWidth;
    if (!rectW || rectW < 40) return;

    const lanesH = this.lanes.length > 0 ? this.lanes.length * LANE_H : 12;
    this._width = Math.floor(rectW);
    this._height = TOP_TRACK_H + lanesH + BOTTOM_PAD;

    const dpr = Math.min(window.devicePixelRatio || 1, 2);
    this.canvas.width = Math.round(this._width * dpr);
    this.canvas.height = Math.round(this._height * dpr);
    this.canvas.style.width = `${this._width}px`;
    this.canvas.style.height = `${this._height}px`;
    this.ctx.setTransform(dpr, 0, 0, dpr, 0, 0);

    this.draw();
  }

  scheduleDraw() {
    if (this._raf) return;
    this._raf = requestAnimationFrame(() => {
      this._raf = 0;
      this.draw();
    });
  }

  _trackGeometry() {
    const hasLabels = this.lanes.length > 0;
    const x0 = hasLabels ? LABEL_COL_W : 12;
    const w = Math.max(40, this._width - x0 - RIGHT_PAD);
    return { x0, w, hasLabels };
  }

  _secToX(sec) {
    const { x0, w } = this._trackGeometry();
    return x0 + (Math.max(0, Math.min(this.durationSec, sec)) / this.durationSec) * w;
  }

  _xToSec(x) {
    const { x0, w } = this._trackGeometry();
    const ratio = Math.max(0, Math.min(1, (x - x0) / w));
    return ratio * this.durationSec;
  }

  draw() {
    const ctx = this.ctx;
    if (!ctx) return;

    const W = this._width;
    const H = this._height;
    ctx.clearRect(0, 0, W, H);

    const { x0, w, hasLabels } = this._trackGeometry();

    const cTrackBg = resolveCssColor("--timeline-track") || "rgba(128,128,128,0.14)";
    const cBorder = resolveCssColor("--border-hairline") || "rgba(128,128,128,0.16)";
    const cTextSec = resolveCssColor("--text-secondary") || "gray";
    const cTextTer = resolveCssColor("--text-tertiary") || "gray";
    const cAccent = resolveCssColor("--accent") || "blue";
    const cSurface = resolveCssColor("--bg-surface") || "white";
    const cHoverLane = resolveCssColor("--bg-hover") || "rgba(128,128,128,0.08)";
    const cOther = resolveCssColor("--timeline-other") || cTextTer;

    const spkColors = [];
    for (let i = 0; i < 8; i++) {
      spkColors.push(resolveCssColor(`--spk-${i}`) || cAccent);
    }
    const laneColor = (lane) => (lane.isOther ? cOther : spkColors[lane.colorIdx] || cAccent);

    // 1. Top scrub ruler track
    const barY = 12;
    const barH = 5;
    this._roundRect(ctx, x0, barY, w, barH, 2.5);
    ctx.fillStyle = cTrackBg;
    ctx.fill();

    // Played progress fill
    const playX = this._secToX(this.playheadSec);
    if (playX > x0 + 1) {
      this._roundRect(ctx, x0, barY, playX - x0, barH, 2.5);
      ctx.fillStyle = cAccent;
      ctx.fill();
    }

    // Subtle time ticks on left & right of top track
    ctx.font = '500 10px ui-monospace, SFMono-Regular, Menlo, monospace';
    ctx.textBaseline = "middle";
    if (hasLabels) {
      ctx.fillStyle = cTextTer;
      ctx.textAlign = "left";
      ctx.fillText("时间轴", 8, barY + 2.5);
    } else {
      ctx.fillStyle = cTextTer;
      ctx.textAlign = "left";
      ctx.fillText("00:00", x0, barY + 17);
      ctx.textAlign = "right";
      ctx.fillText(fmtDuration(this.durationSec), x0 + w, barY + 17);
    }

    // 2. Speaker swimlanes
    for (let i = 0; i < this.lanes.length; i++) {
      const lane = this.lanes[i];
      const y = TOP_TRACK_H + i * LANE_H;
      const isDimmed = this.activeFilter !== "all" && this.activeFilter !== lane.id;

      if (this.hoverLaneIdx === i) {
        ctx.fillStyle = cHoverLane;
        this._roundRect(ctx, 2, y, W - 4, LANE_H - 2, 5);
        ctx.fill();
      }

      // Lane hairline separator
      ctx.strokeStyle = cBorder;
      ctx.lineWidth = 0.5;
      ctx.beginPath();
      ctx.moveTo(x0, y + LANE_H - 1);
      ctx.lineTo(x0 + w, y + LANE_H - 1);
      ctx.stroke();

      // Speaker color dot + truncated name
      ctx.save();
      ctx.globalAlpha = isDimmed ? 0.42 : 1;
      ctx.fillStyle = laneColor(lane);
      ctx.beginPath();
      ctx.arc(11, y + LANE_H / 2 - 0.5, 3.2, 0, Math.PI * 2);
      ctx.fill();

      ctx.fillStyle = this.activeFilter === lane.id ? cAccent : cTextSec;
      ctx.font = `${this.activeFilter === lane.id ? "600" : "500"} 11px -apple-system, BlinkMacSystemFont, "PingFang SC", "Segoe UI", "Microsoft YaHei", sans-serif`;
      ctx.textAlign = "left";
      ctx.textBaseline = "middle";
      const label = lane.name.length > 5 ? `${lane.name.slice(0, 5)}…` : lane.name;
      ctx.fillText(label, 19, y + LANE_H / 2);
      ctx.restore();
    }

    // 3. Draw segment blocks inside swimlanes
    for (let i = 0; i < this.segments.length; i++) {
      const seg = this.segments[i];
      const laneIdx = this.laneMap.get(seg.speaker_id);
      if (laneIdx === undefined) continue;

      const lane = this.lanes[laneIdx];
      const sx = this._secToX((seg.begin_ms || 0) / 1000);
      const ex = this._secToX((seg.end_ms || seg.begin_ms || 0) / 1000);
      const bw = Math.max(2, ex - sx);
      const by = TOP_TRACK_H + laneIdx * LANE_H + 4;
      const bh = LANE_H - 9;

      const isDimmed = this.activeFilter !== "all" && this.activeFilter !== seg.speaker_id;
      ctx.fillStyle = laneColor(lane);
      ctx.globalAlpha = isDimmed ? 0.2 : 0.84;
      this._roundRect(ctx, sx, by, bw, bh, 2.5);
      ctx.fill();
    }
    ctx.globalAlpha = 1;

    // 4. Bookmark diamond pins on top track
    for (const bm of this.bookmarks) {
      const bx = this._secToX((bm.timestamp_ms || 0) / 1000);
      const meta = BOOKMARK_KIND_META[bm.kind] || BOOKMARK_KIND_META.highlight;
      const pinColor = resolveCssColor(meta.token) || cAccent;

      // Vertical thin pin guide
      ctx.save();
      ctx.strokeStyle = pinColor;
      ctx.globalAlpha = 0.28;
      ctx.lineWidth = 1;
      ctx.setLineDash([2, 2]);
      ctx.beginPath();
      ctx.moveTo(bx, barY + 6);
      ctx.lineTo(bx, H - 6);
      ctx.stroke();
      ctx.restore();

      // Diamond marker
      ctx.save();
      ctx.translate(bx, barY + 2.5);
      ctx.rotate(Math.PI / 4);
      ctx.fillStyle = pinColor;
      ctx.strokeStyle = cSurface;
      ctx.lineWidth = 1.4;
      ctx.fillRect(-4, -4, 8, 8);
      ctx.strokeRect(-4, -4, 8, 8);
      ctx.restore();
    }

    // 5. Hover vertical crosshair
    if (this.hoverX !== null && this.hoverX >= x0 && this.hoverX <= x0 + w) {
      ctx.save();
      ctx.strokeStyle = cTextTer;
      ctx.lineWidth = 1;
      ctx.globalAlpha = 0.55;
      ctx.beginPath();
      ctx.moveTo(this.hoverX, 4);
      ctx.lineTo(this.hoverX, H - 4);
      ctx.stroke();
      ctx.restore();
    }

    // 6. Active Playhead needle + handle
    const needleEndY = hasLabels ? H - 4 : barY + barH + 5;
    ctx.save();
    ctx.strokeStyle = cAccent;
    ctx.lineWidth = 1.6;
    ctx.beginPath();
    ctx.moveTo(playX, 6);
    ctx.lineTo(playX, needleEndY);
    ctx.stroke();

    ctx.fillStyle = cAccent;
    ctx.strokeStyle = cSurface;
    ctx.lineWidth = 2;
    ctx.beginPath();
    ctx.arc(playX, barY + 2.5, 5, 0, Math.PI * 2);
    ctx.fill();
    ctx.stroke();
    ctx.restore();
  }

  _roundRect(ctx, x, y, w, h, r) {
    const rr = Math.min(r, w / 2, h / 2);
    ctx.beginPath();
    ctx.moveTo(x + rr, y);
    ctx.arcTo(x + w, y, x + w, y + h, rr);
    ctx.arcTo(x + w, y + h, x, y + h, rr);
    ctx.arcTo(x, y + h, x, y, rr);
    ctx.arcTo(x, y, x + w, y, rr);
    ctx.closePath();
  }

  _bindEvents() {
    const getPos = (e) => {
      const rect = this.canvas.getBoundingClientRect();
      return { x: e.clientX - rect.left, y: e.clientY - rect.top, rect };
    };

    const isTrackHit = (x, y, x0, w, hasLabels) => {
      if (x < x0 - EDGE_HIT_SLOP || x > x0 + w + EDGE_HIT_SLOP) return false;
      if (!hasLabels || y < TOP_TRACK_H || x >= x0) return true;
      // Within left slop band [x0 - 10, x0) inside swimlane rows: capture playhead needle grabs
      const playX = this._secToX(this.playheadSec);
      return Math.abs(x - playX) <= EDGE_HIT_SLOP;
    };

    this.canvas.addEventListener("pointermove", (e) => {
      const { x, y } = getPos(e);
      const { x0, w, hasLabels } = this._trackGeometry();

      // While dragging, clamp x to [x0, x0 + w] so scrubbing to 00:00 or end never stalls!
      if (this.dragging) {
        const clampedX = Math.max(x0, Math.min(x0 + w, x));
        const sec = this._xToSec(x);
        this.canvas.style.cursor = "grabbing";
        this.hoverX = clampedX;
        this.hoverLaneIdx = -1;
        this.playheadSec = sec;
        if (this.onScrub) {
          this.onScrub(sec);
        } else {
          this.onSeek(sec, false);
        }
        this._showTooltip(clampedX, sec);
        this.scheduleDraw();
        return;
      }

      // Determine hovered lane
      if (y >= TOP_TRACK_H && y < TOP_TRACK_H + this.lanes.length * LANE_H) {
        this.hoverLaneIdx = Math.floor((y - TOP_TRACK_H) / LANE_H);
      } else {
        this.hoverLaneIdx = -1;
      }

      if (isTrackHit(x, y, x0, w, hasLabels)) {
        const clampedX = Math.max(x0, Math.min(x0 + w, x));
        this.canvas.style.cursor = "pointer";
        this.hoverX = clampedX;
        const sec = this._xToSec(x);
        this._showTooltip(clampedX, sec);
      } else if (hasLabels && x < x0 && this.hoverLaneIdx >= 0) {
        this.canvas.style.cursor = "pointer";
        this.hoverX = null;
        this._hideTooltip();
      } else {
        this.canvas.style.cursor = "default";
        this.hoverX = null;
        this._hideTooltip();
      }
      this.scheduleDraw();
    });

    this.canvas.addEventListener("pointerdown", (e) => {
      if (e.button !== 0) return;
      const { x, y } = getPos(e);
      const { x0, w, hasLabels } = this._trackGeometry();

      if (isTrackHit(x, y, x0, w, hasLabels)) {
        e.preventDefault();
        this.dragging = true;
        try {
          this.canvas.setPointerCapture(e.pointerId);
        } catch {
          // ignore
        }
        const clampedX = Math.max(x0, Math.min(x0 + w, x));
        const sec = this._xToSec(x);
        this.playheadSec = sec;
        this.hoverX = clampedX;
        this.canvas.style.cursor = "grabbing";
        this._showTooltip(clampedX, sec);
        if (this.onScrubStart) {
          this.onScrubStart(sec);
        } else {
          this.onSeek(sec, false);
        }
        this.scheduleDraw();
        return;
      }

      // Click speaker label column to toggle filter
      if (hasLabels && x < x0 && y >= TOP_TRACK_H) {
        const laneIdx = Math.floor((y - TOP_TRACK_H) / LANE_H);
        const lane = this.lanes[laneIdx];
        if (lane && !lane.isOther) {
          this.onSpeakerToggle(lane.id);
        }
      }
    });

    const endDrag = (e) => {
      if (!this.dragging) return;
      let finalSec = this.playheadSec;
      if (e && Number.isFinite(e.clientX)) {
        const { x } = getPos(e);
        finalSec = this._xToSec(x);
      }
      this.playheadSec = finalSec;
      this.dragging = false;
      this.canvas.style.cursor = "pointer";
      try {
        if (e && e.pointerId !== undefined) {
          this.canvas.releasePointerCapture(e.pointerId);
        }
      } catch {
        // ignore
      }
      if (this.onScrubEnd) {
        this.onScrubEnd(finalSec);
      } else {
        this.onSeek(finalSec, false);
      }
      this.scheduleDraw();
    };

    this.canvas.addEventListener("pointerup", endDrag);
    this.canvas.addEventListener("pointercancel", endDrag);
    this.canvas.addEventListener("pointerleave", () => {
      if (!this.dragging) {
        this.hoverX = null;
        this.hoverLaneIdx = -1;
        this._hideTooltip();
        this.scheduleDraw();
      }
    });
  }

  _showTooltip(x, sec) {
    if (!this.tooltipEl) return;
    const ms = sec * 1000;

    // Check nearby bookmark within ~10px
    let hitBm = null;
    for (const bm of this.bookmarks) {
      const bx = this._secToX((bm.timestamp_ms || 0) / 1000);
      if (Math.abs(bx - x) <= 10) {
        hitBm = bm;
        break;
      }
    }

    const segIdx = findSegmentIndexAtMs(this.segments, ms);
    const seg = segIdx >= 0 ? this.segments[segIdx] : null;

    let html = `<div class="tl-tip-head"><span class="mono">${fmtDuration(sec)}</span>`;
    if (seg) {
      html += `<span class="tl-tip-spk"><i class="spk-dot-sm" style="background:${speakerColorVar(seg.speaker_id)}"></i>${escapeHtml(seg.speaker_name)}</span>`;
    }
    html += `</div>`;

    if (hitBm) {
      const meta = BOOKMARK_KIND_META[hitBm.kind] || BOOKMARK_KIND_META.highlight;
      html += `<div class="tl-tip-bm"><span>${escapeHtml(meta.label)}</span> ${escapeHtml(hitBm.note || "已标记书签")}</div>`;
    }
    if (seg && seg.text) {
      const snippet = seg.text.length > 88 ? `${seg.text.slice(0, 88)}…` : seg.text;
      html += `<div class="tl-tip-text">${escapeHtml(snippet)}</div>`;
    }

    this.tooltipEl.innerHTML = html;
    this.tooltipEl.classList.remove("hidden");

    // Smart clamp inside timeline container
    const tipW = this.tooltipEl.offsetWidth || 220;
    const clampedX = Math.max(tipW / 2 + 8, Math.min(this._width - tipW / 2 - 8, x));
    this.tooltipEl.style.left = `${clampedX}px`;
  }

  _hideTooltip() {
    this.tooltipEl?.classList.add("hidden");
  }
}
