//! PC-only, passive PV5 battery broadcast decoder.
//! Output is a sequence of 340-byte snapshots, one for each accepted battery
//! frame: ts:u64, addr:u32, valid:u32, 12*i32 scalars (cell delta mV,
//! temperature maximum/minimum centi-C, SOC tenths, power mW, regen centi-kW,
//! signed coolant centi-C, drive-coolant deci-C, compressor RPM, heater deci-kW, coolant B C), 108*u16 cell mV, and
//! 15*i32 module centi-C. Missing scalar values use i32::MIN; missing array
//! entries use u16::MAX or i32::MIN. All fields are little-endian.
pub fn run(input: &[u8], out: &mut Vec<u8>) {
    let (mut rpm, mut heat, mut cool_b) = (-1, -1, -1);
    let mut interrupted = false;
    let mut pages: Vec<(u8, Vec<u16>)> = Vec::new();
    let mut first = 0u64;
    let mut last_stamp = 0u64;
    let mut cells = [u16::MAX; 108];
    let mut temps = [i32::MIN; 15];
    let mut temp_first: Option<(u64, Vec<i32>)> = None;
    let mut voltage: Option<(u64, i32)> = None;
    let mut current: Option<(u64, i32)> = None;
    let mut cell_delta = -1;
    let mut tmin = -1;
    let mut tmax = -1;
    let mut soc235 = -1;
    let mut soc2fa = -1;
    let mut power = -1;
    let mut regen = -1;
    let mut coolant = -1;
    let mut drive_coolant = -1;
    for (ts, addr, bus, d) in crate::frames(input) {
        if bus != 0 || !matches!(addr, 0x215 | 0x2fa | 0x235 | 0x15d | 0x145 | 0x25a) {
            continue;
        }
        if ts >= last_stamp {
            last_stamp = ts;
            match addr {
                0x215 if d.len() == 32 => {
                    if d[3] == 1 {
                        let starts = [1, 27, 53, 79, 105, 14, 40, 66, 92];
                        let s = d[4];
                        if s == 1 {
                            first = ts;
                            pages.clear()
                        }
                        let ix = pages.len();
                        if first == 0
                            || ix >= starts.len()
                            || starts[ix] != s
                            || ts < first
                            || ts - first > 1_250_000_000
                        {
                            pages.clear();
                            first = 0;
                        } else {
                            let count = 13usize.min(109usize.saturating_sub(s as usize));
                            let mut p = Vec::new();
                            for i in 0..count {
                                let v = u16::from_le_bytes([d[5 + 2 * i], d[6 + 2 * i]]);
                                if !(2500..=4500).contains(&v) {
                                    p.clear();
                                    break;
                                }
                                p.push(v)
                            }
                            if p.is_empty() {
                                pages.clear();
                                first = 0
                            } else {
                                pages.push((s, p));
                                if pages.len() == 9 {
                                    let mut sorted = pages.clone();
                                    sorted.sort_by_key(|x| x.0);
                                    let all: Vec<u16> =
                                        sorted.iter().flat_map(|x| x.1.iter().copied()).collect();
                                    if all.len() == 108 {
                                        cell_delta = *all.iter().max().unwrap() as i32
                                            - *all.iter().min().unwrap() as i32;
                                        cells.copy_from_slice(&all);
                                    }
                                    pages.clear();
                                    first = 0;
                                }
                            }
                        }
                    } else if d[3] == 2 {
                        let s = d[4];
                        if s == 1 {
                            let v = (0..13)
                                .map(|i| u16::from_le_bytes([d[5 + 2 * i], d[6 + 2 * i]]) as i32)
                                .collect::<Vec<_>>();
                            if temp_first.is_some() {
                                interrupted = true;
                            }
                            if v.iter().any(|x| *x > 9000) {
                                interrupted = true;
                                temp_first = None
                            } else {
                                temp_first = Some((ts, v));
                            }
                        } else if s == 14 {
                            interrupted = true;
                            if let Some((t, v)) = temp_first.take() {
                                if ts > t && ts - t <= 850_000_000 {
                                    let tail = (0..2)
                                        .map(|i| {
                                            u16::from_le_bytes([d[5 + 2 * i], d[6 + 2 * i]]) as i32
                                        })
                                        .collect::<Vec<_>>();
                                    let all: Vec<i32> = v.into_iter().chain(tail).collect();
                                    if all.iter().all(|x| *x <= 9000) {
                                        tmin = *all.iter().min().unwrap();
                                        tmax = *all.iter().max().unwrap();
                                        temps.copy_from_slice(&all);
                                        interrupted = false;
                                    }
                                }
                            }
                        } else {
                            temp_first = None;
                            interrupted = true;
                        }
                    }
                }
                0x215 => {
                    if d.get(3) == Some(&2) {
                        temp_first = None;
                        interrupted = true;
                    }
                }
                0x145 => {
                    rpm = if d.len() == 32 {
                        let r = u16::from_le_bytes([d[13], d[14]]);
                        if r == 65535 {
                            -1
                        } else {
                            r as i32
                        }
                    } else {
                        -1
                    }
                }
                0x25a => {
                    heat = if d.len() == 32 && d[18] < 255 {
                        d[18] as i32
                    } else {
                        -1
                    };
                    cool_b = if d.len() == 32 && d[14] < 128 {
                        d[14] as i32
                    } else {
                        -1
                    }
                }
                0x2fa if d.len() == 32 => {
                    coolant = -1;
                    power = -1;
                    soc2fa = -1;
                    let c = i16::from_le_bytes([d[8], d[9]]) as i32;
                    if c.abs() <= 10000 {
                        current = Some((ts, c))
                    } else {
                        current = None
                    }
                    if d[15] != 255 {
                        let x = d[15] as i32 * 5;
                        if x <= 1000 {
                            soc2fa = x
                        }
                    }
                    if d[5] != 255 {
                        let x = d[5] as i8 as i32 * 100;
                        if (-5000..=13000).contains(&x) {
                            coolant = x
                        }
                    }
                }
                0x235 if d.len() == 32 => {
                    let r = u16::from_le_bytes([d[4], d[5]]) as i32;
                    if r <= 65534 {
                        regen = r
                    } else {
                        regen = -1
                    }
                    let v = u16::from_le_bytes([d[13], d[14]]) as i32;
                    if (2800..=5000).contains(&v) {
                        voltage = Some((ts, v))
                    } else {
                        voltage = None;
                        power = -1
                    }
                    let fine = (d[9] >> 4) as i32;
                    let soc = d[10] as i32 * 5 + fine;
                    if fine <= 4 && soc <= 1000 {
                        soc235 = soc
                    } else {
                        soc235 = -1
                    }
                }
                0x15d if d.len() == 32 => {
                    let raw = u16::from_le_bytes([d[3], d[4]]) as i32;
                    let got = u16::from_le_bytes([d[0], d[1]]);
                    let mut crc = 0u16;
                    for b in d[2..].iter().chain([0x5d, 0x01].iter()) {
                        crc ^= (*b as u16) << 8;
                        for _ in 0..8 {
                            crc = if crc & 0x8000 != 0 {
                                (crc << 1) ^ 0x1021
                            } else {
                                crc << 1
                            };
                        }
                    }
                    if raw > 0 && raw < 0x1ff && got == (crc ^ 0x9f5b) {
                        drive_coolant = raw
                    } else {
                        drive_coolant = -1
                    }
                }
                0x15d => drive_coolant = -1,
                0x235 => {
                    voltage = None;
                    power = -1;
                    regen = -1;
                }
                0x2fa => {
                    current = None;
                    power = -1;
                    coolant = -1;
                }
                _ => continue,
            }
            if let (Some((tv, v)), Some((tc, c))) = (voltage, current) {
                if tv.abs_diff(tc) <= 100_000_000 {
                    power = v * c * 10;
                    current = None
                }
            }
        }
        if tmin != -1
            && temp_first
                .as_ref()
                .is_some_and(|(t, _)| ts.saturating_sub(*t) > 850_000_000)
        {
            temp_first = None;
            interrupted = true;
        }
        let vals = [
            cell_delta,
            if interrupted { -1 } else { tmax },
            if interrupted { -1 } else { tmin },
            soc235,
            soc2fa,
            power,
            regen,
            coolant,
            drive_coolant,
            rpm,
            heat,
            cool_b,
        ];
        let mut mask = 0u32;
        for (i, x) in vals.iter().enumerate() {
            if *x != -1 {
                mask |= 1 << i
            }
        }
        out.extend_from_slice(&ts.to_le_bytes());
        out.extend_from_slice(&addr.to_le_bytes());
        out.extend_from_slice(&mask.to_le_bytes());
        for x in vals {
            let x = if x == -1 { i32::MIN } else { x };
            out.extend_from_slice(&x.to_le_bytes());
        }
        for x in cells {
            out.extend_from_slice(&x.to_le_bytes());
        }
        for x in temps {
            out.extend_from_slice(&x.to_le_bytes());
        }
    }
}
