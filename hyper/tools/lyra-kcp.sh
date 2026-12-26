#!/usr/bin/env bash
# lyra-kcp.sh — 自研 Lyra 接入子服务（KCP 握手 + 共用广播模块）
#
# 模块划分（按用户约定：广播共用，其余按功能分模块）：
#   - 广播（mdns_advertiser.py）：共用模块，随本子服务一起拉起/停止，同生命周期。
#     用与 KCP 相同的私有身份发 _lyra-mdns（实例 b5b0b9c0，device_type=20），手机无感。
#   - KCP 握手（native_udp_server.py）：本子服务主进程，监听 KCP 端口（默认 49520）。
#   - SMB 文件服务：独立子服务 tools/lyra-smb.sh。
#
# 两个进程都以 mike-hyper 用户运行（私有身份 0700/600 仅其可读），PID/日志走 VAR_DIR。
# 凭证不进日志、不回显。
#
# 用法: lyra-kcp.sh start|stop|status
set -uo pipefail

SELF_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APP_DIR="${TRIM_APPDEST:-/usr/local/apps/@appcenter/mike-hyper}"
VAR_DIR="${TRIM_PKGVAR:-/var/apps/mike-hyper/var}"
PROTO="${APP_DIR}/lyra-protocol"
PYLIBS="${APP_DIR}/pylibs"
IDENTITY="${VAR_DIR}/lyra-identity"
PY_BIN="/usr/local/bin/python3.12"
[ -x "$PY_BIN" ] || PY_BIN="/var/apps/python312/target/bin/python3"
RUN_USER="${LYRA_RUN_USER:-mike-hyper}"

KCP_PORT="${LYRA_KCP_PORT:-49520}"
# 不给就用本机 LAN：不要写死开发机网段
_lan_ip() { hostname -I 2>/dev/null | awk '{print $1}'; }
KCP_HOST="${LYRA_KCP_HOST:-$(_lan_ip)}"
[ -n "$KCP_HOST" ] || KCP_HOST="127.0.0.1"
STORAGE_CONFIG="${LYRA_STORAGE_CONFIG:-${VAR_DIR}/lyra-storage.json}"
STORAGE_ARGS=()
# 不传 --storage-config 时 dfs_runtime 不 ready，手机请求 DistributedFile 会被
# 直接拒（ValueError: DFS is unavailable or at capacity）。缺配置改为显式报错，
# 不再静默降级（LYRA_ALLOW_NO_STORAGE=1 恢复旧行为，仅妙播场景）。
if [ ! -f "$STORAGE_CONFIG" ]; then
  if [ "${LYRA_ALLOW_NO_STORAGE:-0}" = "1" ]; then
    echo "警告：缺少 $STORAGE_CONFIG，DFS 将以不可用状态启动（仅妙播场景）"
  else
    echo "错误：缺少 storage 配置 $STORAGE_CONFIG（文件管理器/备份都不可用）" >&2
    echo "      初始化：python3 \"${SELF_DIR}/lyra-storage-init.py\" --storage-json \"$STORAGE_CONFIG\" --local-root <共享目录> --uid <小米数字UID>" >&2
    exit 1
  fi
else
  # --account-storage 是开关（store_true）：accountKey 由运行时按身份目录推导
  STORAGE_ARGS=(--storage-config "$STORAGE_CONFIG" --account-storage)
  # 文件共享广播名与妙播/设置页同名：把 device-name 写进运行时读取的 settings 文件
  SETTINGS_FILE="${VAR_DIR}/lyra-settings.json"
  DN="$(cat "${VAR_DIR}/device-name" 2>/dev/null | tr -d '\r\n')"
  if [ -n "$DN" ]; then
    python3 - "$SETTINGS_FILE" "$DN" <<'PYEOF' 2>/dev/null || :
import json, os, sys
path, name = sys.argv[1], sys.argv[2]
tmp = path + '.tmp'
with open(tmp, 'w', encoding='utf-8') as f:
    json.dump({'settings': {'displayName': name}}, f, ensure_ascii=False)
os.chmod(tmp, 0o600)
os.replace(tmp, path)
PYEOF
    STORAGE_ARGS+=(--settings-file "$SETTINGS_FILE")
  fi
fi
LINK_MEDIUM="${LYRA_LINK_MEDIUM:-128}"
PIDFILE="${VAR_DIR}/lyra-kcp.pid"
PID_ADV="${VAR_DIR}/lyra-mdns.pid"
LOG_DIR="${LYRA_LOG_DIR:-${VAR_DIR}}"
LOG="${LOG_DIR}/lyra-kcp.log"
LOG_ADV="${MH_LOG_DIR:-${VAR_DIR}}/lyra-mdns.log"

mkdir -p "$VAR_DIR"
# 降权到指定用户执行；setpriv 会 exec 目标程序（PID 不变），$! 即为真实进程 PID。
# 三种启动身份都支持：root（setpriv 降权）/ 目标用户自己（直接跑，零特权）/ 其他用户（sudo 兜底）。
RUN_UID="$(id -u "$RUN_USER" 2>/dev/null)"; RUN_GID="$(id -g "$RUN_USER" 2>/dev/null)"
if [ "$(id -u)" = "0" ]; then
  PRIV=(setpriv --reuid="$RUN_UID" --regid="$RUN_GID" --init-groups)
elif [ "$(id -un 2>/dev/null)" = "$RUN_USER" ]; then
  PRIV=()
