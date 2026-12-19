"""Private application SMB instance and a confined NAS-local metadata provider."""
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat
import subprocess

from dfs_rpc_service import SambaUserInfo, PathInfo

DEVICE_ROOTS = '.guicang-devices'
RESTORE_ROOTS = '.guicang-restore'
BACKUP_FOLDERS = ('.AllBackup', '.AppBackup')
DEVICE_ID = re.compile(r'[0-9a-f]{12}')
DEVICE_DIRECTORY_NAME = re.compile(r'(?:[A-Za-z0-9_ \u4e00-\u9fff-]{1,32}--)?([0-9a-f]{12})')


def backup_device_directory_name(market_name, device_id):
    if not isinstance(market_name, str):
        return device_id
    label = re.sub(r'[^A-Za-z0-9_\u4e00-\u9fff-]', ' ', market_name)
    label = ' '.join(label.split())[:32].strip(' -_')
    return label + '--' + device_id if label else device_id


def storage_account_key(uid):
    if not isinstance(uid, str) or not uid.isascii() or not uid.isdigit():
        raise ValueError('Invalid authorized Xiaomi account')
    return hashlib.sha256(b'guicang/storage-account/v1\0' + uid.encode('ascii')).hexdigest()


class ManagedStorage:
    def __init__(self, configuration, account_key=None):
        path = Path(configuration)
        if path.is_symlink():
            raise ValueError('Invalid private storage configuration')
        info = path.stat()
        if stat.S_IMODE(info.st_mode) & 0o077:
            raise ValueError('Storage configuration must be private')
        config = json.loads(path.read_text(encoding='utf-8'))
        if config.pop('accountKey', None) != account_key:
            raise ValueError('File service belongs to another account')
        expected = {'user', 'password', 'port', 'share', 'directory', 'localRoot'}
        if set(config) - {'enabled'} != expected or config.get('enabled', True) is not True:
            raise ValueError('Invalid storage configuration fields')
        self.user = config['user']
        self.password = config['password']
        self.port = config['port']
        self.share = config['share']
        self.directory = config['directory']
        self.root = Path(config['localRoot'])
        if (not isinstance(self.user, str) or not re.fullmatch(r'[a-z0-9_.-]+', self.user) or
                not isinstance(self.password, str) or not self.password or any(c in self.password for c in '\r\n\0')):
            raise ValueError('Invalid dedicated storage account')
        if type(self.port) is not int or not 1024 <= self.port <= 65535:
            raise ValueError('Invalid dedicated SMB port')
        if self.share != 'XiaomiStorage' or self.directory != self.root.name or any(c in self.directory for c in '/\\\r\n\0'):
            raise ValueError('Invalid dedicated storage root')
        if not self.root.is_absolute() or not self.root.is_dir() or self.root.resolve() != self.root:
            raise ValueError('Invalid local storage directory')
        self.dfs_root = '/' + self.share + '/' + self.directory
        # Read-only check against the same independent SMB endpoint advertised to
        # the phone. No administrator password or global SMB configuration is used.
        command = ['smbclient', '//127.0.0.1/' + self.share, '-p', str(self.port), '-m', 'SMB3',
                   '-U', self.user, '-c', 'ls']
        probe = subprocess.run(command, input=(self.password + '\n').encode(), capture_output=True, timeout=10)
        if probe.returncode or b'NT_STATUS_' in probe.stdout + probe.stderr:
            raise ValueError('Dedicated SMB endpoint is unavailable')

    def device_root(self, device_id, market_name=None):
        if not isinstance(device_id, str) or not DEVICE_ID.fullmatch(device_id):
            raise ValueError('Invalid backup device ID')
        parent = self.root / DEVICE_ROOTS
        if parent.resolve() != parent:
            raise ValueError('Invalid backup device directory')
        try:
            matches = []
            for directory in parent.iterdir():
                match = DEVICE_DIRECTORY_NAME.fullmatch(directory.name)
                if match and match[1] == device_id:
                    matches.append(directory)
        except FileNotFoundError:
            matches = []
        if len(matches) > 1:
            raise ValueError('Multiple backup directories for the same device')
        if matches:
            directory = matches[0]
            if directory.is_symlink() or not directory.is_dir():
                raise ValueError('Invalid backup device directory')
            return directory
        return parent / backup_device_directory_name(market_name, device_id)

    def ensure_device_root(self, device_id, market_name=None):
        target = self.device_root(device_id, market_name)
        for directory, mode in ((target.parent, 0o750), (target, 0o770)):
            directory.mkdir(mode=mode, exist_ok=True)
            if directory.resolve() != directory or not directory.is_dir():
                raise ValueError('Invalid backup device directory')
            directory.chmod(mode)
        return target

    def active_restore_root(self, device_id):
        if not isinstance(device_id, str) or not DEVICE_ID.fullmatch(device_id):
            raise ValueError('Invalid backup device ID')
        share = self.root / RESTORE_ROOTS
        pointer = share / 'active.json'
        try:
            info = pointer.lstat()
            if pointer.resolve() != pointer or not stat.S_ISREG(info.st_mode) or info.st_size > 1024:
                return None
            data = json.loads(pointer.read_text(encoding='utf-8'))
            if not isinstance(data, dict):
                return None
            job, source = data.get('taskId'), data.get('sourceDeviceId')
            if (isinstance(job, str) and re.fullmatch(r'[0-9a-f]{24}', job)
                    and isinstance(source, str) and re.fullmatch(r'[0-9a-f]{12}', source)):
                target = share / source / job
                if target.resolve() == target and target.is_dir():
                    return target
        except (OSError, ValueError, RuntimeError):
            pass
        return None

    def local_path(self, value, *, device_id=None):
        target, _, _ = self._storage_path(value, device_id)
        return target

    def _storage_path(self, value, device_id):
        if not isinstance(value, str) or '\0' in value or '\\' in value:
            raise ValueError('Invalid storage path')
        pure = PurePosixPath(value)
        if str(pure) != value or '..' in pure.parts or '.' in value.split('/'):
            raise ValueError('Noncanonical storage path')
        if value != self.dfs_root and not value.startswith(self.dfs_root + '/'):
            raise ValueError('Path outside application storage')
        suffix = value[len(self.dfs_root):].lstrip('/')
        # 手机侧看到的是不带点的别名 guicang-devices（bind mount），
        # 磁盘上真实目录仍是 .guicang-devices：应用后端（Go）认死这个点目录，
        # 改成不带点会让界面上的备份记录消失。
        if suffix == 'guicang-devices':
            suffix = DEVICE_ROOTS
        elif suffix.startswith('guicang-devices/'):
            suffix = DEVICE_ROOTS + '/' + suffix[len('guicang-devices/'):]
        target = self.root.joinpath(*PurePosixPath(suffix).parts)
        restore = self.active_restore_root(device_id) if device_id is not None else None
        scope = restore or (self.device_root(device_id) if device_id is not None else self.root)
        if not target.is_relative_to(scope):
            # 文件管理器用的公共目录（如 shared）不在设备备份目录下：
            # 只要还在共享根内就放行，按共享根算 parts。
            if not target.is_relative_to(self.root):
                raise ValueError('Path outside phone backup directory')
            scope = self.root
        parts = target.relative_to(scope).parts
        if restore is not None:
            # Samba uses the mount as its share root, with the original DFS path inside it.
            target = restore.joinpath(self.directory, restore.relative_to(self.root), *parts)
        resolved = target.resolve(strict=False)
        if not resolved.is_relative_to(self.root) or resolved != target:
            raise ValueError('Storage symlink escape')
        return target, parts, restore

    def exists(self, peer, path, *, device_id=None, observe_backup=None, observe_blocked_backup=None):
        target, parts, restore = self._storage_path(path, device_id)
        exists = target.exists()
        if len(parts) == 2 and parts[0] in BACKUP_FOLDERS:
            if restore is None and observe_backup:
                observe_backup(target, exists)
            elif (restore is not None and not exists and observe_blocked_backup and
                    re.fullmatch(r'[0-9]{8}_[0-9]{6}', parts[1])):
                observe_blocked_backup(restore.joinpath(*parts), restore.name)
        return exists

    def file_md5(self, peer, path, *, device_id=None):
        """算单个文件的 MD5（32 位小写十六进制）。

        手机端 NASTransferService.checkChunkMd5() 用它做端到端校验和断点续传判定，
        超时给到 300 秒。这里按 1 MiB 分块流式读，避免整文件进内存。
        """
        target, _parts, _restore = self._storage_path(path, device_id)
        try:
            info = os.lstat(target)
        except FileNotFoundError:
            raise ValueError('File not found')
        if not stat.S_ISREG(info.st_mode):
            raise ValueError('Not a regular file')
        digest = hashlib.md5()
        with open(target, 'rb') as handle:
            for block in iter(lambda: handle.read(1 << 20), b''):
                digest.update(block)
        return digest.hexdigest()

    def remove_backup_metadata(self, peer, path, *, device_id):
        target, parts, restore = self._storage_path(path, device_id)
        # 放开普通条目删除：设备根目录下、不以点开头、不属于备份目录的条目
        # （用户在文件管理器里自己建的文件/目录）允许删除，目录递归删。
        # 备份载荷（.bak / .zip / end / descript.xml / 备份目录本身）仍然拦。
        if parts and not parts[0].startswith('.') and parts[0] not in BACKUP_FOLDERS:
            self._delete_entry(target)
            return
        descriptor = target.name == 'descript.xml' and restore is None
        if len(parts) != 3 or parts[0] not in BACKUP_FOLDERS or parts[1].startswith('.') or not (descriptor or target.name == 'restoring'):
            if parts and parts[0] in BACKUP_FOLDERS:
                if len(parts) == 2:
                    raise ValueError('Backup directory cleanup refused')
                if len(parts) == 3 and target.name == 'end':
                    raise ValueError('Backup end marker cleanup refused')
                if target.suffix.lower() == '.bak':
                    raise ValueError('Backup payload cleanup refused')
                if target.suffix.lower() == '.zip':
                    raise ValueError('Backup archive cleanup refused')
            raise ValueError('Unexpected backup metadata path')
        if os.unlink in os.supports_dir_fd:
            flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
            directory = os.open(self.root, flags)
            try:
                for component in target.parent.relative_to(self.root).parts:
                    child = os.open(component, flags, dir_fd=directory)
                    os.close(directory)
                    directory = child
                self._unlink_metadata(target.name, 'end', directory, descriptor)
            finally:
                os.close(directory)
        else:
            self._unlink_metadata(target, target.parent / 'end', None, descriptor)

    def _delete_entry(self, target):
        """删除设备根目录下的普通条目（目录递归），不跟随符号链接。"""
        try:
            info = os.lstat(target)
        except FileNotFoundError:
            raise ValueError('Path does not exist')
        if stat.S_ISDIR(info.st_mode):
            for child in sorted(target.iterdir()):
                self._delete_entry(child)
            os.rmdir(target)
        elif stat.S_ISLNK(info.st_mode) or stat.S_ISREG(info.st_mode):
            os.unlink(target)
        else:
            raise ValueError('Unsupported entry type')

    @staticmethod
    def _unlink_metadata(path, end, directory, descriptor):
        if descriptor:
            try:
                os.stat(end, dir_fd=directory, follow_symlinks=False)
            except FileNotFoundError:
                pass
            else:
                raise ValueError('Cannot replace a finished backup descriptor')
        try:
            info = os.stat(path, dir_fd=directory, follow_symlinks=False)
            if not stat.S_ISREG(info.st_mode) or (not descriptor and info.st_size != 0):
                raise ValueError('Invalid backup metadata')
            os.unlink(path, dir_fd=directory)
        except FileNotFoundError:
            return

    def path_info(self, peer, *, device_id=None, market_name=None, file_service=False):
        dfs_path = self.dfs_root
        # local_root 必须和 dfs_path 对应：手机按 device_id 请求时，
        # 目录树要列该设备目录下的子项，而不是共享根。
        local_root = self.root
        if device_id is not None:
            target = self.active_restore_root(device_id) or self.ensure_device_root(device_id, market_name)
            local_root = target
            # 下发给手机的路径用不带点的 devices（bind mount 别名指向同一目录）：
            # 磁盘上目录已改名为不带点的 devices，路径可直接下发
            rel = target.relative_to(self.root).as_posix().replace(DEVICE_ROOTS, 'guicang-devices')
            dfs_path += '/' + rel
        if file_service:
            # DistributedFileServer（FILE）服务：文件管理器用的一套路径。
            # 给不带点前缀的 shared 目录，避免手机按路径判定“隐藏”。
            shared = self.root / 'shared'
            try:
                shared.mkdir(mode=0o770, exist_ok=True)
            except OSError:
                pass
            state = os.statvfs(self.root)
            total = state.f_blocks * state.f_frsize
            avail = state.f_bavail * state.f_frsize
            shared_dfs = self.dfs_root.rstrip('/') + '/shared'
            subs = []
            try:
                for name in sorted(os.listdir(shared)):
                    if name.startswith('.'):
                        continue
                    full = shared / name
                    if full.is_dir() and not full.is_symlink():
                        subs.append(PathInfo(0, self.share, shared_dfs + '/' + name, total, avail))
            except OSError:
                pass
            return [PathInfo(0, self.share, shared_dfs, total, avail, sub_paths=tuple(subs))]
        state = os.statvfs(self.root)
        total = state.f_blocks * state.f_frsize
        avail = state.f_bavail * state.f_frsize
        # 补丁 2026-12-18：把 dfs_root 下的子目录填进 mSubPaths。
        # 手机/平板文件管理器打开“小米智能存储”时，目录树来自 PathInfo.mSubPaths；
        # 原版始终传空元组，手机端因此永远显示为空目录。
        sub = []
        try:
            import os as _os
            for _name in sorted(_os.listdir(local_root)):
                if _name.startswith('.'):
                    continue
                _full = local_root / _name
                if _full.is_dir() and not _full.is_symlink():
                    sub.append(PathInfo(0, self.share, dfs_path.rstrip('/') + '/' + _name, total, avail))
        except OSError:
            pass
        entries = [PathInfo(0, self.share, dfs_path, total, avail, sub_paths=tuple(sub))]
        # 可选：把共享内其它目录一并告知手机（默认关闭，存在 flag 文件才生效）
        extra_file = '/vol1/@appdata/pengpai.yueqihe/protocol/extra_paths.json'
        try:
            if os.path.exists(extra_file):
                with open(extra_file, 'r', encoding='utf-8') as handle:
                    for item in json.load(handle):
                        if isinstance(item, str) and item.startswith('/') and item != dfs_path:
                            entries.append(PathInfo(0, self.share, item, total, avail))
        except Exception:
            pass
        return entries

    def samba_info(self):
        # 2026-12-18 回滚：445 转发已停用，恢复原版公布 self.port 的行为。
        return SambaUserInfo(self.user, self.password, self.port, self.share, (self.share,))
