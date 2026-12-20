//! Wire-compatible PV5 JetLink primitives. No allocation or retained frame pointers.
//! Safety for all exports: callers hold the specified initialized input spans
//! and uniquely owned, disjoint output spans for the entire synchronous call.
use std::{ptr, slice};

const MAX: usize = 1 << 20;
const PIXELS: usize = 65536;

// Inputs and outputs are disjoint aligned arrays of 8,2,2,8,8,2,2 f32.
#[no_mangle]
pub unsafe extern "C" fn pv5_jl_scalars(
    desire: *const f32,
    traffic: *const f32,
    action: *const f32,
    previous: *mut f32,
    pulse: *mut f32,
    out_traffic: *mut f32,
    out_action: *mut f32,
) -> i32 {
    let ptrs = [
        desire,
        traffic,
        action,
        previous,
        pulse,
        out_traffic,
        out_action,
    ];
    let sizes = [32, 8, 8, 32, 32, 8, 8];
    for (i, &p) in ptrs.iter().enumerate() {
        if p.is_null() || !p.is_aligned() {
            return 0;
        }
        for j in 0..i {
            if (p as usize) < (ptrs[j] as usize).saturating_add(sizes[j])
                && (ptrs[j] as usize) < (p as usize).saturating_add(sizes[i])
            {
                return 0;
            }
        }
    }
    for i in 0..8 {
        let value = if i == 0 { 0.0 } else { *desire.add(i) };
        *pulse.add(i) = if value - *previous.add(i) > 0.99f32 {
            value
        } else {
            0.0
        };
        *previous.add(i) = value;
    }
    ptr::copy_nonoverlapping(traffic, out_traffic, 2);
    ptr::copy_nonoverlapping(action, out_action, 2);
    1
}
const WIRE: usize = 32768;
const BODY: usize = WIRE - 48;
const MAGIC: u32 = 0x4b4e4c4a;

fn finite(raw: &[u8], width: usize) -> bool {
    // Unaligned buffers are valid on the wire. Check exponent bits, including
    // signaling NaNs; do not canonicalize or round model data.
    if width == 2 {
        raw.chunks_exact(2)
            .fold(0u32, |bad, p| bad | u32::from(p[1] & 0x7c == 0x7c))
            == 0
    } else {
        raw.chunks_exact(4).fold(0u32, |bad, p| {
            bad | u32::from((u16::from_le_bytes([p[2], p[3]]) & 0x7f80) == 0x7f80)
        }) == 0
    }
}

#[no_mangle]
pub unsafe extern "C" fn pv5_jl_finite(src: *const u8, n: usize, width: usize) -> i32 {
    if src.is_null() || !matches!(width, 2 | 4) || n > 64 * MAX || n % width != 0 {
        return -1;
    }
    let data = slice::from_raw_parts(src, n);
    i32::from(finite(data, width))
}

const fn half_table() -> [u16; 256] {
    let mut table = [0; 256];
    let mut i = 1u32;
    while i < 256 {
        let power = 31 - i.leading_zeros();
        table[i as usize] = (((power + 15) << 10) | ((i << (10 - power)) & 1023)) as u16;
        i += 1;
    }
    table
}
static HALF: [u16; 256] = half_table();

#[no_mangle]
pub unsafe extern "C" fn pv5_jl_image(src: *const u8, n: usize, dst: *mut u8, len: usize) -> i32 {
    if src.is_null() || dst.is_null() || n > 16 * MAX || len != 2 * n || (dst as usize) & 1 != 0 {
        return -1;
    }
    let out = slice::from_raw_parts_mut(dst.cast::<u16>(), n);
    for (d, &v) in out.iter_mut().zip(slice::from_raw_parts(src, n)) {
        *d = HALF[v as usize];
    }
    1
}

