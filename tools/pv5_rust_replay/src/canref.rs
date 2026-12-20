//! Receive-only PV5 camera, navigation and convenience observations.
const MS: u64 = 1_000_000;
fn fresh(now: u64, t: u64, ms: u64) -> bool {
    t > 0 && now >= t && now - t <= ms * MS
}
fn crc(addr: u32, d: &[u8]) -> bool {
    let xor = match d.len() {
        16 => 0x041d,
        24 => 0x819d,
        32 => 0x9f5b,
        _ => return false,
    };
    let mut x = 0u16;
    for &byte in d[2..].iter().chain(&(addr as u16).to_le_bytes()) {
        x ^= (byte as u16) << 8;
        for _ in 0..8 {
            x = (x << 1) ^ if x & 0x8000 != 0 { 0x1021 } else { 0 };
        }
    }
    x ^ xor == u16::from_le_bytes([d[0], d[1]])
}
#[derive(Default, Clone, Copy)]
struct Counter {
    t: u64,
    c: u8,
}
impl Counter {
    fn next(&mut self, t: u64, c: u8, step: u8, gap: u64) -> bool {
        let ok = t > self.t && fresh(t, self.t, gap) && c == self.c.wrapping_add(step);
        *self = Self { t, c };
        ok
    }
}
#[derive(Default, Copy, Clone)]
struct Turn {
    stamp: u64,
    kind: u8,
    icon: u8,
    meters: u32,
}
fn turn(t: u64, d: &[u8], link: u8) -> Option<Turn> {
    if d.len() != 24 || d[3..8].iter().chain(&d[22..]).any(|&x| x != 0) || !crc(0x2a3, d) {
        return None;
    }
    let dir = d[11];
    let branch = |normal, highway| match link {
        1..=3 => highway,
        4..=6 => normal,
        _ => 0,
    };
    let kind = match d[8] {
        0x47 => branch(1, 3),
        0x51 => branch(2, 4),
        0x48 => branch(7, 9),
        0x0d => match dir {
            0x20..=0x2f => branch(1, 3),
            0x0c => branch(2, 4),
            0 => 3,
            3 => 4,
            _ => 9,
        },
        0x46 => 1,
        0x43 | 0x63 => 2,
        0x41 => 3,
        0x42 | 0x93 | 0x95 | 0xa1 | 0xa4 | 0x11 => 4,
        0xb2 | 0x30 => 6,
        0x70 | 0x72 => 8,
        0x2c | 0x2e | 0x4c | 0x54 | 0x58 | 0x5b | 0x73 | 0x77 | 0xb7 => 9,
        _ => 0,
    };
    if kind == 0 || d[9..11] == [255, 255] {
        return Some(Turn::default());
    }
    let raw = u16::from_le_bytes([d[12], d[13]]) as u32;
    if raw == 65535 {
        return None;
    }
    let meters = match d[14] & 15 {
        0 => raw,
        1 if d[15] >> 4 < 10 => raw * 1000 + u32::from(d[15] >> 4) * 100,
        _ => return None,
    };
    Some(Turn {
        stamp: t,
        kind,
        icon: d[8],
        meters,
    })
}
#[derive(Default, Clone, Copy)]
struct Fix {
    time: u64,
    lat: f64,
    lon: f64,
    heading: u16,
    speed: f64,
    hint: u8,
}
#[derive(Default)]
struct Decoder {
    line_cnt: Counter,
    geo_cnt: Counter,
    lead_cnt: Counter,
    gps_cnt: Counter,
    line: (u64, u8),
    map: (u64, u8),
    geo: (u64, f64, f64),
    lead: (u64, bool),
    gps: Fix,
    tow: Option<(u32, u64)>,
    link: (u64, u8),
    display: Turn,
    navi: Turn,
}
impl Decoder {
    fn gps(&mut self, t: u64, d: &[u8]) {
        self.gps = Fix::default();
        if t == 0 || d.len() != 32 || !crc(0x206, d) {
            self.tow = None;
            self.gps_cnt = Counter::default();
            return;
        }
        let ok = self.gps_cnt.next(t, d[2], 2, 450);
        let tow = u32::from_le_bytes(d[3..7].try_into().unwrap());
        const WEEK: u32 = 604800000;
        if tow >= WEEK {
            self.tow = None;
            return;
        }
        if !ok || self.tow.is_none() {
            self.tow = Some((tow, t));
            return;
        }
        let (last, ts) = self.tow.unwrap();
        let diff = (tow + WEEK - last) % WEEK;
        if diff != 0 {
            self.tow = Some((tow, t));
            if diff > 4000 {
                return;
            }
        } else if !fresh(t, ts, 3000) {
            return;
        }
        let coord = |i: usize| {
            i32::from_le_bytes(d[i..i + 4].try_into().unwrap()) as f64 * (180. / 2147483648.)
        };
        let (lat, lon) = (coord(16), coord(20));
        let heading = u16::from_le_bytes([d[24], d[25]]) & 511;
        let speed = i16::from_le_bytes([d[26], d[27]]);
        if lat.abs() <= 85.05112878
            && lon.abs() < 180.
            && (lat != 0. || lon != 0.)
            && heading < 360
            && (0..=9000).contains(&speed)
        {
            self.gps = Fix {
                time: t,
                lat,
                lon,
                heading,
                speed: f64::from(speed) * 0.01,
                hint: d[9] >> 1,
            }
        }
    }
    fn frame(&mut self, t: u64, a: u32, b: u8, d: &[u8]) {
        match (a, b) {
            (0x206, 0) => self.gps(t, d),
            (0x11a, 2) => {
                self.lead = (0, false);
                if d.len() == 16 && crc(a, d) {
                    if self.lead_cnt.next(t, d[2], 1, 60) {
                        self.lead = (t, d[6] & 1 == 1)
                    }
                } else {
                    self.lead_cnt = Counter::default()
                }
            }
            (0x230, 1) => {
                self.line = (0, 0);
                if d.len() == 16 && crc(a, d) && d[4] & 7 != 7 {
                    if self.line_cnt.next(t, d[2], 1, 150) {
                        self.line = (t, d[4] & 7)
                    }
                } else {
                    self.line_cnt = Counter::default()
                }
            }
            (0x363, 0) if d.len() == 16 && crc(a, d) => {
                let n = (d[14] >> 2) & 15;
                self.map = if (1..8).contains(&n) && u16::from_le_bytes([d[8], d[9]]) & 8191 != 8191
                {
                    (t, n)
                } else {
                    (0, 0)
                }
            }
            (0x1b5, 2) => {
                self.geo = (0, 0., 0.);
                if let Some((l, r)) = geometry(d) {
                    if self.geo_cnt.next(t, d[2], 1, 100) {
                        self.geo = (t, l, r)
                    }
                } else {
                    self.geo_cnt = Counter::default()
                }
            }
            (0x364, 0) => {
                self.link = if d.len() == 16 && crc(a, d) {
                    (t, d[8] & 7)
                } else {
                    (0, 0)
                }
            }
            _ => {}
        }
    }
    fn emit(&mut self, t: u64, out: &mut Vec<u8>) {
        let (lt, l) = if fresh(t, self.line.0, 150) {
            self.line
        } else {
            (0, 0)
        };
        let (mt, m) = if fresh(t, self.map.0, 10000) {
            self.map
        } else {
            (0, 0)
        };
        let (gt, x, y) = if fresh(t, self.geo.0, 200) {
            self.geo
        } else {
            (0, 0., 0.)
        };
        let (dt, dep) = if fresh(t, self.lead.0, 60) {
            self.lead
        } else {
            (0, false)
        };
        let g = if fresh(t, self.gps.time, 450) {
            self.gps
        } else {
            Fix::default()
        };
        let turn = if fresh(t, self.display.stamp, 3000) {
            self.display
        } else {
            Turn::default()
        };
        let n = if fresh(t, self.navi.stamp, 2000) {
            self.navi
        } else {
            Turn::default()
        };
        macro_rules! write_fields { ($($f:expr),+) => {$(out.extend_from_slice(&$f.to_le_bytes());)+} }
        write_fields!(
            t,
            lt,
            l,
            mt,
            m,
            turn.stamp,
            turn.kind,
            gt,
            x,
            y,
            dt,
            (dep as u8),
            g.time,
            ((g.time != 0 && g.hint < 60) as u8),
            g.lat,
            g.lon,
            g.speed,
            g.heading,
            g.hint,
            n.stamp,
            n.kind,
            n.meters,
            turn.stamp,
            turn.icon,
            turn.meters
        );
    }
}
fn geometry(d: &[u8]) -> Option<(f64, f64)> {
    if d.len() != 32 || !crc(0x1b5, d) {
        return None;
    }
    let mut pos = [0i32; 2];
    for (idx, (base, curve)) in [(3, 8), (12, 16)].into_iter().enumerate() {
        let raw = u32::from_le_bytes(d[base..base + 4].try_into().unwrap());
        let v = ((raw as i32) << 13) >> 18;
        let c = i16::from_le_bytes([d[curve], d[curve + 1]]);
        if raw & 7 != 3 || v.abs() >= 511 || c.unsigned_abs() >= 32767 {
            return None;
        }
        pos[idx] = v;
    }
    (pos[0] < pos[1]).then_some((pos[0] as f64 * 0.0039625, pos[1] as f64 * 0.0039625))
}
pub fn run(input: &[u8], out: &mut Vec<u8>) {
    let mut dec = Decoder::default();
    let mut last = 0;
    let mut f = crate::frames(input).peekable();
    while let Some(&(t, _, _, _)) = f.peek() {
        let invalid = t == 0 || t < last;
        last = if invalid { 0 } else { t };
        let mut turns = Vec::new();
        while f.peek().is_some_and(|p| p.0 == t) {
            let (_, a, b, d) = f.next().unwrap();
            if (a, b) == (0x2a3, 0) {
                turns.push(d)
            } else {
                dec.frame(t, a, b, d)
            }
        }
        if invalid {
            dec = Decoder::default()
        } else {
            for d in turns {
                let link = if fresh(t, dec.link.0, 1000) {
                    dec.link.1
                } else {
                    0
                };
                dec.navi = if let Some(v) = turn(t, d, link) {
                    dec.display = v;
                    v
                } else {
                    Turn::default()
                };
            }
        }
        dec.emit(t, out);
    }
}
