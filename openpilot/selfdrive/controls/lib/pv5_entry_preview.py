"""Opt-in PV5 ACC cut-in preview. Never promote a lead or request an actuator value."""
import math
import time

import numpy as np

from openpilot.selfdrive.controls.lib.pv5_entry_tracker import EntryTracker

_INPUTS = ('liveTracks', 'radarState', 'modelV2', 'carState', 'carControl', 'controlsState', 'selfdriveState')
_MAX_AGE_NS = 120_000_000


def make_preview(cp, params):
  if getattr(cp, 'carFingerprint', None) != 'KIA_PV5' or getattr(cp, 'passive', True):
    return None
  from opendbc.car.hyundai.scc_decel import eligible
  return EntryPreview() if eligible(cp) and params.get_bool('Pv5CutInMpcPreview') else None


def _healthy(errors):
  return not (errors.canError or errors.radarFault or errors.wrongConfig or errors.radarUnavailableTemporary)


class EntryPreview:
  def __init__(self):
    self.tracker = EntryTracker()
    self.reset()

  def reset(self):
    self.tracker.reset()
    self.tick = self.scan = 0
    self.entries = ()
    self.starts = {}
    self.applied = False

  def observe(self, sm, enabled):
    self.applied = False
    if not enabled or not sm.all_checks(_INPUTS):
      self.reset()
      return
    now = time.monotonic_ns()
    cs, rs, tracks, model = sm['carState'], sm['radarState'], sm['liveTracks'], sm['modelV2']
    scan = tracks.pv5FrontScanMonoTime
    # Only complete, time-bounded front sweeps count. A publication from another
    # radar must not turn a held front measurement into a new observation.
    if not (sm['carControl'].longActive and sm['selfdriveState'].enabled and not sm['selfdriveState'].experimentalMode
            and str(cs.gearShifter) == 'drive' and cs.canValid and not cs.canTimeout and .3 < cs.vEgo <= 90.
            and not (cs.standstill or cs.cruiseState.standstill or cs.softHoldActive or cs.gasPressed or cs.brakePressed)
            and not (cs.leftBlinker or cs.rightBlinker) and str(model.meta.laneChangeState) == 'off'
            and _healthy(rs.radarErrors) and _healthy(tracks.errors)
            and all(0 < stamp <= now <= stamp + 200_000_000
                    for stamp in (rs.mdMonoTime, rs.carStateMonoTime, model.timestampEof, *(sm.logMonoTime[k] for k in _INPUTS)))
            and 0 < scan <= sm.logMonoTime['liveTracks'] <= now <= scan + 100_000_000
            and self.scan <= scan and self.tick < now):
      self.reset()
      return
    if self.tick and now - self.tick > _MAX_AGE_NS:
      self.reset()
    self.tick = now
    if scan != self.scan:
      self.entries = self.tracker.update(tracks, model, cs.vEgo, now, scan)
      self.scan = scan
    if not self.entries:
      self.starts.clear()

  def constrain(self, obstacles, times, radar, speed, safe_distance, equivalence):
    """Use an additional column only where predicted occupancy tightens the existing minimum."""
    if not self.entries or not math.isfinite(safe_distance):
      self.starts.clear()
      return obstacles
    selected = {lead.radarTrackId for lead in (radar.leadOne, radar.leadTwo) if lead.status}
    old = obstacles.min(axis=1)
    extra = old
    starts = {}
    for key, uid, overlap, distance, relative, lead_speed, stamp in self.entries:
      age = (self.tick - stamp) * 1e-9
      if key in selected or not (0 <= age <= .10 and 0 <= overlap <= 2.2 and .5 < lead_speed < speed):
        continue
      gap = distance + relative * age
      eta = max(0., overlap - age)
      stopped = equivalence(lead_speed)
      if not 0 < gap + relative * eta < safe_distance - stopped:
        continue
      identity = (key, uid)
      start = starts[identity] = self.starts.get(identity, stamp)
      # Advance the ramp with independent scans, never repeated planner calls.
      ramp = min(1., (.05 + (stamp - start) * 1e-9) / .35)
      free = speed * times + safe_distance
      free += (1. - ramp) * np.maximum(0., old - free)
      weight = np.clip(times - eta, 0., 1.) * np.clip((2.3 - eta) / 1.6, .1, 1.) * ramp
      projected = gap + times * lead_speed + stopped
      candidate = projected + (1. - weight) * np.maximum(0., free - projected)
      extra = np.minimum(extra, np.where(times >= eta, candidate, old))
    self.starts = starts
    self.applied = bool(extra is not old and np.isfinite(extra).all() and (extra < old - 1e-8).any())
    return np.column_stack((obstacles, extra)) if self.applied else obstacles
