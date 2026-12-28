#!/usr/bin/env bash
# lyra-camera.sh — 监控存储子服务（go2rtc 拉流 + ffmpeg 分段录制）启停
#
# 用法: lyra-camera.sh start|stop|status
# 实际干活的是 lyra-camera-agent.py：它读各用户的 camera.json 生成 go2rtc 配置、
# 管理每个镜头的 ffmpeg 录制进程，并写 camera/status.json 给控制台。
set -uo pipefail

APP_DIR="${TRIM_APPDEST:-/usr/local/apps/@appcenter/mike-hyper}"
VAR_DIR="${TRIM_PKGVAR:-/var/apps/mike-hyper/var}"
LOG_DIR="${MH_LOG_DIR:-${VAR_DIR}/logs}"
STATE_DIR="${VAR_DIR}/camera"
PIDFILE="${STATE_DIR}/agent.pid"
AGENT="${APP_DIR}/tools/lyra-camera-agent.py"
LOG="${LOG_DIR}/camera.log"
PYTHON_BIN="${MH_PYTHON_BIN:-/var/apps/python312/target/bin/python3}"
[ -x "$PYTHON_BIN" ] || PYTHON_BIN="$(command -v python3 2>/dev/null || true)"

mkdir -p "$STATE_DIR" "$LOG_DIR" 2>/dev/null || true

alive() {
  [ -f "$PIDFILE" ] || return 1
  local pid; pid="$(cat "$PIDFILE" 2>/dev/null | tr -d '[:space:]')"
  [ -n "$pid" ] || return 1
  kill -0 "$pid" 2>/dev/null || return 1
  tr '\0' ' ' < "/proc/${pid}/cmdline" 2>/dev/null | grep -qF "lyra-camera-agent.py" || return 1
  return 0
}

case "${1:-status}" in
  start)
    if alive; then echo "camera agent 已在运行 pid=$(cat "$PIDFILE")"; exit 0; fi
    [ -n "$PYTHON_BIN" ] || { echo "找不到 python3" >&2; exit 1; }
    [ -f "$AGENT" ] || { echo "缺少 ${AGENT}" >&2; exit 1; }
    nohup "$PYTHON_BIN" "$AGENT" >> "$LOG" 2>&1 &
    echo $! > "$PIDFILE"
    sleep 1
    if alive; then echo "camera agent 已启动 pid=$(cat "$PIDFILE")"; exit 0; fi
    echo "camera agent 启动失败（看 ${LOG}）" >&2
    exit 1
    ;;
  stop)
    if ! alive; then echo "camera agent 未运行"; exit 0; fi
    local_pid="$(cat "$PIDFILE" 2>/dev/null | tr -d '[:space:]')"
    kill "$local_pid" 2>/dev/null || true
    for _ in $(seq 1 15); do
      kill -0 "$local_pid" 2>/dev/null || break
      sleep 0.4
    done
    kill -0 "$local_pid" 2>/dev/null && kill -KILL "$local_pid" 2>/dev/null || true
    rm -f "$PIDFILE"
    echo "camera agent 已停止"
    ;;
  status)
    if alive; then echo "camera agent 运行中 pid=$(cat "$PIDFILE")"; exit 0; fi
    echo "camera agent 未运行"
    exit 3
    ;;
  *)
    echo "用法: $0 start|stop|status" >&2
    exit 2
    ;;
esac
