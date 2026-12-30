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
fi

# 文件共享广播名与妙播/设置页同名：把 device-name 写进运行时读取的 settings 文件。
# 只改 displayName 一个键，保留 broadcastTargets / deleteMode 等其它设置
# （以前整份重写会把定向发现目标覆盖掉）。
SETTINGS_FILE="${VAR_DIR}/lyra-settings.json"
DN="$(cat "${VAR_DIR}/device-name" 2>/dev/null | tr -d '\r\n')"
python3 - "$SETTINGS_FILE" "$DN" <<'PYEOF' 2>/dev/null || :
import json, os, sys
path, name = sys.argv[1], sys.argv[2]
try:
    with open(path, encoding='utf-8') as f:
        data = json.load(f)
except Exception:
    data = {}
if not isinstance(data, dict):
    data = {}
settings = data.get('settings') if isinstance(data.get('settings'), dict) else {}
if name:
    settings['displayName'] = name
data['settings'] = settings
tmp = path + '.tmp'
with open(tmp, 'w', encoding='utf-8') as f:
    json.dump(data, f, ensure_ascii=False)
os.chmod(tmp, 0o600)
# 应用可能以 root 调脚本：文件必须归应用用户，否则 mdns（降权运行）读不到定向目标。
try:
    owner = os.stat(os.path.dirname(path))
    os.chown(tmp, owner.st_uid, owner.st_gid)
except OSError:
    pass
os.replace(tmp, path)
PYEOF
STORAGE_ARGS+=(--settings-file "$SETTINGS_FILE")
ADV_ARGS=(--settings-file "$SETTINGS_FILE")
LINK_MEDIUM="${LYRA_LINK_MEDIUM:-128}"
PIDFILE="${VAR_DIR}/lyra-kcp.pid"
PID_ADV="${VAR_DIR}/lyra-mdns.pid"
PID_PROXY="${VAR_DIR}/lyra-proxy.pid"
LOG_DIR="${LYRA_LOG_DIR:-${VAR_DIR}}"
LOG="${LOG_DIR}/lyra-kcp.log"
LOG_ADV="${MH_LOG_DIR:-${VAR_DIR}}/lyra-mdns.log"
LOG_PROXY="${MH_LOG_DIR:-${VAR_DIR}}/lyra-proxy.log"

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
proxy_alive() { alive_pid "$PID_PROXY" "lyra_proxy.py"; }

# 同网段代理配置（主 NAS 配置 proxyPeers 或旧的 proxyTargetHost 后启用）。
# proxyPeers: [{"host":..,"kcpListen":..,"kcpTarget":..,"smbListen":..,
#               "smbTarget":..,"dataPort":..,"dataRange":..}, ...]
# 旧字段 proxyTargetHost/proxyListenKcpPort/... 仍兼容，等价于单 peer。
proxy_configured() {
  [ -f "$SETTINGS_FILE" ] && python3 - "$SETTINGS_FILE" <<'PYEOF' 2>/dev/null
import json,sys
try:
    d=json.load(open(sys.argv[1],encoding='utf-8')).get('settings') or {}
    peers=[p for p in (d.get('proxyPeers') or [])
           if isinstance(p,dict) and str(p.get('host') or '').strip()]
    sys.exit(0 if (peers or d.get('proxyTargetHost')) else 1)
except Exception:
    sys.exit(1)
PYEOF
}
# 每台 peer 输出一行：host kcpListen kcpTarget smbListen smbTarget dataPort dataRange
proxy_peers() {
  python3 - "$SETTINGS_FILE" <<'PYEOF' 2>/dev/null
import json,sys
d=json.load(open(sys.argv[1],encoding='utf-8')).get('settings') or {}
def num(v,default):
    try:
        x=int(v)
    except (TypeError,ValueError):
        return default
    return x if x>0 else default
rows=[]
peers=d.get('proxyPeers')
if isinstance(peers,list) and peers:
    for p in peers:
        if not isinstance(p,dict):
            continue
        host=str(p.get('host') or '').strip()
        if not host:
            continue
        rows.append((host,num(p.get('kcpListen'),49521),num(p.get('kcpTarget'),49520),
                     num(p.get('smbListen'),1446),num(p.get('smbTarget'),1445),
                     num(p.get('dataPort'),49522),num(p.get('dataRange'),1)))
else:
    host=str(d.get('proxyTargetHost') or '').strip()
    if host:
        rows.append((host,num(d.get('proxyListenKcpPort'),49521),
                     num(d.get('proxyTargetKcpPort'),49520),
                     num(d.get('proxyListenSmbPort'),1446),
                     num(d.get('proxyTargetSmbPort'),1445),
                     num(d.get('proxyDataPort'),49522),
                     num(d.get('proxyDataPortRange'),1)))
seen=set()
for row in rows:
    if row[0] in seen:
        continue
    seen.add(row[0])
    print('%s %d %d %d %d %d %d' % row)
PYEOF
}
start_proxy() {
  proxy_configured || return 0
  proxy_alive && return 0
  local -a udp_args tcp_args
  udp_args=(); tcp_args=()
  local host listen_kcp target_kcp listen_smb target_smb data_port data_range
  while read -r host listen_kcp target_kcp listen_smb target_smb data_port data_range; do
    [ -n "$host" ] || continue
    udp_args+=("--udp" "${listen_kcp}@${host}:${target_kcp}")
    udp_args+=("--udp-range" "${data_port}@${host}:${data_range}")
    tcp_args+=("--tcp" "${listen_smb}@${host}:${target_smb}")
  done < <(proxy_peers)
  [ "${#udp_args[@]}" -gt 0 ] || return 0
  nohup "${PRIV[@]}" "$PY_BIN" "$PROTO/lyra_proxy.py" \
    --listen-host "$KCP_HOST" --bind-host "$KCP_HOST" \
    "${udp_args[@]}" "${tcp_args[@]}" >> "$LOG_PROXY" 2>&1 &
  echo $! > "$PID_PROXY"
}
stop_proxy() {
  if proxy_alive; then
    local pid; pid="$(cat "$PID_PROXY")"
    kill -TERM "$pid" 2>/dev/null || true
    for _ in $(seq 1 8); do kill -0 "$pid" 2>/dev/null || break; sleep 0.4; done
    kill -0 "$pid" 2>/dev/null && kill -KILL "$pid" 2>/dev/null || true
  fi
  rm -f "$PID_PROXY"
}

