"""SQLite media index for category and search queries over managed storage.

Scans the ManagedStorage local root directly with the same account the SMB
metadata providers already use. Only regular files are recorded; symlinks,
the restore overlay and recycle trees are skipped. Rows carry size/mtime and
are reconciled on every reindex: any row whose indexed_at stamp is older than
the run has disappeared from disk. No thumbnails, credentials or phone data
are stored here.
"""
import os
import re
import sqlite3
import time
import stat as _stat

IMAGE_EXT = {'.jpg', '.jpeg', '.png', '.gif', '.bmp', '.webp', '.heic', '.heif',
             '.dng', '.tiff', '.tif', '.svg', '.raw'}
VIDEO_EXT = {'.mp4', '.mov', '.mkv', '.avi', '.webm', '.3gp', '.3g2', '.m4v',
             '.ts', '.mts', '.flv', '.wmv', '.mpg', '.mpeg'}
DOC_EXT = {'.doc', '.docx', '.pdf', '.ppt', '.pptx', '.xls', '.xlsx', '.txt',
           '.md', '.csv', '.wps', '.et', '.dps', '.rtf', '.odt', '.ods', '.odp'}
AUDIO_EXT = {'.mp3', '.flac', '.wav', '.aac', '.m4a', '.ogg', '.opus', '.ape',
             '.wma', '.amr', '.mid'}
ARCHIVE_EXT = {'.zip', '.rar', '.7z', '.tar', '.gz', '.bz2', '.xz', '.iso',
               '.cab', '.zst'}

CATEGORY_IMAGE, CATEGORY_VIDEO, CATEGORY_DOC, CATEGORY_AUDIO, CATEGORY_ARCHIVE = 1, 2, 3, 4, 5

_EXT_CATEGORY = {}
for _exts, _cat in ((IMAGE_EXT, CATEGORY_IMAGE), (VIDEO_EXT, CATEGORY_VIDEO),
                    (DOC_EXT, CATEGORY_DOC), (AUDIO_EXT, CATEGORY_AUDIO),
                    (ARCHIVE_EXT, CATEGORY_ARCHIVE)):
    for _ext in _exts:
        _EXT_CATEGORY[_ext] = _cat

SKIP_DIRS = {'.guicang-restore', '.recycle', '.guicang-trash', '.guicang-managed',
             '.pengpai-backup-managed', '.guicang-devices-meta'}
MAX_PAGE = 200


def classify(name):
    """Return the phone's NAS category for a filename, or None to skip."""
    dot = name.rfind('.')
    if dot <= 0:
        return None
    return _EXT_CATEGORY.get(name[dot:].lower())


