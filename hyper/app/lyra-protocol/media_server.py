"""Bounded HTTP endpoint for media streaming and thumbnails.

Serves only HMAC-tokenized URLs issued by the DFS RPC layer; there is no
directory listing and no unauthenticated path. Tokens expire; each token
binds the DFS path, the backup device scope and the operation kind. The
storage resolver is a callable supplied per request so a stopped or replaced
ManagedStorage never serves bytes.
"""
import base64
import hashlib
import hmac
import os
from pathlib import Path
import shutil
import struct
import subprocess
import tempfile
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

TOKEN_TTL = 600
MAX_THUMB = 1024
DEFAULT_CACHE_LIMIT = 2 * 1024 ** 3   # 2 GiB; override with LYRA_MEDIA_CACHE_LIMIT
PRUNE_CHECK_BYTES = 256 * 1024 ** 2   # prune once this much has been freshly written
CONTENT_TYPES = {
    '.jpg': 'image/jpeg', '.jpeg': 'image/jpeg', '.png': 'image/png',
    '.gif': 'image/gif', '.bmp': 'image/bmp', '.webp': 'image/webp',
    '.heic': 'image/heic', '.mp4': 'video/mp4', '.mov': 'video/quicktime',
    '.mkv': 'video/x-matroska', '.avi': 'video/x-msvideo', '.webm': 'video/webm',
    '.3gp': 'video/3gpp', '.m4v': 'video/x-m4v', '.ts': 'video/mp2t',
    '.flv': 'video/x-flv', '.wmv': 'video/x-ms-wmv', '.mpg': 'video/mpeg',
    '.mp3': 'audio/mpeg', '.flac': 'audio/flac', '.wav': 'audio/wav',
    '.aac': 'audio/aac', '.m4a': 'audio/mp4', '.ogg': 'audio/ogg',
    '.opus': 'audio/opus', '.pdf': 'application/pdf', '.txt': 'text/plain',
}
# ffmpeg can decode these straight to a scaled JPEG frame.
THUMB_SOURCE = {'.jpg', '.jpeg', '.png', '.gif', '.bmp', '.webp', '.heic',
                '.mp4', '.mov', '.mkv', '.avi', '.webm', '.3gp', '.m4v',
                '.ts', '.flv', '.wmv', '.mpg'}


def _b64(raw):
    return base64.urlsafe_b64encode(raw).rstrip(b'=').decode('ascii')


def _unb64(text):
    return base64.urlsafe_b64decode(text + '=' * (-len(text) % 4))


class MediaServer:
    def __init__(self, host, port, secret_path, cache_dir, resolver):
        """resolver(kind, dfs_path, device_id) -> local Path or None."""
        self.secret = self._load_secret(Path(secret_path))
        self.cache = Path(cache_dir)
        self.cache.mkdir(parents=True, exist_ok=True)
        self.resolver = resolver
        self.ffmpeg = shutil.which('ffmpeg')
        self.cache_limit = DEFAULT_CACHE_LIMIT
        try:
            self.cache_limit = max(64 * 1024 ** 2, int(os.environ.get('LYRA_MEDIA_CACHE_LIMIT', '')))
        except ValueError:
            pass
        self._bytes_since_prune = 0
        self.cache_pruned_files = 0
        self._server = None
        self._bind(host, port)

    @staticmethod
    def _load_secret(path):
        data = None
        try:
            data = path.read_bytes()
        except FileNotFoundError:
            pass
        if not data or len(data) != 32:
            import secrets
            data = secrets.token_bytes(32)
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, 'wb') as output:
                output.write(data)
        return data

    def _bind(self, host, port):
        server = self
        for candidate in range(int(port), int(port) + 16):
            try:
                self._server = ThreadingHTTPServer((host, candidate), _Handler)
                self._server.daemon_threads = True
                self._server.media = server
                break
            except OSError:
                continue
        if self._server is None:
            raise OSError('Media HTTP port range is unavailable')
        import threading
        threading.Thread(target=self._server.serve_forever, name='media-http',
                         daemon=True).start()

    @property
    def port(self):
        return self._server.server_address[1]

    @property
    def host(self):
        return self._server.server_address[0]

    def close(self):
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None

    def _sign(self, message):
        return hmac.new(self.secret, message, hashlib.sha256).digest()[:10]

    def issue(self, kind, dfs_path, device_id, *, ttl=TOKEN_TTL):
        expires = int(time.time()) + ttl
        payload = b'%s\0%s\0%s\0%d' % (kind.encode('ascii'), dfs_path.encode('utf-8'),
                                       device_id.encode('ascii'), expires)
        return _b64(payload) + '.' + _b64(self._sign(payload))

    def verify(self, token):
        try:
            body, signature = token.split('.', 1)
            payload = _unb64(body)
            if not hmac.compare_digest(self._sign(payload), _unb64(signature)):
                return None
            kind, path, device_id, expires = payload.decode('utf-8').split('\0')
            if kind not in ('m', 't') or int(expires) < time.time():
                return None
            return kind, path, device_id
        except (ValueError, UnicodeError):
            return None

    def resolve(self, kind, dfs_path, device_id):
        local = self.resolver(kind, dfs_path, device_id)
        if not isinstance(local, Path):
            return None
        try:
            info = local.stat()
        except OSError:
            return None
        import stat as _stat
        if not _stat.S_ISREG(info.st_mode):
            return None
        return local

    def thumbnail(self, local, size):
        if not self.ffmpeg or local.suffix.lower() not in THUMB_SOURCE:
            return None
        size = min(max(1, int(size)), MAX_THUMB)
        key = hashlib.sha256(('%s\0%d\0%d' % (str(local), local.stat().st_mtime_ns, size))
                             .encode()).hexdigest()[:32]
        target = self.cache / (key + '.jpg')
        if target.is_file() and target.stat().st_size:
            return target
        scale = "scale='min(iw,%d)':-2" % size
        command = [self.ffmpeg, '-hide_banner', '-loglevel', 'error', '-y']
        if local.suffix.lower() in {'.mp4', '.mov', '.mkv', '.avi', '.webm', '.3gp',
                                    '.m4v', '.ts', '.flv', '.wmv', '.mpg'}:
            command += ['-ss', '3']
        command += ['-i', str(local), '-frames:v', '1', '-vf', scale,
                    '-q:v', '4', str(target)]
        try:
            result = subprocess.run(command, capture_output=True, timeout=30)
        except (OSError, subprocess.TimeoutExpired):
            return None
        if result.returncode == 0 and target.is_file():
            # LRU：每新写 256MB 检查一次总量，超限按最旧清理到限额内。
            try:
                self._bytes_since_prune += target.stat().st_size
                if self._bytes_since_prune >= PRUNE_CHECK_BYTES:
                    self._prune_cache()
            except OSError:
                pass
            return target
        return None

    def _prune_cache(self):
        self._bytes_since_prune = 0
        entries = []
        total = 0
        for item in self.cache.iterdir():
            try:
                info = item.stat()
            except OSError:
                continue
            if item.is_file():
                entries.append((info.st_mtime, info.st_size, item))
                total += info.st_size
        if total <= self.cache_limit:
            return
        entries.sort()
        for _mtime, size, item in entries:
            if total <= self.cache_limit:
                break
            try:
                item.unlink()
                total -= size
                self.cache_pruned_files += 1
            except OSError:
                pass


