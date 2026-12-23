"""Recovered DistributedFile Channel control and user-data envelopes.

This codec neither binds a socket nor grants trust. Callers supply a port only
after creating the real endpoint, and route output through an authenticated
logical connection. Keys and opaque payloads are excluded from object reprs.
See DFS_CHANNEL_PROTOCOL.md for original APK/.so addresses and open boundaries.
"""
from dataclasses import dataclass
import json
import struct

from channel_wire import decode_channel, encode_channel
from native_frames import parse_wire, varint


DFS_PACKAGE = 'com.milink.service'
DFS_SERVICE = 'DistributedFile'
DFS_LOGICAL_SERVICE = DFS_PACKAGE + ':' + DFS_SERVICE
FILE_LOGICAL_SERVICE = DFS_PACKAGE + ':DistributedFileServer'


SCHEMAS = {
    'RequestOfPeerPort': {
        1: ('client_channel_id', 'int32'),
        2: ('unknown_2', 'int32'),
        3: ('connection_id', 'int32'),
        4: ('trans_key', 'bytes'),
        5: ('user_security_key', 'bytes'),
    },
    'ResponseOfPeerPort': {
        1: ('client_channel_id', 'int32'),
        2: ('server_channel_id', 'int32'),
        3: ('port', 'int32'),
        4: ('unknown_4', 'int32'),
        5: ('unknown_5', 'int32'),
        6: ('status', 'int32'),
        7: ('user_security_key', 'bytes'),
    },
    'UserInfo': {
        1: ('unknown_1', 'uint32'),
        2: ('app_id', 'string'),
        3: ('signature', 'string'),
        4: ('user_data', 'string'),
        5: ('system_data', 'bytes'),
        6: ('unknown_6', 'uint32'),
        7: ('options_data', 'bytes'),
        8: ('unknown_8', 'uint64'),
        9: ('unknown_9', 'uint64'),
        10: ('quick_peer_port_wire', 'bytes'),
        11: ('quick_proxy_wire', 'bytes'),
    },
}


def merged_service_name(package_name, name):
    """The original SDK concatenates packageName + ':' + name, with no hash."""
    if not isinstance(package_name, str) or not isinstance(name, str):
        raise ValueError('Service package/name must be strings')
    if not name or any(c in package_name + name for c in ('\0', ':')):
        raise ValueError('Invalid service package/name')
    return package_name + ':' + name


def encode_proto(name, values):
    schema = SCHEMAS.get(name)
    if schema is None or not isinstance(values, dict):
        raise ValueError('Unknown Channel protobuf message')
    lookup = {spec[0]: (number, spec[1]) for number, spec in schema.items()}
    if set(values) - set(lookup):
        raise ValueError('Unknown Channel protobuf field')
    output = []
    for key in sorted(values, key=lambda item: lookup[item][0]):
        number, kind = lookup[key]
        value = values[key]
        if kind in ('int32', 'uint32', 'uint64'):
            minimum = -(1 << 31) if kind == 'int32' else 0
            maximum = (1 << (64 if kind == 'uint64' else 31 if kind == 'int32' else 32)) - 1
            if type(value) is not int or not minimum <= value <= maximum:
                raise ValueError('Invalid Channel integer field')
            if value:
                output.append(varint(number << 3) + varint(value & 0xffffffffffffffff))
        else:
            if kind == 'string':
                if not isinstance(value, str):
                    raise ValueError('Expected UTF-8 Channel string')
                value = value.encode('utf-8')
            if not isinstance(value, bytes):
                raise ValueError('Expected Channel bytes')
            if value:
                output.append(varint(number << 3 | 2) + varint(len(value)) + value)
    wire = b''.join(output)
    if len(wire) > 65519:
        raise ValueError('Oversized Channel control message')
    return wire


def decode_proto(name, wire):
    schema = SCHEMAS.get(name)
    if schema is None:
        raise ValueError('Unknown Channel protobuf message')
    values = {}
    for field in parse_wire(wire, max_bytes=65519, max_fields=32):
        if field.number not in schema:
            raise ValueError('Unknown Channel protobuf field')
        key, kind = schema[field.number]
        if key in values:
            raise ValueError('Duplicate Channel protobuf field')
        scalar = kind in ('int32', 'uint32', 'uint64')
        if field.wire_type != (0 if scalar else 2):
            raise ValueError('Wrong Channel protobuf wire type')
        value = field.value
        if kind == 'int32':
            # Original generated int32 serializers sign-extend negative values.
            if value > 0xffffffff and value < 0xffffffff80000000:
                raise ValueError('Invalid int32 sign extension')
            value &= 0xffffffff
            if value & 0x80000000:
                value -= 1 << 32
        elif kind == 'uint32' and value > 0xffffffff:
            raise ValueError('Invalid uint32')
        elif kind == 'string':
            value = value.decode('utf-8')
        values[key] = value
    return values