else
  PRIV=(sudo -n -u "$RUN_USER" --)
fi
alive_pid() {
  local pf="$1" marker="$2" pid
  [ -f "$pf" ] || return 1
  pid="$(cat "$pf" 2>/dev/null | tr -d '[:space:]')"
  [ -n "$pid" ] || return 1
  kill -0 "$pid" 2>/dev/null || return 1
  tr '\0' ' ' < "/proc/${pid}/cmdline" 2>/dev/null | grep -qF "$marker" || return 1
}
alive() { alive_pid "$PIDFILE" "native_udp_server.py"; }
adv_alive() { alive_pid "$PID_ADV" "mdns_advertiser.py"; }

case "${1:-status}" in
  start)
    if alive && adv_alive; then
      echo "lyra-kcp 已在运行 kcp=$(cat "$PIDFILE") mdns=$(cat "$PID_ADV")"; exit 0
    fi
    [ -d "$PROTO" ] || { echo "缺少协议栈目录 $PROTO" >&2; exit 1; }
    [ -d "$IDENTITY" ] || { echo "缺少身份目录 $IDENTITY" >&2; exit 1; }
    [ -x "$PY_BIN" ] || { echo "找不到 python3.12" >&2; exit 1; }
    # 先拉起私有 smbd 子服务（dfs_runtime 启动即探活，smbd 晚起会导致 ready=false）
    if [ -f "$STORAGE_CONFIG" ] && [ -x "${SELF_DIR}/lyra-smb.sh" ]; then
      bash "${SELF_DIR}/lyra-smb.sh" start || echo "警告：lyra-smb 启动失败，DFS 探活将失败（看 ${VAR_DIR}/lyra-smb.log）"
    fi
    echo "启动 lyra-kcp: ${KCP_HOST}:${KCP_PORT} + 共用广播 identity=${IDENTITY}"

    # 共用广播模块：宣告端口 = KCP 端口，身份与 KCP 一致
    # setpriv 直接 exec python（PID 不变），$! 即真实 PID；nohup 置于最外层忽略 SIGHUP。
    if ! adv_alive; then
      nohup "${PRIV[@]}" env PYTHONPATH="${PROTO}:${PYLIBS}" "$PY_BIN" "$PROTO/mdns_advertiser.py" \
        --host "$KCP_HOST" --identity "$IDENTITY" --kcp-port "$KCP_PORT" \
        --link-medium "$LINK_MEDIUM" --duration 0 >> "$LOG_ADV" 2>&1 &
      echo $! > "$PID_ADV"
    fi

    # KCP 握手主进程
    if ! alive; then
      nohup "${PRIV[@]}" env PYTHONPATH="${PROTO}:${PYLIBS}" "$PY_BIN" "$PROTO/native_udp_server.py" \
        --identity "$IDENTITY" --host "$KCP_HOST" --port "$KCP_PORT" \
        --duration 0 --events "${MH_LOG_DIR:-${VAR_DIR}}/lyra-kcp-events.jsonl" "${STORAGE_ARGS[@]}" >> "$LOG" 2>&1 &
      echo $! > "$PIDFILE"
    fi

    sleep 2
    kcp_ok=no; adv_ok=no
    alive && kcp_ok=yes
    adv_alive && adv_ok=yes
    if [ "$kcp_ok" = yes ] && [ "$adv_ok" = yes ]; then
      echo "OK kcp=$(cat "$PIDFILE") mdns=$(cat "$PID_ADV")"
      # 顺带投影授权目录到每台设备（新设备/新授权在启动时自动补软链）
      [ -x "${SELF_DIR}/lyra-link.sh" ] && bash "${SELF_DIR}/lyra-link.sh" >/dev/null 2>&1 || :
    else
      echo "启动失败(kcp=$kcp_ok mdns=$adv_ok)，看 $LOG / $LOG_ADV"
      tail -6 "$LOG" 2>/dev/null; tail -6 "$LOG_ADV" 2>/dev/null
      exit 1
    fi
    ;;
  stop)
    [ -x "${SELF_DIR}/lyra-smb.sh" ] && bash "${SELF_DIR}/lyra-smb.sh" stop || :
    for pair in "$PIDFILE:native_udp_server.py" "$PID_ADV:mdns_advertiser.py"; do
      pf="${pair%%:*}"; marker="${pair#*:}"
      if alive_pid "$pf" "$marker"; then
        pid="$(cat "$pf")"
        kill -TERM "$pid" 2>/dev/null || true
        for _ in $(seq 1 8); do kill -0 "$pid" 2>/dev/null || break; sleep 0.4; done
        kill -0 "$pid" 2>/dev/null && kill -KILL "$pid" 2>/dev/null || true
      fi
      rm -f "$pf"
    done
    echo "lyra-kcp 已停止（含共用广播）"
    ;;
  status)
    [ -x "${SELF_DIR}/lyra-smb.sh" ] && bash "${SELF_DIR}/lyra-smb.sh" status
    alive && echo "  KCP 运行中 pid=$(cat "$PIDFILE") port=${KCP_PORT}" || echo "  KCP 未运行"
    adv_alive && echo "  广播(共用) 运行中 pid=$(cat "$PID_ADV") kcp_port=${KCP_PORT}" || echo "  广播(共用) 未运行"
    ;;
  *) echo "用法: $0 start|stop|status" >&2; exit 2 ;;
esac
