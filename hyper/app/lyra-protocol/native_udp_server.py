"""Isolated original netbus UDP/KCP listener with opt-in DFS runtime.

Each peer's datagrams pass through the recovered KCP and mesh layers to an
explicit session handler. Logs contain categories/counters only, never wire data,
account IDs, credentials, certificate subjects, keys or SMB passwords.
"""
import argparse
import base64
import hashlib
import json
from pathlib import Path
import secrets
import selectors
import socket
import struct
import time

from kcp_wire import KcpSession,CONV,PUSH,KcpError
from mesh_wire import MeshDecoder,encode_mesh
from netbus_frames import PhysicalSyncServer,UnsupportedFrame,decode_message,encode_message
from logical_control import LogicalControlServer, REJECT_SERVICE
from logical_payload import unpack_payload,pack_payload
from networking_sync import parse_device_sync,reply_device_sync,local_trusted_info,SERVICE_NAME,receive_change_notification
from account_pair_server import HandshakeError
from connection_cipher import ConnectionCipherError
from dfs_channel import DFS_LOGICAL_SERVICE,FILE_LOGICAL_SERVICE,InvalidPeerChannel
from quick_connect import QuickConnectError
from connection_status import connection_status
from storage_trace import StorageTrace, TraceWindow, advertised_services
from diagnostic_fault import fault_detail, FaultWindow
from device_metadata import device_metadata
from network_addresses import read_lan_bindings
import runtime_paths

KEEPALIVE_SECONDS = 20
PEER_IDLE_SECONDS = 90


