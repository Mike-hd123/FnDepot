//! Bounded decoder/encoder for Xiaomi message-center compact WLAN topic records (`universalClipboard`).
//! Only call this after authenticating and decrypting the enclosing payload.

pub const CLIPBOARD_TOPIC: u8 = 2;
pub const MAX_INLINE_TEXT: usize = 3072;
const MAX_PACKET: usize = 131_072;

#[derive(Debug, PartialEq, Eq)]
pub struct Topic<'a> {
    pub id: u8,
    pub sequence: u8,
    pub base: &'a [u8],
    pub extension: &'a [u8],
}

impl<'a> Topic<'a> {
    /// Single inline text item only. Long text and rich content require a separate channel.
    pub fn short_text(&self) -> Option<&'a str> {
        if self.id != CLIPBOARD_TOPIC
            || self.base.len() != 2
            || self.base[0] & 1 != 0
            || self.base[1] != 236
        {
            return None;
        }
        std::str::from_utf8(self.extension).ok()
    }
}

fn take<'a>(input: &mut &'a [u8], length: usize) -> Option<&'a [u8]> {
    let part = input.get(..length)?;
    *input = &input[length..];
    Some(part)
}

/// Decode static topic IDs. Extended topic definitions (254/255) are not supported.
pub fn decode(packet: &[u8]) -> Option<Vec<Topic<'_>>> {
    if packet.len() > MAX_PACKET {
        return None;
    }
    let mut input = packet;
    let _packet_flags = *take(&mut input, 1)?.first()?;
    if input.is_empty() {
        return None;
    }
    let mut topics = Vec::new();
    while !input.is_empty() {
        if topics.len() == 256 {
            return None;
        }
        let header = take(&mut input, 2)?;
        let id = header[0];
        if id >= 254 {
            return None;
        }
        let base = take(&mut input, usize::from(header[1] >> 4))?;
        let low = take(&mut input, 1)?[0];
        let length = if low & 0x80 == 0 {
            usize::from(low)
        } else {
            let high = take(&mut input, 1)?[0];
            if high & 0x80 != 0 {
                return None;
            }
            usize::from(low & 0x7f) | (usize::from(high) << 7)
        };
        let extension = take(&mut input, length)?;
        topics.push(Topic {
            id,
            sequence: header[1] & 15,
            base,
            extension,
        });
    }
    Some(topics)
}

pub enum ClipboardEvent<'a> {
    Text(&'a str),
    Unsupported,
}

pub fn clipboard_event(payload: &[u8]) -> Option<ClipboardEvent<'_>> {
    use crate::wire;
    if payload.first() != Some(&1) {
        return None;
    }
    let networking = &payload[1..];
    if !wire::fields(networking)?.contains(&wire::Field::Integer(1, 4)) {
        return None;
    }
    let message = wire::bytes_field(networking, 8)?;
    let packet = wire::bytes_field(message, 1)?;
    let topics = decode(packet)?;
    let topic = topics.into_iter().rev().find(|t| t.id == CLIPBOARD_TOPIC)?;
    Some(match topic.short_text() {
        Some(text) => ClipboardEvent::Text(text),
        None => ClipboardEvent::Unsupported,
    })
}

/// Encode one inline UTF-8 text item, including its networking module envelope.
pub fn text_payload(text: &str, sequence: u8) -> Option<Vec<u8>> {
    use crate::wire::{integer, message};
    if text.is_empty() || text.len() > MAX_INLINE_TEXT {
        return None;
    }
    let mut packet = vec![
        0,
        CLIPBOARD_TOPIC,
        0x20 | (sequence & 15),
        (sequence & 127) << 1,
        236,
    ];
    let length = text.len();
    if length < 128 {
        packet.push(length as u8);
    } else {
        packet.push((length as u8 & 127) | 128);
        packet.push((length >> 7) as u8);
    }
    packet.extend(text.as_bytes());
    let mut payload = vec![1];
    payload.extend(integer(1, 4));
    payload.extend(message(8, &message(1, &packet)));
    Some(payload)
}

/// A lazy file/image announcement. Extension carries display name only.
pub(crate) fn file_payload(name: &str, sequence: u8, mimes: &[u8]) -> Option<Vec<u8>> {
    use crate::wire::{integer, message};
    if name.is_empty() || name.len() > 240 || !(1..=128).contains(&mimes.len()) {
        return None;
    }
    let mut base = vec![((sequence & 127) << 1) | 1];
    base.extend(mimes.iter().take(7));
    let mut packet = vec![
        0,
        CLIPBOARD_TOPIC,
        ((base.len() as u8) << 4) | (sequence & 15),
    ];
    packet.extend(base);
    if name.len() < 128 {
        packet.push(name.len() as u8);
    } else {
        packet.extend([(name.len() as u8 & 127) | 128, (name.len() >> 7) as u8]);
    }
    packet.extend(name.as_bytes());
    let mut payload = vec![1];
    payload.extend(integer(1, 4));
    payload.extend(message(8, &message(1, &packet)));
    Some(payload)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn text_roundtrip_and_limits() {
        for text in ["你好小米", &"x".repeat(127), &"y".repeat(MAX_INLINE_TEXT)] {
            let p = text_payload(text, 7).unwrap();
            assert!(matches!(clipboard_event(&p), Some(ClipboardEvent::Text(t)) if t == text));
        }
        assert!(text_payload("", 1).is_none());
        assert!(text_payload(&"a".repeat(MAX_INLINE_TEXT + 1), 1).is_none());
    }

    #[test]
    fn file_announcement_never_becomes_text() {
        let p = file_payload("clip.png", 3, &[157]).unwrap();
        assert!(matches!(clipboard_event(&p), Some(ClipboardEvent::Unsupported)));
    }
}
