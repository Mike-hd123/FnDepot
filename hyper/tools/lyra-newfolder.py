#!/usr/bin/env python3
# lyra-newfolder.py — 设备目录层"新建文件夹"重定向守护（路线B: inotify 实时）
#
# 语义（按用户约定）：
#   - 手机在 guicang-devices/<设备>/ 层新建文件夹 → 拦截：
#     真实目录建到 LYRA_NEWFOLDER_TARGET（默认应用 share 下的 share/），设备层留软链指向它。
#   - 软链内部（download 或新建软链里）建子目录 → 不监控、正常创建。
#   - .AllBackup 是真实备份目录，硬性排除，永不 mv。
#   - 目标与源同文件系统(copy 时已确认 device 57)，mv 为原子 rename，写入不丢。
#
# 实现：ctypes 直接调 libc inotify（无第三方依赖），只 watch 设备目录层（maxdepth 1）。
# 事件 IN_CREATE|IN_ISDIR → 延迟稳定 → 排除 .AllBackup/软链 → mv + 建软链。
# 动态新设备目录：watch 备份根 IN_CREATE|IN_ISDIR，发现新设备层自动加 watch。
import ctypes
import json
import os
import re
import select
import signal
import struct
import sys
import time
from pathlib import Path

libc = ctypes.CDLL("libc.so.6", use_errno=True)

IN_CREATE = 0x00000100
IN_ISDIR = 0x40000000
IN_MOVED_TO = 0x00000080
IN_CLOSE_WRITE = 0x00000008
IN_ONLYDIR = 0x01000000
EVENT_FMT = "iIII"          # wd, mask, cookie, len
EVENT_SIZE = struct.calcsize(EVENT_FMT)

VAR_DIR = Path(os.environ.get("TRIM_PKGVAR", "/var/apps/mike-hyper/var"))
STORAGE = VAR_DIR / "lyra-storage.json"
ENV_FILE = VAR_DIR / "env"
LOG = VAR_DIR / "lyra-newfolder.log"
SETTLE = 0.4                # 事件到处理的稳定延迟(秒)
EXCLUDE = {".AllBackup", ".recycle", ".pengpai-backup-managed",
           ".guicang-managed", ".guicang-restore", ".guicang-trash"}


def share_root():
    root = os.environ.get("SHARE_ROOT") or os.environ.get("MH_SHARE_ROOT") or ""
    if root:
        return Path(root.rstrip("/"))
    raw = os.environ.get("TRIM_DATA_SHARE_PATHS") or ""
    for item in raw.split(":"):
        item = item.strip().rstrip("/")
        if item and not item.startswith("/vol0/"):
            return Path(item)
    return Path("/var/apps/mike-hyper/shares/mike-hyper")


def log(msg):
    try:
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%m-%d %H:%M:%S')} {msg}\n")
    except OSError:
        pass


def read_target():
    """可配置目标：env LYRA_NEWFOLDER_TARGET > env文件 > 默认 share/share。"""
    t = os.environ.get("LYRA_NEWFOLDER_TARGET", "")
    if not t and ENV_FILE.exists():
        for line in ENV_FILE.read_text(encoding="utf-8", errors="replace").splitlines():
            if line.startswith("LYRA_NEWFOLDER_TARGET="):
                t = line.split("=", 1)[1].strip()
                break
    return t or str(share_root() / "share")


def find_backups_root():
    if not STORAGE.exists():
        return None
    try:
        d = json.loads(STORAGE.read_text(encoding="utf-8"))
    except Exception:
        return None
    lr = d.get("localRoot", "")
    if lr.endswith("/backups"):
        return Path(lr[:-len("/backups")]) / "backups"
    if "/backups/" in lr:
        return Path(lr.split("/backups/")[0]) / "backups"
    return None


def inotify_init():
    fd = libc.inotify_init1(os.O_NONBLOCK | os.O_CLOEXEC)
    if fd < 0:
        raise OSError(ctypes.get_errno(), "inotify_init1 failed")
    return fd


