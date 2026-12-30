#!/usr/bin/env bash
# lyra-smb.sh — 私有 SMB 文件服务（2026-12-30 起**默认私有模式**）
#
# 为什么自己起 smbd（审核驳回原文）：
#   「应用以普通应用用户权限运行，无法把 include 与 smb ports 写入系统 Samba 配置……
#     请改用平台支持的系统共享/授权机制或明确由管理员通过系统设置配置。」
# 私有实例自带 smb.conf / smbpasswd，全部落在应用数据目录，**完全不碰 /etc/samba**，
# 也不需要 root（实测 smbd 4.22.10 以 mike-hyper 普通用户可正常启动并监听 >1024 端口）。
#
# 多用户隔离（实测结论，别改回去）：
#   global 段写 `include = <appvar>/shares/%U.conf`。
#   %U = 连接账号的**用户名**，私有 smbd 在每次连接时展开并重读（改完立即生效）；
#   %Y 在私有实例里**运行时不展开**（启动时变成 0.conf，连接直接 BAD_NETWORK_NAME），
#   那是系统 smbd 的行为，这里用不了。
#   每个用户一个 conf，path 写死该用户的共享根（由 users_map.share_path 算）。
#
# 密码：应用随机生成（users_map.generate_smb_password），界面不填；
#   passdb 文件由应用自己写（smbpasswd -a 只有 root 能用，普通用户跑不了）。
#
# 硬约束（实测）：
#   - 共享路径必须在 /vol* 下。fnOS 给 samba 打了私有补丁 trim_acl_common，
#     会拒绝 /tmp 等非 /vol 路径（日志：`path not under /vol`）。
#   - 普通用户 smbd 不能 setuid 到真实用户，所以 `force user` 只能是应用自己；
#     写入的文件属主统一是应用用户（用户已接受）。
#
# 用法: lyra-smb.sh start|stop|status
set -uo pipefail

SELF_DIR="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")" && pwd)"
APP_DIR="${TRIM_APPDEST:-$(cd "$SELF_DIR/.." 2>/dev/null && pwd)}"
VAR_DIR="${TRIM_PKGVAR:-/var/apps/mike-hyper/var}"
# users_map 用 VAR_DIR 环境变量定位 users/ 与 shares/，必须 export 给 python 子进程
export VAR_DIR
STORAGE="${VAR_DIR}/lyra-storage.json"
SB_DIR="${VAR_DIR}/lyra-samba"
PIDFILE="${VAR_DIR}/lyra-smb.pid"
LOG_DIR="${LYRA_LOG_DIR:-${VAR_DIR}}"
LOG="${LOG_DIR}/lyra-smb.log"
SMB_CONF="${SB_DIR}/smb.conf"
# 共享段目录必须与 users_map.SHARES_DIR 一致（= VAR_DIR/shares），否则 include
# 指向的路径与 Python 写文件的位置对不上，连接时直接 BAD_NETWORK_NAME。
SHARES_DIR="${VAR_DIR}/shares"
PASSDB="${SB_DIR}/smbpasswd"

mkdir -p "$SB_DIR/private" "$SB_DIR/lock/msg.lock" "$SB_DIR/lock/msg.sock" \
         "$SB_DIR/state" "$SB_DIR/cache" "$SB_DIR/run" "$SB_DIR/ncalrpc/np" \
         "$SHARES_DIR" 2>/dev/null || true

# 运行身份（smbd 以谁的身份跑，passdb/目录就必须是谁的）
RUN_USER="$(id -un 2>/dev/null || echo mike-hyper)"

read_field() {
  python3 -c "import json,sys; print(json.load(open('$STORAGE'))['$1'])" 2>/dev/null
}

# 当前监听端口（storage 配置为准；小米智能存储只认 1445）
smb_port() {
  local p
  p="${LYRA_SMB_PORT:-$(read_field port)}"
  case "$p" in ''|*[!0-9]*) p=1445 ;; esac
  echo "$p"
}

alive() {
  [ -f "$PIDFILE" ] || return 1
  local pid; pid="$(cat "$PIDFILE" 2>/dev/null | tr -d '[:space:]')"
  [ -n "$pid" ] || return 1
  kill -0 "$pid" 2>/dev/null || return 1
  tr '\0' ' ' < "/proc/${pid}/cmdline" 2>/dev/null | grep -qF 'smbd' || return 1
}

