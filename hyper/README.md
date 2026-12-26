# mike-hyper — 澎湃互联（fnOS 原生应用）

> 单入口精简应用；源码在 `/vol2/1000/workspace/FnDepot/mike-hyper`。改源码后同步运行时，不自动装、不自动提交开发者中心审核。

## 组成

- **HyperConnect headless**：Rust 源码 `src/continuity-runtime-linux`（`wire.rs` 标识 `b"macOS standalone"`），产物 `app/mike-hyper-core`。`HC_HEADLESS=1`、独立 `$VAR/hc.sock` 与 `$VAR/hc-data`，不触碰 `/tmp/hc-midrop.sock`。只保留设备发现、发送文件、接收文件/目录。
- **单页控制台**：`app/server/console.py`（Python 标准库，监听 `0.0.0.0:18081`，供 fnOS port 入口访问）+ `app/server/web`（中文蓝色单页：设备互传 / MiPlay 接收端 / 小米账号 / 设置）。`ui/config` 只有 `mike-hyper.panel` 一个入口；无 MiPlay 独立入口。
- **MiPlay core（默认）**：`app/miplay_core`，负责 AirPlay 接收、PCM fanout、本机 ALSA sink、小米音箱 URL 推流、WAV HTTP 出口（18821）。`cmd/main` 默认 `MIPLAY_ENGINE=core`；旧 `mixplay.cli` 保留为回滚路径，设 `MIPLAY_ENGINE=mixplay` 即可切回。
- **生命周期**：`cmd/main` 管 Web + HC + MiPlay 子服务；PID/日志在 `$TRIM_PKGVAR`；错误写 `$TRIM_TEMP_LOGFILE`；数据在 share（两跳解析）。`config/privilege` 用 `join-groups: [audio]` 让应用用户加入声卡组；`cmd/main` 启动前用 `id -nG` 复核，缺失则写日志并跳过 MiPlay（文件互传不受影响）。

## 接收目录（可配置）

- 向导字段 `wizard_receive_dir`（安装/设置向导）→ `$TRIM_PKGVAR/env` 的 `RECEIVE_DIR`；控制台「设置」也能改并重启。
- 绝对/可写校验 + 写探针；HC 经 `interconnect.setFeatureSetting(fileTransferSaveDirectory=RECEIVE_DIR)` 精确落盘；**旧目录文件不搬迁**。
- 控制台选目录走飞牛官方 `pickUserFile({directory:true})`；独立 Web 页面走 `/app-auth/pick-user-file`，回调 `method=pickUserFile&status=success&path=[...]`。

## 飞牛文件授权（重要）

- 接收目录：`pickUserFile({directory:true})`，当前用户授权目录（单选）。
- 发送文件：`pickUserFile({directory:false,multiple:true})`，文件授权结果直接使用回调 `path`；**不会**出现在 `getUserAccessibleFolders`。
- `pickSharedFile` 只适合管理员授权固定目录，普通用户会 `access_denied`，不再作为默认入口。
- `config/resource` 需要：
  ```json
  "api-scope": ["trim.file.sharedAccess", "trim.file.userAccess"]
  ```
- `manifest` 需要 `micro_app = true`。
- 独立 Web 页面走官方路由 `/app-auth/pick-user-file`，`redirectUri` 用当前页，`state` 存 sessionStorage；回调解析 `method` / `status` / `path` / `state` / `error`。
- Scope 不只在 `config/resource`：应用中心 DB 的 `appcenter.app_scopes` / `appcenter.app_auth.api_scope` 也要有记录。同版本 `install-fpk` 不会重建注册，需升版本或补 DB 后重启应用。
- **本机 fnOS 1.2.0602 没有 `/app-auth` 路由（实测 404）**：不要依赖它。应用入口必须走统一网关 `/app/mike-hyper`，页面在宿主内直接调 `pickFile` + `authorizeSharedFile`（云微同款）；`console.py` 在 `${TRIM_APPDEST}/app.sock` 提供转发 socket。
- **必须同时是微应用**：`manifest` 写 `micro_app = true` 只够新装；已装应用还要确认 app-center 的 `app.micro_app=t`。同版本重装不会刷新这条记录，否则页面虽能打开，但 `TrimApp.ready()` 会等不到宿主桥，报「飞牛宿主桥超时」。

## MiPlay 音箱与声卡

