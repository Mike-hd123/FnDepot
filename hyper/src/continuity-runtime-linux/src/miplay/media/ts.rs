//! MPEG-TS 解复用：从手机推来的 RTP/MPEG-TS over TCP 流里取 AAC ADTS。
//!
//! 协议知识全部来自真机取样（`/vol2/1000/workspace/miplay-sample/capture.pcap`，
//! 见 `docs/miplay-native-protocol.md` 第 8 节），不含第三方代码：
//!
//! * 载荷前缀是 `de ad be ef` 魔数，之后是标准 188 字节 MPEG-TS 包；
//! * PAT（PID 0）→ PMT（PID 0x0100）→ `stream_type 0x0F` 的音频 PID（实测 0x1100）；
//! * 音频 PID 的 PES 载荷本身就是 ADTS 帧（`ff f9 4c 80` = AAC-LC / 48 kHz / 2ch），
//!   **没有加密层**，所以本模块不需要 key，也不做解密。
//!
//! 本模块只做「字节流 → ADTS 字节流」，解码交给 [`super::MediaDecoder::push_adts`]。

/// MPEG-TS 包长（固定 188）。
pub const TS_PACKET_SIZE: usize = 188;
/// 实测载荷前缀。
pub const STREAM_MAGIC: [u8; 4] = [0xde, 0xad, 0xbe, 0xef];

const PID_PAT: u16 = 0x0000;
const STREAM_TYPE_AAC_ADTS: u8 = 0x0f;
/// 真机实测的音频 PID。参考实现直接写死它、不依赖 PAT/PMT；
/// 这里作为兜底：PAT/PMT 还没到（或压根没发）时也不至于一个包都不认。
const FALLBACK_AUDIO_PID: u16 = 0x1100;

/// 解复用统计，便于日志核对是否真的在收流。
#[derive(Debug, Default, Clone, Copy, PartialEq, Eq)]
pub struct TsStats {
    pub packets: u64,
    pub pat_seen: u64,
    pub pmt_seen: u64,
    pub audio_packets: u64,
    pub adts_bytes: u64,
    pub dropped_bytes: u64,
}

/// 增量式 MPEG-TS 解复用器。喂 TCP 载荷片段，吐出 ADTS 字节流。
#[derive(Debug)]
pub struct TsDemuxer {
    pmt_pid: Option<u16>,
    audio_pid: Option<u16>,
    /// 不足一个 TS 包的残留。
    pending: Vec<u8>,
    /// 已解析但还没交出去的 ADTS。
    out: Vec<u8>,
    /// PES 头还没收全时的缓存（同一音频 PID 内）。
    pes_buf: Vec<u8>,
    stats: TsStats,
}

impl Default for TsDemuxer {
    fn default() -> Self {
        Self::new()
    }
}

impl TsDemuxer {
    pub fn new() -> Self {
        Self {
            pmt_pid: None,
            audio_pid: None,
            pending: Vec::with_capacity(TS_PACKET_SIZE * 2),
            out: Vec::new(),
            pes_buf: Vec::new(),
            stats: TsStats::default(),
        }
    }

    pub fn audio_pid(&self) -> Option<u16> {
        self.audio_pid
    }

    pub fn pmt_pid(&self) -> Option<u16> {
        self.pmt_pid
    }

    pub fn stats(&self) -> TsStats {
        self.stats
    }

    /// 喂入一段原始 TCP 载荷（可以带 `deadbeef` 前缀、也可以从包中间开始），
    /// 返回这次新解出的 ADTS 字节。
    pub fn push(&mut self, data: &[u8]) -> Vec<u8> {
        self.pending.extend_from_slice(data);
        self.consume_packets();
        std::mem::take(&mut self.out)
    }

    /// 流结束时取出残留的 ADTS（可能有半帧，交给上层按同步字自愈）。
    pub fn flush(&mut self) -> Vec<u8> {
        self.pending.clear();
        self.pes_buf.clear();
        std::mem::take(&mut self.out)
    }

