# 妙播收流（接收端）协议实录

面向「手机 → NAS 接收端」这一侧：把手机推来的音频接住、解成 PCM。
资料来源：开源参考实现 `FusionPlay-Android` 的 `media.rs`（可用的接收端）、
本地抓包 `/tmp/cast*.pcap`、专有引擎配置 `miplay.media_port = 7237`。

> 结论先行：**音频是一条我们主动建立的 TCP 连接，帧格式是 RTSP `$` 交织帧，
> 载荷是 RTP/MPEG-TS，TS 里 PID `0x1100` 的 PES 才是 AAC-LC。**
> 之前所有「收不到 / 只收到 1 秒 / 收到但没声」都出在这条链的某个具体环节上。

---

## 1. 拓扑与三条连接

```
手机(K60 Pro)                          NAS(接收端)
    │  TCP 8899  ←── 控制通道（MiPlay cmd，明文握手 + 加密 cmd）
    │
    │  TCP <wfd端口> ←── ① RTSP 控制连接（我们 connect 过去）
    │  TCP <wfd端口> ←── ② image 数据连接（我们 connect 过去）
    │  TCP <wfd端口> ←── ③ multi 数据连接（我们 connect 过去）★音频在这里
```

手机在控制通道里用 **cmd 0（Open）** 把 RTSP 源地址告诉我们：

```
wfd://192.168.5.192:40763?mirrorMode=1
```

之后**三条连接都由接收端主动 connect 到同一个端口**（这是关键，方向搞反就永远收不到）。

- ① 承载 RTSP 请求/应答，以及手机每 10 秒一次的保活
- ② 图像通道，`image_port`，本实现里没有视频，直接读掉丢弃
- ③ **音频通道**，`multi_port`，RTP 音频全在这里

②③ 在收到含 `wfd_audio_codecs_v2` 的 `GET_PARAMETER` 时建立，本端端口通过
`SETUP` 的 `MultiPort` 头告诉手机：

```
MultiPort: image_port=<本端②的源端口>;multi_port=<本端③的源端口>
```

> 端口必须是**这两条连接的真实源端口**（`local_addr().port()`），不是随便绑一个数。

---

## 2. RTSP 时序（① 上的完整往返）

```
手机 →  OPTIONS                      （可能先发）
我们 →  200 OK
        Public: org.wfa.wfd1.0, GET_PARAMETER, SET_PARAMETER
        authKeyType:2 / authAlgorithmVal:4 / authMsgAck:<hmac>   ← 仅在有 keys 时

我们 →  OPTIONS * RTSP/1.0          CSeq: 1
        Require: org.wfa.wfd1.0
        lib_version: audio-display-release2.1 2.1.5071614
        authMsg:<32 位随机 hex>                                  ← 仅在有 keys 时

手机 →  GET_PARAMETER（body 含 wfd_audio_codecs_v2）
我们 →  200 OK + 能力体（见下，真机 Content-Length 400）
        ★ 在这一步建立 ② ③ 两条数据连接

手机 →  SET_PARAMETER  wfd_presentation_URL: rtsp://.../wfd1.0/streamid=0
                     （以及 wfd_timeoffset / wfd_trigger_method: SETUP）
我们 →  200 OK

我们 →  SETUP <presentation_url> RTSP/1.0   CSeq: 2
        Transport: RTP/AVP/TCP;interleaved=0-1
        MultiPort: image_port=<p2>;multi_port=<p3>

手机 →  200 OK + Session: <id>

我们 →  PLAY <presentation_url> RTSP/1.0    CSeq: 3
        Session: <id>

手机 →  200 OK   → 开始推流
```

能力体（逐行，`\r\n` 结尾，末尾多一个 `\r\n`）：

```
wfd_audio_codecs_v2: 15 3 3
wfd_video_formats: none
wfd_video_enctype: none
wfd_video_gamuttype: none
wfd_video_bitrate: none
wfd_current_video_info: none
wfd_client_rtp_ports: RTP/AVP/TCP;interleaved mode=play
miplay_support_image: none
wfd_standby_resume_capability: supported
wfd_content_SP_protection: 4 1 256 3 1 1 0 0
wfd_support_secure_win:enable
device_info: -1 -1 -1 -1 -1 -1 -1
```

`presentation_url` 用手机 `SET_PARAMETER` 里给的值，别写死。

---

## 3. 媒体帧格式（③ 上）

**RTSP `$` 交织帧**，和 ① 上 RTSP 文本混用同一套定界方式：

```
偏移 0   '$' (0x24)
偏移 1   channel（本实现固定 0）
偏移 2-3 length（大端 u16，合法区间 12..65535）
偏移 4   RTP 包（length 字节）
```

抓包实例（端口 7237）：

```
24 00 0530 | 80 a1 0000 00000000 deadbeef | 47 40 0011 ...
'$' ch len   RTP(V=2,PT=33,seq,ts,ssrc)     MPEG-TS(0x47 同步字节)
```

`0x24` 是硬判据：**收到非 `$` 开头就是协议错，直接报错断开，不要猜。**

---

## 4. RTP

