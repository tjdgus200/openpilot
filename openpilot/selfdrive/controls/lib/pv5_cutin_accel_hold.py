"""PV5 positive acceleration ceiling, driven by fresh DPath observations."""
from collections import deque
import math

CONFIRM_MIN_NS = 150_000_000
WINDOW_NS = 420_000_000
MAX_GAP_NS = 130_000_000
MAX_AGE_NS = 160_000_000
MAX_HOLD_NS = 650_000_000
REDUCTION_SLEW = 1.5
RELEASE_SLEW = 1.0


class Pv5CutInAccelHold:
  def __init__(self):
    self._history = deque(maxlen=12)
    self.reset()

  def _clear_track(self):
    self._candidate = self._confirmed = self._expired_id = None
    self._confirmed_ns = None
    self._history.clear()

  def reset(self):
    self._clear_track()
    self._last_call_ns = self._last_radar_ns = None
    self._held_accel = None

  @staticmethod
  def _nearest_side(radar):
    excluded = {q.radarTrackId for q in (radar.leadOne, radar.leadTwo) if q.status and q.radar}
    nearest = None
    for side, leads in enumerate((radar.leadsLeft, radar.leadsRight)):
      for lead in leads:
        if not (lead.status and lead.radar and getattr(lead, "measured", True)):
          continue
        track_id, d, path, vr = lead.radarTrackId, lead.dRel, lead.dPath, lead.vRel
        # Keep approach history outside the admission corridor. It cannot trigger there.
        if (track_id >= 0 and track_id not in excluded and 0 < d < 160 and 1.0 < abs(path) <= 4.0
            and math.isfinite(vr) and vr < -0.7 and (nearest is None or d < nearest[1])):
          nearest = (side, track_id), d, path, vr
    return nearest

  def _observe(self, radar, stamp, speed):
    sample = self._nearest_side(radar)
    if sample is None:
      self._clear_track()
      return
    key, d, path, vr = sample
    if self._history:
      last, prev_d, prev_path = self._history[-1]
      if (key != self._candidate or not 0 < stamp - last <= MAX_GAP_NS
          or prev_path * path <= 0 or abs(prev_path - path) > 1.0
          or abs(d - prev_d) > max(2.0, abs(vr) * 0.15)):
        self._clear_track()
    self._candidate = key
    in_range = (abs(path) <= 2.5 and 5 <= d <= min(30, 3 + 1.5 * speed)
                and d <= -vr * 5 and speed + vr >= max(2, 0.4 * speed))
    if self._confirmed is not None:
      last, prev_d, prev_path = self._history[-1]
      if (not in_range or abs(path) > abs(prev_path) + 0.10
          or not -max(1.0, (stamp - last) * 1e-9 * (abs(vr) + 2)) <= d - prev_d <= 0.10):
        self._clear_track()
        return
    self._history.append((stamp, d, path))
    while stamp - self._history[0][0] > WINDOW_NS:
      self._history.popleft()
    if not in_range or self._confirmed is not None or self._expired_id == key[1] or len(self._history) < 4:
      return
    first, first_d, first_path = self._history[0]
    # A single path shift followed by parallel travel must not qualify later
    # just because the oldest point in the window has fallen out.
    recent = next((abs(y) for t, _, y in self._history if stamp - t <= CONFIRM_MIN_NS), abs(path))
    if (recent - abs(path) >= 0.05 and stamp - first >= CONFIRM_MIN_NS and first_d - d > 0.10 and abs(first_path) - abs(path) >= 0.20
        and abs(path) <= min(abs(item[2]) for item in self._history) + 0.12):
      self._confirmed = key
      self._confirmed_ns = stamp

  def update(self, accel, v_ego, radar_state, radar_time_ns, now_ns, active, *, allow_entry=True):
    if (not active or not math.isfinite(accel) or not math.isfinite(v_ego)
        or not 0 < radar_time_ns <= now_ns <= radar_time_ns + MAX_AGE_NS
        or (self._last_call_ns is not None and not 0 < now_ns - self._last_call_ns <= MAX_AGE_NS)
        or (self._last_radar_ns is not None and radar_time_ns < self._last_radar_ns)):
      self.reset()
      return accel

    dt = (now_ns - self._last_call_ns) * 1e-9 if self._last_call_ns is not None else 0.0
    self._last_call_ns = now_ns
    # Between radar frames continue the current ceiling, never count a duplicate as evidence.
    if not allow_entry:
      self._clear_track()
      self._last_radar_ns = radar_time_ns
    elif radar_time_ns != self._last_radar_ns:
      self._last_radar_ns = radar_time_ns
      self._observe(radar_state, radar_time_ns, v_ego)
    if self._confirmed_ns is not None and now_ns - self._confirmed_ns >= MAX_HOLD_NS:
      self._expired_id = self._confirmed[1]
      self._confirmed = self._confirmed_ns = None

    if accel <= 0.0:
      self._held_accel = None
      return accel
    if allow_entry and (self._confirmed is not None or getattr(radar_state, "pv5LeadAmbiguous", False)):
      previous = accel if self._held_accel is None else self._held_accel
      self._held_accel = min(accel, max(0.0, previous - REDUCTION_SLEW * dt))
    elif self._held_accel is not None:
      self._held_accel += RELEASE_SLEW * dt
      if self._held_accel >= accel:
        self._held_accel = None
    return accel if self._held_accel is None else self._held_accel
