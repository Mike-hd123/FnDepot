"""Public storage identity shared by cloud, discovery and authenticated sync.

These labels do not change the NAS DID, account binding, signing key or certificate.
"""

STORAGE_NAME = "飞牛NAS"
STORAGE_MODEL = "小米存储"
STORAGE_VERSION = "1.0"


_names = {}


def storage_name(settings_file=None):
    """Read the saved label without changing the installation identity."""
    if not settings_file:
        return STORAGE_NAME
    import json
    from pathlib import Path
    import unicodedata
    path = Path(settings_file)
    previous = _names.get(str(path))
    try:
        if path.is_symlink():
            return STORAGE_NAME
        state = path.stat()
        signature = (state.st_mtime_ns, state.st_size)
        if previous and previous[0] == signature:
            return previous[1]
        settings = json.loads(path.read_text(encoding='utf-8'))
        name = settings.get('settings', {}).get('displayName', STORAGE_NAME)
        if not isinstance(name, str):
            return STORAGE_NAME
        name = name.strip()
        if name == '小米存储' and not settings.get('defaultStorageNameMigrated'):
            name = STORAGE_NAME
        if not 1 <= len(name) <= 32 or any(unicodedata.category(c) == 'Cc' for c in name):
            return STORAGE_NAME
        _names[str(path)] = (signature, name)
        return name
    except (OSError, ValueError, AttributeError):
        return previous[1] if previous else STORAGE_NAME
