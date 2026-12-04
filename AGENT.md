# FnDepot — Agent 须知

> 项目说明见 [README.md](./README.md)。**本文件只讲 agent 该做什么 / 红线 / 坑**。
> 每个应用子目录有自己的 `AGENT.md`（详细版：架构/定制清单/血泪坑）；改任何应用前先读对应子项目 AGENT.md + 本文件的通用规矩。

## 子项目一览

| 目录 | 应用 | 包名（appname） | 当前版本 | 上游 | 子 AGENT.md |
|---|---|---|---|---|---|
| `wechat-on-cloud/` | 云微(飞牛云微信) | `mike-hd123.woc.share` | 1.7.1-4 | Gloridust/WechatOnCloud | [AGENT.md](./wechat-on-cloud/AGENT.md) |
| `hyatlas/` | HyAtlas(混元记忆) | `mike-hd123.hyatlas.share` | 5.0.0-1 | tuancookiez-hub/HyAtlas-Memory | [AGENT.md](./hyatlas/AGENT.md) |
| `vikunja/` | 待办(Vikunja) | `mike-hd123.vikunja.share` | 2.8.0-1 | go-vikunja/vikunja | [AGENT.md](./vikunja/AGENT.md) |
| `app-template/` | 打包模板（非应用） | — | — | — | [AGENT.md](./app-template/AGENT.md) |

> **fluxor 已 2026-09-22 全量下线**（目录/commit/fnpack.json 记录均已清空），后续统一用官方版，勿在此仓库 fork。
> **octopus 已 2026-11-05 退役**（LLM 网关由 Agent2API 接管，目录/fnpack.json 条目已删；hyatlas 的 master_key 兜底逻辑保留——找不到 octopus 会自动跳过，不影响运行）。
> **ezbookkeeping 已 2026-11-06 退役**（记账转 MMH，目录/fnpack.json 条目已删；EZ 已停用）。
> **emby-in-one 已 2026-11-05 彻底下架**（由 OpenList 替代，commit 6ed0ae0；目录/表格条目已删）。
> **agent2api 已 2026-12-03 退役**（目录/fnpack.json 条目已删，不再自维护；上游 aimod-cc/agent2api 闭源发行包。本机 DSH 的 LLM 路由改走其它网关，与 FnDepot 打包无关）。

> **【2026.12.3 全量改造】三应用统一：①开发者签名打包**（`fnpack cert import` 导入开发者证书后 `fnpack build` 自动生成 `META-INF/signature.json`+`checksums.json`+`developer.crt`；`LOCAL=1` 走 `--nosign` 仅本地调试）；②**包名统一 `mike-hd123.<project>.share`**（入口 ID = `<appname>.panel`）；③**run-as root→package**。⚠️ 包名变更 = 新应用标识，旧安装无法原地升级（fnOS 按 appname 匹配升级路径），需卸载重装；**share 数据目录名（`vikunja`/`hyatlas`/`wechat-on-cloud`）与运行用户名保持不变**，重装后数据仍在原处。产物走主 Release `v2026.12.03`。

## 目录约定

```
<app>/
├── AGENT.md          # 本索引链接的 agent 须知
├── README.md         # 包说明（人读）
├── ICON.PNG / ICON_256.PNG
├── <app>.fpk         # 当前发布（历史版本包按需保留，与 fnpack.json releases 对齐）
├── manifest / build.sh（部分应用放在 src/fnos-native/ 等打包层里）
└── src/              # 上游源码 fork + 全部 NAS 适配改动
```

## 通用红线（所有子项目通用）

1. **版本号口径**：飞牛应用版本 = `上游版本-本地版本号`（如上游 1.6.0 → 飞牛 1.6.0-1）。**禁止修改上游项目自身的版本号**。本地修订号惯例：一个迭代一个号，不烧修订号；本机已装的同号 appcenter 判无更新，必要时才进位。
2. **改动只落源码仓库**：禁直接改运行时目录（`/vol1/@appcenter/*`、`/vol1|2/@appdata/*` 是运行时，只读参考）。
3. **交付流程**：改动 → 测试通过 → 用户实测 → 才 `git push`。产物落 `/vol2/1000/download/`，不自动安装。
4. **git 纪律**：一个版本迭代一个 commit；push 前可 `reset --soft <base>` 收敛碎片。禁 GitHub Contents API 逐文件推送（会产生碎片 commit + `<<<<<<<` 冲突残留）。`git push` 走代理：先 `unset http.lowspeedlimit http.lowspeedtime`，再 `git config --global --add http.https://github.com/.proxy http://127.0.0.1:7890`。force push 用 `--force-with-lease` 而非 `--force`；干前先 `git push --dry-run --force-with-lease` 给用户看要覆盖哪些 commit。
5. **sudo 必须先向用户确认**：fnOS 服务启停（appcenter-cli）同理——Fluxor 重启=全屋代理瞬断，须明确授权。
6. **安装卷**：fnOS 默认卷=空间1（default-volume=1）；`install-fpk` 不加 `-v` 装空间1，升级忽略 `-v` 沿用原卷。卷 id：vol1=空间1 / vol2=空间2；查 `app` 表 `install_volume_id` + `readlink /var/apps/<app>/target`。
7. **凭证禁入库**：NAS 口令走 `.env` 的 `FNOS_PASSWORD_B64`，不入代码/文档。

