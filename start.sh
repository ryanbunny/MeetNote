#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "$0")" && pwd -P)"
cd "$ROOT_DIR"

export MEETNOTE_DATA_DIR="$ROOT_DIR/data"
export MEETNOTE_BACKEND_PORT="${MEETNOTE_BACKEND_PORT:-18965}"
export MEETNOTE_CONTROL_SOCK="${MEETNOTE_CONTROL_SOCK:-$ROOT_DIR/data/control.sock}"

umask 077
APP_BUNDLE="$ROOT_DIR/native/dist/MeetNote.app"
mkdir -p data/meetings data/logs
if [[ -n "$(lsof -tiTCP:"$MEETNOTE_BACKEND_PORT" -sTCP:LISTEN 2>/dev/null || true)" ]]; then
  echo "端口 $MEETNOTE_BACKEND_PORT 已被占用，请先关闭已有实例或更换端口。" >&2
  exit 1
fi
if [[ ! -x "$APP_BUNDLE/Contents/MacOS/MeetNoteBar" ]]; then
  "$ROOT_DIR/native/build_native.sh"
fi
uv sync --locked

# Rotate backend log (> 5 MB) to avoid unbounded growth
LOG_FILE="$ROOT_DIR/data/logs/backend.log"
if [[ -f "$LOG_FILE" ]]; then
  LOG_SIZE="$(stat -f%z "$LOG_FILE" 2>/dev/null || echo 0)"
  if [[ "$LOG_SIZE" -gt 5242880 ]]; then
    mv -f "$LOG_FILE.1" "$LOG_FILE.2" 2>/dev/null || true
    mv -f "$LOG_FILE" "$LOG_FILE.1"
  fi
fi

# Launch local FastAPI backend in background
nohup "$ROOT_DIR/.venv/bin/uvicorn" backend.app:app \
  --host 127.0.0.1 \
  --port "${MEETNOTE_BACKEND_PORT}" \
  < /dev/null >> "$LOG_FILE" 2>&1 &
BACKEND_PID=$!
echo "$BACKEND_PID" > "$ROOT_DIR/data/backend.pid"

# Wait for readiness: verify BOTH our newly launched PID is alive AND our API responds
READY=0
for _ in $(seq 1 40); do
  if ! kill -0 "$BACKEND_PID" 2>/dev/null; then
    echo "❌ MeetNote 后端进程提前退出 (PID ${BACKEND_PID})，请检查 ${LOG_FILE}"
    rm -f "$ROOT_DIR/data/backend.pid"
    exit 1
  fi
  if curl -sf --noproxy '*' "http://127.0.0.1:${MEETNOTE_BACKEND_PORT}/api/settings" 2>/dev/null | grep -q "aliyun_asr_model"; then
    READY=1
    break
  fi
  sleep 0.25
done
if [[ "$READY" -ne 1 ]]; then
  echo "❌ MeetNote 后端启动超时，请检查 ${LOG_FILE}"
  kill -TERM "$BACKEND_PID" 2>/dev/null || true
  rm -f "$ROOT_DIR/data/backend.pid"
  exit 1
fi

# Launch the menu bar app built from this checkout
open -g \
  --env "MEETNOTE_BACKEND_URL=http://127.0.0.1:${MEETNOTE_BACKEND_PORT}" \
  --env "MEETNOTE_CONTROL_SOCK=${MEETNOTE_CONTROL_SOCK}" \
  --env "MEETNOTE_MEETINGS_DIR=${ROOT_DIR}/data/meetings" \
  --env "MEETNOTE_WORKSPACE_DIR=${ROOT_DIR}" \
  "$APP_BUNDLE"

UDS_READY=0
for _ in $(seq 1 30); do
  if [[ -S "${MEETNOTE_CONTROL_SOCK}" ]] && curl -sf --noproxy '*' --unix-socket "${MEETNOTE_CONTROL_SOCK}" "http://meetnote.local/health" 2>/dev/null | grep -q '"ok"'; then
    UDS_READY=1
    break
  fi
  sleep 0.2
done

echo "✅ MeetNote v1.0.0 已启动："
if [[ "$UDS_READY" -eq 1 ]]; then
  echo "   - 顶部菜单栏：已联机（${APP_BUNDLE}，UDS ${MEETNOTE_CONTROL_SOCK}，权限 0600）"
else
  echo "   - 顶部菜单栏：正在初始化（${APP_BUNDLE}，如首次弹窗请求权限请授权）"
fi
echo "   - 网页工作台：http://127.0.0.1:${MEETNOTE_BACKEND_PORT}"
echo "   - 后端日志：  ${LOG_FILE}"
echo "   - 停止服务：  ./stop.sh"

if [[ "${1:-}" == "--open" ]]; then
  open "http://127.0.0.1:${MEETNOTE_BACKEND_PORT}"
fi