- 输出设备按小米家庭分组；同一时间只能选一个家庭，前端跨家庭勾选自动取消，后端保存二次拦截。
- 声卡选择在输出设备区，勾选「本机」后才可改；支持多选，`local_speaker.devices[]` 写多个 `alsa_devices`，core 建 `local0/local1...` 多个 sink。
- 「广播名称」面板的开关控制 MiPlay 服务启停；关闭保存时跳过声卡探测（避免 core 占用声卡导致 `Device or resource busy`）。
- 音箱推流地址必须是 NAS 局域网地址，不能是 `127.0.0.1`：
  ```bash
  # cmd/main 注入
  MIKE_MIPLAY_ADVERTISE_HOST="$(hostname -I | awk '{print $1}')"
  ```
  core 日志应显示 `http://192.168.x.x:18821/stream/live.wav`；音箱拉 `http://192.168.x.x:18821/stream/<did>/live.wav`。
- 只重试本次 fanout 真正推送过的音箱，未勾选/离线设备不再制造无关重试。

## 构建

```bash
cd /vol2/1000/workspace/FnDepot/mike-hyper
MAIN_BIN=mike-hyper-core SIGN=1 ARCH=x86 \
  bash build.sh /vol2/1000/workspace/mike-hyper-1.2.0-2-x86.fpk
```

产物默认落 `/vol2/1000/download/`；`fnpack` 自检在 `build.sh` 末尾。Rust 重新编译：

```bash
export PATH="$HOME/.cargo/bin:$PATH"
cd src/continuity-runtime-linux && cargo build --release --offline
cp target/release/mi-continuity-linux ../../app/mike-hyper-core
```

## 运行时同步

```bash
# 源码 → 运行时（示例，按实际改动文件）
sudo cp app/server/console.py /vol2/@appcenter/mike-hyper/server/console.py
sudo cp app/server/web/* /vol2/@appcenter/mike-hyper/server/web/
sudo cp app/miplay_core/*.py /vol2/@appcenter/mike-hyper/miplay_core/
sudo cp cmd/main /var/apps/mike-hyper/cmd/main
sudo appcenter-cli restart mike-hyper
```

改完先跑：

```bash
python3 -m py_compile app/server/console.py app/miplay_core/*.py
bash -n cmd/main
node --input-type=module --check < app/server/web/app.js
```

---

## 后续优化方案：多用户改造第二批（文件管理 / 备份 / 设置作用域）

> 2026-12-26 用户拍板的作用域口径。第一批（c34bed8 + 未提交改动）已把「授权通路」「互传/妙播收归管理员」「备份跨用户泄露」处理掉；
> 本批只做**作用域纠正**与**设置按用户拆分**，不再动授权链路本身。

### 一、作用域总表（唯一的判断依据）

| 功能 | 自己管什么 | 设置归属 | 数据落点 |
|---|---|---|---|
| **备份** | 备份根目录（用户自己授权自己的）、保留份数、定时、清理、校验 | **每个 fnOS 用户一份** | `<备份根>/device/<设备>/…` |
| **文件管理** | 授权目录**列表（可多个）**，互相独立，可增删 | 每个用户一份 | 软链投影进备份设备目录 |
| **互传** | 接收目录；默认**追加**到文件管理列表 | 本批不做多用户（先保持管理员） | 接收目录 |
| **功能开关**（各服务启停） | 启停状态 | **全局（管理员）** | — |
| **米家 = 妙播里的收流音箱** | 收流音箱选择 | **全局** | — |
| 妙播 / 小米账号 / 互传界面 | 设备级 | 全局（管理员） | — |

三条铁律：

1. **备份根是基准**。文件管理授权目录只是「投影源」，软链到 `<备份根>/device/<设备>/<目录名>`；备份容器**只认备份设置里的 path**，不看文件管理授权了哪些目录。
2. **文件管理可多目录**。一次授权只是往列表里加一项，**不得**顺带改写备份根 / SMB 共享根 / 迁移目标。
3. **设置除「功能开关」与「米家收流音箱」外，全部按 fnOS 用户单独存**，管理员不例外（管理员也只看到自己那份）。

### 二、P0：作用域纠正

