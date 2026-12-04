#!/bin/bash
# woc-net-lib.sh —— woc-lan (ipvlan) 业务网段推导共享库（单一真源）
#
# 双网卡架构（本库只管 woc-lan 主网卡；woc-mgmt 管理 bridge 172.30.x 由 docker.ts 管）：
#   - woc-lan = ipvlan l2，parent=默认路由物理网卡，网段=物理网段。
#     容器网关=真实物理路由器 → 容器能出网；容器与手机同广播域 → 微信备份可用。
#     ⚠️ 段必须与父网卡同段：若用独立段，容器网关(.x.1)在物理网不存在、又无 NAT → 容器出不了网。
#   - 容器 IP 在物理段内自动避撞：排除 网关 / NAS 本机 / ARP 表存活设备 / 其它 woc 实例已占。
#
# 网段来源优先级（woc_net_derive 结果写入 SUBNET/GATEWAY/PARENT 变量）：
#   ① 显式覆盖：WOC_IPVLAN_SUBNET env（高级用户固定段）
#   ② 幂等沿用：宿主已存在 woc-lan docker 网络 → 抓真实在用段（升级不掉段）
#   ③ 自动探测：读默认路由物理网卡的网段+网关（谁装都对，不写死）
#
# 对外函数：
#   woc_net_parent          -> stdout "iface"（默认路由物理网卡）
#   woc_net_derive          -> 设 SUBNET/GATEWAY/PARENT（按上面三级优先级）
#   woc_net_pick_ip [base]  -> stdout 物理段内空闲 IP（排除网关/NAS/ARP/已占；默认从 .240 往下扫）
#   woc_net_persist [file]  -> 写 env 文件（默认 /etc/woc/ipvlan.env），供面板 docker.ts 读

WOC_NET_STATE_FILE='/etc/woc/ipvlan.env'

# 默认路由物理网卡（排除虚拟口；取 /proc/net/route 里 dest=00000000 的 iface）
woc_net_parent() {
  local if
  for if in $(awk '$2=="00000000"{print $1}' /proc/net/route 2>/dev/null); do
    case "$if" in lo|docker0|br-*|veth*|ipvl*|tun*|wg*|br-woc*) continue ;; esac
    ip link show "$if" 2>/dev/null | grep -q 'state UP' || continue
    printf '%s' "$if"; return 0
  done
  return 1
}

# 由 a.b.c.d/24 取前三个八位组 "a.b.c"
woc_net_octets() {
  printf '%s' "$1" | grep -oE '^([0-9]{1,3}\.){3}' | sed 's/\.$//'
}

woc_net_derive() {
  # ① 显式覆盖
  if [ -n "${WOC_IPVLAN_SUBNET:-}" ]; then
    SUBNET="$WOC_IPVLAN_SUBNET"
    PARENT="$(woc_net_parent || true)"
    GATEWAY="$(ip route 2>/dev/null | awk '/^default/{print $3; exit}')"
    [ -z "$GATEWAY" ] && GATEWAY="$(woc_net_octets "$SUBNET").1"
    return 0
  fi

  # ② 沿用已存在 woc-lan（升级幂等，不掉段）
  if command -v docker >/dev/null 2>&1; then
    local exist gw
    exist="$(docker network inspect woc-lan -f '{{(index .IPAM.Config 0).Subnet}}' 2>/dev/null || true)"
    if [ -n "$exist" ]; then
      SUBNET="$exist"
      gw="$(docker network inspect woc-lan -f '{{(index .IPAM.Config 0).Gateway}}' 2>/dev/null || true)"
      GATEWAY="$gw"
      PARENT="$(docker network inspect woc-lan -f '{{index .Options "parent"}}' 2>/dev/null || true)"
      [ -z "$GATEWAY" ] && GATEWAY="$(woc_net_octets "$SUBNET").1"
      return 0
    fi
  fi

  # ③ 自动探测：父网卡物理段 + 物理网关
  PARENT="$(woc_net_parent || true)"
  if [ -n "$PARENT" ]; then
    GATEWAY="$(ip route 2>/dev/null | awk -v p="$PARENT" '/^default/{print $3; exit}')"
    # 父网卡 ip/前缀 -> IP&掩码 算网络基址（适配任意前缀，别硬套 ip 本身/24）
    local cidr ip prefix o1 o2 o3 o4 mask dec net base
    cidr="$(ip -4 addr show "$PARENT" 2>/dev/null | awk '/inet /{print $2; exit}')"
    if [ -n "$cidr" ]; then
      ip="${cidr%/*}"; prefix="${cidr#*/}"
      IFS=. read -r o1 o2 o3 o4 <<< "$ip"
      mask=$(( 0xFFFFFFFF << (32 - prefix) & 0xFFFFFFFF ))
      dec=$(( (o1<<24)|(o2<<16)|(o3<<8)|o4 ))
      net=$(( dec & mask ))
      base="$(printf '%d.%d.%d.%d' $(( (net>>24)&255 )) $(( (net>>16)&255 )) $(( (net>>8)&255 )) $(( net&255 )))"
      SUBNET="$base/$prefix"
    else
      SUBNET='192.168.5.0/24'   # 父网卡无 IP 兜底
    fi
    if [ -z "$GATEWAY" ]; then
      local p; p="$(woc_net_octets "$SUBNET")"; GATEWAY="$p.1"
    fi
    return 0
  fi

  # 彻底失败：退回老默认（等同 1.7.1-1 行为）
  SUBNET='192.168.5.0/24'; GATEWAY='192.168.5.1'; PARENT=''
  return 0
}

# 物理段内挑空闲 IP 给容器（从 base 往下扫到 .2；跳 .1 网关、NAS 本机、ARP 存活、已占）。
# $1=起始尾数(默认 240)；依赖 SUBNET 已由 woc_net_derive 设好。
woc_net_pick_ip() {
  local base="${1:-240}" p start
  p="$(woc_net_octets "$SUBNET")"
  start="$base"
  # 已占用集合：ARP/邻居表存活设备 + 宿主自身各 IP + 网关
  local taken
  taken="$(ip neigh 2>/dev/null | awk '/FAILED|INCOMPLETE/{next} {print $1}'
           ip -o -4 addr show 2>/dev/null | awk '{print $4}' | sed 's#/.*##'
           printf '%s\n' "$GATEWAY" | tr '\n' ' ')"
  local i cand
  for (( i=start; i>=2; i-- )); do
    cand="$p.$i"
    if printf '%s' "$taken" | grep -qw "$cand"; then continue; fi
    # ping 探测二次确认（丢 1 包即认为空闲，快速）
    if ping -c1 -W1 "$cand" >/dev/null 2>&1; then continue; fi
    printf '%s' "$cand"; return 0
  done
  return 1
}

woc_net_persist() {
  local f="${1:-$WOC_NET_STATE_FILE}"
  mkdir -p "$(dirname "$f")" 2>/dev/null || true
  cat > "$f" <<EOF
# 云微 woc-lan (ipvlan) 业务网段（woc-net-lib.sh 自动探测/沿用；可被 WOC_IPVLAN_SUBNET env 覆盖）
# 段=父网卡物理段，容器网关=物理路由器；容器 IP 由面板 docker.ts 在段内自动避撞分配
SUBNET=$SUBNET
GATEWAY=$GATEWAY
PARENT=$PARENT
EOF
  chmod 644 "$f" 2>/dev/null || true
}
