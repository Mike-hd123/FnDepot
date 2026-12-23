"""Original MiConnectProto V0 envelopes and bounded physical control state.

Recovered from ARM64 libmicontinuity.so SHA-256
4ea7ac61a11adc2eff161488737baca9700e9c2100eb1c295f113a50a7056663.
This is the layer above TransPackMesh. It performs no transport/crypto itself.
Fields named unknown_N have known wire numbers/types, unknown semantics.
Opaque *_wire values are existing protobuf submessages whose internals are
not inferred here. DeviceInfo accepts well-formed additions to device metadata.
Other messages reject unknown tags. Conflicting oneofs, unsupported versions,
and unsupported encryption are also rejected.
"""
from dataclasses import dataclass
from enum import IntEnum
import time
from native_frames import parse_wire, varint


class UnsupportedFrame(ValueError):
    pass


class TransDataType(IntEnum):
    NONE=0
    PHYSICAL=1
    LOGICAL=2
    AUTH=3
    PAYLOAD=4
    PAYLOAD_V2=5
    TUNNEL=6


@dataclass(frozen=True)
class Spec:
    name:str
    kind:str
    child:str|None=None
    repeated:bool=False
    oneof:str|None=None


def S(name,kind,child=None,repeated=False,oneof=None):
    return Spec(name,kind,child,repeated,oneof)


SCHEMAS={
 'MiConnectFrame':{1:S('version','int32'),2:S('v0','message','V0Frame')},
 'V0Frame':{1:S('logical','message','LogiConnFrame',True),2:S('physical','message','PhysConnFrame')},
 'PhysConnFrame':{
    1:S('connection_id','uint32'),2:S('frame_type','int32'),
    3:S('sync_request','message','SyncRequest',oneof='frame'),
    4:S('sync_response','message','SyncResponse',oneof='frame'),
    5:S('update_device_wire','bytes',oneof='frame'),
    6:S('keep_alive_request','message','KeepAlive',oneof='frame'),
    7:S('keep_alive_response','message','KeepAlive',oneof='frame'),
    8:S('disconnect_request','message','PhysicalDisconnect',oneof='frame'),
    9:S('disconnect_response','message','PhysicalDisconnect',oneof='frame'),
    10:S('update_network_wire','bytes',oneof='frame')},
 'SyncRequest':{1:S('timestamp_ms','uint64'),2:S('device','message','DeviceInfo'),
    3:S('peer_connection_id','uint32'),4:S('private_data','bytes'),
    5:S('medium_type_group','uint32'),6:S('network_info_wire','bytes',repeated=True),
    # HyperOS 4 carries an additional physical-sync message. Keep it opaque.
    7:S('ext_options','message','PhysConnExtOptions'),8:S('unknown_8_wire','bytes')},
 'SyncResponse':{1:S('timestamp_ms','uint64'),2:S('device','message','DeviceInfo'),
    3:S('peer_connection_id','uint32'),4:S('private_data','bytes'),5:S('status','uint32'),
    6:S('network_info_wire','bytes',repeated=True)},
 'PhysConnExtOptions':{1:S('unknown_1','bool')},
 'KeepAlive':{1:S('timestamp_ms','uint64'),2:S('flag','uint32'),
    3:S('peer_timestamp_ms','uint64'),4:S('unknown_4','uint32')},
 'PhysicalDisconnect':{1:S('timestamp_ms','uint64')},
 'Disconnect':{1:S('status','uint32')},
 'DeviceInfo':{1:S('unknown_1','uint32'),2:S('device_id','bytes'),3:S('has_account','bool'),
    4:S('account_id','bytes'),5:S('device_type','uint32'),6:S('name','string'),
    7:S('unknown_7','int32'),8:S('os_version','string'),9:S('unknown_9','uint32'),
    10:S('wifi_capabilities_wire','bytes'),11:S('lyra_version','string'),
    12:S('detail_state_wire','bytes')},
 'LogiConnFrame':{1:S('local_id','uint32'),2:S('remote_id','uint32'),
    3:S('logical_connection_id','uint32'),4:S('encrypted','bool'),5:S('inner_wire','bytes')},
 'LogiConnInnerFrame':{1:S('frame_type','int32'),
    2:S('request','message','LogiRequest',oneof='frame'),
    3:S('response','message','LogiResponse',oneof='frame'),
    4:S('response_ack','message','LogiResponseAck',oneof='frame'),
    5:S('disconnect','message','Disconnect',oneof='frame'),
    6:S('sync_info_wire','bytes',oneof='frame'),
    7:S('auth_handshake','message','AuthHandshakeFrame',oneof='frame'),
    8:S('upgrade_wire','bytes')},
 'LogiRequest':{1:S('peer_confirm','bool'),2:S('service_name','string'),3:S('private_data','bytes'),
    4:S('trust_level','uint32'),5:S('unknown_5','uint32'),6:S('user_medium_type','uint32'),
    7:S('support_no_security','bool'),10:S('options_wire','bytes')},
 'LogiResponse':{1:S('status','uint32'),2:S('private_data','bytes'),3:S('unknown_3','bool'),4:S('options_wire','bytes')},
 'LogiResponseAck':{1:S('status','uint32'),2:S('private_data','bytes'),3:S('options_wire','bytes')},
 'AuthHandshakeFrame':{1:S('key_index','uint32'),2:S('data','bytes')},
}

