"""Trial proportional yaw-rate tracking on the PV5. Rates are right-positive deg/s."""
import math
from collections import deque

DELAY_NS = 240_000_000
LONG_DELAY_NS = 320_000_000  # conservative onset check, not an estimated vehicle constant
CONFIRM_NS = 250_000_000
MAX_TICK_NS = 40_000_000
MAX_SAMPLE_AGE_NS = 60_000_000
DEADBAND_DEG_S = 0.35
GAIN = 0.15
MAX_WHEEL_DEG = 1.0
MAX_EXTRA_ACCEL = 0.10  # m/s^2
UNWIND_WHEEL_DEG = 0.10  # one LFA angle command step


class Pv5YawTracking:
  def __init__(self):
    self.requests = deque(maxlen=80)
    self.errors = deque(maxlen=64)
    self.offset = 0.0

  def reset(self):
    self.requests.clear()
    self._clear_error()

  def _clear_error(self):
    self.errors.clear()
    self.offset = 0.0

  def _reference_magnitude(self, sample_ns):
    # At turn-in a vehicle responding normally but later than 240 ms should not
    # receive extra steering. Also require shortage against the 320 ms reference.
    early, nominal = sample_ns - LONG_DELAY_NS, sample_ns - DELAY_NS
    while len(self.requests) > 1 and self.requests[1][0] <= early:
      self.requests.popleft()
    t0, r0, _, _ = self.requests[0]
    if t0 > early:
      return None
    minimum = math.inf
    for t1, r1, _, _ in self.requests:
      if t1 > t0 and t1 >= early:
        start = max(t0, early)
        end = min(t1, nominal)
        slope = (r1 - r0) / (t1 - t0)
        minimum = min(minimum, abs(r0 + slope * (start - t0)), abs(r0 + slope * (end - t0)))
        if t1 >= nominal:
          return minimum
      t0, r0 = t1, r1
    return None

  def update(self, *, now_ns, allowed, desired_rate, measured_rate, speed, headroom_deg, direction_angle,
             wheelbase, steer_ratio, sample_ns):
    if (not allowed or measured_rate is None or not 0 < sample_ns <= now_ns or now_ns - sample_ns > MAX_SAMPLE_AGE_NS
        or not all(math.isfinite(x) for x in (desired_rate, measured_rate, speed, headroom_deg, direction_angle, wheelbase, steer_ratio))
        or speed < 5.0 or wheelbase <= 0 or steer_ratio <= 0 or headroom_deg <= 0
        or desired_rate * direction_angle >= 0 or desired_rate * measured_rate <= 0 or abs(desired_rate) < 1.0):
      self.reset()
      return 0.0

    # Express path curvature in approximate handwheel degrees so the unwind
    # tolerance has a physical scale. The actual calibrated wheel request is
    # checked independently. A slowdown alone need not mean an unwinding path.
    curve_angle = abs(desired_rate) * wheelbase * steer_ratio / speed
    wheel_target = abs(direction_angle)
    dt = 0.0
    if self.requests:
      last_ns, last_rate, _, _ = self.requests[-1]
      if not 0 < now_ns - last_ns <= MAX_TICK_NS or desired_rate * last_rate <= 0:
        self.reset()
        return 0.0
      dt = (now_ns - last_ns) * 1e-9
    self.requests.append((now_ns, desired_rate, curve_angle, wheel_target))
    reference = self._reference_magnitude(sample_ns)
    # Small same-direction revisions stay in the delay line. Cumulative unwind
    # from a recent peak clears evidence and the entire trim on this tick,
    # even if each individual revision was smaller than one CAN step.
    if reference is None or any(
      prior_curve - curve_angle >= UNWIND_WHEEL_DEG - 1e-9 or prior_wheel - wheel_target >= UNWIND_WHEEL_DEG - 1e-9
      for stamp, _, prior_curve, prior_wheel in reversed(self.requests) if now_ns - stamp <= CONFIRM_NS
    ):
      self._clear_error()
      return 0.0

    deficit = min(reference, abs(desired_rate)) - abs(measured_rate)
    if deficit <= DEADBAND_DEG_S or math.radians(deficit) * speed > 1.0:
      self._clear_error()
      return 0.0

    # Confirm with advancing physical samples. Re-reading a cached CAN frame
    # cannot advance the confirmation time or add evidence.
    if self.errors and sample_ns < self.errors[-1][0]:
      self.reset()
      return 0.0
    if not self.errors or sample_ns > self.errors[-1][0]:
      self.errors.append((sample_ns, deficit))
    while len(self.errors) > 1 and self.errors[1][0] <= sample_ns - CONFIRM_NS:
      self.errors.popleft()
    if sample_ns - self.errors[0][0] < CONFIRM_NS:
      return 0.0

    sustained = min(deficit, min(error for _, error in self.errors))
    extra_rate = min(GAIN * (sustained - DEADBAND_DEG_S), math.degrees(MAX_EXTRA_ACCEL / speed))
    magnitude = min(MAX_WHEEL_DEG, headroom_deg, extra_rate * wheelbase * steer_ratio / speed,
                    abs(self.offset) + dt)  # build at most one steering-wheel degree per second
    self.offset = math.copysign(magnitude, direction_angle)
    return self.offset
