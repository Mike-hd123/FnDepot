//! 音箱推流的最小命令行入口（集成验证用）。
//!
//! 流程：`qr` 扫码拿账号级 passToken → `mint` 换 micoapi 令牌 → `serve` 起流 → `push` 让音箱去拉。
//!
//! 环境变量 `MH_MUSIC_DIR` 指定数据目录（默认 `/vol2/@appdata/mike-hyper/music`）。

use mi_continuity_linux::{
    account,
    music::{
        login,
        mina::{self, Mina},
        wav_server::LiveStream,
    },
};
use std::{net::SocketAddr, path::PathBuf, thread, time::Duration};

fn data_dir() -> PathBuf {
    PathBuf::from(
        std::env::var("MH_MUSIC_DIR").unwrap_or_else(|_| "/vol2/@appdata/mike-hyper/music".to_owned()),
    )
}

fn pass_token_path() -> PathBuf {
    data_dir().join("pass-token.json")
}

fn session_for(sid: &str) -> anyhow::Result<account::Session> {
    let path = account::session_path(&data_dir(), sid);
    if !path.exists() {
        anyhow::bail!(
            "还没有 {} 的会话。先跑 `mh-speaker qr` 扫码，再跑 `mh-speaker mint {}`",
            sid,
            sid
        );
    }
    account::read_session_for(&path, sid)
}

fn usage() -> ! {
    eprintln!(
        "用法:\n\
         \x20 mh-speaker qr                      扫码绑定账号（打印二维码内容后轮询）\n\
         \x20 mh-speaker mint [sid]              用 passToken 换令牌，默认 micoapi\n\
         \x20 mh-speaker devices                 列出账号下的音箱\n\
         \x20 mh-speaker push <url> [音箱]        让音箱去拉这个 URL 播放
         \x20                                 [音箱] 可以是 @selected（界面勾选的）、\n\
         \x20                                 @all、或逗号分隔的名字/did\n\
         \x20 mh-speaker stop|play|pause [名字/did]\n\
         \x20 mh-speaker volume <0-100> [名字/did]\n\
         \x20 mh-speaker say <文本> [名字/did]\n\
         \x20 mh-speaker serve <端口> [循环的wav文件]  起 live.wav 流（测试用）\n\
         \n数据目录: MH_MUSIC_DIR（默认 /vol2/@appdata/mike-hyper/music）"
    );
    std::process::exit(2)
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
                match login::poll_qr(&qr.lp) {
                    Ok(Some((user_id, token))) => {
                        login::save_pass_token(&pass_token_path(), &user_id, &token)?;
                        println!("QR_OK userId={user_id}");
                        return Ok(());
                    }
                    Ok(None) => continue,
                    Err(err) => anyhow::bail!("{err}"),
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
                    "{:<14} {:<10} {:<14} {}",
                    device.get("deviceID").and_then(|v| v.as_str()).unwrap_or("-"),
                    device.get("hardware").and_then(|v| v.as_str()).unwrap_or("-"),
                    device.get("name").and_then(|v| v.as_str()).unwrap_or("-"),
                    device.get("miotDID").and_then(|v| v.as_str()).unwrap_or("-")
                );
            }
            Ok(())
        }
        "push" | "stop" | "play" | "pause" | "volume" | "say" => {
            let client = Mina::from_session(&session_for("micoapi")?)?;
            let devices = client.device_list()?;
            // 带参数的：mh-speaker <cmd> <参数> [音箱]；不带的：mh-speaker <cmd> [音箱]
            let (payload, target) = match command {
                "push" | "volume" | "say" => (args.get(1), args.get(2)),
                _ => (None, args.get(1)),
            };
            let url = if command == "push" {
                Some(payload.ok_or_else(|| anyhow::anyhow!("push 需要 URL"))?.to_owned())
            } else {
                None
            };
            // push / stop 支持一次多台：@selected（界面勾选的）、@all、或逗号分隔的名字/did
            let targets = if matches!(command, "push" | "stop") {
                resolve_targets(&devices, target.map(String::as_str))?
            } else {
                vec![mina::pick_device(&devices, target.map(String::as_str))?]
            };
            let mut failures = 0usize;
            for device in targets {
                let did = device
                    .get("deviceID")
                    .and_then(|v| v.as_str())
                    .ok_or_else(|| anyhow::anyhow!("设备缺少 deviceID"))?;
                let name = device.get("name").and_then(|v| v.as_str()).unwrap_or(did);
                let outcome = match command {
                    "push" => client.play(did, url.as_deref().unwrap_or_default(), mina::DEFAULT_AUDIO_ID),
                    "stop" => client.play_operation(did, "stop"),
                    "play" => client.play_operation(did, "play"),
                    "pause" => client.play_operation(did, "pause"),
                    "volume" => {
                        let level: u32 = payload
                            .ok_or_else(|| anyhow::anyhow!("volume 需要 0-100"))?
                            .parse()?;
                        client.set_volume(did, level)
                    }
                    _ => client.say(did, payload.ok_or_else(|| anyhow::anyhow!("say 需要文本"))?),
                };
                match outcome {
                    Ok(result) => println!("{command} -> {name} : {result}"),
                    Err(err) => {
                        failures += 1;
                        eprintln!("{command} -> {name} 失败：{err}");
                    }
                }
            }
            anyhow::ensure!(failures == 0, "{failures} 台音箱下发失败");
            Ok(())
        }
        "serve" => {
            let port: u16 = args.get(1).and_then(|p| p.parse().ok()).unwrap_or(8099);
            let feed = args.get(2).cloned();
            let stream = LiveStream::new(48_000);
            let addr: SocketAddr = ([0, 0, 0, 0], port).into();
            stream.serve(addr)?;
            println!("SERVE_OK http://<本机IP>:{port}/live.wav");
            match feed {
                Some(path) => {
                    let pcm = read_wav_pcm(&path)?;
                    println!("循环喂 {} 字节 PCM", pcm.len());
                    loop {
                        for chunk in pcm.chunks(48_000 * 4 / 10) {
                            stream.push(chunk);
                            thread::sleep(Duration::from_millis(100));
                        }
                    }
                }
                None => {
                    println!("没给 wav 文件，流是空的（等别的模块 push）");
                    loop {
                        thread::sleep(Duration::from_secs(3600));
                    }
                }
            }
        }
        _ => usage(),
    }
}

