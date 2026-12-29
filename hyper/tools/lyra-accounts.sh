#!/usr/bin/env bash
# lyra-accounts.sh — 多账号同时在线（轻量）：为主账号之外的已启用账号各起
#   native_udp_server.py + mdns_advertiser.py 一对轻量进程。
# 共用 mike-hyper-core、系统 smbd（共享根默认在应用 share 下）与证书，
# 仅按账号区分 account-uid.json / storage 配置 / KCP 端口 / mDNS 实例名。
# 用法: bash tools/lyra-accounts.sh start|stop|status
set -uo pipefail

SELF_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APP_DIR="${TRIM_APPDEST:-/usr/local/apps/@appcenter/mike-hyper}"
VAR_DIR="${TRIM_PKGVAR:-/var/apps/mike-hyper/var}"
if [ -z "${SHARE_ROOT:-}" ]; then
  SHARE_ROOT="${TRIM_DATA_SHARE_PATHS:-}"
  SHARE_ROOT="${SHARE_ROOT%%:*}"
fi
SHARE_ROOT="${SHARE_ROOT:-/var/apps/mike-hyper/shares/mike-hyper}"
export SHARE_ROOT
PROTO="${APP_DIR}/lyra-protocol"
PYLIBS="${APP_DIR}/pylibs"
MAIN_IDENTITY="${VAR_DIR}/lyra-identity"
MAIN_STORAGE="${VAR_DIR}/lyra-storage.json"
ACCOUNTS_JSON="${VAR_DIR}/backup-accounts.json"
SETTINGS_FILE="${VAR_DIR}/lyra-settings.json"
# 与主账号 lyra-kcp.sh 保持一致：文件管理/备份广播用 WIFI_LAN(128)，
# 不能落回自动检测的以太网 8192，否则手机端会忽略该存储实例。
LINK_MEDIUM="${LYRA_LINK_MEDIUM:-128}"
PY_BIN="/usr/local/bin/python3.12"
[ -x "$PY_BIN" ] || PY_BIN="/var/apps/python312/target/bin/python3"
# 不给就用本机 LAN：不要写死开发机网段（换台 NAS 就广播不可达地址）
_lan_ip() { hostname -I 2>/dev/null | awk '{print $1}'; }
KCP_HOST="${LYRA_KCP_HOST:-$(_lan_ip)}"
[ -n "$KCP_HOST" ] || KCP_HOST="127.0.0.1"
KCP_PORT="${LYRA_KCP_PORT:-49520}"

RUN_UID="$(id -u mike-hyper 2>/dev/null || echo 887)"
RUN_GID="$(id -g mike-hyper 2>/dev/null || echo 901)"
if [ "$(id -u)" = "$RUN_UID" ]; then
  PRIV=()
elif command -v setpriv >/dev/null 2>&1; then
  PRIV=(setpriv --reuid="$RUN_UID" --regid="$RUN_GID" --init-groups)
else
  PRIV=(sudo -n -u mike-hyper --)
fi

# 输出：key|uid|folder|port ，只列有留档 session 且启用同时在线的账号。
# 端口优先取登记时分配并落盘的 kcpPort（console 心跳按同一端口发布），
# 缺失时按序号 base+index 兜底，保证 start/status 与云端记录一致。
list_accounts() {
  [ -f "$ACCOUNTS_JSON" ] || return 0
  "$PY_BIN" - "$ACCOUNTS_JSON" "$VAR_DIR/backup-accounts" "$KCP_PORT" "${SETTINGS_FILE:-}" <<'PY'
import json, os, sys
cfg, sdir, base, settings_path = sys.argv[1], sys.argv[2], int(sys.argv[3]), sys.argv[4]
try:
    items = json.load(open(cfg, encoding='utf-8')).get('accounts') or []
except Exception:
    items = []
reserved = {base}
try:
    settings = (json.load(open(settings_path, encoding='utf-8')).get('settings') or {}
                if settings_path else {})
    if settings.get('proxyTargetHost'):
        reserved.add(int(settings.get('proxyListenKcpPort') or 49521))
        data_port = int(settings.get('proxyDataPort') or 49522)
        data_range = int(settings.get('proxyDataPortRange') or 16)
        reserved.update(range(data_port, data_port + max(0, data_range)))
except Exception:
    pass
idx = 0
for a in items:
    key = str(a.get('accountKey') or '')
    uid = str(a.get('uid') or '')
    folder = str(a.get('folder') or '')
    if not (key and uid.isdigit() and folder):
        continue
    if not os.path.isfile(os.path.join(sdir, key, 'session.json')):
        continue
    if not a.get('multiEnabled'):
        continue
    idx += 1
    try:
        port = int(a.get('kcpPort') or 0)
    except (TypeError, ValueError):
        port = 0
    if not 1024 < port < 65536 or port in reserved:
        port = base + 1
        while port in reserved:
            port += 1
        reserved.add(port)
    else:
        reserved.add(port)
    print('|'.join((key, uid, folder, str(port))))
PY
}

