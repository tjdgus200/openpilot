"""PV5 lane marking observations for display and OEM-loss diagnostics."""

from opendbc.car.hyundai.lane_line_time import PV5_CLUSTER_DASHED, PV5_LANE_MARKING_MAX_AGE_NS


# The original camera still has to send a validated 0x161 packet. These are
# the DBC's GRAY and HIDDEN display states, either of which lacks a visible line.
_OEM_INVISIBLE = (0, 1)
_OEM_REVIEW_CODES = (*_OEM_INVISIBLE, PV5_CLUSTER_DASHED)
# Only review early loss; later changes may concern an entirely different boundary.
_REVIEW_WINDOW_NS = 1_000_000_000
_VISUAL_MAX_AGE_NS = 250_000_000
_VISUAL_CONTINUITY_NS = 400_000_000
_DASH_CONFIDENCE_MIN = 0.85


def _fresh(stamp, now_ns, max_age_ns):
  return stamp > 0 and 0 <= now_ns - stamp <= max_age_ns


class Pv5LaneColorObservation:
  """Keep a color result only for the active request and its original camera time."""
  def __init__(self):
    self.side = 0
    self.start_sof = 0
    self.frame_sof = 0
    self.result = None

  def request(self, carstate, sof, *, valid, enabled, test):
    side = 0
    if valid and sof > 0 and carstate.canValid and not carstate.canTimeout:
      if test:
        side = 3
      elif enabled and carstate.leftBlinker != carstate.rightBlinker:
        side = 1 if carstate.leftBlinker else 2
    if side != self.side or not 0 < sof - self.frame_sof <= _VISUAL_MAX_AGE_NS:
      self.start_sof = sof
      self.result = None
    self.side = side
    self.frame_sof = sof
    return (side, sof) if side else None

  def publish(self, meta, now_ns, result, *, review_side=0):
    if not self.side or not _fresh(self.frame_sof, now_ns, _VISUAL_MAX_AGE_NS):
      self.result = None
      return None
    if result is not None:
      sof, side, left, right, left_conf, right_conf, ms = result
      if (side == self.side and self.start_sof <= sof <= self.frame_sof
          and _fresh(sof, now_ns, _VISUAL_MAX_AGE_NS) and (self.result is None or sof > self.result[0])
          and left in range(11) and right in range(11) and 0 <= left_conf <= 1 and 0 <= right_conf <= 1
          and 0 < ms <= 300):
        self.result = result
    if self.result is None or not _fresh(self.result[0], now_ns, _VISUAL_MAX_AGE_NS):
      self.result = None
      return None
    sof, side, left, right, left_conf, right_conf, ms = self.result
    meta.pv5LaneColorLeft = left if side != 2 else 0
    meta.pv5LaneColorRight = right if side != 1 else 0
    meta.pv5LaneInferMs = ms
    meta.pv5LaneColorTest = side == 3
    meta.pv5LaneColorMonoTime = sof
    if review_side in (1, 2) and side in (review_side, 3):
      kind, confidence = (left, left_conf) if review_side == 1 else (right, right_conf)
      # The diagnostic observer independently enforces its OEM, side and SOF gates.
      return sof, review_side, kind + 1 if kind else -1, confidence
    return None


class Pv5VisionBoundary:
  """Confirm the same single white marking in two distinct bilateral road frames."""
  def __init__(self):
    self.reset()

  def reset(self):
    self.stamp = 0
    self.previous = (0, 0)
    self.confirmed = (0, 0)
    self.has_current_sample = False

  def update(self, result, now_ns):
    if result is None:
      # The 4 Hz sampler and 250 ms SOF TTL leave normal gaps in a 20 Hz
      # consumer. No current sample can authorize a start during this interval.
      # Only the previous comparison sample survives a bounded response delay.
      self.confirmed = (0, 0)
      self.has_current_sample = False
      if not _fresh(self.stamp, now_ns, _VISUAL_CONTINUITY_NS + _VISUAL_MAX_AGE_NS):
        self.reset()
      return
    stamp, sides, left, right, left_conf, right_conf, _ = result
    if sides != 3 or not _fresh(stamp, now_ns, _VISUAL_MAX_AGE_NS) or stamp < self.stamp:
      self.reset()
      return
    self.has_current_sample = True
    if stamp == self.stamp:
      return
    current = tuple(kind if kind in (1, 2) and _DASH_CONFIDENCE_MIN <= confidence <= 1 else 0
                    for kind, confidence in ((left, left_conf), (right, right_conf)))
    continuous = 0 < stamp - self.stamp <= _VISUAL_CONTINUITY_NS
    self.confirmed = tuple(kind if continuous and kind == prev else 0 for kind, prev in zip(current, self.previous, strict=True))
    self.previous = current
    self.stamp = stamp


