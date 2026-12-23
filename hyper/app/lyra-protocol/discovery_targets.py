"""Explicit extra discovery destinations, without network-range expansion."""
import ipaddress
import json
from pathlib import Path
import socket

from network_addresses import usable_unicast_ipv4

MAX_TARGETS = 32


def normalize_targets(values):
    if values is None:
        return ()
    if not isinstance(values, list) or len(values) > MAX_TARGETS:
        raise ValueError('Expected at most 32 explicit IPv4 targets')
    result = []
    for value in values:
        if not isinstance(value, str):
            raise ValueError('Expected IPv4 address strings')
        address = ipaddress.IPv4Address(value.strip())
        if not usable_unicast_ipv4(address):
            raise ValueError('Invalid discovery destination')
        target = str(address)
        if target not in result:
            result.append(target)
    return tuple(result)


class TargetSettings:
    def __init__(self, path=None):
        self.path = Path(path) if path else None
        self.signature = None
        self.targets = ()

    def read(self):
        if self.path is None:
            return ()
        try:
            if self.path.is_symlink():
                raise ValueError('Symlink settings are not accepted')
            state = self.path.stat()
            signature = (state.st_mtime_ns, state.st_size, state.st_ino)
            if signature == self.signature:
                return self.targets
            document = json.loads(self.path.read_text(encoding='utf-8'))
            targets = normalize_targets(document.get('settings', {}).get('broadcastTargets', []))
        except (OSError, ValueError, TypeError, AttributeError):
            # Bad or unavailable configuration disables only extra destinations.
            self.signature = None
            self.targets = ()
            return ()
        self.signature, self.targets = signature, targets
        return targets


def route_source(target):
    """Ask the kernel for the source address; connect sends no UDP datagram."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        probe.connect((target, 5353))
        return probe.getsockname()[0]


def targets_for_host(host, targets, source_for=None):
    source_for = source_for or route_source
    selected = []
    for target in targets:
        try:
            if source_for(target) == host:
                selected.append(target)
        except OSError:
            # A missing route must not stop local or other target discovery.
            continue
    return selected


def send_directed(sender, data, targets, log=None, *, port=5353):
    """Isolate failures; production always uses the existing discovery port."""
    sent = 0
    for target in dict.fromkeys(targets):
        try:
            sender.sendto(data, (target, port))
            sent += 1
        except OSError as error:
            if log:
                log('mdns_directed_failed', target=target, error=str(error))
    return sent
