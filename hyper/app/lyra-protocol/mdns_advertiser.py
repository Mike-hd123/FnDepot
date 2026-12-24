"""Time-limited real NAS Lyra mDNS advertising, with no copied phone identity."""
import argparse
import hashlib
import json
from pathlib import Path
import selectors
import socket
import struct
import sys
import time
from lyra_advertising import (networking_app_data,instance_name,host_name,SRV_PORT,SERVICE_TYPE,
    connection_medium_from_link_medium,wifi_capability_flags)
from mdns_wire import lyra_records,answer,questions
from network_addresses import usable_unicast_ipv4
from discovery_targets import TargetSettings, targets_for_host, send_directed

MDNS_MULTICAST = ('224.0.0.251', 5353)
NETWORK_INTERFACES = Path('/sys/class/net')
WIFI_LAN_LINK = 0x100
ETHERNET_LINK = 0x2000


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
    parser.add_argument("--duration",type=int,default=1700)
    parser.add_argument("--unicast-only",action="store_true")
    parser.add_argument("--link-medium",type=int,help="Override the detected discovery interface type")
    parser.add_argument("--identity",type=Path,default=Path("/opt/guicang-native-bridge/identity"))
    args=parser.parse_args()
    if not usable_unicast_ipv4(args.host) or (args.peer and not usable_unicast_ipv4(args.peer)):
        raise ValueError("Expected usable NAS/phone IPv4 unicast addresses")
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
    receiver=None
    if not args.unicast_only:
        receiver=socket.socket(socket.AF_INET,socket.SOCK_DGRAM)
        receiver.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1)
        receiver.bind(("",5353))
        join_discovery_interface(receiver,args.host,args.interface_index)
        receiver.setblocking(False);selector.register(receiver,selectors.EVENT_READ)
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
        data=networking_app_data(digest,account_digest,kcp_port=args.kcp_port,state_version=version&0xffff,flags=0x10,
            connection_medium=connection_medium,
            capability_flags=current_wifi_flags(wireless)|(0x10 if lyra_enabled else 0))
        return answer(lyra_records(instance,hostname,args.host,SRV_PORT,data,ttl=ttl,link_medium=link_medium))
    def log(event,**values):print(json.dumps({"time_unix":int(time.time()),"event":event,**values}),flush=True)
    started=time.monotonic();next_send=started;sent=matched=0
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
    configured_targets=();next_settings=started
    def destinations():
        values=([args.peer] if args.peer else [])+targets_for_host(args.host,configured_targets)
        return list(dict.fromkeys(values))
    log("mdns_started",host=args.host,peer=args.peer,srv_port=SRV_PORT,kcp_port=args.kcp_port,unicast_only=args.unicast_only,
        link_medium=link_medium,interface_index=args.interface_index)
    try:
        while args.duration<=0 or time.monotonic()-started<args.duration:
            now=time.monotonic()
            if now>=next_settings:
                updated=settings.read()
                if updated!=configured_targets:
                    configured_targets=updated
                    next_send=now
                    log("mdns_targets_updated",targets=len(configured_targets))
                next_settings=now+2
            if now>=next_send:
                data=packet()
                directed_sent=send_directed(sender,data,destinations(),log)
                sent+=1
                if not args.unicast_only:multicast(data)
                # 公告很密（前 3 次 1 秒一条、之后 15 秒一条），只在前几次和每 20 次记一行
                if sent<=3 or sent%20==0:
                    log("mdns_announced",packet_bytes=len(data),sent=sent,directed_sent=directed_sent)
                next_send=now+(1 if sent<3 else 15)
            for key,_ in selector.select(min(1,max(0,min(next_send,next_settings)-time.monotonic()))):
                try:query,address=key.fileobj.recvfrom(9000)
                except BlockingIOError:continue
                if args.unicast_only and address[0]!=args.peer:continue
                try:_,items=questions(query)
                except (ValueError,UnicodeError):continue
                matching = [item for item in items if item.name.lower() in known and item.kind in {1,12,16,33,255}]
                if not matching:
                    continue
                # A reflector can relay a multicast reply to the querying link.
                if key.fileobj is receiver and address[1] == MDNS_MULTICAST[1] and any(
                        not item.wants_unicast for item in matching):
                    if not multicast(packet()):
                        continue
                else:
                    sender.sendto(packet(), address)
                matched += 1
                # 手机在发现/重连时会每秒问多次，逐条记会把 lyra-mdns.log 刷到几 MB。
                # 只记第 1 次和每 50 次，其余靠退出时的 matched_queries 汇总。
                if matched==1 or matched%50==0:
                    log("mdns_query_answered", matched=matched)
    finally:
        try:
            send_directed(sender,packet(0),destinations(),log)
            if not args.unicast_only:sender.sendto(packet(0),MDNS_MULTICAST)
        except OSError:pass
        selector.close();sender.close()
        if receiver:receiver.close()
        log("mdns_stopped",sent=sent,matched_queries=matched)


if __name__=="__main__":
    import signal
    def terminate_cleanly(*_):raise SystemExit(0)
    signal.signal(signal.SIGTERM,terminate_cleanly)
    main()
