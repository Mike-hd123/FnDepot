#!/usr/bin/env python3
"""监控管理子服务：go2rtc 拉流 + ffmpeg 分段录制 + 保留清理。

职责（单进程守护，被 tools/lyra-camera.sh 启停）：
  1. 汇总所有 fnOS 用户 users/<uid>/camera.json 里的「启用 + 有视频源」镜头，
     生成 go2rtc.yaml（streams 段 + xiaomi 账号段，令牌取自应用已登录的小米账号），
     配置变化时重启 go2rtc。
  2. 每个镜头一个 ffmpeg，从 127.0.0.1:8554 拉流分段写成
     <存储根>/<设备MAC或摄像头ID>/[<镜头名>]/<日期>/<时分秒>.mp4。
  3. 清晰度：按设置的清晰度取；高于摄像头能力时按摄像头最高清晰度（不放大）。
  4. 按「循环天数」删过期文件；按「占用上限」执行覆盖最早录像 / 停止录像。
  5. 把 go2rtc 与每个录制进程的状态写到 camera/status.json 供控制台读取。

所有子进程都在本进程的管理下，退出时统一回收（PID 记在 camera/*.pid）。
"""
import json
import os
import signal
import subprocess
import sys
import time
import urllib.request

VAR_DIR = os.environ.get("VAR_DIR") or "/var/apps/mike-hyper/var"
APP_DIR = os.environ.get("TRIM_APPDEST") or os.environ.get("APP_DIR") or "/usr/local/apps/@appcenter/mike-hyper"
LOG_DIR = os.environ.get("MH_LOG_DIR") or os.path.join(VAR_DIR, "logs")
STATE_DIR = os.path.join(VAR_DIR, "camera")
_g2 = os.path.join(APP_DIR, "bin", "go2rtc")
if not os.path.isfile(_g2):
    _g2 = os.path.join(APP_DIR, "app", "bin", "go2rtc")
GO2RTC_BIN = _g2
GO2RTC_YAML = os.path.join(STATE_DIR, "go2rtc.yaml")
STATUS_JSON = os.path.join(STATE_DIR, "status.json")
GO2RTC_API = "http://127.0.0.1:1984"
GO2RTC_RTSP = "rtsp://127.0.0.1:8554"
# 分段时长：3 分钟一段（原 10 分钟太长）。
# 注意：不要加 -reset_timestamps 1 —— 与小米摄像头 Opus 音轨一起用时，
# 段复用器在 3 秒左右会把音频 dts 回退（147840 >= 576），muxer 报
# "non monotonically increasing dts"（code -22 / 234）直接退出，录像循环崩溃。
SEGMENT_SECONDS = 180
LOOP_SECONDS = 5
CLEAN_EVERY = 30

os.makedirs(STATE_DIR, exist_ok=True)
os.makedirs(LOG_DIR, exist_ok=True)
for _cand in (os.path.join(APP_DIR, "server"), os.path.join(APP_DIR, "app", "server")):
    if os.path.isdir(_cand) and _cand not in sys.path:
        sys.path.insert(0, _cand)
        break
os.environ.setdefault("VAR_DIR", VAR_DIR)

import camera_store  # noqa: E402

LOG_PATH = os.path.join(LOG_DIR, "camera.log")


def log(msg):
    try:
        with open(LOG_PATH, "a", encoding="utf-8") as fh:
            fh.write("[%s] %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg))
    except OSError:
        pass


def _yaml_quote(s):
    return "'" + str(s).replace("'", "''") + "'"


def _api_streams():
    try:
        with urllib.request.urlopen(GO2RTC_API + "/api/streams", timeout=2) as r:
            return json.load(r)
    except Exception:
        return None


def _stream_ready(api, name):
    if not api:
        return False
    row = api.get(name) or {}
    for p in row.get("producers") or []:
        if p.get("receivers"):
            return True
    return False


def probe_height(url):
    """探测源视频高度；失败返回 0（调用方按「不转码」处理）。"""
    try:
        r = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0",
             "-show_entries", "stream=height", "-of", "csv=p=0",
             "-rtsp_transport", "tcp", url],
            capture_output=True, text=True, timeout=25)
        line = (r.stdout or "").strip().splitlines()[0] if (r.stdout or "").strip() else ""
        return int(float(line)) if line else 0
    except Exception:
        return 0


