//! Linux 64-bit AF_UNIX stream data path. The Python caller owns the fd,
//! the absolute CLOCK_MONOTONIC deadline and all buffers. Never retry an
//! entire message after partial progress. SCM_RIGHTS stays with the owner.
use std::ffi::{c_int, c_short, c_void};
use std::io;
use std::ptr;

#[repr(C)]
#[derive(Clone, Copy)]
pub struct Span {
    base: *mut u8,
    len: usize,
}

#[repr(C)]
struct Msg {
    name: *mut c_void,
    name_len: u32,
    iov: *const Span,
    count: usize,
    control: *mut c_void,
    control_len: usize,
    flags: c_int,
}

#[repr(C)]
struct Poll {
    fd: c_int,
    events: c_short,
    revents: c_short,
}
#[repr(C)]
struct Time {
    seconds: i64,
    nanos: i64,
}

extern "C" {
    fn readv(fd: c_int, spans: *const Span, count: c_int) -> isize;
    fn writev(fd: c_int, spans: *const Span, count: c_int) -> isize;
    fn sendmsg(fd: c_int, msg: *const Msg, flags: c_int) -> isize;
    fn recv(fd: c_int, buf: *mut u8, len: usize, flags: c_int) -> isize;
    fn ppoll(fds: *mut Poll, count: usize, timeout: *const Time, mask: *const c_void) -> c_int;
    fn clock_gettime(clock: c_int, ts: *mut Time) -> c_int;
}

fn errno() -> i32 {
    io::Error::last_os_error().raw_os_error().unwrap_or(5)
}

// FunctionFS short requests and EINTR are handled by the original transport.
// In particular a partial write must never be silently retried here.
#[no_mangle]
pub unsafe extern "C" fn pv5_jl_endpoint(fd: i32, spans: *const Span, n: usize, write: i32) -> i32 {
    if spans.is_null() || !(1..=64).contains(&n) || !(0..=1).contains(&write) {
        return -22;
    }
    let result = if write == 1 {
        writev(fd, spans, n as i32)
    } else {
        readv(fd, spans, n as i32)
    };
    if result < 0 {
        -errno()
    } else {
        result as i32
    }
}

// -1 timeout without progress, -2 timeout after progress, -3 disconnect,
// -4 invalid call. Negative results are terminal for this call.
#[no_mangle]
pub unsafe extern "C" fn pv5_jl_transfer(
    fd: i32,
    spans: *const Span,
    count: usize,
    deadline: f64,
    write: i32,
) -> i32 {
    if fd < 0
        || spans.is_null()
        || !(1..=12).contains(&count)
        || !deadline.is_finite()
        || !(0..=1).contains(&write)
        || (write == 0 && count != 1)
    {
        return -4;
    }
    let mut iov = [Span {
        base: ptr::null_mut(),
        len: 0,
    }; 12];
    let mut total = 0usize;
    for (i, v) in iov[..count].iter_mut().enumerate() {
        *v = ptr::read_unaligned(spans.add(i));
        if v.len > (1 << 20) + 4 || (v.base.is_null() && v.len != 0) {
            return -4;
        }
        total += v.len;
    }
    if total > (1 << 20) + 4 {
        return -4;
    }
    let mut pos = 0;
    let mut done = 0;
    let mut wait = false;
    // Negative values encode a socket timeout per operation. Only positive
    // progress starts a fresh interval. The model's absolute deadline never moves.
    let mut until = deadline;
    while done < total {
        let mut now = Time {
            seconds: 0,
            nanos: 0,
        };
        if clock_gettime(1, &mut now) != 0 {
            return -3;
        }
        let stamp = now.seconds as f64 + now.nanos as f64 * 1e-9;
        if until < 0.0 {
            until = stamp - deadline;
        }
        let left = until - stamp;
        if left <= 0.0 {
            return if done == 0 { -1 } else { -2 };
        }
        if wait {
            let mut p = Poll {
                fd,
                events: if write == 1 { 4 } else { 1 },
                revents: 0,
            };
            let ts = Time {
                seconds: left as i64,
                nanos: (left.fract() * 1e9) as i64,
            };
            let r = ppoll(&mut p, 1, &ts, ptr::null());
            if r < 0 && errno() != 4 {
                return -3;
            }
            wait = r <= 0;
            continue;
        }
        // MSG_DONTWAIT and MSG_NOSIGNAL never alter descriptor state.
        let n = if write == 1 {
            let msg = Msg {
                name: ptr::null_mut(),
                name_len: 0,
                iov: iov.as_ptr().add(pos),
                count: count - pos,
                control: ptr::null_mut(),
                control_len: 0,
                flags: 0,
            };
            sendmsg(fd, &msg, 0x4040)
        } else {
            recv(fd, iov[0].base, iov[0].len, 0x40)
        };
        if n < 0 {
            match errno() {
                4 => continue,
                11 => {
                    wait = true;
                    continue;
                }
                _ => return -3,
            }
        }
        if n == 0 || n as usize > total - done {
            return -3;
        }
        done += n as usize;
        until = deadline;
        let mut used = n as usize;
        while pos < count && used >= iov[pos].len {
            used -= iov[pos].len;
            pos += 1;
        }
        if used > 0 && pos < count {
            iov[pos].base = iov[pos].base.add(used);
            iov[pos].len -= used;
        }
    }
    1
}
