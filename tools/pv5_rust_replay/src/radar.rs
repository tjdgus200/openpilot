//! PV5 CAN-FD Group 2 radar decoder. Signal layouts/scales follow
//! opendbc/dbc/generator/hyundai/hyundai_canfd_radar.py.
//! Output: count:u32, then packed records <QIBBBBiiiiiBBBBB>:
//! timestamp, address, stable slot ID (32..63), measured, VALID, VALID_CNT,
//! LONG_DIST, LAT_DIST, REL_SPEED, REL_ACCEL, LAT_SPEED raw values,
//! IN_MYLANE, substate, miss_count, related slot, related track ID.

pub fn run(input: &[u8], out: &mut Vec<u8>) {
    out.clear();
    out.extend_from_slice(&0u32.to_le_bytes());
    let mut count = 0u32;
    for (ts, addr, bus, data) in crate::frames(input) {
        if bus != 1 || !(0x3a5..=0x3c4).contains(&addr) || data.len() != 24 {
            continue;
        }
        let track = (32 + addr - 0x3a5) as u8;
        let valid_cnt = signal(data, 47, 8, false, true) as u8;
        let status = signal(data, 25, 2, false, true) as u8;
        let measured = valid_cnt > 10;
        let d = signal(data, 63, 13, false, false) as i32;
        let y = signal(data, 76, 12, true, false) as i32;
        let v = signal(data, 88, 14, true, false) as i32;
        let a = signal(data, 118, 10, true, false) as i32;
        let vy = signal(data, 104, 13, true, false) as i32;
        let lane = signal(data, 103, 2, false, true) as u8;
        let sub = (data[6] >> 4) & 0x0f;
        let miss = data[6] & 0x0f;
        let rel_raw = data[16] >> 2;
        let (rel_slot, rel_id) = if (1..=32).contains(&rel_raw) {
            (rel_raw, rel_raw + 31)
        } else {
            (255, 0)
        };
        out.extend_from_slice(&ts.to_le_bytes());
        out.extend_from_slice(&addr.to_le_bytes());
        out.push(track);
        out.push(measured as u8);
        out.push(status);
        out.push(valid_cnt);
        for x in [d, y, v, a, vy] {
            out.extend_from_slice(&x.to_le_bytes());
        }
        out.push(lane);
        out.push(sub);
        out.push(miss);
        out.push(rel_slot);
        out.push(rel_id);
        count += 1;
    }
    out[0..4].copy_from_slice(&count.to_le_bytes());
}

// DBC Motorola start-bit extraction uses bit indices numbered LSB-first in
// each byte; the DBC start bit is the signal MSB. Intel uses the ordinary
// little-endian bit offset. These fields are at most 14 bits wide.
fn signal(data: &[u8], start: usize, len: usize, signed: bool, motorola: bool) -> i64 {
    let mut value = 0u64;
    if !motorola {
        let mut raw = 0u64;
        for i in 0..8 {
            if start / 8 + i < data.len() {
                raw |= (data[start / 8 + i] as u64) << (8 * i);
            }
        }
        value = (raw >> (start % 8)) & ((1u64 << len) - 1);
    } else {
        let mut bit = start;
        let mut remaining = len;
        while remaining > 0 {
            let available = bit % 8 + 1;
            let take = remaining.min(available);
            let shift = (available - take) as u32;
            let mask = ((1u16 << take) - 1) as u8;
            value = (value << take) | (((data[bit / 8] >> shift) & mask) as u64);
            remaining -= take;
            if remaining > 0 {
                bit = (bit / 8 - 1) * 8 + 7;
            }
        }
    }
    if signed && (value & (1u64 << (len - 1))) != 0 {
        (value as i64) - (1i64 << len)
    } else {
        value as i64
    }
}
