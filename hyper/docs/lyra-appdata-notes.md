# Lyra AppData 逐字节对照（协议梳理，2026-12-20）

目的：搞清楚「手机妙播列表里设备名为什么是空白」，停止试错。

## 取样来源

| 编号 | 记录 | 来源 | 抓包 |
|---|---|---|---|
| A | K60 Pro 手机自己 | 真机 | `captures/k60p-lyra-12180556/k60p-5353.pcap` |
| B | 澎湃备份 `pengpai.yueqihe` | 本机现役应用 | `tools/mdns-verify.py` 实时抓包 |
| C | 我们的接收端 `mike-hyper` | 本仓 `advertise.rs` | 同上 |
| D | `tools/lyra-advert-test.py` | 本仓测试脚本 | 同上 |

## A. 手机（K60 Pro）— 39 字节

```
02 41 01 | 4d570dae | 3578 | 00 05 19 2f 17 7d 03 | 0a 03 01 ae c3 | 01 01 20 | 23 00 | 23 02 77 23 | 02 07 "K60 Pro"
```

| 字段 | 字节 | 值 |
|---|---|---|
| flags | `02 41` | 0x0241 |
| device_type | `01` | 手机 |
| device_id | `4d570dae` | 手机短 ID |
| account_id | `3578` | 账号摘要 |
| tag 0 | `00 05 19 2f 17 7d 03` | 能力位 |
| tag 10 | `0a 03 01 ae c3` | 连接端口 0xAEC3 = 44739 |
| tag 1 | `01 01 20` | networking bitmap |
| tag 0x23 | `23 00` | 空 |
| tag 0x23 | `23 02 77 23` | state/version |
| **tag 2** | **`02 07 "K60 Pro"`** | **model = 显示名** |

## C. 我们（改之前）— 30 字节，无名字

```
00 11 14 | cac131ff | 3578 | 00 05 19 04 13 00 03 | 0a 03 01 c1 70 | 01 01 20 | 23 00 | 23 02 26 00
```

与 A 的差异：flags `00 11` vs `02 41`、device_type `14` vs `01`、tag0 值不同、
state 值不同、**没有 tag 2**。

## B. 澎湃备份 — 30 字节，与 C 结构完全相同

```
00 11 14 | b5b0b9c0 | 3578 | 00 05 19 04 13 00 03 | 0a 03 01 c1 70 | 01 01 20 | 23 00 | 23 02 26 00
```

只有 device_id 不同（`b5b0b9c0`）。

## 已确认的事实

1. **名字字段 = tag 2，编码是「kind 字节 + 长度字节 + UTF-8」**，不带 protobuf 的
   wire-type 位。手机自己的记录是 `02 07 "K60 Pro"`。
   → 之前写成 `12 05`（tag2|wire2）是错的，已改为 `02 05`。
2. TLV 整体规则：`tag(1B) len(1B) value(len B)`，tag 就是裸的 kind 值。
3. TXT 里 `AppData=<base64>`，另一项 `MediumType=256`；SRV 端口 5353；A 记录为 NAS IP。

## 观察到的矛盾（关键）

| 记录 | 结构 | 手机列表表现 |
|---|---|---|
| B 澎湃备份 | 30B，无名字，device_id=`b5b0b9c0` | **出现**（空白名） |
| C 我们（30B 时） | 与 B 逐字节相同，仅 device_id=`cac131ff` | 未出现 |
| C 我们（37B 加名字） | 多了 `02 05 "MePro"` | 未出现 |

B 与 C 的唯一差别是 **device_id / PTR 实例名**。

## 由此得到的假设（待验证，不再靠猜）

H1. 手机只展示 **device_id 在账号已知集合里**的 Lyra 设备；`b5b0b9c0` 是 NAS 在账号侧
    登记过的 ID，`cac131ff` 没有登记 → 被过滤，名字再怎么改都不会显示。

验证方法：用 `tools/lyra-advert-test.py` 以 **`--instance B5B0B9C0` + `--name MePro`**
广播（脚本内 device_id 固定为 `b5b0b9c0`，即 B 的身份），同时带上 tag 2 名字。
- 若手机出现「MePro」→ H1 成立，解决办法是让接收端沿用 `b5b0b9c0` 这个身份；
- 若仍空白 → 说明名字不在 AppData，而在握手阶段或 `_mi-connect` TXT，转去查那里。

