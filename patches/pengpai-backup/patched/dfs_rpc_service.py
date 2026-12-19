"""Limited original DistributedFile RPC over an explicitly nonfragmented path.

SMB secrets remain in memory. Storage providers handle lookup and the phone's
requests to replace an incoming descriptor or clear a restore marker.
"""
from dataclasses import dataclass
import json
import re
import struct

from channel_data_socket import _read_tlv, _tlv

# ================= 补丁 2026-12-18 =================
_DEBUG_LOG = '/vol1/@appdata/pengpai.yueqihe/state/rpc-debug.log'
_VSHARE = '/XiaomiStorage'
_ATTR_DIR = 0x10
_APP_STATE_DIR = '/vol1/@appdata/pengpai.yueqihe/state'


def _resolve_share_root():
    """备份根目录从应用自己的状态文件反推，补丁里不写任何与账号相关的路径。

    localRoot 形如 ``<备份根>/backups``，取其上一级即根目录；读不到时按
    ``/vol*/<uid>/PengpaiBackup/*/backups`` 扫描兜底，仍可用 PENGPAI_SHARE_ROOT 覆盖。
    """
    import glob as _glob
    import os as _os
    env = (_os.environ.get('PENGPAI_SHARE_ROOT') or '').strip()
    if env:
        return env.rstrip('/')
    state = (_os.environ.get('PENGPAI_STATE_DIR') or _APP_STATE_DIR).rstrip('/')
    candidates = [state + '/storage-runtime.json']
    candidates += sorted(_glob.glob(state + '/receivers/*/storage-runtime.json'))
    for path in candidates:
        try:
            with open(path, encoding='utf-8') as handle:
                local = (json.load(handle).get('localRoot') or '').strip()
        except Exception:
            continue
        if not local:
            continue
        root = _os.path.dirname(local.rstrip('/'))
        if root and _os.path.isdir(root):
            return root
    for path in sorted(_glob.glob('/vol*/[0-9]*/[Pp]engpai[Bb]ackup/*/backups')):
        root = _os.path.dirname(path.rstrip('/'))
        if _os.path.isdir(root):
            return root
    return ''


_SHARE_ROOT = _resolve_share_root()


def _debug_log(kind, payload):
    try:
        import time as _t
        text = json.dumps(payload, ensure_ascii=False, default=str)
        if len(text) > 8000:
            text = text[:8000] + '...<truncated>'
        with open(_DEBUG_LOG, 'a', encoding='utf-8') as fh:
            fh.write(json.dumps({'ts': int(_t.time()), 'kind': kind, 'body': text},
                                ensure_ascii=False) + '\n')
    except Exception:
        pass


def _v2l(vpath):
    import os as _os
    if not _SHARE_ROOT:
        return None
    if not isinstance(vpath, str) or not vpath.startswith(_VSHARE):
        return None
    rest = vpath[len(_VSHARE):].lstrip('/')
    base = _os.path.realpath(_SHARE_ROOT)
    target = _os.path.realpath(_os.path.join(base, rest)) if rest else base
    if target != base and not target.startswith(base + _os.sep):
        return None
    return target


def _smb_file(vpath, local):
    import os as _os, mimetypes as _mt
    st = _os.stat(local)
    isdir = _os.path.isdir(local)
    name = _os.path.basename(local)
    mime = 'inode/directory' if isdir else (_mt.guess_type(local)[0] or 'application/octet-stream')
    return {
        'attributes': _ATTR_DIR if isdir else 0,
        'createTime': int(st.st_ctime * 1000),
        'displayName': name,
        'fileExtraAttributes': {},
        'fileSize': 0 if isdir else int(st.st_size),
        'height': 0,
        'lastAccessTime': int(st.st_atime * 1000),
        'lastWriteTime': int(st.st_mtime * 1000),
        'mimeType': mime,
        'path': vpath,
        'title': name,
        'width': 0,
    }


