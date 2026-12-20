"""Silent PV5 lead-departure advisory qualification for an existing stop.

This is notification-only. It never feeds vehicle control or lead selection.
The caller must separately admit the KIA_PV5 and pass fresh, valid services.
"""
from __future__ import annotations

import math
from typing import Any


MAX_FRAME_AGE_NS = 300_000_000
MAX_SAMPLE_GAP_NS = 200_000_000
CONFIRM_NS = 250_000_000
MIN_DISTANCE_GAIN_M = 1.5
MIN_RECEDING_SPEED_MPS = 0.3
STOP_REARM_MOTION_NS = 2_000_000_000


def _value(obj: Any, name: str, default=None):
  if obj is None:
    return default
  if isinstance(obj, dict):
    return obj.get(name, default)
  return getattr(obj, name, default)


class Pv5LeadDepartureNotice:
  """Qualify one confirmed lead departure per stationary Drive episode."""

  def __init__(self):
    self._armed = True
    self._track_id = None
    self._start_ns = None
    self._start_distance = None
    self._last_sample_ns = None
    self._nonstop_since_ns = None
    self._low_seen = False
    self._high_active = False

  def _clear_candidate(self):
    self._track_id = self._start_ns = self._start_distance = self._last_sample_ns = None

  def reset(self):
    self._armed = True
    self._clear_candidate()
    self._nonstop_since_ns = None
    self._low_seen = False
    self._high_active = False

  def update(self, now_boot_ns: int, now_mono_ns: int, radar_stamp_ns: int,
             car_state: Any, radar_state: Any, *,
             enabled: bool, duplicate_notice: bool = False) -> bool:
    """Return true once for a fresh OEM departure corroborated by a receding lead.

    OEM/frame source timestamps use CLOCK_BOOTTIME; SubMaster publication stamps
    use CLOCK_MONOTONIC. Keep those domains separate. The caller owns CarParams
    and service validity admission. Missing/stale samples break confirmation
    but do not rearm an already delivered stop notice.
    """
    if now_boot_ns <= 0:
      self._nonstop_since_ns = None
      self._clear_candidate()
      self._low_seen = False
      self._high_active = False
      return False

    if not enabled:
      self._nonstop_since_ns = None
      self._clear_candidate()
      self._low_seen = False
      self._high_active = False
      if duplicate_notice:
        self._armed = False
      return False

    gear = _value(car_state, "gearShifter")
    # cereal GearShifter.drive is 2; avoid importing generated schemas here so
    # this module remains straightforward to unit-test with lightweight values.
    in_drive = gear == 2 or str(gear) == "drive"
    standstill = bool(_value(car_state, "standstill", False))
    v_ego = _value(car_state, "vEgo")
    try:
      v_ego = float(v_ego)
    except (TypeError, ValueError):
      v_ego = math.nan

    if not in_drive:
      self.reset()
      return False
    if not standstill or not math.isfinite(v_ego) or abs(v_ego) > 0.15:
      self._clear_candidate()
      self._low_seen = self._high_active = False
      if self._nonstop_since_ns is None:
        self._nonstop_since_ns = now_boot_ns
      elif now_boot_ns - self._nonstop_since_ns >= STOP_REARM_MOTION_NS:
        self.reset()
      return False
    self._nonstop_since_ns = None

    if duplicate_notice:
      # Only same-stop traffic notices are passed here by the selfdrived caller.
      # Keep the suppression across brief invalid-service gaps until motion ends.
      self._armed = False
      self._clear_candidate()
      return False
    stamp_ns = _value(car_state, "pv5LeadDepartureMonoTime", 0)
    active = bool(_value(car_state, "pv5LeadDepartureActive", False))
    if (not isinstance(stamp_ns, int) or stamp_ns <= 0 or stamp_ns > now_boot_ns
        or now_boot_ns - stamp_ns > MAX_FRAME_AGE_NS):
      self._clear_candidate()
      self._low_seen = False
      self._high_active = False
      return False

    if not active:
      self._low_seen = True
      self._high_active = False
      self._clear_candidate()
      return False
    if not self._high_active:
      if not self._low_seen:
        self._clear_candidate()
        return False
      self._low_seen = False
      self._high_active = True

    if (not isinstance(radar_stamp_ns, int) or radar_stamp_ns <= 0
        or radar_stamp_ns > now_mono_ns or now_mono_ns - radar_stamp_ns > MAX_FRAME_AGE_NS):
      self._clear_candidate()
      self._low_seen = False
      self._high_active = False
      return False
    front_scan_ns = _value(radar_state, "pv5FrontScanMonoTime", 0)
    if front_scan_ns and (not isinstance(front_scan_ns, int) or front_scan_ns > now_boot_ns
                          or now_boot_ns - front_scan_ns > MAX_FRAME_AGE_NS):
      self._clear_candidate()
      self._low_seen = False
      self._high_active = False
      return False

    lead = _value(radar_state, "leadOne")
    track_id = _value(lead, "radarTrackId", -1)
    distance = _value(lead, "dRel")
    relative_speed = _value(lead, "vRel")
    if not bool(_value(lead, "status", False)) or not bool(_value(lead, "radar", False)):
      self._clear_candidate()
      return False
    try:
      distance = float(distance)
      relative_speed = float(relative_speed)
      track_id = int(track_id)
    except (TypeError, ValueError, OverflowError):
      self._clear_candidate()
      return False
    if track_id < 0 or not math.isfinite(distance) or distance <= 0 or not math.isfinite(relative_speed):
      self._clear_candidate()
      return False

    if self._last_sample_ns == radar_stamp_ns:
      return False
    if self._last_sample_ns is not None and not (0 < radar_stamp_ns - self._last_sample_ns <= MAX_SAMPLE_GAP_NS):
      self._clear_candidate()
    if self._track_id != track_id:
      self._track_id = track_id
      self._start_ns = radar_stamp_ns
      self._start_distance = distance
    self._last_sample_ns = radar_stamp_ns

    confirmed = (
      self._armed
      and self._start_ns is not None
      and radar_stamp_ns - self._start_ns >= CONFIRM_NS
      and distance - self._start_distance >= MIN_DISTANCE_GAIN_M
      and relative_speed >= MIN_RECEDING_SPEED_MPS
    )
    if confirmed:
      self._armed = False
      return True
    return False
