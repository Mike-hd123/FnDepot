"""Original Continuity channel 16-byte header, before its protobuf/data body.

Recovered ChannelProtocol::AssembleProtocol @0xc6505c and name table @0x61eaa4.
The caller must already have an authenticated channel; this codec provides none.
"""
from dataclasses import dataclass
import struct

PROTOCOL_NAMES={0:"none",1:"external_data",2:"request_of_peer_port",3:"response_of_peer_port",
                4:"unknown",5:"request_of_create_proxy_channel",6:"response_of_create_proxy_channel",
                7:"request_of_release_proxy_channel"}


@dataclass(frozen=True,repr=False)
class ChannelFrame:
    protocol_type:int
    message_id:int
    payload:bytes


def encode_channel(protocol_type,payload,message_id=0):
    if type(protocol_type) is not int or protocol_type not in PROTOCOL_NAMES or protocol_type in {0,4}:
        raise ValueError("Unsupported original channel protocol")
    if type(message_id) is not int or not 0<=message_id<=65535:raise ValueError("Channel message ID is uint16")
    if not isinstance(payload,bytes) or len(payload)>65519:raise ValueError("Channel total length is uint16")
    header=bytearray(16)
    header[:4]=bytes((0x10,0,protocol_type,0x10))
    struct.pack_into(">H",header,4,len(payload)+16)
    if message_id:
        header[6]=0x12
        struct.pack_into(">H",header,7,message_id)
    return bytes(header)+payload


def decode_channel(data):
    if not isinstance(data,bytes) or len(data)<16:raise ValueError("Truncated original channel header")
    if data[:2]!=b"\x10\x00" or data[3]!=16:raise ValueError("Unsupported channel header version/size")
    if data[2] not in PROTOCOL_NAMES or data[2] in {0,4}:raise ValueError("Unsupported channel protocol type")
    if struct.unpack_from(">H",data,4)[0]!=len(data):raise ValueError("Channel frame length mismatch")
    if data[6] not in {0,0x12} or any(data[9:16]):raise ValueError("Unsupported channel header flags")
    message_id=struct.unpack_from(">H",data,7)[0]
    if bool(data[6])!=bool(message_id):raise ValueError("Channel message ID presence mismatch")
    return ChannelFrame(data[2],message_id,data[16:])