def _category_listing(service, params):
    import os as _os
    result = {'fileList': [], 'progress': 100, 'total': 0}
    try:
        path = None
        query = {}
        if isinstance(params, list):
            for item in params:
                if isinstance(item, dict):
                    query = item
                elif isinstance(item, str) and item.startswith('/'):
                    path = item
        if path is None:
            path = getattr(service, '_monitor_path', None)
        if not isinstance(path, str):
            _debug_log('category-error', {'reason': 'no path'})
            return result
        local = _v2l(path)
        if not local or not _os.path.isdir(local):
            _debug_log('category-error', {'reason': 'dir missing', 'vpath': path, 'local': local})
            return result
        entries = []
        for name in sorted(_os.listdir(local)):
            if name.startswith('.'):
                continue
            try:
                entries.append(_smb_file(path.rstrip('/') + '/' + name, _os.path.join(local, name)))
            except OSError:
                continue
        result['total'] = len(entries)
        try:
            start = int(query.get('startIndex') or 0)
        except (TypeError, ValueError):
            start = 0
        try:
            count = int(query.get('pageCount') or 200)
        except (TypeError, ValueError):
            count = 200
        if count <= 0 or count > 2000:
            count = 200
        result['fileList'] = entries[start:start + count]
        _debug_log('category-result', {'path': path, 'total': len(entries),
                                       'returned': len(result['fileList']), 'query': query})
    except Exception as exc:
        _debug_log('category-exception', {'error': repr(exc)[:300]})
    return result
# ================= 补丁结束 =================


import distributedfile_wire as codec
from diagnostic_fault import fault_detail

# Map only known SDK operations to constant diagnostic categories.
_UNSUPPORTED_OPERATIONS = {
    'distributedfile.getFileMd5Async': 'Unsupported checksum request',
    'distributedfile.sendCustomRequest': 'Unsupported custom request',
    'distributedfile.getCategoryFileList': 'Unsupported category listing',
    'distributedfile.queryTypeDb': 'Unsupported category listing',
    'distributedfile.generateDb': 'Unsupported media indexing',
    'distributedfile.getMediaThumbnailURL': 'Unsupported thumbnail request',
    'distributedfile.queryThumbnail': 'Unsupported thumbnail request',
    'distributedfile.queryAllThumbnail': 'Unsupported thumbnail request',
    'distributedfile.registerRouterMediaListener': 'Unsupported media notifications',
    'distributedfile.registerAndroidMediaListener': 'Unsupported media notifications',
    'distributedfile.queryDb': 'Unsupported database query',
    'distributedfile.initSearch': 'Unsupported search request',
    'distributedfile.search': 'Unsupported search request',
    'distributedfile.getMediaURL': 'Unsupported media request',
}

SambaUserInfo = codec.SambaUserInfo
PathInfo = codec.PathInfo


@dataclass(frozen=True, repr=False)
class NPacket:
    kind: int
    message_id: int
    payload: bytes


def encode_npacket(payload, *, message_id=0):
    """Original BySocket Packet.fromBytes/fromMessage TLV, before GCM.

    Root(type101,tagffff) carries kindBE16 then its group(type100,tag=kind).
    kind1 has one bytes child(type5,tag0). kind5 additionally has a uint16
    message-id child(type7,tag1). Ordinary Java RPC uses kind1 only.
    """
    if not isinstance(payload, bytes) or not 0 < len(payload) <= 1024:
        raise ValueError('NPacket payload exceeds the small demo bound')
    if type(message_id) is not int or not 0 <= message_id <= 0xffff:
        raise ValueError('Invalid NPacket uint16 message id')
    kind = 5 if message_id else 1
    children = _tlv(5, 0, payload)
    if message_id:
        children += _tlv(7, 1, struct.pack('>H', message_id))
    return _tlv(0x101, 0xffff, struct.pack('>H', kind) + _tlv(0x100, kind, children))


