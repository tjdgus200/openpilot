// Same 4 x 16 KiB receive window as the original FunctionFS pipeline.
// The owning transport must stop the read loop before destroying the handle.
const RX: usize = 16384;
const WINDOW: usize = 4;
#[repr(C)]
struct ReadSlot {
    cb: IoCb,
    bytes: [u8; RX],
    sequence: u64,
    pending: bool,
    result: i64,
}
#[repr(C)]
struct Reader {
    context: u64,
    slots: [ReadSlot; WINDOW],
    issued: u64,
    consumed: u64,
    fd: i32,
    error: i32,
    step: u64,
}

#[no_mangle]
pub unsafe extern "C" fn pv5_jetlink_aio_create(fd: i32, step: u64) -> *mut c_void {
    let r = alloc_zeroed(Layout::new::<Reader>()).cast::<Reader>();
    if r.is_null() {
        set_errno(ENOMEM);
        return ptr::null_mut();
    }
    (*r).fd = fd;
    (*r).step = step;
    if syscall(NR_IO_SETUP, WINDOW as u32, ptr::addr_of_mut!((*r).context)) < 0 {
        let error = *__errno_location();
        dealloc(r.cast(), Layout::new::<Reader>());
        set_errno(error);
        return ptr::null_mut();
    }
    r.cast()
}

unsafe fn queue_read(r: *mut Reader, slot: *mut ReadSlot) -> Result<(), i32> {
    let seq = (*r).issued;
    let cb = ptr::addr_of_mut!((*slot).cb);
    ptr::write_bytes(cb, 0, 1); // opcode zero is IOCB_CMD_PREAD
    (*cb).aio_data = seq;
    (*cb).aio_fildes = (*r).fd as u32;
    (*cb).aio_buf = ptr::addr_of_mut!((*slot).bytes) as u64;
    (*cb).aio_nbytes = RX as u64;
    (*cb).aio_offset = (*r).step.wrapping_mul(seq) as i64;
    let n = syscall(NR_IO_SUBMIT, (*r).context, 1isize, &cb as *const *mut IoCb);
    if n != 1 {
        return Err(if n < 0 { -*__errno_location() } else { -EIO });
    }
    (*slot).sequence = seq;
    (*slot).pending = true;
    (*r).issued = seq.wrapping_add(1);
    Ok(())
}

unsafe fn ordered_read(r: *mut Reader, dst: *mut u8) -> Result<i32, i32> {
    let slots = ptr::addr_of_mut!((*r).slots).cast::<ReadSlot>();
    if (*r).issued == 0 {
        for i in 0..WINDOW {
            queue_read(r, slots.add(i))?;
        }
    }
    let next = slots.add((*r).consumed as usize % WINDOW);
    loop {
        if !(*next).pending {
            break;
        }
        let mut events = [IoEvent {
            data: 0,
            obj: 0,
            res: 0,
            res2: 0,
        }; WINDOW];
        let n = syscall(
            NR_IO_GETEVENTS,
            (*r).context,
            1isize,
            WINDOW as isize,
            events.as_mut_ptr(),
            ptr::null::<Timespec>(),
        );
        if n < 0 {
            let error = *__errno_location();
            if error == EINTR {
                continue;
            }
            return Err(-error);
        }
        if n as usize > WINDOW {
            return Err(-EPROTO);
        }
        for e in &events[..n as usize] {
            let s = slots.add(e.data as usize % WINDOW);
            if !(*s).pending
                || e.data != (*s).sequence
                || e.obj != ptr::addr_of_mut!((*s).cb) as u64
            {
                return Err(-EPROTO);
            }
            (*s).pending = false;
            (*s).result = e.res;
        }
    }
    let size = (*next).result;
    if (*next).sequence != (*r).consumed || size > RX as i64 || size < -4095 {
        return Err(-EPROTO);
    }
    if size <= 0 {
        return Err(if size == 0 { -61 } else { size as i32 });
    } // ENODATA
    ptr::copy_nonoverlapping(ptr::addr_of!((*next).bytes).cast(), dst, size as usize);
    (*r).consumed = (*r).consumed.wrapping_add(1);
    queue_read(r, next)?;
    Ok(size as i32)
}

#[no_mangle]
pub unsafe extern "C" fn pv5_jetlink_aio_read(
    handle: *mut c_void,
    dst: *mut u8,
    capacity: usize,
) -> i32 {
    if handle.is_null() || dst.is_null() || capacity < RX {
        return -EINVAL;
    }
    let r = handle.cast::<Reader>();
    if (*r).error != 0 {
        return (*r).error;
    }
    ordered_read(r, dst).unwrap_or_else(|error| {
        (*r).error = error;
        error
    })
}

#[no_mangle]
pub unsafe extern "C" fn pv5_jetlink_aio_close(handle: *mut c_void) -> i32 {
    if handle.is_null() {
        return 0;
    }
    let r = handle.cast::<Reader>();
    if syscall(NR_IO_DESTROY, (*r).context) < 0 {
        return -*__errno_location();
    }
    dealloc(r.cast(), Layout::new::<Reader>());
    0
}
