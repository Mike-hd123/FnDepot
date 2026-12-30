# 小米「设备互联」(MiLink) 设备可见性逻辑 — 反编译笔记

> 2026-12-30 · APK：`设备互联_18.2.6.0.2612142012.apk`（包名 `com.milink.service`）
> 反编译产物：`/vol2/1000/workspace/milink-decomp/sources`（25771 个 .java，295 MB）
> 结论用于解释 `mike-hyper` 澎湃互联在手机端的可见性/连接行为。

---

## 一、三层过滤链（手机为什么"看不到"某台设备）

| # | 位置 | 过滤依据 | 我们的状态 |
|---|---|---|---|
| 1 | `com/android/nas/utils/NasDeviceUtil.java:259`（文件管理器 APK） | `device_type` 20/4、`medium_type` 128/65536/262144、`trusted_type` 1/8 | ✅ 全中 |
| 2 | `com/xiaomi/dist/data/communicate/lyrasdk/DiscoveryManager.java:94` | `builder.setSameAccount(true)` — **硬编码，无分支** | ⚠️ 必须同账号 |
| 3 | `com/xiaomi/miplay/mylibrary/lyra/discovery/LyraClient.java:958` | `uidHash` 不相等 → 直接 `return` | ⚠️ 必须同账号 |

**第 2 层是关键**：文件管理器 / 备份走的 `com.xiaomi.dist` lyra SDK，**写死只要同账号设备**。
`StartDiscoveryOptionsV2` 里 `setSameAccount` 是可传参数的，但这条调用路径没有开关。

---

## 二、uidHash 校验（决定性证据）

`LyraClient.java`：

```java
:79   private static final String DEFAULT_UID_HASH = "0000";

:955  public static void x(LyraClient c, LyraDeviceInfo d, MiDevice m, String str) {
:957      Logger.i(TAG, "futureUid:" + str + " ,currentUid:" + d.getUidHash());
:958      if (TextUtils.equals(str, DEFAULT_UID_HASH) || !TextUtils.equals(str, d.getUidHash())) {
:959          Logger.i(TAG, "device is not same account.");
:960          return;                                    // ← 不建通道，设备不可见
:961      }
:962      Logger.i(TAG, "device is same account.");
:963      ...
:969      c.mLyraChannelProxy.createChannel(m.getLyraDeviceId(), 16);
:970  }
```

- `str` = 手机自己登录账号算出的 uidHash（`getLocalUidHash()`，来自 `deviceManager.getLocalDeviceInfoV2()`）
- `d.getUidHash()` = 对端（NAS）广播里带的 uidHash
- 两者不等 → `device is not same account.` → **不建通道**

**注意 `DEFAULT_UID_HASH = "0000"`**：手机 uidHash 为 `"0000"`（未登录/异常）时也不连。

### 我们的广播对应字段

`lyra-protocol/networking_sync.py:57`：

```python
"account_id": hashlib.sha256(account_uid.encode()).hexdigest().upper(),
"origin_account_id": account_uid.encode(),
```

即 **`account_id = SHA256(小米账号uid)`**，这就是手机端比对的 uidHash 来源。

---

## 三、设备去重四元组（决定"看到几台"）

`LyraClient.java:971`：

```java
public static boolean z(LyraDeviceInfo d, MiDevice m) {
    return m.getLyraDeviceId() != null
        && m.getLyraDeviceId().equals(d.getDeviceId())   // ① DID
        && m.getIp().equals(d.getIp())                   // ② IP
        && m.getName().equals(d.getDeviceName())         // ③ 名称
        && TextUtils.equals(m.getP2pMac(), d.getP2pMac());// ④ P2P MAC
}
```

**四项全等才认为是同一台设备。**

推论：
- 同 DID + 同 IP + 同名 → 手机端去重成一台（先到的赢，后到的顶掉）
- 任一项不同 → 手机端认为是两台

---

## 四、连接地址协商（Link Address）

`LyraClient.updateDeviceInfo4Wlan()`：

```java
DeviceManager.getInstance(svc).getDeviceLinkAddress(str, 256)   // WIFI
DeviceManager.getInstance(svc).getDeviceLinkAddress(str, 64)    // WIFI_HOTSPOT
```

`LinkAddress.java:24` 合法 type：`64 / 128 / 256 / 512`

**关键**：手机端不是直接用 mDNS 里的 IP，而是问系统服务 `getDeviceLinkAddress(deviceId, type)` 拿连接地址。
所以广播里 `host` 只是"候选"，最终能不能连上取决于 link address 协商结果。

### 对跨网段方案的启示

NUC7 经 NAS 代理广播 `5.2:49521` 后手机连上了 → 说明 link address 协商接受了 `5.2`。
若广播 `2.2`（跨网段）→ 手机端 `getDeviceLinkAddress` 拿不到可达地址 → 连不上。

---

