"""Original networking service device-sync payloads, after verified AccountPair.

Source libmicontinuity.so: SyncManagerImpl::Init @0xba6c54 (module=0),
ConnectionClassic::RegisterNetworkingPayloadListener @0xbfa878 (00150323),
FrameCreator::CreateReplySyncFrame @0xccc820, serializers @0xcee07c/
0xceef20/0xcf2694. This layer neither grants trust nor starts a listener.
"""
import base64
from dataclasses import dataclass
from netbus_frames import UnsupportedFrame
import hashlib
from native_frames import encode_field,encode_trusted_device,parse_wire

SERVICE_NAME="00150323"
PAYLOAD_MODULE=0


def uint(number,value):return encode_field(number,value,"uint32")
def blob(number,value):return encode_field(number,value,"bytes")


def bounded_fields(data):
    result={}
    for field in parse_wire(data,max_bytes=65531,max_fields=256):
        if field.number in result:raise UnsupportedFrame("Duplicate device-sync singular field")
        result[field.number]=field
    return result


def scalar(fields,number,default=0):
    if number not in fields:return default
    if fields[number].wire_type!=0 or fields[number].value>0xffffffff:raise UnsupportedFrame("Invalid device-sync scalar")
    return fields[number].value


def bytes_value(fields,number,default=None):
    if number not in fields:
        if default is not None:return default
        raise UnsupportedFrame("Missing device-sync message")
    if fields[number].wire_type!=2:raise UnsupportedFrame("Invalid device-sync bytes")
    return fields[number].value


def service_frame(name,app_name,trusted_types=1):
    return encode_field(1,name,"string")+encode_field(2,app_name,"string")+uint(4,trusted_types)


from storage_brand import STORAGE_NAME, STORAGE_MODEL, STORAGE_VERSION


def local_trusted_info(did,account_uid,*,device_name=STORAGE_NAME,services=(),medium_types=128,ip=None,uni_did=None,state_version=1,trusted_group_info=None,kcp_port=49520):
    digest=base64.urlsafe_b64decode(did+"="*(-len(did)%4))
    if len(digest)!=32 or base64.urlsafe_b64encode(digest).decode().rstrip("=")!=did:raise UnsupportedFrame("Invalid own DID")
    if not isinstance(account_uid,str) or not account_uid.isascii() or not account_uid.isdigit():raise UnsupportedFrame("Invalid authorized UID")
    hex_id=digest.hex().upper().encode("ascii")
    values={"device_name":device_name,"device_type":20,"device_id":hex_id,"device_id_short":hex_id[:8],
        "account_id":hashlib.sha256(account_uid.encode()).hexdigest().upper().encode("ascii"),
        "origin_account_id":account_uid.encode(),"model_name":STORAGE_MODEL,"trusted_types":1,
        "medium_types":medium_types,"business_services":list(services),"state_version":state_version,
        "kcp_port":kcp_port,"mtu":16383,"os_version":STORAGE_VERSION,"lyra_switch":1}
    if trusted_group_info is not None:values["trusted_group_info"]=trusted_group_info
    if ip is not None:values["ip"]=ip
    if uni_did is not None:
        import uuid
        if not isinstance(uni_did,str) or str(uuid.UUID(uni_did))!=uni_did:raise UnsupportedFrame("Invalid owned unique identity")
        values["uni_did"]=uni_did
    return encode_trusted_device(values)


@dataclass(frozen=True,repr=False)
class DeviceSyncRequest:
    sync_id:int
    peer_device_info:bytes


@dataclass(frozen=True,repr=False)
class ChangeNotification:
    peer_device_info:bytes | None


def receive_change_notification(payload):
    """Validate native one-way cmd3 and extract a device-info update, if present.

    Device/name/service/screen updates do not request an ACK. The caller must
    bind any display metadata to the already-verified peer identity.
    """
    if not isinstance(payload,bytes) or not payload or payload[0]!=PAYLOAD_MODULE:
        raise UnsupportedFrame('Unsupported networking payload module')
    fields=bounded_fields(payload[1:])
    if scalar(fields,1)!=3:return None
    if any(number in fields for number in (5,6,8)):
        raise UnsupportedFrame('Conflicting networking change frame')
    notify=bounded_fields(bytes_value(fields,7))
    kind=scalar(notify,1)
    scalar(notify,2)
    bytes_value(notify,3,default=b'')
    selected={1:4,2:5,3:6,4:7}.get(kind)
    known={n for n in (4,5,6,7) if n in notify}
    # New phones extend this one-way notification. Unknown protobuf fields
    # are already bounded and framed. Never treat an unknown kind as identity.
    if selected is None and kind > 4 and not known and any(n > 7 for n in notify):
        return ChangeNotification(None)
    if selected is None or known!={selected}:
        raise UnsupportedFrame('Unsupported networking change type or oneof')
    update=bytes_value(notify,selected)
    parse_wire(update,max_bytes=49152,max_fields=256)
    return ChangeNotification(update if kind==1 else None)


def parse_device_sync(payload):
    if not isinstance(payload,bytes) or not payload or payload[0]!=PAYLOAD_MODULE:
        raise UnsupportedFrame("Unsupported networking payload module")
    fields=bounded_fields(payload[1:])
    if scalar(fields,1)!=1:raise UnsupportedFrame("Unsupported networking command "+str(scalar(fields,1)))
    if any(number in fields for number in (6,7,8)):raise UnsupportedFrame("Conflicting networking frame")
    sync=bounded_fields(bytes_value(fields,5))
    if scalar(sync,1)!=1 or 3 in sync:raise UnsupportedFrame("Unsupported networking sync type")
    device=bytes_value(sync,2)
    # Validate framing only; certificate/DID binding belongs to the authenticated caller.
    parse_wire(device,max_bytes=49152,max_fields=256)
    return DeviceSyncRequest(scalar(fields,3),device)


def reply_device_sync(request,own_device_info):
    if not isinstance(request,DeviceSyncRequest):raise TypeError("Expected a validated request")
    parse_wire(own_device_info,max_bytes=49152,max_fields=256)
    # ReplySyncFrame.result=0 omitted, type=1; oneof dev=3.
    reply=uint(2,1)+blob(3,own_device_info)
    # SyncNetworkingFrame.cmd=2, sync_id=3; oneof reply_sync_frame=6.
    return bytes((PAYLOAD_MODULE,))+uint(1,2)+uint(3,request.sync_id)+blob(6,reply)