H2. 手机对 Lyra 记录做了缓存（TTL 120s + 列表缓存），改完要等冷扫描。

## 后续（按 H1/H2 结果二选一）

- H1 成立 → 接收端 `--lyra-instance-id` 改用 `b5b0b9c0`（或从账号侧取回真实 ID），
  名字用 tag 2 带出去。
- H1 不成立 → 逐字节比对 `_mi-connect` TXT（`name=` / `idHash=` / `appsData=`）与手机侧
  已登记的发送端记录，把接收端广播成「发送端」形态。

## 补充：与澎湃备份源码对账（10:20）

澎湃备份 `pengpai.yueqihe` 自带一套协议实现，就在
`/vol1/@appcenter/pengpai.yueqihe/protocol/`（`lyra_advertising.py`、`mdns_advertiser.py`）。
它的 `networking_app_data()` **完全没有名字字段**：

```python
output  = common(device_digest, account_digest, device_type=20, flags=0)
output += head_extension(...)
output += connect_info(kcp_port)
output += tlv(1, bytes((NETWORKING_BITMAP,)))
output += tlv(NETWORKING_TYPE, b"")              # 正常数据占位
output += tlv(NETWORKING_TYPE, pack("<H", ver))  # 扩展数据 = 状态版本
```

→ 这是**能显示在手机列表里的那条记录**（空白名）。它证明：

**Lyra AppData 里没有名字字段。** 我们再怎么往 AppData 里塞 tag 2，都不会让手机显示名字
（实测：给 `b5b0b9c0` 加 `02 05 "MePro"` 后列表依旧空白）。

## 名字可能来自哪里（按优先级）

| 候选 | 依据 | 现状 |
|---|---|---|
| `_mi-connect._udp.local` TXT 的 `name=` | 这是 MiPlay（妙播应用层）的发现服务；FusionPlay 的 `build_mi_connect_txt` 明确写 `name={receiver_name}` | 我们**抓包里没有** mi-connect 记录 |
| AirPlay `_airplay._tcp` 实例名 | 昨晚专有引擎同时跑 AirPlay，名字 `MePro` 就来自 `local_speaker.airplay_name` | 当前没跑 |
| 账号云侧设备名 | 音箱的名字来自账号；NAS 是「空白」的账号设备 | 未验证 |

## 下一步（不需要用户配合的部分）

1. 查清 `build_mi_connect_announce` 为什么没有真的出现在网上（`announce()` 里调了它，
   但 10:20 的抓包里只有 lyra 的 4 条记录）。
2. 用 `tools/lyra-advert-test.py` 的思路补一个 mi-connect 广播脚本，把它发到线上并抓包确认
   `name=MePro`、`appsData=`、`idHash=` 三项齐全。
3. 三项齐全后再让用户看一次列表；若还不行，再转 AirPlay 方案（本地已验证可自定名）。

## 结论（2026-12-20 10:27 验证通过）

**根因：`_mi-connect` TXT 的 `idHash` 编码错了。**

- 规则（参考实现注释）：`idHash` = **三字符 IDM 短 ID 的 Base64**，不是短 ID 本身。
  例：账号身份 `bsl` → `YnNs`。
- 我们之前发的是裸短 ID `R6j`；正确值是 `UjZq` = `base64("R6j")`。
- 手机靠 `idHash` 把广播记录关联到账号身份，对不上就只显示一条没有名字的项。
- 改成 `UjZq` 后，手机列表立即显示「MePro」。

顺带确认的事实（别再重复试）：

1. 名字**不在** Lyra AppData 里（`pengpai.yueqihe` 的 `lyra_advertising.py` 原样实现就没有名字字段，
   而它那条记录在手机上正是空白）。
2. 名字在 `_mi-connect._udp.local` 的 TXT `name=` 里；这份 TXT 的字段集必须与参考实现一致：
   `version / apps / flags / name / idHash / dev / sec / appsData`。
3. `idHash` 必须 Base64（4 字符），这是唯一的坑。
4. mi-connect 广播是 60 秒一轮，抓包要等 60 秒以上才看得到（短抓包会以为没发）。
