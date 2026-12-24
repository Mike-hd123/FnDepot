//! 音箱推流的最小命令行入口（集成验证用）。
//!
//! 流程：`qr` 扫码拿账号级 passToken → `mint` 换 micoapi 令牌 → `serve` 起流 → `push` 让音箱去拉。
//!
//! 环境变量 `MH_MUSIC_DIR` 指定数据目录（默认 `/vol2/@appdata/mike-hyper/music`），
//! `MH_OUTPUTS` 指定界面勾选文件（默认数据目录上一层的 `miplay_outputs.json`）。

use mi_continuity_linux::{
    account,
    music::{
        login,
        mina::{self, Mina},
        wav_server::{self, LiveStream},
    },
};
use serde_json::Value;
use std::{
    collections::HashMap,
    net::SocketAddr,
    path::PathBuf,
    sync::{Arc, Mutex},
    thread,
    time::{Duration, Instant},
};

fn data_dir() -> PathBuf {
    PathBuf::from(
        std::env::var("MH_MUSIC_DIR").unwrap_or_else(|_| "/vol2/@appdata/mike-hyper/music".to_owned()),
    )
}

fn pass_token_path() -> PathBuf {
    data_dir().join("pass-token.json")
}

fn outputs_path() -> PathBuf {
    std::env::var("MH_OUTPUTS")
        .map(PathBuf::from)
        .unwrap_or_else(|_| data_dir().join("../miplay_outputs.json"))
}

fn session_for(sid: &str) -> anyhow::Result<account::Session> {
    let path = account::session_path(&data_dir(), sid);
    if !path.exists() {
        anyhow::bail!(
            "还没有 {sid} 的会话。先跑 `mh-speaker qr` 扫码，再跑 `mh-speaker mint {sid}`"
        );
    }
    account::read_session_for(&path, sid)
}

fn usage() -> ! {
    eprintln!(
        "用法:\n\
         \x20 mh-speaker qr                        扫码绑定账号（打印二维码内容后轮询）\n\
         \x20 mh-speaker mint [sid]                用 passToken 换令牌，默认 micoapi\n\
         \x20 mh-speaker devices                   列出账号下的音箱\n\
         \x20 mh-speaker push <url> [音箱]         让音箱去拉这个 URL 播放\n\
         \x20 mh-speaker stop|play|pause [音箱]    播放控制（可多台）\n\
         \x20 mh-speaker volume <0-100> [音箱]     音量（可多台，同值）\n\
         \x20 mh-speaker say <文本> [音箱]         TTS 播报\n\
         \x20 mh-speaker status [音箱]            读播放位置/音量（校时用）\n\
         \x20 mh-speaker serve <端口> [循环wav]    起 live.wav 流（可带 ?d=毫秒 做补偿）\n\
         \n[音箱] 可写 @selected（界面勾选）、@all、或逗号分隔的名字/did。\n\
         同步补偿：数据目录下 sync-offsets.json 形如 {{\"842160533\": 400}}（毫秒）。\n\
         数据目录: MH_MUSIC_DIR（默认 /vol2/@appdata/mike-hyper/music）"
    );
    std::process::exit(2);
}