@dataclass(frozen=True, repr=False)
class PeerPortRequest:
    client_channel_id: int
    unknown_2: int
    connection_id: int
    trans_key: bytes
    user_security_key: bytes


def decode_peer_port_request(protobuf):
    """Decode raw Pb, either from protocol2 or UserInfo.quick_peer_port_wire."""
    values = decode_proto('RequestOfPeerPort', protobuf)
    return PeerPortRequest(values.get('client_channel_id', 0),
        values.get('unknown_2', 0), values.get('connection_id', 0),
        values.get('trans_key', b''), values.get('user_security_key', b''))


def quick_peer_port_request(logical_private_data):
    """Read the initial quick-connection command; never interpret it as RPC."""
    user_info = decode_proto('UserInfo', logical_private_data)
    protobuf = user_info.get('quick_peer_port_wire')
    return None if not protobuf else decode_peer_port_request(protobuf)


class InvalidPeerChannel(ValueError):
    """Invalid routing identifier on one peer's DFS channel."""


def _validate_peer_channel(request):
    if not isinstance(request, PeerPortRequest) or not 1 <= request.client_channel_id <= 0x7fffffff:
        raise InvalidPeerChannel('Invalid peer channel id')


def encode_peer_port_response(request, *, server_channel_id, port,
                              user_security_key=b''):
    """Original successful response3; port is the actual already-ready endpoint.

    Native NotifyServerPortReady writes f5=1, f6=0 and leaves f4 at default0.
    The header message ID is0; it does not echo any request header message ID.
    This encoder makes no claim that the peer has connected to that endpoint.
    """
    _validate_peer_channel(request)
    if type(server_channel_id) is not int or not 1 <= server_channel_id <= 0x7fffffff:
        raise ValueError('Invalid own channel id')
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError('Expected an actual ready socket port')
    protobuf = encode_proto('ResponseOfPeerPort', {
        'client_channel_id': request.client_channel_id,
        'server_channel_id': server_channel_id, 'port': port,
        'unknown_5': 1, 'user_security_key': user_security_key,
    })
    return encode_channel(3, protobuf)


@dataclass(frozen=True, repr=False)
class ExternalData:
    destination_channel_id: int
    message_id: int
    packet_wire: bytes


def encode_external_data(destination_channel_id, packet_wire, *, message_id=0):
    """Protocol1 body = destination ChannelId BE32 || opaque SDK Packet bytes.

    The four-byte prefix is not a JSON-RPC id or the header's uint16 message ID.
    Packet's inner serialization is a separate layer; callers supply its bytes.
    """
    if type(destination_channel_id) is not int or not 1 <= destination_channel_id <= 0x7fffffff:
        raise ValueError('Invalid destination channel id')
    if not isinstance(packet_wire, bytes) or not packet_wire:
        raise ValueError('Expected nonempty SDK Packet bytes')
    return encode_channel(1, struct.pack('>I', destination_channel_id) + packet_wire,
                          message_id=message_id)


def decode_external_data(wire, *, expected_destination_channel_id):
    frame = decode_channel(wire)
    if frame.protocol_type != 1 or len(frame.payload) <= 4:
        raise ValueError('Not an original external_data packet')
    destination = struct.unpack_from('>I', frame.payload)[0]
    if type(expected_destination_channel_id) is not int or destination != expected_destination_channel_id:
        raise ValueError('Wrong external_data destination channel')
    return ExternalData(destination, frame.message_id, frame.payload[4:])


def rpc_user_info(*, service_version='', raw_user_data=None, app_id='', signature=''):
    """UserInfo.userData contains the Java RPC transport's metadata JSON."""
    if not isinstance(service_version, str):
        raise ValueError('Service version must be a string')
    metadata = {'serviceVersion': service_version}
    if raw_user_data is not None:
        if not isinstance(raw_user_data, str):
            raise ValueError('Raw user data must be a string')
        metadata['userData'] = raw_user_data
    return encode_proto('UserInfo', {'app_id': app_id, 'signature': signature,
        'user_data': json.dumps(metadata, ensure_ascii=False, separators=(',', ':'))})