| 字段 | 值 |
|---|---|
| 版本 | 2 |
| 载荷类型 | 33（MPEG-TS） |
| 时钟 | 90 kHz |
| 载荷 | N × 188 字节 TS 包（`chunks_exact(188)`） |
| 用途 | 时间戳仅作**兜底**计时（PES 有 PTS 时以 PES 为准） |

---

## 5. TS → PES

- 音频 PID：**0x1100**（PAT PID 0 → PMT PID 0x0100 → `stream_type 0x0F` 推出来也是它）
- 适配域：`adaptation = (p[3]>>4)&3`，取值 0/2 直接丢；3 时 `offset = 5 + p[4]`
- `payload_unit_start` 置位时，先把上一个 PES 收尾，再开始新的
- PES 头：`00 00 01 C0`（stream_id 0xC0），长度 `pes[4..6]` 大端，
  不足则按 `declared+6` 截断
- 载荷起点：`payload_offset = 9 + pes[8]`
- PTS：`pes[7]&0x80` 且有 5 字节时从 `pes[9..14]` 解析；
  **RTP 时间戳只在 PES 缺 PTS 时兜底**（两者时间基准不同，混用会让调度跑飞）

---

## 6. 载荷：ADTS AAC-LC

- 裸 ADTS（7 字节定长头）AAC-LC
- **采样率必须 48 000 Hz**，立体声
- 参考实现见到非 48 kHz 直接报错，不做重采样

> 推论：给音箱的 WAV 头也必须写 48 kHz，否则音高/速度都不对。
> （我们的 `stream.py` 默认 44 100，这是一个真 bug。）

---

## 7. 媒体加密（仅当控制通道下发过 cmd 108 SetMirrorKey）

```
{"authKey":  <16 ASCII 字符>,
 "streamKey":<16 ASCII 字符>,
 "streamIV": <16 ASCII 字符>}
```

- RTSP `OPTIONS` 应答带 `authMsgAck = HMAC-SHA256(authKey, 手机给的挑战)`
- 我们发的 `OPTIONS` 带 `authMsg: <32 位随机 hex>`
- 媒体解密：**AES-128-CBC / NoPadding**，key = `streamKey`
- **只解密前缀**：`encrypted_len = min(len, 256) / 16 * 16`，后面保持原样
- **IV 每包可变**：PES 私有数据里取 16 字节（`PES_extension_flag` → 字节 bit7 置位 →
  紧随 16 字节），取到就更新 `stream_iv`
- 没有 keys 时是**明文**，不要解密

---

## 8. 保活与时钟

| 方向 | 内容 | 周期 |
|---|---|---|
| 手机 → 我们 | `GET_PARAMETER` | 约 10 秒，回 `200 OK` 即可 |
| 手机 → 我们 | `SET_PARAMETER wfd_timeoffset: <微秒>` | 呈现时钟偏移 |
| 我们 → 手机 | `wfd_video_latency` 请求（CSeq 递增） | 约 1 秒 |
| 手机 → 我们 | `wfd_timer_server_port: <ip>:<port>` | 用于 UDP 40 字节定时包做时钟同步 |

---

## 9. 我们的实现 vs 协议（差距对照）

| 环节 | 协议要求 | 我们当前 | 判定 |
|---|---|---|---|
| 连接方向 | 接收端 connect 手机 | `connect_reserved` 主动连 | ✅ |
| 数据连接数量 | 2 条（image + multi） | 2 条都起线程 | ✅ |
| MultiPort 上报 | 用真实源端口 | 固定 7237 + 随机 | ⚠️ 端口固定不是问题，但要保证就是那条连接的源端口 |
| 帧格式 | `$` 交织帧 | 有解析器 | ⚠️ 曾出现 0 包，需复核 |
| 裸 RTP 兜底 | **协议里没有** | 我加了一段扫描 0x47 | ❌ 方向错，应删掉 |
| PID | 0x1100（PAT/PMT 推导） | PAT→PMT→0x0F | ✅ |
| PES 解析 | `00 00 01 C0` + `9+pes[8]` | 需核对 | ⚠️ |
| PTS | 优先 PES，RTP 兜底 | 未知 | ⚠️ |
| 采样率 | 48 kHz | WAV 头 44 100 | ❌ 真 bug |
| 媒体解密 | AES-CBC 前缀 + 每包 IV | 未见实现 | ❌ 未做（当前手机没发 keys，明文，暂不影响） |
| 保活 | 回 GET_PARAMETER 200 | 有 | ✅ |

---

## 10. 下一步（按优先级）

1. **删掉裸 RTP 分支**，回到纯 `$` 交织帧解析——协议里没有裸 RTP，那段是我基于误判加的。
2. **WAV 头改 48 kHz**（`stream.py` / `config` 的 `sample_rate`）。
3. 复核 `TsDemuxer` 的 PES 解析是否严格按 `9 + pes[8]`，以及 PUSI 收尾逻辑。
4. 复核 `$` 解析器在「一次 read 里包含多帧 / 半帧」时的行为，并加单测。
5. 手机每段连接只推 0.3~1 秒就断的问题：先确认是不是我们把连接读停了
   （PCM 写阻塞会让读循环停），再考虑是否需要保持连接不主动关闭。
