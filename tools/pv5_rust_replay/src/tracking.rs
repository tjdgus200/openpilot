//! Snapshot parity for PV5 front tracks at 20 Hz. Excludes reusable SCC and corner slots.
use crate::weights::W;
const DT: f64 = 0.05_f32 as f64;
fn smooth(x: f64, v: f64, rc: f64) -> f64 {
    let a = DT / (rc + DT);
    (1. - a) * x + a * v
}
#[derive(Default, Clone, Copy)]
struct Track {
    n: u32,
    y: f64,
    vy: f64,
    v: f64,
    mean: f64,
    var: f64,
    prev: f64,
    avg: f64,
    a: f64,
    j: f64,
    noisy: bool,
    hist: [f64; 11],
    len: usize,
}
impl Track {
    fn motion(&mut self, v: f64, stop: bool) {
        let sv = 0.10 / (0.10 + DT);
        let sa = 0.15 / (0.15 + DT);
        let fv = 0.05 / (0.05 + DT);
        let fa = 0.075 / (0.075 + DT);
        let slow = 1. - sv * sa;
        let beta = (1. - sv) * (1. - sa);
        let ra = DT / (0.15 + DT);
        let pred = self.v + self.a * DT;
        let err = v - pred;
        let sample = if stop { 0. } else { err.clamp(-0.5, 0.5) };
        let evidence = (self.mean * sample).max(0.);
        self.var += DT / (0.5 + DT) * (0.5 * (sample - self.prev).powi(2) - self.var);
        self.prev = sample;
        self.mean += ra * (sample - self.mean);
        let w = (evidence / ((0.1 + 0.8 * DT).powi(2) + 8. * self.var + evidence)).powi(2);
        let alpha = slow + (1. - fv * fa - slow) * w;
        let b = beta + ((1. - fv) * (1. - fa) - beta) * w;
        let predicted = self.a + b / DT * err;
        let gain = ra + (DT / (0.075 + DT) - ra) * w;
        let delta = if stop { -ra * self.a } else { b / DT * err }
            .clamp((-10. - self.a) * gain, (5. - self.a) * gain);
        self.noisy = delta.abs() > 3. * ra;
        self.a = (self.a + delta.clamp(-3. * ra, 3. * ra)).clamp(-10., 5.);
        self.v = pred + alpha * err + (0.1 - 0.05 * w) * (self.a - predicted);
    }
    fn update(&mut self, measured: bool, y: f64, vy: f64, v: f64) {
        if !measured || self.n == 0 {
            if measured || self.n > 0 || self.len == 0 {
                *self = Self {
                    n: measured as u32,
                    y,
                    vy,
                    v,
                    avg: v,
                    len: 1,
                    ..Self::default()
                };
                self.hist[0] = v;
            }
            return;
        }
        self.y = smooth(self.y, y, 0.1);
        self.vy = smooth(self.vy, vy, 0.1);
        self.avg = smooth(self.avg, v, 0.1);
        let stop = self.avg.abs() < 0.3 && (v - self.avg).abs() < 0.05_f32 as f64;
        self.motion(v, stop);
        let last = self.hist[self.len - 1];
        if self.len == 11 {
            self.hist.copy_within(1.., 0);
            self.len -= 1;
        }
        self.hist[self.len] = last + ((v - last) / DT).clamp(-10., 5.) * DT;
        self.len += 1;
        let target = if self.len < 7 || stop || self.n <= 2 {
            0.
        } else {
            let sum = W[self.len - 7]
                .iter()
                .zip(self.hist)
                .map(|(w, x)| w * x)
                .sum::<f64>();
            let m = (sum / (DT * DT)).clamp(-6., 6.);
            (m.abs() - 0.2).max(0.).copysign(m)
        };
        self.j = smooth(self.j, target, if target == 0. { 0.1 } else { 0.25 }).clamp(-5., 5.);
        self.n += 1;
    }
}
pub fn valid(mut b: &[u8]) -> bool {
    while !b.is_empty() {
        if b.len() < 12 {
            return false;
        }
        let n = u32::from_le_bytes(b[8..12].try_into().unwrap()) as usize;
        if n > 32 || b.len() < 12 + n * 45 {
            return false;
        }
        let mut seen = 0u64;
        for p in b[12..12 + n * 45].as_chunks::<45>().0 {
            let id = u32::from_le_bytes(p[..4].try_into().unwrap());
            if !(32..64).contains(&id)
                || seen & (1 << id) != 0
                || p[4] > 1
                || p[5..]
                    .as_chunks::<8>()
                    .0
                    .iter()
                    .any(|x| !f64::from_le_bytes(*x).is_finite())
            {
                return false;
            }
            seen |= 1 << id;
        }
        b = &b[12 + n * 45..];
    }
    true
}
pub fn run(mut b: &[u8], out: &mut Vec<u8>) {
    let mut tracks = [Track::default(); 32];
    let mut prev = 0u64;
    while !b.is_empty() {
        let n = u32::from_le_bytes(b[8..12].try_into().unwrap()) as usize;
        let mut seen = 0u64;
        for p in b[12..12 + n * 45].as_chunks::<45>().0 {
            let id = p[0] as usize;
            let t = &mut tracks[id - 32];
            if prev & (1 << id) == 0 {
                *t = Track::default()
            }
            seen |= 1 << id;
            let f = |i: usize| f64::from_le_bytes(p[i..i + 8].try_into().unwrap());
            t.update(p[4] != 0, f(13), f(29), f(37));
            out.extend_from_slice(&b[..8]);
            out.extend_from_slice(&p[..4]);
            out.extend_from_slice(&t.n.to_le_bytes());
            out.push(t.noisy as u8);
            let (a, j) = if t.n >= 6 { (t.a, t.j) } else { (0., 0.) };
            for v in [a, j, t.y, t.vy] {
                out.extend_from_slice(&(v as f32).to_le_bytes());
            }
        }
        prev = seen;
        b = &b[12 + n * 45..]
    }
}
