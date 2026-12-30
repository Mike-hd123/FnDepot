"""Time-limited real NAS Lyra mDNS advertising, with no copied phone identity."""
import argparse
import base64
import hashlib
import ipaddress
import json
from pathlib import Path
import re
import selectors
import socket
import struct
import sys
import time
from lyra_advertising import (networking_app_data,instance_name,host_name,SRV_PORT,SERVICE_TYPE,
    connection_medium_from_link_medium,wifi_capability_flags)
from mdns_wire import lyra_records,answer,questions
from network_addresses import usable_unicast_ipv4
from discovery_targets import TargetSettings, AssistSettings, target_sources, send_directed
import runtime_paths

MDNS_MULTICAST = ('224.0.0.251', 5353)
ASSIST_PORT = 15353
ASSIST_VERSION = 1
ASSIST_KIND = 'fileshare'
NETWORK_INTERFACES = Path('/sys/class/net')
WIFI_LAN_LINK = 0x100
ETHERNET_LINK = 0x2000


def assist_envelope(kind, account_digest, device_digest, host, kcp_port, **extra):
    """Small JSON envelope carried on the dedicated assist UDP port."""
    payload = {
        'v': ASSIST_VERSION,
        'type': kind,
        'kind': ASSIST_KIND,
        'account': account_digest.hex(),
        'device': device_digest.hex(),
        'host': host,
        'kcp_port': int(kcp_port),
    }
    payload.update(extra)
    return json.dumps(payload, separators=(',', ':')).encode('utf-8')


def parse_assist(data, account_digest, device_digest, allowed_hosts, own_host, source=None,
                 strict_hosts=True):
    """Return a validated assist envelope, or None.

    Only same-account, file-sharing envelopes whose advertised host is an
    explicitly configured target are accepted.  The raw account/device values
    are never logged.

    strict_hosts=False 只校验「同账号 + 同类型 + 设备不是自己 + host 是合法单播」，
    不要求 host/source 命中配置列表。调用方用它做「自动学习」：配置里只写一个
    地址时，对端从它的第二个地址（例如虚拟网 192.168.3.1）回包也能被接受。
    """
    try:
        obj = json.loads(data.decode('utf-8'))
    except (UnicodeError, ValueError, AttributeError):
        return None
    if not isinstance(obj, dict) or obj.get('v') != ASSIST_VERSION:
        return None
    if obj.get('kind') != ASSIST_KIND:
        return None
    if obj.get('account') != account_digest.hex():
        return None
    if obj.get('device') == device_digest.hex():
        return None
    host = obj.get('host')
    if not isinstance(host, str):
        return None
    try:
        address = ipaddress.IPv4Address(host)
    except (ipaddress.AddressValueError, ValueError):
        return None
    if not usable_unicast_ipv4(address):
        return None
    # 目标可能是虚拟网地址（例如 192.168.3.1），而公告里的 host 是
    # NAS 的局域网地址（192.168.2.2）。两者任一命中显式目标列表即可；
    # source 是实际发包地址，用来识别走虚拟网的目标。
    if strict_hosts:
        # 同网段代理场景下，对端可以借用本机 LAN 地址发布，此时必须由
        # 显式配置的 peer 源地址证明，不能接受任意同地址公告。
        if host == own_host:
            if not source or source == own_host or source not in allowed_hosts:
                return None
        elif host not in allowed_hosts and source not in allowed_hosts:
            return None
    return obj


def valid_relay_payload(value):
    """The relay only forwards a file-sharing Lyra mDNS answer, never a query."""
    try:
        payload = base64.b64decode(value, validate=True)
    except (ValueError, TypeError):
        return None
    if not (12 <= len(payload) <= 9000):
        return None
    if b'_lyra-mdns' not in payload:
        return None
    # A query has QR=0; a response has QR=1 in the first flags byte's high bit.
    if not (payload[2] & 0x80):
        return None
    return payload


def peer_names(envelope):
    """mDNS names a cached peer announcement can answer for."""
    names = {SERVICE_TYPE.lower()}
    instance = envelope.get('instance')
    hostname = envelope.get('hostname')
    if isinstance(instance, str) and instance:
        names.add(instance.lower())
        names.add((instance + '.' + SERVICE_TYPE).lower())
    if isinstance(hostname, str) and hostname:
        names.add(hostname.lower())
    return names


