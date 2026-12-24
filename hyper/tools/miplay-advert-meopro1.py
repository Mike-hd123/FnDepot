#!/usr/bin/env python3
"""在 NAS 上再广播一条 MiPlay（妙播）接收端，用于「同 IP 双服务」实测。

设计要点（都是为了今晚能被手机真正发现、并且能留下证据）：

1. AppData 直接克隆真实 miplay-bridge 广播的那 32 字节模板，只改三处：
   instance-id（4B）、model 字符串、KCP 端口。其余 flags/device_type/
   capability TLV 全部保持与真身一致，避免"形状不对所以手机直接过滤掉"。
2. TXT 记录补齐真身有的字段：AppData / MediumType=8192 / CH / DebugInfo / TS。
   少 MediumType 时手机端通常不把它当妙播接收端。
3. 额外 bind 广播里的 KCP 端口（UDP + TCP）：手机若真的尝试连接，我们能拿到
   源 IP、时间、首包长度/前若干字节 —— 这就是"手机到底认没认这条广播"的铁证。
4. 事件全部写 JSONL，方便事后 grep；不带 --seconds 就无限期广播。

用法（建议用配套的 miplay-advert.sh 起停）：

  sudo python3 miplay-advert-meopro1.py --instance 4D453031 --name MePro1 \
      --ip <本机LAN地址> --port 18832 --log /var/log/miplay-advert-meopro1.jsonl
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import signal
import socket
import struct
import sys
import threading
import time


def _default_ip() -> str:
    """本机 LAN IPv4：不写死开发机网段（可用 LYRA_KCP_HOST 覆盖）。"""
    env = os.environ.get("LYRA_KCP_HOST")
    if env:
        return env
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(("1.1.1.1", 53))
            return s.getsockname()[0]
        finally:
            s.close()
    except OSError:
        return "127.0.0.1"

SERVICE = "_lyra-mdns._udp.local."
MDNS_ADDR = ("224.0.0.251", 5353)

# 真实 miplay-bridge（实例 CAC131FF）的 AppData 模板，32B：
#   flags(2)=0040 device_type(1)=05 instance(4)=cac131ff
#   TLV0 head 0005 192410 0103 | TLV10 connect 0a03 01 <port>
#   TLV1 networking 010180 | TLV2 model 0205 "MePro" | TLV0x25 caps 250103
REAL_TEMPLATE = bytes.fromhex(
    "0040"
    "05"
    "cac131ff"
    "0005192410 0103".replace(" ", "")
    + "0a0301"
    + "daae"
    + "010180"
    + "0205"
    + "4d6550726f"
    + "250103"
)

LOG_LOCK = threading.Lock()


def log_event(path: str, **fields) -> None:
    if not path:
        return
    rec = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S"), **fields}
    line = json.dumps(rec, ensure_ascii=False)
    with LOG_LOCK:
        try:
            with open(path, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except OSError:
            pass
    print(line, flush=True)


def build_app_data(instance: str, model: str, port: int) -> bytes:
    """克隆真身模板，只换 instance / model / kcp 端口。"""
    inst = bytes.fromhex(instance)
    if len(inst) != 4:
        raise ValueError("instance 必须是 4 字节（8 个十六进制字符）")
    body = bytearray(REAL_TEMPLATE)
    body[3:7] = inst
    body[17:19] = struct.pack(">H", port)          # TLV10 的端口（0a 03 01 <port>）
    raw_model = model.encode("utf-8")
    m_idx = body.find(b"\x02\x05" + b"MePro")
    if m_idx < 0:
        raise ValueError("模板里找不到 model TLV")
    body[m_idx:m_idx + 7] = bytes((0x02, len(raw_model))) + raw_model
    return bytes(body)


def encode_name(name: str) -> bytes:
    out = bytearray()
    for label in name.rstrip(".").split("."):
        raw = label.encode("utf-8")
        out.append(len(raw))
        out.extend(raw)
    out.append(0)
    return bytes(out)


def resource(name: str, kind: int, body: bytes, ttl: int) -> bytes:
    return (encode_name(name) + struct.pack(">HHIH", kind, 0x8001, ttl, len(body))
            + body)


def packet(instance: str, model: str, ip: str, port: int, ttl: int) -> bytes:
    fqdn = f"{instance}.{SERVICE}"
    host = f"{instance}.local."
    app = build_app_data(instance, model, port)
    txt_items = [
        b"AppData=" + base64.b64encode(app),
        b"MediumType=8192",
        b"CH=0",
        ("DebugInfo={msg:reply, ifname:test, v4:%s}" % ip).encode(),
        ("TS=%d" % int(time.time() * 1000)).encode(),
    ]
    txt = b"".join(bytes((len(i),)) + i for i in txt_items)
    records = [
        resource(SERVICE, 12, encode_name(fqdn), ttl),
        resource(fqdn, 33, struct.pack(">HHH", 0, 0, 5353) + encode_name(host), ttl),
        resource(fqdn, 16, txt, ttl),
        resource(host, 1, socket.inet_aton(ip), ttl),
    ]
    return (struct.pack(">HHHHHH", 0, 0x8400, 0, len(records), 0, 0)
            + b"".join(records))


def udp_listener(port: int, ip: str, log_path: str, stop: dict) -> None:
    """绑广播里的 KCP 端口：手机真来连就有记录。"""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        sock.bind((ip, port))
    except OSError as exc:
        log_event(log_path, event="udp_bind_failed", port=port, error=str(exc))
        return
    sock.settimeout(1.0)
    log_event(log_path, event="udp_listening", port=port)
    while not stop["flag"]:
        try:
            data, addr = sock.recvfrom(4096)
        except socket.timeout:
            continue
        except OSError:
            break
        log_event(log_path, event="udp_hit", src=addr[0], src_port=addr[1],
                  length=len(data), head=data[:32].hex())
    sock.close()


def tcp_listener(port: int, ip: str, log_path: str, stop: dict) -> None:
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        srv.bind((ip, port))
        srv.listen(8)
    except OSError as exc:
        log_event(log_path, event="tcp_bind_failed", port=port, error=str(exc))
        return
    srv.settimeout(1.0)
    log_event(log_path, event="tcp_listening", port=port)
    while not stop["flag"]:
        try:
            conn, addr = srv.accept()
        except socket.timeout:
            continue
        except OSError:
            break
        try:
            conn.settimeout(1.5)
            try:
                data = conn.recv(64)
            except OSError:
                data = b""
            log_event(log_path, event="tcp_hit", src=addr[0], src_port=addr[1],
                      length=len(data), head=data[:32].hex())
        finally:
            conn.close()
    srv.close()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--instance", default="4D453031", help="8 位十六进制实例 ID")
    ap.add_argument("--name", default="MePro1", help="模型名（手机列表里显示）")
    ap.add_argument("--ip", default=_default_ip())
    ap.add_argument("--port", type=int, default=18832, help="广播里的 KCP 端口")
    ap.add_argument("--seconds", type=float, default=0, help="0 = 一直广播")
    ap.add_argument("--log", default="", help="JSONL 事件日志路径")
    ap.add_argument("--no-listen", action="store_true", help="不绑 KCP 端口")
    args = ap.parse_args()

    inst = args.instance.strip().upper()
    if len(inst) != 8 or any(c not in "0123456789ABCDEF" for c in inst):
        raise SystemExit("--instance 必须是 8 位十六进制")

    app = build_app_data(inst, args.name, args.port)
    log_event(args.log, event="start", instance=inst, name=args.name,
              ip=args.ip, port=args.port, appdata=app.hex())

    stop = {"flag": False}

    def _stop(*_a):
        stop["flag"] = True

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)

    if not args.no_listen:
        threading.Thread(target=udp_listener,
                         args=(args.port, args.ip, args.log, stop),
                         daemon=True).start()
        threading.Thread(target=tcp_listener,
                         args=(args.port, args.ip, args.log, stop),
                         daemon=True).start()

    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
    sock.bind(("0.0.0.0", 5353))
    sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 255)
    sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF,
                    socket.inet_aton(args.ip))
    try:
        mreq = socket.inet_aton(MDNS_ADDR[0]) + socket.inet_aton(args.ip)
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, mreq)
    except OSError as exc:
        log_event(args.log, event="join_group_failed", error=str(exc))
    sock.setblocking(False)

    fqdn = f"{inst}.{SERVICE}".lower()
    host = f"{inst}.local.".lower()
    known = {fqdn, host, SERVICE.lower()}
    start = time.monotonic()
    next_announce = start
    sent = answered = 0
    while not stop["flag"]:
        now = time.monotonic()
        if args.seconds > 0 and now - start > args.seconds:
            break
        if now >= next_announce:
            try:
                sock.sendto(packet(inst, args.name, args.ip, args.port, 120),
                            MDNS_ADDR)
                sent += 1
            except OSError as exc:
                log_event(args.log, event="send_failed", error=str(exc))
            next_announce = now + (2.0 if sent <= 3 else 10.0)
        try:
            data, addr = sock.recvfrom(9000)
        except BlockingIOError:
            time.sleep(0.05)
            continue
        except OSError:
            continue
        if len(data) < 12 or addr[0] == args.ip:
            continue
        try:
            qd = struct.unpack_from(">H", data, 4)[0]
            off = 12
            hit = False
            for _ in range(min(qd, 32)):
                labels = []
                while off < len(data) and data[off]:
                    size = data[off]
                    if size & 0xC0:
                        off = len(data)
                        break
                    labels.append(data[off + 1:off + 1 + size].decode("utf-8", "replace"))
                    off += 1 + size
                off += 5
                if off > len(data):
                    break
                name = ".".join(labels).lower() + "." if labels else ""
                if name in known:
                    hit = True
            if hit:
                sock.sendto(packet(inst, args.name, args.ip, args.port, 120), addr)
                answered += 1
                log_event(args.log, event="query_answered", src=addr[0])
        except (struct.error, ValueError, IndexError):
            continue

    try:
        for _ in range(3):
            sock.sendto(packet(inst, args.name, args.ip, args.port, 0), MDNS_ADDR)
            time.sleep(0.2)
    except OSError:
        pass
    sock.close()
    log_event(args.log, event="stop", announced=sent, answered=answered)
    return 0


if __name__ == "__main__":
    sys.exit(main())
