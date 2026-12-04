"""Read-only PV5 stationary charging evidence for display selection."""
import math
import time
from functools import cache

from openpilot.common import pv5_parked_dashcam

VOLTAGE_ADDRESS = 0x120
CURRENT_SOC_ADDRESS = 0x2FA
MAX_POWER_PAIR_GAP_S = 0.1
CAN_VOLTAGE_RANGE_V = 280, 500
CAN_CURRENT_LIMIT_DECIAMPS = 10000
CAN_POWER_TTL_NS = 500_000_000
CHARGE_DWELL_NS = 3_000_000_000
START_INPUT_KW = 1.0
HOLD_INPUT_KW = 0.1


def pack_voltage(data):
  if len(data) == 32:
    volts = int.from_bytes(data[16:18], 'little')
    if CAN_VOLTAGE_RANGE_V[0] <= volts <= CAN_VOLTAGE_RANGE_V[1]:
      return volts
  return None


def pack_current_deciamps(data):
  if len(data) == 32:
    current = int.from_bytes(data[8:10], 'little', signed=True)
    if abs(current) <= CAN_CURRENT_LIMIT_DECIAMPS:
      return current
  return None


def stationary_park(cs):
  return (str(cs.gearShifter) == 'park' and cs.canValid and not cs.canTimeout and cs.standstill
          and math.isfinite(cs.vEgo) and math.isfinite(cs.vEgoRaw)
          and abs(cs.vEgo) <= 0.1 and abs(cs.vEgoRaw) <= 0.1)


@cache
def charge_hardware_supported():
  return pv5_parked_dashcam.supported()


def charge_source_now_ns():
  # Cereal Event timestamps use CLOCK_BOOTTIME, including time spent suspended.
  return time.clock_gettime_ns(time.CLOCK_BOOTTIME) if hasattr(time, 'CLOCK_BOOTTIME') else time.monotonic_ns()


def charge_display_parked(sm, now_ns, cp):
  if (cp is None or cp.carFingerprint != 'KIA_PV5' or cp.notCar or getattr(cp, 'passive', True)
      or not charge_hardware_supported()):
    return False
  if not all(pv5_parked_dashcam.fresh(sm.valid.get(k), sm.logMonoTime.get(k, 0), now_ns)
             for k in ('carState', 'carControl', 'selfdriveState')):
    return False
  cs, control, state = sm['carState'], sm['carControl'], sm['selfdriveState']
  return (stationary_park(cs) and pv5_parked_dashcam.parked(cs, control)
          and not state.enabled and not state.active and str(state.state) == 'disabled')


def can_charge_active(cs, now_ns):
  stamp = getattr(cs, 'pv5ChargeInputMonoTime', 0)
  return stamp > 0 and 0 <= now_ns - stamp < CAN_POWER_TTL_NS


class ChargeInputObserver:
  """Detect sustained passive pack input while parked; this is not a plug sensor."""

  def __init__(self):
    self._reset()

  def _reset(self):
    self._voltage = None
    self._since = self._last_input = 0
    self._active = False

  def update(self, packets, now, parked):
    if not parked:
      self._reset()
      return 0
    for stamp, frames in packets:
      if not 0 <= now - stamp < CAN_POWER_TTL_NS:
        continue
      for address, data, bus in frames:
        if bus != 0:
          continue
        if address == VOLTAGE_ADDRESS:
          volts = pack_voltage(data)
          self._voltage = (stamp, volts) if volts is not None else None
          if self._voltage is None:
            self._since = self._last_input = 0
            self._active = False
        elif address == CURRENT_SOC_ADDRESS:
          self._observe_current(pack_current_deciamps(data), stamp)
    if self._last_input and not 0 <= now - self._last_input < CAN_POWER_TTL_NS:
      self._since = self._last_input = 0
      self._active = False
    if self._voltage is not None and not 0 <= now - self._voltage[0] < CAN_POWER_TTL_NS:
      self._voltage = None
    return self._last_input if self._active else 0

  def _observe_current(self, current, stamp):
    if self._last_input and not 0 <= stamp - self._last_input < CAN_POWER_TTL_NS:
      self._since = self._last_input = 0
      self._active = False
    threshold = HOLD_INPUT_KW if self._active else START_INPUT_KW
    if self._voltage is not None and current is not None:
      voltage_stamp, volts = self._voltage
      if 0 <= stamp - voltage_stamp <= int(MAX_POWER_PAIR_GAP_S * 1e9) and -volts * current >= int(threshold * 10000):
        self._since = self._since or voltage_stamp
        self._last_input = voltage_stamp
        self._active = voltage_stamp - self._since >= CHARGE_DWELL_NS
        return
    self._since = self._last_input = 0
    self._active = False
