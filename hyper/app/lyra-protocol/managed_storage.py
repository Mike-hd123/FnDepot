"""Private application SMB instance and a confined NAS-local metadata provider."""
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat
import shutil
import subprocess
import sys
import time

from dfs_rpc_service import SambaUserInfo, PathInfo

DEVICE_ROOTS = 'device'  # 设备上级目录短名（原 guicang-devices）
RESTORE_ROOTS = '.guicang-restore'
BACKUP_FOLDERS = ('.AllBackup', '.AppBackup')
# 备份根下禁止经 delete_entry 删除的内部元数据目录（顶层目录名）。
# device/ 不在这里：设备目录下的普通文件必须允许删除，设备汇总层和设备目录本身单独拦。
RESERVED_BACKUP_ROOTS = (RESTORE_ROOTS, '.recycle', '.guicang-trash',
                         '.guicang-managed', '.pengpai-backup-managed', '.guicang-devices-meta')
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
        expected = {'user', 'port', 'share', 'directory', 'localRoot', 'accountFolder'}
        allowed = expected | {'enabled', 'password', 'smbProfile', 'advertisePort'}
        if (not expected <= set(config) or set(config) - allowed
                or config.get('enabled', True) is not True):
            raise ValueError('Invalid storage configuration fields')
        if not config.get('password') and not config.get('smbProfile'):
            raise ValueError('Invalid storage configuration fields')
        self.user = config['user']
        self.password = self._resolve_password(config)
        self.port = config['port']
        advertised_port = config.get('advertisePort', self.port)
        if type(advertised_port) is not int or not 1024 <= advertised_port <= 65535:
            raise ValueError('Invalid advertised SMB port')
        self.advertise_port = advertised_port
        self.share = config['share']
        self.directory = config['directory']
        self.root = Path(config['localRoot'])
        if (not isinstance(self.user, str) or not re.fullmatch(r'[a-z0-9_.-]+', self.user) or
                not isinstance(self.password, str) or not self.password or any(c in self.password for c in '\r\n\0')):
            raise ValueError('Invalid dedicated storage account')
        if type(self.port) is not int or not 1024 <= self.port <= 65535:
            raise ValueError('Invalid dedicated SMB port')
        # directory 是 DFS 里的虚拟前缀（固定 'backups'），允许与磁盘 localRoot 名不同，
        # 这样磁盘上可以去掉一层 backups 目录、仍保持手机侧路径 /XiaomiStorage/backups 不变。
        # 共享名固定 XiaomiStorage（小米生态按名字接入，手机端只认这个名）。
        # 2026-12-26 起段不再写进 <uid>.share.conf（share_service 每次重建都会抹掉，
        # 实测 1→0），改由 cmd/smb_setup.sh 在 smb.custom.conf 里 include 应用自己维护的
        # smb-xiaomi.conf → shares/%Y.conf；运行时由 users_map.sync_share 按用户生成。
        # 'hyper' 只作为老配置兼容值保留，升级瞬间不至于起不来。
        if (self.share not in ('hyper', 'XiaomiStorage') or
                not re.fullmatch(r'[A-Za-z0-9_.-]+', self.directory)):
            raise ValueError('Invalid dedicated storage root')
        if not self.root.is_absolute() or not self.root.is_dir() or self.root.resolve() != self.root:
            raise ValueError('Invalid local storage directory')
        # 软隔离布局：localRoot 是公共容器，DFS 根固定 /XiaomiStorage/backups，
        # 实际落盘在 <容器>/<账号目录>/device/...；切换账号只改配置，手机侧路径不变。
        folder = str(config.get('accountFolder') or '').strip()
        if folder and not re.fullmatch(r'小米账号-\d{4}-[0-9a-f]{8,64}', folder):
            raise ValueError('Invalid backup account folder')
        self.account_folder = folder
        self.container = self.root
        if folder:
            self.root = self.container / folder
            try:
                self.root.mkdir(parents=True, exist_ok=True)
            except OSError:
                raise ValueError('Backup account directory unavailable')
        self.devices_parent = self.root
        self.devices_root = self.root / DEVICE_ROOTS
        # DFS 根必须和磁盘上「共享根之下的真实路径」一致，手机才能把 DFS 路径映射到 SMB。
        # 共享根 = 公共容器，落盘在 <容器>/<账号目录>/device/…，所以账号布局下 DFS 根是
        # /XiaomiStorage/<账号目录>；没有账号层的老布局才用 /XiaomiStorage/backups。
        # 每个账号、每台设备由 getPathInfo 各自下发自己的基本路径（多账号互不干扰）。
        # DFS 根必须等于「self.root 相对共享根的真实路径」：手机拿到 mAbsolutePath 后
        # 直接拼成 SMB 路径去连 1445 的 XiaomiStorage，指错就报没权限/连不上。
        #   账号布局 root=<容器>/<账号目录> → /XiaomiStorage/<账号目录>
        #   无账号层 root=<容器>           → /XiaomiStorage（设备目录 device/ 在其下）
        # 原实现无账号层时用 self.directory('backups')，磁盘上没有 backups/，手机必挂。
        self.dfs_root = '/' + self.share + ('/' + folder if folder else '')
        # Read-only check against the same independent SMB endpoint advertised to
        # the phone. No administrator password or global SMB configuration is used.
        command = ['smbclient', '//127.0.0.1/' + self.share, '-p', str(self.port), '-m', 'SMB3',
                   '-U', self.user, '-c', 'ls']
        probe = subprocess.run(command, input=(self.password + '\n').encode(), capture_output=True, timeout=3)
        # Never return raw SMB output (paths, names, authentication details).
        statuses = set(re.findall(rb'\bNT_STATUS_[A-Z0-9_]+\b', probe.stderr + b'\n' + probe.stdout))
        if probe.returncode or statuses:
            for status, reason in ((b'NT_STATUS_LOGON_FAILURE', 'Dedicated SMB login failed'),
                                   (b'NT_STATUS_ACCESS_DENIED', 'Dedicated SMB access denied'),
                                   (b'NT_STATUS_BAD_NETWORK_NAME', 'Dedicated SMB share missing'),
                                   (b'NT_STATUS_CONNECTION_REFUSED', 'Dedicated SMB connection failed')):
                if status in statuses:
                    raise ValueError(reason)
            raise ValueError('Dedicated SMB endpoint is unavailable')

    @staticmethod
    def _resolve_password(config):
        """SMB 密码只认 users/<uid>/profile.json；兼容老配置里的内联 password。

        2026-12-27：密码不再落进 lyra-storage.json，配置里只放 smbProfile 路径，
        由这里读 profile 的 smb.password；用户/密码不一致就拒绝启动。
        """
        profile_path = config.get('smbProfile')
        if profile_path:
            if (not isinstance(profile_path, str) or not profile_path.startswith('/')
                    or any(c in profile_path for c in '\r\n\0')):
                raise ValueError('Invalid SMB credential profile')
            path = Path(profile_path)
            if path.is_symlink() or not path.is_file():
                raise ValueError('Invalid SMB credential profile')
            try:
                profile = json.loads(path.read_text(encoding='utf-8'))
            except (OSError, ValueError):
                raise ValueError('Invalid SMB credential profile')
            smb = profile.get('smb') if isinstance(profile, dict) else None
            if not isinstance(smb, dict) or smb.get('user') != config.get('user'):
                raise ValueError('Invalid SMB credential profile')
            password = smb.get('password')
        else:
            password = config.get('password')
        if not isinstance(password, str) or not password or any(c in password for c in '\r\n\0'):
            raise ValueError('Invalid dedicated storage account')
        return password

    def device_root(self, device_id, market_name=None):
        if not isinstance(device_id, str) or not DEVICE_ID.fullmatch(device_id):
            raise ValueError('Invalid backup device ID')
        parent = self.devices_root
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
        # Only the two application-owned levels may be created. Re-resolve
        # once if a device directory changed while it was being prepared.
        for attempt in range(2):
            if not self.root.is_dir() or self.root.resolve() != self.root:
                raise ValueError('Backup root is unavailable')
            try:
                target = self.device_root(device_id, market_name)
                for directory, mode in ((target.parent, 0o750), (target, 0o770)):
                    directory.mkdir(mode=mode, exist_ok=True)
                    if directory.resolve() != directory or directory.is_symlink():
                        raise ValueError('Invalid backup device directory')
                    if not stat.S_ISDIR(directory.stat().st_mode):
                        raise ValueError('Invalid backup device directory')
                    directory.chmod(mode)
                return target
            except FileNotFoundError as error:
                if attempt:
                    raise ValueError('Backup device directory changed') from error

    def active_restore_root(self, device_id):
        if not isinstance(device_id, str) or not DEVICE_ID.fullmatch(device_id):
            raise ValueError('Invalid backup device ID')
        share = self.devices_parent / RESTORE_ROOTS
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

    @staticmethod
    def _camera_roots():
        """监控录像存储根（users/*/camera.json 的 storageRoot）：不当作授权投影目录，
        也不允许 DFS 经软链落到监控目录上删除录像。"""
        var = os.environ.get('VAR_DIR') or os.environ.get('TRIM_PKGVAR') or '/var/apps/mike-hyper/var'
        roots = []
        try:
            names = os.listdir(os.path.join(var, 'users'))
        except OSError:
            return roots
        for name in names:
            if not name.isdigit():
                continue
            try:
                data = json.loads(Path(os.path.join(var, 'users', name, 'camera.json')).read_text(encoding='utf-8'))
            except (OSError, ValueError):
                continue
            r = str(data.get('storageRoot') or '').rstrip('/')
            if r.startswith('/') and r not in roots:
                roots.append(r)
        return roots

    def authorized_roots(self):
        """系统授权给本应用的目录（TRIM_DATA_ACCESSIBLE_PATHS），用于放行「授权目录投影」软链。

        只认环境变量注入的授权列表，解析后必须真实存在；空列表等价于严格模式。
        """
        cached = getattr(self, '_authorized_roots', None)
        if cached is not None:
            return cached
        roots = []
        raw = os.environ.get('TRIM_DATA_ACCESSIBLE_PATHS') or ''
        # 备份根（localRoot / 账号目录）及其祖先、子孙不算授权投影目录，防止循环。
        # 注意不能把「备份根父目录下的兄弟目录」一并排除：localRoot 常是
        # /vol2/1000/hyper，父目录 /vol2/1000 下的 /vol2/1000/download、
        # /vol2/1000/videos 才是要投影的授权目录（2026-12-28 修：之前把它们也排除了，
        # 导致手机端经投影软链删除文件报 Storage symlink escape / -32603）。
        root = self.root.resolve()
        for item in raw.split(os.pathsep):
            item = item.strip()
            if not item:
                continue
            try:
                path = Path(item)
                if not path.is_dir():
                    continue
                real = path.resolve()
                if real == root or real.is_relative_to(root) or root.is_relative_to(real):
                    continue
                # 监控录像目录（含其上下级）同样排除
                if any(real == Path(c) or real.is_relative_to(Path(c)) or Path(c).is_relative_to(real)
                       for c in self._camera_roots()):
                    continue
                roots.append(real)
            except OSError:
                continue
        self._authorized_roots = roots
        return roots

    def _storage_path(self, value, device_id):
        if not isinstance(value, str) or '\0' in value or '\\' in value:
            raise ValueError('Invalid storage path')
        pure = PurePosixPath(value)
        if str(pure) != value or '..' in pure.parts or '.' in value.split('/'):
            raise ValueError('Noncanonical storage path')
        if value != self.dfs_root and not value.startswith(self.dfs_root + '/'):
            raise ValueError('Path outside application storage')
        suffix = value[len(self.dfs_root):].lstrip('/')
        target = self.root.joinpath(*PurePosixPath(suffix).parts)
        restore = self.active_restore_root(device_id) if device_id is not None else None
        scope = restore or (self.device_root(device_id) if device_id is not None else self.root)
        # 手机端的路径形态实测是 /XiaomiStorage/backups/device/<型号--ID>/…（2026-12-24
        # rpc-capture 抓到的 isExist 参数），所以 DFS 根必须映射到账号根，不是设备根。
        # 但通道绑定了设备时，仍只放行三处：DFS 根本身、device 汇总层（手机要先列设备）、
        # 以及该设备目录内部 —— 别的设备、别的账号一律拒绝。
        allowed = (target.is_relative_to(scope) or target == self.root
                   or (device_id is not None and target == self.devices_root))
        if not allowed:
            raise ValueError('Path outside phone backup directory')
        parts = (target.relative_to(scope).parts if target.is_relative_to(scope)
                 else target.relative_to(self.root).parts)
        if restore is not None:
            # Samba uses the mount as its share root, with the original DFS path inside it.
            target = restore.joinpath(self.directory, restore.relative_to(self.devices_parent), *parts)
        resolved = target.resolve(strict=False)
        if resolved != target:
            # 软链：只有解析后仍在本应用根内、或落在系统授权目录内才放行
            inside_root = resolved.is_relative_to(self.root)
            inside_authorized = any(resolved.is_relative_to(r) for r in self.authorized_roots())
            if not (inside_root or inside_authorized):
                raise ValueError('Storage symlink escape')
        return target, parts, restore

    @staticmethod
    def _backup_view(folder):
        # A bounded metadata sample, never a recursive scan or a claim that
        # the phone fetched the descriptor over SMB.
        try:
            if folder.resolve() != folder:
                return 'unknown'
            phase = 'empty'
            with os.scandir(folder) as entries:
                for index, entry in enumerate(entries):
                    if index == 32:
                        return 'unknown'
                    if not entry.is_dir(follow_symlinks=False) or entry.name.startswith('.'):
                        continue
                    phase = 'incomplete'
                    descriptor = Path(entry.path) / 'descript.xml'
                    if not descriptor.is_symlink() and descriptor.is_file():
                        return 'descriptor'
            return phase
        except FileNotFoundError:
            return 'missing'
        except (OSError, RuntimeError):
            return 'unknown'

    def exists(self, peer, path, *, device_id=None, observe_backup=None, observe_blocked_backup=None, observe_view=None):
        target, parts, restore = self._storage_path(path, device_id)
        exists = target.exists()
        if observe_view and parts == ('.AllBackup',):
            observe_view(target, restore is not None)
        if len(parts) == 2 and parts[0] in BACKUP_FOLDERS:
            if restore is None and observe_backup:
                observe_backup(target, exists)
            elif (restore is not None and not exists and observe_blocked_backup and
                    re.fullmatch(r'[0-9]{8}_[0-9]{6}', parts[1])):
                observe_blocked_backup(restore.joinpath(*parts), restore.name)
        return exists

    def is_projection(self, target):
        """该路径是否是「授权目录投影」——解析后落在系统授权根下、且不在备份根里。"""
        try:
            resolved = target.resolve(strict=False)
        except (OSError, RuntimeError):
            return False
        if resolved.is_relative_to(self.root):
            return False
        return any(resolved.is_relative_to(root) for root in self.authorized_roots())

    def _resolve_base(self, target):
        """把 target 归到「备份存储根」或「系统授权目录根」，返回 (base, 剩余路径)。

        授权目录投影（如设备目录里的 download -> /vol2/1000/download）解析后会落在
        授权根下，于是从授权根重新走一遍，既放行投影目录、又不会跨根越权。
        """
        try:
            resolved = target.resolve(strict=False)
        except (OSError, RuntimeError) as error:
            # 软链成环时 resolve() 会抛 ELOOP/OSError：明确报「循环软链」，不静默放行
            raise ValueError('Storage symlink loop') from error
        if resolved.is_relative_to(self.root):
            return self.root, resolved.relative_to(self.root).parts
        for root in self.authorized_roots():
            if resolved.is_relative_to(root):
                return root, resolved.relative_to(root).parts
        raise ValueError('Path outside authorized storage')

    @contextmanager
    def _parent_fd(self, target):
        # 打开前再走一遍：SMB 上目录可能已被替换。
        # 先解析（软链跟随一次），再按「根 + 解析后的相对路径」逐级 O_NOFOLLOW 打开：
        # 解析结果里已不含软链，所以既能进授权目录投影（download 软链到
        # /vol2/1000/download），又不会跟着软链跳出授权范围。
        # 循环软链由 resolve() 自身上限 + visited inode 双保险拦住。
        if os.open not in os.supports_dir_fd:
            yield None, target
            return
        base, parts = self._resolve_base(target)
        if not parts:
            raise ValueError('Storage root itself is not a file')
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        directory = os.open(base, flags)
        info = os.fstat(directory)
        seen = {(info.st_dev, info.st_ino)}
        try:
            for component in parts[:-1]:
                if len(seen) > 64:
                    raise ValueError('Storage path too deep')
                child = os.open(component, flags, dir_fd=directory)
                info = os.fstat(child)
                key = (info.st_dev, info.st_ino)
                if key in seen:
                    os.close(child)
                    raise ValueError('Storage symlink loop')
                seen.add(key)
                os.close(directory)
                directory = child
            yield directory, parts[-1]
        finally:
            os.close(directory)

    def remove_backup_metadata(self, peer, path, *, device_id):
        target, parts, restore = self._storage_path(path, device_id)
        if len(parts) == 2 and parts[0] in BACKUP_FOLDERS:
            raise ValueError('Backup directory cleanup refused')
        if len(parts) != 3 or parts[0] not in BACKUP_FOLDERS or parts[1].startswith('.'):
            raise ValueError('Unexpected backup metadata path')
        descriptor = target.name in ('descript.xml', '.descript_tmp.xml')
        payload = target.suffix.lower() in ('.bak', '.zip', '.baksd_pak')
        if target.name == 'end':
            raise ValueError('Backup end marker cleanup refused')
        if target.name != 'restoring' and (restore is not None or not (descriptor or payload)):
            raise ValueError('Unexpected backup metadata path')
        # The phone calls removeDirectory even for a single failed upload.
        # An absent file is already clean. Never remove nonempty payloads:
        # the phone also uses the existing length to resume an interrupted file.
        try:
            with self._parent_fd(target) as (directory, name):
                info = os.stat(name, dir_fd=directory, follow_symlinks=False)
                if not stat.S_ISREG(info.st_mode):
                    raise ValueError('Invalid backup metadata')
                if payload and info.st_size:
                    if target.suffix.lower() == '.zip':
                        raise ValueError('Backup archive cleanup refused')
                    raise ValueError('Backup payload cleanup refused')
                if not descriptor and info.st_size:
                    raise ValueError('Invalid backup metadata')
                if descriptor or payload:
                    end = target.parent / 'end' if directory is None else 'end'
                    try:
                        os.stat(end, dir_fd=directory, follow_symlinks=False)
                    except FileNotFoundError:
                        pass
                    else:
                        raise ValueError('Cannot replace a finished backup descriptor')
                os.unlink(name, dir_fd=directory)
        except FileNotFoundError:
            # A missing/unmounted storage root is a service error, not success.
            self.root.stat()

    def file_md5(self, peer, path, cancelled, *, device_id):
        target, parts, _ = self._storage_path(path, device_id)
        # 备份目录之外的「授权目录投影」（如 download -> /vol2/1000/download）
        # 允许读校验：目录过滤只管备份目录，投影目录按普通文件处理。
        if self.is_projection(target):
            if len(parts) < 2:
                raise ValueError('Unexpected backup metadata path')
        elif len(parts) < 3 or parts[0] not in BACKUP_FOLDERS or parts[1].startswith('.'):
            raise ValueError('Unexpected backup metadata path')
        flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0) | getattr(os, 'O_BINARY', 0)
        with self._parent_fd(target) as (directory, name):
            with os.fdopen(os.open(name, flags, dir_fd=directory), 'rb') as source:
                before = os.fstat(source.fileno())
                if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
                    raise ValueError('Invalid backup metadata')
                digest = hashlib.md5(usedforsecurity=False)
                remaining = before.st_size
                while remaining:
                    if cancelled.is_set():
                        raise ValueError('Checksum cancelled')
                    block = source.read(min(remaining, 1024 * 1024))
                    if not block:
                        raise ValueError('File changed during checksum')
                    digest.update(block)
                    remaining -= len(block)
                after = os.fstat(source.fileno())
                current = os.stat(name, dir_fd=directory, follow_symlinks=False)
                if (not os.path.samestat(after, current) or before.st_size != after.st_size or
                        before.st_mtime_ns != after.st_mtime_ns or before.st_ctime_ns != after.st_ctime_ns):
                    raise ValueError('File changed during checksum')
                return digest.hexdigest()

    def path_info(self, peer, *, device_id=None, market_name=None, observe_view=None):
        dfs_path = self.dfs_root
        if device_id is not None:
            restore = self.active_restore_root(device_id)
            target = restore or self.ensure_device_root(device_id, market_name)
            relative = target.relative_to(self.root)
            dfs_path += '/' + relative.as_posix()
            if observe_view:
                # Inspect the same view we just selected, without resolving the
                # active share a second time or making diagnostics gate the RPC.
                view = restore / self.directory / relative if restore else target
                observe_view(view / '.AllBackup', restore is not None)
        state = os.statvfs(self.root)
        total = state.f_blocks * state.f_frsize
        avail = state.f_bavail * state.f_frsize
        # pengpai-dir-rename: 填 mSubPaths，原版恒空导致手机显示空目录
        _dir = self.root if device_id is None else (self.active_restore_root(device_id) or self.ensure_device_root(device_id, market_name))
        subs = []
        try:
            for _name in sorted(os.listdir(_dir)):
                if _name.startswith('.'):
                    continue
                if (_dir / _name).is_dir():
                    subs.append(PathInfo(0, self.share, dfs_path.rstrip('/') + '/' + _name, total, avail))
        except OSError:
            pass
        return [PathInfo(20, self.share, dfs_path, total, avail, sub_paths=tuple(subs))]

    # ── 授权目录内的删除（文件管理器删文件/文件夹）─────────────────────────
    def delete_mode(self):
        """删除方式：system（默认，进 fnOS 系统回收站）| direct（直接删除）。

        读 <VAR>/lyra-settings.json 的 settings.deleteMode；读不到就按默认 trash。
        """
        for path in (os.environ.get("MH_SETTINGS_FILE"),
                     os.path.join(os.environ.get("TRIM_PKGVAR") or "", "lyra-settings.json"),
                     "/var/apps/mike-hyper/var/lyra-settings.json"):
            if not path:
                continue
            try:
                data = json.loads(Path(path).read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            mode = str(((data or {}).get("settings") or {}).get("deleteMode") or "").strip().lower()
            if mode in ("system", "direct"):
                return mode
        return "system"

    @staticmethod
    def _system_trash_dir(root):
        """fnOS 系统回收站目录：<卷>/<uid>/.@#local/trash/<共享名>。

        形如 /vol2/1000/download → /vol2/1000/.@#local/trash/download；
        父目录名不是纯数字（非用户根）时返回 None，退回应用回收站。
        """
        home = root.parent
        if not home.name.isdigit():
            return None
        return home / ".@#local" / "trash" / root.name

    @staticmethod
    def _trash_conflict(dest, is_dir):
        """系统回收站按原名存放，重名时按 "名字 (n)" 递增。"""
        if not (dest.exists() or dest.is_symlink()):
            return dest
        n = 1
        while True:
            if is_dir:
                cand = dest.with_name("%s (%d)" % (dest.name, n))
            else:
                cand = dest.with_name("%s (%d)%s" % (dest.stem, n, dest.suffix))
            if not (cand.exists() or cand.is_symlink()):
                return cand
            n += 1

    def _move_to_system_trash(self, real, root):
        """把条目移进 fnOS 系统回收站，并写 trim-trashbin-record 元数据。

        失败抛 OSError，由调用方退回应用回收站。
        """
        trash = self._system_trash_dir(root)
        if trash is None:
            raise OSError("no system trash for %s" % root)
        trash.mkdir(parents=True, exist_ok=True)
        dest = self._trash_conflict(trash / real.name, real.is_dir())
        try:
            os.rename(real, dest)
        except OSError:
            if real.is_dir():
                shutil.copytree(real, dest, symlinks=True)
                shutil.rmtree(real)
            else:
                shutil.copy2(real, dest, follow_symlinks=False)
                os.unlink(real)
        try:
            uid = int(root.parent.name)
        except ValueError:
            uid = os.getuid()
        try:
            os.setxattr(dest, b"user.trim-trashbin-record",
                        ("u:%d,t:%d" % (uid, int(time.time()))).encode())
        except OSError:
            # 没有元数据文件管理器就看不到，回滚后交给应用回收站
            try:
                os.rename(dest, real)
            except OSError:
                pass
            raise
        return dest

    def delete_entry(self, peer, path, *, device_id=None):
        """删除授权目录里的文件/文件夹。

        - 投影软链本身：只删链接，不动目标
        - 目标必须真实落在系统授权目录内，且不能是授权目录根
        - direct 模式 / 系统回收站不可用时：直接 unlink / rmtree
        """
        target, _parts, _restore = self._storage_path(path, device_id)
        if target.is_symlink():
            os.unlink(target)
            return True
        real = target.resolve(strict=False)
        # 备份根（localRoot）下的普通文件/文件夹也应允许删除；
        # 系统授权目录只用于放行投影软链。根、device 汇总层、设备目录本身，
        # 以及还原/回收站等内部元数据目录禁止删除。
        roots = [self.root] + list(self.authorized_roots())
        if not roots:
            raise ValueError("Delete outside authorized directory")
        owner = next((r for r in roots if real == r or real.is_relative_to(r)), None)
        if owner is None:
            raise ValueError("Delete outside authorized directory")
        if real == owner or real.parent == real:
            raise ValueError("Refusing to delete authorized root")
        if owner == self.root:
            rel_parts = real.relative_to(self.root).parts
            if not rel_parts or rel_parts[0] in RESERVED_BACKUP_ROOTS:
                raise ValueError("Refusing to delete backup metadata area")
            if rel_parts[0] == DEVICE_ROOTS:
                # device 汇总层和单个设备目录本身不可删；其下的用户文件/目录放行。
                if len(rel_parts) <= 2:
                    raise ValueError("Refusing to delete backup device directory")
                # .AllBackup/.AppBackup 目录本身不可整目录删除。
                if rel_parts[-1] in BACKUP_FOLDERS:
                    raise ValueError("Refusing to delete backup metadata area")
                # 备份容器下的直接子目录（批次/包目录）不可整目录删除；
                # 批次内的普通文件与更深层子目录仍可删。
                if real.is_dir() and len(rel_parts) >= 2 and rel_parts[-2] in BACKUP_FOLDERS:
                    raise ValueError("Refusing to delete backup metadata area")
                # .AppBackup 的另一种布局：<包名>/<批次>/，批次目录本身也保护。
                if (real.is_dir() and len(rel_parts) >= 4
                        and rel_parts[2] == '.AppBackup'
                        and re.fullmatch(r'[0-9]{8}_[0-9]{6}', rel_parts[-1])):
                    raise ValueError("Refusing to delete backup metadata area")
        if not real.exists():
            return True          # 已经不存在，按成功处理
        mode = self.delete_mode()
        if mode == "direct":
            if real.is_dir() and not real.is_symlink():
                shutil.rmtree(real)
            else:
                os.unlink(real)
            return True
        if mode == "system":
            try:
                self._move_to_system_trash(real, owner)
                return True
            except OSError as error:
                # 系统回收站不可写（目录未授权等）：按直接删除处理，并留痕
                sys.stderr.write("WARN: system trash unavailable for %s (%s), deleting directly\n"
                                 % (real, error))
        if real.is_dir() and not real.is_symlink():
            shutil.rmtree(real)
        else:
            os.unlink(real)
        return True

    def samba_info(self):
        return SambaUserInfo(self.user, self.password, self.advertise_port, self.share, (self.share,))