class DfsChannelServer:
    """Thin logical-accept and Channel-control adapter, with explicit endpoints.

    ready_port(PeerPortRequest)->port must create/check the actual local app
    endpoint. It receives the peer's transfer key for that separate endpoint.
    packet_handler(packet_wire, header_message_id)->[(message_id, packet_wire)]
    handles the independent SDK Packet layer; this adapter does not invent it.
    Pass accept_logical as LogicalControlServer.accept_service and drain queued
    Channel output after sending the successful encrypted logical response.
    """
    def __init__(self, server_channel_id, ready_port, *, packet_handler=None,
                 service_version='', raw_user_data=None, app_id='', signature='',
                 logical_service=DFS_LOGICAL_SERVICE):
        if type(server_channel_id) is not int or not 1 <= server_channel_id <= 0x7fffffff:
            raise ValueError('Invalid own channel id')
        if not callable(ready_port):
            raise ValueError('Expected actual endpoint callback')
        if packet_handler is not None and not callable(packet_handler):
            raise ValueError('Expected SDK Packet callback')
        if logical_service not in (DFS_LOGICAL_SERVICE, FILE_LOGICAL_SERVICE):
            raise ValueError('Expected an original DistributedFile logical service')
        self.server_channel_id = server_channel_id
        self.logical_service = logical_service
        self.ready_port = ready_port
        self.packet_handler = packet_handler
        self.control_type = 4
        self.poll_replies = None
        self.on_close = None
        self.response_private_data = rpc_user_info(service_version=service_version,
            raw_user_data=raw_user_data, app_id=app_id, signature=signature)
        self.peer_user_info = None
        self.peer_port_request = None
        self._outbound = []
        self.logical_accepted = False

    def _port_request(self, request):
        if self.peer_port_request is not None:
            # Native server ignores the duplicate command already received in
            # quick metadata before comparing its ordinary routing fields:
            # quick uses unknown_2/connection_id=0/0, normal command uses1/id.
            # Keep the accepted channel and both key bindings fixed here.
            previous = self.peer_port_request
            if (request.client_channel_id == previous.client_channel_id and
                    request.trans_key == previous.trans_key and
                    request.user_security_key == previous.user_security_key):
                return []
            raise ValueError('Peer changed the Channel port request')
        _validate_peer_channel(request)  # Do not allocate an unusable socket.
        port = self.ready_port(request)
        response = encode_peer_port_response(request,
            server_channel_id=self.server_channel_id, port=port)
        self.peer_port_request = request
        return [response]

    def accept_logical(self, request, auth_result):
        if self.logical_accepted:
            raise ValueError('Logical Channel already accepted')
        if auth_result is None or request.get('service_name') != self.logical_service:
            raise ValueError('Expected authenticated configured DistributedFile service')
        private_data = request.get('private_data', b'')
        self.peer_user_info = decode_proto('UserInfo', private_data)
        quick = self.peer_user_info.get('quick_peer_port_wire')
        if quick:
            self._outbound.extend(self._port_request(decode_peer_port_request(quick)))
        elif self.peer_user_info.get('quick_proxy_wire'):
            raise ValueError('Proxy-only Channel route is not implemented')
        self.logical_accepted = True
        return self.response_private_data

    def drain_outbound(self):
        outbound, self._outbound = self._outbound, []
        return outbound

    def receive(self, wire):
        if not self.logical_accepted:
            raise ValueError('Channel message before authenticated logical accept')
        frame = decode_channel(wire)
        if frame.protocol_type == 2:
            return self._port_request(decode_peer_port_request(frame.payload))
        if frame.protocol_type != 1 or self.peer_port_request is None:
            raise ValueError('Channel state/protocol is not implemented')
        if self.packet_handler is None:
            raise ValueError('SDK Packet handler is not configured')
        packet = decode_external_data(wire,
            expected_destination_channel_id=self.server_channel_id)
        responses = self.packet_handler(packet.packet_wire, packet.message_id)
        if not isinstance(responses, list):
            raise ValueError('SDK Packet handler must return a response list')
        return [encode_external_data(self.peer_port_request.client_channel_id,
            body, message_id=message_id) for message_id, body in responses]
