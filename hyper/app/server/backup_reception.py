#!/usr/bin/env python3
"""备份接收会话（迁移澎湃备份的 backup.reception 行为）。

澎湃备份的接收是 Go 侧会话：waiting_for_files → receiving → verifying → completed/partial/failed，
判定依据是批次目录里的 `descript.xml`（手机写的清单）与 `end`（结束标记）。

本模块用同样的磁盘证据复刻这套状态机（只读扫描，写入只落在本应用自己的 backup-state.json）：
- 没有 `end`            → receiving（手机还在传）
- 有 `end` 且清单一致    → completed（随后做一次校验，结果进 records[]）
- 有 `end` 但大小/文件数对不上 → partial
"""
from __future__ import annotations

import os
import re
import time

import backup_info as bi

END_MARKER = "end"
DESCRIPTOR = "descript.xml"
RECEPTION_KEEP = 60          # 状态里最多留多少条接收记录
RECEIVING_WINDOW = 900       # 无 end 且 15 分钟没动静，判 failed（不再算"还在传"）


def _parse_descriptor(path):
    """解析 descript.xml 的关键字段；解析失败返回空 dict（不影响状态机）。"""
    out = {}
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            text = f.read(2_000_000)
    except OSError:
        return out
    for key, tag in (("device_name", "deviceName"), ("device_id", "deviceId"),
                     ("backup_time", "nasBackupTime"), ("expected_bytes", "size"),
                     ("model", "device"), ("miui", "miuiVersion")):
        m = re.search(r"<%s>([^<]*)</%s>" % (tag, tag), text)
        if m:
            out[key] = m.group(1).strip()
    out["declared_files"] = len(re.findall(r"<bakFile>", text))
    return out


def _scan_batch(path, now):
    """扫描单个批次目录，返回磁盘证据。"""
    total = files = 0
    newest = 0.0
    try:
        for cur, _dirs, names in os.walk(path, followlinks=False):
            for name in names:
                if cur == path and name in (END_MARKER, DESCRIPTOR):
                    continue
                full = os.path.join(cur, name)
                try:
                    st = os.stat(full, follow_symlinks=False)
                except OSError:
                    continue
                total += st.st_size
                files += 1
                newest = max(newest, st.st_mtime)
    except OSError:
        pass
    descriptor = _parse_descriptor(os.path.join(path, DESCRIPTOR))
    has_end = os.path.isfile(os.path.join(path, END_MARKER))
    idle = now - newest if newest else None
    if has_end:
        expected = int(descriptor.get("expected_bytes") or 0)
        # 允许 2% 误差：descript 里的 size 是手机侧估算
        if expected and total < expected * 0.98:
            phase = "partial"
        else:
            phase = "completed"
    elif idle is not None and idle > RECEIVING_WINDOW:
        phase = "failed"
    else:
        phase = "receiving"
    return {"phase": phase, "bytes": total, "files": files,
            "end_marker": has_end, "idle_seconds": int(idle) if idle is not None else None,
            "descriptor": descriptor}


def scan():
    """扫描所有账号的所有设备批次，把接收会话写进 backup-state.json 的 receptions[]。

    多账号时逐个账号目录扫（以前只看第一个账号，接收状态面板会漏账号）。
    """
    pairs = bi._account_device_dirs()
    if not pairs:
        _base, _acc, devdir = bi._find_backup_root()
        pairs = [("", devdir)] if devdir else []
    if not any(d for _f, d in pairs):
        return {"ok": False, "error": "备份目录不可读", "items": []}
    now = time.time()
    rows = []
    devices = []
    for folder, devdir in pairs:
        if not devdir:
            continue
        try:
            for e in os.scandir(devdir):
                if e.is_dir(follow_symlinks=False):
                    devices.append((folder, e))
        except OSError:
            continue
    if not devices:
        return {"ok": False, "error": "无法枚举设备目录", "items": []}
    for folder, dev in devices:
        allb = os.path.join(dev.path, ".AllBackup")
        try:
            batches = [e for e in os.scandir(allb) if e.is_dir(follow_symlinks=False)]
        except OSError:
            continue
        for batch in batches:
            info = _scan_batch(batch.path, now)
            desc = info["descriptor"]
            rows.append({
                "account": folder,
                "device": dev.name,
                "batch": batch.name,
                "phase": info["phase"],
                "bytes": info["bytes"],
                "bytes_human": bi._human(info["bytes"]),
                "files": info["files"],
                "end_marker": info["end_marker"],
                "idle_seconds": info["idle_seconds"],
                "declared_files": desc.get("declared_files") or 0,
                "expected_bytes": int(desc.get("expected_bytes") or 0),
                "phone_device_id": desc.get("device_id") or "",
                "phone_name": desc.get("device_name") or "",
                "backup_time": desc.get("backup_time") or "",
            })
    rows.sort(key=lambda r: (r["phase"] != "receiving", r["batch"]), reverse=True)
    cfg = bi._read_json(bi.OWN_STATE_JSON) or {}
    prev = {(str(r.get("account") or ""), r.get("device"), r.get("batch")): r
            for r in (cfg.get("receptions") or []) if isinstance(r, dict)}
    merged = []
    for row in rows:
        key = (str(row.get("account") or ""), row["device"], row["batch"])
        old = prev.get(key) or {}
        row["first_seen"] = int(old.get("first_seen") or now)
        row["finished_at"] = int(old.get("finished_at") or 0)
        if row["phase"] in ("completed", "partial") and not row["finished_at"]:
            row["finished_at"] = int(now)
            bi.op_log("reception", "%s / %s %s" % (row["device"], row["batch"], row["phase"]),
                      size=row["bytes"], files=row["files"])
        merged.append(row)
    cfg["receptions"] = merged[-RECEPTION_KEEP:]
    bi._write_state(cfg)
    # 完成态且还没校验过的，补一次校验（结果进 records[]）
    for row in merged:
        if row["phase"] != "completed":
            continue
        recs = bi.verify_records()
        if (str(row.get("account") or ""), row["device"], row["batch"]) in recs:
            continue
        try:
            # 设备可能不在「当前生效账号」下：逐个账号试，命中即止
            tried = [row.get("account")] if row.get("account") else []
            for folder in tried + [f for f in (bi.account_folders() or [""]) if f not in tried]:
                if bi.verify_batch(row["device"], row["batch"], account=folder).get("ok"):
                    break
        except Exception:
            pass
    return {"ok": True, "items": merged}


def _row_belongs(row, container):
    """这条接收记录的数据是不是落在这个用户的容器里（按设备目录实际存在判断）。"""
    dev = str(row.get("device") or "")
    if not dev or not container:
        return False
    folder = str(row.get("account") or "")
    base = os.path.join(container, folder) if folder else container
    for sub in ("device", os.path.join("backups", "device"),
                os.path.join("guicang-devices"), os.path.join("backups", "guicang-devices")):
        if os.path.isdir(os.path.join(base, sub, dev)):
            return True
    return False


def status(uid=""):
    cfg = bi._read_json(bi.OWN_STATE_JSON) or {}
    rows = [r for r in (cfg.get("receptions") or []) if isinstance(r, dict)]
    # 多用户：receptions[] 是全局表，不过滤会显示别人账号的设备与批次。
    if uid:
        container = bi._container_dir()
        rows = [r for r in rows if _row_belongs(r, container)]
    rows.sort(key=lambda r: int(r.get("finished_at") or r.get("first_seen") or 0), reverse=True)
    active = [r for r in rows if r.get("phase") == "receiving"]
    return {"active": active[0] if active else None,
            "count": len(rows), "items": rows[:20]}
