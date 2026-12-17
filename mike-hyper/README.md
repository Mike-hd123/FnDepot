# mike-hyper — 澎湃互联精简版（fnOS 原生应用）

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