# ── 配置汇总 ─────────────────────────────────────────────────────────────

def load_all_users():
    """返回 [(uid, state)]，只读 users/<数字>/camera.json。"""
    out = []
    users_dir = os.path.join(VAR_DIR, "users")
    try:
        names = sorted(os.listdir(users_dir))
    except OSError:
        return out
    for name in names:
        if not name.isdigit():
            continue
        try:
            out.append((name, camera_store.load(name)))
        except Exception as exc:  # 单个用户配置坏了不能拖垮整个守护进程
            log("WARN 读取用户 %s 配置失败: %s" % (name, exc))
    return out


def desired_specs():
    """所有应录制的镜头：{key: spec}。"""
    specs = {}
    if not global_enabled():
        return specs
    for uid, state in load_all_users():
        if not state.get("enabled", True):
            continue
        root = state.get("storageRoot") or ""
        if not camera_store.valid_root(root):
            continue
        for cam in state.get("cameras") or []:
            if not cam.get("enabled"):
                continue
            manual_src = (cam.get("source") or "").strip()
            manual_only = bool(manual_src and not (cam.get("did") or "").strip())
            for idx, lens in enumerate(cam.get("lenses") or []):
                if not lens.get("enabled"):
                    continue
                # 手动 RTSP 只支持单镜头（每路源独立）；旧配置有多镜头时只录第一个，避免重复录同一画面
                if manual_only and idx > 0:
                    continue
                src = manual_src
                if not src:
                    src = xiaomi_source(cam, lens)
                if not src or not camera_store.valid_source(src):
                    continue
                key = "%s:%s:%s" % (uid, cam.get("id"), lens.get("id"))
                q = lens.get("quality") or cam.get("quality") or state.get("quality") or "original"
                days = int(lens.get("days") or cam.get("days") or state.get("days") or camera_store.DEFAULT_DAYS)
                specs[key] = {
                    "key": key,
                    "uid": uid,
                    "camera": cam.get("id"),
                    "cameraName": cam.get("name"),
                    "lens": lens.get("id"),
                    "lensName": lens.get("name"),
                    "source": src,
                    "stream": "u%s-%s-%s" % (uid, cam.get("id"), lens.get("id")),
                    "dir": camera_store.camera_dir(root, cam),
                    "lensSub": camera_store.lens_subdir(cam, lens),
                    "days": days,
                    "quality": q,
                    "height": (camera_store.QUALITIES.get(q) or {}).get("height", 0),
                    "quotaGB": int(lens.get("quotaGB") or 0),
                    "onLimit": lens.get("onLimit") or "overwrite",
                }
    return specs


def global_enabled():
    """监控管理功能开关（设置页）：关掉后不录制。"""
    try:
        with open(os.path.join(STATE_DIR, "enabled.json"), encoding="utf-8") as fh:
            return bool(json.load(fh).get("enabled", True))
    except (OSError, ValueError):
        return True


def xiaomi_source(cam, lens):
    """小米摄像头 → go2rtc 的 xiaomi:// 源（channel 只在双摄填写时带）。"""
    did = (cam.get("did") or "").strip()
    acc = (cam.get("accountId") or "").strip()
    ip = (cam.get("ip") or "").strip()
    model = (cam.get("model") or "").strip()
    if not (did and acc and ip and model):
        return ""
    region = (cam.get("region") or "cn").strip() or "cn"
    url = "xiaomi://%s:%s@%s?did=%s&model=%s" % (acc, region, ip, did, model)
    ch = (lens.get("channel") or "").strip()
    if ch:
        url += "&channel=%s" % ch
    return url


