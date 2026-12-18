//! No retained Python pointers. The Linux AIO writer owns its staging buffers.
mod display;
#[cfg(all(target_os = "linux", target_pointer_width = "64"))]
mod update;
mod geometry;
#[cfg(all(
    target_os = "linux",
    target_pointer_width = "64",
    any(target_arch = "aarch64", target_arch = "x86_64")
))]
mod ipc;
mod jetlink;
mod nav;
#[cfg(all(
    target_os = "linux",
    target_pointer_width = "64",
    any(target_arch = "aarch64", target_arch = "x86_64")
))]
mod writer;

#[no_mangle]
pub extern "C" fn pv5_fast_abi() -> u32 {
    3
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn reject_invalid_width_before_read() {
        let sample = [0u8; 4];
        for width in [0, 1, 3, 5] {
            assert_eq!(
                unsafe { jetlink::pv5_jl_finite(sample.as_ptr(), 4, width) },
                -1
            );
        }
    }

    #[test]
    fn exhaustive_half_exponents() {
        for bits in 0..=u16::MAX {
            let raw = bits.to_le_bytes();
            let ok = unsafe { jetlink::pv5_jl_finite(raw.as_ptr(), 2, 2) };
            assert_eq!(ok, i32::from((bits & 0x7c00) != 0x7c00));
        }
    }

    #[test]
    fn route_rounds_both_half_ties_to_even() {
        let mut indices = [0usize; 5];
        assert_eq!(
            unsafe { nav::pv5_nav_limit_indices(11, 5, indices.as_mut_ptr(), 5) },
            5
        );
        assert_eq!(indices, [0, 2, 5, 8, 10]);
    }
}
