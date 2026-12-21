#!/usr/bin/env python3
"""澎湃备份 1.1.44 目录改名补丁（磁盘单目录方案）。

磁盘上 backups/.guicang-devices 已改名为 backups/guicang-devices（不带点）。
Go 二进制不再认点目录，所以 Python 必须同步：
1. DEVICE_ROOTS: '.guicang-devices' -> 'guicang-devices'
2. path_info(): mType 0 -> 20（NAS 类型）
3. path_info(): 填 mSubPaths（原版恒空，手机显示空目录）

不做任何"下发去点/收回映射"——磁盘真名就是不带点，直接下发即可。

幂等：检测到新 DEVICE_ROOTS 就跳过。
"""
import io
import sys

MARK = '# pengpai-dir-rename'

ROOT_OLD = "DEVICE_ROOTS = '.guicang-devices'"
ROOT_NEW = "DEVICE_ROOTS = 'guicang-devices'" + "  " + MARK

TYPE_ANCHOR = "        return [PathInfo(0, self.share, dfs_path,\n"
TYPE_ADD = "        return [PathInfo(20, self.share, dfs_path,\n"

SUB_OLD = (
    "        state = os.statvfs(self.root)\n"
    "        return [PathInfo(20, self.share, dfs_path,\n"
    "                         state.f_blocks * state.f_frsize, state.f_bavail * state.f_frsize)]\n"
)
SUB_NEW = (
    "        state = os.statvfs(self.root)\n"
    "        total = state.f_blocks * state.f_frsize\n"
    "        avail = state.f_bavail * state.f_frsize\n"
    "        {mark}: 填 mSubPaths，原版恒空导致手机显示空目录\n"
    "        _dir = self.root if device_id is None else (self.active_restore_root(device_id) or self.ensure_device_root(device_id, market_name))\n"
    "        subs = []\n"
    "        try:\n"
    "            for _name in sorted(os.listdir(_dir)):\n"
    "                if _name.startswith('.'):\n"
    "                    continue\n"
    "                if (_dir / _name).is_dir():\n"
    "                    subs.append(PathInfo(0, self.share, dfs_path.rstrip('/') + '/' + _name, total, avail))\n"
    "        except OSError:\n"
    "            pass\n"
    "        return [PathInfo(20, self.share, dfs_path, total, avail, sub_paths=tuple(subs))]\n"
).format(mark=MARK)


def fail(msg):
    sys.stderr.write('rename.patch: ' + msg + '\n')
    sys.exit(1)


def main(path):
    with io.open(path, encoding='utf-8') as h:
        text = h.read()

    if ROOT_NEW in text:
        print('rename.patch: 已打过补丁，跳过')
        return 0

    if ROOT_OLD not in text:
        fail('找不到 DEVICE_ROOTS 锚点（可能已改或版本变化）')
    text = text.replace(ROOT_OLD, ROOT_NEW, 1)

    if TYPE_ANCHOR not in text:
        fail('找不到 mType 锚点')
    text = text.replace(TYPE_ANCHOR, TYPE_ADD, 1)

    if SUB_OLD not in text:
        fail('找不到 mSubPaths 替换块')
    text = text.replace(SUB_OLD, SUB_NEW, 1)

    with io.open(path, 'w', encoding='utf-8') as h:
        h.write(text)
    print('rename.patch: 已改 DEVICE_ROOTS + mType=20 + mSubPaths')
    return 0


if __name__ == '__main__':
    if len(sys.argv) != 2:
        fail('用法: rename.patch.py <managed_storage.py>')
    main(sys.argv[1])
