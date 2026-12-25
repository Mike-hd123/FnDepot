# miplay_core — 妙播最小接收内核

只做三件事：**接收妙播音源 → 本机声卡播放 → 推给 N 台米家音箱同时播放**。
不携带 AirPlay / DLNA / 网页控制台 / 多房间组控 / 任何授权判定逻辑。
本目录是**独立源码模块**，不改 `app/server/console.py`、不改运行时、不参与打包；
现有 `mixplay.cli serve` 保持原样，直到控制台显式切换到本模块。

## 目录与模块清单

| 文件 | 职责 |
|---|---|
| `config.py` | JSON + 环境变量配置；PCM 格式 44.1 kHz / s16le / 2ch；目标音箱清单 |
| `receiver.py` | 启动/停止外部 Rust `miplay-bridge`，本地 TCP 收 PCM，解析 stdout JSON 事件；稳定设备身份 |
| `fanout.py` | 字节环形缓冲（绝对游标）+ 多消费者；慢消费者只读到最新一段，不阻塞生产者和其他消费者 |
| `sinks.py` | `AlsaSink`（aplay 本机声卡）、`FileSink`（raw PCM 落盘）、`MockSink`（自测/音箱替身） |
| `stream.py` | 标准库 HTTP 分块 WAV 出口：`/stream/live.wav`、`/stream/<did>/live.wav` |
| `xiaomi.py` | 直接调用已安装的 `miservice`（`MiAccount` + `MiNAService`）：设备列表 / 推流 URL / 音量 |
| `cli.py` | `status` / `selftest` / `mock` / `serve` / `devices` 五个子命令 |
| `tests/test_fanout.py` | 环形缓冲与消费者隔离单测 |

## 数据流

```
手机 HyperOS 妙播  ──(妙播私有发现/握手/加密)──>  bin/miplay-rust-bridge (自研 Rust 进程)
                                                     │ --pcm-host/--pcm-port
                                                     ▼ TCP PCM 44.1k/16bit/2ch
                                          receiver.py ── on_audio_frame(bytes)
                                                     ▼
                                             fanout.RingBuffer
                         ┌───────────────────────────┼──────────────────────────┐
                         ▼                           ▼                          ▼
                 AlsaSink (aplay)          StreamServer → WAV/chunked    MockSink / FileSink
                 本机声卡 1 路              音箱各自 GET /stream/<did>/live.wav
                                                     │
                                          xiaomi.py: play_by_url(deviceID, url)
```

每个 HTTP 连接就是一个独立 fanout 订阅。慢音箱的游标落后时只丢弃已被覆盖的旧字节，
不会阻塞手机推流、本机声卡或其他音箱。环形缓冲默认 2 秒，由 `ring_seconds` 配置。

## 复用与自实现

| 项目 | 处理方式 |
|---|---|
| 妙播发现、握手、加密、SDK 协议 | **由包内自研 `bin/miplay-rust-bridge` 承担**（源码在 `src/continuity-runtime-linux`），本模块不内嵌协议实现 |
| 接收端身份（idm/lyra/media） | 按原语义自己实现：首次生成、之后从 `miplay_identity.json` 复用，避免手机端路由失效 |
| PCM 分发 / 延迟吸收 | 自己实现的最小环形缓冲与订阅游标；不引入完整 `AudioHub` 及其组控/授权路径 |
| 本机播放 | `aplay -D <device> -q -t raw -f cd -`，启动前做零字节打开探针 |
| 小米云端 | **复用已安装的 `miservice`**，只包装登录/设备列表/推流/音量四个动作；不复制其封装层或完整控制实现 |
| AirPlay / DLNA / Web 控制台 | 不带入，由 `app/server/console.py` 现有能力继续提供 |

本模块**没有任何 Pro/授权判定、分组控制代码或相关文件**；多路同时输出是无条件的本地能力。

## 配置（无密钥落盘示例）