PHYSICAL_CASE={1:'sync_request',2:'sync_response',3:'update_device_wire',4:'keep_alive_request',
               5:'keep_alive_response',6:'disconnect_request',7:'disconnect_response',8:'update_network_wire'}
LOGICAL_CASE={1:'request',2:'response',3:'response_ack',4:'disconnect',5:'sync_info_wire',6:'auth_handshake'}


def _validate_cases(name,values):
    oneofs={}
    schema=SCHEMAS[name]
    for spec in schema.values():
        if spec.oneof and spec.name in values:
            if spec.oneof in oneofs:raise UnsupportedFrame('Conflicting '+name+' oneof')
            oneofs[spec.oneof]=spec.name
    if name=='MiConnectFrame' and values.get('version',0)!=0:
        raise UnsupportedFrame('Unsupported MiConnectFrame version')
    expected=PHYSICAL_CASE if name=='PhysConnFrame' else LOGICAL_CASE if name=='LogiConnInnerFrame' else None
    if expected is not None:
        case=expected.get(values.get('frame_type',0))
        if case is None:raise UnsupportedFrame('Unknown '+name+' frame_type')
        if oneofs.get('frame')!=case:raise UnsupportedFrame('Mismatched '+name+' body/type')


def encode_message(name,values):
    if name not in SCHEMAS:raise UnsupportedFrame('Unknown message '+name)
    schema=SCHEMAS[name]
    lookup={s.name:(number,s) for number,s in schema.items()}
    if not isinstance(values,dict) or set(values)-set(lookup):raise UnsupportedFrame('Unknown named message fields')
    _validate_cases(name,values)
    output=[]
    for key in sorted(values,key=lambda k:lookup[k][0]):
        number,spec=lookup[key]
        items=values[key] if spec.repeated else [values[key]]
        if not isinstance(items,list):raise ValueError('Repeated field needs list')
        for value in items:
            if spec.kind in {'uint32','uint64','int32','bool'}:
                if spec.kind=='bool':
                    if type(value) is not bool:raise ValueError('Expected bool')
                    value=int(value)
                elif type(value) is not int:raise ValueError('Expected integer')
                maximum=0xffffffffffffffff if spec.kind=='uint64' else 0xffffffff if spec.kind=='uint32' else 0x7fffffff
                if not 0<=value<=maximum:raise ValueError('Unsupported integer range')
                if value:output.append(varint(number<<3)+varint(value))
            else:
                if spec.kind=='message':value=encode_message(spec.child,value)
                elif spec.kind=='string':
                    if not isinstance(value,str):raise ValueError('Expected string')
                    value=value.encode('utf-8')
                if not isinstance(value,bytes):raise ValueError('Expected wire bytes')
                # Message presence matters even when its serialized body is empty.
                if value or spec.kind=='message':
                    output.append(varint(number<<3|2)+varint(len(value))+value)
    return b''.join(output)


