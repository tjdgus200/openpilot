//! PV5 display-only departure and lane startup advisories on normalized samples.
use std::collections::VecDeque;
pub const SIZE: usize = 136;
struct Frame {
    t: u64,
    rt: u64,
    ft: u64,
    dt: u64,
    lt: u64,
    mt: u64,
    tid: i32,
    flags: u32,
    ego: f64,
    d: f64,
    v: f64,
    angle: f64,
    l: f64,
    r: f64,
    pl: f64,
    pr: f64,
    ml: f64,
    mr: f64,
}
impl Frame {
    fn parse(b: &[u8]) -> Self {
        let u = |i: usize| u64::from_le_bytes(b[i..i + 8].try_into().unwrap());
        let f = |i: usize| f64::from_bits(u(i));
        Self {
            t: u(0),
            rt: u(8),
            ft: u(16),
            dt: u(24),
            lt: u(32),
            mt: u(40),
            tid: i32::from_le_bytes(b[48..52].try_into().unwrap()),
            flags: u32::from_le_bytes(b[52..56].try_into().unwrap()),
            ego: f(56),
            d: f(64),
            v: f(72),
            angle: f(80),
            l: f(88),
            r: f(96),
            pl: f(104),
            pr: f(112),
            ml: f(120),
            mr: f(128),
        }
    }
    fn bit(&self, i: u32) -> bool {
        self.flags & (1 << i) != 0
    }
    fn fresh(&self, ts: u64, ms: u64) -> bool {
        ts > 0 && self.t >= ts && self.t - ts <= ms * 1_000_000
    }
}
#[derive(Default)]
struct Lead {
    disarmed: bool,
    low: bool,
    high: bool,
    moving: Option<u64>,
    candidate: Option<(i32, u64, f64, u64)>,
}
impl Lead {
    fn clear(&mut self) {
        self.low = false;
        self.high = false;
        self.candidate = None;
    }
    fn update(&mut self, f: &Frame) -> bool {
        if f.t == 0 || !f.bit(0) {
            self.moving = None;
            self.clear();
            if f.t != 0 && f.bit(8) {
                self.disarmed = true
            }
            return false;
        }
        if !f.bit(1) {
            *self = Self::default();
            return false;
        }
        if !f.bit(2) || !f.ego.is_finite() || f.ego.abs() > 0.15 {
            self.clear();
            if f.t.saturating_sub(*self.moving.get_or_insert(f.t)) >= 2_000_000_000 {
                *self = Self::default()
            }
            return false;
        }
        self.moving = None;
        if f.bit(8) {
            self.disarmed = true;
            self.candidate = None;
            return false;
        }
        if !f.fresh(f.dt, 300) {
            self.clear();
            return false;
        }
        if !f.bit(3) {
            self.clear();
            self.low = true;
            return false;
        }
        if !self.high {
            if !self.low {
                self.candidate = None;
                return false;
            }
            self.low = false;
            self.high = true
        }
        if !f.fresh(f.rt, 300) || (f.ft != 0 && !f.fresh(f.ft, 300)) {
            self.clear();
            return false;
        }
        if !f.bit(4) || f.tid < 0 || !f.d.is_finite() || f.d <= 0. || !f.v.is_finite() {
            self.candidate = None;
            return false;
        }
        if let Some((id, start, d, last)) = self.candidate {
            if f.rt == last {
                return false;
            }
            if id == f.tid && f.rt > last && f.rt - last <= 200_000_000 {
                self.candidate = Some((id, start, d, f.rt));
                if !self.disarmed && f.rt - start >= 250_000_000 && f.d - d >= 1.5 && f.v >= 0.3 {
                    self.disarmed = true;
                    return true;
                }
                return false;
            }
        }
        self.candidate = Some((f.tid, f.rt, f.d, f.rt));
        false
    }
}
#[derive(Default)]
struct Lane {
    start: Option<u64>,
    done: bool,
    frame: u64,
    pair: u64,
    history: VecDeque<(u64, f64, f64)>,
    samples: VecDeque<(u64, [f64; 3])>,
}
impl Lane {
    fn update(&mut self, f: &Frame) -> bool {
        if self.done {
            return false;
        }
        if self
            .start
            .is_some_and(|s| f.t < s || f.t - s > 300_000_000_000)
        {
            self.done = true;
            return false;
        }
        if !f.bit(0) || !f.bit(1) {
            self.samples.clear();
            self.history.clear();
            return false;
        }
        if self.start.is_none() {
            if !(1.0..100.).contains(&f.ego) {
                return false;
            }
            self.start = Some(f.t)
        }
        if !(30. / 3.6..100.).contains(&f.ego)
            || f.bit(5)
            || !(-8.0..=8.).contains(&f.angle)
            || !f.bit(6)
            || !f.fresh(f.lt, 200)
            || f.l >= -0.6
            || f.r <= 0.6
            || !(2.5..=4.6).contains(&(f.r - f.l))
            || self.history.back().is_some_and(|p| p.0 > f.lt)
        {
            self.history.clear();
            return false;
        }
        if self.history.back().is_none_or(|p| p.0 < f.lt) {
            if self.history.len() == 12 {
                self.history.pop_front();
            }
            self.history.push_back((f.lt, f.l, f.r));
        }
        if f.mt <= self.frame || !f.fresh(f.mt, 200) {
            return false;
        }
        self.frame = f.mt;
        if !f.bit(7) || !(0.8..=1.).contains(&f.pl) || !(0.8..=1.).contains(&f.pr) {
            return false;
        }
        let (ml, mr) = (f.ml + 0.10, f.mr + 0.10);
        if ml >= 0. || mr <= 0. || !(1.8..=5.5).contains(&(mr - ml)) {
            return false;
        }
        let Some(&(ts, l, r)) = self.history.iter().rev().find(|p| p.0 <= f.mt) else {
            return false;
        };
        if ts <= self.pair || f.mt - ts > 65_000_000 {
            return false;
        }
        self.pair = ts;
        let q = &mut self.samples;
        if q.back().is_some_and(|p| p.0 >= f.mt) {
            q.clear()
        }
        while q.front().is_some_and(|p| f.mt - p.0 > 15_000_000_000) || q.len() >= 128 {
            q.pop_front();
        }
        q.push_back((f.mt, [ml - l, mr - r, (mr - r) - (ml - l)]));
        if q.len() < 60 || f.mt - q[0].0 < 5_000_000_000 {
            return false;
        }
        self.done = true;
        [0.2, 0.2, 0.3].into_iter().enumerate().any(|(i, limit)| {
            let mut x: Vec<_> = q.iter().map(|p| p.1[i]).collect();
            x.sort_unstable_by(f64::total_cmp);
            let mid = x.len() / 2;
            let median = if x.len() % 2 == 1 {
                x[mid]
            } else {
                (x[mid - 1] + x[mid]) / 2.
            };
            median.abs() > limit
        })
    }
}
pub fn run(input: &[u8], out: &mut Vec<u8>) {
    let mut lead = Lead::default();
    let mut lane = Lane::default();
    for b in input.as_chunks::<SIZE>().0 {
        let f = Frame::parse(b);
        out.extend_from_slice(&[
            lead.update(&f) as u8,
            lane.update(&f) as u8,
            lane.done as u8,
        ]);
    }
}
