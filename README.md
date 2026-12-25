# FnDepot — Mike 的飞牛第三方应用源

飞牛 fnOS 外部应用源（schema_version 2），收录 4 个自打包应用 + 1 个打包模板。每个应用目录 = 图标 + 说明 + 上游源码 fork(`src/`)；fpk 二进制统一走 GitHub Release 分发，不进 git 跟踪。

开发规范见 [AGENT.md](./AGENT.md)。

## 添加源

fnOS 应用中心 → 设置 → 外部应用源 → 添加：

```
https://github.com/Mike-hd123/FnDepot
```

## 应用一览

| 应用（appname） | 版本 | 说明 | 上游项目 |
|---|---|---|---|
| **澎湃互联** `mike-hyper` | **1.3.0-1** | **自研**：HyperConnect 设备互传 + 文件共享（手机文件管理器「智能存储」） + 小米妙播接收端 + 应用内扫码登录；全零 root，SMB 走飞牛系统 smbd | **自研** |
| 云微(飞牛云微信) `mike-woc` | 1.8.0-1 | 飞牛原生运行微信（真双网） | [Gloridust/WechatOnCloud](https://github.com/Gloridust/WechatOnCloud) |
| HyAtlas(混元记忆) `mike-hd123.hyatlas.share` | 5.0.0-3 | AI 长期记忆系统 | [tuancookiez-hub/HyAtlas-Memory](https://github.com/tuancookiez-hub/HyAtlas-Memory) |
| 待办(Vikunja) `mike-vikunja` | 2.9.1-1 | 自托管待办面板 | [go-vikunja/vikunja](https://github.com/go-vikunja/vikunja) |
| `app-template` | — | 打包模板（非应用） | — |

> **自研应用**（不依赖上游，代码全部在本仓库 `hyper/` 下）：`mike-hyper`（澎湃互联）。
> 其余三款为上游项目的飞牛移植包，版本号中的 `-N` 为本仓库的打包修订号。
>
> **澎湃互联里的自研组件**（都是本仓库自己写的代码，包里不带任何第三方闭源二进制）：
>
> | 组件 | 位置 | 作用 |
> |---|---|---|
> | 妙播接收桥接 | `hyper/src/continuity-runtime-linux`（Rust） | 净室实现小米妙播发现/握手/RTSP 控制/MPEG-TS 音频接收，产物 `bin/miplay-rust-bridge` |
> | 接收内核 | `hyper/app/miplay_core` | PCM fanout、本机声卡、小爱音箱推流、WAV 出口（含停止投送即时收流） |
> | 文件服务 | `hyper/app/lyra-protocol` | 手机「智能存储」的 Lyra KCP 通道 + DFS 文件管理（含多账号软隔离） |
> | 互传内核 | `hyper/src/continuity-runtime-linux`（`mi-continuity-linux`） | HyperConnect headless：设备发现、发文件、收文件 |
> | 广播自检 | `hyper/tools/lyra-broadcast.sh` + `hyper/app/lyra-protocol/lyra_broadcast_check.py` | 广播唯一控制点：校验实例 ID / kcp 端口 / 版本号 / 128+256 记录一致 |

**【2026.12.3 更新】① 启用开发者签名打包**：全部 fpk 改由 `fnpack build` 用开发者证书签名（包内 `META-INF/` 含 `signature.json`+`checksums.json`+`developer.crt`），可在飞牛开发者中心验签分发；`LOCAL=1` 分支保留为未签名本地调试。② 统一包名：appname 统一为 `mike-hd123.<project>.share` 格式（入口 ID = `<appname>.panel`）。③ `run_as=package`：三应用均由 root 改为 package 权限运行（更符合最小权限）。**⚠️ 包名变更 = 新应用标识，旧安装无法原地升级，需先卸载旧版再装新版；share 数据目录名保持不变（`vikunja`/`hyatlas`/`wechat-on-cloud`），重装后数据仍在原处。**

**Fluxor** 已 2026-09 起不再维护（原 fork 分支 2026-09 全量下线，目录/commit/`fnpack.json` 记录均已清空）——请改用 [官方版 shuangji66/fluxor](https://github.com/shuangji66/fluxor)。

**Agent2API** 已 2026-12-03 退役（目录/`fnpack.json` 条目已删，不再自维护）——上游为闭源发行包 [aimod-cc/agent2api](https://github.com/aimod-cc/agent2api)，需要请直接用上游。

## 目录结构

```
FnDepot/
├── fnpack.json              # 源索引（V2 单文件模式，含 sha256+size）
├── AGENT.md                 # agent 开发规范
├── README.md                # 本文件（人读）
├── wechat-on-cloud/
│   ├── ICON.PNG / ICON_256.PNG / README.md / AGENT.md
│   ├── mike-hd123.woc.share.fpk（当前版本，签名）
│   └── src/                 # fork 上游源码 + 全部 NAS 适配改动
├── hyatlas/
│   └── ICON.PNG / ICON_256.PNG   # 仅图标；源码已迁出本仓库
├── vikunja/
│   ├── ICON.PNG / ICON_256.PNG / README.md / AGENT.md
│   ├── manifest / mike-hd123.vikunja.share.fpk（当前版本，签名）
│   └── src/                 # 打包层源码（manifest / ui-config / gateway_proxy.py）
├── app-template/
│   ├── ICON.PNG / ICON_256.PNG / README.md / AGENT.md
│   ├── build.sh / manifest / config / cmd / ui / wizard / sidecar
│   └── （复制本目录作为新应用脚手架，不进 fnpack.json）
└── docs/                    # 通用研究文档（fnOS API / Octopus 日志审计等）
```

## 打包说明

- 打包工具：fnOS 官方 `fnpack build -d <project-dir>`，需先 `fnpack cert import` 导入开发者证书，产物自动带开发者签名（`META-INF/` 三件套）；`LOCAL=1` 分支走 `--nosign` 仅本地调试。产物内 manifest appname/version 与 fnpack.json 一致。
- 各应用的源码 fork、NAS 适配改动与版本历史见对应子目录的 `README.md` / `AGENT.md`；版本与包 sha256 以 `fnpack.json` 为准。
- fpk 一律走 GitHub Release 分发，不进 git 跟踪；超 GitHub 限制的大文件（如模型三件套）同样不入库。
- 发布者：Mike · https://github.com/Mike-hd123