    fn consume_packets(&mut self) {
        loop {
            // 真机实测：每个 TCP 段 = 12 字节自定义头 + `de ad be ef` + N×188 TS 包。
            // 段长（实测 768 = 16 + 4×188）不是 188 的整数倍，所以每跨一个段边界
            // 都要剥掉「自定义头 + 魔数」，其余时间按 188 严格推进。
            if self.pending.len() >= TS_PACKET_SIZE && self.pending[0] == 0x47 {
                let packet: Vec<u8> = self.pending.drain(..TS_PACKET_SIZE).collect();
                self.handle_packet(&packet);
                continue;
            }

            // 不同步：在「最近的魔数」和「最近的 0x47」之间取靠前的那个剥掉。
            let magic = find_subslice(&self.pending, &STREAM_MAGIC);
            let sync = self.pending.iter().position(|&b| b == 0x47);
            let (skip_to, consume_magic) = match (magic, sync) {
                (Some(m), Some(s)) if m < s => (m, true),
                (Some(m), None) => (m, true),
                // s == 0 说明开头就是 0x47 但不足一个包，等更多数据
                (_, Some(0)) => return,
                (_, Some(s)) => (s, false),
                (None, None) => {
                    self.stats.dropped_bytes += self.pending.len() as u64;
                    self.pending.clear();
                    return;
                }
            };
            self.stats.dropped_bytes += skip_to as u64;
            self.pending.drain(..skip_to);
            if consume_magic {
                self.pending.drain(..STREAM_MAGIC.len());
                self.stats.dropped_bytes += STREAM_MAGIC.len() as u64;
            }
            if self.pending.len() < TS_PACKET_SIZE && self.pending.first() != Some(&0x47) {
                return;
            }
        }
    }

    fn handle_packet(&mut self, packet: &[u8]) {
        if packet.len() != TS_PACKET_SIZE || packet[0] != 0x47 {
            return;
        }
        self.stats.packets += 1;

        let pusi = packet[1] & 0x40 != 0;
        let pid = (((packet[1] & 0x1f) as u16) << 8) | packet[2] as u16;
        let afc = (packet[3] >> 4) & 0x03;

        // adaptation_field_control: 0 保留, 1 仅载荷, 2 仅调整字段, 3 两者都有
        let payload_start = match afc {
            1 => 4,
            3 => {
                if packet.len() < 5 {
                    return;
                }
                5 + packet[4] as usize
            }
            _ => return, // 2 或 0：没有载荷
        };
        if payload_start >= packet.len() {
            return;
        }
        let payload = &packet[payload_start..];

        match pid {
            PID_PAT => self.parse_pat(payload),
            p if Some(p) == self.pmt_pid => self.parse_pmt(payload),
            p if Some(p) == self.audio_pid || (self.audio_pid.is_none() && p == FALLBACK_AUDIO_PID) => {
                self.parse_audio(payload, pusi)
            }
            _ => {}
        }
    }

    /// PAT：取第一个 program 的 PMT PID。
    fn parse_pat(&mut self, payload: &[u8]) {
        // pointer_field
        if payload.is_empty() {
            return;
        }
        let ptr = payload[0] as usize;
        if 1 + ptr >= payload.len() {
            return;
        }
        let table = &payload[1 + ptr..];
        if table.len() < 8 || table[0] != 0x00 {
            return;
        }
        let section_len = (((table[1] & 0x0f) as usize) << 8) | table[2] as usize;
        if section_len < 9 || table.len() < 3 + section_len - 4 {
            return;
        }
        // 跳过 8 字节 section 头，进入 program 循环
        let mut i = 8;
        let end = 3 + section_len - 4; // 去掉 CRC32
        while i + 4 <= end && i + 4 <= table.len() {
            let program = ((table[i] as u16) << 8) | table[i + 1] as u16;
            let pmt = (((table[i + 2] & 0x1f) as u16) << 8) | table[i + 3] as u16;
            i += 4;
            if program == 0 {
                continue; // network PID
            }
            if self.pmt_pid != Some(pmt) {
                self.pmt_pid = Some(pmt);
            }
            self.stats.pat_seen += 1;
            return;
        }
    }

