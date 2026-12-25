"""广播自检：解码本机发出去的 Lyra mDNS 记录，校验「同一模块控制」的不变量。

为什么需要它：广播现在由两个进程各发一条记录（python 的 mdns_advertiser 发
MediumType=128 给文件管理，rust 的 miplay-rust-bridge 发 MediumType=256 给妙播）。
两条记录必须满足下面四条，否则手机会在两条记录间反复重解析，表现是「会断」：

  1. 实例 ID（短 ID）相同；
  2. kcp_port 相同，且该 UDP 端口真的有进程在监听；
  3. state_version 相同（历史上出现过 119 与 38 打架）；
  4. 两种 MediumType（128 / 256）都在广播里。

退出码 0 = 全部通过；1 = 有问题（输出会写明哪一条不满足）。
用法：python3 lyra_broadcast_check.py [--host 192.168.5.2] [--timeout 12] [--json]
"""

from __future__ import annotations

import argparse
import base64
import json
import re
import socket
import sys
import time


def _decode_app_data(raw: bytes) -> dict:
    """按 lyra 广播的 TLV 结构解出 flags/device/短 ID/kcp_port/state_version。"""
    out: dict = {}
    if len(raw) < 8:
        return out
    flags, device_type = int.from_bytes(raw[0:2], "big"), raw[2]
    out["flags"] = flags
    out["device_type"] = device_type
    out["device_short_id"] = raw[3:7].hex().upper()
    offset = 7
    if flags & 1 and offset + 2 <= len(raw):
        offset += 2  # 头扩展里的连接介质（原版同样是跳过）
    while offset + 2 <= len(raw):
        tag, length = raw[offset], raw[offset + 1]
        offset += 2
        value = raw[offset:offset + length]
        offset += length
        if tag == 10 and len(value) == 3:
            out["kcp_port"] = int.from_bytes(value[1:3], "big")
        elif tag == 35 and length == 2:
            out["state_version"] = int.from_bytes(value, "little")
        elif tag == 2:
            out["name"] = value.decode("utf-8", "replace")
    return out


def collect(host: str, timeout: float) -> dict:
    """抓本机发出的 mDNS 应答，按 MediumType 归集记录。"""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        sock.setsockopt(
            socket.IPPROTO_IP,
            socket.IP_ADD_MEMBERSHIP,
            socket.inet_aton("224.0.0.251") + socket.inet_aton(host),
        )
    except OSError:
        pass
    sock.bind(("", 5353))
    sock.settimeout(1.0)
    records: dict = {}
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            data, sender = sock.recvfrom(9000)
        except socket.timeout:
            continue
        if sender[0] != host:
            continue
        text = data.decode("latin-1")
        encoded = re.search(r"AppData=([A-Za-z0-9+/=]+)", text)
        medium = re.search(r"MediumType=(\d+)", text)
        if not encoded or not medium:
            continue
        raw = base64.b64decode(encoded.group(1) + "=" * (-len(encoded.group(1)) % 4))
        info = _decode_app_data(raw)
        info["medium"] = int(medium.group(1))
        info["bytes"] = len(raw)
        records.setdefault(info["medium"], info)
    sock.close()
    return records


def udp_listening(port: int) -> bool:
    """该 UDP 端口是否有进程在监听（读 /proc/net/udp，不需要权限）。"""
    try:
        with open("/proc/net/udp", encoding="ascii") as handle:
            next(handle, None)
            for line in handle:
                fields = line.split()
                if len(fields) > 1 and int(fields[1].split(":")[1], 16) == port:
                    return True
    except (OSError, ValueError):
        return False
    return False


def check(host: str, timeout: float) -> tuple[bool, list[str], dict]:
    """按 kcp_port 分组校验。

    多账号时每个账号各发一组广播（AppData 里带各自的账号摘要，手机按账号过滤，
    不会互相顶掉）。所以只要求：
      * 每组内部自洽（同一实例 ID、同一 state_version），且该端口真的有进程监听；
      * 「妙播组」（带 MediumType=256 的那组）必须同时有 128 与 256。
    """
    records = collect(host, timeout)
    if not records:
        return False, ["没有抓到任何 Lyra 广播"], records

    groups: dict = {}
    for info in records.values():
        groups.setdefault(info.get("kcp_port"), {})[info["medium"]] = info

    problems: list[str] = []
    primary_port = None
    for port, group in groups.items():
        if 256 in group:
            primary_port = port
            break
    if primary_port is None:
        # 没有 256 说明妙播那条根本没发出去，退而取最大的组作为主组
        primary_port = max(groups, key=lambda p: len(groups[p]))

    for port, group in sorted(groups.items(), key=lambda item: (item[0] is None, item[0])):
        label = f"kcp_port={port}"
        ids = {info["device_short_id"] for info in group.values()}
        if len(ids) != 1:
            problems.append(f"{label} 组内设备短 ID 不一致：" + ", ".join(sorted(ids)))
        versions = {info.get("state_version") for info in group.values()}
        if len(versions) != 1:
            problems.append(
                f"{label} 组内 state_version 不一致："
                + ", ".join(str(v) for v in sorted(versions, key=lambda x: (x is None, x)))
            )
        if not udp_listening(port):
            problems.append(f"{label} 广播了但没有 UDP 监听")
            continue
        if port == primary_port:
            missing = [m for m in (128, 256) if m not in group]
            if missing:
                problems.append(f"{label}（妙播组）缺少 MediumType=" + ", ".join(str(m) for m in missing))
    return (not problems), problems, records


def main() -> int:
    parser = argparse.ArgumentParser(description="Lyra 广播自检")
    parser.add_argument("--host", default="", help="本机 LAN IPv4（默认自动探测）")
    parser.add_argument("--timeout", type=float, default=12.0, help="抓包时长（秒）")
    parser.add_argument("--json", action="store_true", help="输出 JSON")
    args = parser.parse_args()

    host = args.host
    if not host:
        probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            probe.connect(("1.1.1.1", 53))
            host = probe.getsockname()[0]
        except OSError:
            host = "127.0.0.1"
        finally:
            probe.close()

    ok, problems, records = check(host, args.timeout)
    if args.json:
        print(json.dumps({"ok": ok, "host": host, "problems": problems,
                          "records": records}, ensure_ascii=False, default=str))
    else:
        for medium in sorted(records):
            info = records[medium]
            print(
                "MediumType=%s id=%s kcp_port=%s state_version=%s bytes=%s%s"
                % (medium, info.get("device_short_id"), info.get("kcp_port"),
                   info.get("state_version"), info.get("bytes"),
                   (" name=" + info["name"]) if info.get("name") else "")
            )
        for problem in problems:
            print("✗ " + problem)
        if ok:
            print("✓ 广播自检通过（实例 ID / kcp_port / state_version 一致，128 与 256 都在）")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
