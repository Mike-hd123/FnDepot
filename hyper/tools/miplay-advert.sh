#!/usr/bin/env bash
# miplay-advert.sh —— 起停"同 IP 第二条 MiPlay 广播"实测脚本
#
# 用途：NAS 上已经有一条真实妙播广播（实例 CAC131FF，由 miplay-bridge 发），
# 这个脚本再广播一条独立的（默认实例 4D453031 / 名字 MePro1 / KCP 端口 18832），
# 用来验证两件事：
#   1. 同一个 IP 能不能同时被手机识别出两条 MiPlay 服务；
#   2. 手机端到底认不认这条广播（认的话它会来连广播里的 KCP 端口，我们记日志）。
#
# 用法：
#   bash miplay-advert.sh start     # 后台常驻广播（默认不限时）
#   bash miplay-advert.sh stop      # 停掉并发送 TTL=0 告别包
#   bash miplay-advert.sh status    # 进程 + avahi 上看得见哪些实例
#   bash miplay-advert.sh log       # 跟随事件日志
#   bash miplay-advert.sh verify    # 只看 avahi 上 _lyra-mdns._udp 的全部实例
#   bash miplay-advert.sh wire      # 抓包 10 秒，看线上到底有几条 lyra 实例在宣告
#
# 可用环境变量覆盖：INSTANCE / NAME / PORT / IP / LOG
set -uo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
PY="${PY:-python3}"
SCRIPT="${HERE}/miplay-advert-meopro1.py"
RUN_DIR="${RUN_DIR:-${TRIM_PKGVAR:-/var/apps/mike-hyper/var}/miplay-advert}"
PIDFILE="${RUN_DIR}/advert.pid"
LOG="${LOG:-${RUN_DIR}/events.jsonl}"
OUT="${RUN_DIR}/stdout.log"
INSTANCE="${INSTANCE:-4D453031}"
NAME="${NAME:-MePro1}"
PORT="${PORT:-18832}"
IP="${IP:-$(hostname -I 2>/dev/null | awk '{print $1}')}"
[ -n "$IP" ] || IP="127.0.0.1"

mkdir -p "$RUN_DIR"
chmod 755 "$RUN_DIR" 2>/dev/null || true

alive() {
  [ -f "$PIDFILE" ] || return 1
  local pid; pid="$(cat "$PIDFILE" 2>/dev/null | tr -d '[:space:]')"
  [ -n "$pid" ] || return 1
  kill -0 "$pid" 2>/dev/null
}

case "${1:-status}" in
  start)
    if alive; then
      echo "已在运行 pid=$(cat "$PIDFILE")"
      exit 0
    fi
    echo "启动：实例=${INSTANCE} 名字=${NAME} IP=${IP} KCP端口=${PORT}"
    sudo -n nohup "$PY" "$SCRIPT" \
        --instance "$INSTANCE" --name "$NAME" --ip "$IP" --port "$PORT" \
        --seconds 0 --log "$LOG" >>"$OUT" 2>&1 &
    echo $! >"$PIDFILE"
    sleep 2
    if alive; then
      echo "OK pid=$(cat "$PIDFILE")"
      echo "日志：$LOG"
    else
      echo "启动失败，看 $OUT"; tail -5 "$OUT"; exit 1
    fi
    ;;
  stop)
    if ! alive; then echo "未在运行"; rm -f "$PIDFILE"; exit 0; fi
    pid="$(cat "$PIDFILE")"
    sudo -n kill -TERM "$pid" 2>/dev/null || true
    for _ in $(seq 1 10); do
      kill -0 "$pid" 2>/dev/null || break
      sleep 0.3
    done
    kill -0 "$pid" 2>/dev/null && sudo -n kill -KILL "$pid" 2>/dev/null || true
    rm -f "$PIDFILE"
    echo "已停止（已发送 TTL=0 告别包）"
    ;;
  status)
    if alive; then echo "进程：运行中 pid=$(cat "$PIDFILE")"; else echo "进程：未运行"; fi
    echo "--- avahi 上的 _lyra-mdns._udp ---"
    timeout 6 avahi-browse -rtp _lyra-mdns._udp 2>/dev/null | grep -E '^=' \
      | awk -F';' '{printf "  %-10s %-15s port=%s\n", $4, $8, $9}' | sort -u
    ;;
  verify)
    timeout 6 avahi-browse -rtp _lyra-mdns._udp 2>/dev/null | grep -E '^=' \
      | awk -F';' '{printf "  %-10s %-15s port=%s\n", $4, $8, $9}' | sort -u
    ;;
  wire)
    echo "抓包 10 秒（本机发出的 mDNS），统计线上实际宣告的实例："
    sudo -n timeout 10 tcpdump -nn -i "${IFACE:-wlp5s0}" -A \
      "udp port 5353 and src host ${IP}" 2>/dev/null \
      | grep -aoE "[0-9A-F]{8}\._lyra-mdns|CAC131FF|4D453031|B5B0B9C0" \
      | sed 's/\._lyra-mdns//' | sort | uniq -c | sort -rn
    echo "（avahi-browse 只反映本机 avahi 缓存，wire 才是线上真相）"
    ;;
  log)
    tail -n 40 -f "$LOG"
    ;;
  *)
    sed -n '2,20p' "$0"; exit 1 ;;
esac