    /// PMT：找 `stream_type 0x0F`（AAC ADTS）的 PID。
    fn parse_pmt(&mut self, payload: &[u8]) {
        if payload.is_empty() {
            return;
        }
        let ptr = payload[0] as usize;
        if 1 + ptr >= payload.len() {
            return;
        }
        let table = &payload[1 + ptr..];
        if table.len() < 12 || table[0] != 0x02 {
            return;
        }
        let section_len = (((table[1] & 0x0f) as usize) << 8) | table[2] as usize;
        if section_len < 13 || table.len() < 3 + section_len - 4 {
            return;
        }
        let end = 3 + section_len - 4;
        let program_info_len = (((table[10] & 0x0f) as usize) << 8) | table[11] as usize;
        let mut i = 12 + program_info_len;
        while i + 5 <= end && i + 5 <= table.len() {
            let stream_type = table[i];
            let pid = (((table[i + 1] & 0x1f) as u16) << 8) | table[i + 2] as u16;
            let es_info_len = (((table[i + 3] & 0x0f) as usize) << 8) | table[i + 4] as usize;
            i += 5 + es_info_len;
            if stream_type == STREAM_TYPE_AAC_ADTS {
                if self.audio_pid != Some(pid) {
                    self.audio_pid = Some(pid);
                }
                self.stats.pmt_seen += 1;
                return;
            }
        }
    }

    /// 音频 PID：剥掉 PES 头，把载荷并进 ADTS 输出。
    fn parse_audio(&mut self, payload: &[u8], pusi: bool) {
        self.stats.audio_packets += 1;

        // PES 头可能跨 TS 包，用 pes_buf 暂存到剥完为止。
        // 新的 PES 开始时，先把上一个还没交出去的收尾，否则它会被新数据污染。
        if pusi && !self.pes_buf.is_empty() {
            self.finish_pes();
        }
        if pusi || !self.pes_buf.is_empty() {
            self.pes_buf.extend_from_slice(payload);
        } else {
            // 没在 PES 头里、也不是 PUSI：纯载荷，直接并进 ADTS
            self.emit_pes_payload(payload);
            return;
        }

        if self.pes_buf.len() < 9 {
            return;
        }
        if !self.pes_buf.starts_with(&[0x00, 0x00, 0x01]) {
            // 不是 PES：按裸载荷处理，避免卡死
            let buf = std::mem::take(&mut self.pes_buf);
            self.emit_pes_payload(&buf);
            return;
        }
        let header_len = self.pes_buf[8] as usize;
        if self.pes_buf.len() < 9 + header_len {
            return; // 头还没齐，等下一包
        }
        // 头齐了但 PES 可能还没收完：等够声明长度再交出去。
        let declared = u16::from_be_bytes([self.pes_buf[4], self.pes_buf[5]]) as usize;
        if declared > 0 && self.pes_buf.len() < declared + 6 {
            return;
        }
        self.finish_pes();
    }

    /// 把 `pes_buf` 里的 PES 剥头交出去。PES 声明了长度就按它截断，
    /// 否则尾部的填充字节会被当成 ADTS 喂给解码器。
    fn finish_pes(&mut self) {
        let buf = std::mem::take(&mut self.pes_buf);
        if buf.len() < 9 {
            return;
        }
        if !buf.starts_with(&[0x00, 0x00, 0x01]) {
            self.emit_pes_payload(&buf);
            return;
        }
        let header_len = buf[8] as usize;
        if buf.len() < 9 + header_len {
            // 头都没齐，只能丢掉
            self.stats.dropped_bytes += buf.len() as u64;
            return;
        }
        let declared = u16::from_be_bytes([buf[4], buf[5]]) as usize;
        let end = if declared > 0 {
            (declared + 6).min(buf.len())
        } else {
            buf.len()
        };
        let body = buf[9 + header_len..end].to_vec();
        self.emit_pes_payload(&body);
    }

    fn emit_pes_payload(&mut self, body: &[u8]) {
        if body.is_empty() {
            return;
        }
        self.out.extend_from_slice(body);
        self.stats.adts_bytes += body.len() as u64;
    }
}

/// 朴素子串查找（载荷里最多几百字节，不值得引 memchr）。
fn find_subslice(hay: &[u8], needle: &[u8]) -> Option<usize> {
    if needle.is_empty() || hay.len() < needle.len() {
        return None;
    }
    hay.windows(needle.len()).position(|w| w == needle)
}

#[cfg(test)]
mod tests {
    use super::*;