class NativeSession:
    def __init__(self,device_info,make_account_pair,own_trusted_info,*,dfs_runtime=None,key_cache=None):
        self.physical=PhysicalSyncServer(secrets.randbelow(0x7ffffffe)+1,device_info)
        self.make_account_pair=make_account_pair
        self.own_trusted_info=own_trusted_info
        self.logical={}
        self.peer_did=None
        self.peer_short_id=None
        self.peer_type=None
        self.state="await_sync"
        self.trusted=False
        self.dfs_runtime=dfs_runtime
        self.dfs_channels={}
        self.peer_ip=None
        self.local_ip=None
        self.quick_streams={}
        self.observations=[]
        self.key_cache=key_cache
        self.device_metadata={}
        self.trace=StorageTrace()

    def close(self):
        for channel in self.dfs_channels.values():
            self.dfs_runtime.release(channel)
        self.dfs_channels.clear()
        self.logical.clear()
        self.quick_streams.clear()
        self.trusted=False
        self.device_metadata.clear()

    def deferred_replies(self):
        for control in self.logical.values():
            channel = self.dfs_channels.get(control.local_net_id)
            if channel and channel.poll_replies and control.trusted and control.service_accepted:
                for kind, wire in channel.poll_replies():
                    yield kind, pack_payload(kind, control.peer_net_id, wire, cipher=control.cipher)

    def keepalive(self):
        if not self.trusted or self.physical.state != 'synced':
            return []
        return [(1, self.physical.keepalive_request())]

    def update_device_metadata(self, control, wire):
        identity=getattr(getattr(control,'auth_result',None),'peer_identity',None)
        metadata=device_metadata(wire,getattr(identity,'did',None))
        if metadata:
            self.device_metadata.update(metadata)
            self.trace.profile(self.device_metadata)
            self.observations.append({'event':'peer_metadata_received',
                'model_available':bool(self.device_metadata.get('model')),
                'market_name_available':bool(self.device_metadata.get('marketName'))})

    def receive(self,data_type,payload):
        if data_type==1:
            event=self.physical.receive(data_type,payload)
            quick=b''
            if event["event"]=="physical_synced":
                request=decode_message("MiConnectFrame",payload)["v0"]["physical"]["sync_request"]
                peer=request['device']
                quick=request.get('private_data',b'')
                encoded=peer.get("device_id",b"")
                if len(encoded)!=8:raise UnsupportedFrame("Peer physical device id is not original short uppercase hex")
                try:digest=bytes.fromhex(encoded.decode("ascii"))
                except (ValueError,UnicodeDecodeError) as error:raise UnsupportedFrame("Invalid peer device hash") from error
                if len(digest)!=4 or digest.hex().upper().encode()!=encoded:raise UnsupportedFrame("Noncanonical peer physical short hash")
                self.peer_short_id=encoded
                self.peer_type=peer.get("device_type",0)
                self.trace.os_hint=peer.get('os_version')
            self.state=self.physical.state
            if event['event'] in ('physical_device_update','physical_network_update'):
                self.observations.append({'event':event['event']})
            if self.physical.state!="synced":
                self.close()
            responses=event.get('outbound',[])
            # Native physical server posts private_data to its ordinary
            # LOGICAL listener after the physical response. It is a complete
            # MiConnectFrame containing the fresh quick-connect SYNC_INFO.
            if quick:responses.extend(self.receive(2,quick))
            return responses
        if data_type in {4,5}:
            if self.physical.state!="synced":raise UnsupportedFrame("User payload after physical close or before sync")
            if not payload:raise UnsupportedFrame("Empty logical user payload")
            controls=[control for control in self.logical.values() if control.local_net_id==payload[0]]
            if len(controls)!=1:raise UnsupportedFrame("Unknown local logical payload destination")
            control=controls[0]
            if not control.trusted or not control.service_accepted:raise UnsupportedFrame("User payload before verified service acceptance")
            decrypted=unpack_payload(data_type,payload,cipher=control.cipher,
                expected_destination_id=control.local_net_id).payload
            service=control.request.get("service_name")
            if service==SERVICE_NAME:
                if not decrypted or decrypted[0]!=0:
                    # ConnectionClassic dispatches independent payload modules
                    # on this authenticated service. No handler means no reply;
                    # it does not revoke the networking connection's auth.
                    self.state="networking_module_unhandled"
                    return []
                notification=receive_change_notification(decrypted)
                if notification is not None:
                    if notification.peer_device_info is not None:
                        self.update_device_metadata(control,notification.peer_device_info)
                    self.state="networking_change_received"
                    return []
                request=parse_device_sync(decrypted)
                self.trace.note('sync_requested')
                self.update_device_metadata(control,request.peer_device_info)
                own=self.own_trusted_info() if callable(self.own_trusted_info) else self.own_trusted_info
                responses=[reply_device_sync(request,own)]
                self.trace.pending=advertised_services(own)
                self.state="networking_device_synced"
            elif service in (DFS_LOGICAL_SERVICE,FILE_LOGICAL_SERVICE) and control.local_net_id in self.dfs_channels:
                channel=self.dfs_channels[control.local_net_id]
                channel.control_type=data_type
                awaiting_port=channel.peer_port_request is None
                responses=channel.receive(decrypted)
                if awaiting_port and channel.peer_port_request is not None:
                    self.trace.dfs('endpoint_ready',service)
                self.state="dfs_channel_data"
            else:raise UnsupportedFrame("Unsupported user payload service")
            self.trusted=True
            return [(data_type,pack_payload(data_type,control.peer_net_id,response,cipher=control.cipher)) for response in responses]
        if data_type!=2 or self.physical.state!="synced":
            raise UnsupportedFrame("Unsupported state or transport type")
        frame=decode_message("MiConnectFrame",payload)
        v0=frame.get("v0",{})
        if "physical" in v0 or not v0.get("logical"):raise UnsupportedFrame("Missing logical control")
        headers=[]
        for header in v0['logical']:
            if not header.get('encrypted',False):
                inner=decode_message('LogiConnInnerFrame',header.get('inner_wire',b''))
                if inner.get('frame_type')==1:
                    self.trace.dfs('dfs_probe',inner.get('request',{}).get('service_name'))
                if inner.get('frame_type')==5:
                    from quick_connect import decode_quick_connect,quick_connect_shape
                    wire=encode_message('MiConnectFrame',{'v0':{'logical':[header]}})
                    source=header.get('local_id',0)
                    digest=hashlib.sha256(wire).digest()
                    previous=self.quick_streams.get(source)
                    if previous is not None:
                        if previous['digest']!=digest:raise UnsupportedFrame('Quick-connect metadata changed on the stream')
                        continue
                    allowed=(SERVICE_NAME,DFS_LOGICAL_SERVICE,FILE_LOGICAL_SERVICE)
                    shape=quick_connect_shape(inner,allowed_services=allowed)
                    self.trace.dfs('dfs_probe',shape['service'])
                    self.observations.append({'event':'quick_connect_shape',**shape})
                    try:
                        resolver=(lambda sync:self.key_cache.resolve(sync,self.peer_short_id,self.peer_type)) if self.key_cache else None
                        outer,request_inner,auth_inner,metadata=decode_quick_connect(wire,
                            allowed_services=allowed,cached_resolver=resolver)
                    except QuickConnectError as error:
                        # A refused new logical stream must not destroy another
                        # stream's completed AccountPair or networking channel.
                        self.observations.append({'event':'quick_stream_rejected','reason':str(error),'detail':fault_detail(error)})
                        self.state='quick_stream_rejected'
                        continue
                    self.quick_streams[source]={'digest':digest,'service_name':metadata['service_name'],
                        'reauth_required':metadata.get('reauth_required',False)}
                    if metadata.get('reauth_required'):
                        headers.append({**outer,'_reauth_required':True})
                    if 'cached_selection' in metadata:
                        headers.append({**outer,'_cached_selection':metadata['cached_selection']})
                    for nested in (request_inner,auth_inner):
                        if nested is not None:
                            headers.append({**outer,'inner_wire':encode_message('LogiConnInnerFrame',nested)})
                    continue
            headers.append(header)
        result=[]
        for header in headers:
            stream=header.get("local_id",0)
            if stream not in self.logical:
                if len(self.logical)>=8:raise UnsupportedFrame("Too many logical streams")
                def make_bound_pair(did,device_type):
                    return self.make_account_pair(did,device_type,self.peer_short_id)
                used={control.local_net_id for control in self.logical.values()}
                local_id=next(index for index in range(1,256) if index not in used)
                def accept(request,auth_result,local_id=local_id):
                    self.trace.authenticated(auth_result,self.peer_type,self.device_metadata)
                    if request.get('service_name')==SERVICE_NAME:return b''
                    self.trace.dfs('dfs_requested',request.get('service_name'))
                    if self.dfs_runtime is None or not self.peer_ip:
                        raise UnsupportedFrame('DFS runtime is not ready')
                    channel=self.dfs_runtime.make_channel(auth_result,self.peer_ip,logical_service=request.get('service_name'),local_ip=self.local_ip,device_metadata=self.device_metadata,trace=self.trace)
                    self.dfs_channels[local_id]=channel
                    try:
                        reply=channel.accept_logical(request,auth_result)
                    except InvalidPeerChannel as error:
                        self.observations.append({'event':'quick_stream_rejected','detail':fault_detail(error)})
                        return REJECT_SERVICE
                    if channel.peer_port_request is not None:
                        self.trace.dfs('endpoint_ready',request.get('service_name'))
                    return reply
                # Native CalculateLogiConnIdRole checks the initiator's full
                # connection ID as well as the swapped byte-sized net IDs.
                # GenerateLogiConnId(false, incoming_id) retains that ID on
                # the server; an unrelated random ID makes the client drop auth.
                self.logical[stream]=LogicalControlServer(make_bound_pair,self.peer_did,self.peer_type,
                    local_net_id=local_id,logical_connection_id=header.get('logical_connection_id',0),
                    allowed_services=(SERVICE_NAME,DFS_LOGICAL_SERVICE,FILE_LOGICAL_SERVICE),accept_service=accept,
                    expected_quick_service=self.quick_streams.get(stream,{}).get('service_name'),
                    quick_auth_extension_required=not self.quick_streams.get(stream,{}).get('reauth_required',False),
                    peer_confirm_services=(DFS_LOGICAL_SERVICE,FILE_LOGICAL_SERVICE))
            control=self.logical[stream]
            if header.get('_reauth_required'):
                control._check_header(header)
                control.state='await_request_or_auth'
                result.append(control._emit({'frame_type':5,'sync_info_wire':self.key_cache.fresh_sync()}))
                self.observations.append({'event':'quick_reauth_requested',
                    'service':self.quick_streams[stream]['service_name']})
            elif '_cached_selection' in header:
                result.extend(control.resume_cached(header,header['_cached_selection']))
                self.observations.append({'event':'cached_key_verified','service':self.quick_streams[stream]['service_name']})
            else:
                single=encode_message("MiConnectFrame",{"v0":{"logical":[header]}})
                result.extend(control.receive(data_type,single))
                if self.key_cache and control.auth is not None and control.auth.state=='COMPLETE':
                    self.key_cache.remember(control)
            if control.trusted:
                self.trace.authenticated(control.auth_result,self.peer_type,self.device_metadata)
            if control.state=='closed':
                channel=self.dfs_channels.pop(control.local_net_id,None)
                if channel:self.dfs_runtime.release(channel)
                del self.logical[stream]
                self.quick_streams.pop(stream,None)
                self.state='logical_closed'
                continue
            channel=self.dfs_channels.get(control.local_net_id)
            if channel and control.service_accepted:
                self.trace.dfs('dfs_accepted',control.request.get('service_name'))
                result.extend((4,pack_payload(4,control.peer_net_id,wire,cipher=control.cipher))
                    for wire in channel.drain_outbound())
            self.state=control.state
        self.trusted=any(control.trusted for control in self.logical.values())
        return result


