#!/usr/bin/env python3
"""给澎湃备份的启动脚本 cmd/main 打补丁。

挂载脚本安装在应用运行环境里（`$DEST/pengpai-patch/`），所以钩子用 `$DEST` 引用，
应用升级后目录结构不变时无需改动。应用以 package 用户运行，`mount` 需要提权，
所以调用 `sudo -n`（配套 /etc/sudoers.d/pengpai-patch）。

幂等：检测到标记就只做「旧写法升级」，不重复插入。
"""
import io
import os
import re
import sys

MARK = '# pengpai-patch'

START_ANCHOR = ' wait_for_socket "$started_pid"\n'
START_ADD = (
    ' {mark}: 服务就绪后挂载公共目录到各设备的 shared/\n'
    ' sudo -n /bin/bash "$PENGPAI_PATCH_DIR/mount-share.sh" reconcile || :\n'
).format(mark=MARK)

STOP_ANCHOR = ' rm -f -- "$PID" "$SOCKET" "$READY" || fail \'无法清理澎湃备份的进程记录或管理连接文件。\'\n'
STOP_ADD = (
    ' {mark}: 服务停止后卸载 shared 挂载\n'
    ' sudo -n /bin/bash "$PENGPAI_PATCH_DIR/mount-share.sh" --umount || :\n'
).format(mark=MARK)

VAR_ANCHOR = 'SERVICE_LOG="$VAR/pengpai-backup.log"\n'
VAR_ADD = 'PENGPAI_PATCH_DIR="$DEST/pengpai-patch"\n'

# 历史写法 → 新写法的升级规则
UPGRADES = (
    ('PENGPAI_PATCH_DIR="/vol2/1000/workspace/pengpai-patch/lib"',
     'PENGPAI_PATCH_DIR="$DEST/pengpai-patch"'),
    ('PENGPAI_PATCH_DIR="/vol2/1000/workspace/pengpai-dirs-plan"',
     'PENGPAI_PATCH_DIR="$DEST/pengpai-patch"'),
    ('mount-share.sh" || :', 'mount-share.sh" reconcile || :'),
)


def fail(msg):
    sys.stderr.write('main.patch: ' + msg + '\n')
    sys.exit(1)


def main(path):
    with io.open(path, encoding='utf-8') as handle:
        text = handle.read()

    if MARK in text:
        upgraded = text
        for old, new in UPGRADES:
            upgraded = upgraded.replace(old, new)
        # 用负向断言确保 sudo 前缀只加一次
        upgraded = re.sub(r'(?<!sudo -n ) /bin/bash "\$PENGPAI_PATCH_DIR/mount-share\.sh"',
                          ' sudo -n /bin/bash "$PENGPAI_PATCH_DIR/mount-share.sh"', upgraded)
        upgraded = re.sub(r'(?:sudo -n ){2,}', 'sudo -n ', upgraded)
        upgraded = upgraded.replace(' reconcile reconcile', ' reconcile')
        if upgraded != text:
            with io.open(path, 'w', encoding='utf-8') as handle:
                handle.write(upgraded)
            print('main.patch: 已把旧钩子升级为新写法')
        else:
            print('main.patch: 已打过补丁，跳过')
        return 0

    for anchor, addition, label in (
        (VAR_ANCHOR, VAR_ADD, 'PENGPAI_PATCH_DIR'),
        (START_ANCHOR, START_ADD, 'start 挂载'),
        (STOP_ANCHOR, STOP_ADD, 'stop 卸载'),
    ):
        if anchor not in text:
            fail('找不到锚点：' + label + '（应用版本可能已变，请重新生成补丁）')
        text = text.replace(anchor, anchor + addition, 1)

    with io.open(path, 'w', encoding='utf-8') as handle:
        handle.write(text)
    print('main.patch: 已写入启动/停止挂载钩子')
    return 0


if __name__ == '__main__':
    if len(sys.argv) != 2:
        fail('用法: main.patch.py <cmd/main 路径>')
    if not os.path.isfile(sys.argv[1]):
        fail('文件不存在: ' + sys.argv[1])
    sys.exit(main(sys.argv[1]))