fn main() -> anyhow::Result<()> {
    let args: Vec<String> = std::env::args().skip(1).collect();
    let Some(command) = args.first().map(String::as_str) else {
        usage()
    };
    match command {
        "qr" => {
            let qr = login::start_qr()?;
            println!("QR_URL {}", qr.login_url);
            println!("把上面这行渲染成二维码，用米家 App 扫");
            loop {
                thread::sleep(Duration::from_secs(2));
                match login::poll_qr(&qr.lp)? {
                    Some((user_id, token)) => {
                        login::save_pass_token(&pass_token_path(), &user_id, &token)?;
                        println!("QR_OK userId={user_id}");
                        return Ok(());
                    }
                    None => continue,
                }
            }
        }
        "mint" => {
            let sid = args.get(1).map(String::as_str).unwrap_or("micoapi");
            let (user_id, pass_token) = login::load_pass_token(&pass_token_path())?;
            let session = login::mint_session(&data_dir(), &user_id, &pass_token, sid)?;
            println!(
                "MINT_OK sid={} userId={} serviceToken={} 字节",
                session.sid,
                session.user_id,
                session.service_token.len()
            );
            Ok(())
        }
        "devices" => {
            let client = Mina::from_session(&session_for("micoapi")?)?;
            for device in client.device_list()? {
                println!(
                    "{:<38} {:<6} {:<12} {}",
                    text(&device, "deviceID"),
                    text(&device, "hardware"),
                    text(&device, "name"),
                    text(&device, "miotDID")
                );
            }
            Ok(())
        }
        "push" | "stop" | "play" | "pause" | "volume" | "say" | "status" => {
            let client = Mina::from_session(&session_for("micoapi")?)?;
            let devices = client.device_list()?;
            // 带参数的：mh-speaker <cmd> <参数> [音箱]；不带的：mh-speaker <cmd> [音箱]
            let (payload, target) = match command {
                "push" | "volume" | "say" => (args.get(1).cloned(), args.get(2).map(String::as_str)),
                _ => (None, args.get(1).map(String::as_str)),
            };
            if command == "push" && payload.is_none() {
                anyhow::bail!("push 需要 URL");
            }
            let multi = matches!(command, "push" | "stop" | "volume" | "status");
            let targets = if multi {
                resolve_targets(&devices, target)?
            } else {
                vec![mina::pick_device(&devices, target)?]
            };

            let offsets = sync_offsets();
            let outcomes: Vec<(String, anyhow::Result<String>)> = thread::scope(|scope| {
                let handles: Vec<_> = targets
                    .iter()
                    .map(|device| {
                        let did = text(device, "deviceID").to_owned();
                        let mid = text(device, "miotDID").to_owned();
                        let name = text(device, "name").to_owned();
                        let url = payload.clone();
                        let level = payload.clone();
                        let client = &client;
                        let delay = offsets.get(&mid).copied();
                        scope.spawn(move || {
                            let result = match command {
                                "push" => {
                                    let base = url.clone().unwrap_or_default();
                                    let target_url = match delay {
                                        Some(ms) if ms > 0 => with_delay(&base, ms),
                                        _ => base,
                                    };
                                    // audio_id 按 miotDID 派生（对齐 MixPlay audio_id_for 用 target.did=miotDID）
                                    let aid = mina::audio_id_for(&mid);
                                    client
                                        .play(&did, &target_url, &aid)
                                        .map(|value| trim_result(&value))
                                }
                                "stop" | "play" | "pause" => client
                                    .play_operation(&did, command)
                                    .map(|value| trim_result(&value)),
                                "volume" => match level.as_deref().unwrap_or("0").parse::<u32>() {
                                    Ok(parsed) => {
                                        client.set_volume(&did, parsed).map(|value| trim_result(&value))
                                    }
                                    Err(_) => Err(anyhow::anyhow!("volume 需要 0-100")),
                                },
                                "say" => client
                                    .say(&did, level.as_deref().unwrap_or_default())
                                    .map(|value| trim_result(&value)),
                                _ => client
                                    .play_status(&did)
                                    .map(|value| format_status(&value)),
                            };
                            (name, result)
                        })
                    })
                    .collect();
                handles
                    .into_iter()
                    .map(|handle| {
                        handle
                            .join()
                            .unwrap_or_else(|_| ("?".to_owned(), Err(anyhow::anyhow!("线程异常"))))
                    })
                    .collect()
            });

            let mut failures = 0usize;
            for (name, outcome) in outcomes {
                match outcome {
                    Ok(summary) => println!("{command} -> {name} : {summary}"),
                    Err(err) => {
                        failures += 1;
                        eprintln!("{command} -> {name} 失败：{err}");
                    }
                }
            }
            anyhow::ensure!(failures == 0, "{failures} 台音箱失败");
            Ok(())
        }
        "serve" => {
            let port: u16 = args.get(1).and_then(|p| p.parse().ok()).unwrap_or(8099);
            // 第三个参数起：--pcm host:port（上游 PCM 源）或某个 wav 文件（循环喂，测试用）
            let mut pcm_addr: Option<String> = None;
            let mut wav_feed: Option<String> = None;
            let mut index = 2;
            while index < args.len() {
                match args[index].as_str() {
                    "--pcm" => {
                        pcm_addr = args.get(index + 1).cloned();
                        index += 2;
                    }
                    other => {
                        if let Some(rest) = other.strip_prefix("--pcm=") {
                            pcm_addr = Some(rest.to_owned());
                        } else {
                            wav_feed = Some(other.to_owned());
                        }
                        index += 1;
                    }
                }
            }

            let stream = LiveStream::new(48_000);
            // 审核要求：默认只绑本机 LAN 地址，避免 0.0.0.0 / IPv6 全域暴露。
            // 音箱按 local_ip() 拼拉流 URL，绑到该地址不影响播放；MH_SPEAKER_BIND 可覆盖。
            let bind_host = std::env::var("MH_SPEAKER_BIND")
                .ok()
                .map(|v| v.trim().to_owned())
                .filter(|v| !v.is_empty())
                .unwrap_or_else(local_ip);
            let bind_ip: std::net::IpAddr = bind_host
                .parse()
                .map_err(|_| anyhow::anyhow!("MH_SPEAKER_BIND 需要 IP 地址，收到 {bind_host}"))?;
            let addr: SocketAddr = (bind_ip, port).into();
            stream.serve(addr)?;
            let base = format!("http://{}:{port}", local_ip());
            println!("SERVE_OK {base}/live.wav");

            let auto = auto_push_callback(base.clone());
            if let Some(source) = pcm_addr {
                let target: SocketAddr = source
                    .parse()
                    .map_err(|_| anyhow::anyhow!("--pcm 需要 host:port，收到 {source}"))?;
                wav_server::pcm_client(Arc::clone(&stream), target, auto);
                println!("PCM_SOURCE 已连接上游 {source}（开播自动下发 @selected）");
            } else if let Some(path) = wav_feed {
                let pcm = read_wav_pcm(&path)?;
                println!("循环喂 {} 字节 PCM（测试模式，不自动下发）", pcm.len());
                loop {
                    for chunk in pcm.chunks(48_000 * 4 / 10) {
                        stream.push(chunk);
                        thread::sleep(Duration::from_millis(100));
                    }
                }
            } else {
                println!("没给 PCM 源（用 --pcm host:port 或 wav 文件），流是空的");
            }
            loop {
                thread::sleep(Duration::from_secs(3600));
            }
        }
        _ => usage(),
    }
}