class Peer:
    def __init__(self,session,now,udp=None,address=None):
        self.session=session
        self.udp=udp
        self.address=address
        self.kcp=KcpSession(conv=CONV)
        self.mesh=MeshDecoder()
        self.last_seen=now
        self.next_keepalive=now+KEEPALIVE_SECONDS
        self.received_frames=0

    def heartbeat(self, now):
        if now < self.next_keepalive:
            return False
        self.next_keepalive = now + KEEPALIVE_SECONDS
        keepalive = getattr(self.session, 'keepalive', None)
        responses = keepalive() if keepalive is not None else []
        for data_type, payload in responses:
            self.kcp.send(encode_mesh(int(data_type), payload))
        # Sending a probe never updates last_seen or makes a device online.
        return bool(responses)

    def expired(self, now):
        return now-self.last_seen > PEER_IDLE_SECONDS


def control_sockets(hosts,port):
    sockets=[]
    error=None
    for host in dict.fromkeys(hosts):
        udp=socket.socket(socket.AF_INET,socket.SOCK_DGRAM)
        try:
            udp.bind((host,port))
            if port==0:port=udp.getsockname()[1]
            udp.setblocking(False)
            sockets.append(udp)
        except OSError as caught:
            udp.close()
            error=caught
    if not sockets:
        raise error or ValueError('No usable LAN listener address')
    return sockets