JSON 文件路径由 `MIKE_MIPLAY_CONFIG` 或命令行 `--config` 指定。示例（**不要**把真实 cookie 写进仓库）：

```json
{
  "host": "0.0.0.0",
  "device_name": "mike-hyper",
  "bridge_bin": "",
  "pcm_port": 0,
  "ring_seconds": 2.0,
  "alsa_enabled": true,
  "alsa_device": "default",
  "stream_bind_host": "",            // 留空 = 自动探测本机 LAN 地址，不要写 0.0.0.0
  "stream_bind_port": 18821,
  "stream_advertise_host": "<LAN_IP>",
  "targets": [
    {"did": "<miotDID>", "device_id": "<deviceID>", "name": "客厅小爱", "enabled": true}
  ]
}
```

小米登录沿用现有 token store（默认 `~/.miplay_core/.mi.token`）或 `xiaomi_cookie`
（环境变量 `MIKE_MIPLAY_XIAOMI_COOKIE`）。`bridge_bin` 可用环境变量
`MIKE_MIPLAY_BRIDGE_BIN` 覆盖；否则自动查找 PATH 与应用内 `.venv/.../mixplay/bin/miplay-bridge`。
`did` 来自云端设备列表的 `miotDID`，`device_id` 是 `deviceID`，两者不同，不要混用。
注意：Rust bridge 固定绑定控制端口 **8899**，与现役 `mixplay.cli serve` 同时启动会冲突；
切换前必须先停掉旧服务。

## 集成契约（console.py 以后怎么调）

`console.py` **当前不需要改动**。未来切换时建议只加一层薄适配：

```python
# 1) 进程启动时构造一次，配置来自现有 config.json（字段名保持一致）
from miplay_core.config import load_config
from miplay_core.fanout import build_fanout
from miplay_core.receiver import MiPlayReceiver
from miplay_core.sinks import AlsaSink
from miplay_core.stream import StreamServer

cfg = load_config("/var/apps/mike-hyper/shares/mike-hyper/mixplay/config/miplay_core.json")
fanout = build_fanout(cfg)
fanout.add_sink("local", AlsaSink(device=cfg.alsa_device))
stream = StreamServer(cfg, fanout)          # stream.start() / stream.stop()
receiver = MiPlayReceiver(cfg, on_audio_frame=fanout.publish)  # await start()/stop()

# 2) 现有 /api/miplay/audio-device 仍可继续写 config.json 的 local_speaker.device；
#    适配层把它映射到 cfg.alsa_device 即可，现有 UI 不动。

# 3) 音箱 URL 由 cfg.stream_url(did) 生成；xiaomi.XiaomiController(cfg).fanout() 推送。
#    状态查询可直接返回 receiver.state() + fanout.stats() + cfg.safe_summary()。
```

契约要点：PCM 入口只有 `on_audio_frame(bytes)`；所有输出都通过 `fanout.add_sink()`；
停止顺序固定为 `receiver.stop() → stream.stop() → fanout.close()`。所有回调都在专用线程/任务中，
控制台不要在这些回调里做阻塞 HTTP 调用。

## 运行与验证命令

在 `/vol2/1000/workspace/FnDepot/mike-hyper` 下执行：

```bash
# 语法编译（只检查本模块）
python3 -m py_compile app/miplay_core/*.py app/miplay_core/tests/*.py

# 单测（环形缓冲 + 慢消费者隔离 + 故障 sink 隔离）
PYTHONPATH=app python3 -m unittest discover -s app/miplay_core/tests -v

# 无设备自测（合成 PCM，验证快/慢消费者互不阻塞）
PYTHONPATH=app python3 -m miplay_core.cli selftest

# 多路 mock 自测（3 路 mock + 可选落盘）
PYTHONPATH=app python3 -m miplay_core.cli mock --sinks 3 --seconds 5 \
  --record /tmp/miplay-demo.raw

# 本机声卡单路（合成音，Ctrl-C 停止）
PYTHONPATH=app python3 -m miplay_core.cli mock --sinks 0 --alsa default --seconds 10

# 真实妙播接收 + 本机声卡 + WAV 出口
PYTHONPATH=/vol2/@appcenter/mike-hyper/mixplay/.venv/lib/python3.12/site-packages:app \
  python3 -m miplay_core.cli serve --config /path/to/miplay_core.json

# 配置/二进制快照（不打印密钥）
PYTHONPATH=app python3 -m miplay_core.cli status
```

