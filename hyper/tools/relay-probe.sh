#!/usr/bin/env bash
# relay-probe.sh — SMB 中继形态判定（假设 A：LAN 中继口 / 假设 B：会话隧道）
#
# 背景（实证）：澎湃 smbd 只绑 127.0.0.1 但手机备份能工作 → 手机的 SMB 必经
# Go console 中继（smb_bind/smb_accept/connect_backend）。本脚本在澎湃运行时
# 自动收集判定证据并给出结论，决定自研栈要不要开发隧道终结器（1~2 周）。
#
# 如何测试（NAS 上以 root，澎湃备份运行中）:
#   bash relay-probe.sh [--storage-json <澎湃storage配置>] [--phone <手机IP>] [--capture 30]
#   --capture N: 追加 N 秒 tcpdump，期间用手机点一次备份（判定最硬证据）
# 判定口径:
#   A) 广告端口(smbclient/配置 port) ≠ smbd 端口，且该端口有 guicang-console
#      的 0.0.0.0/<LAN IP> 监听            → LAN 中继口（等价于直绑，无需开发）
#   B) 广告端口 = smbd 端口(127.0.0.1)，无其它 LAN 监听；抓包期手机无 SMB TCP
#      只有 UDP 49522                      → 会话隧道（需开发，1~2 周）
#   C) 抓包期手机直连了某端口且有数据       → 直连成立（v2 直绑即可，加固收尾）
set -uo pipefail

STORAGE="${STORAGE_JSON:-${TRIM_PKGVAR:-/var/apps/mike-hyper/var}/lyra-storage.json}"
PHONE=""
CAPTURE=0
while [ $# -gt 0 ]; do
  case "$1" in
    --storage-json) STORAGE="$2"; shift 2 ;;
    --phone) PHONE="$2"; shift 2 ;;
    --capture) CAPTURE="$2"; shift 2 ;;
    *) echo "未知参数: $1" >&2; exit 2 ;;
  esac
done

echo "== 1) storage 配置里的广告端口（SambaUserInfo.port）=="
AD_PORT="?"
if [ -f "$STORAGE" ]; then
  AD_PORT="$(python3 -c "import json;print(json.load(open('$STORAGE'))['port'])" 2>/dev/null || echo '?')"
  echo "   配置: $STORAGE"
else
  echo "   ⚠ 配置不存在（用 --storage-json 指定）: $STORAGE"
fi
echo "   广告端口 = $AD_PORT"

echo
echo "== 2) TCP 监听全景（含进程归属）=="
ss -tlnp 2>/dev/null | awk 'NR==1 || /smbd|guicang|1445|1446|4952|listen/' | sed 's/^/   /'

echo
echo "== 3) smbd 实际绑定 =="
SMBD_PIDS="$(pgrep -x smbd 2>/dev/null | tr '\n' ' ')"
if [ -n "$SMBD_PIDS" ]; then
  for pid in $SMBD_PIDS; do
    echo "   smbd pid=$pid:"; ls -l /proc/$pid/exe 2>/dev/null | sed 's/^/     /'
    ss -tlnp 2>/dev/null | grep "pid=$pid" | sed 's/^/     /'
  done
else
  echo "   ⚠ 没有运行中的 smbd（澎湃停了？先启动再跑本脚本）"
fi

echo
echo "== 4) 判定建议 =="
CONSOLE_LISTEN="$(ss -tlnp 2>/dev/null | grep guicang | grep -v 127.0.0.1 || true)"
if [ -n "$CONSOLE_LISTEN" ]; then
  echo "   → 发现 guicang-console 的非环回监听（假设 A 方向）："
  echo "$CONSOLE_LISTEN" | sed 's/^/     /'
  echo "     对照广告端口：若一致 → LAN 中继口成立，自研栈直绑即等价，无需开发。"
elif [ "$AD_PORT" != "?" ] && [ "$AD_PORT" != "" ]; then
  OWNER="$(ss -tlnp 2>/dev/null | grep ":$AD_PORT " || true)"
  if echo "$OWNER" | grep -q 127.0.0.1; then
    echo "   → 广告端口仅环回监听（假设 B 方向）：会话隧道的可能性大。"
    echo "     用 --capture 30 --phone <手机IP> 做最终判定。"
  elif [ -n "$OWNER" ]; then
    echo "   → 广告端口有非环回监听（假设 A/C 方向）："
    echo "$OWNER" | sed 's/^/     /'
    echo "     若属主是 guicang-console → LAN 中继；若属主是 smbd → 直连。"
  else
    echo "   → 广告端口 $AD_PORT 无监听，请检查澎湃是否在跑。"
  fi
fi

if [ "$CAPTURE" -gt 0 ] && [ -n "$PHONE" ]; then
  IFACE="$(ip -o route get "$PHONE" 2>/dev/null | awk '{for(i=1;i<=NF;i++) if($i=="dev") print $(i+1)}')"
  if [ -z "$IFACE" ]; then echo "   ⚠ 找不到到 $PHONE 的路由网卡" >&2; exit 1; fi
  echo
  echo "== 5) 抓包 ${CAPTURE}s（现在用手机点一次备份）=="
  tcpdump -i "$IFACE" -nn -c 2000 host "$PHONE" 2>/dev/null > /tmp/relay-probe.txt &
  TCPDUMP_PID=$!
  sleep "$CAPTURE"
  kill -INT $TCPDUMP_PID 2>/dev/null || true
  wait $TCPDUMP_PID 2>/dev/null || true
  echo "   手机→NAS TCP SYN 目标端口分布:"
  grep -oE '> [0-9.]+\.[0-9]+: [0-9]+' /tmp/relay-probe.txt 2>/dev/null | awk '{print $3}' | sort | uniq -c | sort -rn | head -8 | sed 's/^/     /'
  echo "   UDP 流量:"
  grep -cE 'UDP' /tmp/relay-probe.txt 2>/dev/null | sed 's/^/     UDP 包数: /'
  echo "   完整证据: /tmp/relay-probe.txt（含 49522 且无 SMB TCP → 隧道；有 445/1445/广告口 TCP → 直连/中继口）"
elif [ "$CAPTURE" -gt 0 ]; then
  echo "   ⚠ --capture 需要 --phone <手机IP>"
fi
