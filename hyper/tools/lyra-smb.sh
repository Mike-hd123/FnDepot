#!/usr/bin/env bash
# lyra-smb.sh — 自研 Lyra SMB 文件服务子服务（独立子服务）
#
# 以 root 起独立 smbd（绑定 127.0.0.1，端口取 storage 配置），共享授权目录。
# 账号密码取自 mike-hyper 私有 storage 配置（与手机端 Lyra 握手一致性），不回显、不进日志。
# force user 指向授权目录属主，绕开 home 缺失问题；不碰系统 /etc/samba、不动澎湃 smbd。
#
# 用法: lyra-smb.sh start|stop|status
set -uo pipefail

APP_DIR="${TRIM_APPDEST:-/usr/local/apps/@appcenter/mike-hyper}"
VAR_DIR="${TRIM_PKGVAR:-/var/apps/mike-hyper/var}"
STORAGE="${VAR_DIR}/lyra-storage.json"
SB_DIR="${VAR_DIR}/lyra-samba"
PIDFILE="${VAR_DIR}/lyra-smb.pid"
FWD_PIDFILE="${VAR_DIR}/smb-port-fwd.pid"
SELF_DIR="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")" && pwd)"
FWD_SCRIPT="${SELF_DIR}/smb-port-fwd.py"
LOG_DIR="${LYRA_LOG_DIR:-${VAR_DIR}}"
LOG="${LOG_DIR}/lyra-smb.log"
SMB_CONF="${SB_DIR}/smb.conf"

read_field() {
  # 从 storage json 读字段，不回显密码
  python3 -c "import json,sys; print(json.load(open('$STORAGE'))['$1'])"
}

read_password() {
  # SMB 密码优先取 users/<uid>/profile.json 的 smb.password（2026-12-27 起
  # lyra-storage.json 不再存密码，只存 smbProfile 路径）；老配置内联 password 仍兼容。
  python3 - <<'PY' "$STORAGE"
import json, sys
try:
    d = json.load(open(sys.argv[1], encoding='utf-8'))
except Exception:
    d = {}
pw = d.get('password') or ''
if not pw and d.get('smbProfile'):
    try:
        prof = json.load(open(d['smbProfile'], encoding='utf-8'))
        pw = ((prof or {}).get('smb') or {}).get('password') or ''
    except Exception:
        pw = ''
print(pw)
PY
}

mkdir -p "$SB_DIR"/{private,lock/msg.lock,lock/msg.sock,state,cache,run,ncalrpc/np}
# samba 4.22 对消息/管道目录有严格属主(需等于 smbd euid=root)和权限要求；
# 每次 start 幂等修正，避免 stale 目录导致 "invalid ownership/permissions" 退出。
if [ "$(id -u)" = "0" ]; then
  chown -R root:root "$SB_DIR/lock" "$SB_DIR/ncalrpc"
  chmod 700 "$SB_DIR/lock/msg.sock" "$SB_DIR/ncalrpc/np"
  chmod 755 "$SB_DIR/lock/msg.lock"
fi
alive() {
  [ -f "$PIDFILE" ] || return 1
  local pid; pid="$(cat "$PIDFILE" 2>/dev/null | tr -d '[:space:]')"
  [ -n "$pid" ] || return 1
  kill -0 "$pid" 2>/dev/null || return 1
  tr '\0' ' ' < "/proc/${pid}/cmdline" 2>/dev/null | grep -qF 'smbd' || return 1
}