def serve(host,port,session_factory,event_path,*,duration=1800,max_peers=8,runtime_factory=None,listen_hosts=None,network_file=None):
    event_path=Path(event_path)
    event_path.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
    if event_path.is_symlink():raise ValueError("Event log must not be a symlink")
    import os
    fd=os.open(event_path,os.O_WRONLY|os.O_CREAT|os.O_APPEND,0o600)
    os.chmod(event_path,0o600)
    events=os.fdopen(fd,"w",buffering=1)
    diagnostics = dict.fromkeys(('peer_started', 'session_init_rejected', 'protocol_rejected',
                                 'quick_stream_rejected', 'peer_expired', 'transport_closed',
                                 'dfs_data_endpoint_ready', 'dfs_configuration_rejected'), 0)
    faults = FaultWindow()
    traces = TraceWindow()
    def record(kind,**values):
        if "detail" in values:
            faults.add(kind, values.pop("detail"))
        if kind in diagnostics:
            diagnostics[kind] += 1
        row={"time_unix":int(time.time()),"event":kind,**values}
        events.write(json.dumps(row,ensure_ascii=False)+"\n")
        print(json.dumps(row,ensure_ascii=True),flush=True)
    initial_hosts=[address for address in [host,*(listen_hosts or [])] if address]
    initial_sockets=[] if network_file else control_sockets(initial_hosts,port)
    sockets={udp.getsockname()[0]:udp for udp in initial_sockets}
    if initial_sockets:port=initial_sockets[0].getsockname()[1]
    selector=selectors.DefaultSelector()
    for udp in sockets.values():selector.register(udp,selectors.EVENT_READ)
    peers={}
    started=time.monotonic()
    status_path=event_path.with_name('connection-status.json')
    def publish_status():
        temporary=status_path.with_suffix('.tmp')
        transfer_peers={}
        snapshot={'pid':os.getpid(), 'updatedAt':int(time.time()), 'hosts':list(sockets),
            'diagnostics': diagnostics, 'faults': faults.snapshot(), 'storageTrace': list(traces.events),
            **connection_status(peers,time.monotonic(),time.time(),transfer_peers=transfer_peers),
            'transferPeers':transfer_peers}
        fd=os.open(temporary,os.O_WRONLY|os.O_CREAT|os.O_TRUNC|os.O_NOFOLLOW,0o600)
        with os.fdopen(fd,'w') as output:json.dump(snapshot,output,ensure_ascii=False)
        os.replace(temporary,status_path)
    wanted_hosts=initial_hosts
    def refresh_sockets():
        nonlocal port,wanted_hosts
        updated=read_lan_bindings(network_file)
        if updated is not None:
            wanted_hosts=list(updated)
        for address in wanted_hosts:
            if address not in sockets:
                try:
                    udp,=control_sockets([address],port)
                except OSError as error:
                    faults.add("listener_bind", fault_detail(error))
                    continue
                port=udp.getsockname()[1]
                selector.register(udp,selectors.EVENT_READ)
                sockets[address]=udp
        for address in sockets.keys()-set(wanted_hosts):
            udp=sockets.pop(address)
            selector.unregister(udp)
            udp.close()
            for key in list(peers):
                if key[0]==address:
                    peers.pop(key).session.close()
    if network_file:refresh_sockets()
    publish_status()
    next_status=started
    runtime=runtime_factory(record) if runtime_factory else None
    record("listener_started",host=host,port=port,interfaces=len(sockets),native_interop_verified=False)
    try:
        while duration<=0 or time.monotonic()-started<duration:
            now=time.monotonic()
            if now>=next_status:
                if network_file:refresh_sockets()
                publish_status()
                next_status=now+1
            now_ms=int(now*1000)&0xffffffff
            if runtime:runtime.poll(now_ms)
            for key,_ in selector.select(0.02):
                udp=key.fileobj
                try:data,address=udp.recvfrom(65535)
                except BlockingIOError:continue
                peer_key=(udp.getsockname()[0],address)
                if peer_key not in peers:
                    # Original MiplayTransportServer: minimum first packet >=25,
                    # private conv 0x12345678 and first sequence number zero.
                    if len(data)<25 or struct.unpack_from("<I",data)[0]!=CONV or data[4]!=PUSH or struct.unpack_from("<I",data,12)[0]!=0:
                        continue
                    if len(peers)>=max_peers:continue
                    try:
                        session=session_factory()
                        session.trace=StorageTrace(diagnostics['peer_started']+1,traces)
                        session.peer_ip=address[0]
                        session.local_ip=udp.getsockname()[0]
                        session.dfs_runtime=runtime
                        peers[peer_key]=Peer(session,now,udp,address)
                    except Exception as error:
                        record("session_init_rejected",detail=fault_detail(error),category=type(error).__name__)
                        continue
                    record("peer_started",peer=hashlib.sha256(repr(address).encode()).hexdigest()[:12])
                peer=peers[peer_key]
                peer.last_seen=now
                try:
                    peer.kcp.input(data,now_ms)
                    while True:
                        message=peer.kcp.recv()
                        if message is None:break
                        for frame in peer.mesh.feed(message):
                            peer.received_frames+=1
                            responses=peer.session.receive(frame.data_type,frame.payload)
                            for observation in peer.session.observations:
                                record(observation['event'],**{k:v for k,v in observation.items() if k!='event'})
                            peer.session.observations.clear()
                            for data_type,payload in responses:peer.kcp.send(encode_mesh(int(data_type),payload))
                            peer.session.trace.queued()
                            record("protocol_progress",frame_type=frame.data_type,state=peer.session.state,
                                trusted=bool(peer.session.trusted),received_frames=peer.received_frames)
                except (KcpError,ValueError,UnsupportedFrame) as error:
                    reason=str(error)[:160] if isinstance(error,(UnsupportedFrame,HandshakeError,ConnectionCipherError,QuickConnectError)) else type(error).__name__
                    detail=fault_detail(error)
                    if type(error).__name__=="ValueError" and not detail:
                        # 允许清单里没有 ValueError 时补一段有界 traceback，否则只看到
                        # "ValueError" 一个词，无法定位是哪一步拒绝了对端。
                        import traceback as _tb
                        detail={"tb":_tb.format_exc(limit=8)[-900:]}
                    record("protocol_rejected",detail=detail,category=type(error).__name__,reason=reason,received_frames=peer.received_frames)
                    peer.session.close();del peers[peer_key]
            for peer_key,peer in list(peers.items()):
                if peer.expired(now):
                    peer.session.trace.expired(peer.session,now-peer.last_seen)
                    record("peer_expired",received_frames=peer.received_frames)
                    peer.session.close();del peers[peer_key]
                    continue
                try:
                    if peer.heartbeat(now):record('physical_keepalive_sent')
                    for kind, payload in peer.session.deferred_replies():
                        peer.kcp.send(encode_mesh(kind, payload))
                    for data in peer.kcp.update(now_ms):peer.udp.sendto(data,peer.address)
                except (KcpError,OSError,ValueError,ConnectionCipherError) as error:
                    record("transport_closed",detail=fault_detail(error),category=type(error).__name__)
                    peer.session.close();del peers[peer_key]
    finally:
        record("listener_stopped",remaining_peers=len(peers))
        for peer in peers.values():peer.session.close()
        peers.clear()
        publish_status()
        if runtime:runtime.close()
        selector.close()
        for udp in sockets.values():udp.close()
        events.close()


