#!/usr/bin/env python3
"""把多用户数据从旧布局迁到「一个用户一个目录」（2026-12-27）。

旧：
    $VAR/users-map.json                     所有用户挤一份（mike 只有 dataRoot、hd123 只有 folders）
    $VAR/user-settings/<uid>.json           每用户设置（另一处）

新：
    $VAR/users/<uid>/profile.json           username / 绑定小米账号 / SMB 凭据 / 授权目录列表
    $VAR/users/<uid>/settings.json          备份 / 日志 / 删除方式 / 保留份数
    $VAR/legacy/                            旧文件挪到这里，保留一个版本后手工清理

特性：
    - 幂等：已存在新文件就跳过，不会覆盖线上数据
    - 只搬不删：旧文件一律移进 legacy/，回滚就是搬回来
    - 字段收敛：两种来源的行都补成同一形状（folders 一定存在、dataRoot 不再落盘）

用法：
    VAR_DIR=/vol1/@appdata/mike-hyper python3 tools/migrate-v2.py [--dry-run]
"""

import argparse
import json
import os
import shutil
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "app", "server"))

import paths  # noqa: E402
import users_map  # noqa: E402

VAR_DIR = paths.VAR_DIR
LEGACY = paths.legacy_dir()
STAMP = time.strftime("%Y%m%d")


def _load_json(path):
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def _write_json(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = "%s.tmp.%d" % (path, os.getpid())
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def _move_to_legacy(src, dry):
    """把旧文件挪进 legacy/（保留原名 + 日期后缀）。"""
    if not os.path.exists(src):
        return ""
    parent = os.path.dirname(os.path.abspath(src))
    # 根目录下的文件直接进 legacy/；子目录（user-settings）按目录名保留一层
    dst_dir = LEGACY if parent.rstrip("/") == VAR_DIR.rstrip("/") else os.path.join(LEGACY, os.path.basename(parent))
    dst = os.path.join(dst_dir, os.path.basename(src) + ".migrated_" + STAMP)
    if dry:
        return "DRY %s -> %s" % (src, dst)
    os.makedirs(dst_dir, exist_ok=True)
    shutil.move(src, dst)
    return "%s -> %s" % (src, dst)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    dry = args.dry_run

    legacy_map = _load_json(os.path.join(VAR_DIR, "users-map.json")) or {}
    legacy_users = legacy_map.get("users") if isinstance(legacy_map.get("users"), dict) else {}

    uids = set(legacy_users.keys())
    settings_dir = os.path.join(VAR_DIR, "user-settings")
    try:
        for name in os.listdir(settings_dir):
            if name.endswith(".json") and name[:-5].isdigit():
                uids.add(name[:-5])
    except OSError:
        pass

    moved = []
    written = []
    skipped = []
    for uid in sorted(uids, key=lambda x: int(x) if str(x).isdigit() else 0):
        uid = str(uid)
        if not uid.isdigit():
            continue
        profile_path = paths.user_profile(uid)
        settings_path = paths.user_settings(uid)
        if os.path.isfile(profile_path) or os.path.isfile(settings_path):
            skipped.append(uid)
            continue
        row = legacy_users.get(uid) if isinstance(legacy_users, dict) else None
        row = row if isinstance(row, dict) else {}
        prof = users_map._normalize(row)
        prof["updatedAt"] = int(time.time())
        old_settings = _load_json(os.path.join(settings_dir, "%s.json" % uid)) or {}
        old_settings.setdefault("schemaVersion", 2)

        if dry:
            written.append("DRY uid=%s profile=%s settings=%s" % (uid, prof, old_settings))
            continue
        _write_json(profile_path, prof)
        _write_json(settings_path, old_settings)
        written.append("uid=%s -> %s" % (uid, paths.user_dir(uid)))

    if not dry:
        moved.append(_move_to_legacy(os.path.join(VAR_DIR, "users-map.json"), dry))
        try:
            for name in os.listdir(settings_dir):
                if name.endswith(".json"):
                    moved.append(_move_to_legacy(os.path.join(settings_dir, name), dry))
            os.rmdir(settings_dir)
        except OSError:
            pass

    print("新布局写入 %d 个用户：%s" % (len(written), ", ".join(written) or "无"))
    if skipped:
        print("跳过（已有新文件）：%s" % ", ".join(skipped))
    print("旧文件移入 legacy：%s" % ("\n  ".join(m for m in moved if m) or "无"))
    print("布局：%s" % paths.users_dir())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