def load_xiaomi_tokens():
    """已登录的小米账号令牌（应用凭证目录），只给 go2rtc 的 xiaomi 段用。"""
    out = {}
    d = os.path.join(VAR_DIR, "xiaomi-credentials")
    try:
        names = os.listdir(d)
    except OSError:
        return out
    for name in names:
        if not name.endswith(".json"):
            continue
        try:
            with open(os.path.join(d, name), encoding="utf-8") as fh:
                j = json.load(fh)
        except (OSError, ValueError):
            continue
        uid = str(j.get("userId") or "").strip()
        pt = str(j.get("passToken") or "").strip()
        if uid.isdigit() and pt:
            out[uid] = pt
    return out


def build_yaml(specs, accounts):
    lines = [
        "log:",
        "  level: info",
        "api:",
        '  listen: "127.0.0.1:1984"',
        "rtsp:",
        '  listen: "127.0.0.1:8554"',
        "webrtc:",
        '  listen: "127.0.0.1:18554"',
        "streams:",
    ]
    if specs:
        for key in sorted(specs):
            sp = specs[key]
            lines.append("  %s: %s" % (sp["stream"], _yaml_quote(sp["source"])))
    else:
        lines.append("  {}")
    if accounts:
        lines.append("xiaomi:")
        for uid in sorted(accounts):
            lines.append("  %s: %s" % (uid, _yaml_quote(accounts[uid])))
    return "\n".join(lines) + "\n"


# ── 进程管理 ─────────────────────────────────────────────────────────────

