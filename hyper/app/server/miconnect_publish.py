#!/usr/bin/env python3
"""小米 MiConnect 云端设备注册（deviceType=20 → 手机「智能存储」）。

协议逆向自小米互联（澎湃）的 protocol/：
  ui_bridge.publish / identity_protocol / native_frames / qr_directory_probe.signed_call

复用 mike-hyper 现有的 miconnect 会话与 lyra-identity，不需要重新扫码登录。
用法：
  /usr/bin/python3 app/server/miconnect_publish.py [--verify]
退出码 0 表示云端返回 code=0（注册成功）。绝不打印任何凭证。
"""
import argparse
import base64
import hashlib
import json
import os
from pathlib import Path
import secrets
import socket
import string
import struct
import sys
import time
import uuid

import requests
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

API_ORIGIN = "https://idm.api.io.mi.com"
UPDATE_URI = "/appgateway/miot/miconnect_server/MiconnectService/dm/lyra/updateDevice"
DIRECTORY_URI = "/appgateway/miot/miconnect_server/MiconnectService/dm/lyra/pullDeviceInfo"

HOME_DIR = Path(os.environ.get("VAR_DIR") or os.environ.get("TRIM_PKGVAR")
                or "/var/apps/mike-hyper/var")
SESSION_FILE = HOME_DIR / "hc-data/hyperconnect-continuity/session.json"
IDENTITY_DIR = HOME_DIR / "lyra-identity"

TRUSTED_DEVICE_FIELDS = {
    1: ("device_name", "string"), 2: ("device_type", "uint32"), 3: ("device_id", "bytes"),
    4: ("account_id", "bytes"), 5: ("br_mac", "string"), 6: ("wifi_mac", "string"),
    7: ("softbus_features", "uint32"), 8: ("state_version", "uint32"),
    9: ("mdns_online_code", "uint32"), 10: ("os_type", "uint32"), 11: ("product_id", "string"),
    12: ("lyra_version", "string"), 13: ("adv_key", "bytes"), 14: ("business_services", "message"),
    15: ("trusted_group_info", "message"), 16: ("screen_state", "uint32"),
    17: ("online_codes", "message"), 18: ("mtu", "uint32"), 19: ("build_region", "string"),
    20: ("market_name", "string"), 21: ("medium_types", "uint32"), 22: ("slave_devices", "message"),
    23: ("device_id_short", "bytes"), 24: ("model_name", "string"), 25: ("kcp_port", "uint32"),
    26: ("wifi_switch", "uint32"), 27: ("wifi_connect_status", "uint32"),
    28: ("ble_switch", "uint32"), 29: ("lyra_switch", "uint32"), 30: ("miss_ver", "string"),
    31: ("miss_did", "string"), 32: ("uni_did", "string"), 33: ("uid", "uint32"),
    34: ("os_version", "string"), 35: ("ip", "string"), 36: ("ssid", "string"),
    37: ("real_device_name", "string"), 38: ("remote_mtu", "uint32"),
    39: ("origin_account_id", "bytes"), 40: ("trusted_types", "uint32"),
}


def b64(value):
    return base64.b64encode(value).decode("ascii")


def varint(value):
    if type(value) is not int or not 0 <= value <= 0xffffffffffffffff:
        raise ValueError("Varint requires uint64")
    out = bytearray()
    while value >= 128:
        out.append((value & 127) | 128)
        value >>= 7
    out.append(value)
    return bytes(out)


def encode_field(number, value, kind):
    if not 1 <= number <= 0x1fffffff:
        raise ValueError("Invalid field number")
    if kind == "uint32":
        if type(value) is not int or not 0 <= value <= 0xffffffff:
            raise ValueError("Expected uint32")
        return varint(number << 3) + varint(value)
    if kind == "string":
        if not isinstance(value, str):
            raise ValueError("Expected string")
        value = value.encode("utf-8")
    if not isinstance(value, bytes):
        raise ValueError("Expected bytes")
    return varint((number << 3) | 2) + varint(len(value)) + value