def _contradicts_dashed(marking, direction, now_ns, boot_ns):
  if direction == 1:
    lane_type = getattr(marking, "leftType", -1)
    display_code = getattr(marking, "leftDisplayCode", -1)
  else:
    lane_type = getattr(marking, "rightType", -1)
    display_code = getattr(marking, "rightDisplayCode", -1)
  return (
    (_fresh(getattr(marking, "monoTime", 0), boot_ns, PV5_LANE_MARKING_MAX_AGE_NS)
     and lane_type not in (-1, 0, 5)) or
    (_fresh(getattr(marking, "displayMonoTime", 0), now_ns, PV5_LANE_MARKING_MAX_AGE_NS)
     and display_code not in (-1, 0, 10, 15))
  )


class Pv5LaneReview:
  def __init__(self):
    self.reset()

  def reset(self):
    self._last_update = 0
    self._clear()

  def _clear(self):
    self._before_signal = (0, False, False)
    self._signal_direction = 0
    self._signal_since = 0
    self._camera_stamp = 0
    self._review_since = 0
    self._visual_stamp = 0
    self._visual_dash_count = 0
    self.request_direction = 0
    self.decision = "idle"
    self.marking_class = 0

  @property
  def signal_direction(self):
    return self._signal_direction

  def update(self, carstate, *, now_ns, boot_ns, inputs_valid, driver_direction, target_clear, visual=None):
    if (not inputs_valid or not carstate.canValid or carstate.canTimeout
        or (self._last_update and not 0 < now_ns - self._last_update <= PV5_LANE_MARKING_MAX_AGE_NS)):
      self.reset()
      return
    self._last_update = now_ns
    raw_direction = int(carstate.leftBlinker) + 2 * int(carstate.rightBlinker)
    marking = getattr(carstate, "pv5LaneMarking", None)
    stamp = getattr(marking, "cameraMonoTime", 0)
    if not _fresh(stamp, boot_ns, PV5_LANE_MARKING_MAX_AGE_NS):
      self._clear()
      return
    left = marking.leftCameraCode
    right = marking.rightCameraCode

    if not raw_direction:
      self._clear()
      self._before_signal = (stamp,
                             left == PV5_CLUSTER_DASHED and not _contradicts_dashed(marking, 1, now_ns, boot_ns),
                             right == PV5_CLUSTER_DASHED and not _contradicts_dashed(marking, 2, now_ns, boot_ns))
      return

    if raw_direction not in (1, 2) or raw_direction != driver_direction or not target_clear:
      self._clear()
      return

    if not self._signal_direction:
      before_stamp = self._before_signal[0]
      had_dashed = self._before_signal[raw_direction]
      self._before_signal = (0, False, False)
      if not had_dashed or not _fresh(before_stamp, boot_ns, PV5_LANE_MARKING_MAX_AGE_NS):
        return
      self._signal_direction = raw_direction
      self._signal_since = now_ns
      self._camera_stamp = before_stamp

    code = left if raw_direction == 1 else right
    if (self._signal_direction != raw_direction or now_ns - self._signal_since > _REVIEW_WINDOW_NS
        or stamp < self._camera_stamp or _contradicts_dashed(marking, raw_direction, now_ns, boot_ns)
        or code not in _OEM_REVIEW_CODES
        or (code in _OEM_INVISIBLE and not self._review_since and stamp == self._camera_stamp)):
      self._clear()
      return
    self._camera_stamp = stamp
    if not _fresh(self._visual_stamp, now_ns, _VISUAL_MAX_AGE_NS):
      self.marking_class = 0
    if self.decision in ("visualSolid", "visualOtherMarking"):
      return

    if code == PV5_CLUSTER_DASHED:
      self._review_since = self._visual_stamp = self._visual_dash_count = 0
      self.marking_class = 0
      self.request_direction = 0
      self.decision = "waitingForOemLoss"
      return

    if not self._review_since:
      self._review_since = now_ns
    self.request_direction = raw_direction
    if not _fresh(self._visual_stamp, now_ns, _VISUAL_MAX_AGE_NS):
      self.decision = "waitingForVisual"
    if visual is None:
      return
    sof, side, kind, confidence = visual
    if (side != raw_direction or not _fresh(sof, now_ns, _VISUAL_MAX_AGE_NS)
        or sof < self._review_since or sof <= self._visual_stamp
        or kind not in range(-1, 12) or not 0 <= confidence <= 1):
      return
    continuous = sof - self._visual_stamp <= _VISUAL_CONTINUITY_NS
    self._visual_stamp = sof
    self.marking_class = kind - 1 if kind >= 2 else 0
    # Of the color classes, only a single white dashed marking can corroborate
    # the preceding OEM dashed report. Keep yellow dashed and mixed lines distinct.
    if kind == 1 or self.marking_class not in (0, 2):
      # One fresh contrary visual observation retires the episode until signal-off.
      self.request_direction = 0
      self._visual_dash_count = 0
      self.decision = "visualSolid" if kind == 1 or self.marking_class in (1, 3, 5, 6, 8) else "visualOtherMarking"
    elif (kind == 0 or self.marking_class == 2) and confidence >= _DASH_CONFIDENCE_MIN:
      self._visual_dash_count = min(2, self._visual_dash_count + 1) if continuous else 1
      self.decision = "visualDashed" if self._visual_dash_count == 2 else "waitingForVisual"
    else:
      self._visual_dash_count = 0
      self.decision = "visualUnknown"
