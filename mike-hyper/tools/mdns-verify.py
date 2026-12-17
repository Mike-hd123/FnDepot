#!/usr/bin/env python3
"""从 pcap 解 mDNS 应答，验证 _lyra-mdns / _mi-connect 记录是否齐全。
支持 LINUX_SLL2(276) / Ethernet(1) / Linux cooked(113)。
用法: mdns-verify.py <pcap> [--json]
"""
import struct, sys, json, base64

def read_pcap(path):
    d = open(path, 'rb').read()
    if len(d) < 24: raise SystemExit("pcap 太短")
    magic = d[:4]
    if magic in (b'\xd4\xc3\xb2\xa1', b'\x4d\x3c\xb2\xa1'):
        endian = '<'
    elif magic in (b'\xa1\xb2\xc3\xd4', b'\xa1\xb2\x3c\x4d'):
        endian = '>'
    else:
        raise SystemExit(f"不认识的 pcap magic {magic.hex()}")
    linktype = struct.unpack(endian + 'I', d[20:24])[0]
    off = 24
    pkts = []
    while off + 16 <= len(d):
        ts, tu, incl, orig = struct.unpack(endian + 'IIII', d[off:off+16])
        off += 16
        pkts.append(d[off:off+incl])
        off += incl
    return linktype, pkts

def udp_payload(linktype, f):
    if linktype == 276:                      # LINUX_SLL2
        if len(f) < 20: return None
        if struct.unpack('>H', f[0:2])[0] != 0x0800: return None
        p = 20
    elif linktype == 113:                    # LINUX_SLL
        if len(f) < 16: return None
        if struct.unpack('>H', f[14:16])[0] != 0x0800: return None
        p = 16
    elif linktype == 1:                      # Ethernet
        if len(f) < 14: return None
        et = struct.unpack('>H', f[12:14])[0]
        p = 14
        while et in (0x8100, 0x88a8):
            et = struct.unpack('>H', f[p+2:p+4])[0]; p += 4
        if et != 0x0800: return None
    else:
        return None
    if len(f) < p + 20: return None
    ihl = (f[p] & 0x0f) * 4
    if f[p+9] != 17: return None
    if len(f) < p + ihl + 8: return None
    return f[p+ihl:]

def parse_name(m, p):
    labels = []
    while True:
        if p >= len(m): return '.'.join(labels), p
        l = m[p]
        if l == 0:
            return '.'.join(labels), p + 1
        if l & 0xc0 == 0xc0:
            ptr = ((l & 0x3f) << 8) | m[p+1]
            name, _ = parse_name(m, ptr)
            if name: labels.append(name)
            return '.'.join(labels), p + 2
        labels.append(m[p+1:p+1+l].decode('utf-8', 'replace'))
        p += 1 + l

TYPE = {1:'A', 12:'PTR', 16:'TXT', 28:'AAAA', 33:'SRV', 47:'NSEC'}

def records(dns):
    tid, flags, qd, an, ns, ar = struct.unpack('>HHHHHH', dns[:12])
    p = 12
    for _ in range(qd):
        _, p = parse_name(dns, p); p += 4
    out = []
    for _ in range(an + ns + ar):
        name, p = parse_name(dns, p)
        if p + 10 > len(dns): break
        typ, cls, ttl, rdlen = struct.unpack('>HHIH', dns[p:p+10]); p += 10
        rdata = dns[p:p+rdlen]; p += rdlen
        e = {'name': name, 'type': TYPE.get(typ, str(typ)), 'ttl': ttl}
        if typ == 16:
            txts = []; q = 0
            while q < len(rdata):
                l = rdata[q]; txts.append(rdata[q+1:q+1+l].decode('utf-8', 'replace')); q += 1 + l
            e['txt'] = txts
        elif typ == 12:
            e['target'], _ = parse_name(rdata, 0)
        elif typ == 33:
            pr, w, po = struct.unpack('>HHH', rdata[:6])
            e['srv'] = {'priority': pr, 'weight': w, 'port': po}
            e['target'], _ = parse_name(rdata, 6)
        elif typ == 1:
            e['ip'] = '.'.join(str(b) for b in rdata)
        elif typ == 28:
            e['ip'] = ':'.join(rdata[i:i+2].hex() for i in range(0, len(rdata), 2))
        out.append(e)
    return flags, out

def main():
    path = sys.argv[1]
    as_json = '--json' in sys.argv
    linktype, pkts = read_pcap(path)
    seen = {}
    for f in pkts:
        u = udp_payload(linktype, f)
        if not u or len(u) < 20: continue
        dns = u[8:]
        if len(dns) < 12: continue
        an = struct.unpack('>H', dns[6:8])[0]
        if an == 0: continue
        try:
            flags, recs = records(dns)
        except Exception:
            continue
        if not recs: continue
        key = tuple(sorted((r['name'], r['type']) for r in recs))
        if key in seen: continue
        seen[key] = recs
    if as_json:
        print(json.dumps([r for rs in seen.values() for r in rs], indent=2, ensure_ascii=False))
        return
    print(f"linktype={linktype}  唯一应答包 {len(seen)} 个")
    for rs in seen.values():
        print('=' * 74)
        for r in rs:
            print(f"  {r['name']}  {r['type']}  ttl={r['ttl']}")
            if 'target' in r: print(f"      -> {r['target']}")
            if 'srv' in r: print(f"      port={r['srv']['port']} pri={r['srv']['priority']} w={r['srv']['weight']}")
            if 'ip' in r: print(f"      ip={r['ip']}")
            for t in r.get('txt', []):
                if t.startswith('AppData='):
                    try:
                        raw = base64.b64decode(t[8:])
                        print(f"      TXT: AppData=({len(raw)}B) {raw.hex()}")
                    except Exception:
                        print(f"      TXT: {t}")
                else:
                    print(f"      TXT: {t}")

main()
