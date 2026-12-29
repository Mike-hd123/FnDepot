"""Limited original DistributedFile RPC over an explicitly nonfragmented path.

SMB secrets remain in memory. Storage providers handle lookup and the phone's
requests to replace an incoming descriptor or clear a restore marker.
"""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from threading import Event
import json
import re
import struct

from channel_data_socket import _read_tlv, _tlv

import distributedfile_wire as codec
from diagnostic_fault import fault_detail
import runtime_paths

# Map only known SDK operations to constant diagnostic categories. The media
# family is implemented behind media_provider; these labels remain for the
# genuinely unsupported remainder.
_UNSUPPORTED_OPERATIONS = {
    'distributedfile.getFileMd5': 'Unsupported checksum request',
    'distributedfile.getFileMd5Async': 'Unsupported checksum request',
    'distributedfile.sendCustomRequest': 'Unsupported custom request',
    'distributedfile.queryAllThumbnail': 'Unsupported thumbnail request',
    'distributedfile.queryDb': 'Unsupported database query',
}

# Media RPCs served through media_provider (media_service.py). The binder name
# queryTypeDbPage maps to the same observed wire method.
_MEDIA_OPERATION = {
    'distributedfile.queryTypeDb': 'query',
    'distributedfile.queryTypeDbPage': 'query',
    'distributedfile.getCategoryFileList': 'category_list',
    'distributedfile.getMediaURL': 'media_url',
    'distributedfile.queryThumbnail': 'thumbnail_url',
    'distributedfile.getMediaThumbnailURL': 'thumbnail_url',
    'distributedfile.initSearch': 'init_search',
    'distributedfile.search': 'search',
    'distributedfile.generateDb': 'generate_db',
    'distributedfile.registerRouterMediaListener': 'listener',
    'distributedfile.registerAndroidMediaListener': 'listener',
}

# One page of dual-key VFiles must still fit a single channel frame (uint16).
MAX_NPACKET_PAYLOAD = 60000

# Only two concurrent disk readers across the authenticated channels. The
# server caps open channels; each may have at most one outstanding digest.
_CHECKSUM_WORKERS = ThreadPoolExecutor(max_workers=2, thread_name_prefix='backup-md5')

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
    if not isinstance(payload, bytes) or not 0 < len(payload) <= MAX_NPACKET_PAYLOAD:
        raise ValueError('NPacket payload exceeds the single-frame bound')
    if type(message_id) is not int or not 0 <= message_id <= 0xffff:
        raise ValueError('Invalid NPacket uint16 message id')
    kind = 5 if message_id else 1
    children = _tlv(5, 0, payload)
    if message_id:
        children += _tlv(7, 1, struct.pack('>H', message_id))
    return _tlv(0x101, 0xffff, struct.pack('>H', kind) + _tlv(0x100, kind, children))