## 五、发现参数（`LyraDiscovery.java`）

```java
:221  createStartDiscoveryOptions(mDiscoveryType > 1, true, ...)
:236  public Builder createStartDiscoveryOptions(boolean z10, boolean z11, ...) {
:239      if (z10) builder.setMediumType(2);    // BLE
:242      if (z11) builder.setMediumType(4);    // WIFI / mDNS
```

其它选项：
- `setFrequency(DiscoveryOptions.DiscoveryFrequency.BACKGROUND)`
- `setDataType(DiscoveryOptions.DiscoveryDataType.NORMAL)`
- `setRealtimeDiscovery(true)`
- `setWaitForEnvSatisfied(true)`
- `setSameAccount(true)` / `setSameGroup(z13)` / `setSameNoGroup(z14)`
- `setWorkWhenScreenOff(z17)` — 息屏是否继续发现

`DiscoveryManager` 里 `setSameAccount(true)` 硬编码，但 `setWorkWhenScreenOff` 等未设置 → 用系统默认。

---

## 六、对 mike-hyper 项目的意义

### 6.1 同 DID：**协议允许，但客户端把 DID 当唯一键，必然合并**

> 这一节修正了早前"协议层不支持"的说法。**协议不看 DID**，真正的原因在手机端的设备字典实现。

**根因代码** `com/xiaomi/miplay/mylibrary/lyra/discovery/LyraDeviceManager.java`：

```java
:15   private Map<String, LyraDeviceInfo> mLyraDeviceHashMap = new ConcurrentHashMap();

:37   public void addOrUpdateLyraDevice(LyraDeviceInfo info) {
:39       LyraDeviceInfo old = mLyraDeviceHashMap.get(info.getDeviceId());   // ← key 是 DID
:40       if (old == null) {
:41           mLyraDeviceHashMap.put(info.getDeviceId(), info);              // 新设备
:43       } else {
:44           old.setDeviceName(info.getDeviceName());   // 覆盖 name
:47           old.setIp(info.getIp());                   // 覆盖 ip
:51           old.setWlanMac(info.getWlanMac());         // 覆盖 mac
:53           old.setUidHash(info.getUidHash());         // ★ 连 uidHash 都被覆盖
:56           mLyraDeviceHashMap.put(old.getDeviceId(), old);
```

**`deviceId`（DID）就是 Map 的 key**，`ConcurrentHashMap.put` 同 key 直接覆盖。

#### 这就是"mike 连不上"的完整机制

| 时刻 | 发生什么 | 手机端 Map 状态 |
|---|---|---|
| T1 | 主账号广播 `uidHash=SHA256(mike_uid)` | `{tbC5wDEv: {uidHash: mike, name:"MePro"}}` |
| T2 | 副账号广播 `uidHash=SHA256(hd123_uid)` | key 相同 → 走 else → **uidHash 被改成 hd123 的** |
| T3 | 副账号公告晚到再触发一次 | 再覆盖 |
| T4 | mike 手机执行 `x()` | 自己 uidHash(mike) ≠ 记录(uidHash hd123) → `device is not same account.` → **return** |

不是服务端拒绝，是**手机端自己把 uidHash 换掉后否决了自己**。

#### 为什么改 displayName 没用

| 字段 | 同 DID 时的命运 |
|---|---|
| `name` | ❌ `setDeviceName` 无条件覆盖 |
| `ip` | ❌ 覆盖 |
| `wlanMac` | ❌ 覆盖 |
| **`uidHash`** | ❌ **覆盖（致命）** |
| **`deviceId`（key）** | ✅ 不变 → 永远合并成一条 |

`z()` 那个四元组（deviceId+ip+name+p2pMac）是**另一层**判断；但 `mLyraDeviceHashMap` 的 key 是 DID，**在 `z()` 之前就已经合并了**。

#### 结论

| 层面 | 结论 |
|---|---|
| 协议 | 允许同 DID，但也不帮忙 |
| **客户端实现** | **DID 是唯一键，同 DID 必然合并，且 uidHash 被覆盖** |
| 实测 | 同 DID + 独立实例名 → mike 连不上；恢复独立 DID → 21:30:01 自动重连成功 |

**多小米账号 = 多套独立 identity/DID，这是客户端实现决定的，不是协议限制。**

### 6.2 协助广播：**有一项硬前提 + 一个风险**

**硬前提：中继过去的公告，uidHash 必须与手机端登录账号一致。**

`assist_envelope`（`mdns_advertiser.py:30`）目前打包 `account_digest` / `device_digest`。
若把**不同小米账号**的 NAS 公告中继给手机，手机端在 `LyraClient.x()` 就会 `return` —— 中继等于白做。

所以协助广播只对**同一小米账号下的多台 NAS** 有效。
典型场景：NAS(mike 账号) + NUC7(同一 mike 账号) → 手机(mike) 能同时看到两台。