| # | 现状（错的） | 改法 | 涉及位置 |
|---|---|---|---|
| 1 | `/api/fileshare/claim` 首次授权就 `users_map.set_storage(uid, data_root=norm)`，把它变成全局 `dataRoot`，备份/SMB/迁移全跟着走 | claim 只把目录**追加进该用户的文件管理列表**（`users_map` 增 `folders: []`，去重、可删）；`dataRoot` 概念降级为「列表第一项」，仅供兼容旧逻辑读取 | `console.py` claim 处理、`users_map.py` |
| 2 | `backup_info._container_dir()` 跟 `dataRoot` 走 | 只认**备份设置里的 path**（按 uid 存）；未设置时回落到该用户第一个授权目录并在界面提示「请在备份页设定备份目录」 | `backup_info.py` `_container_dir()` / `_find_backup_root()` |
| 3 | 互传接收目录是全局单值 `RECEIVE_DIR` | 保持全局（本批不做多用户），但**保存后默认追加**进当前用户的文件管理列表 | `console.py` 接收目录保存处 |
| 4 | `logging.json`、`backup-state.json` 的 `settings` 全局一份 | 落 `var/user-settings/<uid>.json`：日志等级/保留天数、删除方式、备份保留份数/定时/跨设备恢复、广播名等；`backup_info.settings_view/update_settings/schedule_status`、`console.delete_mode` 全部读该文件（无 scope 时回落到全局旧键，兼容老数据） | 新增 `user_settings.py`（或 `users_map.py` 内助手）+ `backup_info.py` + `console.py` |
| 5 | 顶部 55px 工具条 + 4 个状态胶囊的「统一入口」 | 恢复三块各自入口：参考 `git show 08cafdd:hyper/app/server/web/index.html` 的 `<header class="hero">`；备份页、文件管理页各自带自己的状态与操作，不再共用一条工具条 | `web/index.html`、`web/app.js`、`web/style.css` |

### 三、P1：界面与文案（跟随 P0）

- 文件管理页：「授权目录」做成**列表**，每行显示目录、投影目标 `<备份根>/device/<设备>/<目录名>`、是否可读、删除按钮；底部一句「备份目录在『备份』页单独设置，与本页无关」。
- 备份页：空状态改成「还没设定你的备份目录 → 去设定」（不再是「去授权」）；设定后回显自己的 path，**永不回显别人的**。
- 设置页：标题旁标注「以下设置仅对你（`<用户名>`）生效；功能开关与米家为全局」。

### 四、验证清单（每项都要实测，不许只看代码）

1. hd123 连续授权两个目录 → 文件管理列表出现两项，`shares/1002.conf` 的 `[XiaomiStorage] path=` 仍等于**他自己的备份根**，未被授权目录改写。
2. 手机连 `XiaomiStorage`：能看到 `<备份根>/device/<设备>/` 下两条软链；DFS 日志无 `Storage symlink escape`。
3. hd123 改备份保留份数 → mike 的保留份数不变；两人各自的 `var/user-settings/<uid>.json` 独立。
4. hd123 打 `/api/backup/info`、`/api/backup/accounts`、`/api/backup/reception`：`K60 Pro` / `1501373853` / `/vol2/1000` 三个标记必须为零。
5. 非管理员 nav 只剩 文件管理 / 备份 / 设置；互传、妙播、控制、用户管理全部不可见且接口 403。

### 五、已知坑（改之前先看）

- `sudo cp` 到 `/vol2/@appcenter/mike-hyper/` 之后**必须** `chown mike-hyper:mike-hyper`；用 root 改过 `var/*.json` 也要 chown 回应用，否则 `load_backup_accounts()` 吞 `OSError` 返回空。
- 前端 `app.js` 的 `USER_POST_ALLOWED` 是**普通用户 POST 白名单**：漏一个接口，`api()` 会直接返回「仅管理员可执行此操作」而**不发请求**（后端零日志）。新增普通用户可写的接口必须同时加进名单。
- 前端改动必须同步 `index.html` 的 `?v=` 与 `APP_VERSION` 常量；飞牛桌面窗口不刷新会一直跑旧 JS。
- 应用解析 samba 配置时要把 include 目标里的 `%Y` / `%U` 替换掉；samba 每次连接都会重读 `%Y.conf`，改完不需 reload。
- 排障打点：`POST /api/diag/client` → 日志实际路径 `$SHARE_ROOT/log/app.log`（`/var/apps/mike-hyper/shares/mike-hyper/log/app.log`），**不是** `@appdata/mike-hyper/app.log`。
- 静态扫描 `do_GET/do_POST` 分支判断权限不可靠（大量逻辑在函数内部），必须用 `X-Trim-Userid` / `X-Trim-Isadmin` 头实测接口。