class Supervisor:
    def __init__(self):
        self.go2rtc = None          # Popen
        self.go2rtc_hash = ""
        self.procs = {}             # key -> {"p": Popen, "started": ts, "error": str, "next": ts}
        self.stopped = {}           # key -> 原因（配额停止）
        self.last_clean = 0
        self.log_fh = None

    # -- go2rtc --
    def _open_log(self):
        if self.log_fh is None:
            self.log_fh = open(os.path.join(LOG_DIR, "go2rtc.log"), "a", encoding="utf-8")
        return self.log_fh

    def stop_go2rtc(self):
        if self.go2rtc and self.go2rtc.poll() is None:
            try:
                self.go2rtc.terminate()
                self.go2rtc.wait(timeout=5)
            except Exception:
                try:
                    self.go2rtc.kill()
                except Exception:
                    pass
        self.go2rtc = None

    def start_go2rtc(self):
        if not (os.path.isfile(GO2RTC_BIN) and os.access(GO2RTC_BIN, os.X_OK)):
            log("ERROR 找不到可执行的 go2rtc：%s" % GO2RTC_BIN)
            return False
        try:
            self.go2rtc = subprocess.Popen(
                [GO2RTC_BIN, "-c", GO2RTC_YAML],
                stdout=self._open_log(), stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL, start_new_session=True)
        except OSError as exc:
            log("ERROR 启动 go2rtc 失败: %s" % exc)
            return False
        for _ in range(30):
            if self.go2rtc.poll() is not None:
                log("ERROR go2rtc 启动后立即退出（看 go2rtc.log）")
                return False
            if _api_streams() is not None:
                log("go2rtc 已启动 pid=%d" % self.go2rtc.pid)
                return True
            time.sleep(0.3)
        log("WARN go2rtc 5 秒内 API 未就绪")
        return True

    def ensure_go2rtc(self, specs, accounts):
        if not specs:
            # 一个镜头都没有时不该拉起 go2rtc：白占 1984/8554/18554 三个本地端口。
            # 2026-12-31：全局开关已关、镜头数为 0，它照样常驻。
            self.go2rtc_hash = ""
            self.stop_go2rtc()
            return
        text = build_yaml(specs, accounts)
        digest = str(abs(hash(text)))
        try:
            cur = open(GO2RTC_YAML, encoding="utf-8").read()
        except OSError:
            cur = None
        if cur != text:
            with open(GO2RTC_YAML, "w", encoding="utf-8") as fh:
                fh.write(text)
            os.chmod(GO2RTC_YAML, 0o600)
            log("go2rtc.yaml 已更新（%d 路流）" % len(specs))
        if self.go2rtc is None or self.go2rtc.poll() is not None or digest != self.go2rtc_hash:
            self.stop_go2rtc()
            self.start_go2rtc()
            self.go2rtc_hash = digest
            # go2rtc 重启后旧录制连接全断，清掉进程表让下面重新拉起
            self.kill_all_recorders()

    # -- recorders --
    def kill_all_recorders(self):
        for key, row in list(self.procs.items()):
            self._kill(row.get("p"))
        self.procs.clear()

    @staticmethod
    def _kill(p):
        if p is None:
            return
        try:
            if p.poll() is None:
                p.terminate()
                try:
                    p.wait(timeout=3)
                except Exception:
                    p.kill()
        except Exception:
            pass

    def start_recorder(self, sp):
        try:
            os.makedirs(sp["dir"], exist_ok=True)
        except OSError as exc:
            log("ERROR 无法创建目录 %s: %s" % (sp["dir"], exc))
            return None
        # 分段文件名带日期子目录，ffmpeg 的 segment 复用器不会自动建目录，
        # 这里把今天和明天都建好（跨零点时不用重启 ffmpeg）。
        # 目录顺序：<存储根>/<设备MAC>/<镜头(多镜头时)>/<日期>/<时间>.mp4
        lens_sub = sp.get("lensSub") or ""
        base = os.path.join(sp["dir"], lens_sub) if lens_sub else sp["dir"]
        try:
            os.makedirs(base, exist_ok=True)
        except OSError as exc:
            log("ERROR 无法创建目录 %s: %s" % (base, exc))
            return None
        for off in (0, 86400):
            day = time.strftime("%Y%m%d", time.localtime(time.time() + off))
            try:
                os.makedirs(os.path.join(base, day), exist_ok=True)
            except OSError:
                pass
        out_pattern = os.path.join(base, "%Y%m%d", "%H%M%S.mp4")
        url = "%s/%s" % (GO2RTC_RTSP, sp["stream"])
        target = int(sp.get("height") or 0)
        # 清晰度：高于摄像头能力时按摄像头最高取（不放大）；能直接复制就不转码。
        src_h = probe_height(url) if target else 0
        transcode = bool(target and src_h and src_h > target)
        if transcode:
            log("INFO %s 清晰度 %s：源 %dp → 目标 %dp，转码录制" % (
                sp["key"], sp.get("quality"), src_h, target))
            codec = ["-vf", "scale=-2:%d" % target, "-c:v", "libx264",
                     "-preset", "veryfast", "-crf", "23", "-c:a", "aac"]
        else:
            codec = ["-c", "copy"]
        cmd = [
            "ffmpeg", "-hide_banner", "-loglevel", "warning",
            "-rtsp_transport", "tcp", "-i", url,
            *codec, "-f", "segment",
            "-segment_time", str(SEGMENT_SECONDS),
            "-strftime", "1",
            out_pattern,
        ]
        try:
            fh = open(os.path.join(LOG_DIR, "camera-ffmpeg.log"), "a", encoding="utf-8")
            p = subprocess.Popen(cmd, stdout=fh, stderr=subprocess.STDOUT,
                                 stdin=subprocess.DEVNULL, start_new_session=True)
            fh.close()
        except OSError as exc:
            log("ERROR 启动录制失败 %s: %s" % (sp["key"], exc))
            return None
        log("开始录制 %s -> %s (pid=%d)" % (sp["key"], sp["dir"], p.pid))
        return p

    # -- 清理 --
    def clean(self, specs):
        for sp in specs.values():
            self._clean_dir(sp)

    @staticmethod
    def _iter_files(base, lens_sub=""):
        out = []
        start = os.path.join(base, lens_sub) if lens_sub else base
        if not os.path.isdir(start):
            return out
        for dirpath, _dirs, files in os.walk(start):
            for fn in files:
                full = os.path.join(dirpath, fn)
                try:
                    st = os.stat(full)
                except OSError:
                    continue
                out.append((st.st_mtime, st.st_size, full))
        out.sort()
        return out

    def _clean_dir(self, sp):
        base = sp["dir"]
        if not os.path.isdir(base):
            return
        sub = sp.get("lensSub") or ""
        files = self._iter_files(base, sub)
        cutoff = time.time() - sp["days"] * 86400
        for mtime, _size, full in files:
            if mtime < cutoff:
                try:
                    os.unlink(full)
                except OSError:
                    pass
        if sp["quotaGB"] > 0:
            limit = sp["quotaGB"] * 1024 * 1024 * 1024
            total = sum(size for _m, size, _f in self._iter_files(base, sub))
            if total > limit and sp["onLimit"] == "overwrite":
                for _m, size, full in self._iter_files(base, sub):
                    if total <= int(limit * 0.9):
                        break
                    try:
                        os.unlink(full)
                        total -= size
                    except OSError:
                        pass

    def quota_stop(self, sp):
        """配额已满且策略是「停止录像」时返回 True。"""
        if sp["quotaGB"] <= 0 or sp["onLimit"] != "stop":
            return False
        if not os.path.isdir(sp["dir"]):
            return False
        total = sum(size for _m, size, _f in self._iter_files(sp["dir"], sp.get("lensSub") or ""))
        return total >= sp["quotaGB"] * 1024 * 1024 * 1024 * 0.98

    # -- 主循环 --
    def reconcile(self):
        specs = desired_specs()
        accounts = load_xiaomi_tokens()
        self.ensure_go2rtc(specs, accounts)

        # 回收已退出的录制进程
        for key, row in list(self.procs.items()):
            p = row.get("p")
            if p is not None and p.poll() is not None:
                code = p.returncode
                row["error"] = "录制进程退出（code=%s），%ds 后重试" % (code, 10)
                row["next"] = time.time() + 10
                row["p"] = None
                log("WARN %s 录制进程退出 code=%s" % (key, code))

        if self.go2rtc is None or self.go2rtc.poll() is not None:
            # go2rtc 没起来时不要反复拉起 ffmpeg（只会刷错误日志），等下一轮
            self.write_status(specs)
            return

        now = time.time()
        for key, sp in specs.items():
            row = self.procs.get(key)
            if row and row.get("p") is not None:
                # 运行中的录制也要判配额：达到上限且策略为「停止录像」时立刻停掉
                # （以前只在下一次拉起前判，正在录的进程永远停不下来）
                if self.quota_stop(sp):
                    if not self.stopped.get(key):
                        log("INFO %s 达到占用上限且策略为停止录像，停止录制" % key)
                    self._kill(row.get("p"))
                    row["p"] = None
                    row["error"] = "达到占用上限，已停止录像"
                    row["next"] = time.time() + 10
                    self.stopped[key] = True
                continue
            if row and row.get("next", 0) > now:
                continue
            if self.quota_stop(sp):
                if not self.stopped.get(key):
                    log("INFO %s 达到占用上限且策略为停止录像" % key)
                    self.stopped[key] = True
                continue
            if self.stopped.pop(key, None):
                log("INFO %s 空间已释放，恢复录像" % key)
            p = self.start_recorder(sp)
            if p is None:
                self.procs[key] = {"p": None, "started": 0, "error": "启动失败", "next": now + 10}
                continue
            self.procs[key] = {"p": p, "started": now, "error": "", "next": 0}
            self.stopped.pop(key, None)

        # 停掉不再需要的录制
        for key, row in list(self.procs.items()):
            if key not in specs:
                self._kill(row.get("p"))
                self.procs.pop(key, None)
                self.stopped.pop(key, None)
                log("停止录制 %s（配置已删除或停用）" % key)

        if now - self.last_clean >= CLEAN_EVERY:
            self.last_clean = now
            try:
                self.clean(specs)
            except Exception as exc:
                log("WARN 清理失败: %s" % exc)

        self.write_status(specs)

    def write_status(self, specs):
        api = _api_streams()
        streams = {}
        for key, sp in specs.items():
            streams[sp["stream"]] = {"ready": _stream_ready(api, sp["stream"])}
        rec = {}
        for key, row in self.procs.items():
            p = row.get("p")
            rec[key] = {
                "running": bool(p is not None and p.poll() is None),
                "pid": p.pid if p is not None else 0,
                "started": row.get("started", 0),
                "error": row.get("error", ""),
                "stopped": bool(self.stopped.get(key)),
            }
        for key in specs:
            rec.setdefault(key, {"running": False, "pid": 0, "started": 0, "error": "", "stopped": False})
        try:
            st = os.statvfs(VAR_DIR)
            disk = {"free": st.f_bavail * st.f_frsize, "total": st.f_blocks * st.f_frsize}
        except OSError:
            disk = {"free": 0, "total": 0}
        data = {
            "updated": int(time.time()),
            "go2rtc": {
                "running": bool(self.go2rtc is not None and self.go2rtc.poll() is None),
                "pid": self.go2rtc.pid if self.go2rtc is not None else 0,
                "streams": streams,
            },
            "recorders": rec,
            "disk": disk,
        }
        tmp = STATUS_JSON + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(data, fh, ensure_ascii=False)
            os.replace(tmp, STATUS_JSON)
        except OSError as exc:
            log("WARN 写状态失败: %s" % exc)

    def shutdown(self, *_a):
        log("收到退出信号，回收子进程")
        self.stop_go2rtc()
        self.kill_all_recorders()
        sys.exit(0)