// direction 0 compress (canonical exact u8 pixels only), 1 expand, 2 validate
// and stage an uncompressed model map; preserve the context prefix and suffix.
#[no_mangle]
pub unsafe extern "C" fn pv5_jl_map(
    src: *const u8,
    n: usize,
    at: usize,
    dst: *mut u8,
    len: usize,
    direction: u32,
) -> i32 {
    let (read, write) = match direction {
        0 => (4, 1),
        1 => (1, 4),
        2 => (4, 4),
        _ => return -1,
    };
    if src.is_null()
        || dst.is_null()
        || n > MAX
        || at > n
        || n - at < read * PIXELS
        || len != n - read * PIXELS + write * PIXELS
    {
        return -1;
    }
    let data = slice::from_raw_parts(src, n);
    let out = slice::from_raw_parts_mut(dst, len);
    let pixels = &data[at..at + read * PIXELS];
    let target = &mut out[at..at + write * PIXELS];
    match direction {
        0 => {
            let mut bad = 0u32;
            for (p, d) in pixels.chunks_exact(4).zip(target.iter_mut()) {
                let bits = u32::from_le_bytes([p[0], p[1], p[2], p[3]]);
                *d = f32::from_bits(bits) as u8;
                bad |= (*d as f32).to_bits() ^ bits;
            }
            if bad != 0 {
                return 0;
            }
        }
        1 => {
            for (&p, d) in pixels.iter().zip(target.chunks_exact_mut(4)) {
                d.copy_from_slice(&(p as f32).to_le_bytes());
            }
        }
        _ => {
            if !pixels
                .chunks_exact(4)
                .all(|p| (0.0..=255.0).contains(&f32::from_le_bytes([p[0], p[1], p[2], p[3]])))
            {
                return 0;
            }
            target.copy_from_slice(pixels);
        }
    }
    out[..at].copy_from_slice(&data[..at]);
    out[at + write * PIXELS..].copy_from_slice(&data[at + read * PIXELS..]);
    1
}

fn put16(p: &mut [u8], i: usize, v: u16) {
    p[i..i + 2].copy_from_slice(&v.to_le_bytes());
}
fn put32(p: &mut [u8], i: usize, v: u32) {
    p[i..i + 4].copy_from_slice(&v.to_le_bytes());
}
fn get16(p: &[u8], i: usize) -> u16 {
    u16::from_le_bytes([p[i], p[i + 1]])
}
fn get32(p: &[u8], i: usize) -> u32 {
    u32::from_le_bytes([p[i], p[i + 1], p[i + 2], p[i + 3]])
}
fn header(p: &mut [u8], version: u16, kind: u16, seq: u32, flags: u32, n: u32) {
    put32(p, 0, MAGIC);
    put16(p, 4, version);
    put16(p, 6, kind);
    put32(p, 8, seq);
    put32(p, 12, flags);
    put32(p, 16, n);
    p[20..32].fill(0);
}
fn pad(total: usize, alignment: usize) -> usize {
    (alignment - total % alignment) % alignment
}

#[no_mangle]
pub unsafe extern "C" fn pv5_jl_header(
    dst: *mut u8,
    version: u16,
    kind: u16,
    seq: u32,
    mut flags: u32,
    n: u32,
    align: usize,
) -> i32 {
    if dst.is_null() || !matches!(version, 2 | 3) || align > 16384 || n > 16 * MAX as u32 {
        return -1;
    }
    let total = n as usize + 32;
    let extra = if align > 0 {
        pad(total, align)
    } else if total % (if version == 2 { 1024 } else { 512 }) == 0 {
        flags |= 128;
        1
    } else {
        0
    };
    header(
        slice::from_raw_parts_mut(dst, 32),
        version,
        kind,
        seq,
        flags,
        n,
    );
    extra as i32
}