def decode_npacket(wire):
    if not isinstance(wire, bytes) or not 26 < len(wire) <= MAX_NPACKET_PAYLOAD + 60:
        raise ValueError('Invalid NPacket envelope')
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
            if not 0 < len(payload) <= MAX_NPACKET_PAYLOAD:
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
                 expected_peer_device_id=None, exists_provider=None, remove_metadata=None, remove_entry=None,
                 fragment_negotiated=False,
                 max_message_bytes=MAX_NPACKET_PAYLOAD, on_fault=None, checksum_provider=None,
                 media_provider=None, capture=None):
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
        if remove_entry is not None and not callable(remove_entry):
            raise ValueError('Expected entry-removal provider or None')
        self.remove_entry = remove_entry
        if type(fragment_negotiated) is not bool or fragment_negotiated:
            raise ValueError('Raw RPC adapter requires fragment negotiation disabled')
        if type(max_message_bytes) is not int or not 128 <= max_message_bytes <= MAX_NPACKET_PAYLOAD:
            raise ValueError('RPC bound must be 128..%d bytes' % MAX_NPACKET_PAYLOAD)
        if media_provider is not None and not callable(getattr(media_provider, 'query', None)):
            raise ValueError('Expected media provider or None')
        if capture is not None and not callable(capture):
            raise ValueError('Expected capture logger or None')
        self.server_device_id = server_device_id
        self.smb_info = smb_info
        self.path_info_provider = path_info_provider
        self.exists_provider = exists_provider
        self.remove_metadata = remove_metadata
        self.checksum_provider = checksum_provider
        self.media_provider = media_provider
        self.capture = capture
        self._checksum = None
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

    def cancel_checksum(self, route=None):
        if self._checksum is not None and (route is None or route == self._checksum[0]):
            _, _, cancelled, job = self._checksum
            self._checksum = None
            cancelled.set()
            job.cancel()

    def poll_checksum(self, route):
        if self._checksum is None or route != self._checksum[0]:
            return []
        _, request_id, _, job = self._checksum
        if not job.done():
            return []
        self._checksum = None
        try:
            digest = job.result()
            if not isinstance(digest, str) or not re.fullmatch('[0-9a-f]{32}', digest):
                raise ValueError('Invalid checksum')
            reply = codec.success(request_id, digest)
        except Exception as error:
            self._report_fault('rpc_checksum', -32603, error)
            reply = codec.error(-32603, 'Checksum unavailable', request_id=request_id)
        return [encode_npacket(self._encode(reply))]

    def handle_json(self, raw, *, route='data'):
        message = self._decode(raw)
        request_id = message['id']
        if 'method' not in message:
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
        # 供上层记录：手机每次调用哪个 RPC（排查"设备不列出"时定位卡点）
        self.last_method = method
        self.last_params = params
        self.last_code = 0
        # 排障：记录手机发来的每个 RPC（方法 + 参数摘要）
        try:
            import os as _os, time as _time
            _p = str(runtime_paths.log_file('MH_DFS_RPC_LOG', 'mh-dfs-rpc.log'))
            with open(_p, 'a', encoding='utf-8') as f:
                f.write('%s IN  %s params=%s\n' % (_time.strftime('%F %T'), method, repr(params)[:300]))
        except OSError:
            pass
        # Android sends this opt-in after SMB enumeration, independently of
        # the upload. A NAS does not publish Android MediaStore events.
        folder_monitor = (method == 'distributedfile.sendCustomRequest' and
                          isinstance(params, list) and len(params) == 3 and
                          params[1] == 'android_type_monitor_folder')
        # Never forward the method, arguments, response body or phone-supplied message.
        def reject(code, message, error=None):
            stage = {'distributedfile.init': 'rpc_init', 'distributedfile.getPathInfo': 'rpc_path',
                     'distributedfile.isExist': 'rpc_lookup', 'distributedfile.removeDirectory': 'rpc_metadata',
                     'distributedfile.getFileMd5': 'rpc_checksum', 'distributedfile.getFileMd5Async': 'rpc_checksum'}.get(method, 'rpc_unknown')
            self.last_code = code
            # 排障落盘：手机每次被拒的 RPC（方法/错误码/参数/异常）
            try:
                import os as _os, time as _time
                path = str(runtime_paths.log_file('MH_DFS_RPC_LOG', 'mh-dfs-rpc.log'))
                with open(path, 'a', encoding='utf-8') as f:
                    f.write('%s %s code=%s stage=%s params=%s error=%s\n' % (
                        _time.strftime('%F %T'), method, code, stage,
                        repr(params)[:300], (type(error).__name__ + ': ' + str(error)) if error else '-'))
            except OSError:
                pass
            self._report_fault(stage, code, error, method=method, folder_monitor=folder_monitor)
            return [self._encode(codec.error(code, message, request_id=request_id))]

        if folder_monitor:
            try:
                peer = self._peer(params[0])
                if not isinstance(params[2], str):
                    raise ValueError('Invalid monitor parameters')
            except ValueError as error:
                return reject(-32602, 'Invalid params', error)
            # sendCustomRequest returns an integer: nonzero declines this
            # optional subscription. Never claim to have installed a watcher.
            self.peer_device_id = peer
            return [self._encode(codec.success(request_id, -1))]
        if self.checksum_provider and method in ('distributedfile.getFileMd5', 'distributedfile.getFileMd5Async'):
            asynchronous = method.endswith('Async')
            try:
                if not isinstance(params, list) or len(params) != (3 if asynchronous else 2):
                    raise ValueError('Invalid checksum parameters')
                peer = self._peer(params[0])
                if not re.fullmatch(r'[0-9A-Fa-f]{8}', peer):
                    raise ValueError('Expected public short device id')
                path = _absolute_path(params[1])
                if asynchronous and (not isinstance(params[2], str) or not params[2]):
                    raise ValueError('Invalid checksum request ID')
            except ValueError as error:
                return reject(-32602, 'Invalid params', error)
            self.peer_device_id = peer
            if asynchronous:
                # Xiaomi DfsConnection.getFileMd5 falls back to getFileMd5 ONLY
                # on -32601. Returning 0 would promise an out-of-band file packet.
                return [self._encode(codec.error(-32601, 'Use getFileMd5', request_id=request_id))]
            if self._checksum is not None:
                return reject(-32603, 'Checksum busy')
            cancelled = Event()
            try:
                job = _CHECKSUM_WORKERS.submit(self.checksum_provider, peer, path, cancelled)
            except RuntimeError as error:
                return reject(-32603, 'Checksum unavailable', error)
            self._checksum = (route, request_id, cancelled, job)
            return []
        if method == 'distributedfile.init':
            try:
                if not isinstance(params, list) or len(params) != 2:
                    raise ValueError('Invalid init parameters')
                peer = self._peer(params[0])
                callback = codec.ServiceRef.from_status_callback(params[1])
            except ValueError as error:
                return reject(-32602, 'Invalid params', error)
            callback_id = self._callback_id(request_id)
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
                try:
                    import os as _os, time as _time
                    _p = str(runtime_paths.log_file('MH_DFS_RPC_LOG', 'mh-dfs-rpc.log'))
                    # 打 absolute_path：手机就是拿它拼 SMB 路径的，排障第一现场
                    _desc = '; '.join('%s(type=%s,subs=%d)' % (getattr(x, 'absolute_path', '?'),
                                                              getattr(x, 'kind', '?'),
                                                              len(getattr(x, 'sub_paths', ()) or ()))
                                      for x in paths)[:300]
                    with open(_p, 'a', encoding='utf-8') as f:
                        f.write('%s OUT getPathInfo -> %s\n' % (_time.strftime('%F %T'), _desc))
                except OSError:
                    pass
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
                if removing:
                    # 先按备份元数据清理；授权目录里的普通文件/文件夹走 remove_entry
                    try:
                        provider(peer, path)
                    except ValueError:
                        if self.remove_entry is None:
                            raise
                        self.remove_entry(peer, path)
                    result = 0
                else:
                    result = provider(peer, path)
                    if type(result) is not bool:
                        raise ValueError('Exists provider must return bool')
            except Exception as error:
                # Never report an unavailable filesystem as "does not exist",
                # or reflect a provider exception that may contain credentials.
                return reject(-32603, 'Filesystem lookup failed', error)
            self.peer_device_id = peer
            return [self._encode(codec.success(request_id, result))]
        if method in _MEDIA_OPERATION:
            operation = _MEDIA_OPERATION[method]
            if self.capture is not None:
                try:
                    self.capture(method, params)
                except Exception:
                    pass  # Diagnostics must never break a live request.
            if self.media_provider is None:
                return reject(-32601, 'Method unavailable')
            try:
                value = self._media_reply(operation, params)
                return [self._fit(request_id, value)]
            except ValueError as error:
                return reject(-32602, 'Invalid params', error)
            except (OSError, RuntimeError) as error:
                return reject(-32603, 'Media service failed', error)
        return reject(-32601, 'Method not found')

    @staticmethod
    def _media_spec(params):
        """Locate the query object and path among the positional arguments.

        The milink service serializes its binder QueryParams/SearchParams here;
        the exact layout is confirmed from captures, so accept the object in
        any position and any path string. Unknown shapes still reach the
        capture logger before the provider runs.
        """
        if not isinstance(params, list) or not params:
            raise ValueError('Invalid media parameters')
        peer = params[0]
        if not isinstance(peer, str) or not peer or len(peer) > 512:
            raise ValueError('Invalid peer device id')
        spec, path = None, None
        for item in params[1:]:
            if isinstance(item, dict):
                spec = item
            elif isinstance(item, str) and item.startswith('/'):
                path = item
        return peer, (spec if spec is not None else {}), path

    def _media_reply(self, operation, params):
        peer, spec, path = self._media_spec(params)
        self._peer(peer)
        self.peer_device_id = peer
        provider = self.media_provider
        if operation in ('query', 'category_list', 'search'):
            rows = provider.query(spec) if operation == 'query' else (
                provider.category_list(spec) if operation == 'category_list'
                else provider.search(spec))
            if not isinstance(rows, list):
                raise ValueError('Media provider must return a list')
            return rows
        if operation == 'media_url':
            if path is None:
                raise ValueError('Expected media path')
            url = provider.media_url(_absolute_path(path))
            if not isinstance(url, str) or not url.startswith('http'):
                raise ValueError('Invalid media URL')
            return url
        if operation == 'thumbnail_url':
            if path is None:
                raise ValueError('Expected thumbnail path')
            size = 0
            for item in params[1:]:
                if type(item) is int and 0 < item <= 8192:
                    size = item
            url = provider.thumbnail_url(_absolute_path(path), size or 256)
            if not isinstance(url, str) or not url.startswith('http'):
                raise ValueError('Invalid thumbnail URL')
            return url
        if operation == 'init_search':
            return 0
        if operation == 'generate_db':
            provider.reindex()
            return 0
        if operation == 'listener':
            # 登记回调句柄（provider.listener），推送的方法名/载荷需真机捕获后
            # 再实现（rpc-capture.jsonl 会记下手机传来的完整 spec）。
            # 当前手机按自身拉取刷新兜底；绝不伪造"已推送"。
            if isinstance(spec, dict) and spec.get('handleName'):
                provider.listener = spec
            return 0
        raise ValueError('Unknown media operation')

    def _fit(self, request_id, value):
        """Trim a VFile page until the reply fits one channel frame."""
        while True:
            try:
                return self._encode(codec.success(request_id, value))
            except ValueError:
                if not isinstance(value, list) or len(value) < 2:
                    raise RuntimeError('Media reply exceeds the frame bound')
                del value[len(value) // 2:]

    def handle_npacket(self, packet_wire, *, route='data'):
        """Consume one decrypted SocketPacket, return unencrypted reply NPackets."""
        packet = decode_npacket(packet_wire)
        if packet.kind != 1 or packet.message_id:
            raise ValueError('Typed NPacket application messages are unsupported by RPC')
        return [encode_npacket(raw) for raw in self.handle_json(packet.payload, route=route)]

    def __call__(self, packet_wire, header_message_id):
        # Original LyraRpcTransport.send uses Packet.fromBytes, not fromMessage.
        if type(header_message_id) is not int or header_message_id != 0:
            raise ValueError('Typed/synchronous SDK Packet message IDs are unsupported')
        return [(0, wire) for wire in self.handle_npacket(packet_wire)]