def decode_npacket(wire):
    if not isinstance(wire, bytes) or not 26 < len(wire) <= 1060:
        raise ValueError('Invalid small NPacket envelope')
    node_type, tag, body, end = _read_tlv(wire)
    if (node_type, tag) != (0x101, 0xffff) or end != len(wire) or len(body) < 2:
        raise ValueError('Invalid NPacket root')
    kind = struct.unpack_from('>H', body)[0]
    if kind not in (1, 5):
        raise ValueError('Unsupported application NPacket kind')
    group_type, group_tag, children, group_end = _read_tlv(body, 2)
    if (group_type, group_tag) != (0x100, kind) or group_end != len(body):
        raise ValueError('Invalid NPacket group')
    values = {}
    offset = 0
    while offset < len(children):
        child_type, child_tag, payload, offset = _read_tlv(children, offset)
        if child_tag in values:
            raise ValueError('Duplicate NPacket field')
        if (child_type, child_tag) == (5, 0):
            if not 0 < len(payload) <= 1024:
                raise ValueError('Invalid NPacket bytes field')
            values[0] = payload
        elif kind == 5 and (child_type, child_tag) == (7, 1) and len(payload) == 2:
            values[1] = struct.unpack('>H', payload)[0]
        else:
            raise ValueError('Unexpected NPacket field')
    if set(values) != ({0, 1} if kind == 5 else {0}):
        raise ValueError('Missing NPacket field')
    return NPacket(kind, values.get(1, 0), values[0])


def _no_duplicate_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('Duplicate JSON key')
        result[key] = value
    return result


def _no_nonfinite(_value):
    raise ValueError('Nonfinite JSON constant')


def _java_id(value):
    return type(value) is int and -(1 << 31) <= value < (1 << 31)


def _absolute_path(value):
    """Accept a canonical DFS absolute path, never an SMB URL or local path.

    The caller-owned provider must also confine lookups to its advertised test
    root. Pass the validated original string unchanged so no URL decoding or
    path normalization can silently redirect a lookup.
    """
    if (not isinstance(value, str) or not value.startswith('/') or
            '\\' in value or any(ord(char) < 32 or ord(char) == 127 for char in value)):
        raise ValueError('Expected DFS absolute path')
    if value != '/' and any(part in ('', '.', '..') for part in value[1:].split('/')):
        raise ValueError('Expected canonical DFS absolute path')
    return value


