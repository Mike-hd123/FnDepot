"""Media feature wiring between ManagedStorage, the media index and the HTTP endpoint.

MediaProvider instances are bound to one authenticated channel: they know the
phone's backup device id and scope every query, URL and lookup to that
device's own directory. The service owns the shared index, the reindex worker
and the HTTP server lifecycle.
"""
import threading
import time

from media_index import MediaIndex, MAX_PAGE
from media_server import MediaServer, CONTENT_TYPES

# Milink-side models follow the m-prefixed Gson convention (see PathInfo and
# SambaUserInfo); the client binder DTO uses plain names. Emit both until a
# capture proves which one milink's DistributedFile parser reads.
def vfile_wire(dfs_path, name, size, mtime_ms, mime, width=0, height=0):
    return {
        'mPath': dfs_path, 'path': dfs_path,
        'mFileSize': size, 'fileSize': size,
        'mCreateTime': mtime_ms, 'createTime': mtime_ms,
        'mLastWriteTime': mtime_ms, 'lastWriteTime': mtime_ms,
        'mLastAccessTime': mtime_ms, 'lastAccessTime': mtime_ms,
        'mMimeType': mime, 'mimeType': mime,
        'mTitle': name, 'title': name,
        'mDisplayName': name, 'displayName': name,
        'mWidth': width, 'width': width,
        'mHeight': height, 'height': height,
        'mAttributes': 0, 'attributes': 0,
    }


class MediaService:
    def __init__(self, runtime_root, host, port, smb_getter, record):
        self.index = MediaIndex(runtime_root / 'media-index.sqlite3')
        self.server = MediaServer(host, port, runtime_root / 'media-http.secret',
                                   runtime_root / 'media-cache',
                                   resolver=self._resolve)
        self._smb_getter = smb_getter
        self._record = record
        self._reindex_lock = threading.Lock()
        self._reindexing = False
        self._last_reindex = 0.0

    def _resolve(self, kind, dfs_path, device_id):
        smb = self._smb_getter()
        if smb is None:
            return None
        try:
            return smb.local_path(dfs_path, device_id=device_id)
        except (ValueError, OSError):
            return None

    def request_reindex(self, *, minimum_interval=60):
        now = time.monotonic()
        with self._reindex_lock:
            if self._reindexing or now - self._last_reindex < minimum_interval:
                return False
            self._reindexing = True
        def worker():
            try:
                smb = self._smb_getter()
                if smb is None:
                    return
                total, removed = self.index.reindex(smb.root)
                self._last_reindex = time.monotonic()
                self._record('media_reindex_done', files=total, removed=removed)
            except OSError as error:
                self._record('media_reindex_failed', detail={'category': type(error).__name__})
            finally:
                with self._reindex_lock:
                    self._reindexing = False
        threading.Thread(target=worker, name='media-reindex', daemon=True).start()
        return True

    def close(self):
        self.server.close()

    def provider(self, smb, device_id):
        return MediaProvider(smb, device_id, self)


class MediaProvider:
    """Per-channel, per-device view. The channel guard already ensures the
    bound smb object is the live one."""

    def __init__(self, smb, device_id, service):
        self.smb = smb
        self.device_id = device_id
        self.service = service
        self.listener = None  # register*MediaListener 登记的回调句柄（待捕获后接推送）

    @property
    def _scope(self):
        directory = self.smb.device_root(self.device_id)
        return directory.relative_to(self.smb.root).as_posix()

    def _vfile(self, row):
        dfs_path = self.smb.dfs_root + '/' + row['path']
        mime = CONTENT_TYPES.get(row['ext'], 'application/octet-stream')
        return vfile_wire(dfs_path, row['name'], row['size'], row['mtime'], mime)

    @staticmethod
    def _paging(spec):
        def number(*names, default):
            for name in names:
                value = spec.get(name)
                if value is None and name[0] == 'm':
                    continue
                try:
                    return int(value)
                except (TypeError, ValueError):
                    continue
            return default
        sort = spec.get('sortKey') or spec.get('mSortKey') or 'name'
        descending = number('sortType', 'mSortType', default=0) == 1
        return (number('startIndex', 'mStartIndex', default=1),
                min(number('pageCount', 'mPageCount', default=50), MAX_PAGE),
                str(sort), descending)

    @staticmethod
    def _subtypes(spec):
        raw = spec.get('subType') or spec.get('mSubType')
        if raw is None:
            return None
        if isinstance(raw, str):
            parts = raw.replace(';', ',').split(',')
        elif isinstance(raw, (list, tuple)):
            parts = list(raw)
        else:
            return None
        out = []
        for part in parts:
            part = str(part).strip().lower()
            if part:
                if not part.startswith('.'):
                    part = '.' + part
                out.append(part)
        return out or None

    def query(self, spec):
        category = spec.get('type') if spec.get('type') is not None else spec.get('mType')
        try:
            category = int(category)
        except (TypeError, ValueError):
            raise ValueError('Invalid category')
        if not 1 <= category <= 5:
            raise ValueError('Invalid category')
        start, count, sort, descending = self._paging(spec)
        rows = self.service.index.query(self._scope, category=category,
                                        subtypes=self._subtypes(spec), start=start,
                                        count=count, sort=sort, descending=descending)
        return [self._vfile(row) for row in rows]

    def category_list(self, spec):
        category = spec.get('type') if spec.get('type') is not None else spec.get('mType')
        try:
            category = int(category)
        except (TypeError, ValueError):
            return []
        if not 1 <= category <= 5:
            return []
        start, count, sort, descending = self._paging(spec)
        rows = self.service.index.query(self._scope, category=category,
                                        subtypes=self._subtypes(spec), start=start,
                                        count=count, sort=sort, descending=descending)
        return [self._vfile(row) for row in rows]

    def search(self, spec):
        key = spec.get('searchKey') if spec.get('searchKey') is not None else spec.get('mSearchKey')
        if not isinstance(key, str) or not key.strip():
            return []
        start, count, sort, descending = self._paging(spec)
        rows = self.service.index.search(self._scope, key.strip(), start=start,
                                         count=count, sort=sort, descending=descending)
        return [self._vfile(row) for row in rows]

    def media_url(self, dfs_path):
        self.smb.local_path(dfs_path, device_id=self.device_id)  # scope check only
        token = self.service.server.issue('m', dfs_path, self.device_id)
        return 'http://%s:%d/m/%s' % (self.service.server.host,
                                      self.service.server.port, token)

    def thumbnail_url(self, dfs_path, size):
        self.smb.local_path(dfs_path, device_id=self.device_id)
        token = self.service.server.issue('t', dfs_path, self.device_id)
        return 'http://%s:%d/t/%s?s=%d' % (self.service.server.host,
                                           self.service.server.port, token,
                                           max(1, int(size or 256)))

    def reindex(self):
        self.service.request_reindex(minimum_interval=0)
