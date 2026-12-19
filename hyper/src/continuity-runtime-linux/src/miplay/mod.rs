//! MiPlay 净室实现：控制层 + 媒体层。
//!
//! 全部协议知识来自黑盒抓包（`tests/fixtures/miplay-capture-20261217.json`）与
//! 第三方二进制的字符串样本，不含任何第三方代码。
//!
//! * [`control`] — 8899 控制通道帧编解码与命令分发
//! * [`media`]   — 媒体 AES-CBC 解密、ADTS 解析、AAC-LC 解码

pub mod advertise;
pub mod control;
pub mod media;
pub mod source;