fn text<'a>(value: &'a Value, key: &str) -> &'a str {
    value.get(key).and_then(Value::as_str).unwrap_or("-")
}

/// 只保留 code，避免把云端长文案刷满屏
fn trim_result(value: &Value) -> String {
    match value.get("code").and_then(Value::as_i64) {
        Some(code) => format!("code {code}"),
        None => value.to_string(),
    }
}

fn format_status(value: &Value) -> String {
    let info = value.get("data").and_then(|data| data.get("info")).and_then(Value::as_str);
    let Some(info) = info else {
        return trim_result(value);
    };
    let parsed: Value = serde_json::from_str(info).unwrap_or(Value::Null);
    let position = parsed
        .pointer("/play_song_detail/position")
        .and_then(Value::as_i64)
        .unwrap_or(-1);
    format!(
        "pos={}ms volume={} status={}",
        position,
        parsed.get("volume").and_then(Value::as_i64).unwrap_or(-1),
        parsed.get("status").and_then(Value::as_i64).unwrap_or(-1)
    )
}

/// 解析要下发哪些音箱：@selected=界面勾选的、@all=全部、否则按名字/did（可逗号分隔）。
fn resolve_targets<'a>(devices: &'a [Value], spec: Option<&str>) -> anyhow::Result<Vec<&'a Value>> {
    match spec {
        None => Ok(vec![mina::pick_device(devices, None)?]),
        Some("@all") => Ok(devices.iter().collect()),
        Some("@selected") => {
            let path = outputs_path();
            let text = std::fs::read_to_string(&path)
                .map_err(|err| anyhow::anyhow!("读不到界面勾选（{}）：{err}", path.display()))?;
            let value: Value = serde_json::from_str(&text)?;
            let wanted: Vec<String> = value
                .get("outputs")
                .and_then(Value::as_array)
                .map(|list| list.iter().filter_map(|item| item.as_str().map(str::to_owned)).collect())
                .unwrap_or_default();
            let picked: Vec<&Value> = devices
                .iter()
                .filter(|device| wanted.iter().any(|w| mina::device_matches(device, w)))
                .collect();
            anyhow::ensure!(!picked.is_empty(), "界面勾选里没有匹配上的音箱（{wanted:?}）");
            Ok(picked)
        }
        Some(spec) => {
            let mut picked: Vec<&Value> = Vec::new();
            for needle in spec.split(',').map(str::trim).filter(|item| !item.is_empty()) {
                let mut found = mina::devices_matching(devices, needle);
                anyhow::ensure!(!found.is_empty(), "没找到匹配 “{needle}” 的音箱");
                picked.append(&mut found);
            }
            Ok(picked)
        }
    }
}

