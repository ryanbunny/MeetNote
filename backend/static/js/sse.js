// Leader-elected multi-tab single-connection SSE client over BroadcastChannel("meetnote-sse").
// Ensures N open tabs share exactly ONE HTTP/1.1 EventSource("/api/events") so video Range streams never starve.

const CHANNEL_NAME = "meetnote-sse";
const HEARTBEAT_MS = 3000;
const LEADER_TIMEOUT_MS = 7500;

export const SSE_EVENTS = [
  "env.changed",
  "recording.state",
  "recording.meter",
  "mic.test",
  "meeting.upsert",
  "meeting.deleted",
  "meeting.progress",
  "summary.delta",
  "summary.done",
  "bookmark.changed",
  "action.changed",
  "settings.updated",
];

export class SharedSSEClient {
  constructor(url = "/api/events", { onEvent, onStatus } = {}) {
    this.url = url;
    this.onEvent = onEvent || (() => {});
    this.onStatus = onStatus || (() => {});

    this.tabId = `${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 8)}`;
    this.role = "init"; // "leader" | "follower"
    this.leaderId = null;
    this.lastLeaderSeen = 0;
    this.connected = false;
    this.es = null;
    this.channel = null;

    this._hbTimer = null;
    this._watchdogTimer = null;
    this._reconnectTimer = null;
    this._electTimer = null;
    this._backoffMs = 1000;
    this._closed = false;
    this._hasConnectedOnce = false;
  }

  start() {
    this._closed = false;
    if (typeof BroadcastChannel === "undefined") {
      this._becomeLeader();
      return;
    }

    this.channel = new BroadcastChannel(CHANNEL_NAME);
    this.channel.onmessage = (ev) => this._handleChannelMessage(ev.data);

    window.addEventListener("beforeunload", this._onBeforeUnload);
    window.addEventListener("pagehide", this._onBeforeUnload);

    // Ask if a leader is already alive
    this._post({ type: "hello", from: this.tabId });

    // Wait briefly for leader ack before self-promoting
    this._electTimer = setTimeout(() => {
      if (this._closed) return;
      if (this.role === "init") {
        this._becomeLeader();
      }
    }, 320);
  }

  stop() {
    this._closed = true;
    this._clearTimers();
    this._closeEventSource();
    if (this.role === "leader") {
      this._post({ type: "leader-bye", from: this.tabId });
    }
    window.removeEventListener("beforeunload", this._onBeforeUnload);
    window.removeEventListener("pagehide", this._onBeforeUnload);
    if (this.channel) {
      this.channel.close();
      this.channel = null;
    }
  }

  broadcastLocal(event, data) {
    this._post({ type: "local", event, data, from: this.tabId });
  }

  _onBeforeUnload = () => {
    if (this.role === "leader") {
      this._post({ type: "leader-bye", from: this.tabId });
    }
    this._closeEventSource();
  };

  _post(msg) {
    try {
      this.channel?.postMessage(msg);
    } catch {
      // channel already closed
    }
  }

  _clearTimers() {
    for (const key of ["_hbTimer", "_watchdogTimer", "_reconnectTimer", "_electTimer"]) {
      if (this[key]) {
        clearTimeout(this[key]);
        this[key] = null;
      }
    }
  }

  _handleChannelMessage(msg) {
    if (!msg || typeof msg !== "object" || msg.from === this.tabId) return;

    switch (msg.type) {
      case "hello":
        if (this.role === "leader") {
          this._post({
            type: "leader-ack",
            from: this.tabId,
            connected: this.connected,
          });
        }
        break;

      case "leader-ack":
      case "leader-hb":
        if (this.role === "leader") {
          // Deterministic tie-breaker if two tabs self-promoted simultaneously
          if (msg.from < this.tabId) {
            this._stepDownToFollower(msg.from, Boolean(msg.connected));
          } else {
            this._post({
              type: "leader-ack",
              from: this.tabId,
              connected: this.connected,
            });
          }
          return;
        }
        this.leaderId = msg.from;
        this.lastLeaderSeen = Date.now();
        if (this.role !== "follower") {
          this.role = "follower";
          if (this._electTimer) {
            clearTimeout(this._electTimer);
            this._electTimer = null;
          }
          this._scheduleWatchdog();
        }
        this._setConnected(Boolean(msg.connected));
        break;

      case "leader-bye":
        if (this.role === "follower" && msg.from === this.leaderId) {
          this.leaderId = null;
          this._scheduleElection(60 + Math.floor(Math.random() * 220));
        }
        break;

      case "sse-status":
        if (this.role === "follower") {
          this.lastLeaderSeen = Date.now();
          this._setConnected(Boolean(msg.connected));
        }
        break;

      case "sse-event":
        if (this.role === "follower") {
          this.lastLeaderSeen = Date.now();
          this.onEvent(msg.event, msg.data);
        }
        break;

      case "local":
        this.onEvent(msg.event, msg.data);
        break;
    }
  }