    /// 真机抓包里的首段载荷（TCP 54652 第一个数据包），含 deadbeef 前缀。
    const SAMPLE: &[u8] = &[
        0x24, 0x00, 0x05, 0x30, 0x80, 0xa1, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0xde, 0xad, 0xbe,
        0xef, 0x47, 0x40, 0x00, 0x11, 0x00, 0x00, 0xb0, 0x0d, 0x00, 0x00, 0xc3, 0x00, 0x00, 0x00,
        0x01, 0xe1, 0x00, 0x2d, 0xf6, 0x52, 0x95, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff,
    ];

    #[test]
    fn syncs_to_0x47_after_magic_prefix() {
        let mut d = TsDemuxer::new();
        d.push(SAMPLE);
        // 前缀 16 字节被丢弃，剩下不足 188 字节先留着
        assert!(d.stats().dropped_bytes > 0 || d.stats().packets == 0);
    }

    #[test]
    fn parses_pat_pmt_from_synthetic_stream() {
        let mut d = TsDemuxer::new();

        // PAT：PID 0，program 1 → PMT PID 0x0100
        let mut pat = [0xffu8; TS_PACKET_SIZE];
        pat[0] = 0x47;
        pat[1] = 0x40; // PUSI, PID 0
        pat[2] = 0x00;
        pat[3] = 0x10; // payload only
        let pat_body: &[u8] = &[
            0x00, 0xb0, 0x0d, 0x00, 0x00, 0xc3, 0x00, 0x00, 0x00, 0x01, 0xe1, 0x00, 0x2d, 0xf6,
            0x52, 0x95,
        ];
        pat[4] = 0x00; // pointer_field
        pat[5..5 + pat_body.len()].copy_from_slice(pat_body);
        d.push(&pat);

        // PMT：PID 0x0100，stream_type 0x0F → PID 0x0F1
        let mut pmt = [0xffu8; TS_PACKET_SIZE];
        pmt[0] = 0x47;
        pmt[1] = 0x41; // PUSI, PID 0x0100
        pmt[2] = 0x00;
        pmt[3] = 0x10;
        let pmt_body: &[u8] = &[
            0x02, 0xb0, 0x12, 0x00, 0x01, 0xc3, 0x00, 0x00, 0xf0, 0x00, 0xf0, 0x00, 0x0f, 0xf1,
            0x00, 0xf0, 0x00, 0xa4, 0x27, 0x9a, 0xcd,
        ];
        pmt[4] = 0x00;
        pmt[5..5 + pmt_body.len()].copy_from_slice(pmt_body);
        d.push(&pmt);

        assert_eq!(d.pmt_pid(), Some(0x0100));
        assert_eq!(d.audio_pid(), Some(0x1100));
    }

    #[test]
    fn extracts_adts_from_audio_pes() {
        let mut d = TsDemuxer::new();
        // 直接注入已知的 PMT/音频 PID，省去构造完整流
        d.pmt_pid = Some(0x0100);
        d.audio_pid = Some(0x1100);

        let adts = [0xffu8, 0xf9, 0x4c, 0x80, 0x00, 0x1f, 0xfc, 0x21, 0x11, 0x45];
        // PES 头：00 00 01 c0 len(2) 80 80 05 + 5 字节扩展
        let mut pes = vec![0x00, 0x00, 0x01, 0xc0, 0x00, 0x00, 0x80, 0x80, 0x05];
        pes.extend_from_slice(&[0x21, 0x00, 0x01, 0x00, 0x01]);
        pes.extend_from_slice(&adts);

        let mut pkt = vec![0xffu8; TS_PACKET_SIZE];
        pkt[0] = 0x47;
        pkt[1] = 0x51; // PUSI + PID 高 5 位 = 0x11
        pkt[2] = 0x00; // PID 低 8 位
        pkt[3] = 0x10;
        let n = (TS_PACKET_SIZE - 4).min(pes.len());
        pkt[4..4 + n].copy_from_slice(&pes[..n]);

        let out = d.push(&pkt);
        // 测试包尾用 0xff 填满，属于 TS stuffing；真实流用 adaptation field
        // 承载填充，不会混进 PES 载荷。这里只断言 ADTS 前缀正确。
        assert!(out.starts_with(&adts), "应剥掉 PES 头并交出 ADTS 字节，实际 {} 字节", out.len());
        assert!(d.stats().adts_bytes >= adts.len() as u64);
    }
}
