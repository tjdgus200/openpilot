//! In-memory counterpart of tests/bench_python_wire.py.
use jet_session::{Framing, Packet, Wire};
use std::io::{self, Read, Write};
use std::time::Instant;

const COUNT: usize = 2000;
const REQUEST_SIZE: usize = 655_612;
const REPLY_SIZE: usize = 74_340;

struct UsbMemory {
    input: Vec<u8>,
    position: usize,
    output: Vec<u8>,
}

impl Read for UsbMemory {
    fn read(&mut self, dest: &mut [u8]) -> io::Result<usize> {
        let size = dest.len().min(self.input.len() - self.position);
        dest[..size].copy_from_slice(&self.input[self.position..self.position + size]);
        self.position += size;
        Ok(size)
    }
}

impl Write for UsbMemory {
    fn write(&mut self, buffers: &[u8]) -> io::Result<usize> {
        self.output[..buffers.len()].copy_from_slice(buffers);
        Ok(buffers.len())
    }

    fn flush(&mut self) -> io::Result<()> {
        Ok(())
    }
}

fn main() -> io::Result<()> {
    let mut input = vec![0; (32 + REQUEST_SIZE).next_multiple_of(16_384)];
    input[0..4].copy_from_slice(b"JLNK");
    input[4..6].copy_from_slice(&2u16.to_le_bytes());
    input[6..8].copy_from_slice(&8u16.to_le_bytes());
    input[8..12].copy_from_slice(&7u32.to_le_bytes());
    input[16..20].copy_from_slice(&(REQUEST_SIZE as u32).to_le_bytes());
    let mut link = UsbMemory {
        input,
        position: 0,
        output: vec![0; 32 + REPLY_SIZE + 1],
    };
    let mut wire = Wire::new(Framing::UsbHost);
    let mut request = Packet::default();
    let reply = Packet::new(9, 7, 0, vec![0; REPLY_SIZE]);
    let mut frame = || {
        link.position = 0;
        assert!(wire.read(&mut link, &mut request)?);
        assert_eq!((request.seq, request.payload.len()), (7, REQUEST_SIZE));
        wire.write(&mut link, &reply)
    };
    for _ in 0..100 {
        frame()?;
    }
    let mut rounds = Vec::new();
    for _ in 0..5 {
        let start = Instant::now();
        for _ in 0..COUNT {
            frame()?;
        }
        rounds.push(start.elapsed().as_secs_f64() * 1e6 / COUNT as f64);
    }
    assert_eq!(
        u32::from_le_bytes(link.output[16..20].try_into().unwrap()),
        REPLY_SIZE as u32
    );
    let mut sorted = rounds.clone();
    sorted.sort_by(f64::total_cmp);
    println!(
        "{}",
        serde_json::json!({
            "frames_per_round": COUNT, "rounds_us": rounds, "median_us": sorted[sorted.len()/2]
        })
    );
    Ok(())
}