  _becomeLeader() {
    if (this._closed) return;
    this._clearTimers();
    this.role = "leader";
    this.leaderId = this.tabId;
    this._post({ type: "leader-ack", from: this.tabId, connected: this.connected });
    this._scheduleHeartbeat();
    this._openEventSource();
    this.onStatus({ connected: this.connected, role: this.role });
  }

  _stepDownToFollower(winnerId, winnerConnected) {
    this._clearTimers();
    this._closeEventSource();
    this.role = "follower";
    this.leaderId = winnerId;
    this.lastLeaderSeen = Date.now();
    this._setConnected(winnerConnected);
    this._scheduleWatchdog();
  }

  _scheduleHeartbeat() {
    if (this._closed || this.role !== "leader") return;
    this._hbTimer = setTimeout(() => {
      if (this._closed || this.role !== "leader") return;
      this._post({
        type: "leader-hb",
        from: this.tabId,
        connected: this.connected,
      });
      this._scheduleHeartbeat();
    }, HEARTBEAT_MS);
  }

  _scheduleWatchdog() {
    if (this._closed || this.role !== "follower") return;
    this._watchdogTimer = setTimeout(() => {
      if (this._closed || this.role !== "follower") return;
      if (Date.now() - this.lastLeaderSeen > LEADER_TIMEOUT_MS) {
        this.leaderId = null;
        this._scheduleElection(50 + Math.floor(Math.random() * 200));
        return;
      }
      this._scheduleWatchdog();
    }, 2500);
  }

  _scheduleElection(delayMs) {
    if (this._closed) return;
    if (this._electTimer) clearTimeout(this._electTimer);
    this.role = "init";
    this._post({ type: "hello", from: this.tabId });
    this._electTimer = setTimeout(() => {
      if (this._closed) return;
      if (this.role === "init") {
        this._becomeLeader();
      }
    }, delayMs);
  }

  _setConnected(next) {
    const changed = this.connected !== next;
    this.connected = next;
    if (next) {
      this._hasConnectedOnce = true;
    }
    if (changed || this.role === "leader") {
      this.onStatus({ connected: this.connected, role: this.role });
    }
    if (this.role === "leader" && changed) {
      this._post({ type: "sse-status", from: this.tabId, connected: this.connected });
    }
  }

  _closeEventSource() {
    if (this.es) {
      try {
        this.es.close();
      } catch {
        // ignore
      }
      this.es = null;
    }
  }

  _openEventSource() {
    if (this._closed || this.role !== "leader") return;
    this._closeEventSource();

    let es;
    try {
      es = new EventSource(this.url);
    } catch {
      this._scheduleReconnect();
      return;
    }
    this.es = es;

    es.onopen = () => {
      if (this.es !== es) return;
      const isReconnect = this._hasConnectedOnce && !this.connected;
      this._hasConnectedOnce = true;
      this._backoffMs = 1000;
      this._setConnected(true);
      if (isReconnect) {
        this._dispatch("sse.reconnected", { ts: Date.now() });
      }
    };

    es.onerror = () => {
      if (this.es !== es) return;
      this._setConnected(false);
      this._closeEventSource();
      this._scheduleReconnect();
    };

    for (const evName of SSE_EVENTS) {
      es.addEventListener(evName, (e) => {
        if (this.es !== es) return;
        const parsed = this._safeJson(e.data);
        if (parsed !== undefined) {
          this._dispatch(evName, parsed);
        }
      });
    }

    // Fallback for unnamed `data:` envelopes `{event, data}`
    es.onmessage = (e) => {
      if (this.es !== es) return;
      const parsed = this._safeJson(e.data);
      if (parsed && typeof parsed === "object" && typeof parsed.event === "string") {
        this._dispatch(parsed.event, parsed.data);
      }
    };
  }

  _scheduleReconnect() {
    if (this._closed || this.role !== "leader") return;
    if (this._reconnectTimer) clearTimeout(this._reconnectTimer);
    const delay = this._backoffMs;
    this._backoffMs = Math.min(15000, Math.round(this._backoffMs * 1.8));
    this._reconnectTimer = setTimeout(() => {
      this._reconnectTimer = null;
      this._openEventSource();
    }, delay);
  }

  _dispatch(event, data) {
    this.onEvent(event, data);
    if (this.role === "leader") {
      this._post({ type: "sse-event", from: this.tabId, event, data });
    }
  }

  _safeJson(raw) {
    if (typeof raw !== "string" || !raw.trim()) return undefined;
    try {
      return JSON.parse(raw);
    } catch {
      return raw;
    }
  }
}