**风险：去重四元组里的 `ip` 会因中继而变。**

若 NAS 广播自己 `5.2`，又把 NUC7 的公告以 `5.2` 的形态中继（`advertiseHost=5.2`），
手机端看到的两条记录 `ip` 相同但 `deviceId` 不同 → 认为是两台（正确）。
但若中继后 `name` 也相同，且 `deviceId` 相同，就会去重 —— 这正是"同 DID + 同实例名会顶掉"的机制。

**实践建议**：
- 每台 NAS 的 `displayName` 必须不同，避免撞上 `z()` 的第 ③ 项
- 中继时保持 `deviceId`（DID）独立，不要为了"看起来像一台"而统一 DID

### 6.3 `getDeviceLinkAddress` 为什么"找不到实现"

`LyraClient` 里那两行只是**客户端调用**：

```java
DeviceManager.getInstance(svc).getDeviceLinkAddress(str, 256)   // WIFI
DeviceManager.getInstance(svc).getDeviceLinkAddress(str, 64)    // WIFI_HOTSPOT
```

真正的实现链路：

| 层 | 位置 | 说明 |
|---|---|---|
| 客户端 API | `com/xiaomi/continuity/netbus/DeviceManager.java:353` | 只是把请求丢进 `mExecutor.execute(Task)`，返回 `AsyncResult` |
| AIDL 接口 | `com/xiaomi/continuity/netbus/IDeviceService.java:44` | `void getDeviceLinkAddress(String, int, String, ResultReceiver)` |
| AIDL 结构 | 同文件 `:12` `interface IDeviceService extends IInterface`、`:67` `Stub extends Binder`、`:85` `Proxy` | **标准 binder 远程调用** |
| 客户端取 binder | `DeviceManager.java:42` `IDeviceService.Stub.asInterface(iBinder)` | 绑定远端服务 |
| **真正的实现** | **不在这个 APK 的 Java 层** | 在 `com.milink.service` 系统服务进程 / native |

**native 库清单**（`unzip -l` 可见）：

```
libmilink.so          ← 核心
libmilinkrt.so        ← 运行时
libmicontinuity_sdk.so ← 连续互操作 SDK
liblyra_dist_file_sys.so ← lyra 分布式文件系统
```

#### 这意味着什么

- **地址计算 / 可达性判断在 native 层**，Java 反编译拿不到 → 想知道"手机端是否接受跨网段 host"，**只能实测**
- `getDeviceLinkAddressList` 还有版本开关：`VersionFeatureHelper.FeatureType.DEVICE_GET_LINK_ADDRESS_LIST`，不支持时直接返回 `ERR_CODE_SDK_L1_NOT_SUPPORT`
- 所以"广播到了"≠"连得上"，中间还有一层 native 地址协商

#### 对实验的启示

想看手机端有没有网段限制，只能在 NAS/NUC7 侧看结果（有没有 `peer_started`），
**看不到手机内部日志** —— 这也是为什么只能靠实测。

### 6.4 跨网段：链路协商比广播更关键

手机端最终用 `getDeviceLinkAddress` 要地址，不是直接用 mDNS 的 host。
所以"广播到了"≠"连得上"，还要确保 **`advertiseHost` 是手机端可达的地址**。
当前方案（NUC7 广播 `5.2` + NAS 代理转发）正好满足这一点。

---

## 七、反编译踩坑记录

| 坑 | 解法 |
|---|---|
| jadx 报 `AccessDeniedException: /home/Harness` | Java 只读 `user.home` 系统属性，不读 `$HOME`。必须 `java -Duser.home=/tmp/jadxhome -cp lib/* jadx.cli.JadxCLI ...` |
| jadx 报 `File not found ...apk`（路径全是 `?`） | APK 文件名**不能含中文**，先 `cp` 成英文名 |
| 全盘反编译耗时长 | 6 dex / 23012 类，约 2 分钟出 25771 个 java（82 个反编译错误可忽略） |
| `feiniu-ui-proxy` 是空目录 | 澎湃原版的 UI 逻辑在 `guicang-console-amd64`（Go 二进制），前端资源嵌在里面 |

---

## 八、复现命令

```sh
# 反编译
J=/vol2/1000/workspace/filemanager-decomp/jadx
cp "/vol2/1000/software/Android/设备互联_18.2.6.0.2612142012.apk" /tmp/milink.apk
java -Duser.home=/tmp/jadxhome -cp "$J/lib/*" jadx.cli.JadxCLI \
     -j 4 -d /vol2/1000/workspace/milink-decomp /tmp/milink.apk

# 定位关键逻辑
grep -rn 'compare uidHash fail\|DEFAULT_UID_HASH' /vol2/1000/workspace/milink-decomp/sources
grep -rn 'setSameAccount(true)' /vol2/1000/workspace/milink-decomp/sources
```
