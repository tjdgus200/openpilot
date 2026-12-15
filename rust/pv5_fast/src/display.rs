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