/// 每台音箱的时间轴补偿：`{"842160533": 400}`（米家 did → 毫秒）。
fn sync_offsets() -> HashMap<String, u32> {
    let path = data_dir().join("sync-offsets.json");
    let Ok(text) = std::fs::read_to_string(path) else {
        return HashMap::new();
    };
    let Ok(value) = serde_json::from_str::<Value>(&text) else {
        return HashMap::new();
    };
    value
        .as_object()
        .map(|map| {
            map.iter()
                .filter_map(|(key, item)| item.as_u64().map(|ms| (key.clone(), ms as u32)))
                .collect()
        })
        .unwrap_or_default()
}

/// 给 URL 追加（或覆盖）补偿参数 `d=`。
fn with_delay(url: &str, ms: u32) -> String {
    let base = url.split("d=").next().unwrap_or(url).trim_end_matches(['?', '&']);
    if base.contains('?') {
        format!("{base}&d={ms}")
    } else {
        format!("{base}?d={ms}")
    }
}

/// 开播自动下发：收到 PCM 就（节流地）为界面勾选的音箱下发流 URL。
fn auto_push_callback(base: String) -> Arc<dyn Fn() + Send + Sync> {
    let last = Arc::new(Mutex::new(Instant::now() - Duration::from_secs(600)));
    Arc::new(move || {
        // 节流：8 秒内不重复下发
        {
            let mut guard = last.lock().unwrap();
            if guard.elapsed() < Duration::from_secs(8) {
                return;
            }
            *guard = Instant::now();
        }
        let base = base.clone();
        thread::spawn(move || match auto_push(&base) {
            Ok(names) if !names.is_empty() => println!("AUTO_PUSH -> {}", names.join(", ")),
            Ok(_) => {}
            Err(err) => eprintln!("AUTO_PUSH 失败：{err}"),
        });
    })
}

/// 为勾选音箱下发纯流 URL（**不带 query**，与 MixPlay 一致）：
/// 音箱自己带 session_id/_ts 回连，服务器只管保持流存活。
fn auto_push(base: &str) -> anyhow::Result<Vec<String>> {
    let client = Mina::from_session(&session_for("micoapi")?)?;
    let devices = client.device_list()?;
    let targets = resolve_targets(&devices, Some("@selected"))?;
    let offsets = sync_offsets();
    let mut names = Vec::new();
    thread::scope(|scope| {
        for device in &targets {
            // play 寻址用 deviceID（米家 API 认这个），URL did 段用 miotDID。
            let did = text(device, "deviceID").to_owned();
            let mid = text(device, "miotDID").to_owned();
            let name = text(device, "name").to_owned();
            let mut url = stream_url(base, &mid);
            let delay = offsets.get(&mid).copied().unwrap_or(0);
            if delay > 0 {
                url = with_delay(&url, delay);
            }
            names.push(name.clone());
            let client = &client;
            scope.spawn(move || {
                // audio_id 按 miotDID 派生（对齐 MixPlay audio_id_for 用 target.did=miotDID）
                let aid = mina::audio_id_for(&mid);
                if let Err(err) = client.play(&did, &url, &aid) {
                    eprintln!("AUTO_PUSH -> {name} 失败：{err}");
                }
            });
        }
    });
    Ok(names)
}

/// 音箱拉流的 URL：`/stream/<miotDID>/live.wav`，**不带 query**（与 MixPlay 一致）。
fn stream_url(base: &str, did: &str) -> String {
    format!("{base}/stream/{did}/live.wav")
}

/// 音箱要访问的地址：优先 MH_PUBLIC_IP，否则探测本机出口 IP。
fn local_ip() -> String {
    if let Ok(value) = std::env::var("MH_PUBLIC_IP") {
        if !value.trim().is_empty() {
            return value.trim().to_owned();
        }
    }
    std::net::UdpSocket::bind("0.0.0.0:0")
        .and_then(|socket| {
            socket.connect("192.168.5.1:80")?;
            socket.local_addr()
        })
        .map(|addr| addr.ip().to_string())
        .unwrap_or_else(|_| "127.0.0.1".to_owned())
}

/// 读 wav 的 data 段（只取 PCM 原始字节）。
fn read_wav_pcm(path: &str) -> anyhow::Result<Vec<u8>> {
    let bytes = std::fs::read(path)?;
    let position = bytes
        .windows(4)
        .position(|w| w == b"data")
        .ok_or_else(|| anyhow::anyhow!("{path} 里没有 data 段"))?;
    Ok(bytes[position + 8..].to_vec())
}
