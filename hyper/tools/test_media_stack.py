import json, os, sys, tempfile, threading, time, urllib.request
sys.path.insert(0, r"D:\mms\test\_mike_hyper_src\app\lyra-protocol")

from pathlib import Path
from media_index import MediaIndex
from media_service import MediaService, MediaProvider, vfile_wire
from dfs_rpc_service import DfsRpcService, SambaUserInfo, PathInfo
import distributedfile_wire as codec

root = Path(tempfile.mkdtemp(prefix="media-test-")).resolve()  # 长路径（TEMP 可能是 8.3 短名）
dev = root / "guicang-devices" / "MyPhone--aabbccddeeff" / ".AllBackup" / "20261222_090000" / "Camera"
dev.mkdir(parents=True)
(dev / "photo1.jpg").write_bytes(b"j" * 100)
(dev / "photo2.png").write_bytes(b"p" * 200)
(dev / "clip.mp4").write_bytes(b"v" * 3000)
(root / "guicang-devices" / "MyPhone--aabbccddeeff" / "notes.txt").write_bytes(b"t" * 50)
os.makedirs(root / "guicang-devices" / "MyPhone--aabbccddeeff" / ".recycle" / "junk")
(root / "guicang-devices" / "MyPhone--aabbccddeeff" / ".recycle" / "junk" / "bad.jpg").write_bytes(b"x")

# 1) index
idx = MediaIndex(root / "idx.sqlite3")
total, removed = idx.reindex(root)
print("reindex:", total, "removed:", removed)
assert total == 4, total  # recycle pruned
scope = "guicang-devices/MyPhone--aabbccddeeff"
imgs = idx.query(scope, category=1, start=1, count=10, sort="name")
print("images:", [r["name"] for r in imgs])
assert [r["name"] for r in imgs] == ["photo1.jpg", "photo2.png"]
vids = idx.query(scope, category=2, start=1, count=10, sort="modified_time", descending=True)
assert len(vids) == 1 and vids[0]["name"] == "clip.mp4"
page2 = idx.query(scope, category=1, start=2, count=1, sort="name")
assert [r["name"] for r in page2] == ["photo2.png"], page2
found = idx.search(scope, "photo")
assert len(found) == 2
assert idx.search(scope, "不存在的名字") == []
print("index OK")

# 2) media service + provider (fake smb shim)
class FakeSmb:
    root = root
    dfs_root = "/XiaomiStorage/share-dir"
    def device_root(self, device_id):
        return root / "guicang-devices" / ("MyPhone--" + device_id)
    def local_path(self, value, *, device_id=None):
        assert value.startswith(self.dfs_root + "/"), value
        rel = value[len(self.dfs_root) + 1:]
        target = (root / rel).resolve()
        assert str(target).lower().startswith(str(root).lower()), value  # Windows resolve() case
        return target

events = []
svc = MediaService(root, "127.0.0.1", 49531, lambda: FakeSmb(), lambda *a, **k: events.append((a, k)))
assert svc.request_reindex(minimum_interval=0)
for _ in range(100):
    if any(e[0][0] == "media_reindex_done" for e in events):
        break
    time.sleep(0.05)
assert any(e[0][0] == "media_reindex_done" for e in events), "reindex worker did not finish"
print("service reindex OK")
smb, device_id = FakeSmb(), "aabbccddeeff"
prov = MediaProvider(smb, device_id, svc)
spec = {"type": 1, "pageCount": 50, "startIndex": 1, "sortKey": "name", "sortType": 0}
rows = prov.query(spec)
assert rows[0]["mPath"] == "/XiaomiStorage/share-dir/guicang-devices/MyPhone--aabbccddeeff/.AllBackup/20261222_090000/Camera/photo1.jpg", rows[0]
assert rows[0]["path"] == rows[0]["mPath"]
assert rows[0]["mDisplayName"] == "photo1.jpg"
assert isinstance(rows[0]["mLastWriteTime"], int) and rows[0]["mLastWriteTime"] > 10**12  # ms
print("provider OK")