class _Handler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'
    server_version = 'LyraMedia/1.0'

    def log_message(self, fmt, *args):  # Keep phone IPs out of shared logs.
        pass

    @property
    def media(self):
        return self.server.media

    def _reject(self, code):
        self.send_response(code)
        self.send_header('Content-Length', '0')
        self.end_headers()

    def do_HEAD(self):
        self._stream(head=True)

    def do_GET(self):
        parsed = urlparse(self.path)
        if parsed.path.startswith('/m/'):
            self._stream(head=False)
        elif parsed.path.startswith('/t/'):
            self._thumb(parsed)
        else:
            self._reject(404)

    def _stream(self, head):
        verified = self.media.verify(self.path[3:])
        if verified is None:
            return self._reject(403)
        local = self.media.resolve(*verified)
        if local is None:
            return self._reject(404)
        size = local.stat().st_size
        ctype = CONTENT_TYPES.get(local.suffix.lower(), 'application/octet-stream')
        first, last = 0, size - 1
        partial = False
        rng = self.headers.get('Range')
        if rng and rng.startswith('bytes='):
            try:
                spec = rng[6:].split(',')[0].strip()
                if spec.startswith('-'):
                    first = max(0, size - int(spec[1:]))
                else:
                    first = int(spec.split('-')[0])
                    if '-' in spec:
                        last = min(size - 1, int(spec.split('-', 1)[1] or size - 1))
                if first > last or first >= size:
                    raise ValueError
                partial = True
            except ValueError:
                self.send_response(416)
                self.send_header('Content-Range', 'bytes */%d' % size)
                self.send_header('Content-Length', '0')
                self.end_headers()
                return
        self.send_response(206 if partial else 200)
        self.send_header('Content-Type', ctype)
        self.send_header('Accept-Ranges', 'bytes')
        self.send_header('Content-Range', 'bytes %d-%d/%d' % (first, last, size))
        length = last - first + 1
        self.send_header('Content-Length', str(length))
        self.end_headers()
        if head:
            return
        with open(local, 'rb') as source:
            source.seek(first)
            remaining = length
            while remaining:
                block = source.read(min(remaining, 256 * 1024))
                if not block:
                    break
                self.wfile.write(block)
                remaining -= len(block)

    def _thumb(self, parsed):
        token = parsed.path[3:]
        verified = self.media.verify(token)
        if verified is None:
            return self._reject(403)
        local = self.media.resolve(*verified)
        if local is None:
            return self._reject(404)
        size = 256
        try:
            values = parse_qs(parsed.query)
            size = int((values.get('s') or ['256'])[0])
        except ValueError:
            pass
        target = self.media.thumbnail(local, size)
        if target is None:
            return self._reject(404)
        body = target.read_bytes()
        self.send_response(200)
        self.send_header('Content-Type', 'image/jpeg')
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'private, max-age=86400')
        self.end_headers()
        self.wfile.write(body)