port_listening() {
  case "$1" in ''|*[!0-9]*) return 1 ;; esac
  if command -v ss >/dev/null 2>&1; then
    ss -tln 2>/dev/null | awk 'NR>1{print $4}' | grep -qE "[:.]$1$"
  else
    timeout 1 bash -c "echo > /dev/tcp/127.0.0.1/$1" >/dev/null 2>&1
  fi
}

# 本实例是不是 1445 的真正监听者（用于「端口被别人占了」的判定）。
# 普通用户跑 ss 拿不到监听进程，所以用「端口在听 + 本实例不活」推断。
port_held_by_other() {
  local port; port="$(smb_port)"
  port_listening "$port" || return 1
  alive && return 1
  return 0
}

# 生成全局 smb.conf（只有 [global] + 一行 include，没有写死的共享段）
render_conf() {
  local port
  port="$(smb_port)"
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
# 只监听本机回环 + IPv4 内网：1445 是给局域网里的手机用的，绝不能对公网 IPv6 开放
# （审核红线：服务不得监听公网 IPv6）。用 CIDR 而不是写死本机地址，DHCP 换地址、
# 走 EasyTier 虚拟网（192.168.3.x）都仍然覆盖得到。
bind interfaces only = yes
interfaces = 127.0.0.1/8 10.0.0.0/8 172.16.0.0/12 192.168.0.0/16
disable netbios = yes
unix extensions = no
follow symlinks = yes
wide links = yes
dns proxy = no
load printers = no
printing = bsd
printcap name = /dev/null
passdb backend = smbpasswd:${PASSDB}
private dir = ${SB_DIR}/private
lock directory = ${SB_DIR}/lock
state directory = ${SB_DIR}/state
cache directory = ${SB_DIR}/cache
pid directory = ${SB_DIR}/run
ncalrpc dir = ${SB_DIR}/ncalrpc
log file = ${SB_DIR}/smbd.log
max log size = 1024
log level = 1
# 多用户隔离：%U = 连接账号用户名，每次连接时展开并重读
include = ${SHARES_DIR}/%U.conf
EOF
  chmod 600 "$SMB_CONF"
}

# 按映射表生成每用户的共享段 + 重写 passdb。
# 真正的工作交给 users_map（Python），shell 只负责调用与汇报。
render_user_confs() {
  local server_dir="${APP_DIR}/server"
  # 打包后 app/server 会被放到 server/；源码树里则在 app/server/。两种都认。
  if [ ! -f "${server_dir}/users_map.py" ] && [ -f "${APP_DIR}/app/server/users_map.py" ]; then
    server_dir="${APP_DIR}/app/server"
  fi
  [ -f "${server_dir}/users_map.py" ] || {
    echo "缺少 ${server_dir}/users_map.py，无法生成共享段" >&2
    return 1
  }
  PYTHONPATH="${server_dir}:${APP_DIR}/pylibs${PYTHONPATH:+:$PYTHONPATH}" \
  python3 - "$SHARES_DIR" "$PASSDB" <<'PY'
import os
import sys

shares_dir, passdb = sys.argv[1], sys.argv[2]

import users_map  # noqa: E402

os.makedirs(shares_dir, exist_ok=True)
rows = users_map.smb_targets()
wanted = set()
for t in rows:
    name = users_map.share_file(t["uid"])
    if not name:
        continue
    wanted.add(os.path.basename(name))
    try:
        os.makedirs(t["path"], exist_ok=True)
    except OSError:
        pass
    body = users_map.SHARE_BODY.format(
        share=users_map.HYPER_SHARE,
        path=t["path"],
        user=t["username"],
        uid=t["uid"],
        force_user=users_map._force_user(),
    )
    users_map.paths.atomic_write_text(name, body, 0o600)

# 清掉没有对应配置的残留（用户被删 / 取消配置）
try:
    for fn in os.listdir(shares_dir):
        if fn.endswith(".conf") and fn not in wanted:
            try:
                os.remove(os.path.join(shares_dir, fn))
            except OSError:
                pass
except OSError:
    pass

ok, count, errors = users_map.write_smbpasswd(passdb)
print("users=%d passdb=%s%s" % (
    len(rows), count if ok else "FAIL",
    (" errors=" + "; ".join(errors)) if errors else ""))
if not ok:
    sys.exit(1)
PY
}

