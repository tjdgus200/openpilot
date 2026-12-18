//! Bounded, allocation-free display wire helpers.
//! Return required/output byte count, or -1 for invalid pointers/arguments.

const B64: &[u8; 64] = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";

#[no_mangle]
pub unsafe extern "C" fn pv5_display_b64_encoded_len(input_len: usize) -> isize {
    input_len
        .checked_add(2)
        .and_then(|n| n.checked_div(3))
        .and_then(|n| n.checked_mul(4))
        .and_then(|n| isize::try_from(n).ok())
        .unwrap_or(-1)
}

#[no_mangle]
pub unsafe extern "C" fn pv5_display_b64_encode(
    input: *const u8,
    input_len: usize,
    output: *mut u8,
    output_cap: usize,
) -> isize {
    let need = pv5_display_b64_encoded_len(input_len);
    if need < 0
        || output_cap < need as usize
        || (input_len > 0 && input.is_null())
        || (need > 0 && output.is_null())
    {
        return -1;
    }
    let src = if input_len == 0 {
        &[]
    } else {
        std::slice::from_raw_parts(input, input_len)
    };
    let dst = if need == 0 {
        &mut []
    } else {
        std::slice::from_raw_parts_mut(output, need as usize)
    };
    let mut i = 0;
    let mut o = 0;
    while i + 3 <= src.len() {
        let n = ((src[i] as u32) << 16) | ((src[i + 1] as u32) << 8) | src[i + 2] as u32;
        dst[o] = B64[((n >> 18) & 63) as usize];
        dst[o + 1] = B64[((n >> 12) & 63) as usize];
        dst[o + 2] = B64[((n >> 6) & 63) as usize];
        dst[o + 3] = B64[(n & 63) as usize];
        i += 3;
        o += 4;
    }
    if src.len() - i == 1 {
        let n = (src[i] as u32) << 16;
        dst[o] = B64[((n >> 18) & 63) as usize];
        dst[o + 1] = B64[((n >> 12) & 63) as usize];
        dst[o + 2] = b'=';
        dst[o + 3] = b'=';
    } else if src.len() - i == 2 {
        let n = ((src[i] as u32) << 16) | ((src[i + 1] as u32) << 8);
        dst[o] = B64[((n >> 18) & 63) as usize];
        dst[o + 1] = B64[((n >> 12) & 63) as usize];
        dst[o + 2] = B64[((n >> 6) & 63) as usize];
        dst[o + 3] = b'=';
    }
    need
}

// Match the Python HUD icon loader's alpha threshold and inclusive bounds.
// Callers provide a live RGBA8 span and a separate, aligned four-u32 output.
#[no_mangle]
pub unsafe extern "C" fn pv5_display_alpha_bounds(
    input: *const u8,
    input_len: usize,
    width: u32,
    height: u32,
    output: *mut u32,
) -> i32 {
    let (w, h) = (width as usize, height as usize);
    if !(1..=4096).contains(&w)
        || !(1..=4096).contains(&h)
        || input_len != w * h * 4
        || input.is_null()
        || output.is_null()
    {
        return -1;
    }
    let input = std::slice::from_raw_parts(input, input_len);
    let (mut min_x, mut min_y, mut max_x, mut max_y) = (w, h, 0, 0);
    for (y, row) in input.chunks_exact(w * 4).enumerate() {
        // Ignore empty rows and only inspect enough pixels to find both edges.
        let mut pixels = row.chunks_exact(4);
        if let Some(first) = pixels.position(|px| px[3] > 8) {
            let last = pixels
                .rposition(|px| px[3] > 8)
                .map_or(first, |x| first + 1 + x);
            min_x = min_x.min(first);
            min_y = min_y.min(y);
            max_x = max_x.max(last);
            max_y = y;
        }
    }
    if min_y == h {
        return 0;
    }
    for (i, value) in [min_x, min_y, max_x, max_y].into_iter().enumerate() {
        output.add(i).write(value as u32);
    }
    1
}

// Only opaque or translucent near-white pixels change; alpha remains intact.
#[no_mangle]
pub unsafe extern "C" fn pv5_display_recolor_rgba(
    data: *mut u8,
    len: usize,
    red: u8,
    green: u8,
    blue: u8,
) -> i32 {
    if data.is_null() || len == 0 || len > 4096 * 4096 * 4 || len % 4 != 0 {
        return -1;
    }
    let pixels = std::slice::from_raw_parts_mut(data, len);
    for pixel in pixels.chunks_exact_mut(4) {
        if pixel[3] != 0 && pixel[0] >= 220 && pixel[1] >= 220 && pixel[2] >= 220 {
            pixel[..3].copy_from_slice(&[red, green, blue]);
        }
    }
    1
}
