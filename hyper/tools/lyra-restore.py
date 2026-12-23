#!/usr/bin/env python3
"""恢复任务管理 CLI（软链物化方案的编排入口）。

用法（在 NAS 上以 root 或 storage 属主运行；storage 根 = lyra-storage.json 的 localRoot）:
  python3 lyra-restore.py start --root <storage根> --device <12位设备号> \
      --snapshot <storage根>/guicang-devices/<设备目录>/.AllBackup/<时间戳>
  python3 lyra-restore.py status --root <storage根>
  python3 lyra-restore.py stop   --root <storage根> [--device <12位设备号>]

如何测试（无需真机）:
  本地: python3 tools/test_regression.py 里的 test_restore_task_* 全链断言
    （start → _storage_path 映射验证 → stop → 清理验证，全自动）。
  真机: start 后手机文件管理器进设备目录应看到快照内容；
    stop 后回到日常备份视图。日志看 lyra-kcp.log 的 backup_view/shared 事件。
"""
import argparse
import sys

import restore_tasks


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=['start', 'stop', 'status'])
    parser.add_argument('--root', required=True, help='storage 根目录（localRoot）')
    parser.add_argument('--device', help='12 位设备号（stop 时校验属主）')
    parser.add_argument('--snapshot', help='start 必填：备份快照目录（.AllBackup/<时间戳>）')
    args = parser.parse_args()
    try:
        if args.action == 'start':
            if not (args.device and args.snapshot):
                parser.error('start 需要 --device 与 --snapshot')
            task = restore_tasks.start(args.root, args.device, args.snapshot)
            print('restore active: task=%s device=%s' % (task, args.device))
            print('手机文件管理器刷新即可看到快照内容；完成后运行 stop。')
        elif args.action == 'stop':
            removed = restore_tasks.stop(args.root, args.device)
            print('restore removed: task=%s' % removed if removed else 'no active restore task')
        else:
            print('restore status: %s' % restore_tasks.status(args.root))
        return 0
    except (restore_tasks.RestoreTaskError, OSError) as error:
        print('failed: %s' % error, file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
