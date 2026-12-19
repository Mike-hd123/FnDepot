"""Task-local DFS runtime with real SMB metadata and memory-only credentials."""
import base64
from functools import partial
import json
import os
from pathlib import Path, PurePosixPath
import re
import socket
import struct
import subprocess
import time

from dfs_channel import DfsChannelServer,DFS_LOGICAL_SERVICE,FILE_LOGICAL_SERVICE
from dfs_rpc_service import DfsRpcService, SambaUserInfo, PathInfo
from dfs_data_endpoint import DfsDataEndpoint
from diagnostic_fault import fault_detail
from backup_path_lookups import BackupPathLookups
from connection_status import public_device_id
from discovery_version import advance_discovery_version
from managed_storage import ManagedStorage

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
        if self.storage_config and self.storage_config.is_file():
            self.storage_enabled = json.loads(self.storage_config.read_text()).get('enabled', True)
            self.storage_stamp = self.storage_config.stat().st_mtime_ns
            if self.storage_enabled:
                try:self.smb = ManagedStorage(self.storage_config, self.account_key)
                except (OSError, ValueError, subprocess.TimeoutExpired) as error:
                    self.record('dfs_configuration_rejected', detail=fault_detail(error))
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

    def poll(self, now_ms):
        if self.storage_config and time.monotonic()>=self.next_storage_check:
            self.next_storage_check=time.monotonic()+1
            try:
                stamp=self.storage_config.stat().st_mtime_ns
                if stamp!=self.storage_stamp:
                    previous=self.ready
                    self.storage_enabled=json.loads(self.storage_config.read_text()).get('enabled',True) is True
                    if self.storage_enabled and self.smb is None:
                        self.smb=ManagedStorage(self.storage_config, self.account_key)
                    self.storage_stamp=stamp
                    if previous!=self.ready:self._readiness()
            except FileNotFoundError: pass  # Normal while the receiver is starting or stopping.
            except (OSError,ValueError,subprocess.TimeoutExpired) as error:
                self.record('dfs_configuration_rejected', detail=fault_detail(error))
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
                    configured=json.loads(self.storage_config.read_text())
                    self.storage_enabled=configured.get('enabled',True) is True
                    if self.storage_enabled:
                        replacement=ManagedStorage(self.storage_config, self.account_key)
                        if self.channels and any(getattr(self.smb,key,None)!=getattr(replacement,key,None)
                                for key in ('user','password','port','share','directory','root')):
                            raise ValueError('Do not replace storage during active channels')
                        self.smb=replacement
                elif set(config) == {'action', 'user', 'password'} and config['action'] == 'configure-smb':
                    if self.channels:raise ValueError('Do not replace credentials during active channels')
                    self.smb = SmbDemo(config['user'], config['password'])
                else:
                    raise ValueError('Unsupported runtime command')
                config.clear(); data.clear()
                advance_discovery_version(self.root)
                self._readiness()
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
                     device_metadata=None):
        if not self.ready or len(self.channels) >= 8:
            raise ValueError('DFS is unavailable or at capacity')
        import secrets
        channel_id = secrets.randbelow(0x7ffffffe) + 1
        peer_did = auth_result.peer_identity.did
        device_id = public_device_id(peer_did)
        peer_short = base64.urlsafe_b64decode(peer_did + '=' * (-len(peer_did) % 4))[:4].hex().upper()
        if logical_service not in (DFS_LOGICAL_SERVICE,FILE_LOGICAL_SERVICE):
            raise ValueError('Unknown DFS channel service')
        # 临时排查：记录通道用的是哪个逻辑服务、哪个包、哪些设备元数据。
        # 用于判断文件管理器与备份是否走不同服务，从而能否按应用下发不同路径。
        self.record('dfs_channel_open', device=device_id, logical_service=logical_service,
                    peer_ip=peer_ip, metadata=device_metadata or {})
        smb = self.smb
        exists_provider = smb.exists
        path_info_provider = smb.path_info
        remove_metadata = None
        md5_provider = None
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

            exists_provider = partial(smb.exists, device_id=device_id, observe_backup=observe_backup,
                                      observe_blocked_backup=observe_blocked_backup)
            def path_info_provider(peer):
                return smb.path_info(peer, device_id=device_id,
                                     market_name=(device_metadata or {}).get('marketName'),
                                     file_service=(logical_service == FILE_LOGICAL_SERVICE))

            remove_metadata = partial(smb.remove_backup_metadata, device_id=device_id)
            md5_provider = partial(smb.file_md5, device_id=device_id)
        def report_fault(stage, detail):
            self.record(stage, detail={**detail, 'device': device_id})

        rpc = (DfsRpcService(self.own_short_id, smb.samba_info(), path_info_provider,
            expected_peer_device_id=peer_short, exists_provider=exists_provider, remove_metadata=remove_metadata,
            md5_provider=md5_provider, on_fault=report_fault)
            if logical_service==DFS_LOGICAL_SERVICE else None)
        def packet_handler(packet):
            if rpc is None:
                raise ValueError('File-channel application operation is outside LAN SMB demo')
            result = rpc.handle_npacket(packet)
            self.record('dfs_rpc_processed', initialized=rpc.initialized, replies=len(result))
            return result
        def ready_port(request):
            endpoint = DfsDataEndpoint(local_ip or self.host, peer_ip, channel_id, request.trans_key,
                packet_handler, user_security_key=request.user_security_key,
                owner_alive=lambda: self.channels.get(channel_id) is channel and channel.logical_accepted)
            endpoint.device_id = device_id
            self.endpoints.append(endpoint)
            self.channel_endpoints.setdefault(channel_id, []).append(endpoint)
            self.record('dfs_data_endpoint_ready', port=endpoint.port)
            return endpoint.port
        channel = DfsChannelServer(channel_id, ready_port,logical_service=logical_service,
            packet_handler=lambda wire, message_id: [(0, reply) for reply in packet_handler(wire)])
        channel.device_id = device_id
        self.channels[channel_id] = channel
        return channel

    def release(self, channel):
        self.channels.pop(channel.server_channel_id, None)
        for endpoint in self.channel_endpoints.pop(channel.server_channel_id, []):
            endpoint.close()
            if endpoint in self.endpoints: self.endpoints.remove(endpoint)

    def close(self):
        for endpoint in self.endpoints: endpoint.close()
        self.endpoints.clear(); self.channels.clear(); self.channel_endpoints.clear(); self.smb = None
        self.control.close()
        self.control_path.unlink(missing_ok=True)
        self.ready_path.unlink(missing_ok=True)
        self.backup_lookups.close()
