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
    """定向发现目标；targetedDiscovery 关闭时返回空列表，不发送额外公告。

    旧配置没有 targetedDiscovery 键时默认开启，保持升级前行为。
    """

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
            settings = document.get('settings', {})
            raw_enabled = settings.get('targetedDiscovery')
            enabled = True if raw_enabled is None else raw_enabled is True
            targets = (normalize_targets(settings.get('broadcastTargets', []))
                       if enabled else ())
        except (OSError, ValueError, TypeError, AttributeError):
            # Bad or unavailable configuration disables only extra destinations.
            self.signature = None
            self.targets = ()
            return ()
        self.signature, self.targets = signature, targets
        return targets


class AssistSettings:
    """Read the opt-in assist-broadcast switch and its explicit peer targets.

    新版把「手机定向发现」和「NAS 协助对端」拆成两份列表：手机目标仍是
    broadcastTargets，NAS 对端用 assistTargets。旧配置没有 assistTargets
    时回退到 broadcastTargets，避免升级后原有协助对端全部失效。
    开关关闭（或文件缺失/无效）时返回空列表，既不探测也不中继。
    """

    def __init__(self, path=None):
        self.path = Path(path) if path else None
        self.signature = None
        self.enabled = False
        self.targets = ()

    def read(self):
        if self.path is None:
            return False, ()
        try:
            if self.path.is_symlink():
                raise ValueError('Symlink settings are not accepted')
            state = self.path.stat()
            signature = (state.st_mtime_ns, state.st_size, state.st_ino)
            if signature == self.signature:
                return self.enabled, self.targets
            document = json.loads(self.path.read_text(encoding='utf-8'))
            settings = document.get('settings', {})
            enabled = settings.get('assistBroadcast') is True
            raw_targets = settings.get('assistTargets')
            if raw_targets is None:
                # 兼容 1.4.2 及更早：旧版协助对端与手机目标共用 broadcastTargets。
                raw_targets = settings.get('broadcastTargets', [])
            targets = normalize_targets(raw_targets) if enabled else ()
        except (OSError, ValueError, TypeError, AttributeError):
            # Bad or unavailable configuration disables assist broadcasting.
            self.signature = None
            self.enabled = False
            self.targets = ()
            return False, ()
        self.signature, self.enabled, self.targets = signature, enabled, targets
        return self.enabled, self.targets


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


def target_sources(targets, source_for=None):
    """Return (target, local_source) pairs for explicit discovery targets.

    A NAS with more than one usable interface (for example a LAN address plus
    an EasyTier/VPN tun address) may route a target through a different local
    address than the primary mDNS host.  The advertiser still advertises its
    primary A record; the directed packet is sent from the interface that can
    actually reach the target.
    """
    source_for = source_for or route_source
    result = []
    for target in dict.fromkeys(targets):
        try:
            source = source_for(target)
        except OSError:
            continue
        if source == '0.0.0.0' or source.startswith('127.'):
            continue
        result.append((target, source))
    return result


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
