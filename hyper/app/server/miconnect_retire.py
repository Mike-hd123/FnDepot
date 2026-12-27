#!/usr/bin/env python3
"""小米 MiConnect 云端设备退役（登出/卸载时清掉 type=20 记录）。

背景：mike-hyper 曾在小米云端登记 deviceType=20 的"智能存储"设备。卸载或登出
时如果不清理，手机文件管理器会一直显示一台连不上的幽灵设备。

协议同 miconnect_publish.py（复用其 signed_call/read_session/read_identity 与
pullDeviceInfo）；DELETE_URI 逆向自澎湃备份 cloud_devices.py:13。

用法：
  python3 miconnect_retire.py [--verify]
退出码：0=已不在云端（含本来就未登记） 1=删除失败/复核仍在 2=本地错误。
幂等：重复执行安全。绝不打印任何凭证。
"""
import argparse
import json
import sys
import uuid

import requests

from miconnect_publish import (API_ORIGIN, DIRECTORY_URI, read_session, read_identity,
                               signed_call, verify)

DELETE_URI = "/appgateway/miot/miconnect_server/MiconnectService/dm/lyra/deleteDevice"


def type20_dids(session_data):
    """云端目录里全部 type=20 设备的 did 集合（只读）。"""
    payload = {"bizCode": 1, "did": "mike-hyper-retire-" + uuid.uuid4().hex,
               "maxNum": 100, "pullType": "DEFAULT"}
    http, response = signed_call(requests.Session(), session_data["cUserId"],
                                 session_data["serviceToken"], session_data["ssecurity"],
                                 DIRECTORY_URI, payload)
    if http != 200 or not isinstance(response, dict):
        raise RuntimeError("directory_unavailable")
    dids = set()
    for entry in (response.get("result") or {}).get("devices") or []:
        try:
            info = json.loads(entry["deviceInfo"])
            if info.get("type") == 20 and isinstance(info.get("did"), str):
                dids.add(info["did"])
        except (ValueError, KeyError, TypeError):
            continue
    return dids


_NOISE = ("DistributedFile", "com.milink.service", "http", "192.168", "1.0", "miconnect")


def _ext_label(ext):
    """从 deviceInfo.ext 里尽力抠出设备显示名（ext 可能是 base64 串，也可能是 {net_service: b64}）。"""
    import base64 as _b64
    import re as _re
    raw_text = ""
    blobs = []
    if isinstance(ext, str):
        blobs.append(ext)
    elif isinstance(ext, dict):
        for v in ext.values():
            if isinstance(v, str):
                blobs.append(v)
    for b in blobs:
        try:
            raw_text += _b64.b64decode(b).decode("utf-8", "ignore")
        except Exception:
            continue
    if not raw_text:
        return ""
    noise = ("DistributedFile", "com.milink.service", "miconnect", "http",
             "192.168", "1.0", "Mijia", "miot")
    for cand in _re.findall(r"[A-Za-z0-9\u4e00-\u9fa5][A-Za-z0-9 _\-\u4e00-\u9fa5]{1,15}", raw_text):
        c = cand.strip()
        if len(c) >= 2 and not any(n in c for n in noise):
            return c
    return ""


def list_devices(session_data, identity_dir):
    """云端目录里的全部存储类（type=20）设备，标注哪个是本机。"""
    me = read_identity(identity_dir)[0]
    payload = {"bizCode": 1, "did": "mike-hyper-list-" + uuid.uuid4().hex,
               "maxNum": 100, "pullType": "DEFAULT"}
    http, response = signed_call(requests.Session(), session_data["cUserId"],
                                 session_data["serviceToken"], session_data["ssecurity"],
                                 DIRECTORY_URI, payload)
    if http != 200 or not isinstance(response, dict):
        raise RuntimeError("directory_unavailable")
    out = []
    for entry in (response.get("result") or {}).get("devices") or []:
        try:
            info = json.loads(entry["deviceInfo"])
        except (ValueError, KeyError, TypeError):
            continue
        if info.get("type") != 20 or not isinstance(info.get("did"), str):
            continue
        out.append({
            "did": info["did"],
            "label": _ext_label(info.get("ext")),
            "state": entry.get("state"),
            "activeTime": entry.get("activeTime"),
            "updateTime": entry.get("updateTime"),
            "current": info["did"] == me,
        })
    out.sort(key=lambda d: (not d["current"], -(d["updateTime"] or 0)))
    return out


def retire(session_data, identity_dir):
    did = read_identity(identity_dir)[0]
    if did not in type20_dids(session_data):
        return "already_absent"
    payload = {"bizCode": 1, "deviceType": 20, "did": did, "originDid": did}
    http, response = signed_call(requests.Session(), session_data["cUserId"],
                                 session_data["serviceToken"], session_data["ssecurity"],
                                 DELETE_URI, payload)
    if http != 200 or not isinstance(response, dict) or response.get("code") != 0:
        raise RuntimeError("deletion_failed: code=%s" % response.get("code"))
    if did in type20_dids(session_data):
        raise RuntimeError("deletion_unconfirmed")
    return "removed"


def retire_did(session_data, did):
    """注销云端目录里的指定设备（别的机器登记过的幽灵设备）。

    本机自己那条仍然走 retire()（用 identity 里的 did）。
    """
    did = str(did or "")
    if not did:
        raise RuntimeError("missing_did")
    if did not in type20_dids(session_data):
        return "already_absent"
    payload = {"bizCode": 1, "deviceType": 20, "did": did, "originDid": did}
    http, response = signed_call(requests.Session(), session_data["cUserId"],
                                 session_data["serviceToken"], session_data["ssecurity"],
                                 DELETE_URI, payload)
    if http != 200 or not isinstance(response, dict) or response.get("code") != 0:
        raise RuntimeError("deletion_failed: code=%s" % (response.get("code") if isinstance(response, dict) else "?"))
    if did in type20_dids(session_data):
        raise RuntimeError("deletion_unconfirmed")
    return "removed"


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--session", required=True, help="miconnect 会话文件路径")
    ap.add_argument("--identity", required=True, help="lyra-identity 目录")
    ap.add_argument("--status", action="store_true", help="只读：查看本机是否已登记在云端目录")
    ap.add_argument("--list", action="store_true", help="只读：列出云端目录里的存储设备（标注本机）")
    ap.add_argument("--did", default="", help="注销云端目录里这一台（按 did），不动本机那条")
    args = ap.parse_args()
    try:
        session_data = read_session(args.session)
        if args.list:
            print(json.dumps({"devices": list_devices(session_data, args.identity)}, ensure_ascii=False))
            return 0
        if args.status:
            did = read_identity(args.identity)[0]
            dids = type20_dids(session_data)
            print(json.dumps({"registered": did in dids, "did": did, "type20_total": len(dids)}))
            return 0
        if args.did:
            print(json.dumps({"cloudDevice": retire_did(session_data, args.did)}))
            return 0
        result = retire(session_data, args.identity)
        print(json.dumps({"cloudDevice": result}))
        return 0
    except Exception as exc:
        # requests 异常可能携带签名 URL/凭证，只输出类别。
        print(json.dumps({"error": "云端设备退役未完成：%s" % type(exc).__name__}, ensure_ascii=False))
        return 2


if __name__ == "__main__":
    sys.exit(main())