`serve` 启动后打印实际 `pcm_port` 和 `stream_url`；`Ctrl-C` 会按契约顺序收尾。
`devices` 子命令需要带 `miservice` 的 venv，本地 mock/单测不需要。

## 当前边界 / 还缺什么

- `console.py` 只加了引擎感知的最小状态读取；控制台的声卡/名称/账号配置 API 仍写旧 `config.json`，由映射层在 core 启动时读取。
- WAV 出口是标准 chunked HTTP，真机兼容性需在 NAS 上用一台小爱音箱实测；mock 已验证多消费者行为。
- 音量是云端 API 调用，未做去抖/看门狗；高频拖动音量时请由上层节流。
- bridge 的 8899 端口不可配置，与旧服务互斥；正式切换需安排停机窗口。

## 引擎切换 / 回滚（控制面接线）

切换由环境变量 `MIPLAY_ENGINE` 控制，**默认不设置 = 旧 `mixplay.cli` 引擎**，现役行为不变。

```bash
VAR=/var/apps/mike-hyper/var
MAIN=/var/apps/mike-hyper/cmd/main

# --- 切到最小内核 ---
# 持久化开关写在 $VAR/env（cmd/main 启动时会 set -a 载入）
grep -q '^MIPLAY_ENGINE=' "$VAR/env" \
  && sed -i 's/^MIPLAY_ENGINE=.*/MIPLAY_ENGINE=core/' "$VAR/env" \
  || printf 'MIPLAY_ENGINE=core\n' >> "$VAR/env"
"$MAIN" mixplay-restart       # 先停旧 mixplay.cli，再起 miplay_core.cli

# --- 回滚到旧引擎 ---
sed -i '/^MIPLAY_ENGINE=/d' "$VAR/env"
"$MAIN" mixplay-restart       # 先停内核，再恢复 mixplay.cli

# --- 临时验证（只影响本次命令，不改持久开关）---
MIPLAY_ENGINE=core "$MAIN" mixplay-restart
unset MIPLAY_ENGINE           # 仅当前 shell；持久回滚仍要删 env 里的那行
"$MAIN" mixplay-restart

# 全停（两个引擎的 pid 都清）
"$MAIN" stop
```

- core 模式日志：`$VAR/mixplay-core.log`；PID：`$VAR/mixplay-core.pid`。
- core 配置直接读旧 `MIX_DIR/config/config.json`：设备名 ← `local_speaker.airplay_name`、
  ALSA ← `local_speaker.device`、token store ← 同目录 `.mi.token`、
  targets ← 旧 `targets` / 设备列表 / `group.member_dids`（did 与 deviceID 不硬编码，
  只有 did 时推流前从云端设备列表补齐 deviceID）。旧配置文件本身不被改写。
- 米家音箱推流**只在收到首帧 PCM 之后**发生（`--xiaomi`），启动时不推空流；推送失败重试一次。
- `console.py` 在 core 模式：`/api/status` 多出 `engine=core`；
  `/api/miplay/outputs` 返回本机 + 已配置 targets，且多路播放不再受授权判定限制。
  旧模式的接口结构与行为完全不变。
- 回滚不需要改运行时目录、不需要卸载/重装；只动 `$VAR/env` 一行并重启妙播子服务。
- 隔离验证可用 `MIXPLAY_DATA_DIR=<等价 mixplay 数据根>` 临时改配置根（默认仍是 share/mixplay），
  配合 `TRIM_PKGVAR` / `RECEIVE_DIR` 指向临时目录即可在不碰现役服务的情况下试启停。
