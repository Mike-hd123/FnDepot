"""Bounded milestones for a single listener. Never record protocol payloads."""
from collections import deque
import re

from connection_status import public_device_id, COMPUTER_TYPES
from dfs_channel import DFS_LOGICAL_SERVICE, FILE_LOGICAL_SERVICE
from native_frames import parse_wire
from networking_sync import service_frame

_SERVICES = {DFS_LOGICAL_SERVICE: 'DistributedFile', FILE_LOGICAL_SERVICE: 'DistributedFileServer'}
_PUBLISHED = {service_frame(name, 'com.milink.service'): name for name in _SERVICES.values()}


def advertised_services(wire):
    # Inspect the very same bytes used in the response, not the possibly older
    # publication snapshot. Unknown services never contribute free-form text.
    try:
        services = {_PUBLISHED.get(f.value, 'other') for f in parse_wire(wire, max_bytes=65531, max_fields=256)
                    if f.number == 14}
        return '-'.join(sorted(services)) or 'none'
    except (TypeError, ValueError):
        return 'unknown'


def version_code(value):
    if not value:
        return 'unreported'
    # Keep only version components. Never include free-form suffixes, IPs or IDs.
    if isinstance(value, str) and re.fullmatch(r'(?:OS|V)[0-9]{1,2}(?:\.[0-9]{1,4}){0,3}(?:\.[A-Z]{7})?', value):
        return value.replace('.', '_')
    return 'redacted'


class TraceWindow:
    def __init__(self):
        self.events = deque(maxlen=64)
        self.sequence = 0

    def add(self, event):
        self.sequence += 1
        self.events.append(dict(event, seq=self.sequence))


def forward_traces(status, last, emit):
    for item in status.get('storageTrace', ()):
        if item['seq'] > last:
            emit('storage_trace', trace=item)
            last = item['seq']
    return last


class StorageTrace:
    def __init__(self, link=0, window=None):
        self.link = link
        self.window = window
        self.device = None
        self.kind = 0
        self.os_hint = None
        self.pending = None
        self.last = {}

    def note(self, stage, **fields):
        if self.window is None or self.kind in COMPUTER_TYPES:
            return
        event = dict(link=self.link, stage=stage, **fields)
        if self.device:
            event['device'] = self.device
        # A refresh, heartbeat or repeated metadata frame is not a new step.
        key = (stage, fields.get('service'))
        if self.last.get(key) != event:
            self.last[key] = event
            self.window.add(event)

    def authenticated(self, result, fallback, metadata):
        identity = getattr(result, 'peer_identity', None)
        did = getattr(identity, 'did', None)
        if not did:
            return
        self.device = public_device_id(did)
        kind = getattr(identity, 'device_type', None) or fallback
        self.kind = kind if type(kind) is int and 0 < kind <= 255 else 0
        self.profile(metadata)

    def profile(self, metadata):
        if not self.device:
            return
        value = metadata.get('osVersion')
        self.note('authenticated', deviceType=self.kind, osVersion=version_code(value or self.os_hint),
                  osSource='sync' if value else 'physical' if self.os_hint else 'none')

    def dfs(self, stage, service):
        if service in _SERVICES:
            self.note(stage, service=_SERVICES[service])

    def queued(self):
        if self.pending is not None:
            self.note('sync_reply_queued', services=self.pending)
            self.pending = None

    def expired(self, session, idle):
        if session.physical.state != 'synced':
            phase = 'closed' if session.physical.state == 'disconnected' else 'await_sync'
        elif any(c.state == 'await_peer_confirm' for c in session.logical.values()):
            phase = 'await_confirm'
        elif session.trusted:
            phase = 'authenticated'
        elif session.logical:
            phase = 'authenticating'
        else:
            phase = 'closed' if self.device else 'await_auth'
        self.note('expired', phase=phase, idleSeconds=int(idle))
