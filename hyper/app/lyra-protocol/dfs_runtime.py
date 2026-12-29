"""Task-local DFS runtime with real SMB metadata and memory-only credentials."""
import base64
from concurrent.futures import ThreadPoolExecutor
from functools import partial
import json
import os
from pathlib import Path, PurePosixPath
import re
import socket
import struct
import subprocess
import time

from dfs_channel import DfsChannelServer,DFS_LOGICAL_SERVICE,FILE_LOGICAL_SERVICE,encode_external_data
from dfs_rpc_service import DfsRpcService, SambaUserInfo, PathInfo
from dfs_data_endpoint import DfsDataEndpoint
from diagnostic_fault import fault_detail
from backup_path_lookups import BackupPathLookups
from connection_status import public_device_id
from discovery_version import advance_discovery_version
from managed_storage import DEVICE_ROOTS
from managed_storage import ManagedStorage
from media_service import MediaService
import runtime_paths

DEMO_SHARE = 'XiaomiNativeLab'
DEMO_DIRECTORY = 'xiaomi-native-demo-563ca330'
DEMO_PATH = '/' + DEMO_SHARE + '/' + DEMO_DIRECTORY


class SmbDemo:
    def __init__(self, user, password):
        if not isinstance(user, str) or not re.fullmatch(r'[A-Za-z0-9_.-]{1,64}', user):
            raise ValueError('Invalid SMB user')
        if not isinstance(password, str) or not password or any(c in password for c in '\r\n\0'):
            raise ValueError('Invalid SMB password')
        self.user, self.password = user, password
        if not self.exists(None, DEMO_PATH):
            raise ValueError('Prepared isolated demo directory is absent')
        self.path_info(None)

    def _query(self, command):
        result = subprocess.run(['smbclient', '//127.0.0.1/' + DEMO_SHARE,
            '-m', 'SMB3', '-U', self.user, '-c', command],
            input=(self.password + '\n').encode(), capture_output=True, timeout=10)
        text = (result.stdout + result.stderr).decode('utf-8', 'replace')
        if 'NT_STATUS_OBJECT_NAME_NOT_FOUND' in text or 'NT_STATUS_OBJECT_PATH_NOT_FOUND' in text:
            return None
        statuses=set(re.findall(r'NT_STATUS_[A-Z_]+',text))
        # fnOS returns real basic-file metadata, then INVALID_DEVICE_REQUEST
        # for smbclient's optional stream-information query on a directory.
        optional_stream_warning=(command.startswith('allinfo ') and
            statuses=={'NT_STATUS_INVALID_DEVICE_REQUEST'} and
            re.search(r'^attributes:\s+\w+',text,re.M) is not None)
        if result.returncode or (statuses and not optional_stream_warning):
            raise RuntimeError('SMB metadata query failed')
        return text

    def exists(self, peer, path):
        if not isinstance(path, str) or (path != DEMO_PATH and not path.startswith(DEMO_PATH + '/')):
            raise ValueError('Path is outside the isolated demo root')
        # smbclient -c has its own command parser. Admit a path without quoting
        # ambiguities and never permit a second command or traversal.
        if (any(c in path for c in ';"\\\r\n\0') or
                any(part in ('.', '..') for part in path.split('/'))):
            raise ValueError('Unsupported SMB metadata path')
        relative = path[len('/' + DEMO_SHARE + '/'):]
        text=self._query('allinfo "' + relative + '"')
        if text is None:return False
        if not re.search(r'^attributes:\s+\w+',text,re.M):
            raise RuntimeError('SMB basic-file information was not returned')
        return True

    def path_info(self, peer):
        text = self._query('ls "' + DEMO_DIRECTORY + '"')
        match = re.search(r'(\d+) blocks of size (\d+)\.\s*(\d+) blocks available', text or '')
        if not match:
            raise RuntimeError('SMB capacity could not be verified')
        blocks, size, free = map(int, match.groups())
        return [PathInfo(0, DEMO_SHARE, DEMO_PATH, blocks * size, free * size)]

    def samba_info(self):
        return SambaUserInfo(self.user, self.password, 445, DEMO_SHARE, (DEMO_SHARE,))


