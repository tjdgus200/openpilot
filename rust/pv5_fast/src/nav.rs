//! Bounded navigation route packing helpers.
//!
use std::slice;

/// Return the same evenly spaced source indices without copying coordinate
/// payloads. This lets Python retain its original point objects while using
/// the native selection loop for oversized display routes.
#[no_mangle]
pub unsafe extern "C" fn pv5_nav_limit_indices(
    count: usize,
    max_points: usize,
    output: *mut usize,
    output_capacity: usize,
) -> i32 {
    if count == 0 || max_points == 0 {
        return 0;
    }
    let selected_count = count.min(max_points);
    if output.is_null() || selected_count > i32::MAX as usize || output_capacity < selected_count {
        return -1;
    }
    let destination = slice::from_raw_parts_mut(output, selected_count);
    if count <= max_points {
        for (index, value) in destination.iter_mut().enumerate() {
            *value = index;
        }
        return selected_count as i32;
    }
    let last_index = count - 1;
    if max_points
        .checked_mul(last_index)
        .map_or(true, |v| v as u64 > (1u64 << 53))
    {
        return -1;
    }
    let denominator = max_points.saturating_sub(1).max(1);
    let mut previous_index = usize::MAX;
    let mut written = 0usize;
    for i in 0..max_points {
        let source_index =
            ((i * last_index) as f64 / denominator as f64).round_ties_even() as usize;
        if source_index == previous_index {
            continue;
        }
        destination[written] = source_index;
        written += 1;
        previous_index = source_index;
    }
    written as i32
}