/// 解析要下发哪些音箱：@selected=界面勾选的、@all=全部、否则按名字/did（可逗号分隔）。
fn resolve_targets<'a>(
    devices: &'a [serde_json::Value],
    spec: Option<&str>,
) -> anyhow::Result<Vec<&'a serde_json::Value>> {
    match spec {
        None => Ok(vec![mina::pick_device(devices, None)?]),
        Some("@all") => Ok(devices.iter().collect()),
        Some("@selected") => {
            let path = std::env::var("MH_OUTPUTS")
                .map(PathBuf::from)
                .unwrap_or_else(|_| data_dir().join("../miplay_outputs.json"));
            let text = std::fs::read_to_string(&path)
                .map_err(|err| anyhow::anyhow!("读不到界面勾选（{}）：{err}", path.display()))?;
            let value: serde_json::Value = serde_json::from_str(&text)?;
            let wanted: Vec<String> = value
                .get("outputs")
                .and_then(|v| v.as_array())
                .map(|list| {
                    list.iter()
                        .filter_map(|item| item.as_str().map(str::to_owned))
                        .collect()
                })
                .unwrap_or_default();
            let picked: Vec<&serde_json::Value> = devices
                .iter()
                .filter(|device| wanted.iter().any(|w| mina::device_matches(device, w)))
                .collect();
            anyhow::ensure!(
                !picked.is_empty(),
                "界面勾选里没有匹配上的音箱（{wanted:?}）"
            );
            Ok(picked)
        }
        Some(spec) => {
            let mut picked: Vec<&serde_json::Value> = Vec::new();
            for needle in spec.split(',').map(str::trim).filter(|item| !item.is_empty()) {
                let mut found = mina::devices_matching(devices, needle);
                anyhow::ensure!(!found.is_empty(), "没找到匹配 “{needle}” 的音箱");
                picked.append(&mut found);
            }
            Ok(picked)
        }
    }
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