def decode_message(name,data,*,_depth=0):
    if name not in SCHEMAS or _depth>12:raise UnsupportedFrame('Unknown/deep message')
    output={}
    for field in parse_wire(data,max_bytes=65531,max_fields=256):
        spec=SCHEMAS[name].get(field.number)
        if spec is None:
            # Some peers send field 13 during physical sync. The wire parser
            # has already validated extension encoding. Known identity fields
            # are still read below and account trust is verified separately.
            if name == 'DeviceInfo':
                continue
            raise UnsupportedFrame(f'Unknown {name} field {field.number}')
        scalar=spec.kind in {'uint32','uint64','int32','bool'}
        if field.wire_type!=(0 if scalar else 2):raise ValueError('Wrong protobuf wire type')
        if spec.name in output and not spec.repeated:raise ValueError('Duplicate singular field')
        value=field.value
        if scalar:
            if spec.kind=='bool':
                if value not in {0,1}:raise ValueError('Noncanonical boolean')
                value=bool(value)
            elif value>(0xffffffffffffffff if spec.kind=='uint64' else 0xffffffff if spec.kind=='uint32' else 0x7fffffff):
                raise ValueError('Unsupported integer range')
        elif spec.kind=='string':value=value.decode('utf-8')
        elif spec.kind=='message':value=decode_message(spec.child,value,_depth=_depth+1)
        if spec.repeated:output.setdefault(spec.name,[]).append(value)
        else:output[spec.name]=value
    _validate_cases(name,output)
    return output


def logical_inner(frame):
    if frame.get('encrypted',False):raise UnsupportedFrame('Encrypted logical payload needs verified connection key')
    if 'inner_wire' not in frame:raise UnsupportedFrame('Missing logical inner payload')
    return decode_message('LogiConnInnerFrame',frame['inner_wire'])


def wrap_logical(inner,*,local_id,remote_id,logical_connection_id=0):
    wire=encode_message('LogiConnInnerFrame',inner)
    return encode_message('MiConnectFrame',{'v0':{'logical':[{'local_id':local_id,
        'remote_id':remote_id,'logical_connection_id':logical_connection_id,'inner_wire':wire}]}})


