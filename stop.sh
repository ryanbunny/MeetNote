#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "$0")" && pwd -P)"
MEETNOTE_BACKEND_PORT="${MEETNOTE_BACKEND_PORT:-18965}"
MEETNOTE_CONTROL_SOCK="${MEETNOTE_CONTROL_SOCK:-$ROOT_DIR/data/control.sock}"

PID_FILE="$ROOT_DIR/data/backend.pid"
PID="$(cat "$PID_FILE" 2>/dev/null || true)"
if [[ ! "$PID" =~ ^[1-9][0-9]*$ ]] ||
   [[ "$(ps -p "$PID" -o command= 2>/dev/null || true)" != *"backend.app:app"* ]] ||
   ! lsof -a -p "$PID" -d cwd -Fn 2>/dev/null | grep -Fqx "n$ROOT_DIR"; then
  echo "未找到本目录启动的后端，未停止其他实例。" >&2
  exit 1
fi
if ! lsof -a -p "$PID" -iTCP:"$MEETNOTE_BACKEND_PORT" -sTCP:LISTEN -t >/dev/null; then
  echo "后端端口不匹配，请检查 MEETNOTE_BACKEND_PORT。" >&2
  exit 1
fi

wait_pid_exit() {
  local pid="$1"
  for _ in $(seq 1 50); do
    if ! kill -0 "$pid" 2>/dev/null; then
      return 0
    fi
    sleep 0.1
  done
  return 1
}

# 1. If a recording is active, gracefully stop & flush media before shutting down!
if curl -sf --noproxy '*' "http://127.0.0.1:${MEETNOTE_BACKEND_PORT}/api/recordings/status" 2>/dev/null | grep -q '"isRecording":[[:space:]]*true'; then
  echo "检测到正在录制，正在优雅停止并封存双轨音视频..."
  curl -sf --noproxy '*' -X POST --max-time 20 "http://127.0.0.1:${MEETNOTE_BACKEND_PORT}/api/recordings/stop" >/dev/null
  sleep 0.5
elif [[ -S "${MEETNOTE_CONTROL_SOCK}" ]] && curl -sf --noproxy '*' --unix-socket "${MEETNOTE_CONTROL_SOCK}" "http://meetnote.local/status" 2>/dev/null | grep -q '"isRecording":[[:space:]]*true'; then
  echo "检测到菜单栏正在录制，正在通过 UDS 优雅停录刷盘..."
  curl -sf --noproxy '*' --unix-socket "${MEETNOTE_CONTROL_SOCK}" -X POST --max-time 20 "http://meetnote.local/stop" >/dev/null
  sleep 0.5
fi

if [[ -S "$MEETNOTE_CONTROL_SOCK" ]]; then
  curl -sf --noproxy '*' --unix-socket "$MEETNOTE_CONTROL_SOCK" -X POST --max-time 5 "http://meetnote.local/shutdown" >/dev/null
fi
if kill -0 "$PID" 2>/dev/null; then
  kill -TERM "$PID"
  if ! wait_pid_exit "$PID"; then
    echo "后端仍在退出中，请检查本地日志。" >&2
    exit 1
  fi
fi
rm -f "$PID_FILE"
echo "MeetNote 已停止"
