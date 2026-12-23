"""Explicit account-scoped MiConnect directory maintenance; never auto-delete."""
import base64
import hashlib
import json
from pathlib import Path
import sys
from identity_protocol import DIRECTORY_URI,directory_payload
from native_frames import parse_wire
from persistent_authorization import load_authorization,validate_or_refresh
from qr_directory_probe import signed_call
from ui_bridge import preflight

DELETE_URI='/appgateway/miot/miconnect_server/MiconnectService/dm/lyra/deleteDevice'


def directory(owned,credentials):
    status,result=signed_call(*credentials,DIRECTORY_URI,directory_payload(owned['did'],1000))
    if status!=200 or result.get('code')!=0: raise RuntimeError('directory_failed')
    raw=result.get('result',{}).get('devices')
    if not isinstance(raw,list) or len(raw)>=1000: raise RuntimeError('directory_incomplete')
    devices=[]
    for entry in raw:
        try:
            info=json.loads(entry['deviceInfo'])
            did=info['did']
            if type(info.get('type')) is not int or info['type']!=20: continue
            if not isinstance(did,str) or not 1<=len(did)<=128 or not did.isascii() or any(ord(c)<33 for c in did): continue
            name='云端存储设备'
            try:
                frame=base64.b64decode(info.get('ext',{}).get('net_service',''),validate=True)
                field=next((x for x in parse_wire(frame) if x.number==1),None)
                if field and isinstance(field.value,bytes): name=field.value.decode('utf-8')[:100] or name
            except (ValueError,UnicodeError,TypeError): pass
            devices.append({'id':did,'name':name,'current':did==owned['did'],'state':str(entry.get('state','unknown'))[:32]})
        except (ValueError,KeyError,TypeError): continue
    devices.sort(key=lambda x:x['id'])
    version=hashlib.sha256(json.dumps(devices,sort_keys=True,separators=(',',':')).encode()).hexdigest()
    return {'devices':devices,'version':version}


def execute(request,owned,credentials):
    listing=directory(owned,credentials)
    if request=={'action':'list'}: return listing
    if set(request)!={'action','id','version','confirmed'} or request['action']!='delete' or request['confirmed'] is not True:
        raise RuntimeError('confirmation_required')
    if request['version']!=listing['version']: raise RuntimeError('directory_changed')
    target=next((x for x in listing['devices'] if x['id']==request['id']),None)
    if target is None or target['current']: raise RuntimeError('device_not_removable')
    # Native DeleteDeviceRequest sets both identifiers to the target being retired.
    payload={'bizCode':1,'deviceType':20,'did':target['id'],'originDid':target['id']}
    status,result=signed_call(*credentials,DELETE_URI,payload)
    if status!=200 or result.get('code')!=0: raise RuntimeError('deletion_failed')
    after=directory(owned,credentials)
    if any(x['id']==target['id'] for x in after['devices']): raise RuntimeError('deletion_unconfirmed')
    return after


def main(root,request):
    owned=preflight(root,allow_running=True)
    credentials=load_authorization(root,owned)
    if credentials is None: raise RuntimeError('login_required')
    session=credentials[0]
    try:
        credentials=validate_or_refresh(owned,credentials)
        return execute(request,owned,credentials)
    finally: session.close()


if __name__=='__main__':
    try:
        request=json.loads(sys.stdin.readline())
        print(json.dumps(main(Path(sys.argv[1]),request),ensure_ascii=False))
    except Exception:
        print(json.dumps({'error':'云端操作未完成，请刷新目录或重新扫码登录后重试。'}))
        sys.exit(1)
