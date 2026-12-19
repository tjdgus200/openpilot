//! Distance based *upper bound*. Never an independent accelerator or a stop request.
//! SI units. Lead speed is assumed constant only over this planning step.
pub const MAX_DECEL: f64 = 0.5;
const TAU: f64 = 3.0;

#[derive(Clone, Copy, Debug)]
pub struct Gap {
    pub follow_s: f64,
    pub stop_m: f64,
}

impl Gap {
    pub fn target(self, ego: f64, closing: f64) -> Option<f64> {
        let lead = ego - closing;
        if !(0.3..=10.0).contains(&self.follow_s)
            || !(4.0..=10.0).contains(&self.stop_m)
            || !(10.0..=70.0).contains(&ego)
            || !(1.5..=70.0).contains(&lead)
        {
            return None;
        }
        Some(self.stop_m + lead * self.follow_s)
    }

    pub fn limit(self, distance: f64, closing: f64, ego: f64) -> Option<f64> {
        if !(0.2..=409.55).contains(&distance) {
            return None;
        }
        // Both vehicles have lead speed at arrival. Recompute from the latest
        // distance, relative speed and *effective* time gap on every observation.
        let error = distance - self.target(ego, closing)?;
        let u = closing.max(0.);
        let terminal = error / (TAU * TAU) - 2. * u / TAU;
        let a = if error <= TAU * u {
            // Critically damped range error. The planner separately vetoes
            // new negative requests when the lead is opening.
            terminal
        } else {
            // Reserve a terminal tail. Blend the two profiles over the last
            // half time constant so their slopes also join continuously.
            let approach = -u * u / (2. * error - TAU * u);
            let smooth = |x: f64| {
                let x = x.clamp(0., 1.);
                x * x * (3. - 2. * x)
            };
            let weight = if u > 0. {
                smooth(2. * (error / (TAU * u) - 1.))
            } else {
                1.
            };
            // Leave positive model headroom when nearly matched but still
            // far away. This fades at 1 m/s and at the terminal boundary.
            let room = 0.3 * smooth(1. - u) * smooth(error / TAU - u);
            (1. - weight) * terminal + weight * approach + room
        };
        let a = if closing <= 0. {
            a.max(0.) - 0.3 * closing
        } else {
            a
        };
        Some(a.clamp(-MAX_DECEL, 2.))
    }
}

/// Slew only the additional constraint. A more restrictive upstream request
/// always wins, including when the accelerator is already being released.
pub fn slew(goal: f64, previous: f64, elapsed: f64) -> f64 {
    let step = elapsed.clamp(0., 0.05);
    goal.clamp(previous - step, previous + step)
        .clamp(-MAX_DECEL, 2.)
}
