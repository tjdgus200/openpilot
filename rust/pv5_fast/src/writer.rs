//! Bounded Linux native AIO sender and receiver used by JetLink FunctionFS.
//! Slot buffers and iocbs remain allocated until their exact completion.
#[cfg(all(
    target_os = "linux",
    any(target_arch = "x86_64", target_arch = "aarch64")
))]
mod linux {
    use std::alloc::{alloc_zeroed, dealloc, Layout};
    use std::ffi::c_void;
    use std::mem::size_of;
    use std::ptr;
    const DEPTH: usize = 128;
    const CHUNK: usize = 32768;
    const MAX_FRAMES: usize = 136;
    const EINVAL: i32 = 22;
    const EIO: i32 = 5;
    const EINTR: i32 = 4;
    const EBUSY: i32 = 16;
    const ETIMEDOUT: i32 = 110;
    const EPROTO: i32 = 71;
    const ENOMEM: i32 = 12;
    const IOCB_CMD_PWRITE: u16 = 1;
    const _: () = assert!(size_of::<IoCb>() == 64 && size_of::<IoEvent>() == 32);
    include!("reader.rs");
    const CLOCK_MONOTONIC: i32 = 1;
    #[cfg(target_arch = "x86_64")]
    const NR_IO_SETUP: isize = 206;
    #[cfg(target_arch = "x86_64")]
    const NR_IO_DESTROY: isize = 207;
    #[cfg(target_arch = "x86_64")]
    const NR_IO_GETEVENTS: isize = 208;
    #[cfg(target_arch = "x86_64")]
    const NR_IO_SUBMIT: isize = 209;
    #[cfg(target_arch = "aarch64")]
    const NR_IO_SETUP: isize = 0;
    #[cfg(target_arch = "aarch64")]
    const NR_IO_DESTROY: isize = 1;
    #[cfg(target_arch = "aarch64")]
    const NR_IO_GETEVENTS: isize = 4;
    #[cfg(target_arch = "aarch64")]
    const NR_IO_SUBMIT: isize = 2;
    #[repr(C)]
    struct Timespec {
        tv_sec: i64,
        tv_nsec: i64,
    }
    #[repr(C)]
    struct IoCb {
        aio_data: u64,
        aio_key: u32,
        aio_rw_flags: u32,
        aio_lio_opcode: u16,
        aio_reqprio: i16,
        aio_fildes: u32,
        aio_buf: u64,
        aio_nbytes: u64,
        aio_offset: i64,
        aio_reserved2: u64,
        aio_flags: u32,
        aio_resfd: u32,
    }
    #[repr(C)]
    #[derive(Clone, Copy)]
    struct IoEvent {
        data: u64,
        obj: u64,
        res: i64,
        res2: i64,
    }
    #[repr(C)]
    struct Slot {
        cb: IoCb,
        data: *mut u8,
        sequence: u64,
        pending: i32,
    }
    #[repr(C)]
    struct Writer {
        context: u64,
        fd: i32,
        failed: i32,
        regular: i32,
        deferred: i32,
        depth: i32,
        pending: i32,
        quantum: i32,
        file_offset: u64,
        sequence: u64,
    }
    extern "C" {
        fn syscall(number: isize, ...) -> isize;
        fn clock_gettime(clock_id: i32, tp: *mut Timespec) -> i32;
        fn __errno_location() -> *mut i32;
    }
    #[inline]
    unsafe fn set_errno(value: i32) {
        *__errno_location() = value;
    }
    fn writer_layout(depth: usize, quantum: usize) -> Option<Layout> {
        let slots = size_of::<Writer>().checked_add(depth.checked_mul(size_of::<Slot>())?)?;
        let bytes = slots.checked_add(depth.checked_mul(quantum)?)?;
        Layout::from_size_align(bytes, 8).ok()
    }
    #[inline]
    unsafe fn slots(w: *mut Writer) -> *mut Slot {
        (w as *mut u8).add(size_of::<Writer>()) as *mut Slot
    }
    #[inline]
    unsafe fn buffers(w: *mut Writer) -> *mut u8 {
        slots(w).add((*w).depth as usize) as *mut u8
    }
    #[inline]
    unsafe fn now() -> f64 {
        let mut t = Timespec {
            tv_sec: 0,
            tv_nsec: 0,
        };
        if clock_gettime(CLOCK_MONOTONIC, &mut t) != 0 {
            return 0.0;
        }
        t.tv_sec as f64 + t.tv_nsec as f64 * 1.0e-9
    }
    #[inline]
    unsafe fn fail(w: *mut Writer, error: i32) -> i32 {
        if (*w).failed == 0 {
            (*w).failed = error;
        }
        (*w).failed
    }
    unsafe fn collect(w: *mut Writer, min_events: usize, seconds: f64) -> i32 {
        if (*w).pending == 0 {
            return 0;
        }
        let sec = seconds as i64;
        let timeout = Timespec {
            tv_sec: sec,
            tv_nsec: ((seconds - sec as f64) * 1.0e9) as i64,
        };
        let mut events = [IoEvent {
            data: 0,
            obj: 0,
            res: 0,
            res2: 0,
        }; DEPTH];
        let received = syscall(
            NR_IO_GETEVENTS,
            (*w).context,
            min_events as isize,
            (*w).depth as isize,
            events.as_mut_ptr(),
            &timeout as *const Timespec,
        );
        if received < 0 {
            let errno = *__errno_location();
            return if errno == EINTR { 0 } else { fail(w, -errno) };
        }
        if received as usize > (*w).depth as usize {
            return fail(w, -EPROTO);
        }
        let slots_ptr = slots(w);
        for event in events.iter().take(received as usize) {
            let mut found = ptr::null_mut();
            for i in 0..(*w).depth as usize {
                let s = slots_ptr.add(i);
                if event.obj == ptr::addr_of_mut!((*s).cb) as u64 {
                    found = s;
                    break;
                }
            }
            if found.is_null() || (*found).pending == 0 || event.data != (*found).sequence {
                fail(w, -EPROTO);
                continue;
            }
            (*found).pending = 0;
            (*w).pending -= 1;
            let expected = (*found).cb.aio_nbytes as i64;
            if event.res != expected || (event.res2 != 0 && event.res2 != event.res) {
                fail(
                    w,
                    if event.res < 0 {
                        event.res as i32
                    } else {
                        -EIO
                    },
                );
            }
        }
        if (*w).failed != 0 {
            (*w).failed
        } else {
            received as i32
        }
    }
    #[no_mangle]
    pub unsafe extern "C" fn pv5_jetlink_writer_create(
        fd: i32,
        regular: i32,
        deferred: i32,
        quantum: i32,
    ) -> *mut c_void {
        if (quantum != 8192 && quantum != CHUNK as i32)
            || (deferred == 0 && quantum != CHUNK as i32)
        {
            set_errno(EINVAL);
            return ptr::null_mut();
        }
        let depth = if deferred != 0 {
            (1 << 20) / quantum as usize
        } else {
            16
        };
        let layout = match writer_layout(depth, quantum as usize) {
            Some(x) => x,
            None => {
                set_errno(ENOMEM);
                return ptr::null_mut();
            }
        };
        let w = alloc_zeroed(layout) as *mut Writer;
        if w.is_null() {
            set_errno(ENOMEM);
            return ptr::null_mut();
        }
        (*w).fd = fd;
        (*w).regular = regular;
        (*w).deferred = i32::from(deferred != 0);
        (*w).depth = depth as i32;
        (*w).quantum = quantum;
        let slots_ptr = slots(w);
        let buffer_ptr = buffers(w);
        for i in 0..depth {
            ptr::addr_of_mut!((*slots_ptr.add(i)).data).write(buffer_ptr.add(i * quantum as usize));
        }
        let result = syscall(NR_IO_SETUP, depth as u32, ptr::addr_of_mut!((*w).context));
        if result < 0 {
            let error = *__errno_location();
            dealloc(w as *mut u8, layout);
            set_errno(error);
            return ptr::null_mut();
        }
        w as *mut c_void
    }
    #[no_mangle]
    pub unsafe extern "C" fn pv5_jetlink_writer_poll(pointer: *mut c_void) -> i32 {
        if pointer.is_null() {
            return -EINVAL;
        }
        let w = pointer as *mut Writer;
        collect(w, 0, 0.0);
        (*w).failed
    }
    #[no_mangle]
    pub unsafe extern "C" fn pv5_jetlink_writer_send(
        pointer: *mut c_void,
        data: *const u8,
        size: usize,
        lengths: *const u32,
        count: u32,
        budget: f64,
    ) -> i32 {
        if pointer.is_null()
            || data.is_null()
            || lengths.is_null()
            || count == 0
            || count as usize > MAX_FRAMES
            || !(budget > 0.0 && budget <= 0.5)
        {
            return -EINVAL;
        }
        let w = pointer as *mut Writer;
        if (*w).failed != 0 {
            return (*w).failed;
        }
        let lens = std::slice::from_raw_parts(lengths, count as usize);
        let mut total = 0usize;
        for &length in lens {
            if length == 0 || length > (*w).quantum as u32 {
                return -EINVAL;
            }
            total = match total.checked_add(length as usize) {
                Some(v) => v,
                None => return -EINVAL,
            };
        }
        if total != size {
            return -EINVAL;
        }
        if pv5_jetlink_writer_poll(pointer) < 0 {
            return (*w).failed;
        }
        if (*w).deferred == 0 && (*w).pending != 0 {
            return fail(w, -EBUSY);
        }
        let deadline = now() + budget;
        let mut issued = 0usize;
        let mut offset = 0usize;
        while issued < count as usize || ((*w).deferred == 0 && (*w).pending != 0) {
            if now() >= deadline {
                return fail(w, -ETIMEDOUT);
            }
            let mut batch = [ptr::null_mut::<IoCb>(); DEPTH];
            let mut n = 0usize;
            let slots_ptr = slots(w);
            for i in 0..(*w).depth as usize {
                if issued + n >= count as usize {
                    break;
                }
                let s = slots_ptr.add(i);
                if (*s).pending != 0 {
                    continue;
                }
                let len = lens[issued + n] as usize;
                ptr::copy_nonoverlapping(data.add(offset), (*s).data, len);
                offset += len;
                ptr::write(&mut (*s).cb, std::mem::zeroed());
                (*s).sequence = (*w).sequence;
                (*w).sequence = (*w).sequence.wrapping_add(1);
                (*s).cb.aio_data = (*s).sequence;
                (*s).cb.aio_lio_opcode = IOCB_CMD_PWRITE;
                (*s).cb.aio_fildes = (*w).fd as u32;
                (*s).cb.aio_buf = (*s).data as u64;
                (*s).cb.aio_nbytes = len as u64;
                (*s).cb.aio_offset = if (*w).regular != 0 {
                    ((*w).file_offset as usize + offset - len) as i64
                } else {
                    0
                };
                batch[n] = &mut (*s).cb;
                n += 1;
            }
            if n != 0 {
                let submitted = syscall(NR_IO_SUBMIT, (*w).context, n as isize, batch.as_mut_ptr());
                if submitted > 0 {
                    if submitted as usize > n {
                        return fail(w, -EPROTO);
                    }
                    for &cb in batch.iter().take(submitted as usize) {
                        let mut found = false;
                        for i in 0..(*w).depth as usize {
                            let s = slots_ptr.add(i);
                            if cb == ptr::addr_of_mut!((*s).cb) {
                                (*s).pending = 1;
                                found = true;
                                break;
                            }
                        }
                        if !found {
                            return fail(w, -EPROTO);
                        }
                    }
                    (*w).pending += submitted as i32;
                    issued += submitted as usize;
                }
                if submitted != n as isize {
                    return fail(
                        w,
                        if submitted < 0 {
                            -(*__errno_location())
                        } else {
                            -EIO
                        },
                    );
                }
            }
            if (*w).deferred != 0 && issued == count as usize {
                break;
            }
            let left = deadline - now();
            if left <= 0.0 {
                return fail(w, -ETIMEDOUT);
            }
            if collect(w, 1, left) < 0 {
                return (*w).failed;
            }
        }
        (*w).file_offset = (*w).file_offset.wrapping_add(size as u64);
        0
    }
    #[no_mangle]
    pub unsafe extern "C" fn pv5_jetlink_writer_close(pointer: *mut c_void) -> i32 {
        if pointer.is_null() {
            return 0;
        }
        let w = pointer as *mut Writer;
        if (*w).deferred != 0 {
            let deadline = now() + 0.5;
            while (*w).pending != 0 && now() < deadline {
                let left = deadline - now();
                if left <= 0.0 {
                    break;
                }
                collect(w, 1, left);
            }
            if (*w).pending != 0 {
                return -ETIMEDOUT;
            }
        }
        if syscall(NR_IO_DESTROY, (*w).context) < 0 {
            return -*__errno_location();
        }
        let layout = match writer_layout((*w).depth as usize, (*w).quantum as usize) {
            Some(x) => x,
            None => return -EINVAL,
        };
        dealloc(w as *mut u8, layout);
        0
    }
}
