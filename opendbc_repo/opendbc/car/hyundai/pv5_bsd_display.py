"""Early PV5 BSD evidence for display only, bounded by the OEM reference."""
import math
import time

from openpilot.common.pv5_bsd_display import EARLY_MAX_AGE_NS
from opendbc.car.hyundai.pv5_rear_gap import REAR_INPUT_MAX_AGE_NS

MIRROR_MSG = "PV5_BSD_EVENT_MIRROR"
MIRROR_ADDR = 0x328
OEM_MAX_AGE_NS = 110_000_000
MIRROR_MAX_AGE_NS = 650_000_000


class EarlyBsdDisplay:
  def __init__(self):
    self.mirror = None
    self.ends = [0, 0]
    self.last_now = 0

  def update(self, parser, oem_stamp, oem_mask, now, mono_now):
    if (parser.bus != 0 or parser.bus_timeout or now < self.last_now or
        not 0 < oem_stamp <= now or now - oem_stamp > OEM_MAX_AGE_NS):
      self.__init__()
      return 0, 0
    self.last_now = now

    frames = parser.vl_all[MIRROR_ADDR].get("EVENT_COUNTER", ())
    state = parser.message_states[MIRROR_ADDR]
    stamp = parser.ts_nanos[MIRROR_ADDR]["EVENT_COUNTER"]
    if (len(frames) > 1 or state.last_invalid_nanos >= stamp or not 0 < stamp <= now
        or now - stamp > MIRROR_MAX_AGE_NS or len(parser.dat.get(MIRROR_ADDR, b"")) != 32):
      self.mirror = None
      self.ends[:] = (0, 0)
      return 0, 0

    if frames:
      data = parser.dat[MIRROR_ADDR]
      mask = (data[3] & 1) | ((data[3] >> 1) & 2)
      previous = self.mirror
      self.mirror = stamp, data[2], mask
      if previous is None or not 0 < stamp - previous[0] <= MIRROR_MAX_AGE_NS:
        self.ends[:] = (0, 0)
      else:
        step = (data[2] - previous[1]) & 255
        if step not in (0, 1) or (step == 0 and mask != previous[2]):
          self.ends[:] = (0, 0)
        elif step == 1 and 0 < stamp - oem_stamp <= OEM_MAX_AGE_NS:
          rising = mask & ~previous[2] & ~oem_mask
          for i, bit in enumerate((1, 2)):
            if rising & bit:
              self.ends[i] = stamp + EARLY_MAX_AGE_NS

    mask = self.mirror[2] if self.mirror is not None else 0
    for i, bit in enumerate((1, 2)):
      if not mask & bit or oem_mask & bit or now >= self.ends[i]:
        self.ends[i] = 0
    # Convert the CAN BOOTTIME lifetime to the source CarState clock; no
    # receiver may use the sender's absolute time as its own local clock.
    return tuple(mono_now + min(end, oem_stamp + OEM_MAX_AGE_NS) - now if end else 0 for end in self.ends)

  def publish(self, parser, ret):
    if not ret.pv5OemBlindspotValid:
      self.__init__()
      return
    mono_now = time.monotonic_ns()
    now = time.clock_gettime_ns(time.CLOCK_BOOTTIME) if hasattr(time, "CLOCK_BOOTTIME") else mono_now
    mask = int(ret.pv5OemBlindspotLeft) | (int(ret.pv5OemBlindspotRight) << 1)
    ret.pv5HudBsdLeftUntil, ret.pv5HudBsdRightUntil = self.update(parser, ret.pv5OemBlindspotMonoTime, mask, now, mono_now)


def side_object_mask(parser, now, accepted_stamp, drive_valid, speed):
  # Called with the stamp just validated by pv5_oem_bsd_inputs on this parser.
  # The same 0x1BA frame carries separate presence bits 128 and 130.
  if (not drive_valid or not 0. <= speed <= 1.5 or not math.isfinite(speed)
      or parser.bus != 0 or not 0 < accepted_stamp <= now or now - accepted_stamp >= REAR_INPUT_MAX_AGE_NS):
    return 0
  data = parser.dat[0x1BA]
  return (data[16] & 1) | ((data[16] & 4) >> 1)