def cleanup_stale():
    """启动前清掉上一次异常退出遗留的 go2rtc / ffmpeg（否则端口被占、录制成双份）。"""
    mine = os.getuid()
    killed = []
    try:
        pids = [d for d in os.listdir("/proc") if d.isdigit()]
    except OSError:
        return killed
    for pid in pids:
        try:
            with open("/proc/%s/status" % pid, encoding="utf-8", errors="replace") as fh:
                owner = -1
                for line in fh:
                    if line.startswith("Uid:"):
                        owner = int(line.split()[1])
                        break
            if owner != mine:
                continue
            with open("/proc/%s/cmdline" % pid, "rb") as fh:
                cmd = fh.read().replace(b"\0", b" ").decode("utf-8", "replace")
        except (OSError, ValueError):
            continue
        if pid == str(os.getpid()):
            continue
        if (GO2RTC_YAML in cmd and "go2rtc" in cmd) or ("rtsp://127.0.0.1:8554/" in cmd and "ffmpeg" in cmd):
            try:
                os.kill(int(pid), signal.SIGTERM)
                killed.append(int(pid))
            except OSError:
                pass
    if killed:
        log("启动前清理遗留进程: %s" % killed)
    return killed


def main():
    once = "--once" in sys.argv
    cleanup_stale()
    sup = Supervisor()
    signal.signal(signal.SIGTERM, sup.shutdown)
    signal.signal(signal.SIGINT, sup.shutdown)
    with open(os.path.join(STATE_DIR, "agent.pid"), "w") as fh:
        fh.write(str(os.getpid()))
    log("camera agent 启动 pid=%d var=%s" % (os.getpid(), VAR_DIR))
    while True:
        try:
            sup.reconcile()
        except Exception as exc:
            log("ERROR reconcile 异常: %s" % exc)
        if once:
            break
        time.sleep(LOOP_SECONDS)


if __name__ == "__main__":
    main()
