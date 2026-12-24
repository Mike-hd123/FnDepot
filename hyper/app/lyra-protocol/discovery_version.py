"""Keep the advertised device version consistent across the two runtime processes."""
import json
import os
from pathlib import Path
import tempfile


def _identity_dir(root):
    """定位身份目录。

    三种布局都要兼容：
      1) 直接把身份目录当 root 传进来（root 自己有 discovery-version.json）；
      2) <root>/identity（历史上的目录名）；
      3) <root>/lyra-identity（本应用实际使用的目录名）。
    只认 1)+2) 时，DFS 每次发布存储都抛 FileNotFoundError → 手机侧
    dfs_configuration_rejected 每秒一条，版本号永远不前进。
    """
    root = Path(root)
    for candidate in (root, root / 'identity', root / 'lyra-identity'):
        if (candidate / 'discovery-version.json').is_file():
            return candidate
    return root / 'lyra-identity'


def advance_discovery_version(root):
    target = _identity_dir(root) / 'discovery-version.json'
    lock_path = target.with_suffix('.lock')
    flags = os.O_WRONLY | os.O_CREAT | getattr(os, 'O_NOFOLLOW', 0)
    with os.fdopen(os.open(lock_path, flags, 0o600), 'wb') as lock:
        if os.name == 'posix':
            import fcntl
            fcntl.flock(lock, fcntl.LOCK_EX)
        if target.is_symlink():
            raise ValueError('Unexpected discovery version symlink')
        version = json.loads(target.read_text(encoding='utf-8'))['state_version']
        if type(version) is not int or not 1 <= version < 0xffffffff:
            raise ValueError('Invalid discovery version')
        fd, temporary = tempfile.mkstemp(dir=target.parent, prefix='.discovery-version-')
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as output:
                json.dump({'state_version': version + 1}, output)
            os.replace(temporary, target)
        finally:
            Path(temporary).unlink(missing_ok=True)
        return version + 1