case "${1:-status}" in
  start)
    if alive && adv_alive && { ! proxy_configured || proxy_alive; }; then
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
        --link-medium "$LINK_MEDIUM" --duration 0 "${ADV_ARGS[@]}" >> "$LOG_ADV" 2>&1 &
      echo $! > "$PID_ADV"
    fi

    # KCP 握手主进程
    if ! alive; then
      nohup "${PRIV[@]}" env PYTHONPATH="${PROTO}:${PYLIBS}" "$PY_BIN" "$PROTO/native_udp_server.py" \
        --identity "$IDENTITY" --host "$KCP_HOST" --port "$KCP_PORT" \
        --duration 0 --events "${MH_LOG_DIR:-${VAR_DIR}}/lyra-kcp-events.jsonl" "${STORAGE_ARGS[@]}" >> "$LOG" 2>&1 &
      echo $! > "$PIDFILE"
    fi

    start_proxy

    sleep 2
    kcp_ok=no; adv_ok=no; proxy_ok=no
    alive && kcp_ok=yes
    adv_alive && adv_ok=yes
    proxy_alive && proxy_ok=yes
    if [ "$kcp_ok" = yes ] && [ "$adv_ok" = yes ] && { ! proxy_configured || [ "$proxy_ok" = yes ]; }; then
      echo "OK kcp=$(cat "$PIDFILE") mdns=$(cat "$PID_ADV") proxy=$([ "$proxy_ok" = yes ] && cat "$PID_PROXY" || echo no)"
      # 顺带投影授权目录到每台设备（新设备/新授权在启动时自动补软链）
      [ -x "${SELF_DIR}/lyra-link.sh" ] && bash "${SELF_DIR}/lyra-link.sh" >/dev/null 2>&1 || :
    else
      echo "启动失败(kcp=$kcp_ok mdns=$adv_ok proxy=$proxy_ok)，看 $LOG / $LOG_ADV / $LOG_PROXY"
      tail -6 "$LOG" 2>/dev/null; tail -6 "$LOG_ADV" 2>/dev/null
      exit 1
    fi
    ;;
  stop)
    stop_proxy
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
    if proxy_configured; then
      proxy_alive && echo "  同网段代理运行中 pid=$(cat "$PID_PROXY")" || echo "  同网段代理未运行"
    fi
    ;;
  *) echo "用法: $0 start|stop|status" >&2; exit 2 ;;
esac
