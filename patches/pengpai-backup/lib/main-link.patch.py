#!/usr/bin/env python3
"""给澎湃备份的启动脚本 cmd/main 打补丁（非 root 版）。

链接脚本安装在应用运行环境里（$DEST/pengpai-patch/link-share.sh），
以应用用户身份直接调用，无需 sudo/systemd/bind mount。
幂等：检测到标记就跳过。
"""
import io
import sys

MARK = '# pengpai-link-patch'

VAR_ANCHOR = 'SERVICE_LOG="$VAR/pengpai-backup.log"\n'
VAR_ADD = 'PENGPAI_LINK_DIR="$DEST/pengpai-patch"\n'

START_ANCHOR = ' wait_for_socket "$started_pid"\n'
START_ADD = (
    ' {mark}: 服务就绪后投影授权目录到各设备\n'
    ' /bin/bash "$PENGPAI_LINK_DIR/link-share.sh" || :\n'
).format(mark=MARK)


def fail(msg):
    sys.stderr.write('main.patch: ' + msg + '\n')
    sys.exit(1)


def main(path):
    with io.open(path, encoding='utf-8') as handle:
        text = handle.read()

    if MARK in text:
        print('main.patch: 已打过补丁，跳过')
        return 0

    for anchor, addition, label in (
        (VAR_ANCHOR, VAR_ADD, 'PENGPAI_LINK_DIR'),
        (START_ANCHOR, START_ADD, 'start 投影'),
    ):
        if anchor not in text:
            fail('找不到锚点：' + label + '（应用版本可能已变，请重新生成补丁）')
        text = text.replace(anchor, anchor + addition, 1)

    with io.open(path, 'w', encoding='utf-8') as handle:
        handle.write(text)
    print('main.patch: 已写入 start 投影钩子')
    return 0


if __name__ == '__main__':
    if len(sys.argv) != 2:
        fail('用法: main.patch.py <cmd/main 路径>')
    main(sys.argv[1])
