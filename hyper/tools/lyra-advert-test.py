#!/usr/bin/env python3
"""Standalone Lyra mDNS advertiser used only for A/B testing NAS discoverability.

No phone identity is copied. The AppData is the NAS's own header (device_type
0x14, same account digest) plus an explicit, switchable capability tail so we can
compare "with 0x25 01 04/01 01" against "without" from a real phone.

Usage:
  sudo python3 lyra-advert-test.py --instance MEPROT1 --name MePro-Test \
      --ip <本机LAN地址> --kcp-port 55982 --state-version 0x26 \
      --tags 25:04,25:01 --seconds 600

  --tags ""        advertise without any 0x25 capability TLVs (control group)
  --tags 25:04,25:01  the K60 Pro "all devices" capability set

Runs until SIGTERM or --seconds elapse; sends a TTL=0 goodbye on exit.
"""
from __future__ import annotations

import argparse
import base64
import os
import signal
import socket
import struct
import sys
import time


def _default_ip() -> str:
    """本机 LAN IPv4：测试脚本不写死开发机网段（可用 LYRA_KCP_HOST 覆盖）。"""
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


def encode_name(name: str) -> bytes:
    out = bytearray()
    for label in name.rstrip(".").split("."):
        raw = label.encode("utf-8")
        if not 1 <= len(raw) <= 63:
            raise ValueError(f"bad label {label!r}")
        out.append(len(raw))
        out.extend(raw)
    out.append(0)
    return bytes(out)


def resource(name: str, kind: int, body: bytes, ttl: int = 120) -> bytes:
    return (encode_name(name)
            + struct.pack(">HHIH", kind, 0x8001, ttl, len(body))
            + body)


def tlv(kind: int, value: bytes) -> bytes:
    return bytes((kind, len(value))) + value


def build_app_data(*, device_type: int, account_id: int, kcp_port: int,
                   state_version: int, caps: list[tuple[int, bytes]],
                   model: str | None, connection_medium: int | None = 4) -> bytes:
    """Common header + head extension + connect info + optional 0x25 caps."""
    flags = 0x0011  # bit1 = 2-byte account id, bit4 = 3-byte no-group id (unused)
    body = bytearray(struct.pack(">HB", flags, device_type))
    body.extend(b"\xb5\xb0\xb9\xc0")          # NAS device short id (stable)
    body.extend(account_id.to_bytes(2, "big"))

    head = bytearray((0x18 | (connection_medium is not None),))
    if connection_medium is not None:
        head.append(connection_medium)
    head.extend((0x13, 0x00, 0x03))            # capability_flags(同NAS原记录)|index|compat
    body += tlv(0, bytes(head))
    body += tlv(10, b"\x01" + struct.pack(">H", kcp_port))
    body += tlv(1, b"\x20")                    # networking bitmap
    body += tlv(0x23, b"")                     # empty normal service data
    body += tlv(0x23, struct.pack("<H", state_version))
    if model:
        body += tlv(2, model.encode("utf-8"))
    for kind, value in caps:
        body += tlv(kind, value)
    return bytes(body)


def packet(instance: str, host: str, ip: str, app_data: bytes, ttl: int) -> bytes:
    fqdn = f"{instance}.{SERVICE}"
    txt = b"AppData=" + base64.b64encode(app_data)
    if len(txt) > 255:
        raise ValueError("AppData exceeds one TXT string")
    txt_rd = bytes((len(txt),)) + txt
    records = [
        resource(SERVICE, 12, encode_name(fqdn), ttl),
        resource(fqdn, 33, struct.pack(">HHH", 0, 0, 5353) + encode_name(host), ttl),
        resource(fqdn, 16, txt_rd, ttl),
        resource(host, 1, socket.inet_aton(ip), ttl),
    ]
    return struct.pack(">HHHHHH", 0, 0x8400, 0, len(records), 0, 0) + b"".join(records)


def parse_caps(spec: str) -> list[tuple[int, bytes]]:
    caps = []
    for item in (spec or "").split(","):
        item = item.strip()
        if not item:
            continue
        kind_s, _, val_s = item.partition(":")
        kind = int(kind_s, 16) if kind_s.lower().startswith("0x") else int(kind_s, 16)
        caps.append((kind, bytes.fromhex(val_s or "")))
    return caps


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--instance", default="MEPROT1", help="8 hex digits, no dashes")
    ap.add_argument("--name", default="MePro-Test", help="model string")
    ap.add_argument("--ip", default=_default_ip())
    ap.add_argument("--kcp-port", type=int, default=55982)
    ap.add_argument("--state-version", type=lambda s: int(s, 0), default=0x26)
    ap.add_argument("--account-id", type=lambda s: int(s, 0), default=0x3578)
    ap.add_argument("--device-type", type=lambda s: int(s, 0), default=0x14)
    ap.add_argument("--tags", default="25:04,25:01",
                    help='capability TLVs, e.g. "25:04,25:01"; empty = none')
    ap.add_argument("--seconds", type=float, default=600)
    ap.add_argument("--no-groups", action="store_true",
                    help="do not join multicast group (still sends)")
    args = ap.parse_args()

    inst = args.instance.strip().upper()
    if len(inst) != 8 or any(c not in "0123456789ABCDEF" for c in inst):
        raise SystemExit("--instance must be 8 hex digits")
    host = f"{inst}.local."
    caps = parse_caps(args.tags)
    app_data = build_app_data(
        device_type=args.device_type,
        account_id=args.account_id,
        kcp_port=args.kcp_port,
        state_version=args.state_version,
        caps=caps,
        model=args.name,
    )
    print(f"AppData ({len(app_data)}B): {app_data.hex()}", flush=True)
    print(f"caps: {[(k, v.hex()) for k, v in caps]}", flush=True)

    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
    sock.bind(("0.0.0.0", 5353))
    if not args.no_groups:
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 255)
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF,
                        socket.inet_aton(args.ip))
        try:
            mreq = socket.inet_aton(MDNS_ADDR[0]) + socket.inet_aton(args.ip)
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, mreq)
        except OSError as exc:
            print(f"join group failed: {exc}", flush=True)
    sock.setblocking(False)

    stop = {"flag": False}

    def _stop(*_a):
        stop["flag"] = True

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)

    fqdn = f"{inst}.{SERVICE}"
    known = {fqdn.lower(), host.lower(), SERVICE.lower()}
    start = time.monotonic()
    next_announce = start
    sent = answered = 0
    while not stop["flag"]:
        now = time.monotonic()
        if args.seconds > 0 and now - start > args.seconds:
            break
        if now >= next_announce:
            pkt = packet(inst, host, args.ip, app_data, 120)
            try:
                sock.sendto(pkt, MDNS_ADDR)
                sent += 1
            except OSError as exc:
                print(f"send failed: {exc}", flush=True)
            next_announce = now + (2.0 if sent <= 3 else 4.0)
        try:
            data, addr = sock.recvfrom(9000)
        except BlockingIOError:
            time.sleep(0.05)
            continue
        except OSError:
            continue
        if len(data) < 12 or addr[0] == args.ip:
            continue
        # answer matching PTR/SRV/TXT queries with our record set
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
                sock.sendto(packet(inst, host, args.ip, app_data, 120), addr)
                answered += 1
        except (struct.error, ValueError, IndexError):
            continue

    goodbye = packet(inst, host, args.ip, app_data, 0)
    for _ in range(2):
        try:
            sock.sendto(goodbye, MDNS_ADDR)
        except OSError:
            break
    sock.close()
    print(f"done: announced={sent} answered={answered}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
