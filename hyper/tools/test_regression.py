#!/usr/bin/env python3
"""本地回归测试（无需真机）。覆盖 v3 新增功能：

  test_md5_cache_hit_and_invalidation  MD5 结果缓存（命中免读/失配重算）
  test_incremental_reindex              增量索引（未变更行零写入）
  test_thumbnail_cache_prune            缩略图缓存 LRU 清理
  test_restore_task_lifecycle           恢复任务：软链物化 + ManagedStorage overlay 映射
  test_restore_traversal_guard          恢复期越界路径拒绝
  test_listener_registration            register*MediaListener 句柄登记
  test_ensure_storage_config            console 登录联动（console 可导入时执行）

运行: python3 tools/test_regression.py   （Windows 上亦可：根目录已做长名规范化）
"""
import json
import os
import sys
import time
from pathlib import Path
from types import SimpleNamespace

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "app" / "lyra-protocol"))

from media_index import MediaIndex                     # noqa: E402
from media_server import MediaServer                   # noqa: E402
import restore_tasks                                   # noqa: E402
import managed_storage                                 # noqa: E402
from dfs_rpc_service import (DfsRpcService, SambaUserInfo, PathInfo,     # noqa: E402
                             encode_npacket, decode_npacket)


def temp_root():
    import tempfile
    return Path(tempfile.mkdtemp(prefix="reg-")).resolve()


class FakeSmb:
    """managed_storage 最小面：仅 _cached_checksum 用到的 root/local_path。"""

    def __init__(self, root):
        self.root = Path(root)
        self.dfs_root = "/XiaomiStorage/" + self.root.name

    def local_path(self, value, *, device_id=None):
        assert value.startswith(self.dfs_root + "/"), value
        target = (self.root / value[len(self.dfs_root) + 1:]).resolve()
        assert str(target).lower().startswith(str(self.root).lower()), value
        return target


def test_md5_cache_hit_and_invalidation():
    root = temp_root()
    target = root / "guicang-devices" / "P--aabbccddeeff" / ".AllBackup" / "20261222" / "x.bak"
    target.parent.mkdir(parents=True)
    target.write_bytes(b"payload" * 100)
    idx = MediaIndex(root / "idx.sqlite3")
    events = []
    stub = SimpleNamespace(media=SimpleNamespace(index=idx),
                           record=lambda *a, **k: events.append(a))
    smb = FakeSmb(root)
    reads = []

    def base(peer, path, cancelled):
        reads.append(path)
        time.sleep(0.01)  # 保证 mtime 可区分
        return "0123456789abcdef0123456789abcdef"

    provider = DfsRuntime_cached_checksum(stub, smb, "aabbccddeeff", base)
    dfs_path = str(target.resolve()).replace(str(target.resolve()), smb.dfs_root + "/" +
                                             target.relative_to(root).as_posix())
    digest1 = provider("AABBCCDD", dfs_path, None)
    digest2 = provider("AABBCCDD", dfs_path, None)
    assert digest1 == digest2 == "0123456789abcdef0123456789abcdef"
    assert len(reads) == 1, "第二次应命中缓存免读，实际读了 %d 次" % len(reads)
    assert any(e[0] == "media_md5_cache" for e in events)
    # 文件变更 → 缓存失配 → 重算
    target.write_bytes(b"changed")
    os.utime(target, (time.time() + 5, time.time() + 5))
    provider("AABBCCDD", dfs_path, None)
    assert len(reads) == 2, "变更后应重算"
    print("test_md5_cache_hit_and_invalidation OK（命中免读/失配重算）")


def DfsRuntime_cached_checksum(stub, smb, device_id, base):
    """复用 dfs_runtime._cached_checksum 的未绑定实现（避免构造整个 DfsRuntime）。"""
    import dfs_runtime
    return dfs_runtime.DfsRuntime._cached_checksum(stub, smb, device_id, base)


