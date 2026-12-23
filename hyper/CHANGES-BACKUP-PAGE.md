# 备份信息页重设计（参考澎湃备份应用）

日期：2026-12-23 ｜ 前端 `app/server/web/` + 后端 `backup_info.py`/`console.py`。

## 设计来源

从澎湃备份 Go console（guicang-console-amd64）内嵌前端抽取的设计令牌：
MiSans/雅黑字体、13px 基准、10~16px 圆角、半透明浅色面板、居中毛玻璃抽屉
（backdrop blur 6px）、amber 通知条（ⓘ 图标 + #fdf6e9 底）、手机线框设备视觉
（phoneVisual）、`[hidden]{display:none!important}` 约定。全部以 `.bkp-` 作用域
落地，不影响其它六页的样式。

## 信息架构（对齐澎湃备份 App）

| 区块 | 内容 |
|---|---|
| 备份空间卡 | 总占用大数字 + 设备数、备份目录、保留份数、定时备份、接收服务状态；无权限时 amber 提示条给出授权指引 |
| 设备卡列表 | 每台已备份手机一张卡：手机线框（按设备名散列配色 + 型号首字母）、型号、设备 ID 标签、占用/文件数 |
| 设备抽屉 | 点设备卡弹出居中对话框：设备元信息（目录/总占用/批次数）、备份批次列表（时间戳/时间/大小/文件数，最新一枚绿徽标）、已投影授权目录 |

## 改动清单

- `web/index.html`：新增导航项「备份信息」（04/05 之间，后续页徽标顺延 06/07）、
  `#backup` section、居中抽屉标记；缓存版本号 `?v=20261222f → 20261223a`
- `web/style.css`：追加 `.bkp-*` 作用域样式块（含 `[hidden]` 修复，见下）
- `web/app.js`：重写 `loadBackupInfo`（容量卡+设备网格）、`loadBackupDevice`
  （抽屉数据）、新增 `bkpOpenDrawer/bkpCloseDrawer`、Esc/背景点击关闭、
  刷新按钮、页内 20s 轮询（仅页面可见时）；`showPage('backup')` 懒加载
- `tools/preview_backup_page.py`：本地预览服务器（静态服务 web/ + mock 备份 API）

## 第二轮：链接设备全集 / 在线状态 / 批次详情（2026-12-23 下午）

需求：链接过的都展示；显示在线/离线；详情页看"什么应用多少数据"；
默认最新批次、点击其它版本切换。

**设备来源（三层并集，`_linked_device_rows`）**——从澎湃 Go console 二进制
逆向实证其持久化结构（`Devices.json:"devices"` 字段组含 online/lastSeen/
model/marketName/osVersion；connection-status.json 的 devices[] id=
sha256(DID)[:12]）：
1. 备份目录里的设备目录（备份过的）
2. `application.json` devices[]（澎湃 console 持久化的"链接过的设备"）
3. `connection-status.json` devices[]（当前在线）
deviceId 优先匹配；同手机换 id 按 marketName/model 归并不重复展示；
没备份过的链接设备显示"已链接，尚未备份"。

**在线判定兜底链**：application.json `online` → connection-status 实时命中
→ 离线（卡片/抽屉均显示"● 在线/● 离线 · 最近时间"）。

**批次详情（`batch_detail`，新 API `/api/backup/batch?name=&id=`）**——
不依赖状态文件，直接扫物理目录（两种 `.AppBackup` 布局都兼容）：
- 应用：`.AppBackup/<批次>/<包名>/` 或 `.AppBackup/<包名>/<批次>/`
- 数据目录：`.AllBackup/<批次>/<分类>/`（DCIM→相机相册 等友好名映射）
- 深扫 5 秒预算防卡，超时行标 `truncated`，界面显示 ≈
- `application.json` records[] 若能对上批次号则补"校验通过"徽标（对不上留空，不猜）

**交互**：抽屉批次行变成选择器——打开默认选中最新一份并拉取详情；
点击其它版本行即切换（选中行蓝框高亮 + "当前查看"角标），详情区含
汇总胶囊（N 个应用 · X GB / N 个数据目录 · Y GB）、应用数据列表、数据目录列表。