## 常见坑

- **GitHub Contents API 碎片**：逐文件推产生 100+ commit + 冲突标记残留 → 只能 force push 覆盖，别再用。
- **fnpack.json 索引滞后**：部分 releases 会落后于目录实况（历史遗留：ezbookkeeping 曾未录 2.0.0-1）。**发版收口必须同步** `fnpack.json` + 根 README 表格 + 历史包文件名。
- **桌面入口 404 / WS 426**：socket 型桌面入口 = `ui/config` 的 `gatewaySocket/gatewayPrefix` **和** manifest `micro_app=true` 两者缺一不可（vikunja 2.6.0-12 只加 micro_app 无 gatewaySocket 死路；emby-in-one 1.4.4-3 反之漏 micro_app 图标点击不通，1.4.4-4 起打包源固化）。
- **fnpack build 缺脚本 → 10111**：`cmd/` 9 脚本（install_init/install_callback/config_init/config_callback/main/uninstall_init/uninstall_callback 等）必须齐全。
- **fnpack 入口 ID ≤32 字符 + 必须以 appname 开头**：`desktop_applaunchname`/`ui/config` 键受此硬限。包名越长入口可用后缀越短——`mike-hd123.wechat-on-cloud.share`(32 字符) 已顶满、无法加 `.panel` 后缀，故云微取缩写包名 `mike-hd123.woc.share`(入口 `mike-hd123.woc.share.panel`=26 字符)。设计包名时先留入口后缀余量。
- **源目录禁留 `.bak*`**：`find` 命中源目录里的 `*.bak*` 会触发构建 FATAL。备份一律放专用目录（如 `.bak_20261203_rename/`），别放源文件旁。
- **上传 Release 资产两条坑**：①`?name=<file>&label=<中文>` 的 label 含空格会让 curl 直接 `URL bad format`（HTTP000 瞬败、根本没连），**别带 label 或先 URL-encode**；②透明代理隧道对 `uploads.github.com` 有 ~90KB/s 流量 policing，**超速跑（>100KB/s）会触发丢包掐连接**（SSL_ERROR_SYSCALL/60s 断），加 `--limit-rate 65k --resolve uploads.github.com:443:<fake-ip>` 稳速即可单连接传完（16MB@59KB/s 实测 201）。大资产别用 `--retry`（断点无法续传，重试从头），失败查 HTTP 码重跑整包。
- **fnOS 桌面图标缓存**：改包图标后桌面显示旧的=缓存问题，不是打包问题（fluxor 1.6.1-2 排查结论）。
- **fnOS install-fpk 升级忽略 `-v`**：升级时沿用原卷；卷迁移必须重装，不能靠升级切卷。

## 工具链（NAS 本机）

- Go：`/vol2/1000/workspace/tools/go1.27/bin`
- Node：`/vol1/@appcenter/nodejs_v24/bin`（或 `tools/node/bin`）
- npm（Hermes 环境正确姿势）：`unset NODE_ENV && npm install --include=dev --registry=https://registry.npmmirror.com --https-proxy=http://127.0.0.1:7890 --proxy=http://127.0.0.1:7890`，必要时 `NODE_OPTIONS=--dns-result-order=ipv4first`
- 外网代理：`http://127.0.0.1:7890`（走 mihomo/ClashLite，装/重启期间会断，直连操作先关代理）
- 打包：fnpack build（见 `app-template/AGENT.md`）
- SSH/凭证：NAS 口令走 `.env` 的 `FNOS_PASSWORD_B64`

## 上游同步流程（改任何应用前）

1. 查上游 release/commit（走 7890 代理打 GitHub API）
2. merge 上游 → 保住 fork 定制（**教训：fluxor 1fe7e7d 合并 1.5.0 时把本地 smart 三件套覆盖丢了**——合并必做"定制存活清单"逐条核对）
3. 构建 + 测试全绿 → 打 fpk
4. 用户实测通过
5. push + 同步 `fnpack.json` / 根 README 表格 / 历史包文件命名
