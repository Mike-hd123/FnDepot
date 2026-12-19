# app/remote —— 设备控制运行时（HyperClix）

控制台的「设备控制」页通过 `/control/*` 反代到本目录下的两个二进制，它们跑在
`127.0.0.1:18082`，不额外对外开端口。源码在 `~/workspace/HyperClix`（MIT，上游
`ZeroFormStudio/HyperClix`），本目录只放构建产物。

打包前需要把这两个文件放进来（不提交进仓库，二进制太大）：

```bash
cd /vol2/1000/workspace/HyperClix
cargo build --release -p hyperclixd -p hyperclix-web
cp target/release/hyperclixd target/release/hyperclix-web \
   /vol2/1000/workspace/FnDepot/hyper/app/remote/
```

运行时约定：

| 项 | 值 |
|---|---|
| 端口 | `18082`（仅 127.0.0.1，可用 `HCX_PORT` 覆盖） |
| 账号数据 | `${VAR_DIR}/hcx-data/hyperclix/accounts/`（`XDG_DATA_HOME`） |
| 日志 | `${VAR_DIR}/remote.log` 与 `${VAR_DIR}/hcx-data/logs/` |
| PID | `${VAR_DIR}/remote.pid`（`dbus-run-session` 的进程组） |

账号数据不是自动生成的：HyperClix 需要先有一次小米扫码登录态。把
`~/.local/share/hyperclix/accounts/`（含 `index.json`）整目录拷到
`${VAR_DIR}/hcx-data/hyperclix/accounts/` 并 chown 给应用用户即可复用，
守护进程启动日志里会出现 `auto-loaded active account <id>`。

`cmd/main` 不主动拉起设备控制：由控制台按需 `POST /api/remote/start` 启动，
`POST /api/remote/stop` 收掉，应用停止时随进程组一起退出。
