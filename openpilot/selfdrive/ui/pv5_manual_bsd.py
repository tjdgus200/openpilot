"""One PV5 OEM blind-spot advisory per indicated side."""
import math
import time

from opendbc.car.hyundai.pv5_rear_gap import REAR_INPUT_MAX_AGE_NS


def _fresh_source(now_ns, stamp):
  return stamp > 0 and 0 <= now_ns - stamp <= REAR_INPUT_MAX_AGE_NS


def _fresh_message(sm, service, now):
  return sm.valid[service] and 0 <= now - sm.recv_time[service] <= 0.3


class ManualBsd:
  def __init__(self):
    self.enabled = False
    self.gain = 0.5
    self.warned_side = 0
    self.last_indicator = -math.inf
    self.eligible = False

  def update(self, sm, now, *, can_now_ns=None):
    self.eligible = False
    if not self.enabled or self.gain <= 0 or not sm.valid['carParams']:
      self.warned_side = 0
      return False
    cp = sm['carParams']
    if cp.carFingerprint != 'KIA_PV5' or cp.notCar:
      self.warned_side = 0
      return False
    if not _fresh_message(sm, 'carState', now) or not _fresh_message(sm, 'selfdriveState', now):
      return False
    cs = sm['carState']
    if not cs.canValid or cs.canTimeout or cs.standstill or not (math.isfinite(cs.vEgo) and cs.vEgo > 0) or cs.gearShifter != 'drive':
      return False
    if now - self.last_indicator > 0.8:
      self.warned_side = 0
    if cs.leftBlinker == cs.rightBlinker:
      return False
    side = -1 if cs.leftBlinker else 1
    self.last_indicator = now
    if self.warned_side != side:
      self.warned_side = 0
    if can_now_ns is None:
      can_now_ns = time.clock_gettime_ns(time.CLOCK_BOOTTIME) if hasattr(time, 'CLOCK_BOOTTIME') else time.monotonic_ns()
    self.eligible = (cs.pv5OemBlindspotValid and _fresh_source(can_now_ns, cs.pv5OemBlindspotMonoTime)
                     and (cs.pv5OemBlindspotLeft if side == -1 else cs.pv5OemBlindspotRight))
    if not self.eligible:
      return False
    first = not self.warned_side
    # Consume a candidate under a higher-priority alert instead of queueing it.
    self.warned_side = side
    return first