def join_discovery_interface(receiver, host, interface_index=0):
    # Linux otherwise delivers multicast subscribed elsewhere on this NAS.
    # https://man7.org/linux/man-pages/man2/IP_MULTICAST_ALL.2const.html
    if sys.platform.startswith('linux'):
        receiver.setsockopt(socket.IPPROTO_IP, getattr(socket,'IP_MULTICAST_ALL',49), 0)
    membership = socket.inet_aton(MDNS_MULTICAST[0])+socket.inet_aton(host)
    if interface_index and sys.platform.startswith('linux'):
        membership += struct.pack('=i', interface_index)
    receiver.setsockopt(socket.IPPROTO_IP,socket.IP_ADD_MEMBERSHIP,membership)


def wireless_interfaces():
    try:
        return {path.name: path for path in NETWORK_INTERFACES.iterdir()
                if (path / 'phy80211').exists() or (path / 'wireless').is_dir()}
    except OSError:
        return {}


def interface_link_medium(index, wireless):
    if index:
        try:
            if socket.if_indextoname(index) in wireless:
                return WIFI_LAN_LINK
        except OSError:
            pass
    return ETHERNET_LINK


def current_wifi_flags(wireless):
    enabled = connected = False
    for interface in wireless.values():
        try:
            flags = int((interface / 'flags').read_text().strip(), 0)
            if flags & 1 == 0:  # IFF_UP
                continue
            enabled = True
            connected |= (interface / 'carrier').read_text().strip() == '1'
        except (OSError, ValueError):
            # A disconnected or removed radio can return EINVAL for carrier.
            continue
    return wifi_capability_flags(enabled=enabled, connected=connected)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host",default="10.0.7.7")
    parser.add_argument("--interface-index",type=int,default=0)
    parser.add_argument("--peer",help="Optional directed discovery for network diagnostics")
    parser.add_argument("--settings-file",type=Path,help="Saved explicit extra discovery targets")
    parser.add_argument("--kcp-port",type=int,default=49520)
    parser.add_argument("--assist-port",type=int,default=ASSIST_PORT)
    parser.add_argument("--assist-reach-port",type=int,default=1445)
    parser.add_argument("--duration",type=int,default=1700)
    parser.add_argument("--unicast-only",action="store_true")
    parser.add_argument("--link-medium",type=int,help="Override the detected discovery interface type")
    parser.add_argument("--instance-id",help="Override the mDNS instance/host label (same device on a second account)")
    parser.add_argument("--device-short-id",help="Override the AppData 4-byte device label (8 uppercase hex chars); must match --instance-id")
    parser.add_argument("--identity",type=Path,default=runtime_paths.identity_dir())
    args=parser.parse_args()
    if not usable_unicast_ipv4(args.host) or (args.peer and not usable_unicast_ipv4(args.peer)):
        raise ValueError("Expected usable NAS/phone IPv4 unicast addresses")
    advertise_host=args.host
    advertise_kcp_port=args.kcp_port
    try:
        saved=json.loads(args.settings_file.read_text(encoding='utf-8')) if args.settings_file else {}
        saved=saved.get('settings') if isinstance(saved,dict) else {}
        saved=saved if isinstance(saved,dict) else {}
        configured_host=str(saved.get('advertiseHost') or '').strip()
        configured_port=saved.get('advertiseKcpPort')
        if configured_host:
            if not usable_unicast_ipv4(configured_host):
                raise ValueError('Invalid advertiseHost')
            advertise_host=configured_host
        if configured_port is not None:
            if type(configured_port) is not int or not 1024 <= configured_port <= 65535:
                raise ValueError('Invalid advertiseKcpPort')
            advertise_kcp_port=configured_port
        reach_port=saved.get('assistReachPort')
        if reach_port is not None:
            if type(reach_port) is not int or not 1 <= reach_port <= 65535:
                raise ValueError('Invalid assistReachPort')
            args.assist_reach_port=reach_port
    except (OSError, ValueError, TypeError, AttributeError):
        advertise_host=args.host
        advertise_kcp_port=args.kcp_port
    if args.unicast_only and not args.peer:
        parser.error('--unicast-only requires --peer')
    wireless = wireless_interfaces()
    link_medium = args.link_medium if args.link_medium is not None else interface_link_medium(args.interface_index, wireless)
    connection_medium = connection_medium_from_link_medium(link_medium)
    digest=(args.identity/"device-hash.bin").read_bytes()
    account=json.loads((args.identity/"account-uid.json").read_text())["account_uid"]
    account_digest=hashlib.sha256(account.encode()).digest()
    del account
    instance=instance_name(digest);hostname=host_name(digest)
    device_short_id=None
    if args.instance_id:
        # 同一台设备的第二个小米账号共用 device-hash 时，实例名会与主账号撞车，
        # 对端 mDNS 缓存按实例名去重，副账号的广播就会被顶掉。允许显式指定一个
        # 独立实例名（主机名同步变化），AppData 里的设备/账号标识仍按 identity 生成。
        override=str(args.instance_id).strip().upper()
        if not re.fullmatch(r"[A-Z0-9]{4,16}", override):
            raise SystemExit("Invalid --instance-id (4-16 uppercase alphanumeric)")
        instance=override;hostname=override+".local."
    if args.device_short_id:
        # 手机侧按 AppData 的 device_short_id 关联实例；副账号与主账号共用
        # device-hash 时两者都是主账号的短 ID，会被手机当成同一台设备而忽略。
        # 这里把短 ID 对齐到实例名，保证实例名/短 ID/云端记录三者一致。
        text=str(args.device_short_id).strip().upper()
        if not re.fullmatch(r"[A-F0-9]{8}", text):
            raise SystemExit("Invalid --device-short-id (8 uppercase hex chars)")
        device_short_id=bytes.fromhex(text)
    elif args.instance_id and re.fullmatch(r"[A-F0-9]{8}", str(args.instance_id).strip().upper()):
        # 手机侧按 AppData 的 device_short_id 去重设备。副账号与主账号共用
        # device-hash 时短 ID 相同，手机会认定是同一台设备、只连主账号的实例。
        # 实例名是 8 位 hex 时把短 ID 对齐到它，让两个账号在手机侧可区分。
        device_short_id=bytes.fromhex(str(args.instance_id).strip().upper())
    known={SERVICE_TYPE.lower(),(instance+"."+SERVICE_TYPE).lower(),hostname.lower()}
    sender=socket.socket(socket.AF_INET,socket.SOCK_DGRAM)
    sender.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1)
    sender.setsockopt(socket.SOL_SOCKET,socket.SO_BROADCAST,1)
    sender.bind((args.host,5353))
    outgoing = socket.inet_aton(args.host)
    if args.interface_index and sys.platform.startswith('linux'):
        outgoing = bytes(4) + outgoing + struct.pack('=i', args.interface_index)
    sender.setsockopt(socket.IPPROTO_IP,socket.IP_MULTICAST_IF,outgoing)
    sender.setsockopt(socket.IPPROTO_IP,socket.IP_MULTICAST_TTL,255)
    sender.setsockopt(socket.IPPROTO_IP,socket.IP_TTL,255)
    sender.setblocking(False)
    selector=selectors.DefaultSelector();selector.register(sender,selectors.EVENT_READ)
    extra_senders={}
    def sender_for(source):
        """One UDP:5353 socket per local source address used by directed targets."""
        if source == args.host:
            return sender
        sock=extra_senders.get(source)
        if sock is None:
            sock=socket.socket(socket.AF_INET,socket.SOCK_DGRAM)
            sock.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1)
            sock.setsockopt(socket.SOL_SOCKET,socket.SO_BROADCAST,1)
            sock.bind((source,5353))
            sock.setsockopt(socket.IPPROTO_IP,socket.IP_MULTICAST_IF,socket.inet_aton(source))
            sock.setsockopt(socket.IPPROTO_IP,socket.IP_MULTICAST_TTL,255)
            sock.setsockopt(socket.IPPROTO_IP,socket.IP_TTL,255)
            sock.setblocking(False)
            selector.register(sock,selectors.EVENT_READ)
            extra_senders[source]=sock
        return sock
    receiver=None
    if not args.unicast_only:
        receiver=socket.socket(socket.AF_INET,socket.SOCK_DGRAM)
        receiver.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1)
        receiver.bind(("",5353))
        join_discovery_interface(receiver,args.host,args.interface_index)
        receiver.setblocking(False);selector.register(receiver,selectors.EVENT_READ)
    # Dedicated assist channel.  It is separate from mDNS so a peer NAS can
    # hand us its file-sharing announcement without speaking the local
    # multicast domain, and we can validate and relay it.  Per-account
    # advertisers pass --assist-port 0: only the primary advertiser may own
    # this port, otherwise several accounts would collide on the same host.
    assist_sock=None
    if args.assist_port>0:
        assist_sock=socket.socket(socket.AF_INET,socket.SOCK_DGRAM)
        assist_sock.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1)
        assist_sock.bind(("",args.assist_port))
        assist_sock.setblocking(False)
        selector.register(assist_sock,selectors.EVENT_READ)
    def packet(ttl=120):
        version=json.loads((args.identity/"discovery-version.json").read_text())["state_version"]
        readiness=args.identity.parent/'runtime-ready.json'
        runtime=json.loads(readiness.read_text()) if readiness.exists() and not readiness.is_symlink() else {}
        process=Path('/proc')/str(runtime.get('pid',0))/'cmdline'
        try:
            command = process.read_bytes().split(b'\0')
        except OSError:
            command = []
        listener = Path(__file__).resolve().with_name('native_udp_server.py')
        lyra_enabled = str(listener).encode() in command and str(args.identity).encode() in command
        data=networking_app_data(digest,account_digest,kcp_port=advertise_kcp_port,state_version=version&0xffff,flags=0x10,
            connection_medium=connection_medium,
            capability_flags=current_wifi_flags(wireless)|(0x10 if lyra_enabled else 0),
            device_short_id=device_short_id)
        return answer(lyra_records(instance,hostname,advertise_host,SRV_PORT,data,ttl=ttl,link_medium=link_medium))
    def log(event,**values):print(json.dumps({"time_unix":int(time.time()),"event":event,**values}),flush=True)
    started=time.monotonic();next_send=started;sent=matched=0
    assist_answered=0
    last_multicast = float('-inf')
    def multicast(data):
        nonlocal last_multicast
        now = time.monotonic()
        if now - last_multicast < 1:
            return False
        sender.sendto(data, MDNS_MULTICAST)
        last_multicast = now
        return True

    settings=TargetSettings(args.settings_file)
    assist_settings=AssistSettings(args.settings_file)
    configured_targets=();next_settings=started
    assist_enabled=False;assist_targets=();assist_signature=(False,())
    assist_peers={}
    # 自动学习的对端地址：配置里只写一个地址时，对端从它的另一个地址
    # （局域网 2.2 / 虚拟网 3.1）回包也能被接受，不用把两个都填进去。
    learned_hosts=set()
    relay_cache={}
    reach_cache={}
    def direct_reachable(host):
        """A file server is directly reachable only if its SMB port answers."""
        now=time.monotonic()
        cached=reach_cache.get(host)
        if cached and cached[0]>now:
            return cached[1]
        try:
            with socket.create_connection((host,args.assist_reach_port),timeout=0.8):
                ok=True
        except OSError:
            ok=False
        reach_cache[host]=(now+30,ok)
        return ok
    def directed_pairs():
        pairs=[]
        if args.peer:
            pairs.append((args.peer,args.host))
        for target,source in target_sources(configured_targets):
            pairs.append((target,source))
        return pairs
    def send_directed_multi(data):
        sent=0
        for target,source in directed_pairs():
            try:
                sender_for(source).sendto(data,(target,5353))
                sent+=1
            except OSError as error:
                log("mdns_directed_failed",target=target,source=source,error=str(error))
        return sent
    def send_assist_announcements(data,now):
        if not assist_enabled or assist_sock is None:
            return 0,0
        probes=announces=0
        encoded=None
        # ① 已验证的对端：公告发到它实际回包的地址（可能是自动学到的那个，
        #    比如配置写 2.2、对端从 3.1 回包）。
        for key,peer in list(assist_peers.items()):
            if now-peer.get("last_ack",0)>=60:
                continue
            target=peer.get("source") or key
            if not target or target==args.host:
                continue
            if encoded is None:
                encoded=assist_envelope("announce",account_digest,digest,advertise_host,
                    advertise_kcp_port,mdns=base64.b64encode(data).decode("ascii"),
                    instance=instance,hostname=hostname)
            try:
                assist_sock.sendto(encoded,(target,args.assist_port))
                announces+=1
            except OSError as error:
                log("assist_send_failed",target=target,type="announce",error=str(error))
        # ② 还没验证的配置目标：继续探测，直到它的 ack 回来。
        verified={p.get("source") for p in assist_peers.values()
                  if now-p.get("last_ack",0)<60}
        for target in assist_targets:
            if target==args.host or target in verified:
                continue
            peer=assist_peers.get(target)
            last_probe=peer.get("last_probe",0) if peer else 0
            if now-last_probe<5:
                continue
            try:
                assist_sock.sendto(assist_envelope("probe",account_digest,digest,
                    advertise_host,advertise_kcp_port),(target,args.assist_port))
                probes+=1
            except OSError as error:
                log("assist_send_failed",target=target,type="probe",error=str(error))
                continue
            if peer is None:
                assist_peers[target]={"last_probe":now,"last_ack":0,
                                      "source":None,"device":None}
            else:
                peer["last_probe"]=now
        return probes,announces
    def handle_assist(data,address):
        if not assist_enabled or assist_sock is None:
            return
        allowed=set(assist_targets)|learned_hosts
        obj=parse_assist(data,account_digest,digest,allowed,args.host,
                         source=address[0])
        if obj is None:
            # 同账号的合法信封但来源地址没配 → 学下来（配一个地址就够）。
            # 账号摘要已经证明是同一个小米账号；这里只是补上它的第二个地址。
            relaxed=parse_assist(data,account_digest,digest,(),args.host,
                                 source=address[0],strict_hosts=False)
            if relaxed is None:
                log("assist_rejected",source=address[0],bytes=len(data))
                return
            learned_hosts.add(address[0])
            obj=relaxed
            log("assist_peer_learned",source=address[0],host=relaxed.get("host"))
        host=obj["host"];source=address[0]
        if not direct_reachable(host) and not direct_reachable(source):
            log("assist_peer_unreachable",host=host,source=source)
            return
        peer_key=source if (source in assist_targets or source in learned_hosts) else host
        kind=obj.get("type")
        if kind=="probe":
            try:
                assist_sock.sendto(assist_envelope("ack",account_digest,digest,
                    advertise_host,advertise_kcp_port),address)
                log("assist_probe_answered",host=host,source=source)
            except OSError as error:
                log("assist_send_failed",target=source,type="ack",error=str(error))
            return
        if kind=="ack":
            peer=assist_peers.setdefault(peer_key,{"last_probe":0,"last_ack":0,
                                                   "source":None,"device":None,
                                                   "host":host})
            peer["last_ack"]=time.monotonic()
            peer["source"]=source
            peer["device"]=obj.get("device")
            peer["host"]=host
            log("assist_peer_verified",host=host,source=source)
            return
        if kind=="announce":
            payload=valid_relay_payload(obj.get("mdns"))
            if payload is None:
                log("assist_announce_rejected",host=host,source=source)
                return
            relay_cache[host]={"payload":payload,"expires":time.monotonic()+180,
                               "names":peer_names(obj),"target":peer_key}
            multicast_sent=0
            if not args.unicast_only:
                try:
                    sender.sendto(payload,MDNS_MULTICAST)
                    multicast_sent=1
                except OSError as error:
                    log("assist_relay_failed",host=host,target="multicast",error=str(error))
            directed=0
            for target,source_ip in target_sources(assist_targets):
                if target==host:
                    continue
                try:
                    sender_for(source_ip).sendto(payload,(target,5353))
                    directed+=1
                except OSError as error:
                    log("assist_relay_failed",host=host,target=target,error=str(error))
            log("assist_relayed",host=host,source=source,multicast=multicast_sent,
                directed=directed,bytes=len(payload))
            return
        log("assist_unknown",host=host,source=source)
    log("mdns_started",host=args.host,peer=args.peer,srv_port=SRV_PORT,kcp_port=args.kcp_port,
        advertise_host=advertise_host,advertise_kcp_port=advertise_kcp_port,unicast_only=args.unicast_only,
        link_medium=link_medium,interface_index=args.interface_index,assist_port=args.assist_port)
    try:
        while args.duration<=0 or time.monotonic()-started<args.duration:
            now=time.monotonic()
            if now>=next_settings:
                updated=settings.read()
                if updated!=configured_targets:
                    configured_targets=updated
                    next_send=now
                    log("mdns_targets_updated",targets=len(configured_targets))
                assist_enabled,assist_targets=assist_settings.read()
                if assist_sock is None:
                    assist_enabled,assist_targets=False,()
                if (assist_enabled,assist_targets)!=assist_signature:
                    assist_signature=(assist_enabled,assist_targets)
                    assist_peers={host:peer for host,peer in assist_peers.items()
                                  if assist_enabled and host in assist_targets}
                    relay_cache={host:record for host,record in relay_cache.items()
                                 if assist_enabled and record.get("target") in assist_targets}
                    log("mdns_assist_updated",enabled=assist_enabled,targets=len(assist_targets))
                next_settings=now+2
            if now>=next_send:
                data=packet()
                directed_sent=send_directed_multi(data)
                assist_probes,assist_announces=send_assist_announcements(data,now)
                sent+=1
                if not args.unicast_only:multicast(data)
                # 公告很密（前 3 次 1 秒一条、之后 15 秒一条），只在前几次和每 20 次记一行
                if sent<=3 or sent%20==0:
                    log("mdns_announced",packet_bytes=len(data),sent=sent,directed_sent=directed_sent,
                        assist_probes=assist_probes,assist_announces=assist_announces)
                next_send=now+(1 if sent<3 else 15)
            for key,_ in selector.select(min(1,max(0,min(next_send,next_settings)-time.monotonic()))):
                try:query,address=key.fileobj.recvfrom(9000)
                except BlockingIOError:continue
                if assist_sock is not None and key.fileobj is assist_sock:
                    handle_assist(query,address)
                    continue
                if args.unicast_only and address[0]!=args.peer:continue
                try:_,items=questions(query)
                except (ValueError,UnicodeError):continue
                matching = [item for item in items if item.name.lower() in known and item.kind in {1,12,16,33,255}]
                peer_payloads=[]
                if assist_enabled:
                    now_query=time.monotonic()
                    for host,record in list(relay_cache.items()):
                        if record["expires"]<=now_query:
                            del relay_cache[host]
                            continue
                        if any(item.name.lower() in record["names"] and item.kind in {1,12,16,33,255}
                               for item in items):
                            peer_payloads.append(record["payload"])
                if not matching and not peer_payloads:
                    continue
                response_sock=key.fileobj if key.fileobj is not receiver else sender
                # A reflector can relay a multicast reply to the querying link.
                if key.fileobj is receiver and address[1] == MDNS_MULTICAST[1] and any(
                        not item.wants_unicast for item in matching):
                    multicast(packet())
                elif matching:
                    response_sock.sendto(packet(), address)
                matched += 1 if matching else 0
                # 手机在发现/重连时会每秒问多次，逐条记会把 lyra-mdns.log 刷到几 MB。
                # 只记第 1 次和每 50 次，其余靠退出时的 matched_queries 汇总。
                if matching and (matched==1 or matched%50==0):
                    log("mdns_query_answered", matched=matched)
                if peer_payloads:
                    for payload in peer_payloads:
                        try:response_sock.sendto(payload, address)
                        except OSError:pass
                    assist_answered+=1
                    if assist_answered==1 or assist_answered%50==0:
                        log("assist_query_answered",count=assist_answered)
    finally:
        try:
            send_directed_multi(packet(0))
            if not args.unicast_only:sender.sendto(packet(0),MDNS_MULTICAST)
        except OSError:pass
        if assist_enabled and assist_sock is not None:
            try:
                final=packet(0)
                encoded=assist_envelope("announce",account_digest,digest,advertise_host,
                    advertise_kcp_port,mdns=base64.b64encode(final).decode("ascii"),
                    instance=instance,hostname=hostname)
                now=time.monotonic()
                for target in assist_targets:
                    peer=assist_peers.get(target)
                    if peer and now-peer.get("last_ack",0)<60:
                        assist_sock.sendto(encoded,(target,args.assist_port))
            except OSError:pass
        selector.close();sender.close()
        for sock in extra_senders.values():sock.close()
        if receiver:receiver.close()
        if assist_sock is not None:
            assist_sock.close()
        log("mdns_stopped",sent=sent,matched_queries=matched)


if __name__=="__main__":
    import signal
    def terminate_cleanly(*_):raise SystemExit(0)
    signal.signal(signal.SIGTERM,terminate_cleanly)
    main()
