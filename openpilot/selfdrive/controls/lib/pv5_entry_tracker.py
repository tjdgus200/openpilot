"""Short measured histories for an optional PV5 cut-in forecast. No lead selection."""
from bisect import bisect_left
from collections import deque
from itertools import pairwise
import math


def _trend(samples, now):
  # Least-squares slopes against sample age. A positive slope on the left
  # means the vehicle is moving toward the path.
  n = total = squared = y = path = xy = xp = 0.
  span = 0.
  for stamp, _, _, lateral, offset in samples:
    age = (now - stamp) * 1e-9
    if age > .55:
      continue
    span = max(age, span)
    n += 1
    total += age
    squared += age * age
    y += lateral
    path += offset
    xy += age * lateral
    xp += age * offset
  det = n * squared - total * total
  if n < 5 or span < .195 or det < .005:
    return None
  return (n * xy - total * y) / det, (n * xp - total * path) / det


class _Track:
  def __init__(self, uid):
    self.uid = uid
    self.history = deque(maxlen=12)
    self.approach = deque(maxlen=32)
    self.lateral_speed = 0.
    self.inbound = 0
    self.active = False
    self.streak = 0
    self.last_good = 0

  def continuous(self, stamp, d, y, vr):
    last, old_d, old_vr, old_y, _ = self.history[-1]
    dt = (stamp - last) * 1e-9
    return (0 < dt <= .16 and abs(d - old_d - old_vr * dt) <= 1.6 + 2. * dt
            and abs(y - old_y - self.lateral_speed * dt) <= .85 + 2. * dt and abs(vr - old_vr) <= 4.)

  def coherent(self, stamp, y, path):
    # Compare measured range changes with trapezoidal integration of relative
    # speed. Require inward motion in radar and model coordinates.
    recent = [s for s in self.history if stamp - s[0] <= 500_000_000]
    if stamp - recent[0][0] < 350_000_000:
      return False
    total = 0.
    for a, b in pairwise(recent):
      dt = (b[0] - a[0]) * 1e-9
      err = b[1] - a[1] - .5 * (b[2] + a[2]) * dt
      if dt > .13 or abs(err) > .35:
        return False
      total += err
    inward = abs(recent[0][4]) - abs(path)
    continuing = self.streak >= 3 and stamp - self.last_good <= 120_000_000 and inward >= 0.
    return abs(total) <= .45 and (continuing or abs(path) <= 1.8 or (inward >= .10 and abs(recent[0][3]) - abs(y) >= .10))

  def observe(self, stamp, d, y, vr, path, ego):
    mag = abs(path)
    # A rolling maximum avoids losing the whole approach when a single
    # anchor expires midway through the crossing. Never bridge a sign flip.
    if self.approach and self.approach[-1][2] * path <= 0.:
      self.approach.clear()
    while self.approach and stamp - self.approach[0][0] > 1_250_000_000:
      self.approach.popleft()
    while self.approach and mag >= abs(self.approach[-1][2]):
      self.approach.pop()
    self.approach.append((stamp, y, path))
    self.history.append((stamp, d, vr, y, path))
    slopes = _trend(self.history, stamp)
    if slopes is None:
      self.active = False
      self.inbound = self.streak = 0
      return None
    sy, sp = slopes
    self.lateral_speed = min(4., max(-4., -sy))
    sign = math.copysign(1., path)
    toward = min(sy * sign, sp * sign)
    # Two assumed 1.8 m wide bodies. Overlap alone is not a braking decision.
    eta = max(0., mag - 1.8) / toward if toward > 0. else math.inf
    inbound = (2. <= d <= 65. and .75 <= mag <= 3.4 and toward >= .18 and abs(sy) <= 4. and abs(sp) <= 4.
               and eta <= 1.35 and 0. < d + vr * eta <= 65. and y * sign > 0.)
    self.inbound = self.inbound + 1 if inbound else 0
    _, start_y, start_path = self.approach[0]
    crossed = (start_y - y) * sign >= .25 and (start_path - path) * sign >= .25 and abs(start_path) >= 2.
    ongoing = (self.active and toward >= .08 and y * sign > 0. and
               all((path - s[4]) * sign <= .10 and (y - s[3]) * sign <= .10
                   for s in self.history if stamp - s[0] <= 300_000_000))
    self.active = .75 <= mag <= 2.5 and 2. <= d <= 65. and ego + vr > .5 and (ongoing or (self.inbound >= 3 and crossed))
    if not (self.active and eta <= 2.2 and vr < -.7 and d <= -5. * vr and self.coherent(stamp, y, path)):
      self.streak = 0
      return None
    self.streak = self.streak + 1 if stamp - self.last_good <= 120_000_000 else 1
    self.last_good = stamp
    return eta if self.streak >= 3 else None


class EntryTracker:
  def __init__(self):
    self.reset()

  def reset(self):
    self.slots = {}
    self.uid = 0
    self.last_scan = 0

  def update(self, tracks, model, v_ego, now, scan):
    if not (self.last_scan < scan <= now <= scan + 100_000_000 and .3 < v_ego <= 90.):
      self.reset()
      return ()
    self.last_scan = scan
    xs, ys = list(model.position.x), list(model.position.y)
    if (len(xs) != 33 or len(ys) != len(xs) or not all(map(math.isfinite, xs + ys))
        or any(a >= b for a, b in pairwise(xs))):
      self.reset()
      return ()

    unique = {}
    for point in tracks.points:
      key = point.trackId
      if 32 <= key <= 63:
        unique[key] = point if key not in unique else None
    result = []
    for key, point in unique.items():
      if point is None or not point.measured or str(point.radarSource) != 'frontRadar':
        self.slots.pop(key, None)
        continue
      d, y, vr = point.dRel, point.yRel, point.vRel
      if not (0. < d <= 180. and abs(y) <= 12. and abs(vr) <= 90. and xs[0] <= d <= xs[-1]):
        self.slots.pop(key, None)
        continue
      i = max(1, bisect_left(xs, d))
      path = y + ys[i-1] + (d - xs[i-1]) * (ys[i] - ys[i-1]) / (xs[i] - xs[i-1])
      if not abs(path) <= 8.:
        self.slots.pop(key, None)
        continue
      track = self.slots.get(key)
      if track is None or not track.continuous(scan, d, y, vr):
        self.uid += 1
        track = self.slots[key] = _Track(self.uid)
      eta = track.observe(scan, d, y, vr, path, v_ego)
      if eta is not None:
        result.append((key, track.uid, eta, d, vr, v_ego + vr, scan))
    return tuple(result)
