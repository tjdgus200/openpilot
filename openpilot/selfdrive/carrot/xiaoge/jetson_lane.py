"""Translate the paired Jetson lane classifier into Carrot Xiaoge lane observations."""

MAX_AGE_NS = 250_000_000
# Known single- and same-color double-line classes from UNetMultiLane.
# Mixed solid/dash and white/yellow pairs have no single Xiaoge representation.
LANE_CODES = (-1, 11, 10, 21, 20, 11, 21, 20, -1, -1, -1)


def lane_code(kind):
  return LANE_CODES[kind] if type(kind) is int and 0 <= kind < len(LANE_CODES) else -1


class JetsonLaneObservation:
  """One bilateral request on the current negotiated camera/Jetlink session."""
  def __init__(self):
    self.reset()

  def reset(self):
    self.client = None
    self.frame = self.camera_frame = self.sof = self.first_sof = 0
    self.last_result_sof = 0
    self.observations = [None, None]

  def request(self, client, sof, frame, *, camera_frame, enabled):
    if not (enabled and getattr(client, 'lane_color_available', False) and sof > 0):
      if self.client is not None:
        self.reset()
      return None
    if (client is not self.client or frame != self.frame + 1 or camera_frame != self.camera_frame + 1
        or not 0 < sof - self.sof <= MAX_AGE_NS):
      self.reset()
      self.first_sof = sof
    self.client, self.frame, self.camera_frame, self.sof = client, frame, camera_frame, sof
    return 3, sof

  def publish(self, meta, now, result, threshold):
    if self.client is None or result is None:
      return
    stamp, sides, left, right, lc, rc, ms = result
    if (sides != 3 or not self.first_sof <= stamp <= self.sof or not 0 <= now - stamp <= MAX_AGE_NS
        or stamp < self.last_result_sof or not 0 < ms <= 300 or not 0 <= lc <= 1 or not 0 <= rc <= 1):
      return
    meta.pv5LaneColorLeft = left if 0 < left <= 10 and lc >= threshold else 0
    meta.pv5LaneColorRight = right if 0 < right <= 10 and rc >= threshold else 0
    meta.pv5LaneConfidenceLeft = lc if meta.pv5LaneColorLeft else 0.
    meta.pv5LaneConfidenceRight = rc if meta.pv5LaneColorRight else 0.
    meta.pv5LaneColorMonoTime = stamp
    meta.pv5LaneInferMs = ms
    if stamp > self.last_result_sof:
      self.last_result_sof = stamp
      for side, (kind, confidence) in enumerate(((left, lc), (right, rc))):
        if 0 < kind <= 10 and confidence > 0 and confidence >= threshold:
          # Mixed markings invalidate an older definite classification on this side.
          self.observations[side] = (lane_code(kind), stamp, confidence)

  def lane_codes(self, now, threshold):
    """Use original sensor time even when a later worker response misses one side."""
    return tuple(obs[0] if obs is not None and 0 <= now - obs[1] <= MAX_AGE_NS and obs[2] >= threshold
                 else -1 for obs in self.observations)


def xiaoge_lane_sample(meta, boot_ns, monotonic_ns):
  """Use camera capture time in the local Xiaoge MONOTONIC clock domain."""
  stamp = meta.pv5LaneColorMonoTime
  age = boot_ns - stamp
  if stamp <= 0 or not 0 <= age <= MAX_AGE_NS or not 0 < meta.pv5LaneInferMs <= 300:
    return None
  left_conf, right_conf = meta.pv5LaneConfidenceLeft, meta.pv5LaneConfidenceRight
  left = lane_code(meta.pv5LaneColorLeft) if 0 < left_conf <= 1 else -1
  right = lane_code(meta.pv5LaneColorRight) if 0 < right_conf <= 1 else -1
  return {
    'leftLine': left % 10 if left >= 0 else -1, 'rightLine': right % 10 if right >= 0 else -1,
    'leftConf': left_conf if left >= 0 else 0., 'rightConf': right_conf if right >= 0 else 0.,
    'jetsonCodes': [left, right], 'candidatesCount': int(left >= 0) + int(right >= 0),
    'valid': True, 'error': '', 'updatedMonoTimeNanos': monotonic_ns - age,
  }