def encode_trusted_device(values):
    by_name = {name: (number, kind) for number, (name, kind) in TRUSTED_DEVICE_FIELDS.items()}
    unknown = set(values) - set(by_name)
    if unknown:
        raise ValueError("Unknown named fields: " + ", ".join(sorted(unknown)))
    output = []
    for name, value in sorted(values.items(), key=lambda item: by_name[item[0]][0]):
        number, kind = by_name[name]
        seq = value if name in {"business_services", "slave_devices", "online_codes"} and isinstance(value, list) else [value]
        output.extend(encode_field(number, item, kind) for item in seq)
    return b"".join(output)


def encode_request(signing_uri, payload, security):
    """AES-GCM 加密请求并生成签名；返回的 session_key 不得记录或打印。"""
    minute = int(time.time() // 60)
    nonce = secrets.token_bytes(8) + struct.pack(">I", minute)
    session_key = hashlib.sha256(base64.b64decode(security, validate=True) + nonce).digest()
    iv = secrets.token_bytes(12)
    marker = "".join(secrets.choice(string.ascii_letters + string.digits) for _ in range(10))
    plaintext = payload if isinstance(payload, bytes) else json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()
    encrypted = b64(iv + AESGCM(session_key).encrypt(iv, plaintext, None))
    signing_text = f"POST&{signing_uri}&data={encrypted}&rc4_hash__={marker}&{b64(session_key)}"
    form = {"_nonce": b64(nonce), "signature": b64(hashlib.sha256(signing_text.encode()).digest()),
            "rc4_hash__": marker, "data": encrypted}
    return form, session_key


def decode_response(body, key):
    raw = base64.b64decode(body)
    if len(raw) < 28:
        raise ValueError("Encrypted response is truncated")
    return AESGCM(key).decrypt(raw[:12], raw[12:], None)


def signed_call(session, user, token, security, uri, payload, timeout=20):
    form, key = encode_request(uri, payload, security)
    response = session.post(API_ORIGIN + "/app" + uri, data=form, headers={
        "Cookie": "cUserId=" + user + ";serviceToken=" + token,
        "SHA-ALGORITHM": "HASH-SHA256",
        "MIOT-ENCRYPT-ALGORITHM": "ENCRYPT-AES",
        "X-Trace-Id": uuid.uuid4().hex,
    }, timeout=timeout)
    return response.status_code, json.loads(decode_response(response.text, key))


def read_session(path):
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if data.get("sid") != "miconnect":
        raise RuntimeError(f"会话 sid 不是 miconnect（实际为 {data.get('sid')}）")
    for key in ("cUserId", "serviceToken", "ssecurity", "userId"):
        if not data.get(key):
            raise RuntimeError("miconnect 会话缺少必要字段：" + key)
    return data


def read_identity(identity_dir):
    d = Path(identity_dir)
    raw_hash = (d / "device-hash.bin").read_bytes()
    if len(raw_hash) != 32:
        raise RuntimeError("device-hash.bin 不是 32 字节")
    did = base64.urlsafe_b64encode(raw_hash).decode("ascii").rstrip("=")
    uni_did = (d / "uni-did.txt").read_text(encoding="utf-8").strip()
    version = json.loads((d / "discovery-version.json").read_text(encoding="utf-8")).get("state_version", 1)
    account_uid = str(json.loads((d / "account-uid.json").read_text(encoding="utf-8")).get("account_uid", "")).strip()
    if not account_uid.isdigit():
        raise RuntimeError("account-uid.json 缺少合法的 account_uid")
    return did, raw_hash, uni_did, int(version), account_uid


def service_frame(name, app_name, trusted_types=1):
    """business_services 里的单个服务描述（Protobuf）。"""
    return (encode_field(1, name, "string") + encode_field(2, app_name, "string")
            + encode_field(4, trusted_types, "uint32"))


def local_ipv4():
    # 优先默认路由，避免 192.168.5.1 被 EasyTier 等虚拟网接管后把
    # 云端登记 IP 写成 tun 地址（手机端智能存储会按这个 IP 连接 KCP）。
    for target in (("8.8.8.8", 80), ("192.168.5.1", 80)):
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                s.connect(target)
                return s.getsockname()[0]
            finally:
                s.close()
        except OSError:
            continue
    return "127.0.0.1"


def publish(session_data, identity_dir, name="MePro", host=None, kcp_port=49520, full=False):
    did, raw_hash, uni_did, state_version, account_uid = read_identity(identity_dir)
    hex_id = raw_hash.hex().upper().encode("ascii")
    values = {
        "device_name": name,
        "device_type": 20,
        "device_id": hex_id,
        "device_id_short": hex_id[:8],
        "model_name": "小米存储",
        "os_version": "1.0",
        "medium_types": 128,
        "kcp_port": kcp_port,
        "ip": host or local_ipv4(),
        "uni_did": uni_did,
        "state_version": state_version,
        "mtu": 16383,
        "business_services": [service_frame("DistributedFile", "com.milink.service")],
    }
    if full:
        # 实测发现：文件管理器只认澎湃备份写的那 13 个字段的帧（216B）。
        # 多写 account_id/origin_account_id/lyra_switch/trusted_types 时，备份里能用、
        # 文件管理器却不列。默认按 13 字段最小集发布，full=True 才加扩展字段。
        values.update({
            "account_id": hashlib.sha256(account_uid.encode()).hexdigest().upper().encode("ascii"),
            "origin_account_id": account_uid.encode("ascii"),
            "trusted_types": 1,
            "lyra_switch": 1,
        })
    frame = encode_trusted_device(values)
    inner = {"did": did, "type": 20, "ext": {"net_service": b64(frame)}}
    payload = {"bizCode": 1, "did": did, "originDid": did, "deviceType": 20,
               "deviceInfo": json.dumps(inner, ensure_ascii=False, separators=(",", ":")),
               "pushPolicy": 0}
    http, response = signed_call(requests.Session(), session_data["cUserId"],
                                 session_data["serviceToken"], session_data["ssecurity"],
                                 UPDATE_URI, payload)
    return http, response, did


def verify(session_data, did):
    payload = {"bizCode": 1, "did": "mike-hyper-probe-" + uuid.uuid4().hex, "maxNum": 100, "pullType": "DEFAULT"}
    http, response = signed_call(requests.Session(), session_data["cUserId"],
                                 session_data["serviceToken"], session_data["ssecurity"],
                                 DIRECTORY_URI, payload)
    devices = []
    for entry in (response.get("result") or {}).get("devices") or []:
        try:
            info = json.loads(entry["deviceInfo"])
            if info.get("type") == 20:
                devices.append(info.get("did"))
        except (ValueError, KeyError, TypeError):
            continue
    return http, response.get("code"), did in devices, len(devices)


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--session", default=str(SESSION_FILE))
    ap.add_argument("--identity", default=str(IDENTITY_DIR))
    ap.add_argument("--name", default="MePro")
    ap.add_argument("--host", default=None)
    ap.add_argument("--kcp-port", type=int, default=49520)
    ap.add_argument("--full", action="store_true", help="附带 account_id/lyra_switch 等扩展字段")
    ap.add_argument("--verify", action="store_true", help="注册后调 pullDeviceInfo 复核 type==20")
    args = ap.parse_args()

    try:
        session_data = read_session(args.session)
        http, response, did = publish(session_data, args.identity, args.name, args.host, args.kcp_port, args.full)
        print(f"updateDevice: http={http} code={response.get('code')} message={response.get('message', '')}")
        if http != 200 or response.get("code") != 0:
            return 1
        if args.verify:
            vhttp, vcode, present, total = verify(session_data, did)
            print(f"pullDeviceInfo: http={vhttp} code={vcode} type20_count={total} self_registered={present}")
            return 0 if present else 1
        return 0
    except Exception as exc:
        print(f"failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
