"""澎湃备份信息读取（只读）。

数据来源：
- /vol1/@appdata/pengpai.yueqihe/state/application.json —— 设置/保留份数/服务状态
- /vol1/@appdata/pengpai.yueqihe/protocol/connection-status.json —— 设备连接诊断
- <备份根>/<账号目录>/backups/guicang-devices/<设备名--设备ID>/ —— 每台设备目录
  - .AllBackup/<批次时间戳>/ —— 一次备份的全部文件
  - download -> 授权目录投影（补丁建的符号链接）

只读，不修改备份数据。路径不可读时返回 available=false，由界面降级提示。
"""

from __future__ import annotations

import json
import os
import time

BACKUP_STATE = "/vol1/@appdata/pengpai.yueqihe/state"
APP_JSON = os.path.join(BACKUP_STATE, "application.json")
CONN_JSON = "/vol1/@appdata/pengpai.yueqihe/protocol/connection-status.json"

# 备份根目录的候选：application.json 的 roots 优先，其次这些兜底
FALLBACK_ROOTS = [
    "/vol2/1000/backup/PengpaiBackup",
    "/vol1/1000/backup/PengpaiBackup",
]


def _read_json(path):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def _human(n):
    try:
        n = float(n)
    except Exception:
        return "0 B"
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return ("%.1f %s" % (n, unit)) if unit != "B" else ("%d B" % n)
        n /= 1024.0
    return "0 B"


def _dir_size(path, limit_files=200000):
    """目录总字节与文件数。大目录只统计一层，避免卡死。"""
    total = 0
    count = 0
    try:
        for entry in os.scandir(path):
            if count >= limit_files:
                break
            try:
                if entry.is_file(follow_symlinks=False):
                    total += entry.stat(follow_symlinks=False).st_size
                    count += 1
                elif entry.is_dir(follow_symlinks=False):
                    for sub in os.scandir(entry.path):
                        if count >= limit_files:
                            break
                        try:
                            if sub.is_file(follow_symlinks=False):
                                total += sub.stat(follow_symlinks=False).st_size
                                count += 1
                        except OSError:
                            pass
            except OSError:
                pass
    except OSError:
        pass
    return total, count


def _find_backup_root():
    """定位真正含 guicang-devices 的备份根（<root>/<账号>/backups/guicang-devices）。"""
    cfg = _read_json(APP_JSON) or {}
    candidates = []
    for r in (cfg.get("roots") or []):
        if isinstance(r, str) and r.strip():
            candidates.append(os.path.dirname(r.rstrip("/")) or r)
    candidates.extend(FALLBACK_ROOTS)
    seen = set()
    for base in candidates:
        if base in seen:
            continue
        seen.add(base)
        try:
            for acc in os.scandir(base):
                if not acc.is_dir(follow_symlinks=False):
                    continue
                devdir = os.path.join(acc.path, "backups", "guicang-devices")
                if os.path.isdir(devdir):
                    return base, acc.path, devdir
        except OSError:
            continue
    return None, None, None


def _no_perm_hint():
    return ("无读取权限：备份目录属于澎湃备份应用（pengpai.yueqihe）。"
            "请到「文件管理」页点「选择并授权目录」，把备份根目录授权给本应用后即可查看。")


def overview():
    """概览：服务状态、设备数、总占用、保留份数。"""
    if not os.access(os.path.dirname(APP_JSON), os.R_OK):
        return {
            "available": False, "reason": _no_perm_hint(),
            "receiver_enabled": None, "receiver_paused": None,
            "path": "", "retention": None,
            "schedule_enabled": False, "schedule_time": "",
            "device_count": 0, "total_size": 0, "total_size_human": "0 B",
            "hosts": [], "devices": [],
        }
    cfg = _read_json(APP_JSON) or {}
    settings = cfg.get("settings") or {}
    base, accdir, devdir = _find_backup_root()

    devices = []
    total = 0
    if devdir:
        try:
            for d in sorted(os.scandir(devdir), key=lambda e: e.name):
                if not d.is_dir(follow_symlinks=False):
                    continue
                size, files = _dir_size(d.path)
                total += size
                devices.append({
                    "name": d.name,
                    "size": size,
                    "size_human": _human(size),
                    "files": files,
                })
        except OSError:
            pass

    conn = _read_json(CONN_JSON) or {}
    hosts = conn.get("hosts") or []

    readable = bool(devdir) and os.access(devdir, os.R_OK)
    return {
        "available": readable,
        "receiver_enabled": bool(cfg.get("receiverEnabled")),
        "receiver_paused": bool(cfg.get("receiverPaused")),
        "path": settings.get("path") or "",
        "retention": settings.get("retention"),
        "schedule_enabled": bool(settings.get("scheduleEnabled")),
        "schedule_time": settings.get("scheduleTime") or "",
        "device_count": len(devices),
        "total_size": total,
        "total_size_human": _human(total),
        "hosts": hosts,
        "devices": devices,
        "reason": "" if readable else (_no_perm_hint() if devdir else "未找到备份设备目录（备份服务未初始化）"),
    }


def device_detail(name):
    """单台设备的备份批次与文件清单。name 为设备目录名（型号--设备ID）。"""
    if not name or "/" in name or "\\" in name or name.startswith("."):
        return {"ok": False, "error": "设备名非法"}
    base, accdir, devdir = _find_backup_root()
    if not devdir:
        return {"ok": False, "error": "未找到备份设备目录"}
    if not os.access(devdir, os.R_OK):
        return {"ok": False, "error": _no_perm_hint()}
    target = os.path.join(devdir, name)
    if not os.path.isdir(target):
        return {"ok": False, "error": "设备不存在"}
    allb = os.path.join(target, ".AllBackup")
    batches = []
    if os.path.isdir(allb):
        try:
            for b in sorted(os.scandir(allb), key=lambda e: e.name, reverse=True):
                if not b.is_dir(follow_symlinks=False):
                    continue
                size, files = _dir_size(b.path)
                mtime = 0
                try:
                    mtime = int(b.stat(follow_symlinks=False).st_mtime)
                except OSError:
                    pass
                batches.append({
                    "id": b.name,
                    "size": size,
                    "size_human": _human(size),
                    "files": files,
                    "mtime": mtime,
                    "mtime_human": time.strftime("%Y-%m-%d %H:%M", time.localtime(mtime)) if mtime else "",
                })
        except OSError:
            pass

    links = []
    try:
        for e in os.scandir(target):
            if e.is_symlink():
                try:
                    links.append({"name": e.name, "target": os.readlink(e.path)})
                except OSError:
                    pass
    except OSError:
        pass

    size, files = _dir_size(target)
    return {
        "ok": True,
        "name": name,
        "size": size,
        "size_human": _human(size),
        "files": files,
        "batches": batches,
        "linked_dirs": links,
    }
