//! Read-only update transport. Never own the file descriptor or choose a path.
//! Frame a file range directly in the caller's reusable USB transmit buffer.
use std::ffi::c_int;

extern "C" {
    fn pread(fd: c_int, buf: *mut u8, count: usize, offset: i64) -> isize;
}

/// # Safety
/// dst must point to a writable allocation of cap bytes for this call.
/// The caller owns fd, verifies the file and checks permission for every send.
#[no_mangle]
pub unsafe extern "C" fn pv5_update_block(
    fd: c_int,
    index: u8,
    file_offset: u64,
    wire_offset: u64,
    dst: *mut u8,
    cap: usize,
) -> isize {
    const HEADER: usize = 9;
    if fd < 0
        || index > 1
        || file_offset > i64::MAX as u64
        || dst.is_null()
        || !(HEADER + 1..=HEADER + 256 * 1024).contains(&cap)
    {
        return -1;
    }
    let n = pread(fd, dst.add(HEADER), cap - HEADER, file_offset as i64);
    if n <= 0 {
        return n;
    }
    dst.write(index);
    std::ptr::copy_nonoverlapping(wire_offset.to_le_bytes().as_ptr(), dst.add(1), 8);
    n + HEADER as isize
}

#[cfg(test)]
mod tests {
    #[test]
    fn bad_lengths_do_not_access_output() {
        for len in [0, 9, 262154, usize::MAX] {
            assert_eq!(
                unsafe { super::pv5_update_block(0, 0, 1, 0, std::ptr::null_mut(), len) },
                -1
            );
        }
    }
}