if __name__=="__main__":
    import signal
    def terminate_cleanly(*_):raise SystemExit(0)
    signal.signal(signal.SIGTERM,terminate_cleanly)
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host",default="10.0.7.7")
    parser.add_argument("--listen-hosts",help="Comma-separated local LAN addresses")
    parser.add_argument("--network-file",type=Path,help="Live local LAN bindings from the console")
    parser.add_argument("--port",type=int,default=0)
    parser.add_argument("--duration",type=int,default=1800)
    parser.add_argument("--identity",type=Path,default=runtime_paths.identity_dir())
    parser.add_argument("--events",type=Path,
                        default=runtime_paths.log_file("MH_KCP_EVENTS", "lyra-kcp-events.jsonl"))
    parser.add_argument("--storage-config",type=Path)
    parser.add_argument("--account-storage",action="store_true")
    parser.add_argument("--settings-file",type=Path)
    parser.add_argument("--device-short-id",
                        help="Override the AppData 4-byte device label (8 uppercase hex chars). "
                             "Required when a second Xiaomi account shares the main device-hash, "
                             "otherwise both instances look identical to the phone's mDNS cache.")
    args=parser.parse_args()
    # Device/account fields come only from this NAS's authorized own identity.
    binding=json.loads((args.identity/"account-uid.json").read_text())
    device_hash=(args.identity/"device-hash.bin").read_bytes()
    device_short_id=device_hash[:4].hex().upper()
    if args.device_short_id:
        text=str(args.device_short_id).strip().upper()
        if len(text)!=8 or any(c not in "0123456789ABCDEF" for c in text):
            raise SystemExit("Invalid --device-short-id (8 uppercase hex chars)")
        device_short_id=text
    from storage_brand import STORAGE_NAME, STORAGE_VERSION, storage_name
    own={"device_id":device_short_id.encode("ascii"),"has_account":True,
        "account_id":hashlib.sha256(binding["account_uid"].encode()).digest()[:2].hex().upper().encode("ascii"),
        "device_type":20,"name":STORAGE_NAME,"os_version":STORAGE_VERSION}
    from cryptography import x509
    from cryptography.hazmat.primitives import serialization
    from account_pair_server import AccountPairServer, public_root, verify_chain
    from datetime import datetime, timezone
    try:
        key=serialization.load_pem_private_key((args.identity/"signing-key.pem").read_bytes(),password=None)
        cert=x509.load_pem_x509_certificate((args.identity/"mijia-cert3.pem").read_bytes())
        cert2=x509.load_pem_x509_certificate((args.identity/"mijia-cert2.pem").read_bytes())
        root=public_root()
        verify_chain(cert, [cert2], [root], datetime.now(timezone.utc))
    except (OSError, ValueError, KeyError, TypeError):
        raise SystemExit(78) from None
    def make_pair(did,device_type,short_id):
        return AccountPairServer(key,cert,[cert2],[root],binding["account_uid"],expected_peer_did=did,
            expected_peer_type=device_type,expected_peer_short_id=short_id)
    did=base64.urlsafe_b64encode(device_hash).decode().rstrip("=")
    unique=(args.identity/"uni-did.txt").read_text().strip()
    from dfs_runtime import DfsRuntime
    from managed_storage import storage_account_key
    from account_group_proof import make_account_group
    from networking_sync import service_frame
    def own_trusted(local_ip=None):
        state_version=json.loads((args.identity/'discovery-version.json').read_text())['state_version']
        readiness=args.identity.parent/'runtime-ready.json'
        ready=json.loads(readiness.read_text()) if readiness.exists() else {}
        services=[service_frame('DistributedFile','com.milink.service')] if ready.get('pid')==__import__('os').getpid() and ready.get('dfs_ready') else []
        advertised_host=None; advertised_port=None
        try:
            saved=json.loads(args.settings_file.read_text(encoding='utf-8')) if args.settings_file else {}
            saved=saved.get('settings') if isinstance(saved,dict) else {}
            saved=saved if isinstance(saved,dict) else {}
            if saved.get('advertiseHost'): advertised_host=str(saved['advertiseHost']).strip()
            if type(saved.get('advertiseKcpPort')) is int and 1024 <= saved['advertiseKcpPort'] <= 65535:
                advertised_port=saved['advertiseKcpPort']
        except (OSError, ValueError, TypeError, AttributeError):
            pass
        return local_trusted_info(did,binding['account_uid'],device_name=storage_name(args.settings_file),services=services,ip=advertised_host or local_ip or args.host,uni_did=unique,
            state_version=state_version,medium_types=128,kcp_port=advertised_port or args.port,trusted_group_info=make_account_group(key,cert))
    from cached_keys import VerifiedKeyCache,public_key_group
    key_cache=VerifiedKeyCache(binding['account_uid'],lambda:public_key_group(key))
    def make_session():
        session=NativeSession({**own,'name':storage_name(args.settings_file)},make_pair,lambda:own_trusted(session.local_ip),key_cache=key_cache)
        return session
    serve(args.host,args.port,make_session,args.events,duration=args.duration,
        runtime_factory=lambda record:DfsRuntime(args.host,own['device_id'].decode(),args.identity.parent,record,
            storage_config=args.storage_config,account_key=storage_account_key(binding['account_uid']) if args.account_storage else None),
        listen_hosts=args.listen_hosts.split(',') if args.listen_hosts else None,network_file=args.network_file)
