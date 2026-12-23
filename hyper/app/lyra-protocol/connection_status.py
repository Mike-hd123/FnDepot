"""Public connection status derived from live, authenticated protocol sessions."""
import hashlib


# MiLink PC, iMac/MacBook/Studio/Mini/Pro and OTHER_PC. Unknown peers
# stay compatible with phones that do not advertise a device type.
COMPUTER_TYPES = frozenset({4, 13, 14, 15, 16, 17, 21})


def public_device_id(identity):
    return hashlib.sha256(identity.encode()).hexdigest()[:12]


def connection_status(peers, now, wall_time, *, transfer_peers=None):
    devices = []
    computers = set()
    peer_types = set()
    authenticating = False
    for address, peer in peers.items():
        age = max(0, now - peer.last_seen)
        if age >= 90 or peer.session.physical.state != 'synced':
            continue
        if peer.session.trusted:
            identities=[getattr(getattr(control,'auth_result',None),'peer_identity',None)
                        for control in getattr(peer.session,'logical',{}).values() if control.trusted]
            identity=next((item for item in identities if item is not None),None)
            stable_identity=getattr(identity,'did',None) or repr(address)
            kind = getattr(identity, 'device_type', None) or getattr(peer.session, 'peer_type', None)
            if type(kind) is int:
                peer_types.add(kind)
            if kind in COMPUTER_TYPES:
                if getattr(identity, 'did', None):
                    computers.add(public_device_id(stable_identity))
                continue
            # Only the private listener snapshot needs the peer addresses.
            ip = getattr(peer.session, 'peer_ip', None)
            if transfer_peers is not None and ip and getattr(identity, 'did', None):
                transfer_peers.setdefault(public_device_id(stable_identity), []).append(ip)
            devices.append({
                'id': public_device_id(stable_identity),
                'name': '我的手机',
                'authenticated': True,
                'lastSeen': int(wall_time - age),
                **{key:value for key,value in getattr(peer.session,'device_metadata',{}).items()
                   if key in {'model','marketName','osVersion'}},
            })
        elif getattr(peer.session, 'peer_type', None) not in COMPUTER_TYPES:
            # A PC can spend several status polls in the handshake. Its hint
            # only suppresses the spinner; it cannot retire a saved device.
            authenticating = True
    return {'state': 'connected' if devices else 'authenticating' if authenticating else 'waiting',
            'authenticated': bool(devices), 'devices': devices,
            # Type codes stay in the listener snapshot, not in UI or logs.
            **({'peerTypes': sorted(peer_types)} if peer_types else {}),
            **({'computerIds': sorted(computers)} if computers else {})}
