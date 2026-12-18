# mike-hyper — Agent 须知

红线（继承 FnDepot 交付铁律）：
- 改动只落源码 `/vol2/1000/workspace/FnDepot/mike-hyper`，禁改运行时 `/vol2/@appcenter/mike-hyper`；
- 不 commit、不 push、不自动安装；产物只落 `/vol2/1000/download/`；
- 备份放 `FnDepot/.backup`，包内禁 `.bak` / `__pycache__`；
- 构建：`MAIN_BIN=mike-hyper-core SIGN=1 ARCH=x86 bash build.sh`（单入口 ui/config，无 gateway 模式）。

关键设计：
- `cmd/main` 是总控；PID 文件在 `$TRIM_PKGVAR`；数据（含接收目录）在 share，两跳解析。
- HC headless 的 `--socket` 只能 accept 一次连接；Web 后端保持长连接，断线时调 `cmd/main hc-restart` 重建。
- 接收目录字段 `wizard_receive_dir` → env `RECEIVE_DIR` → `cmd/main` 校验 → HC `setFeatureSetting(fileTransferSaveDirectory)`；改目录后重启，不搬迁旧文件。
- 单入口：`app/ui/config` 仅 `mike-hyper.panel`；绝不恢复 MiPlay 独立入口 / `gateway_fnos.py` / `/app/mike-hyper/mixplay`。
- MiPlay 只作本机接收服务：`mixplay.cli serve` + `MIXPLAY_WEB_BIND=127.0.0.1`，配置在 `share/mixplay/config/config.json` 的 `local_speaker.device`（aplay `-D` 值）。声卡 API 用 `aplay -D … -t raw -f cd /dev/null` 零字节打开探针，失败必须写 `$TRIM_TEMP_LOGFILE`。
- `install_callback` 把 `$TRIM_USERNAME` 加进 `audio` 组；`cmd/main` 启动前 `id -nG` 复核，缺失写错误提示且不启动 MiPlay（文件互传可用）。
- 包体精简：不打包 `app/mixplay/wheels`、`app/mixplay/ui`、pip / PIL / pystray / Xlib / `mixplay.desktop.py`；保留 `.venv` 和 MiPlay 内部 Web 文件。
- 图标蓝色设备互联风格：`ICON.PNG`(64)、`ICON_256.PNG`(256)、`ui/images/icon-64.png`/`icon-256.png`/`icon_64.png`/`icon_256.png` 同源一致。