render_conf() {
  local port user share directory localroot
  port="${LYRA_SMB_PORT:-$(read_field port)}"; user="$(read_field user)"
  share="$(read_field share)"; directory="$(read_field directory)"
  localroot="$(read_field localRoot)"
  # 绑定策略：默认监听全部接口（手机直连判别实验——澎湃备份是"环回 smbd + Go 中继"，
  # 自研栈暂无中继组件，先验证手机能否直连 SMB；LYRA_SMB_LOOPBACK=1 恢复纯环回）。
  local bind_conf=""
  if [ "${LYRA_SMB_LOOPBACK:-0}" = "1" ]; then
    bind_conf="interfaces = 127.0.0.1
bind interfaces only = yes"
  fi
  cat > "$SMB_CONF" <<EOF
[global]
server role = standalone server
workgroup = WORKGROUP
netbios name = MI-STORAGE
server string = Xiaomi Storage
security = user
map to guest = never
server min protocol = SMB2_02
server max protocol = SMB3
smb2 max write = 1048576
smb ports = ${port}
${bind_conf}
disable netbios = yes
unix extensions = no
follow symlinks = yes
wide links = yes
dns proxy = no
load printers = no
printing = bsd
printcap name = /dev/null
passdb backend = smbpasswd:${SB_DIR}/smbpasswd
private dir = ${SB_DIR}/private
lock directory = ${SB_DIR}/lock
state directory = ${SB_DIR}/state
cache directory = ${SB_DIR}/cache
pid directory = ${SB_DIR}/run
ncalrpc dir = ${SB_DIR}/ncalrpc
log file = ${SB_DIR}/smbd.log
max log size = 1024
log level = 1
[${share}]
path = ${localroot}
read only = no
browseable = yes
guest ok = no
valid users = ${user}
force user = ${user}
create mask = 0660
directory mask = 0770
veto files = /.pengpai-backup-managed/.guicang-managed/.guicang-restore/.guicang-trash/.recycle/
# 删除进回收站：走 Samba vfs recycle，回收站落在共享内隐藏目录（veto 对手机隐藏）
vfs objects = recycle
recycle:repository = .recycle/%U
recycle:keeptree = yes
recycle:versions = yes
recycle:touch = no
recycle:maxsize = 0
recycle:exclude = *.tmp,*.temp
EOF
  chmod 600 "$SMB_CONF"
}

sync_passdb() {
  local user pw
  user="$(read_field user)"; pw="$(read_password)"
  # 预置 0600 空文件，避免 smbpasswd 的 permissions 告警
  [ -f "${SB_DIR}/smbpasswd" ] || { : > "${SB_DIR}/smbpasswd"; chmod 600 "${SB_DIR}/smbpasswd"; }
  chmod 600 "${SB_DIR}/smbpasswd"
  if ! grep -q "^${user}:" "${SB_DIR}/smbpasswd" 2>/dev/null; then
    printf '%s\n%s\n' "$pw" "$pw" | smbpasswd -a -s -c "$SMB_CONF" "$user" >/dev/null 2>&1 || return 1
  fi
}

# 系统 smbd 模式（默认）：本应用不起 smbd，共享交给 fnOS 系统 samba（参照澎湃备份 / 云微）。
# 需要私有 smbd 做直连实验时设 LYRA_SMB_OWN=1。
verify_system() {
  local port share user pw
  port="${LYRA_SMB_PORT:-$(read_field port)}"
  share="$(read_field share)"
  user="$(read_field user)"; pw="$(read_password)"
  # 小米智能存储固定用 storage 配置里的端口（1445），不认 445。
  if ! ss -lnt 2>/dev/null | grep -qE "[:.]${port}[[:space:]]"; then
    echo "系统 smbd 未监听 ${port}" >&2; return 1
  fi
  if command -v smbclient >/dev/null 2>&1; then
    # 密码走 stdin（smbclient 无 % 时从标准输入读），不进 argv，ps 里看不到
    if ! printf '%s\n' "$pw" | smbclient "//127.0.0.1/${share}" -p "$port" -U "$user" -c 'ls' >/dev/null 2>&1; then
      echo "系统 smbd 在 ${port}，但共享 ${share} 访问失败（检查 fnOS 共享与账号）" >&2; return 1
    fi
  fi
  echo "OK 系统 smbd: ${port} share=${share}（本应用不起 smbd）"
}

alive_fwd() {
  [ -f "$FWD_PIDFILE" ] || return 1
  local pid; pid="$(cat "$FWD_PIDFILE" 2>/dev/null | tr -d '[:space:]')"
  [ -n "$pid" ] || return 1
  kill -0 "$pid" 2>/dev/null || return 1
  tr '\0' ' ' < "/proc/${pid}/cmdline" 2>/dev/null | grep -qF 'smb-port-fwd' || return 1
}

