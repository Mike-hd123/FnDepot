"""Bounded Protobuf wire codec recovered from the original TrustedDeviceInfoFrame.

Unknown fields are preserved. This module does not create an account trust relation.
"""
import base64
from dataclasses import dataclass
import struct


TRUSTED_DEVICE_FIELDS = {
    1:("device_name","string"),2:("device_type","uint32"),3:("device_id","bytes"),4:("account_id","bytes"),
    5:("br_mac","string"),6:("wifi_mac","string"),7:("softbus_features","uint32"),8:("state_version","uint32"),
    9:("mdns_online_code","uint32"),10:("os_type","uint32"),11:("product_id","string"),12:("lyra_version","string"),
    13:("adv_key","bytes"),14:("business_services","message"),15:("trusted_group_info","message"),
    16:("screen_state","uint32"),17:("online_codes","message"),18:("mtu","uint32"),19:("build_region","string"),
    20:("market_name","string"),21:("medium_types","uint32"),22:("slave_devices","message"),
    23:("device_id_short","bytes"),24:("model_name","string"),25:("kcp_port","uint32"),26:("wifi_switch","uint32"),
    27:("wifi_connect_status","uint32"),28:("ble_switch","uint32"),29:("lyra_switch","uint32"),
    30:("miss_ver","string"),31:("miss_did","string"),32:("uni_did","string"),33:("uid","uint32"),
    34:("os_version","string"),35:("ip","string"),36:("ssid","string"),37:("real_device_name","string"),
    38:("remote_mtu","uint32"),39:("origin_account_id","bytes"),40:("trusted_types","uint32"),
}


@dataclass(frozen=True)
class Field:
    number:int
    wire_type:int
    value:int|bytes
    encoded:bytes


def varint(value):
    if type(value) is not int or not 0 <= value <= 0xffffffffffffffff:
        raise ValueError("Varint requires uint64")
    output=bytearray()
    while value>=128:
        output.append((value&127)|128)
        value >>=7
    output.append(value)
    return bytes(output)


def read_varint(data,offset):
    value=0
    for i in range(10):
        if offset>=len(data):
            raise ValueError("Truncated varint")
        current=data[offset]; offset+=1
        if i==9 and current>1:
            raise ValueError("Varint overflow")
        value|=(current&127)<<(7*i)
        if not current&128:
            return value,offset
    raise ValueError("Varint overflow")


def parse_wire(data,*,max_bytes=1024*1024,max_fields=10000):
    if not isinstance(data,bytes) or len(data)>max_bytes:
        raise ValueError("Invalid or oversized Protobuf frame")
    result=[]; offset=0
    while offset<len(data):
        start=offset
        tag,offset=read_varint(data,offset)
        number,kind=tag>>3,tag&7
        if not 1<=number<=0x1fffffff:
            raise ValueError("Invalid field number")
        if kind==0:
            value,offset=read_varint(data,offset)
        elif kind in (1,5):
            size=8 if kind==1 else 4
            if offset+size>len(data):raise ValueError("Truncated fixed field")
            value=data[offset:offset+size];offset+=size
        elif kind==2:
            size,offset=read_varint(data,offset)
            if size>max_bytes or offset+size>len(data):raise ValueError("Truncated byte field")
            value=data[offset:offset+size];offset+=size
        else:
            raise ValueError("Unsupported Protobuf group/wire type")
        result.append(Field(number,kind,value,data[start:offset]))
        if len(result)>max_fields:raise ValueError("Too many Protobuf fields")
    return result


def encode_field(number,value,kind):
    if not 1<=number<=0x1fffffff:raise ValueError("Invalid field number")
    if kind=="uint32":
        if type(value) is not int or not 0<=value<=0xffffffff:raise ValueError("Expected uint32")
        return varint(number<<3)+varint(value)
    if kind=="string":
        if not isinstance(value,str):raise ValueError("Expected string")
        value=value.encode("utf-8")
    if not isinstance(value,bytes):raise ValueError("Expected bytes")
    return varint((number<<3)|2)+varint(len(value))+value


def encode_trusted_device(values):
    by_name={name:(number,kind) for number,(name,kind) in TRUSTED_DEVICE_FIELDS.items()}
    unknown=set(values)-set(by_name)
    if unknown:raise ValueError("Unknown named fields: "+", ".join(sorted(unknown)))
    output=[]
    for name,value in sorted(values.items(),key=lambda item:by_name[item[0]][0]):
        number,kind=by_name[name]
        sequence=value if name in {"business_services","slave_devices","online_codes"} and isinstance(value,list) else [value]
        output.extend(encode_field(number,item,kind) for item in sequence)
    return b"".join(output)


from storage_brand import STORAGE_NAME, STORAGE_MODEL


def owned_nas_directory_frame(did, name=STORAGE_NAME):
    """Offline identity advertisement only: does not claim a running service/port.

    DeviceModule's protobuf bytes fields contain uppercase ASCII hex, whereas
    the cloud DID and CSR use Base64URL of the raw SHA-256 hash.
    """
    raw=base64.urlsafe_b64decode(did+"="*((-len(did))%4))
    if len(raw)!=32 or base64.urlsafe_b64encode(raw).decode().rstrip("=")!=did:
        raise ValueError("Expected the owned identity's canonical 32-byte DID")
    hex_id=raw.hex().upper().encode("ascii")
    return encode_trusted_device({"device_name":name,"device_type":20,"device_id":hex_id,
        "device_id_short":hex_id[:8],"model_name":STORAGE_MODEL})


def decoded_fields(data,*,redact_identifiers=True):
    output=[]
    for field in parse_wire(data):
        name,kind=TRUSTED_DEVICE_FIELDS.get(field.number,("unknown_"+str(field.number),"unknown"))
        value=field.value
        if kind=="uint32" and field.wire_type!=0:raise ValueError("Known field has incorrect wire type")
        if kind in {"string","bytes","message"} and field.wire_type!=2:raise ValueError("Known field has incorrect wire type")
        if kind=="string":
            value=value.decode("utf-8")
            if redact_identifiers and name in {"br_mac","wifi_mac","ip","ssid","miss_did","uni_did"}:
                value={"redacted":True,"bytes":len(field.value)}
        elif isinstance(value,bytes):
            value={"bytes":len(value),"wire_fields":len(parse_wire(value)) if kind=="message" else None}
        output.append({"number":field.number,"name":name,"kind":kind,"value":value})
    return output


def net_service_summary(value):
    raw=base64.b64decode(value,validate=True)
    return {"encoded_bytes":len(raw),"fields":decoded_fields(raw),
            "roundtrip_preserves_bytes":b"".join(f.encoded for f in parse_wire(raw))==raw}
