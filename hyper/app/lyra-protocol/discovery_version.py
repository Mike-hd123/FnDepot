"""Keep the advertised device version consistent across the two runtime processes."""
import json
import os
from pathlib import Path
import tempfile


def _identity_dir(root):
    """身份目录：兼容 <root>/identity 与直接把身份目录当 root 传进来两种布局。"""
    root = Path(root)
    for candidate in (root / 'identity', root):
        if (candidate / 'discovery-version.json').is_file():
            return candidate
    return root / 'identity'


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