# 启动前把 passdb / private 目录的属主与权限修正成运行身份。
# 安装回调是 root，可能留下 root 属主的 secrets.tdb，普通用户打不开（实测
# `smbd can not open secrets.tdb, error code 13`）。目录属主对的话删得掉。
fix_ownership() {
  [ "$(id -u)" = "0" ] && return 0
  # 历史遗留：旧 root 模式跑过 smbd，lock/ ncalrpc/ private/ 可能是 root 属主。
  # 非属主无法 chmod（EPERM），Samba 会报 invalid permissions on directory 直接退出。
  # 这些目录全是运行时状态（锁/管道/机器账号），移走让 smbd 以当前身份重建即可。
  local d ts
  ts="$(date +%Y%m%d_%H%M%S)"
  for d in lock ncalrpc private state cache run; do
    if [ -e "$SB_DIR/$d" ] && [ ! -O "$SB_DIR/$d" ]; then
      mv "$SB_DIR/$d" "$SB_DIR/$d.orphan_$ts" 2>/dev/null || {
        echo "无法移走 $SB_DIR/$d（属主不是当前用户）" >&2
        return 1
      }
    fi
  done
  mkdir -p "$SB_DIR/private" "$SB_DIR/lock/msg.lock" "$SB_DIR/lock/msg.sock" \
           "$SB_DIR/state" "$SB_DIR/cache" "$SB_DIR/run" "$SB_DIR/ncalrpc/np" 2>/dev/null || true
  # samba 4.22 对 msg.sock / ncalrpc/np 有严格权限要求（必须 0700），
  # 否则启动直接退出：invalid permissions on directory ... has 0755 should be 0700
  chmod 700 "$SB_DIR/private" "$SB_DIR/lock/msg.sock" "$SB_DIR/ncalrpc/np" 2>/dev/null || true
  chmod 755 "$SB_DIR" "$SB_DIR/lock" "$SB_DIR/state" "$SB_DIR/cache" \
            "$SB_DIR/run" "$SB_DIR/ncalrpc" 2>/dev/null || true
  chmod 755 "$SB_DIR/lock/msg.lock" 2>/dev/null || true
  chmod 600 "$SMB_CONF" "$PASSDB" 2>/dev/null || true
  # secrets.tdb 若是别的身份建的，先删掉让 smbd 自己重建
  local st="${SB_DIR}/private/secrets.tdb"
  if [ -e "$st" ] && ! [ -w "$st" ]; then
    rm -f "$st" 2>/dev/null || true
  fi
  return 0
}

case "${1:-status}" in
  start)
    [ -f "$STORAGE" ] || { echo "缺少 storage 配置 $STORAGE" >&2; exit 1; }
    if alive; then echo "lyra-smb 已在运行 pid=$(cat "$PIDFILE")"; exit 0; fi
    if port_held_by_other; then
      echo "启动失败：端口 $(smb_port) 已被其他进程占用，请先停止占用它的服务" >&2
      exit 1
    fi
    render_conf || { echo "生成 smb.conf 失败" >&2; exit 1; }
    render_user_confs || { echo "生成用户共享段失败，看 $LOG" >&2; exit 1; }
    fix_ownership
    echo "启动 lyra-smb: 0.0.0.0:$(smb_port)（私有实例，不碰 /etc/samba）"
    nohup /usr/sbin/smbd --foreground --no-process-group --configfile "$SMB_CONF" \
      >> "$LOG" 2>&1 &
    echo $! > "$PIDFILE"
    sleep 2
    if alive; then
      echo "OK pid=$(cat "$PIDFILE")"
    else
      echo "启动失败，看 $LOG"; tail -8 "$LOG"
      rm -f "$PIDFILE"
      exit 1
    fi
    ;;
  stop)
    if ! alive; then echo "lyra-smb 未在运行"; rm -f "$PIDFILE"; exit 0; fi
    pid="$(cat "$PIDFILE")"
    kill -TERM "$pid" 2>/dev/null || true
    for _ in $(seq 1 8); do kill -0 "$pid" 2>/dev/null || break; sleep 0.4; done
    kill -0 "$pid" 2>/dev/null && kill -KILL "$pid" 2>/dev/null || true
    rm -f "$PIDFILE"
    echo "lyra-smb 已停止"
    ;;
  status)
    if alive; then
      echo "lyra-smb 运行中 pid=$(cat "$PIDFILE") port=$(smb_port) users=$(ls "$SHARES_DIR"/*.conf 2>/dev/null | wc -l)"
    else
      echo "lyra-smb 未运行"
      exit 1
    fi
    ;;
  *)
    echo "用法: $0 start|stop|status" >&2
    exit 2
    ;;
esac
