//! Offline replay only. Never opens vehicle interfaces or live control sockets.
use std::{
    env, fs,
    hint::black_box,
    io::{self, Write},
    time::Instant,
};
mod battery;
mod canref;
mod hud;
mod notice;
mod radar;
mod tracking;
mod weights;

pub fn frames(mut bytes: &[u8]) -> impl Iterator<Item = (u64, u32, u8, &[u8])> {
    std::iter::from_fn(move || {
        if bytes.len() < 14 {
            return None;
        }
        let n = bytes[13] as usize;
        if bytes.len() < 14 + n {
            return None;
        }
        let (frame, rest) = bytes.split_at(14 + n);
        bytes = rest;
        Some((
            u64::from_le_bytes(frame[..8].try_into().unwrap()),
            u32::from_le_bytes(frame[8..12].try_into().unwrap()),
            frame[12],
            &frame[14..],
        ))
    })
}
fn validate(mut b: &[u8]) -> Result<(), String> {
    while !b.is_empty() {
        if b.len() < 14 || b[13] > 64 || 14 + b[13] as usize > b.len() {
            return Err("truncated or invalid frame".into());
        }
        b = &b[14 + b[13] as usize..];
    }
    Ok(())
}
#[cfg(windows)]
fn cpu() -> u64 {
    #[link(name = "kernel32")]
    extern "system" {
        fn GetCurrentProcess() -> *mut std::ffi::c_void;
        fn GetProcessTimes(
            h: *mut std::ffi::c_void,
            c: *mut u64,
            e: *mut u64,
            k: *mut u64,
            u: *mut u64,
        ) -> i32;
    }
    let (mut c, mut e, mut k, mut u) = (0, 0, 0, 0);
    // Windows FILETIME has two DWORDs. Each address has eight writable bytes.
    assert_ne!(
        unsafe { GetProcessTimes(GetCurrentProcess(), &mut c, &mut e, &mut k, &mut u) },
        0
    );
    (k + u) * 100
}
#[cfg(target_os = "linux")]
fn cpu() -> u64 {
    extern "C" {
        fn clock_gettime(clk: i32, ts: *mut [i64; 2]) -> i32;
    }
    let mut ts = [0i64; 2];
    // 64-bit Linux CLOCK_PROCESS_CPUTIME_ID.
    assert_eq!(unsafe { clock_gettime(2, &mut ts) }, 0);
    (ts[0] * 1_000_000_000 + ts[1]) as u64
}
type Kernel = fn(&[u8], &mut Vec<u8>);
fn main() -> Result<(), String> {
    let mut args = env::args().skip(1);
    let mode = args.next().ok_or("mode required")?;
    let action = args.next().ok_or("run or bench required")?;
    let kernel: Kernel = match mode.as_str() {
        "canref" => canref::run,
        "battery" => battery::run,
        "radar" => radar::run,
        "hud" => hud::run,
        "tracking" => tracking::run,
        "notice" => notice::run,
        _ => return Err("invalid kernel".into()),
    };
    let mut inputs = Vec::new();
    for name in args {
        let data = fs::read(name).map_err(|e| e.to_string())?;
        match mode.as_str() {
            "notice" => {
                if !data.len().is_multiple_of(notice::SIZE) {
                    return Err("bad notice sample".into());
                }
            }
            "tracking" => {
                if !tracking::valid(&data) {
                    return Err("bad scan".into());
                }
            }
            "hud" => {
                if data.len() < 4
                    || data.len()
                        != 4 + 62 * u32::from_le_bytes(data[..4].try_into().unwrap()) as usize
                {
                    return Err("bad HUD length".into());
                }
            }
            _ => validate(&data)?,
        }
        inputs.push(data)
    }
    if inputs.is_empty() {
        return Err("segment required".into());
    }
    let pass = || {
        for data in &inputs {
            let mut out = Vec::new();
            kernel(black_box(data), &mut out);
            black_box(out);
        }
    };
    match action.as_str() {
        "run" => {
            let mut stdout = io::stdout().lock();
            for data in &inputs {
                let mut out = Vec::new();
                kernel(data, &mut out);
                stdout.write_all(&out).map_err(|e| e.to_string())?;
            }
        }
        "bench" => {
            pass();
            let t = Instant::now();
            let c = cpu();
            let mut n = 0u64;
            loop {
                pass();
                n += 1;
                if t.elapsed().as_millis() >= 550 {
                    break;
                }
            }
            println!("{} {} {}", cpu() - c, t.elapsed().as_nanos(), n)
        }
        _ => return Err("unknown action".into()),
    }
    Ok(())
}
#[test]
fn malformed_inputs() {
    assert!(validate(&[0; 13]).is_err());
    let mut h = [0; 14];
    h[13] = 1;
    assert!(validate(&h).is_err());
    h[13] = 65;
    assert!(validate(&h).is_err());
}
