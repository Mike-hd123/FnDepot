//! 音乐推流：账号登录（账号级 passToken → 各服务 sid 会话）、MiNA 云端下发、live.wav 流。
//!
//! 三者串起来就是「音箱放 NAS 上的实时音频」：
//! 登录换 micoapi 令牌 → 本地起 live.wav → 云端让音箱去拉这个 URL。

pub mod login;
pub mod mina;
pub mod wav_server;
