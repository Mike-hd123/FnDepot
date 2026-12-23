"""Bounded RFC 1035/6762 DNS-SD encoding for the native Lyra advertisement.

This module provides DNS wire mechanics only. Xiaomi AppData must be supplied
from the recovered native producer; this module does not synthesize that data.
"""
from dataclasses import dataclass
import ipaddress
import struct


def encode_name(name):
    if not isinstance(name,str):raise ValueError("DNS name must be a string")
    output=bytearray()
    for label in name.rstrip(".").split("."):
        encoded=label.encode("utf-8")
        if not 1<=len(encoded)<=63:raise ValueError("DNS label length outside bounds")
        output.append(len(encoded));output.extend(encoded)
    output.append(0)
    if len(output)>255:raise ValueError("DNS name exceeds 255 bytes")
    return bytes(output)


def decode_name(data,offset):
    if not isinstance(data,bytes) or not 0<=offset<len(data):raise ValueError("Invalid DNS name offset")
    labels=[];seen=set();return_offset=None;total=1
    while True:
        if offset in seen or len(seen)>128:raise ValueError("DNS compression cycle/depth")
        seen.add(offset)
        if offset>=len(data):raise ValueError("Truncated DNS name")
        size=data[offset];offset+=1
        if size&0xc0==0xc0:
            if offset>=len(data):raise ValueError("Truncated DNS pointer")
            target=((size&63)<<8)|data[offset]
            if return_offset is None:return_offset=offset+1
            if target>=len(data):raise ValueError("DNS pointer outside packet")
            offset=target;continue
        if size&0xc0:raise ValueError("Unsupported DNS label kind")
        if size==0:return ".".join(labels)+".",return_offset or offset
        if offset+size>len(data):raise ValueError("Truncated DNS label")
        total+=size+1
        if total>255:raise ValueError("DNS name exceeds bounds")
        labels.append(data[offset:offset+size].decode("utf-8"));offset+=size


@dataclass(frozen=True)
class Question:
    name:str
    kind:int
    wants_unicast:bool


def questions(data):
    if not isinstance(data,bytes) or not 12<=len(data)<=9000:raise ValueError("Invalid DNS packet size")
    identity,flags,count,_,_,_=struct.unpack_from(">HHHHHH",data)
    if count>64:raise ValueError("Too many DNS questions")
    if flags&0x8000:return identity,[]
    result=[];offset=12
    for _ in range(count):
        name,offset=decode_name(data,offset)
        if offset+4>len(data):raise ValueError("Truncated DNS question")
        kind,klass=struct.unpack_from(">HH",data,offset);offset+=4
        if klass&0x7fff not in {1,255}:continue
        result.append(Question(name,kind,bool(klass&0x8000)))
    return identity,result


def resource(name,kind,body,*,ttl=120,unique=True):
    if not isinstance(body,bytes) or len(body)>65535:raise ValueError("Invalid DNS record payload")
    if type(ttl) is not int or not 0<=ttl<=0xffffffff:raise ValueError("Invalid DNS record TTL")
    return encode_name(name)+struct.pack(">HHIH",kind,0x8001 if unique else 1,ttl,len(body))+body


def lyra_records(instance,hostname,ip,port,app_data,*,ttl=120,link_medium=None):
    service="_lyra-mdns._udp.local."
    instance_name=instance+"."+service
    host=hostname.rstrip(".")+"."
    if type(port) is not int or not 1<=port<=65535:raise ValueError("Expected actual UDP endpoint port")
    if not isinstance(app_data,bytes):raise ValueError("Expected the recovered native AppData bytes")
    import base64
    value=b"AppData="+base64.b64encode(app_data)
    if len(value)>255:raise ValueError("AppData exceeds one DNS TXT string")
    txt=bytes((len(value),))+value
    if link_medium is not None:
        if type(link_medium) is not int or not 0<link_medium<=0xffffffff:
            raise ValueError("Expected actual link medium")
        medium=("MediumType="+str(link_medium)).encode("ascii")
        txt+=bytes((len(medium),))+medium
    return [resource(service,12,encode_name(instance_name),ttl=ttl,unique=False),
        resource(instance_name,33,struct.pack(">HHH",0,0,port)+encode_name(host),ttl=ttl),
        resource(instance_name,16,txt,ttl=ttl),
        resource(host,1,ipaddress.IPv4Address(ip).packed,ttl=ttl)]


def answer(records,*,identity=0):
    if not isinstance(records,list) or not 1<=len(records)<=32:raise ValueError("Invalid DNS answer count")
    return struct.pack(">HHHHHH",identity,0x8400,0,len(records),0,0)+b"".join(records)
