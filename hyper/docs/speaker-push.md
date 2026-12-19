# 音箱推流（MiNA 云端下发 + live.wav）

妙播把音频投到 NAS 之后，除了走本机声卡，还可以让小米音箱自己来拉流。
本文记录这条链路的实现和验证步骤。

## 为什么是这个方案

| 候选路径 | 结论 |
|---|---|
| 局域网 miIO（UDP 54321） | 设备会应答握手（能读到 did），但加密指令一律不响应；新固件 1.56.129 已关闭本地控制 |
| DLNA / AirPlay | 音箱不支持（SSDP 全测无 MediaRenderer） |
| 妙播协议直接推流 | 控制帧 cmd 41 是对 per-session 挑战值的签名，未反推出算法 |
| HA 的 MIoT 动作 | 通道可用，但设备没有“播放任意 URL”这个动作（云端返回 invalid action params） |
| **MiNA 云端下发** | ✅ 唯一可行：云端收 URL，音箱自己来拉 |

## 登录层：一次扫码，多个服务

小米的 **passToken 是账号级凭据**：拿一次，就能为不同 sid 分别换 serviceToken。

```
扫码（sid=mijia）→ passToken ─┬─ sid=miconnect → 澎湃互联自身功能（不变）
                              └─ sid=micoapi   → 音箱播放（本文）
```

- `account::login_with_passtoken(user_id, c_user_id, pass_token, sid)` 走 `serviceLogin → nonce+ssecurity → clientSign → serviceToken`
- 会话按 sid 各存一份：`session.json`（miconnect）、`session-<sid>.json`（其它）
- passToken 存 `pass-token.json`，全部 0600
- 只有 passToken 本身失效才需要重新扫码；sid 令牌过期用手上的 passToken 重换即可

## 组件

| 文件 | 作用 |
|---|---|
| `src/account.rs` | `login_with_passtoken(..., sid)`、`session_path()`、`read_session_for()` |
| `src/music/login.rs` | 扫码（longPolling）、passToken 存取、`mint_session()` |
| `src/music/mina.rs` | MiNA 客户端：`device_list` / `player_play_url` / `player_play_music` / 音量 / 停止 / TTS |
| `src/music/wav_server.rs` | live.wav 无限流：假长度头 `0x7FFFFF00`，44100/16bit/立体声，内部 48k 线性重采样 |
| `src/bin/mh-speaker.rs` | 命令行入口（已拷进 `app/bin/mh-speaker` 随包发布） |

触屏型号（家庭屏 Mini x4b 等）必须走 `player_play_music`，其余走 `player_play_url`；
`MUSIC_API_MODELS` 里按硬件代号判断，也可以在调用时显式给型号。

## 验证步骤

```bash
cd /vol2/1000/workspace/FnDepot/hyper/src/continuity-runtime-linux
B=./target/release/mh-speaker

$B qr                     # 打印 QR_URL，渲染成二维码用米家 App 扫
$B mint micoapi           # 用 passToken 换音箱令牌
$B devices                # 列账号下的音箱（deviceID / 型号 / 名字）

# 起流（测试期循环喂一段 48k PCM WAV）
$B serve 8099 /path/to/test.wav &
# 让音箱去拉：URL 必须是音箱能访问到的 NAS 地址
$B push http://192.168.5.2:8099/live.wav 家庭屏Mini
$B stop 家庭屏Mini
```

数据目录用 `MH_MUSIC_DIR` 覆盖，默认 `/vol2/@appdata/mike-hyper/music`。

## 已验证 / 未验证

- ✅ `cargo build --release --bin mh-speaker` 通过；`music::` 3 个单元测试通过（WAV 头字段、48k→44.1k 时长、缓冲上限）
- ✅ `serve` 端点实测：`RIFF/WAVE`、2 声道、44100Hz、16bit、`data` 长度 `0x7FFFFF00`，PCM 持续输出
- ✅ `qr` 能拿到真实 `loginUrl`（`sid=mijia`）
- ✅ 无会话时 `devices` 给出可操作的中文提示
- ⏳ 待验证：扫码后 `mint` 是否拿到 micoapi 令牌、音箱是否真的出声（需要真实账号授权一次）

## 自动下发（投流到 NAS 就让勾选的音箱跟着放）

```
手机妙播 ──投流──▶ 接收端(miplay_core) ──PCM──▶ 分发口 :39005
                                                  │
                          mh-speaker serve --pcm 127.0.0.1:39005
                                                  │
                                     live.wav (8099) + 自动 push @selected
                                                  ▼
                                          勾选的音箱各自拉流
```

- 接收端新增 PCM 分发口（`pcm_fanout_port`，默认 39005），把每帧 PCM 广播给订阅者；写失败自动踢掉，不影响主流。
- `console.py` 启动时拉起 `mh-speaker serve 8099 --pcm 127.0.0.1:39005`（pidfile 防重），登录成功后再拉一次。
- 收到 PCM 即节流触发 `AUTO_PUSH`（8 秒一次上限），按 `miplay_outputs.json` 的勾选并发下发。
- 补偿延迟读 `music/sync-offsets.json`（米家 did → 毫秒），以 `?d=` 拼到 URL 上。