class DfsRpcService:
    """Callable SDK Packet adapter for a confirmed raw, no-fragment branch.

    path_info_provider(peer_device_id)->list[PathInfo] supplies actual accessible
    SMB paths and capacity; this class invents no NAS path-type enumeration.
    Optional exists_provider(peer_short_id, absolute_path)->bool performs actual
    read-only lookups inside that provider's advertised root. Without it,
    isExist is unavailable. Its path is the original /share/path, not smb://.
    Set fragment_negotiated only from the real SDK socket negotiation. If true,
    this limited adapter refuses to decode or emit raw packets, even below1KiB.
    """
    supports_fragment = False

    def __init__(self, server_device_id, smb_info, path_info_provider, *,
                 expected_peer_device_id=None, exists_provider=None, remove_metadata=None, fragment_negotiated=False,
                 max_message_bytes=1024, on_fault=None, md5_provider=None):
        if not isinstance(server_device_id, str) or not server_device_id or '\0' in server_device_id:
            raise ValueError('Expected own server device id')
        if not isinstance(smb_info, SambaUserInfo):
            raise ValueError('Expected in-memory SambaUserInfo')
        smb_info.to_wire()
        if not callable(path_info_provider):
            raise ValueError('Expected actual SMB path-info provider')
        if exists_provider is not None and not callable(exists_provider):
            raise ValueError('Expected read-only exists provider or None')
        if remove_metadata is not None and not callable(remove_metadata):
            raise ValueError('Expected metadata provider or None')
        if md5_provider is not None and not callable(md5_provider):
            raise ValueError('Expected read-only md5 provider or None')
        if type(fragment_negotiated) is not bool or fragment_negotiated:
            raise ValueError('Raw RPC adapter requires fragment negotiation disabled')
        if type(max_message_bytes) is not int or not 128 <= max_message_bytes <= 1024:
            raise ValueError('Small RPC bound must be128..1024bytes')
        self.server_device_id = server_device_id
        self.smb_info = smb_info
        self.path_info_provider = path_info_provider
        self.exists_provider = exists_provider
        self.md5_provider = md5_provider
        self.remove_metadata = remove_metadata
        self.peer_device_id = expected_peer_device_id
        self.fragment_negotiated = fragment_negotiated
        self.max_message_bytes = max_message_bytes
        self.initialized = False
        self._pending = set()
        self._next_id = 1
        self.callback_error_count = 0
        self.on_fault = on_fault

    def _report_fault(self, stage, code, error=None, *, method=None, folder_monitor=False):
        if self.on_fault is None:
            return
        detail = fault_detail(error) if error is not None else {}
        if stage == 'rpc_unknown' and method in _UNSUPPORTED_OPERATIONS:
            label = 'Unsupported folder monitoring' if folder_monitor else _UNSUPPORTED_OPERATIONS[method]
            detail['text'] = label.replace(' ', '_')
        if type(code) is int and -32768 <= code <= 32767:
            detail['rpc'] = code
        self.on_fault(stage, detail)


    def _decode(self, raw):
        if self.fragment_negotiated:
            raise ValueError('SDK fragment framing requires a separate decoder')
        if not isinstance(raw, bytes) or not 0 < len(raw) <= self.max_message_bytes or raw[:1] != b'{':
            raise ValueError('Expected small raw UTF-8 JSON-RPC packet')
        try:
            message = json.loads(raw.decode('utf-8'), object_pairs_hook=_no_duplicate_keys,
                                 parse_constant=_no_nonfinite)
        except (ValueError, UnicodeError, RecursionError) as exc:
            raise ValueError('Invalid strict JSON-RPC packet') from exc
        # Reuse the established Java-derived handle/method and version checks.
        codec.decode(raw)
        if 'id' not in message or not _java_id(message['id']):
            raise ValueError('Supported synchronous RPC requires a Java int id')
        if 'method' in message:
            if set(message) - {'jsonrpc', 'id', 'method', 'params'}:
                raise ValueError('Unexpected RPC request fields')
        else:
            if set(message) - {'jsonrpc', 'id', 'result', 'error'} or ('result' in message) == ('error' in message):
                raise ValueError('Unexpected RPC response fields')
        return message

    def _encode(self, message):
        raw = codec.encode(message)
        if len(raw) > self.max_message_bytes:
            raise ValueError('RPC response exceeds the nonfragmented demo bound')
        return raw

    def _peer(self, value):
        if not isinstance(value, str) or not value or '\0' in value or len(value) > 512:
            raise ValueError('Invalid peer device id')
        if self.peer_device_id is not None and value != self.peer_device_id:
            raise ValueError('RPC device id changed within the authenticated channel')
        return value

    def _callback_id(self, exclude):
        if len(self._pending) >= 128:
            raise ValueError('Too many pending init callbacks')
        while self._next_id in self._pending or self._next_id == exclude:
            self._next_id = 1 if self._next_id == 0x7fffffff else self._next_id + 1
        value = self._next_id
        self._next_id = 1 if value == 0x7fffffff else value + 1
        return value

    def handle_json(self, raw):
        message = self._decode(raw)
        request_id = message['id']
        if 'method' not in message:
            _debug_log('callback-reply', {'id': request_id,
                                          'result': message.get('result'),
                                          'error': message.get('error')})
            if request_id not in self._pending:
                raise ValueError('RPC response does not match a pending callback')
            if 'error' in message:
                self.callback_error_count += 1
                response = message['error']
                self._report_fault('rpc_phone_callback', response.get('code') if isinstance(response, dict) else None)
            elif message['result'] is not None:
                raise ValueError('Void init callback returned a non-null result')
            self._pending.remove(request_id)
            return []
        method = message['method']
        params = message.get('params')
        _debug_log('request', {'method': method, 'params': params})
        # Directory monitoring is requested independently of SMB enumeration.
        # Inspect only the fixed operation tag, never parse or log the path payload.
        folder_monitor = (method == 'distributedfile.sendCustomRequest' and
                          isinstance(params, list) and len(params) == 3 and
                          params[1] == 'android_type_monitor_folder')
        # Never forward the method, arguments, response body or phone-supplied message.
        def reject(code, message, error=None):
            stage = {'distributedfile.init': 'rpc_init', 'distributedfile.getPathInfo': 'rpc_path',
                     'distributedfile.isExist': 'rpc_lookup', 'distributedfile.removeDirectory': 'rpc_metadata'}.get(method, 'rpc_unknown')
            self._report_fault(stage, code, error, method=method, folder_monitor=folder_monitor)
            return [self._encode(codec.error(code, message, request_id=request_id))]

        if method == 'distributedfile.init':
            try:
                if not isinstance(params, list) or len(params) != 2:
                    raise ValueError('Invalid init parameters')
                peer = self._peer(params[0])
                callback = codec.ServiceRef.from_status_callback(params[1])
            except ValueError as error:
                return reject(-32602, 'Invalid params', error)
            callback_id = self._callback_id(request_id)
            _debug_log('init-callback', {'to': callback.handle_name,
                                         'server_device_id': self.server_device_id,
                                         'status': 0,
                                         'port': self.smb_info.port,
                                         'user': self.smb_info.user_name,
                                         'samba_root': self.smb_info.samba_root,
                                         'samba_root_list': list(self.smb_info.samba_root_list or ()),
                                         'password_len': len(self.smb_info.password)})
            output = [self._encode(codec.success(request_id, None)),
                self._encode(codec.init_callback(callback, self.server_device_id, 0,
                                                 self.smb_info, request_id=callback_id))]
            self.peer_device_id = peer
            self.initialized = True
            self._pending.add(callback_id)
            return output
        if method == 'distributedfile.getPathInfo':
            try:
                if not isinstance(params, list) or len(params) != 1:
                    raise ValueError('Invalid getPathInfo parameters')
                peer = self._peer(params[0])
            except ValueError as error:
                return reject(-32602, 'Invalid params', error)
            try:
                paths = self.path_info_provider(peer)
            except (OSError, ValueError) as error:
                return reject(-32603, 'Storage path unavailable', error)
            if not isinstance(paths, list) or not all(isinstance(path, PathInfo) for path in paths):
                raise ValueError('SMB path-info provider must return PathInfo list')
            output = self._encode(codec.success(request_id, paths))
            self.peer_device_id = peer
            return [output]
        if method in ('distributedfile.isExist', 'distributedfile.removeDirectory'):
            removing = method == 'distributedfile.removeDirectory'
            provider = self.remove_metadata if removing else self.exists_provider
            if provider is None:
                return reject(-32601, 'Method unavailable')
            try:
                if not isinstance(params, list) or len(params) != 2:
                    raise ValueError('Invalid isExist parameters')
                peer = self._peer(params[0])
                if not re.fullmatch(r'[0-9A-Fa-f]{8}', peer):
                    raise ValueError('Expected public short device id')
                path = _absolute_path(params[1])
            except ValueError as error:
                return reject(-32602, 'Invalid params', error)
            try:
                result = provider(peer, path)
                if removing:
                    result = 0
                elif type(result) is not bool:
                    raise ValueError('Exists provider must return bool')
            except Exception as error:
                # Never report an unavailable filesystem as "does not exist",
                # or reflect a provider exception that may contain credentials.
                return reject(-32603, 'Filesystem lookup failed', error)
            self.peer_device_id = peer
            return [self._encode(codec.success(request_id, result))]
        if method == 'distributedfile.getFileMd5':
            # 手机端 NASTransferService.checkChunkMd5() 走这里做端到端校验与断点续传判定。
            # 原版返回 -32601，手机打一行 "remote md5 is null, network busy, skip md5 check"
            # 就直接跳过校验，等于备份完成后没有任何远端核对。
            provider = self.md5_provider
            if provider is None:
                return reject(-32601, 'Method unavailable')
            try:
                if not isinstance(params, list) or len(params) != 2:
                    raise ValueError('Invalid getFileMd5 parameters')
                peer = self._peer(params[0])
                if not re.fullmatch(r'[0-9A-Fa-f]{8}', peer):
                    raise ValueError('Expected public short device id')
                path = _absolute_path(params[1])
            except ValueError as error:
                return reject(-32602, 'Invalid params', error)
            try:
                digest = provider(peer, path)
            except (OSError, ValueError) as error:
                return reject(-32603, 'Checksum unavailable', error)
            self.peer_device_id = peer
            return [self._encode(codec.success(request_id, digest))]
        if method == 'distributedfile.sendCustomRequest':
            # 手机端目录监视注册（小米智能存储语义）。原版直接 -32601，
            # 导致手机端只显示自己创建的条目，看不到服务端已有目录。
            try:
                if not isinstance(params, list) or len(params) < 3:
                    raise ValueError('Invalid sendCustomRequest parameters')
                peer = self._peer(params[0])
                request_type = params[1]
                payload = params[2]
            except (ValueError, TypeError):
                return [self._encode(codec.error(-32602, 'Invalid params', request_id=request_id))]
            if request_type != 'android_type_monitor_folder':
                return reject(-32601, 'Method not found')
            try:
                import time as _t
                with open('/vol1/@appdata/pengpai.yueqihe/protocol/monitor_folder.log', 'a') as _f:
                    _f.write('%s\t%s\t%s\n' % (_t.strftime('%Y-%m-%dT%H:%M:%S'), peer, str(payload)[:400]))
            except Exception:
                pass
            try:
                arr = json.loads(payload) if isinstance(payload, str) else payload
                if isinstance(arr, list) and arr and isinstance(arr[0], dict):
                    _mp = arr[0].get('_data')
                    if isinstance(_mp, str) and _mp.startswith('/'):
                        self._monitor_path = _mp
                        _debug_log('monitor-path', {'path': _mp})
            except Exception:
                pass
            self.peer_device_id = peer
            return [self._encode(codec.success(request_id, None))]
        if method == 'distributedfile.getCategoryFileList':
            _debug_log('category-params', {'params': params})
            return [self._encode(codec.success(request_id, _category_listing(self, params)))]
        return reject(-32601, 'Method not found')

    def _log_outbound(self, raws):
        import json as _j
        for r in raws:
            try:
                m = _j.loads(r.decode('utf-8'))
            except Exception:
                continue
            if 'method' in m:
                _debug_log('outbound', {'method': m['method'], 'id': m.get('id')})
        return raws

    def handle_npacket(self, packet_wire):
        """Consume one decrypted SocketPacket, return unencrypted reply NPackets."""
        packet = decode_npacket(packet_wire)
        if packet.kind != 1 or packet.message_id:
            raise ValueError('Typed NPacket application messages are unsupported by RPC')
        return [encode_npacket(raw) for raw in self.handle_json(packet.payload)]

    def __call__(self, packet_wire, header_message_id):
        # Original LyraRpcTransport.send uses Packet.fromBytes, not fromMessage.
        if type(header_message_id) is not int or header_message_id != 0:
            raise ValueError('Typed/synchronous SDK Packet message IDs are unsupported')
        raws = self.handle_npacket(packet_wire)
        self._log_outbound(raws)
        return [(0, wire) for wire in raws]