class PhysicalSyncServer:
    """Original initial sync and keepalive/disconnect; never grants trust.

    The caller supplies its own DeviceInfo and connection id. An optional
    validate_request callback may reject the peer or return response-private
    data. Logical/auth events are returned to their separate verified handler.
    """
    def __init__(self,connection_id,device_info,validate_request=None,clock_ms=None,
                 heartbeat_clock_ms=None):
        if type(connection_id) is not int or not 1<=connection_id<=0xffffffff:raise ValueError('Expected own connection id')
        encode_message('DeviceInfo',device_info)
        self.connection_id=connection_id
        self.device_info=dict(device_info)
        self.validate_request=validate_request
        self.clock_ms=clock_ms or (lambda:int(time.time()*1000))
        # Native base_tools::SystemTimeMillis uses clock_gettime(7),
        # CLOCK_BOOTTIME on Linux/Android, separately from wall-clock sync.
        self.heartbeat_clock_ms=heartbeat_clock_ms or (
            (lambda:time.clock_gettime_ns(time.CLOCK_BOOTTIME)//1000000)
            if hasattr(time,'CLOCK_BOOTTIME') else lambda:time.monotonic_ns()//1000000)
        self.state='await_sync'
        self.peer_connection_id=None

    def keepalive_request(self):
        if self.state != 'synced':
            raise UnsupportedFrame('Keepalive requires an established physical connection')
        # Native SendKeepAliveRequest(flags=1, peer_timestamp=0): f1 is the
        # boot-time clock, f2 the request flags. The setter leaves connid unset.
        return encode_message('MiConnectFrame', {'v0': {'physical': {
            'frame_type': 4, 'keep_alive_request': {
                'timestamp_ms': self.heartbeat_clock_ms(), 'flag': 1}}}})

    def _connected_physical(self,physical):
        # Original keepalive/disconnect setters do not populate connection_id.
        # The existing physical transport identifies this established session.
        if physical.get('connection_id',0) not in {0,self.peer_connection_id}:
            raise UnsupportedFrame('Wrong physical connection id')
        kind=physical.get('frame_type')
        if kind in (3,8):
            # Native InitialConnectedState::OnReceiveData @a2950c/@a2970c
            # dispatches device/network updates without closing or replying.
            # This listener keeps its established transport and obtains trusted
            # device metadata only from authenticated networking sync.
            return {'event':'physical_device_update' if kind==3 else 'physical_network_update',
                    'peer_connection_id':self.peer_connection_id,'outbound':[],'trusted':False}
        if kind==4:
            request=physical['keep_alive_request']
            # InitialConnectedState forwards f2/f4 and request.f1 to
            # PhysConnHandler::SendKeepAliveResponse. It does not echo f3.
            response={'frame_type':5,'keep_alive_response':{
                'timestamp_ms':self.heartbeat_clock_ms(),
                'flag':request.get('flag',0),
                'peer_timestamp_ms':request.get('timestamp_ms',0),
                'unknown_4':request.get('unknown_4',0)}}
            event='physical_keepalive'
        elif kind==5:
            # A response is terminal for this heartbeat; responding would loop.
            return {'event':'physical_keepalive_response',
                    'peer_connection_id':self.peer_connection_id,
                    'outbound':[],'trusted':False}
        elif kind==6:
            # InitialDisconectingState sends its own wall-clock timestamp;
            # the request timestamp is not a nonce/echo or a status code.
            response={'frame_type':7,'disconnect_response':{
                'timestamp_ms':self.clock_ms()}}
            event='physical_disconnected'
            self.state='disconnected'
        else:
            raise UnsupportedFrame('Physical state/frame not implemented')
        packet=encode_message('MiConnectFrame',{'v0':{'physical':response}})
        return {'event':event,'peer_connection_id':self.peer_connection_id,
                'outbound':[(int(TransDataType.PHYSICAL),packet)],'trusted':False}

    def receive(self,data_type,payload):
        if data_type not in {TransDataType.PHYSICAL,TransDataType.LOGICAL,TransDataType.AUTH}:
            raise UnsupportedFrame('Unsupported transport data type for sync/control')
        frame=decode_message('MiConnectFrame',payload)
        v0=frame.get('v0')
        if v0 is None:raise UnsupportedFrame('Missing V0Frame')
        if data_type!=TransDataType.PHYSICAL:
            if self.state!='synced':raise UnsupportedFrame('Logical/auth frame before physical sync')
            if 'physical' in v0:raise UnsupportedFrame('Physical frame on logical/auth transport')
            entries=v0.get('logical',[])
            if not entries:raise UnsupportedFrame('Missing logical entries')
            return {'event':'logical_control','frames':[(x,logical_inner(x)) for x in entries],'outbound':[],'trusted':False}
        if v0.get('logical'):raise UnsupportedFrame('Unexpected logical entries on physical transport')
        physical=v0.get('physical',{})
        if self.state=='synced':return self._connected_physical(physical)
        if self.state!='await_sync' or physical.get('frame_type')!=1:
            raise UnsupportedFrame('Physical state/frame not implemented')
        request=physical['sync_request']
        peer=physical.get('connection_id',0)
        if peer==0 or not request.get('device'):raise UnsupportedFrame('Missing peer id/device')
        private_data=b''
        if self.validate_request is not None:private_data=self.validate_request(physical,request)
        if not isinstance(private_data,bytes):raise ValueError('Validator must return private-data bytes or raise')
        response={'connection_id':self.connection_id,'frame_type':2,'sync_response':{
            'timestamp_ms':self.clock_ms(),'device':self.device_info,'peer_connection_id':peer,
            'private_data':private_data,'status':0}}
        packet=encode_message('MiConnectFrame',{'v0':{'physical':response}})
        self.peer_connection_id=peer
        self.state='synced'
        return {'event':'physical_synced','peer_connection_id':peer,
                'outbound':[(int(TransDataType.PHYSICAL),packet)],'trusted':False}