#[no_mangle]
pub unsafe extern "C" fn pv5_jl_parse(
    src: *const u8,
    n: usize,
    version: u16,
    align: usize,
    dst: *mut u32,
) -> i32 {
    if src.is_null() || dst.is_null() || n < 32 || !matches!(version, 2 | 3) || align > 16384 {
        return -1;
    }
    let data = slice::from_raw_parts(src, 32);
    let len = get32(data, 16);
    if get32(data, 0) != MAGIC || get16(data, 4) != version || len > 16 * MAX as u32 {
        return -1;
    }
    let flags = get32(data, 12);
    let extra = if align == 0 {
        ((flags & 128) != 0) as usize
    } else {
        pad(32 + len as usize, align)
    };
    ptr::write_unaligned(
        dst.cast::<[u32; 4]>(),
        [get16(data, 6) as u32, get32(data, 8), flags, len],
    );
    extra as i32
}

fn kind_ok(kind: u16) -> bool {
    matches!(kind, 8 | 0x4000..=0x4002 | 0x4021)
}

// Host prefetch is bounded by one validated logical request. Never consume
// bytes from the next message or wait for an idle peer to send more.
#[no_mangle]
pub unsafe extern "C" fn pv5_jl_prefetch(src: *const u8, n: usize) -> i32 {
    if src.is_null() || !(17..=BODY + 16).contains(&n) {
        return -1;
    }
    let row = slice::from_raw_parts(src, n);
    let size = get32(row, 4) as usize;
    if !kind_ok(get16(row, 0))
        || get16(row, 2) != 0
        || get32(row, 8) != 0
        || !(1..=MAX).contains(&size)
        || n - 16 != BODY.min(size)
    {
        return -1;
    }
    let remaining = size - (n - 16);
    let tail = remaining % BODY;
    let last = if tail == 0 {
        0
    } else {
        (48 + tail).div_ceil(16384) * 16384
    };
    (remaining / BODY * WIRE + last) as i32
}

// CRC is the platform's existing IEEE zlib implementation, never CRC32C.
// Pack directly into the complete AIO submission instead of joining each frame twice.
#[repr(C)]
pub struct InputSpan {
    data: *const u8,
    length: usize,
}

#[no_mangle]
pub unsafe extern "C" fn pv5_jl_chunks(
    src: *const InputSpan,
    sources: usize,
    n: usize,
    kind: u16,
    seq: u32,
    crc: u32,
    dst: *mut u8,
    len: usize,
) -> i32 {
    if src.is_null()
        || !src.is_aligned()
        || !(1..=32).contains(&sources)
        || dst.is_null()
        || n == 0
        || n > MAX
        || !kind_ok(kind)
    {
        return -1;
    }
    let count = n.div_ceil(BODY);
    let need = (count - 1) * WIRE + (48 + n - (count - 1) * BODY).div_ceil(16384) * 16384;
    if len != need {
        return -1;
    }
    let inputs = slice::from_raw_parts(src, sources);
    if inputs
        .iter()
        .any(|s| s.length > MAX || (s.length != 0 && s.data.is_null()))
        || inputs.iter().map(|s| s.length).sum::<usize>() != n
    {
        return -1;
    }
    let mut index = 0;
    let mut offset = 0;
    let out = slice::from_raw_parts_mut(dst, len);
    for i in 0..count {
        let length = BODY.min(n - i * BODY);
        let p = &mut out[i * WIRE..];
        header(p, 2, 0x4020, seq, 0, (16 + length) as u32);
        put16(p, 32, kind);
        put16(p, 34, 0);
        put32(p, 36, n as u32);
        put32(p, 40, (i * BODY) as u32);
        put32(p, 44, crc);
        let mut done = 0;
        while done < length {
            let s = &inputs[index];
            let take = (length - done).min(s.length - offset);
            if take > 0 {
                ptr::copy_nonoverlapping(s.data.add(offset), p.as_mut_ptr().add(48 + done), take);
                done += take;
                offset += take;
            }
            if offset == s.length {
                index += 1;
                offset = 0;
            }
        }
        if i + 1 == count {
            p[48 + length..].fill(0);
        }
    }
    count as i32
}
