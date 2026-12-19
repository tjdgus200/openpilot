//! Scalar ABI. No pointers, allocation, I/O, target selection or global state.
#![cfg_attr(all(target_os = "linux", target_arch = "aarch64"), no_std)]
mod gap;
#[cfg(all(target_os = "linux", target_arch = "aarch64"))]
#[panic_handler]
fn panic(_: &core::panic::PanicInfo<'_>) -> ! {
    // Not reachable from this ABI. Do not unwind across the C boundary.
    unsafe { core::arch::asm!("brk #0", options(noreturn)) }
}

#[no_mangle]
pub extern "C" fn pv5_gap_v1(
    distance: f64,
    closing: f64,
    ego: f64,
    follow_s: f64,
    stop_m: f64,
    previous: f64,
    elapsed: f64,
) -> f64 {
    if !previous.is_finite() || !(0.0..=0.12).contains(&elapsed) || elapsed == 0.0 {
        return f64::NAN;
    }
    let cfg = gap::Gap { follow_s, stop_m };
    match cfg.limit(distance, closing, ego) {
        Some(goal) => gap::slew(goal, previous.clamp(-0.5, 2.0), elapsed),
        None => f64::NAN,
    }
}
