//! Small, allocation-free geometry kernels for the opt-in PV5 UI fast path.
//! All entry points validate pointers and lengths and return 0 on bad input.

use std::slice;

/// Two-stage path interpolation used by comma's Carrot path ribbon.
/// `line` is n contiguous xyz f32 triples, `distances` is m contiguous f64 values,
/// and `out` is m contiguous xyz f64 triples. Distances stay double precision,
/// as in numpy.interp. Input distances must be nondecreasing.
#[no_mangle]
pub unsafe extern "C" fn pv5_geometry_sample_path(
    n: usize,
    line: *const f32,
    m: usize,
    distances: *const f64,
    out: *mut f64,
) -> i32 {
    if n == 0
        || m == 0
        || n > 4096
        || m > 16384
        || line.is_null()
        || distances.is_null()
        || out.is_null()
    {
        return 0;
    }
    if (line as usize) % std::mem::align_of::<f32>() != 0
        || (distances as usize) % std::mem::align_of::<f64>() != 0
        || (out as usize) % std::mem::align_of::<f64>() != 0
        || n > isize::MAX as usize / 12
        || m > isize::MAX as usize / 24
    {
        return 0;
    }
    let input = slice::from_raw_parts(line, n * 3);
    let dists = slice::from_raw_parts(distances, m);
    let output = slice::from_raw_parts_mut(out, m * 3);
    if input.iter().any(|v| !v.is_finite()) || dists.iter().any(|v| !v.is_finite()) {
        return 0;
    }
    if dists.windows(2).any(|pair| pair[0] > pair[1]) {
        return 0;
    }
    let mut cursor = 0usize;
    let mut running_max = input[0];
    for (j, &distance) in dists.iter().enumerate() {
        let index = if distance < input[0] as f64 {
            0.0
        } else {
            while cursor + 1 < n {
                let next_max = running_max.max(input[(cursor + 1) * 3]);
                if (next_max as f64) <= distance {
                    cursor += 1;
                    running_max = next_max;
                } else {
                    break;
                }
            }
            if cursor + 1 == n {
                (n - 1) as f64
            } else {
                let next_max = running_max.max(input[(cursor + 1) * 3]);
                let slope = 1.0 / (next_max as f64 - running_max as f64);
                cursor as f64 + (distance - running_max as f64) * slope
            }
        };
        let lower = (index.floor() as usize).min(n - 1);
        let upper = (lower + 1).min(n - 1);
        let fraction = index - lower as f64;
        let y0 = input[lower * 3 + 1] as f64;
        let y1 = input[upper * 3 + 1] as f64;
        let z0 = input[lower * 3 + 2] as f64;
        let z1 = input[upper * 3 + 2] as f64;
        output[j * 3] = distance;
        output[j * 3 + 1] = y0 + fraction * (y1 - y0);
        output[j * 3 + 2] = z0 + fraction * (z1 - z0);
    }
    1
}
