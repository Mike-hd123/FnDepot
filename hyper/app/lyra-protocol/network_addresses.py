"""Address syntax and the console's current local interface bindings.

The console supplies addresses enumerated from actual NAS interfaces. This
helper does not discover hosts or assert that a remote address is reachable.
The socket binding still requires the selected address to belong to the NAS.
"""
import ipaddress
import json
from pathlib import Path


def usable_unicast_ipv4(value):
    try:
        address = ipaddress.IPv4Address(value)
    except (ipaddress.AddressValueError, TypeError):
        return False
    first = int(address) >> 24
    return 0 < first < 224 and not address.is_loopback and not address.is_link_local


def read_lan_bindings(path):
    try:
        path = Path(path)
        if path.is_symlink():
            return None
        rows = json.loads(path.read_text(encoding='utf-8'))
        if not isinstance(rows, list):
            return None
        return {row['ip']: row['index'] for row in rows if isinstance(row['ip'], str)
                and usable_unicast_ipv4(row['ip']) and type(row['index']) is int and row['index'] > 0}
    except (OSError, ValueError, KeyError, TypeError):
        return None
