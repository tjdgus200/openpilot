use crate::wire::{get_u16, get_u32, Packet};
use serde_json::{json, Value};
use std::io;
use std::time::{Duration, Instant};

pub const MESSAGE: u16 = 0x4020;
const WIRE_BYTES: usize = 32 << 10;
const ENVELOPE: usize = 16;
const DATA: usize = WIRE_BYTES - 32 - ENVELOPE;
const MAX_BYTES: usize = 1 << 20;
const MAX_AGE: Duration = Duration::from_millis(500);

pub fn descriptor() -> Value {
    json!({"version": 1, "wire_bytes": WIRE_BYTES, "max_bytes": MAX_BYTES})
}

#[derive(PartialEq, Eq)]
struct Key {
    seq: u32,
    kind: u16,
    total: usize,
    crc: u32,
}

struct Pending {
    key: Key,
    bytes: Vec<u8>,
    started: Instant,
}

#[derive(Default)]
pub struct Receiver {
    pending: Option<Pending>,
}

impl Receiver {
    pub fn active(&self) -> bool {
        self.pending.is_some()
    }
    pub fn clear(&mut self) {
        self.pending = None;
    }

    pub fn accept(&mut self, packet: &Packet) -> io::Result<Option<Packet>> {
        let invalid = || {
            io::Error::new(
                io::ErrorKind::InvalidData,
                "invalid or expired chunked request",
            )
        };
        let payload = &packet.payload;
        if packet.flags != 0 || payload.len() <= ENVELOPE || payload.len() > ENVELOPE + DATA {
            return Err(invalid());
        }
        let kind = get_u16(payload, 0);
        let flags = get_u16(payload, 2);
        let total = get_u32(payload, 4) as usize;
        let offset = get_u32(payload, 8) as usize;
        let crc = get_u32(payload, 12);
        let body = &payload[ENVELOPE..];
        if !matches!(kind, 8 | 0x4000 | 0x4001 | 0x4002 | 0x4021)
            || flags != 0
            || !(1..=MAX_BYTES).contains(&total)
            || offset >= total
            || offset % DATA != 0
            || body.len() != DATA.min(total - offset)
        {
            return Err(invalid());
        }
        let key = Key {
            seq: packet.seq,
            kind,
            total,
            crc,
        };
        if self.pending.is_none() {
            if offset != 0 {
                return Err(invalid());
            }
            self.pending = Some(Pending {
                key: Key { ..key },
                bytes: Vec::with_capacity(total),
                started: Instant::now(),
            });
        }
        let pending = self.pending.as_mut().expect("pending request");
        if pending.key != key || pending.started.elapsed() > MAX_AGE {
            return Err(invalid());
        }
        if offset < pending.bytes.len() {
            if pending.bytes.get(offset..offset + body.len()) != Some(body) {
                return Err(invalid());
            }
            return Ok(None);
        }
        if offset != pending.bytes.len() {
            return Err(invalid());
        }
        pending.bytes.extend_from_slice(body);
        if pending.bytes.len() != total {
            return Ok(None);
        }
        let complete = self.pending.take().expect("complete request");
        if crc32(&complete.bytes) != crc {
            return Err(invalid());
        }
        Ok(Some(Packet::new(kind, packet.seq, 0, complete.bytes)))
    }
}

const fn crc_table() -> [u32; 256] {
    let mut table = [0; 256];
    let mut index = 0;
    while index < table.len() {
        let mut value = index as u32;
        let mut bit = 0;
        while bit < 8 {
            value = (value >> 1) ^ (0xedb88320 & (0u32.wrapping_sub(value & 1)));
            bit += 1;
        }
        table[index] = value;
        index += 1;
    }
    table
}

pub(crate) fn crc32(bytes: &[u8]) -> u32 {
    const TABLE: [u32; 256] = crc_table();
    let mut crc = u32::MAX;
    for byte in bytes {
        crc = TABLE[((crc as u8) ^ byte) as usize] ^ (crc >> 8);
    }
    !crc
}
