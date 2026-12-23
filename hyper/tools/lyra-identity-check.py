#!/usr/bin/env python3
"""核对两份 lyra-identity 是否为同一份密钥拷贝（迁移前提检查）。

为什么重要：手机侧的配对信任按 DID+密钥索引。若 mike-hyper 的身份目录是
"同 DID 重新生成"而非"逐文件拷贝"，手机缓存的信任对不上 → 认证反复失败。

用法（NAS 上，只读不写）:
  python3 lyra-identity-check.py <pengpai身份目录> <mike身份目录>
退出码：0=逐字节一致 1=存在差异（打印差异清单） 2=目录不可读。

如何测试: 差异清单按"仅A/仅B/内容不同"三类列出文件名（不打印内容——
密钥文件绝不回显）。真机无关，拷到 NAS 直接跑。
"""
import hashlib
import sys
from pathlib import Path


def digest(path):
    sha = hashlib.sha256()
    with open(path, 'rb') as source:
        for block in iter(lambda: source.read(64 * 1024), b''):
            sha.update(block)
    return sha.hexdigest()


def main():
    if len(sys.argv) != 3:
        print(__doc__)
        return 2
    left, right = Path(sys.argv[1]), Path(sys.argv[2])
    for directory in (left, right):
        if not directory.is_dir():
            print('目录不可读: %s' % directory, file=sys.stderr)
            return 2
    files_left = {p.relative_to(left).as_posix()
                  for p in left.rglob('*') if p.is_file() and not p.is_symlink()}
    files_right = {p.relative_to(right).as_posix()
                   for p in right.rglob('*') if p.is_file() and not p.is_symlink()}
    only_left = sorted(files_left - files_right)
    only_right = sorted(files_right - files_left)
    different = sorted(
        name for name in files_left & files_right
        if digest(left / name) != digest(right / name))
    print('A=%s  文件数 %d' % (left, len(files_left)))
    print('B=%s  文件数 %d' % (right, len(files_right)))
    for label, names in (('仅 A 有', only_left), ('仅 B 有', only_right),
                         ('内容不同', different)):
        for name in names:
            print('[%s] %s' % (label, name))
    if only_left or only_right or different:
        print('结论：不是同一份拷贝。若 B 是重新生成的，手机配对信任会失配——'
              '请用 A 的逐文件拷贝替换 B（停机窗口操作）。')
        return 1
    print('结论：逐字节一致，同一份密钥拷贝 ✓（手机配对信任无缝继承）')
    return 0


if __name__ == '__main__':
    sys.exit(main())