def add_watch(fd, path, mask=IN_CREATE | IN_ISDIR | IN_ONLYDIR):
    wd = libc.inotify_add_watch(fd, os.fsencode(path), mask)
    if wd < 0:
        raise OSError(ctypes.get_errno(), f"add_watch failed: {path}")
    return wd


def rm_watch(fd, wd):
    libc.inotify_rm_watch(fd, wd)


def process_new_dir(dev_dir: Path, name: str, target: Path):
    """设备层新建目录 → mv 到 target + 建软链。硬性排除特殊目录。"""
    if name in EXCLUDE or name.startswith("."):
        return
    src = dev_dir / name
    if not src.is_dir() or src.is_symlink():
        return
    dst = target / name
    time.sleep(SETTLE)                     # 等 mkdir 完全落盘
    if not src.is_dir() or src.is_symlink():
        return
    if dst.exists() or dst.is_symlink():
        # 目标已存在同名：为避免覆盖，加设备后缀
        suffix = re.sub(r"[^A-Za-z0-9_-]", "_", dev_dir.name)
        dst = target / f"{name}-{suffix}"
        if dst.exists() or dst.is_symlink():
            log(f"跳过 {dev_dir.name}/{name}：目标同名已存在")
            return
    try:
        os.rename(src, dst)                # 原子 mv（同文件系统）
        os.symlink(dst, src)               # 原位建软链
        try:
            os.chown(src, 887, 901)        # mike-hyper:AppUsers（与设备目录一致）
        except OSError:
            pass
        log(f"重定向 {dev_dir.name}/{name} -> {dst}")
    except OSError as e:
        log(f"处理失败 {dev_dir.name}/{name}: {e}")


def main():
    backups = find_backups_root()
    if not backups or not backups.exists():
        log("找不到 backups 根，退出")
        return 1
    real = backups / "guicang-devices"
    if not real.exists():
        log("找不到 guicang-devices，退出")
        return 1
    target = Path(read_target())
    target.mkdir(parents=True, exist_ok=True)
    log(f"启动 backups={backups} target={target}")

    fd = inotify_init()
    wd_map = {}                            # wd -> Path(被watch的目录)
    # watch 备份根(发现新设备) + 现有设备层
    wd_map[add_watch(fd, real)] = real
    for d in real.iterdir():
        if d.is_dir() and not d.is_symlink():
            wd_map[add_watch(fd, d)] = d
            log(f"watch 设备层 {d.name}")

    def stop(*_):
        try:
            os.close(fd)
        except OSError:
            pass
        sys.exit(0)
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)

    while True:
        try:
            r, _, _ = select.select([fd], [], [], 5)
            if not r:
                continue
            data = os.read(fd, 64 * 1024)
        except OSError as e:
            log(f"read 错误: {e}")
            time.sleep(1)
            continue
        off = 0
        while off + EVENT_SIZE <= len(data):
            wd, mask, cookie, length = struct.unpack_from(EVENT_FMT, data, off)
            off += EVENT_SIZE
            name_raw = data[off:off + length].split(b"\0", 1)[0]
            off += length
            if not (mask & (IN_CREATE | IN_MOVED_TO)) or not (mask & IN_ISDIR):
                continue
            try:
                name = os.fsdecode(name_raw)
            except Exception:
                continue
            watched = wd_map.get(wd)
            if watched is None:
                continue
            if watched == real:
                # 设备层本身新建了设备目录 → 加 watch
                newdev = real / name
                if newdev.is_dir() and not newdev.is_symlink() and newdev not in wd_map.values():
                    try:
                        wd_map[add_watch(fd, newdev)] = newdev
                        log(f"watch 新设备层 {name}")
                    except OSError:
                        pass
                continue
            # 设备层内新建目录 → 重定向
            process_new_dir(watched, name, target)


if __name__ == "__main__":
    raise SystemExit(main())