真机注意：application.json 的 devices/records 内部结构是从澎湃 Go 二进制
类型标签逆向的，字段对不上时自动降级（只剩目录设备+在线设备），不报错。
真机验证时若"链接过但没备份"的设备没出现，把 `state/application.json`
里 devices 数组的样子发我即可修正解析。

## 第三轮：抽屉放大 + 澎湃六分类（2026-12-23 傍晚）

**抽屉尺寸**：640px/78vh → **1080px / 86vh（最高 820px）**，body 改 flex
布局让内容区独立滚动，头部固定，明细区不再被压扁。

**分类与澎湃备份完全对齐**——从 guicang-console 二进制里抠出的原文
（`const contentCategories=[['images','图片','grid'],['communications',
'短信、联系人和通话记录','phone'],['files','音频、视频和文档','file'],
['system','其他系统应用数据','settings'],['chats','QQ、微信','account'],
['apps','第三方应用程序和应用数据','archive']]`），顺序和文案逐字照抄：

| key | 文案 | 归属判定 |
|---|---|---|
| images | 图片 | `.AllBackup` 下 DCIM / Pictures / Camera |
| communications | 短信、联系人和通话记录 | SMS / CallLog / Contacts |
| files | 音频、视频和文档 | Download(s) / Documents / Music / Movies / Videos / Recordings / Audio，**其余未映射目录也归这里不丢数据** |
| system | 其他系统应用数据 | `com.miui.*` / `com.android.*` / `com.google.*` / `miui.*` 包 |
| chats | QQ、微信 | `com.tencent.mm`(微信) / `com.tencent.mobileqq`(QQ) / `tim` / `wxwork` |
| apps | 第三方应用程序和应用数据 | 其余所有应用包 |

**界面**：六分类横向标签页（带项数徽标，空分类置灰但保留），点标签切换
列表；汇总行加"合计"。应用行左侧色块区分类型（蓝=第三方、绿=聊天、
灰=系统），友好名为主、包名为辅（未收录包名只显示包名，不臆造）。

**新增 API 字段** `content_categories`（`/api/backup/batch` 返回）：
`[{key,label,count,bytes,bytes_human,items:[{kind,name,label,size,
size_human,files,truncated}]}]`，顺序固定六项、空分类也返回。原有
`apps`/`categories` 字段保持不动（向后兼容）。

## 测试

**本地（无需 NAS）**：
```
python tools/preview_backup_page.py app/server/web 8123
# 浏览器打开 http://127.0.0.1:8123/#backup
```
已用 headless Chrome 截图验证两屏（docs/screenshots/）。`node --check app.js` 通过；
JS 引用的 10 个元素 id 与 index.html 全部对账一致。

**NAS 真机**：部署后在管理台点「备份信息」——
1. 有权限：显示备份空间/设备卡；点设备卡弹抽屉，批次由新到旧
2. 无权限：amber 提示条给出「文件管理→选择并授权目录」指引；授权后返回本页自动刷新
   （20s 轮询或手动点刷新）

## 截图验证中发现并修复的 bug

`.notice{display:flex}` 会覆盖 UA 对 `[hidden]` 的 `display:none`，导致
`available=true` 时空提示条仍渲染——这正是澎湃 CSS 里
`[hidden]{display:none!important}` 存在的原因，已补同款规则。

## 第四轮：删明细、六方格、容量占比（2026-12-23 傍晚）

三条要求：① 抽屉里那个"几项明细"列表不要了；② 分类参考澎湃备份，写成一个个
正方形小框；③ 首页备份容量改写成占比形式。

### 1）删除分类明细列表

`bkpLoadBatchDetail` 整段重写（`app.js:1079-1112`）：

- **删掉**：六分类横向标签页、标签点击事件、`bkpCatPanel` 容器与 `paint()` 渲染函数、
  逐条 `.bkp-detail-rows/.bkp-detail-row` 明细行（应用行 + 数据目录行）
- **保留**：抽屉标题旁的批次号、`bkp-detail-summary` 汇总行（N 个应用 · X GB /
  N 个数据目录 · Y GB / 合计 Z）、`bkp-badge-ok` 校验徽标、`truncated` 的 ≈ 下限提示、
  空数据 empty 分支

同时清理 `style.css` 里已成死代码的 `.bkp-detail-sub / .bkp-detail-rows /
.bkp-detail-row / .bkp-detail-name / .bkp-detail-size / .bkp-detail-row.app(.chat/.system)::before`。
（摘要行 `.bkp-detail-summary` 仍在用，保留。）