prepare_account() {
  # 同上：同一句 local 里不能引用前一个变量（展开发生在赋值之前 + set -u）
  local key="$1" uid="$2" folder="$3"
  local short="${key:0:8}"
  local dir="$VAR_DIR/accounts/$short"
  local ident="$dir/identity"
  mkdir -p "$ident"
  for f in "$MAIN_IDENTITY"/*; do
    local b; b="$(basename "$f")"
    case "$b" in
      account-uid.json) printf '{"account_uid": "%s"}\n' "$uid" > "$ident/$b" ;;
      discovery-version.json) [ -f "$ident/$b" ] || cp "$f" "$ident/$b" ;;
      # 锁文件必须每个身份各自一份普通文件：dfs_runtime 用 O_NOFOLLOW 打开，
      # 共享成符号链接会直接 ELOOP，存储配置每秒被拒。
      discovery-version.lock)
        if [ -L "$ident/$b" ]; then rm -f "$ident/$b"; fi
        [ -e "$ident/$b" ] || : > "$ident/$b"
        chmod 600 "$ident/$b"
        ;;
      *) [ -e "$ident/$b" ] || ln -s "$f" "$ident/$b" ;;
    esac
  done
  "$PY_BIN" - "$VAR_DIR" "$key" "$uid" "$SHARE_ROOT" > "$dir/.owner" <<'PY'
import json, os, sys
root, key, xuid, share_root = sys.argv[1:5]
fn_uid = smb_user = profile = container = ''
try:
    for name in sorted(os.listdir(os.path.join(root, 'users'))):
        if not name.isdigit():
            continue
        path = os.path.join(root, 'users', name, 'profile.json')
        try:
            data = json.load(open(path, encoding='utf-8'))
        except Exception:
            continue
        xi = data.get('xiaomi') if isinstance(data.get('xiaomi'), dict) else {}
        if str(xi.get('accountKey') or '') != key and str(xi.get('userId') or '') != xuid:
            continue
        fn_uid = name
        smb = data.get('smb') if isinstance(data.get('smb'), dict) else {}
        smb_user = str(smb.get('user') or '')
        profile = path
        # 已有旧容器就继续用，避免升级后老副账号数据“消失”；新用户默认 share/backup/<uid>。
        for vol in ('vol1', 'vol2', 'vol3', 'vol4'):
            legacy = '/%s/%s/hyper' % (vol, name)
            if os.path.isdir(legacy):
                container = legacy
                break
        if not container:
            container = os.path.join(share_root, 'backup', name)
        break
except Exception:
    pass
print('|'.join((fn_uid, smb_user, profile, container)))
PY
  IFS='|' read -r fn_uid smb_user profile container < "$dir/.owner"
  rm -f "$dir/.owner"
  "$PY_BIN" - "$MAIN_STORAGE" "$dir/lyra-storage.json" "$folder" "$key" "$uid" \
    "$fn_uid" "$smb_user" "$profile" "$container" "$SHARE_ROOT" <<'PY'
import json, os, sys
src, dst, folder, key, uid, fn_uid, smb_user, profile, container, share_root = sys.argv[1:11]
d = json.load(open(src, encoding='utf-8'))
# 已绑定 fnOS 用户的账号使用「每用户一个根」的扁平布局，不再写账号层目录；
# 未绑定的账号仍保留旧账号层，避免升级时找不到历史数据。
d['accountFolder'] = '' if (fn_uid and container and profile) else folder
d['accountKey'] = key
d['directory'] = 'backups'
# 密码只留在 users/<uid>/profile.json；子账号配置只放指针，不复制密码。
d.pop('password', None)
if fn_uid and container and profile:
    # 副账号绑定的是哪个 fnOS 用户，就落到那个用户的容器、用那个用户的 SMB 凭据；
    # 不能沿用主账号的旧容器与 users/1000/profile.json。
    d['localRoot'] = container
    d['smbProfile'] = profile
    if smb_user:
        d['user'] = smb_user
else:
    # 未绑定任何 fnOS 用户时保持旧行为（沿用主账号配置），避免把账号弄坏。
    default_uid = os.environ.get('MH_DEFAULT_UID') or '1000'
    d.setdefault('localRoot', os.path.join(share_root, 'backup', str(default_uid)))
    d['smbProfile'] = os.path.join(os.path.dirname(os.path.dirname(dst)), 'users', uid, 'profile.json')
tmp = dst + '.tmp'
with open(tmp, 'w', encoding='utf-8') as fh:
    json.dump(d, fh, ensure_ascii=False, indent=1)
os.replace(tmp, dst)
os.chmod(dst, 0o600)
PY
  chown -R mike-hyper:mike-hyper "$dir"
  chmod 700 "$dir" "$ident"
}

alive() { local p="$1"; [ -f "$p" ] && kill -0 "$(cat "$p" 2>/dev/null)" 2>/dev/null; }

start_one() {
  local key="$1" uid="$2" folder="$3" port="$4"
  local dir="$VAR_DIR/accounts/${key:0:8}"
  local ident="$dir/identity"
  prepare_account "$key" "$uid" "$folder"
  if ! alive "$dir/kcp.pid"; then
    nohup "${PRIV[@]}" env PYTHONPATH="${PROTO}:${PYLIBS}" "$PY_BIN" "$PROTO/mdns_advertiser.py" \
      --host "$KCP_HOST" --identity "$ident" --kcp-port "$port" --duration 0 \
      --link-medium "$LINK_MEDIUM" --assist-port 0 \
      --settings-file "${VAR_DIR}/lyra-settings.json" \
      >> "$dir/mdns.log" 2>&1 &
    echo $! > "$dir/mdns.pid"
    nohup "${PRIV[@]}" env PYTHONPATH="${PROTO}:${PYLIBS}" "$PY_BIN" "$PROTO/native_udp_server.py" \
      --identity "$ident" --host "$KCP_HOST" --port "$port" --duration 0 \
      --events "$dir/events.jsonl" --storage-config "$dir/lyra-storage.json" --account-storage \
      >> "$dir/kcp.log" 2>&1 &
    echo $! > "$dir/kcp.pid"
    echo "started ${folder:0:12}.. port=$port"
  fi
}

stop_one() {
  # 必须拆成两句：`local a="$1" b="...$a"` 里 $a 在赋值前就展开，
  # 配合 set -u 会直接 "unbound variable" → 停不掉进程（旧账号一直占着端口）。
  local key="$1"
  local dir="$VAR_DIR/accounts/$key"
  for p in "$dir/kcp.pid" "$dir/mdns.pid"; do
    if alive "$p"; then kill "$(cat "$p")" 2>/dev/null || true; fi
    rm -f "$p"
  done
}

# 停单个账号（按 accountKey 前 8 位）。UI 停用某个账号时不能把别的账号一起停掉。
stop_key() {
  local key="$1"
  [ -n "$key" ] || return 1
  stop_one "${key:0:8}"
}

case "${1:-}" in
  start)
    while IFS='|' read -r key uid folder port; do
      [ -n "$key" ] || continue
      start_one "$key" "$uid" "$folder" "$port"
    done < <(list_accounts)
    ;;
  stop)
    for d in "$VAR_DIR"/accounts/*/; do
      [ -d "$d" ] || continue
      stop_one "$(basename "$d")"
    done
    ;;
  stop-account)
    stop_key "${2:-}"
    ;;
  status)
    while IFS='|' read -r key uid folder port; do
      [ -n "$key" ] || continue
      d="$VAR_DIR/accounts/${key:0:8}"
      echo "$folder port=$port kcp=$(alive "$d/kcp.pid" && echo up || echo down) mdns=$(alive "$d/mdns.pid" && echo up || echo down)"
    done < <(list_accounts)
    ;;
  *) echo "用法: $0 start|stop|status" >&2; exit 1 ;;
esac