def test_incremental_reindex():
    root = temp_root()
    dev = root / "guicang-devices" / "P--aabbccddeeff" / ".AllBackup" / "20261222"
    dev.mkdir(parents=True)
    for i in range(20):
        (dev / ("photo%02d.jpg" % i)).write_bytes(b"j" * (i + 1))
    idx = MediaIndex(root / "idx.sqlite3")
    total1, removed1 = idx.reindex(root)
    with idx._connect() as conn:
        stamps_before = sorted(row["indexed_at"] for row in conn.execute("SELECT indexed_at FROM files"))
    total2, removed2 = idx.reindex(root)
    with idx._connect() as conn:
        stamps_after = sorted(row["indexed_at"] for row in conn.execute("SELECT indexed_at FROM files"))
    assert (total1, removed1) == (20, 0) and (total2, removed2) == (20, 0)
    assert stamps_before == stamps_after, "未变更文件不应有 DB 写入（indexed_at 应原样）"
    # 新增/删除都收敛
    (dev / "new.png").write_bytes(b"n")
    (dev / "photo00.jpg").unlink()
    total3, removed3 = idx.reindex(root)
    assert (total3, removed3) == (20, 1), (total3, removed3)
    print("test_incremental_reindex OK（零churn/新增删除收敛）")


def test_thumbnail_cache_prune():
    root = temp_root()
    server = MediaServer("127.0.0.1", 49561, root / "secret", root / "cache",
                          resolver=lambda *a: None)
    try:
        server.cache_limit = 100 * 1024  # 100KB 测试限额
        for i in range(5):
            item = server.cache / ("thumb%d.jpg" % i)
            item.write_bytes(b"x" * 30 * 1024)
            os.utime(item, (time.time() + i, time.time() + i))
        server._prune_cache()
        files = sorted(p.name for p in server.cache.iterdir() if p.is_file())
        total = sum(p.stat().st_size for p in server.cache.iterdir() if p.is_file())
        assert "thumb0.jpg" not in files, "最旧的应被清掉: %s" % files
        assert total <= server.cache_limit + 30 * 1024, total
        assert server.cache_pruned_files >= 1
        print("test_thumbnail_cache_prune OK（LRU 清理到限额内: %d 文件 %dKB）" % (len(files), total // 1024))
    finally:
        server.close()


def storage_stub(root, device_id="aabbccddeeff"):
    """ManagedStorage.__new__ 绕过 smbclient 探活，只填 _storage_path 需要的字段。"""
    obj = managed_storage.ManagedStorage.__new__(managed_storage.ManagedStorage)
    obj.root = Path(root)
    obj.directory = obj.root.name
    obj.dfs_root = "/XiaomiStorage/" + obj.root.name
    return obj


def test_restore_task_lifecycle():
    root = temp_root()
    device = "aabbccddeeff"
    device_dir = root / "guicang-devices" / ("MyPhone--" + device)
    snapshot = device_dir / ".AllBackup" / "20261222_090000"
    (snapshot / "Camera").mkdir(parents=True)
    (snapshot / "Camera" / "IMG.jpg").write_bytes(b"img")
    (snapshot / "Music").mkdir()
    (snapshot / "Music" / "a.mp3").write_bytes(b"mp3")
    smb = storage_stub(root)

    task = restore_tasks.start(root, device, snapshot)
    assert restore_tasks.read_active(root)["sourceDeviceId"] == device
    # 手机视角（恢复期 path_info 返回恢复树作为根）：
    # dfs_root + '/.guicang-restore/<dev>/<task>/Camera/IMG.jpg' 应映射进镜像。
    restore_rel = ".guicang-restore/%s/%s" % (device, task)
    phone_path = "%s/%s/Camera/IMG.jpg" % (smb.dfs_root, restore_rel)
    mapped = smb.local_path(phone_path, device_id=device)  # _storage_path 的 Path 视图
    assert mapped.is_file() and mapped.name == "IMG.jpg", mapped
    # 恢复期手机的旧根路径应被拒（scope=restore），改用恢复树路径
    music = smb.local_path("%s/%s/Music/a.mp3" % (smb.dfs_root, restore_rel), device_id=device)
    assert music.is_file()
    # 镜像叶子必须是硬链接（同 inode；软链会被 _storage_path 零符号链接不变式拒绝）
    assert os.path.samefile(mapped, snapshot / "Camera" / "IMG.jpg")
    assert mapped.stat().st_nlink >= 2
    removed = restore_tasks.stop(root, device)
    assert removed == task
    assert restore_tasks.read_active(root) is None
    assert not (root / ".guicang-restore" / device / task).exists()
    # 停止后恢复树路径重新被拒（回到日常备份视图）
    try:
        smb.local_path(phone_path, device_id=device)
        raise AssertionError("恢复已停止，越界路径应被拒")
    except ValueError:
        pass
    print("test_restore_task_lifecycle OK（物化→映射→清理→视图还原）")


def test_restore_traversal_guard():
    root = temp_root()
    device = "aabbccddeeff"
    snapshot = root / "guicang-devices" / ("P--" + device) / ".AllBackup" / "20261222"
    snapshot.mkdir(parents=True)
    task = restore_tasks.start(root, device, snapshot)
    smb = storage_stub(root)
    restore_rel = ".guicang-restore/%s/%s" % (device, task)
    # 越界：恢复树外的设备路径（恢复期手机的旧根路径）
    outside = "%s/guicang-devices/P--%s/.AllBackup/x" % (smb.dfs_root, device)
    try:
        smb.local_path(outside, device_id=device)
        raise AssertionError("恢复期设备旧根路径应被拒（scope=restore）")
    except ValueError:
        pass
    restore_tasks.stop(root, device)
    print("test_restore_traversal_guard OK")


def test_listener_registration():
    from media_service import MediaProvider
    root = temp_root()
    smb = FakeSmb(root)
    service = SimpleNamespace(server=SimpleNamespace(host="127.0.0.1", port=49999),
                              index=None, request_reindex=lambda **k: True)
    provider = MediaProvider(smb, "aabbccddeeff", service)
    rpc = DfsRpcService("SERVER01",
                         SambaUserInfo("u", "p", 1445, "XiaomiStorage", ("XiaomiStorage",)),
                         lambda peer: [PathInfo(20, "XiaomiStorage", smb.dfs_root, 1, 1)],
                         expected_peer_device_id="AABBCCDD", media_provider=provider)
    spec = {"packageName": "com.milink.service", "name": "DistributedFile",
            "handleName": "media_listener@123"}
    request = json.dumps({"jsonrpc": "2.0", "id": 1,
                          "method": "distributedfile.registerAndroidMediaListener",
                          "params": ["AABBCCDD", spec]}).encode()
    replies = [decode_npacket(w) for w in rpc.handle_npacket(encode_npacket(request))]
    payload = json.loads(replies[0].payload)
    assert payload["result"] == 0, payload
    assert provider.listener == spec, provider.listener
    print("test_listener_registration OK（句柄已登记，推送待真机捕获后接）")


def test_ensure_storage_config():
    try:
        sys.path.insert(0, str(HERE.parent / "app" / "server"))
        import console
    except Exception as error:  # NAS 专用依赖缺失时跳过（Windows 常见）
        print("test_ensure_storage_config SKIP（console 导入失败: %s）" % type(error).__name__)
        return
    import subprocess as _subprocess
    import shutil as _shutil
    tmp = temp_root()
    os.environ["TRIM_PKGVAR"] = str(tmp)
    os.environ["LYRA_STORAGE_LOCAL_ROOT"] = str(tmp / "backups")
    # 已存在 → 跳过且不调子进程
    (tmp / "lyra-storage.json").write_text("{}", encoding="utf-8")
    ok, warning = console.ensure_storage_config({"userId": "1000123456"})
    assert ok and warning == ""
    (tmp / "lyra-storage.json").unlink()
    # uid 回退：identity 文件缺失时用登录 userId
    calls = []
    original = console.subprocess.run
    console.subprocess.run = lambda argv, **k: calls.append(argv) or SimpleNamespace(returncode=0, stdout="", stderr="")
    try:
        ok, warning = console.ensure_storage_config({"userId": "1000123456"})
        assert ok, warning
        assert calls and "--uid" in calls[-1] and "1000123456" in calls[-1]
        # 环境变量缺失 + 无澎湃配置 → 明确警告而不是猜目录
        os.environ.pop("LYRA_STORAGE_LOCAL_ROOT")
        ok, warning = console.ensure_storage_config({"userId": "1000123456"})
        assert not ok and warning == "storage_local_root_unset", (ok, warning)
    finally:
        console.subprocess.run = original
    print("test_ensure_storage_config OK（已存在跳过/uid回退/localRoot缺失警告）")


def main():
    test_md5_cache_hit_and_invalidation()
    test_incremental_reindex()
    test_thumbnail_cache_prune()
    test_restore_task_lifecycle()
    test_restore_traversal_guard()
    test_listener_registration()
    test_ensure_storage_config()
    print("ALL REGRESSION TESTS PASSED")


if __name__ == "__main__":
    main()
