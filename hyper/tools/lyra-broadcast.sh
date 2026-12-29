#!/bin/bash
# 广播统一入口（唯一控制点）
#
# 背景：Lyra 广播实际由两个进程发出——python 的 mdns_advertiser 发
# MediumType=128（文件管理用），rust 的 miplay-rust-bridge 发 MediumType=256（妙播用）。
# 两条记录必须一致（实例 ID / kcp_port / state_version），否则手机在两条记录之间
# 反复重解析，表现就是「妙播会断」。历史上出过 kcp_port 49520 vs 49522、
# state_version 38 vs 119 两次事故。
#
# 所以广播的配置与自检统一收在这里，不要再去别的脚本里各改各的。
#
# 用法：
#   lyra-broadcast.sh status      解码本机实际发出的广播，校验不变量
#   lyra-broadcast.sh restart     只重启 python 侧广播进程（rust 桥由 cmd/main 管）
#   lyra-broadcast.sh sync        把 discovery-version.json 对齐到桥广播的版本号
set -uo pipefail

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
VAR_DIR="${TRIM_PKGVAR:-/var/apps/mike-hyper/var}"
PROTO="${APP_DIR}/lyra-protocol"
PY_BIN="${PY_BIN:-/usr/local/bin/python3.12}"
CHECK="${PROTO}/lyra_broadcast_check.py"
IDENTITY="${VAR_DIR}/lyra-identity"
VERSION_FILE="${IDENTITY}/discovery-version.json"
KCP_PORT="${LYRA_KCP_PORT:-49520}"

host() {
  ip -4 route get 1.1.1.1 2>/dev/null | awk '{for(i=1;i<=NF;i++) if($i=="src"){print $(i+1); exit}}'
}

cmd_status() {
  "$PY_BIN" "$CHECK" --host "$(host)" --timeout "${1:-12}"
}

# 把我们的 state_version 对齐到桥广播里的那个值，避免两条记录版本号打架
cmd_sync() {
  local bridge_version
  bridge_version=$("$PY_BIN" "$CHECK" --host "$(host)" --timeout 12 --json 2>/dev/null \
    | "$PY_BIN" -c 'import json,sys
try: d=json.load(sys.stdin)
except Exception: print(""); raise SystemExit
r=d.get("records",{}).get("256") or d.get("records",{}).get(256) or {}
print(r.get("state_version",""))' 2>/dev/null)
  if [ -z "$bridge_version" ]; then
    echo "✗ 抓不到桥的 256 广播，无法对齐"
    return 1
  fi
  local current
  current=$("$PY_BIN" -c "import json;print(json.load(open('${VERSION_FILE}'))['state_version'])" 2>/dev/null)
  if [ "$current" = "$bridge_version" ]; then
    echo "= state_version 已一致（${current}）"
    return 0
  fi
  echo "→ state_version ${current} → ${bridge_version}（备份 ${VERSION_FILE}.bak_$(date +%Y%m%d_%H%M%S)）"
  cp -a "$VERSION_FILE" "${VERSION_FILE}.bak_$(date +%Y%m%d_%H%M%S)"
  printf '{"state_version": %s}\n' "$bridge_version" > "$VERSION_FILE"
}

cmd_restart() {
  local pid_file="${VAR_DIR}/lyra-mdns.pid"
  if [ -f "$pid_file" ]; then
    local pid
    pid="$(cat "$pid_file" 2>/dev/null | tr -d '[:space:]')"
    if [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null \
      && tr '\0' ' ' < "/proc/${pid}/cmdline" 2>/dev/null | grep -qF "mdns_advertiser.py"; then
      kill -TERM "$pid" 2>/dev/null || true
      for _ in $(seq 1 20); do kill -0 "$pid" 2>/dev/null || break; sleep 0.2; done
      kill -0 "$pid" 2>/dev/null && kill -KILL "$pid" 2>/dev/null || true
    fi
  fi
  echo "→ 重启共用广播进程（KCP/SMB 保持不变）"
  "${APP_DIR}/tools/lyra-kcp.sh" start
}

case "${1:-status}" in
  status)  cmd_status "${2:-12}" ;;
  sync)    cmd_sync ;;
  restart) cmd_restart ;;
  *)
    echo "用法: $0 {status|sync|restart}" >&2
    exit 2
    ;;
esac
