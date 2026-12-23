"""Restore-task orchestration: materialize the phone's restore mirror tree.

ManagedStorage (managed_storage.py) already maps DFS paths into the restore
overlay whenever <root>/.guicang-restore/active.json exists. This module is
the missing lifecycle half: it creates that mirror tree, points active.json
at it, and tears it down afterwards.

Mirror layout demanded by ManagedStorage._storage_path:
  <root>/.guicang-restore/<dev>/<task>/<directory>/.guicang-restore/<dev>/<task>/<snapshot children>
where <directory> is the storage root's name.

物化方式是【真实目录 + 硬链接】，不是软链接：managed_storage._storage_path
有零符号链接不变式（resolve()!=target 即 'Storage symlink escape'），且
file_md5/remove 的 _parent_fd 逐级 O_NOFOLLOW 打开——软链镜像会被整体拒绝。
硬链接零拷贝、同 inode、完全不动安全护栏。已知副作用：恢复期 getFileMd5
因 st_nlink!=1 被拒（恢复是只读浏览场景，可接受）。快照内部的符号链接
不跟随（os.walk followlinks=False）。

如何测试（无需真机）:
  本地回归: python3 tools/test_regression.py   # 见 test_restore_task_* 断言：
    生成临时备份树 → restore start → 断言镜像布局与 active.json →
    用 ManagedStorage.__new__ 绕过 smbclient 探活、仅填 root/dfs_root/directory，
    调 _storage_path() 验证手机路径已映射进镜像（含越界拒绝）→ stop → 断言清理干净。
  真机测试（换机恢复场景，等捕获后接入 UI）:
    sudo python3 tools/lyra-restore.py start --root <storage根> --device <12位设备号> \
        --snapshot <设备目录>/.AllBackup/<时间戳>
    # 手机进文件管理器 → 设备目录 → 应看到快照内容（只读浏览）；
    # stop 后恢复日常备份视图。观察 lyra-kcp.log 的 storage_trace 'backup_view' 事件。
"""
import json
import os
from pathlib import Path
import re
import secrets

RESTORE_ROOTS = '.guicang-restore'
TASK_ID = re.compile(r'[0-9a-f]{24}')
DEVICE_ID = re.compile(r'[0-9a-f]{12}')


class RestoreTaskError(ValueError):
    pass


def _validate(root, device_id, task_id=None):
    root = Path(root)
    if not root.is_absolute() or root.resolve() != root or not root.is_dir():
        raise RestoreTaskError('storage root must be an existing canonical directory')
    if not DEVICE_ID.fullmatch(device_id or ''):
        raise RestoreTaskError('device id must be 12 lowercase hex')
    if task_id is not None and not TASK_ID.fullmatch(task_id):
        raise RestoreTaskError('task id must be 24 lowercase hex')
    return root


def active_pointer(root):
    return Path(root) / RESTORE_ROOTS / 'active.json'


def read_active(root):
    try:
        data = json.loads(active_pointer(root).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None
    if (isinstance(data, dict) and TASK_ID.fullmatch(str(data.get('taskId', ''))) and
            DEVICE_ID.fullmatch(str(data.get('sourceDeviceId', '')))):
        return data
    return None


def start(root, device_id, snapshot, *, task_id=None):
    """Materialize the mirror and activate it. Returns the task id."""
    root = _validate(root, device_id)
    snapshot = Path(snapshot).resolve(strict=True)
    if not snapshot.is_dir():
        raise RestoreTaskError('snapshot must be an existing directory')
    # 快照必须在设备目录内（防止把任意目录投影给手机）。
    if not snapshot.is_relative_to(root):
        raise RestoreTaskError('snapshot is outside the storage root')
    if read_active(root) is not None:
        raise RestoreTaskError('a restore task is already active (run stop first)')
    task_id = task_id or secrets.token_hex(12)
    share = root / RESTORE_ROOTS / device_id / task_id
    mirror = share / root.name / RESTORE_ROOTS / device_id / task_id
    if share.exists():
        raise RestoreTaskError('task directory already exists')
    mirror.mkdir(parents=True, exist_ok=False)
    for current, directories, files in os.walk(snapshot, followlinks=False):
        relative = Path(current).relative_to(snapshot)
        (mirror / relative).mkdir(exist_ok=True)
        for name in files:
            destination = mirror / relative / name
            if destination.exists():
                continue
            # 硬链接要求同一文件系统：镜像与快照都在 localRoot 下，天然满足。
            os.link(os.path.join(current, name), destination)
    pointer = active_pointer(root)
    pointer.parent.mkdir(parents=True, exist_ok=True)
    temp = pointer.parent / ('.active-%d.tmp' % os.getpid())
    temp.write_text(json.dumps({'taskId': task_id, 'sourceDeviceId': device_id}), encoding='utf-8')
    os.replace(temp, pointer)
    return task_id


def stop(root, device_id=None, task_id=None):
    """Deactivate and remove the mirror tree. Returns the removed task or None."""
    root = _validate(root, device_id or '0' * 12)
    active = read_active(root)
    if active is None:
        return None
    if device_id is not None and active['sourceDeviceId'] != device_id:
        raise RestoreTaskError('active task belongs to another device')
    if task_id is not None and active['taskId'] != task_id:
        raise RestoreTaskError('task id mismatch')
    share = root / RESTORE_ROOTS / active['sourceDeviceId'] / active['taskId']
    active_pointer(root).unlink()
    # 只删镜像树：只删硬链接与空目录，绝不越出 RESTORE_ROOTS（原文件 inode
    # 因 nlink 减一仍被快照持有，不受影响）。topdown=False 时子目录在各自
    # 层级自删，这里只额外摘除"未被下降"的符号链接目录。
    if share.is_dir() and share.is_relative_to(root / RESTORE_ROOTS):
        for current, directories, files in os.walk(share, topdown=False, followlinks=False):
            for name in files:
                os.unlink(os.path.join(current, name))
            for name in directories:
                target = os.path.join(current, name)
                if os.path.islink(target):
                    os.unlink(target)
            os.rmdir(current)
    return active['taskId']


def status(root):
    """Bounded status for operators: never lists snapshot content."""
    active = read_active(root)
    return {'active': bool(active),
            'taskId': active['taskId'] if active else None,
            'sourceDeviceId': active['sourceDeviceId'] if active else None}
