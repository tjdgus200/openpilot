"""Optional PV5 angle shaping within the existing steering limits and authority."""

from math import isfinite

from opendbc.car.hyundai.steering_recovery import RETURN_SECONDS


MAX_TICK_NS = 30_000_000
STEERING_CAN_MAX_AGE_NS = 50_000_000
GUIDE_MOTION_TIMEOUT_NS = 20_000_000  # The 0.1 degree measurement can repeat between steps.
GUIDE_MIN_SAMPLES = 3
GUIDE_MAX_DRIVER_RATIO = 3.0
CAN_ANGLE_STEP = 0.1
GUIDE_MAX_OFFSET = 1.0  # Steering-wheel degrees.
GUIDE_BUILD_SECONDS = 0.1
HAND_ANGLE_TOLERANCE = 1.0
RELEASE_EFFORT_RATIO = 0.6
RELEASE_CONFIRM_NS = 200_000_000
RELEASE_SETTLE_MAX_NS = 450_000_000
ADAPTIVE_JOIN_MIN_NS = 350_000_000
ADAPTIVE_JOIN_MAX_NS = 1_000_000_000
ADAPTIVE_JOIN_NS_PER_DEGREE = 100_000_000


class Pv5SteeringHandoff:
  def __init__(self):
    self.can_receipts = {}
    self.reset()

  def reset(self):
    self.last_time_ns = None
    self.last_wheel = None
    self.last_torque = 0.0
    self.guide_active = False
    self.guide_torque_sign = 0
    self._clear_guide_motion()
    self._clear_adaptive()
    self.authority_limit = None
    self.guide_offset = None
    self.hold_authority = False
    self.dt_ns = 0

  def _clear_guide_motion(self):
    self.guide_samples = 0
    self.guide_direction = 0
    self.last_motion_ns = None

  def _clear_adaptive(self):
    self.adaptive_pending = False
    self.release_started_ns = None
    self.join_started_ns = None
    self.join_duration_ns = 0
    self.join_anchor = 0.0

  @property
  def engaged(self):
    return self.guide_active or self.adaptive_pending or self.authority_limit is not None

  def can_fresh(self, parser, now_ns, address, name, signal):
    if parser is None:
      return False
    state = parser.message_states.get(address)
    stamp = parser.ts_nanos.get(name, {}).get(signal, 0)
    parser_age = parser._last_update_nanos - stamp
    previous_stamp, seen_at, age_at_receive = self.can_receipts.get(address, (0, 0, 0))
    if (state is None or stamp <= 0 or stamp < previous_stamp or state.last_invalid_nanos >= stamp
        or len(parser.dat.get(address, b"")) != state.size or not 0 <= parser_age <= STEERING_CAN_MAX_AGE_NS):
      return False
    if stamp > previous_stamp:
      self.can_receipts[address] = (stamp, now_ns, parser_age)
      return True
    # An empty CAN batch can leave the parser clock frozen. Compare elapsed
    # intervals in each clock domain, including the age on receipt.
    elapsed = now_ns - seen_at
    return 0 <= elapsed and age_at_receive + elapsed <= STEERING_CAN_MAX_AGE_NS

  def _guide(self, *, now_ns, direction, movement, torque, previous_torque, raw_ratio, requested_error, limited_error):
    # The signed angle delta supplies direction. Torque magnitude supplies a
    # separate indication of driver input. Only use torque sign to veto a
    # change in force direction, never to infer how the wheel is moving.
    if (direction == 0 or raw_ratio < 0.8 or raw_ratio > GUIDE_MAX_DRIVER_RATIO
        or torque * self.guide_torque_sign <= 0 or torque * previous_torque < 0
        or abs(torque) - abs(previous_torque) > abs(torque) * 0.25
        or direction * requested_error <= 0 or direction * limited_error <= 0
        or direction * movement < 0):
      self._clear_guide_motion()
      return None
    if direction * movement >= CAN_ANGLE_STEP * 0.5:
      self.guide_samples = self.guide_samples + 1 if direction == self.guide_direction else 1
      self.guide_direction = direction
      self.last_motion_ns = now_ns
    if self.last_motion_ns is None or now_ns - self.last_motion_ns > GUIDE_MOTION_TIMEOUT_NS:
      self._clear_guide_motion()
    if self.guide_samples < GUIDE_MIN_SAMPLES or direction != self.guide_direction:
      return None
    # Fade to zero as either the model request or the original limited angle
    # approaches the hand. Leave one quantization step of headroom.
    offset = min(GUIDE_MAX_OFFSET - CAN_ANGLE_STEP, abs(requested_error) * 0.25, abs(limited_error))
    return direction * offset

  def _adaptive_reentry(self, now_ns, low_effort, wheel, requested, limited, previous):
    if not low_effort:
      self._clear_adaptive()
      self.adaptive_pending = True
      self.hold_authority = True
      return wheel

    if self.release_started_ns is None:
      self.release_started_ns = now_ns
    if self.join_started_ns is None:
      low_ns = now_ns - self.release_started_ns
      previous_gap = abs(previous - wheel)
      # Let the bounded command catch the hand while authority is still low.
      if low_ns < RELEASE_CONFIRM_NS or (low_ns < RELEASE_SETTLE_MAX_NS and previous_gap > HAND_ANGLE_TOLERANCE):
        self.hold_authority = True
        return wheel
      # The limiter can hide a far-away request during hand tracking. Check
      # both the requested target and the bounded command before skipping the join.
      gap = max(previous_gap, abs(limited - wheel), abs(requested - wheel))
      if gap <= HAND_ANGLE_TOLERANCE:
        self._clear_adaptive()
        return None
      self.join_anchor = wheel
      self.join_started_ns = now_ns
      self.join_duration_ns = int(min(ADAPTIVE_JOIN_MAX_NS, max(ADAPTIVE_JOIN_MIN_NS, gap * ADAPTIVE_JOIN_NS_PER_DEGREE)))

    elapsed_ns = now_ns - self.join_started_ns
    if elapsed_ns >= self.join_duration_ns:
      self._clear_adaptive()
      return None
    fraction = elapsed_ns / self.join_duration_ns
    blend = fraction * fraction * (3.0 - 2.0 * fraction)
    return self.join_anchor + blend * (requested - self.join_anchor)

  def target(self, *, now_ns, adaptive_enabled, guide_enabled, active, valid, pressed, pre_override,
             torque, raw_ratio, filtered_ratio, wheel, requested, limited, previous):
    self.hold_authority = False
    self.guide_offset = None
    if not active:
      self.reset()
      return None

    sane = all(isfinite(value) for value in (torque, raw_ratio, filtered_ratio, wheel, requested, limited, previous))
    intervening = pressed or pre_override or raw_ratio >= 1.0
    dt_ns = now_ns - self.last_time_ns if self.last_time_ns is not None else 0
    if not valid or not sane or (self.last_time_ns is not None and not 0 < dt_ns <= MAX_TICK_NS):
      # Unknown input during ownership cannot hand full authority back in one
      # tick. Discard all motion and release evidence.
      pending = adaptive_enabled and (self.adaptive_pending or self.authority_limit is not None or intervening)
      hold = self.engaged or not sane or ((guide_enabled or adaptive_enabled) and intervening)
      self.reset()
      self.adaptive_pending = pending
      self.last_time_ns = now_ns
      self.hold_authority = hold
      return wheel if hold and isfinite(wheel) else None

    movement = wheel - self.last_wheel if self.last_wheel is not None else 0.0
    previous_torque = self.last_torque
    self.last_wheel = wheel
    self.last_torque = torque
    self.last_time_ns = now_ns
    self.dt_ns = dt_ns

    if not adaptive_enabled or intervening:
      self._clear_adaptive()
      self.adaptive_pending = adaptive_enabled and intervening

    if intervening:
      self.guide_active |= guide_enabled
      if self.guide_active or self.adaptive_pending or self.authority_limit is not None:
        self.hold_authority = True
        if guide_enabled and pressed and self.dt_ns:
          if self.guide_torque_sign == 0 and raw_ratio >= 0.8:
            self.guide_torque_sign = (torque > 0) - (torque < 0)
          requested_error = requested - wheel
          limited_error = limited - wheel
          direction = (requested_error > 0) - (requested_error < 0)
          self.guide_offset = self._guide(now_ns=now_ns, direction=direction, movement=movement,
                                          torque=torque, previous_torque=previous_torque, raw_ratio=raw_ratio,
                                          requested_error=requested_error, limited_error=limited_error)
        else:
          self._clear_guide_motion()
        return wheel + (self.guide_offset or 0.0)
      return None

    self._clear_guide_motion()
    low_effort = max(raw_ratio, filtered_ratio) < RELEASE_EFFORT_RATIO
    if self.guide_active:
      if not low_effort:
        self.hold_authority = True
        return wheel
      self.guide_active = False
      self.guide_torque_sign = 0

    if self.adaptive_pending:
      return self._adaptive_reentry(now_ns, low_effort, wheel, requested, limited, previous)
    return None

  def authority(self, *, baseline, minimum, maximum, wheel, applied):
    if self.hold_authority:
      # The limited command can still lag the hand or cross its far side. A
      # near-hand target alone is insufficient to allow residual authority.
      guide_cap = 0.0
      if self.guide_offset is not None:
        error = applied - wheel
        if error * self.guide_offset > 0 and CAN_ANGLE_STEP <= abs(error) <= abs(self.guide_offset) + 1e-9:
          guide_cap = (self.authority_limit or 0.0) + minimum * (self.dt_ns * 1e-9) / GUIDE_BUILD_SECONDS
      self.authority_limit = min(baseline, minimum, guide_cap)
    elif self.authority_limit is not None:
      rise = (maximum - minimum) * (self.dt_ns * 1e-9) / RETURN_SECONDS
      self.authority_limit = min(baseline, self.authority_limit + rise)
      if self.authority_limit == baseline and not self.adaptive_pending:
        self.authority_limit = None
    return baseline if self.authority_limit is None else min(baseline, self.authority_limit)