# 系统 smbd 没监听 1445 时，用本机转发兜底（1445 -> 445）。
# 应用是低权用户写不了 /etc/samba 的 `smb ports`，转发是唯一不依赖 root 的保证。
start_forwarder() {
  local port target
  port="${LYRA_SMB_PORT:-$(read_field port)}"
  target="${LYRA_SMB_TARGET_PORT:-445}"
  if ! ss -lnt 2>/dev/null | grep -qE "[:.]${target}[[:space:]]"; then
    echo "系统 smbd 未监听 ${target}，无法把 ${port} 转发过去" >&2; return 1
  fi
  if alive_fwd; then echo "SMB 端口转发已在运行 pid=$(cat "$FWD_PIDFILE")"; return 0; fi
  [ -f "$FWD_SCRIPT" ] || { echo "缺少 ${FWD_SCRIPT}" >&2; return 1; }
  nohup python3 "$FWD_SCRIPT" --listen "$port" --target "$target" >> "$LOG" 2>&1 &
  echo $! > "$FWD_PIDFILE"
  sleep 1
  if alive_fwd; then
    echo "OK SMB 端口转发 ${port} -> 127.0.0.1:${target} pid=$(cat "$FWD_PIDFILE")"
  else
    echo "SMB 端口转发启动失败（看 $LOG）"; tail -5 "$LOG"; rm -f "$FWD_PIDFILE"; return 1
  fi
}

stop_forwarder() {
  if ! alive_fwd; then rm -f "$FWD_PIDFILE"; return 0; fi
  local pid; pid="$(cat "$FWD_PIDFILE")"
  kill -TERM "$pid" 2>/dev/null || true
  sleep 0.5
  kill -0 "$pid" 2>/dev/null && kill -KILL "$pid" 2>/dev/null || true
  rm -f "$FWD_PIDFILE"
  echo "SMB 端口转发已停止"
}

case "${1:-status}" in
  start)
    if [ "${LYRA_SMB_OWN:-0}" != "1" ]; then
      verify_system && exit 0
      start_forwarder || exit 1
      verify_system || exit 1
      exit 0
    fi
    if alive; then echo "lyra-smb 已在运行 pid=$(cat "$PIDFILE")"; exit 0; fi
    [ -f "$STORAGE" ] || { echo "缺少 storage 配置 $STORAGE" >&2; exit 1; }
    render_conf || { echo "生成 smb.conf 失败" >&2; exit 1; }
    sync_passdb || { echo "同步 SMB 账号失败" >&2; exit 1; }
    echo "启动 lyra-smb: 127.0.0.1:${LYRA_SMB_PORT:-$(read_field port)} share=$(read_field share)"
    # root 直接跑（$! 即 smbd 本体）；非 root 才用 sudo 兜底。
    if [ "$(id -u)" = "0" ]; then
      nohup /usr/sbin/smbd --foreground --no-process-group --configfile "$SMB_CONF" \
        >> "$LOG" 2>&1 &
    else
      nohup sudo -n /usr/sbin/smbd --foreground --no-process-group --configfile "$SMB_CONF" \
        >> "$LOG" 2>&1 &
    fi
    echo $! > "$PIDFILE"
    sleep 2
    if alive; then echo "OK pid=$(cat "$PIDFILE")"; else echo "启动失败，看 $LOG"; tail -8 "$LOG"; rm -f "$PIDFILE"; exit 1; fi
    ;;
  stop)
    if [ "${LYRA_SMB_OWN:-0}" != "1" ]; then
      stop_forwarder
      echo "系统 smbd 模式：无私有实例需停止"; exit 0
    fi
    if ! alive; then echo "lyra-smb 未在运行"; rm -f "$PIDFILE"; exit 0; fi
    pid="$(cat "$PIDFILE")"
    kill -TERM "$pid" 2>/dev/null || true
    for _ in $(seq 1 8); do kill -0 "$pid" 2>/dev/null || break; sleep 0.4; done
    kill -0 "$pid" 2>/dev/null && kill -KILL "$pid" 2>/dev/null || true
    rm -f "$PIDFILE"
    echo "lyra-smb 已停止"
    ;;
  status)
    if [ "${LYRA_SMB_OWN:-0}" != "1" ]; then
      verify_system
      if alive_fwd; then echo "SMB 端口转发运行中 pid=$(cat "$FWD_PIDFILE")"; else echo "SMB 端口转发未运行"; fi
      exit $?
    fi
    if alive; then echo "lyra-smb 运行中 pid=$(cat "$PIDFILE") port=${LYRA_SMB_PORT:-$(read_field port)}"; else echo "lyra-smb 未运行"; fi
    ;;
  *) echo "用法: $0 start|stop|status" >&2; exit 2 ;;
esac