def _param_summary(params):
    """手机 RPC 参数摘要：只取前几个短值，避免把长内容/敏感值写进日志。"""
    try:
        if isinstance(params, list):
            parts = []
            for item in params[:3]:
                if isinstance(item, (str, int, float)):
                    text = str(item)
                elif isinstance(item, dict):
                    text = ','.join(list(item)[:4])
                else:
                    text = type(item).__name__
                parts.append(text[:40])
            return '(' + ', '.join(parts) + ')' if parts else '()'
        if isinstance(params, dict):
            return '(' + ','.join(list(params)[:4]) + ')'
        return ''
    except Exception:
        return ''


class DfsRuntime:
    def __init__(self, host, own_short_id, root, record, storage_config=None, account_key=None):
        self.host, self.own_short_id = host, own_short_id
        self.root, self.record = Path(root), record
        self.smb = None
        self.storage_config = Path(storage_config) if storage_config else None
        self.account_key = account_key
        self.storage_enabled = True
        self.storage_stamp = None
        self.next_storage_check = 0
        self.storage_retry_delay = 1
        self.retry_at = 0
        self.storage_publication_pending = False
        self.storage_worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix='storage-probe')
        self.storage_probe = None
        self.media = None
        self._next_media_reindex = 0
        self._next_relink = 0
        if self.storage_config:
            try:
                self.storage_stamp = self._config_stamp()
                self.storage_enabled = self._enabled()
                if self.storage_enabled:
                    self.smb = ManagedStorage(self.storage_config, self.account_key)
            except (OSError, ValueError, subprocess.TimeoutExpired) as error:
                if self.storage_stamp is not None or not isinstance(error, FileNotFoundError):
                    self._retry_storage(error)
        if self.storage_config:
            try:
                self.media = MediaService(self.root, self.host,
                    int(os.environ.get('LYRA_MEDIA_PORT', '49530')),
                    lambda: self.smb, self.record)
                self.record('media_http_ready', port=self.media.server.port)
            except (OSError, ValueError) as error:
                self.record('media_http_failed', detail=fault_detail(error))
                self.media = None
        self.channels = {}
        self.channel_endpoints = {}
        self.endpoints = []
        self.backup_lookups = BackupPathLookups(self.root)
        self.control_path = self.root / 'runtime-control.sock'
        self.ready_path = self.root / 'runtime-ready.json'
        if self.control_path.exists() or self.control_path.is_symlink():
            if not self.control_path.is_socket():
                raise ValueError('Unexpected runtime control path')
            self.control_path.unlink()
        self.control = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.control.bind(str(self.control_path))
        os.chmod(self.control_path, 0o600)
        self.control.listen(1)
        self.control.setblocking(False)
        self._readiness()

    @property
    def ready(self):
        return self.smb is not None and self.storage_enabled

    def _readiness(self):
        if self.ready_path.is_symlink():
            raise ValueError('Unexpected readiness symlink')
        state = {'pid': os.getpid(), 'dfs_ready': self.ready, 'host': self.host,
                 'link_medium': 8192, 'demo_path': getattr(self.smb,'dfs_root',DEMO_PATH)}
        if self.ready:
            state['services'] = [{'service_name': 'DistributedFile',
                                 'app_name': 'com.milink.service', 'trusted_types': 1}]
        temp = self.root / ('.runtime-ready-' + str(os.getpid()))
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, 'w') as output:
            json.dump(state, output)
        os.replace(temp, self.ready_path)

    def _config_stamp(self):
        info = self.storage_config.stat()
        return info.st_ino, info.st_mtime_ns

    def _enabled(self):
        value = json.loads(self.storage_config.read_text(encoding='utf-8'))
        if not isinstance(value, dict):
            raise ValueError('Invalid storage configuration fields')
        return value.get('enabled', True) is True

    @staticmethod
    def _log_storage_error(error):
        """把存储配置被拒的真实原因落盘（事件通道不携带 detail，排障全靠这份）。"""
        import os as _os
        import time as _time
        path = str(runtime_paths.log_file('MH_STORAGE_ERROR_LOG', 'mh-storage-error.log'))
        try:
            with open(path, 'a', encoding='utf-8') as f:
                f.write('%s %s: %s\n' % (_time.strftime('%F %T'),
                                          type(error).__name__, error))
        except OSError:
            pass

    def _retry_storage(self, error):
        self._log_storage_error(error)
        self.record('dfs_configuration_rejected', detail=fault_detail(error))
        self.retry_at = time.monotonic() + self.storage_retry_delay
        self.storage_retry_delay = min(self.storage_retry_delay * 2, 60)

    def _publish_storage(self):
        self.storage_publication_pending = True
        self._readiness()
        advance_discovery_version(self.root)
        self.storage_publication_pending = False

    def _poll_storage(self):
        now = time.monotonic()
        if not self.storage_config or now < self.next_storage_check:
            return
        previous = self.ready
        self.next_storage_check = now + 1
        try:
            try:
                stamp = self._config_stamp()
            except FileNotFoundError:
                stamp = None  # The receiver is starting or stopping.
            if stamp != self.storage_stamp:
                self.smb = self.storage_probe = None
                self.storage_stamp = stamp
                self.storage_retry_delay, self.retry_at = 1, 0
                self.storage_enabled = False
                if stamp is not None:
                    self.storage_enabled = self._enabled()
            if stamp is None or not self.storage_enabled:
                return
            if self.smb is not None:
                if not self.smb.root.is_dir() or self.smb.root.resolve() != self.smb.root:
                    self.smb = None
                    raise ValueError('Invalid local storage directory')
                return
            if now < self.retry_at:
                return
            if self.storage_probe is None:
                # smbclient may take seconds. Keep the UDP loop available for other phones.
                self.storage_probe = self.storage_worker.submit(ManagedStorage, self.storage_config, self.account_key)
            if self.storage_probe.done():
                probe, self.storage_probe = self.storage_probe, None
                replacement = probe.result()
                if self._config_stamp() != stamp:
                    return
                self.smb = replacement
                self.storage_retry_delay = 1
            else:
                self.next_storage_check = now + .1
        except (OSError, ValueError, subprocess.TimeoutExpired) as error:
            self._retry_storage(error)
        finally:
            if self.ready != previous or self.storage_publication_pending:
                try:
                    self._publish_storage()
                except (OSError, ValueError, KeyError) as error:
                    self._log_storage_error(error)
                    self.record('dfs_configuration_rejected', detail=fault_detail(error))

    def _relink_async(self):
        """把授权目录投影成软链（非阻塞；授权变更后由 5 分钟周期或 relink 动作触发）。"""
        script = Path(__file__).resolve().parents[2] / 'tools' / 'lyra-link.sh'
        if not script.exists():
            return
        try:
            subprocess.Popen(['bash', str(script)], stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, close_fds=True)
        except OSError:
            pass

    def _log_app(self, level, message):
        """把关键事件同时写进应用日志（share/log/app.log），便于统一查看。"""
        try:
            import time as _t
            log_dir = os.environ.get('LOG_DIR') or str(runtime_paths.share_root() / 'log')
            os.makedirs(log_dir, exist_ok=True)
            with open(os.path.join(log_dir, 'app.log'), 'a', encoding='utf-8') as f:
                f.write('[%s] [%s] %s\n' % (_t.strftime('%Y-%m-%d %H:%M:%S'), level.upper(), message))
        except Exception:
            pass

    def poll(self, now_ms):
        self._poll_storage()
        if self.ready and now_ms >= self._next_relink:
            self._next_relink = now_ms + 300 * 1000
            self._relink_async()
        if self.media is not None and self.ready and now_ms >= self._next_media_reindex:
            self._next_media_reindex = now_ms + 900 * 1000
            self.media.request_reindex(minimum_interval=0)
        try:
            client, _ = self.control.accept()
        except BlockingIOError:
            client = None
        if client is not None:
            try:
                client.settimeout(2)
                _, uid, _ = struct.unpack('3i', client.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
                if uid != os.geteuid():
                    raise ValueError('Runtime control requires the package user')
                data = bytearray()
                while b'\n' not in data and len(data) <= 8192:
                    part = client.recv(8192 - len(data) + 1)
                    if not part: break
                    data.extend(part)
                config = json.loads(data)
                if config == {'action': 'storage-status'} or (set(config) == {'action', 'deviceId'} and
                        config['action'] == 'storage-status' and isinstance(config['deviceId'], str) and
                        re.fullmatch(r'[0-9a-f]{12}', config['deviceId'])):
                    device_id = config.get('deviceId')
                    channels = sum(device_id is None or channel.device_id == device_id for channel in self.channels.values())
                    client.sendall(json.dumps({'state': 'storage_status', 'channels': channels,
                                               'ready': self.ready}).encode() + b'\n')
                    return
                if set(config) == {'action'} and config['action'] == 'reload-storage' and self.storage_config:
                    stamp = self._config_stamp()
                    enabled = self._enabled()
                    replacement = None
                    if enabled:
                        replacement=ManagedStorage(self.storage_config, self.account_key)
                        if self.channels and any(getattr(self.smb,key,None)!=getattr(replacement,key,None)
                                for key in ('user','password','port','share','directory','root')):
                            raise ValueError('Do not replace storage during active channels')
                    if self._config_stamp() != stamp:
                        raise ValueError('Invalid storage configuration fields')
                    self.storage_stamp, self.storage_enabled = stamp, enabled
                    self.smb, self.storage_probe = replacement, None
                    self.storage_retry_delay, self.next_storage_check, self.retry_at = 1, 0, 0
                elif set(config) == {'action'} and config['action'] == 'relink':
                    self._relink_async()
                elif set(config) == {'action'} and config['action'] == 'reindex-media' and self.media is not None:
                    self.media.request_reindex(minimum_interval=0)
                elif set(config) == {'action', 'user', 'password'} and config['action'] == 'configure-smb':
                    if self.channels:raise ValueError('Do not replace credentials during active channels')
                    self.smb = SmbDemo(config['user'], config['password'])
                else:
                    raise ValueError('Unsupported runtime command')
                config.clear(); data.clear()
                self._publish_storage()
                client.sendall(json.dumps({'state':'smb_ready' if self.ready else 'storage_disabled',
                    'credentials_persisted':False}).encode()+b'\n')
                self.record('dfs_runtime_ready', isolated_demo_path=DEMO_PATH)
            except Exception as error:
                try: client.sendall(json.dumps({'state': 'rejected', 'category': type(error).__name__}).encode() + b'\n')
                except OSError: pass
                self.record('dfs_configuration_rejected', category=type(error).__name__, detail=fault_detail(error))
            finally:
                client.close()
        for endpoint in list(self.endpoints):
            for event in endpoint.poll(now_ms):
                self.record('dfs_data_progress', state=event)
                if event in ('data_bootstrap_timeout', 'data_idle_timeout', 'data_clock_error',
                             'data_send_queue_limit', 'data_receive_queue_limit', 'data_packet_reply_limit',
                             'data_udp_send_error', 'data_udp_receive_error', 'data_packet_handler_error', 'data_protocol_error'):
                    self.record(event, detail={**(endpoint.failure or {}), 'device': endpoint.device_id})
            if endpoint.closed:
                self.endpoints.remove(endpoint)

    def make_channel(self, auth_result, peer_ip, *, logical_service=DFS_LOGICAL_SERVICE, local_ip=None,
                     device_metadata=None, trace=None):
        if not self.ready or len(self.channels) >= 8:
            raise ValueError('DFS is unavailable or at capacity')
        import secrets
        channel_id = secrets.randbelow(0x7ffffffe) + 1
        peer_did = auth_result.peer_identity.did
        device_id = public_device_id(peer_did)
        peer_short = base64.urlsafe_b64decode(peer_did + '=' * (-len(peer_did) % 4))[:4].hex().upper()
        if logical_service not in (DFS_LOGICAL_SERVICE,FILE_LOGICAL_SERVICE):
            raise ValueError('Unknown DFS channel service')
        smb = self.smb
        exists_provider = smb.exists
        path_info_provider = smb.path_info
        remove_metadata = checksum_provider = None
        if isinstance(smb, ManagedStorage):

            def observe_backup(directory, exists):
                try:
                    self.backup_lookups.observe(directory, device_id, exists)
                except OSError as error:
                    report_fault('backup_attribution', fault_detail(error))

            def observe_blocked_backup(directory, task_id):
                try:
                    self.backup_lookups.observe(directory, device_id, False, restore_task_id=task_id)
                except OSError as error:
                    report_fault('backup_attribution', fault_detail(error))

            next_view_check = 0
            def observe_view(folder, shared):
                nonlocal next_view_check
                now = time.monotonic()
                if trace and now >= next_view_check:
                    next_view_check = now + 2
                    trace.note('backup_view', scope='shared' if shared else 'own', phase=smb._backup_view(folder))

            exists_provider = partial(smb.exists, device_id=device_id, observe_backup=observe_backup, observe_view=observe_view,
                                      observe_blocked_backup=observe_blocked_backup)
            def path_info_provider(peer):
                parent = smb.root / DEVICE_ROOTS
                try:
                    before = set(os.listdir(parent)) if parent.is_dir() else set()
                except OSError:
                    before = set()
                out = smb.path_info(peer, device_id=device_id,
                                    market_name=(device_metadata or {}).get('marketName'),
                                    observe_view=observe_view)
                try:
                    after = set(os.listdir(parent)) if parent.is_dir() else set()
                except OSError:
                    after = before
                if after - before:
                    # 新设备目录刚生成：立刻投影授权目录，不等 5 分钟周期
                    self._relink_async()
                return out

            remove_metadata = partial(smb.remove_backup_metadata, device_id=device_id)
            checksum_provider = partial(smb.file_md5, device_id=device_id)
            if self.media is not None:
                # MD5 结果缓存（v2 欠账）：命中免全量重读。key=(路径,size,mtime,ctime)，
                # 命中前仍 stat 比对；miss/失配回落 file_md5 的 TOCTOU 防护全量读。
                # 本地测试：tools/test_regression.py::test_md5_cache_hit_and_invalidation
                checksum_provider = self._cached_checksum(smb, device_id, checksum_provider)
        media_provider = None
        if isinstance(smb, ManagedStorage) and self.media is not None:
            media_provider = self.media.provider(smb, device_id)
        def report_fault(stage, detail):
            self.record(stage, detail={**detail, 'device': device_id})

        rpc = (DfsRpcService(self.own_short_id, smb.samba_info(), path_info_provider,
            expected_peer_device_id=peer_short, exists_provider=exists_provider, remove_metadata=remove_metadata,
            remove_entry=(partial(smb.delete_entry, device_id=device_id) if isinstance(smb, ManagedStorage) else None),
            checksum_provider=checksum_provider, on_fault=report_fault,
            media_provider=media_provider, capture=self._capture_rpc)
            if logical_service==DFS_LOGICAL_SERVICE else None)
        def packet_handler(packet, route='data'):
            if rpc is None:
                raise ValueError('File-channel application operation is outside LAN SMB demo')
            # An old phone connection must not use the former root after
            # storage has been disabled or switched to another location.
            if not self.ready or (smb is not self.smb and any(
                    getattr(smb, key, None) != getattr(self.smb, key, None)
                    for key in ('user', 'password', 'port', 'share', 'directory', 'root'))):
                raise ValueError('Invalid local storage directory')
            started = time.monotonic()
            result = rpc.handle_npacket(packet, route=route)
            cost_ms = (time.monotonic() - started) * 1000
            self.record('dfs_rpc_processed', initialized=rpc.initialized, replies=len(result),
                        method=getattr(rpc, 'last_method', None))
            self._log_app('info', 'dfs rpc %s %s -> code=%s replies=%d %.0fms' % (
                getattr(rpc, 'last_method', None) or '-',
                _param_summary(getattr(rpc, 'last_params', None)),
                getattr(rpc, 'last_code', 0), len(result), cost_ms))
            return result
        def data_endpoint_settings():
            """同网段代理时，数据端点使用固定端口并接受代理源地址。"""
            port = 0
            port_count = 1
            proxy_ip = None
            try:
                if self.storage_config:
                    settings_path = Path(self.storage_config).parent / 'lyra-settings.json'
                    saved = json.loads(settings_path.read_text(encoding='utf-8'))
                    saved = saved.get('settings') if isinstance(saved, dict) else {}
                    saved = saved if isinstance(saved, dict) else {}
                    if saved.get('proxyTargetHost'):
                        # 代理启用：与 lyra-kcp.sh / console._reserved_kcp_ports 同口径，
                        # 统一读 proxyDataPort / proxyDataPortRange（缺省 49522 / 16）。
                        dp = saved.get('proxyDataPort')
                        if type(dp) is not int:
                            dp = saved.get('dataPort')
                        if type(dp) is not int:
                            dp = 49522
                        if 1024 <= dp <= 65535:
                            port = dp
                        dr = saved.get('proxyDataPortRange')
                        if type(dr) is not int:
                            dr = saved.get('dataPortRange')
                        if type(dr) is not int:
                            dr = 16
                        if 1 <= dr <= 64:
                            port_count = dr
                    else:
                        if type(saved.get('dataPort')) is int and 1024 <= saved['dataPort'] <= 65535:
                            port = saved['dataPort']
                        if type(saved.get('dataPortRange')) is int and 1 <= saved['dataPortRange'] <= 64:
                            port_count = saved['dataPortRange']
                    if saved.get('advertiseHost'):
                        proxy_ip = str(saved['advertiseHost']).strip()
            except (OSError, ValueError, TypeError, AttributeError):
                pass
            return port, port_count, proxy_ip

        def ready_port(request):
            data_port, data_port_count, proxy_ip = data_endpoint_settings()
            endpoint = DfsDataEndpoint(local_ip or self.host, peer_ip, channel_id, request.trans_key,
                packet_handler, user_security_key=request.user_security_key,
                owner_alive=lambda: self.channels.get(channel_id) is channel and channel.logical_accepted,
                port=data_port, port_count=data_port_count, proxy_ip=proxy_ip)
            if rpc is not None:
                endpoint.poll_replies = partial(rpc.poll_checksum, 'data')
                endpoint.on_close = partial(rpc.cancel_checksum, 'data')
            endpoint.device_id = device_id
            self.endpoints.append(endpoint)
            self.channel_endpoints.setdefault(channel_id, []).append(endpoint)
            self.record('dfs_data_endpoint_ready', port=endpoint.port)
            return endpoint.port
        channel = DfsChannelServer(channel_id, ready_port,logical_service=logical_service,
            packet_handler=lambda wire, message_id: [(0, reply) for reply in packet_handler(wire, channel.control_type)])
        if rpc is not None:
            def poll_replies():
                for kind in (4, 5):
                    for reply in rpc.poll_checksum(kind):
                        yield kind, encode_external_data(channel.peer_port_request.client_channel_id, reply)
            channel.poll_replies = poll_replies
            channel.on_close = rpc.cancel_checksum
        channel.device_id = device_id
        self.channels[channel_id] = channel
        return channel

    def release(self, channel):
        self.channels.pop(channel.server_channel_id, None)
        if channel.on_close:
            channel.on_close()
        for endpoint in self.channel_endpoints.pop(channel.server_channel_id, []):
            endpoint.close()
            if endpoint in self.endpoints: self.endpoints.remove(endpoint)

    def close(self):
        for channel in list(self.channels.values()): self.release(channel)
        for endpoint in self.endpoints: endpoint.close()
        self.endpoints.clear(); self.channels.clear(); self.channel_endpoints.clear(); self.smb = None
        self.storage_worker.shutdown(wait=False, cancel_futures=True)
        self.control.close()
        self.control_path.unlink(missing_ok=True)
        self.ready_path.unlink(missing_ok=True)
        if self.media is not None:
            self.media.close()
            self.media = None
        self.backup_lookups.close()

    def _capture_rpc(self, method, params):
        """Bounded diagnostic capture of media RPC shapes (disable: LYRA_RPC_CAPTURE=0)."""
        if os.environ.get('LYRA_RPC_CAPTURE', '1') == '0':
            return
        try:
            line = json.dumps({'time': int(time.time()), 'method': method, 'params': params},
                              ensure_ascii=False, default=str)
            if len(line) > 4000:
                line = line[:4000] + '...'
            path = self.root / 'rpc-capture.jsonl'
            existed = path.exists()
            with open(path, 'a', encoding='utf-8') as output:
                output.write(line + '\n')
            if not existed:
                os.chmod(path, 0o600)
        except OSError:
            pass

    def _cached_checksum(self, smb, device_id, base):
        """Wrap smb.file_md5 with the MediaIndex md5_cache table."""
        index = self.media.index

        def provider(peer, path, cancelled):
            target = info = None
            try:
                target = smb.local_path(path, device_id=device_id)
                info = os.stat(target)
                row = index.cached_md5(target.relative_to(smb.root).as_posix())
            except (ValueError, OSError):
                row = None
            if (info is not None and row is not None and
                    (row['size'], row['mtime_ns'], row['ctime_ns']) ==
                    (info.st_size, info.st_mtime_ns, info.st_ctime_ns)):
                self.record('media_md5_cache', hit=True)
                return row['md5']
            digest = base(peer, path, cancelled)
            if target is not None:
                # 全量读完成后存"读后 stat"：读后文件若再变，下次必然失配重算。
                try:
                    after = os.stat(target)
                    index.store_md5(target.relative_to(smb.root).as_posix(),
                                    after.st_size, after.st_mtime_ns, after.st_ctime_ns, digest)
                except (ValueError, OSError):
                    pass
            return digest
        return provider