# 3) media URL + HTTP fetch with Range
dfs_media = rows[0]["mPath"]
url = prov.media_url(dfs_media)
print("media url:", url.replace(url.split("/m/")[1].split(".")[0], "<token>"))
req = urllib.request.Request(url, headers={"Range": "bytes=10-19"})
with urllib.request.urlopen(req, timeout=5) as resp:
    body = resp.read()
    assert resp.status == 206 and len(body) == 10 and body == b"j" * 10, (resp.status, body)
print("HTTP Range OK")
assert prov.thumbnail_url(dfs_media, 256).startswith("http://127.0.0.1:4953")

# 4) RPC dispatch end-to-end
captured = []
rpc = DfsRpcService("SERVER01", SambaUserInfo("u", "p", 1445, "XiaomiStorage", ("XiaomiStorage",)),
                    lambda peer: [PathInfo(20, "XiaomiStorage", "/XiaomiStorage/share-dir", 1 << 30, 1 << 29)],
                    expected_peer_device_id="AABBCCDD", media_provider=prov,
                    capture=lambda m, p: captured.append((m, p)))
def call(raw):
    import struct
    from dfs_rpc_service import encode_npacket, decode_npacket
    wire = encode_npacket(raw.encode())
    return [decode_npacket(w) for w in rpc.handle_npacket(wire)]

# queryTypeDb
req_json = json.dumps({"jsonrpc": "2.0", "id": 7, "method": "distributedfile.queryTypeDb",
                       "params": ["AABBCCDD", {"type": "1", "pageCount": 50, "startIndex": "1",
                                                "sortKey": "name", "sortType": 0, "randomId": "42"}]})
replies = call(req_json)
assert len(replies) == 1
payload = json.loads(replies[0].payload)
assert payload["id"] == 7 and isinstance(payload["result"], list) and payload["result"][0]["mPath"].endswith("photo1.jpg"), payload
print("queryTypeDb OK (%d items)" % len(payload["result"]))

# search
req_json = json.dumps({"jsonrpc": "2.0", "id": 8, "method": "distributedfile.search",
                       "params": ["AABBCCDD", {"searchKey": "clip", "pageCount": 10, "startIndex": 1}]})
replies = call(req_json)
payload = json.loads(replies[0].payload)
assert payload["id"] == 8 and payload["result"][0]["mDisplayName"] == "clip.mp4"
print("search OK")

# getMediaURL
req_json = json.dumps({"jsonrpc": "2.0", "id": 9, "method": "distributedfile.getMediaURL",
                       "params": ["AABBCCDD", dfs_media]})
payload = json.loads(call(req_json)[0].payload)
assert payload["result"].startswith("http://"), payload
print("getMediaURL OK")

# generateDb + listener + initSearch
for method, rid in (("distributedfile.generateDb", 10), ("distributedfile.registerAndroidMediaListener", 11),
                    ("distributedfile.initSearch", 12)):
    payload = json.loads(call(json.dumps({"jsonrpc": "2.0", "id": rid, "method": method, "params": ["AABBCCDD"]}))[0].payload)
    assert payload["result"] == 0, payload
print("generateDb/listener/initSearch OK")
assert captured and captured[0][0] == "distributedfile.queryTypeDb"
print("capture OK (%d entries)" % len(captured))

# still-rejected methods keep -32601
payload = json.loads(call(json.dumps({"jsonrpc": "2.0", "id": 13, "method": "distributedfile.queryDb",
                                      "params": ["AABBCCDD"]}))[0].payload)
assert payload["error"]["code"] == -32601
print("queryDb still -32601 OK")

# regression: init/getPathInfo unaffected
payload = json.loads(call(json.dumps({"jsonrpc": "2.0", "id": 14, "method": "distributedfile.getPathInfo",
                                      "params": ["AABBCCDD"]}))[0].payload)
assert payload["result"][0]["mType"] == 20
print("getPathInfo regression OK")

svc.close()
print("ALL TESTS PASSED")
