# app-template — Agent 须知

> 项目说明见 [README.md](./README.md)。本文件只讲 agent 该做什么 / 红线 / 坑。

## 定位
fnOS 原生应用打包**标准模板**（非应用）：从 hyatlas / wechat-on-cloud / vikunja 现役结构提炼。住 FnDepot 仓库根，**不进 fnpack.json 索引、不打 fpk**。

## 用法
新应用上架 = 复制本目录 → 全局替换占位符 `<appname>` / `<share名>` / `<上游版本>-<本地版本号>` / `<PORT>` / `<显示名>` / `<username>` / `<主程序名>` / `<启动入口...>` / `<上游org>/<上游repo>` → 按 build.sh 注释填内容 → `MAIN_BIN=<主程序名> ./build.sh`。

## 结构要点
- `manifest`（INI 元信息）、`config/privilege`（run-as **package** + `username`/`groupname` 占位符）、`config/resource`（**data-share 声明** ← 数据落 share 的唯一入口）
- `ui/config`（裸端口入口）/ `ui/config.gateway`（统一网关入口）：.url iframe，**TAG 协议自适应，禁硬编码 http**
- `wizard/`：install（收集端口/地址/密钥）+ config（应用设置，改完原子写 env 并重启）+ uninstall（radio 保留/清除数据双选）。field 名 = 环境变量名，**必须 `wizard_` 前缀，禁 `TRIM_`**
- `cmd/` 9 脚本必须齐全（缺任一 → 10111 / fnpack build 直接报错）；main 管 start/stop/status + PID 文件 + **TRIM_PKGVAR 日志**（不是数据），启动前 source `$TRIM_PKGVAR/env`

## 数据落点（官方明文，红线）
- **应用数据必须放 share**：`config/resource` 声明 `data-share.shares[].name` → fnOS 安装时**自动创建目录并自动授 Windows ACL**，不用 `mkdir`、不用 `chmod`、不用 root
- **绝不用 `@appcenter` 放任何要留的东西**：**升级也会整体替换**（不只是卸载）。实测 Emby 的 `config.yaml` 放在 `@appcenter/<app>/config/` 被一次重装抹掉，应用直接瘫了半天
- **`@appdata`（TRIM_PKGVAR）只放日志/PID/临时运行文件**，配置真身与 DB/附件一律进 share（用户在文件管理器里看得见、改得了、重装还在）
- 目录解析用两跳：`/var/apps/<app>/shares/<share名>`（fnOS 维护的软链，永远指向真实卷，优先）→ `${TRIM_DATA_SHARE_PATHS%%:*}`（官方取**首段**写法）
  - ⚠️ `dirname $TRIM_DATA_SHARE_PATHS` 是**错的**：安装阶段该变量还是未落卷的占位路径（实测 `/vol0/@appshare/...`），拼出来的目录不存在也建不动
  - ⚠️ 四个生命周期脚本**各带一份** `resolve_share_root`，不 `source` 兄弟文件（卸载阶段 `cmd/` 可能已被清）
- ⚠️ 官方文档写 `share/` 单数，实测是 `shares/` 复数，以实测为准

## 红线
- **端口优先级 = env 的 `PORT` > `manifest service_port`（`$TRIM_SERVICE_PORT`）> 模板默认 `<PORT>`**。`cmd/main` 启动前 source `$TRIM_PKGVAR/env`，再注入/覆盖应用自己的配置；不要只依赖应用读环境变量。很多应用配置文件优先级高于环境变量（实测 Emby：manifest 18096、config 8096 → 监听 8096，裸端口拒连）。
- 注入配置要按应用解析器的规矩来，不能想当然按 YAML 语义：Emby-In-One 用的是自制行解析器（0 缩进切 section、`dataDir` 只认 0 缩进），`dataDir` 插到 `server:` 后面虽然能跑，但文件在人眼里就是坏的，换成真 YAML 解析器直接炸。**追加到文件末尾**最稳，且必须幂等（先删旧的再追加）。
- 模板本身慎改：改了要回归验证 build.sh 占位符替换逻辑

- 打包部署全流程知识 → 现役 `fn-fpk` 技能：`/vol1/@appshare/Harness/.dsh/skills/yjkj-fn-fpk/SKILL.md`

## 模板维护红线
- **不要把 `.bak*` 放进 app-template**：build.sh 的备份闸门会 FATAL；模板自身的旧备份请放仓库外 `.backup/`。
- 改 build.sh / 占位符后必须回归：`bash -n build.sh` + 复制到 /tmp 替换占位符 + `SIGN=0` 试打包。
- 模板要尽量通用：不要把某个具体应用的主程序名、端口、用户名写死。
