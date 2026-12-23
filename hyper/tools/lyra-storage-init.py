#!/usr/bin/env python3
"""Create or repair the private lyra-storage.json for the smart-storage stack.

Consumed by tools/lyra-smb.sh (renders smb.conf + smbpasswd) and by
native_udp_server.py --storage-config (ManagedStorage validates it, including
the accountKey binding to the authorized Xiaomi account).

Idempotent: an existing file keeps its user/password/port/enabled values
unless --rotate-password is given. The accountKey is always recomputed from
--uid so a repaired file never drifts from the logged-in account.

用法:
  python3 lyra-storage-init.py --storage-json <路径> --local-root <共享目录> \
      --uid <小米数字UID> [--user mikehyper] [--port 1445] [--rotate-password]
"""
import argparse
import hashlib
import json
import os
import re
import stat
import sys
from pathlib import Path

FIELDS = {'user', 'password', 'port', 'share', 'directory', 'localRoot'}


def storage_account_key(uid):
    return hashlib.sha256(b'guicang/storage-account/v1\0' + uid.encode('ascii')).hexdigest()


def main():
    parser = argparse.ArgumentParser(description='Create the private storage configuration.')
    parser.add_argument('--storage-json', required=True)
    parser.add_argument('--local-root', default=None,
                        help='共享目录（必须是已存在的目录；不再自动创建父级，如 PengpaiBackup）')
    parser.add_argument('--from-authorized', action='store_true',
                        help='从 TRIM_DATA_ACCESSIBLE_PATHS 取第一个已存在的授权目录作为 local-root')
    parser.add_argument('--create', action='store_true',
                        help='允许在缺失时创建 local-root（默认不创建）')
    parser.add_argument('--uid', required=True, help='authorized Xiaomi numeric account uid')
    parser.add_argument('--user', default=None, help='SMB user (default: keep existing, else mikehyper)')
    parser.add_argument('--password', default=None, help='SMB password (default: keep existing, else random)')
    parser.add_argument('--port', type=int, default=None, help='SMB port (default: keep existing, else 1445)')
    parser.add_argument('--share', default='XiaomiStorage')
    parser.add_argument('--rotate-password', action='store_true')
    options = parser.parse_args()

    if not options.uid.isascii() or not options.uid.isdigit():
        parser.error('--uid must be the numeric Xiaomi account uid')
    if options.from_authorized and not options.local_root:
        for item in (os.environ.get('TRIM_DATA_ACCESSIBLE_PATHS') or '').split(os.pathsep):
            if item.strip() and Path(item.strip()).is_dir():
                options.local_root = item.strip()
                break
    if not options.local_root:
        parser.error('需要 --local-root 或 --from-authorized')
    local_root = Path(options.local_root).expanduser().resolve(strict=False)
    if not local_root.is_absolute() or local_root == Path('/'):
        parser.error('--local-root must be an absolute directory path')
    directory = local_root.name
    if not directory or any(c in directory for c in '/\\\r\n\0') or directory.startswith('.'):
        parser.error('the final path component of --local-root becomes the storage directory name'
                     ' and must be a plain name')
    if not local_root.is_dir():
        if not options.create:
            parser.error('local-root 不存在：%s（默认不创建；确需创建请加 --create）' % local_root)
        local_root.mkdir(parents=True, exist_ok=True)

    existing = {}
    target = Path(options.storage_json)
    try:
        existing = json.loads(target.read_text(encoding='utf-8'))
        if not isinstance(existing, dict):
            raise ValueError
    except FileNotFoundError:
        pass
    except (ValueError, OSError) as error:
        sys.exit('拒绝覆盖无法解析的旧配置 %s：%s' % (target, type(error).__name__))

    import secrets
    user = options.user or existing.get('user') or 'mikehyper'
    password = options.password or existing.get('password')
    if not password or options.rotate_password:
        password = secrets.token_urlsafe(24)
    port = options.port or existing.get('port') or 1445
    if not re.fullmatch(r'[a-z0-9_.-]+', user or ''):
        sys.exit('SMB 用户名只能包含小写字母/数字/._-')
    if any(c in password for c in '\r\n\0') or not password:
        sys.exit('SMB 密码包含非法字符')
    if not isinstance(port, int) or not 1024 <= port <= 65535:
        sys.exit('SMB 端口必须在 1024..65535')

    config = {'user': user, 'password': password, 'port': port,
              'share': options.share, 'directory': directory,
              'localRoot': str(local_root), 'accountKey': storage_account_key(options.uid)}
    if existing.get('enabled') is False:
        config['enabled'] = False

    # 仅属主可读（ManagedStorage 校验 0600；放宽会被判定 Invalid private storage configuration）
    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'w', encoding='utf-8') as output:
        json.dump(config, output, ensure_ascii=False, indent=2)
        output.write('\n')
    os.chmod(target, 0o600)

    print('OK %s' % target)
    print('  user=%s port=%d share=%s directory=%s' % (user, port, options.share, directory))
    print('  localRoot=%s' % local_root)
    print('  accountKey=%s…（uid=%s）' % (config['accountKey'][:12], options.uid))
    print('  密码已%s，不回显；如需更换用 --rotate-password' %
          ('沿用旧值' if (existing.get('password') and not options.rotate_password) else '生成'))
    if not existing:
        print('  下一步：bash tools/lyra-smb.sh start && bash tools/lyra-kcp.sh start')


if __name__ == '__main__':
    main()
