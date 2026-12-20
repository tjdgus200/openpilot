//! Ordered, nonblocking ingress for the camera-off battery page.
//! This page never requests a map. Retain only the latest complete, validated
//! unit for a consumer; do not queue video or decode it in the inference thread.
use crate::wire::{bit, u16_slot, Message};
use std::{
    collections::HashMap,
    io,
    os::{
        linux::net::SocketAddrExt,
        unix::net::{SocketAddr, UnixDatagram},
    },
    time::{Duration, Instant},
};
const CHUNK: usize = 32768;
const LIMIT: usize = 1024 * 1024;
type Identity = (u64, u64, usize);
#[derive(Default)]
struct Assembly {
    data: Vec<u8>,
    current: Option<(Identity, Instant)>,
}
impl Assembly {
    fn clear(&mut self) {
        self.current = None;
        self.data.clear();
    }
    fn feed(&mut self, packet: &[u8], now: Instant) -> Option<(Identity, Vec<u8>)> {
        if packet.len() <= 24 || packet.len() > 24 + CHUNK {
            self.clear();
            return None;
        }
        let epoch = u64::from_le_bytes(packet[..8].try_into().ok()?);
        let seq = u64::from_le_bytes(packet[8..16].try_into().ok()?);
        let offset = u32::from_le_bytes(packet[16..20].try_into().ok()?) as usize;
        let len = u32::from_le_bytes(packet[20..24].try_into().ok()?) as usize;
        let key = (epoch, seq, len);
        let body = &packet[24..];
        if len > LIMIT || offset > len || body.len() > len - offset {
            self.clear();
            return None;
        }
        if offset == 0 {
            self.clear();
            self.current = Some((key, now));
        }
        let (expected, at) = self.current?;
        if key != expected
            || self.data.len() != offset
            || !now
                .checked_duration_since(at)
                .is_some_and(|d| d < Duration::from_secs(2))
        {
            self.clear();
            return None;
        }
        self.data.extend_from_slice(body);
        if self.data.len() != len {
            return None;
        }
        self.current = None;
        Some((key, std::mem::take(&mut self.data)))
    }
}
#[derive(Default)]
struct Streams {
    previous: Option<(u64, u64)>,
    sequences: HashMap<(String, String, String), u64>,
    latest: Option<(Instant, Vec<u8>)>,
}
impl Streams {
    fn accept(&mut self, (epoch, id, _): Identity, now: Instant, raw: Vec<u8>) -> Option<()> {
        if self
            .previous
            .and_then(|(e, n)| n.checked_add(1).map(|s| (e, s)))
            != Some((epoch, id))
        {
            self.sequences.clear();
            self.latest = None;
        }
        self.previous = Some((epoch, id));
        let event = Message::parse(&raw)?;
        let data = event.media_payload()?;
        let a = event.text(data, 0)?;
        let b = event.text(data, 1)?;
        let c = event.text(data, 2)?;
        if [a, b, c].iter().any(|s| s.is_empty() || s.len() > 256) {
            return None;
        }
        let info = event.data(data);
        let seq = u64::from_le_bytes(info.get(8..16)?.try_into().ok()?);
        let kind = *info.get(3)?;
        let present = bit(info, 16);
        let keyframe = u16_slot(info, 3)? & 1 != 0;
        if b == "render" && c == "map_main" && present && !matches!(kind, 2 | 4) {
            return Some(());
        }
        let key = (a.to_owned(), b.to_owned(), c.to_owned());
        if self.sequences.len() >= 64 && !self.sequences.contains_key(&key) {
            self.sequences.clear();
        }
        if !present || matches!(kind, 2 | 4) {
            self.sequences.remove(&key);
            self.latest = None;
            return Some(());
        }
        if kind == 3
            && !keyframe
            && self.sequences.get(&key).and_then(|s| s.checked_add(1)) != Some(seq)
        {
            self.sequences.remove(&key);
            self.latest = None;
            return Some(());
        }
        self.sequences.insert(key, seq);
        self.latest = Some((now, raw));
        Some(())
    }
}
pub struct MediaPump {
    socket: UnixDatagram,
    assembly: Assembly,
    streams: Streams,
}
impl MediaPump {
    pub fn open() -> io::Result<Self> {
        Self::bind(b"carrot-jetlink-navi")
    }
    fn bind(name: &[u8]) -> io::Result<Self> {
        let socket = UnixDatagram::bind_addr(&SocketAddr::from_abstract_name(name)?)?;
        socket.set_nonblocking(true)?;
        Ok(Self {
            socket,
            assembly: Assembly::default(),
            streams: Streams::default(),
        })
    }
    pub fn drain(&mut self) -> io::Result<()> {
        let mut buf = [0u8; 24 + CHUNK + 1];
        for _ in 0..64 {
            let n = match self.socket.recv(&mut buf) {
                Ok(n) => n,
                Err(e) if e.kind() == io::ErrorKind::WouldBlock => break,
                Err(e) => return Err(e),
            };
            let now = Instant::now();
            if let Some((key, raw)) = self.assembly.feed(&buf[..n], now) {
                if self.streams.accept(key, now, raw).is_none() {
                    self.streams = Streams::default();
                }
            }
        }
        if self
            .streams
            .latest
            .as_ref()
            .is_some_and(|(at, _)| at.elapsed() >= Duration::from_secs(2))
        {
            self.streams.latest = None;
        }
        if self
            .assembly
            .current
            .is_some_and(|(_, at)| at.elapsed() >= Duration::from_secs(2))
        {
            self.assembly.clear();
        }
        Ok(())
    }
}
#[cfg(test)]
mod tests {
    use super::*;
    const RAW: &[u8] = include_bytes!("../tests/fixtures/media.packet");
    fn packet(seq: u64, start: usize, end: usize) -> Vec<u8> {
        let mut v = 7u64.to_le_bytes().to_vec();
        v.extend(seq.to_le_bytes());
        v.extend((start as u32).to_le_bytes());
        v.extend((RAW.len() as u32).to_le_bytes());
        v.extend(&RAW[start..end]);
        v
    }
    #[test]
    fn stream_receiver_accepts_pinned_event_and_discards_bad_data() {
        let name = format!("jet-display-test-{}", std::process::id());
        let mut rx = MediaPump::bind(name.as_bytes()).unwrap();
        let tx = UnixDatagram::unbound().unwrap();
        let target = rx.socket.local_addr().unwrap();
        tx.send_to_addr(&packet(1, 0, 49), &target).unwrap();
        tx.send_to_addr(&packet(1, 49, RAW.len()), &target).unwrap();
        rx.drain().unwrap();
        assert_eq!(rx.streams.latest.as_ref().unwrap().1, RAW);
        let mut bad = packet(2, 0, RAW.len());
        bad[24..].fill(0);
        tx.send_to_addr(&bad, &target).unwrap();
        rx.drain().unwrap();
        assert!(rx.streams.latest.is_none());
    }
    #[test]
    fn bad_fragment_does_not_survive_gap_or_timeout() {
        let mut a = Assembly::default();
        let now = Instant::now();
        let first = packet(1, 0, 49);
        let end = packet(1, 49, RAW.len());
        for bad in [
            packet(1, 50, RAW.len()),
            packet(2, 49, RAW.len()),
            vec![1; 25 + CHUNK],
        ] {
            assert!(a.feed(&first, now).is_none());
            assert!(a.feed(&bad, now).is_none());
            assert!(a.feed(&end, now).is_none());
        }
        assert!(a.feed(&first, now).is_none());
        assert!(a.feed(&end, now + Duration::from_secs(2)).is_none());
    }
}
