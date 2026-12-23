"""Original netbus TransPackMesh framing above KCP, recovered from native code.

Source: libmicontinuity.so SHA256 4ea7ac61...6663, EncodeData @0xa8e4bc,
OnDecodeData @0xa8e1a8, NewTransChannel @0xa86c34. No socket or trust emulation.
"""
from dataclasses import dataclass
import struct


@dataclass(frozen=True)
class MeshFrame:
    data_type: int
    payload: bytes
    extension: bytes = b""


def encode_mesh(data_type,payload):
    if type(data_type) is not int or not 0<=data_type<=31:
        raise ValueError("Original transport data type is five bits")
    if not isinstance(payload,bytes) or len(payload)>65531:
        raise ValueError("Original transport frame length is uint16 including header")
    return bytes((1|(data_type<<3),4))+struct.pack(">H",len(payload)+4)+payload


class MeshDecoder:
    def __init__(self,max_buffer=262144):
        self.buffer=bytearray()
        self.max_buffer=max_buffer
        self.failed=False

    def feed(self,data):
        if self.failed:raise ValueError("Transport decoder is closed after invalid framing")
        if not isinstance(data,bytes):raise TypeError("Expected raw transport bytes")
        if len(self.buffer)+len(data)>self.max_buffer:
            self.failed=True
            raise ValueError("Transport receive buffer limit exceeded")
        self.buffer.extend(data)
        output=[]
        try:
            while len(self.buffer)>=4:
                control,header_meta=self.buffer[:2]
                header_length=header_meta&15
                total=struct.unpack_from(">H",self.buffer,2)[0]
                if control&7!=1:
                    raise ValueError("Unsupported transport frame version")
                if header_meta&0xf0 or not 4<=header_length<=15 or total<header_length:
                    raise ValueError("Invalid transport header length or flags")
                if len(self.buffer)<total:break
                output.append(MeshFrame(control>>3,bytes(self.buffer[header_length:total]),
                                        bytes(self.buffer[4:header_length])))
                del self.buffer[:total]
        except ValueError:
            self.failed=True
            self.buffer.clear()
            raise
        return output
