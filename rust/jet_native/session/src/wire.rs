use serde_json::{json, Value};
use std::io::{self, ErrorKind, Read, Write};
use std::time::{Duration, Instant};

const HEADER: usize = 32;
const GADGET_ALIGN: usize = 16 << 10;
const USB_PACKET: usize = 1024;
const MAX_BULK_READ: usize = 256 << 10;
const MAX_PAYLOAD: usize = 16 << 20;
const PADDED: u32 = 1 << 7;

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub enum Framing {
    UsbHost,
    Stream,
}

#[derive(Debug, Default, PartialEq, Eq)]
pub struct Packet {
    pub kind: u16,
    pub seq: u32,
    pub flags: u32,
    pub payload: Vec<u8>,
}

impl Packet {
    pub fn new(kind: u16, seq: u32, flags: u32, payload: Vec<u8>) -> Self {
        Self {
            kind,
            seq,
            flags,
            payload,
        }
    }

    pub fn json(kind: u16, seq: u32, value: &Value) -> Self {
        Self::new(
            kind,
            seq,
            0,
            serde_json::to_vec(value).expect("packet JSON"),
        )
    }

    pub fn error(seq: u32, error: &str, detail: &str) -> Self {
        Self::json(14, seq, &json!({"error": error, "detail": detail}))
    }
}

pub(crate) fn get_u16(bytes: &[u8], offset: usize) -> u16 {
    u16::from_le_bytes(bytes[offset..offset + 2].try_into().expect("u16"))
}

pub(crate) fn get_u32(bytes: &[u8], offset: usize) -> u32 {
    u32::from_le_bytes(bytes[offset..offset + 4].try_into().expect("u32"))
}

pub struct Wire {
    framing: Framing,
    failed: bool,
    tx: Vec<u8>,
}

impl Wire {
    pub fn new(framing: Framing) -> Self {
        Self {
            framing,
            failed: false,
            tx: Vec::new(),
        }
    }

    pub fn read(&mut self, stream: &mut impl Read, packet: &mut Packet) -> io::Result<bool> {
        if self.failed {
            return Err(io::Error::new(
                ErrorKind::InvalidData,
                "JetLink stream must be reopened",
            ));
        }
        let result = self.read_one(stream, packet);
        if result.is_err() {
            self.failed = true;
        }
        result
    }

    fn read_one(&self, stream: &mut impl Read, packet: &mut Packet) -> io::Result<bool> {
        let mut prefix = [0u8; HEADER + USB_PACKET];
        let prefix_len = self.fill(stream, &mut prefix, 0, HEADER, true)?;
        if prefix_len == 0 {
            return Ok(false);
        }
        if &prefix[..4] != b"JLNK" || get_u16(&prefix, 4) != 2 {
            return Err(io::Error::new(
                ErrorKind::InvalidData,
                "invalid JetLink v2 header",
            ));
        }
        let length = get_u32(&prefix, 16) as usize;
        if length > MAX_PAYLOAD {
            return Err(io::Error::new(
                ErrorKind::InvalidData,
                "JetLink message exceeds receive cap",
            ));
        }
        let flags = get_u32(&prefix, 12);
        let unpadded = HEADER + length;
        let wire_len = match self.framing {
            Framing::UsbHost => unpadded.next_multiple_of(GADGET_ALIGN),
            Framing::Stream => unpadded + usize::from(flags & PADDED != 0),
        };
        let already = prefix_len - HEADER;
        let body_len = wire_len - HEADER;
        if already > body_len {
            return Err(io::Error::new(
                ErrorKind::InvalidData,
                "invalid JetLink transfer length",
            ));
        }
        let slack = if self.framing == Framing::UsbHost {
            USB_PACKET - 1
        } else {
            0
        };
        // Read the body directly into its retained allocation. The initial USB
        // request needs one packet for the header, which includes body bytes.
        packet.payload.resize(body_len + slack, 0);
        packet.payload[..already].copy_from_slice(&prefix[HEADER..prefix_len]);
        if self.fill(stream, &mut packet.payload, already, body_len, false)? != body_len {
            return Err(io::Error::new(
                ErrorKind::InvalidData,
                "invalid JetLink transfer length",
            ));
        }
        packet.payload.truncate(length);
        packet.kind = get_u16(&prefix, 6);
        packet.seq = get_u32(&prefix, 8);
        packet.flags = flags;
        Ok(true)
    }

    fn fill(
        &self,
        stream: &mut impl Read,
        buffer: &mut [u8],
        mut have: usize,
        need: usize,
        header: bool,
    ) -> io::Result<usize> {
        let mut partial_started = (!header).then(Instant::now);
        while have < need {
            let missing = need - have;
            let size = match self.framing {
                Framing::UsbHost => missing.next_multiple_of(USB_PACKET).min(MAX_BULK_READ),
                Framing::Stream => missing,
            };
            let end = have + size;
            match stream.read(&mut buffer[have..end]) {
                Ok(0) if header && have == 0 && self.framing == Framing::Stream => return Ok(0),
                Ok(0) if self.framing == Framing::Stream => {
                    return Err(ErrorKind::UnexpectedEof.into())
                }
                Ok(0) => {
                    // USB zero-length transfer terminators are not disconnects.
                    if partial_started
                        .is_some_and(|start| start.elapsed() >= Duration::from_secs(2))
                    {
                        return Err(ErrorKind::TimedOut.into());
                    }
                }
                Ok(count) => {
                    have += count;
                    partial_started.get_or_insert_with(Instant::now);
                }
                Err(error) if error.kind() == ErrorKind::Interrupted => continue,
                Err(error)
                    if self.framing == Framing::UsbHost
                        && error.kind() == ErrorKind::TimedOut
                        && partial_started
                            .is_none_or(|start| start.elapsed() < Duration::from_secs(2)) =>
                {
                    continue
                }
                Err(error) => return Err(error),
            }
        }
        Ok(have)
    }

    pub fn write(&mut self, stream: &mut impl Write, packet: &Packet) -> io::Result<()> {
        if self.failed {
            return Err(io::Error::new(
                ErrorKind::InvalidData,
                "JetLink stream must be reopened",
            ));
        }
        let length = packet.payload.len();
        if length > MAX_PAYLOAD {
            return Err(io::Error::new(
                ErrorKind::InvalidInput,
                "JetLink message exceeds send cap",
            ));
        }
        let padded = (HEADER + length) % USB_PACKET == 0;
        let flags = if padded {
            packet.flags | PADDED
        } else {
            packet.flags & !PADDED
        };
        self.tx.clear();
        self.tx.extend_from_slice(b"JLNK");
        self.tx.extend_from_slice(&2u16.to_le_bytes());
        self.tx.extend_from_slice(&packet.kind.to_le_bytes());
        self.tx.extend_from_slice(&packet.seq.to_le_bytes());
        self.tx.extend_from_slice(&flags.to_le_bytes());
        self.tx.extend_from_slice(&(length as u32).to_le_bytes());
        self.tx.extend_from_slice(&[0; 12]);
        self.tx.extend_from_slice(&packet.payload);
        if padded {
            self.tx.push(0);
        }
        let result = stream.write_all(&self.tx);
        if result.is_err() {
            self.failed = true;
        }
        result
    }
}