class MediaIndex:
    """Small WAL database next to the runtime state; one writer at a time."""

    def __init__(self, db_path):
        self.path = str(db_path)
        self._init_db()

    def _connect(self):
        conn = sqlite3.connect(self.path, timeout=10)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self):
        with self._connect() as conn:
            conn.execute('PRAGMA journal_mode=WAL')
            conn.execute('PRAGMA synchronous=NORMAL')
            conn.execute('''CREATE TABLE IF NOT EXISTS files(
                path TEXT PRIMARY KEY, name TEXT NOT NULL, ext TEXT NOT NULL,
                category INTEGER NOT NULL, size INTEGER NOT NULL,
                mtime INTEGER NOT NULL, indexed_at INTEGER NOT NULL)''')
            conn.execute('CREATE INDEX IF NOT EXISTS files_cat ON files(category, name)')
            conn.execute('CREATE INDEX IF NOT EXISTS files_cat_time ON files(category, mtime)')
            conn.execute('CREATE INDEX IF NOT EXISTS files_cat_size ON files(category, size)')
            conn.execute('''CREATE TABLE IF NOT EXISTS md5_cache(
                path TEXT PRIMARY KEY, size INTEGER NOT NULL, mtime_ns INTEGER NOT NULL,
                ctime_ns INTEGER NOT NULL, md5 TEXT NOT NULL)''')

    def reindex(self, root, *, stop=None):
        """Incremental reconcile of the tree below root. Returns (files, removed).

        The walk still stats every file (no inotify dependency), but database
        writes only touch rows whose (size, mtime) changed; vanished rows are
        deleted by explicit path batches. An early stop() aborts before the
        deletion phase so a partial run never drops live rows.
        """
        with self._connect() as conn:
            known = {row['path']: (row['size'], row['mtime'])
                     for row in conn.execute('SELECT path,size,mtime FROM files')}
        seen, written, total = set(), 0, 0
        interrupted = False
        with self._connect() as conn:
            for current, directories, filenames in os.walk(root, followlinks=False):
                # Never descend into symlinked directories or internal trees.
                directories[:] = [d for d in directories
                                  if d not in SKIP_DIRS and
                                  not os.path.islink(os.path.join(current, d))]
                for name in filenames:
                    if stop is not None and stop.is_set():
                        interrupted = True
                        break
                    category = classify(name)
                    if category is None:
                        continue
                    full = os.path.join(current, name)
                    try:
                        info = os.lstat(full)
                    except OSError:
                        continue
                    if not _stat.S_ISREG(info.st_mode):
                        continue
                    relative = os.path.relpath(full, root).replace(os.sep, '/')
                    seen.add(relative)
                    total += 1
                    mtime_ms = info.st_mtime_ns // 1_000_000
                    if known.get(relative) != (info.st_size, mtime_ms):
                        conn.execute('INSERT OR REPLACE INTO files'
                                     '(path,name,ext,category,size,mtime,indexed_at)'
                                     ' VALUES(?,?,?,?,?,?,?)',
                                     (relative, name, name[name.rfind('.'):].lower(),
                                      category, info.st_size, mtime_ms, int(time.time())))
                        written += 1
                if interrupted:
                    break
        removed = 0
        if not interrupted:
            missing = sorted(set(known) - seen)
            with self._connect() as conn:
                for offset in range(0, len(missing), 500):
                    chunk = missing[offset:offset + 500]
                    removed += conn.execute('DELETE FROM files WHERE path IN (%s)'
                                            % ','.join('?' * len(chunk)), chunk).rowcount
        return total, removed

    def cached_md5(self, relative_path):
        """Return the cached digest row for a file, or None. Key is
        (path, size, mtime_ns, ctime_ns); the caller re-stats and compares."""
        with self._connect() as conn:
            row = conn.execute('SELECT size,mtime_ns,ctime_ns,md5 FROM md5_cache'
                               ' WHERE path=?', (relative_path,)).fetchone()
            return dict(row) if row else None

    def store_md5(self, relative_path, size, mtime_ns, ctime_ns, digest):
        if len(digest) != 32 or not re.fullmatch('[0-9a-f]{32}', digest):
            raise ValueError('Invalid digest')
        with self._connect() as conn:
            conn.execute('INSERT OR REPLACE INTO md5_cache'
                         '(path,size,mtime_ns,ctime_ns,md5) VALUES(?,?,?,?,?)',
                         (relative_path, size, mtime_ns, ctime_ns, digest))

    def _page(self, sql, params, start, count):
        start = max(1, int(start))
        count = min(max(1, int(count)), MAX_PAGE)
        return sql, params, start, count

    def query(self, scope, *, category=None, subtypes=None, start=1, count=50,
              sort='name', descending=False):
        """One category page inside scope (posix prefix relative to root)."""
        order = {'name': 'name COLLATE NOCASE', 'modified_time': 'mtime',
                 'date': 'mtime', 'size': 'size'}.get(str(sort).lower(), 'name COLLATE NOCASE')
        sql = 'SELECT path,name,ext,category,size,mtime FROM files WHERE path LIKE ? ESCAPE \'\\\''
        params = [scope.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_') + '/%']
        if category is not None:
            sql += ' AND category=?'
            params.append(int(category))
        if subtypes:
            sql += ' AND ext IN (%s)' % ','.join('?' * len(subtypes))
            params.extend(subtypes)
        sql, params, start, count = self._page(sql, params, start, count)
        sql += ' ORDER BY %s %s LIMIT ? OFFSET ?' % (order, 'DESC' if descending else 'ASC')
        params.extend([count, start - 1])
        with self._connect() as conn:
            return [dict(row) for row in conn.execute(sql, params)]

    def search(self, scope, key, *, start=1, count=50, sort='name', descending=False):
        order = {'name': 'name COLLATE NOCASE', 'modified_time': 'mtime',
                 'date': 'mtime', 'size': 'size'}.get(str(sort).lower(), 'name COLLATE NOCASE')
        escaped = key.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')
        sql = "SELECT path,name,ext,category,size,mtime FROM files WHERE path LIKE ? ESCAPE '\\' AND name LIKE ? ESCAPE '\\'"
        params = [scope.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_') + '/%',
                  '%' + escaped + '%']
        sql, params, start, count = self._page(sql, params, start, count)
        sql += ' ORDER BY %s %s LIMIT ? OFFSET ?' % (order, 'DESC' if descending else 'ASC')
        params.extend([count, start - 1])
        with self._connect() as conn:
            return [dict(row) for row in conn.execute(sql, params)]