### 2）六分类正方形小框（对齐澎湃 `.miuy-category-grid`）

抽屉详情区现在是 3 列方格，每格一个正方形小卡：图标 + 分类名 + `N 项 · X GB`。

- 标记：`.bkp-cats` > `.bkp-cat` > `.bkp-cat-icon` + `.bkp-cat-body(strong+small)`
- 图标：`BKP_CAT_ICONS = { images:"▦", communications:"✉", files:"▤",
  system:"⚙", chats:"◍", apps:"▣" }`（与澎湃符号语义对应）
- 空格分类保留占位但 `opacity:.5`，文案 `暂无统计`
- CSS 逐字对齐澎湃：`grid-template-columns:repeat(3,minmax(0,1fr))`、`gap:10px`、
  `.bkp-cat{display:flex;align-items:center;gap:12px;min-height:84px;padding:14px 16px;
  border-radius:16px}`、`.bkp-cat-icon{34×34;border-radius:11px;background:#e5edef;
  color:#627983}`、`strong{12px/500;-webkit-line-clamp:2}`、`small{10px;muted;margin-top:5px}`
- 窄屏 `@media(max-width:804px)` 降为 2 列

### 3）首页容量改占比形式（对齐澎湃 `.backup-capacity`）

原来"大数字 + 两栏 dl"改为"已用大数字 + 三段式进度条 + 图例"：

```html
<div class="bkp-cap-heading"><h3>手机备份占用</h3><span id="bkpDiskFree">可用 —</span></div>
<div class="bkp-cap-figure"><b id="bkpTotalSize">—</b><span id="bkpDevCount">…</span></div>
<div class="bkp-bar" id="bkpBar" role="img" aria-label="存储占用比例">
  <span class="seg-backup" id="bkpSegBackup" style="width:0%"></span>
  <span class="seg-other"  id="bkpSegOther"  style="width:0%"></span>
</div>
<div class="bkp-legend">
  <span><i class="backup"></i>手机备份 <b id="bkpLegendBackup">—</b></span>
  <span><i class="other"></i>其他文件 <b id="bkpLegendOther">—</b></span>
  <span><i class="free"></i>可用 <b id="bkpLegendFree">—</b></span>
  <span class="hint" id="bkpDiskTotal">/ —</span>
</div>
```

**与澎湃一致的三段式语义**：段 1 = 手机备份占比、段 2 = 其他文件占比、**剩余即可用
（不画第三段）**。新增 `bkpPaintCapacity(r)`（`app.js:921`，由 `loadBackupInfo` 在写完
`bkpReceiver` 后调用）负责：分段宽度 + 三个图例数值 + 可用/总量 + `aria-label`。

**后端新增字段**（`backup_info.py` 的 `overview()`，用 `os.statvfs`）：

| 字段 | 含义 |
|---|---|
| `disk_total` / `disk_free` / `disk_used` | 备份所在文件系统容量（字节），`disk_used = max(0, total-free)` |
| `disk_total_human` / `disk_free_human` / `disk_used_human` | 同上人类可读 |

目录解析从 `devdir` 逐级向上找第一个存在的路径，兜底到 `settings.path` /
`FALLBACK_ROOTS[0]`；`except (OSError, AttributeError)` 静默降级为 0（Windows 上
`statvfs` 语义不可靠，`disk_*` 全 0 时占比条不渲染、图例显示 `—`）。无权限分支
（`not os.access(dirname(APP_JSON))`）同样返回这 6 个字段全 0。

### 4）其它

- 缓存版本号 `?v=20261223c → 20261223e`（`index.html:7` 与 `:282`）
- `tools/preview_backup_page.py` 的 mock `INFO` 补上 `disk_*`（自洽数值：
  total 4.0 TB / free 2.99 TB / used 1.01 TB，备份 23.1 GB → 蓝段约 0.6%）
- 校验：`node --check app.js` 通过；`py_compile` 三个 Python 文件通过；
  JS 里 19 个 `getElementById` 全部在 `index.html` 中存在
- 明细排序：`保留份数 → 接收服务 → 定时备份 → 备份目录`（`index.html:156-161`）
- 截图不再是交付物，docs/screenshots/ 已从打包内容中移除
