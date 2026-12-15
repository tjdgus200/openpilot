//! PV5 front-radar liveTracks projection used by the surrounding-vehicle HUD.
//! Input is count:u32, then bench/hud.py's packed liveTracks points (each
//! record starts with contemporaneous ego_speed_kph:f64); output records are
//! track_id:i32, longitudinal:f64, lateral:f64, relative_speed:f64,
//! absolute_speed_kph:f64, lateral_speed:f64, accel:f64 (NaN means absent),
//! front_track_id:i32 (-1 means absent). All values are little endian.

pub fn run(input: &[u8], out: &mut Vec<u8>) {
    out.clear();
    if input.len() < 4 {
        put_u32(out, 0);
        return;
    }
    let count = u32::from_le_bytes(input[0..4].try_into().unwrap()) as usize;
    let stride = 8 * 7 + 4 + 1 + 1;
    put_u32(out, 0);
    let mut emitted = 0u32;
    for i in 0..count {
        let s = 4 + i * stride;
        if s + stride > input.len() {
            break;
        }
        let ego = f64_at(input, s);
        let d = f64_at(input, s + 8);
        let y = f64_at(input, s + 16);
        let v = f64_at(input, s + 24);
        let vl = f64_at(input, s + 32);
        let yv = f64_at(input, s + 40);
        let a = f64_at(input, s + 48);
        let id = i32::from_le_bytes(input[s + 56..s + 60].try_into().unwrap());
        let source = input[s + 60];
        let measured = input[s + 61] != 0;
        if source != 0 || !d.is_finite() || d < 0.0 || d > 180.0 {
            continue;
        }
        let lateral = -if y.is_finite() { y } else { 0.0 };
        if (d.abs() <= 0.001 && lateral.abs() <= 0.001) || !(-12.0..=12.0).contains(&lateral) {
            continue;
        }
        let rel = if v.is_finite() { v } else { f64::NAN };
        let abs = if vl.is_finite() {
            vl * 3.6
        } else if v.is_finite() && ego.is_finite() {
            ego + v * 3.6
        } else {
            f64::NAN
        };
        let lat = if yv.is_finite() { -yv } else { f64::NAN };
        let accel = if a.is_finite() { a } else { f64::NAN };
        put_i32(out, id);
        put_f64(out, d);
        put_f64(out, lateral);
        put_f64(out, rel);
        put_f64(out, abs);
        put_f64(out, lat);
        put_f64(out, accel);
        put_i32(out, if measured && id >= 0 { id } else { -1 });
        emitted += 1;
    }
    out[0..4].copy_from_slice(&emitted.to_le_bytes());
}
fn f64_at(b: &[u8], i: usize) -> f64 {
    f64::from_le_bytes(b[i..i + 8].try_into().unwrap())
}
fn put_u32(o: &mut Vec<u8>, v: u32) {
    o.extend_from_slice(&v.to_le_bytes())
}
fn put_i32(o: &mut Vec<u8>, v: i32) {
    o.extend_from_slice(&v.to_le_bytes())
}
fn put_f64(o: &mut Vec<u8>, v: f64) {
    o.extend_from_slice(&v.to_le_bytes())
}
