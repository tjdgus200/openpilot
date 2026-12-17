"""Fresh BSD stays visible; same-side turn requests flash independently of FPS."""
import math
import time

from hud_protocol import LDW_MAX_AGE_NS, SIDE_MAX_AGE_NS
from openpilot.common.pv5_lane_departure_alert import OEM_LDW_MAX_AGE_NS

EARLY_MAX_AGE_NS = 65_000_000  # Existing carState publisher's early-BSD wire deadline.

GRADIENT_ALPHA = 96


def flashing_sides(warnings, signals):
  return tuple(active is True and signal is True for active, signal in zip(warnings, signals, strict=True))


class WarningBrightness:
  """Boost throughout a warning, then use auto until the setting is changed."""
  def __init__(self):
    self.setting = None
    self.auto_after_warning = False

  def update(self, setting, warnings, signals):
    if setting != self.setting:
      self.setting = setting
      self.auto_after_warning = False
    if any(flashing_sides(warnings, signals)):
      self.auto_after_warning = True
      return 100
    return 0 if self.auto_after_warning else setting


class WarningPulse:
  """200ms on / 200ms off, preserving 2.5Hz at every admitted output rate."""
  def __init__(self):
    self.flashing = (False, False)
    self.alpha = (0, 0)
    self.phase = (0, 0)
    self.started = (None, None)

  def update(self, warnings, signals, now=None):
    now = time.monotonic() if now is None else now
    flashing = flashing_sides(warnings, signals)
    self.started = tuple(now if flash and (not previous or start is None or now < start) else start if flash else None
                         for flash, previous, start in zip(flashing, self.flashing, self.started, strict=True))
    self.phase = tuple(int(((now - start) % .4) * 10 + 1e-8) % 4 if start is not None else 0
                       for start in self.started)
    self.alpha = tuple(0 if not active else 255 if not flash or phase < 2 else 0
                       for active, flash, phase in zip(warnings, flashing, self.phase, strict=True))
    self.flashing = flashing
    return self.alpha


def _service_ages(snapshot, now, service, max_age):
  if snapshot is None:
    return None
  try:
    received, record = snapshot
    sent = record['sent']
    source_received = record['received'][service]
    if (not all(isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)
                for v in (now, received, sent, source_received))
        or record['valid'].get(service) is not True
        or record['alive'].get(service) is not True):
      return None
    ages = now - received, sent - source_received
    return ages if all(0 <= age <= max_age for age in ages) and sum(ages) <= max_age else None
  except (KeyError, TypeError, ValueError, AttributeError, OverflowError):
    return None


def warning_sides(state, snapshot, now, *, include_early=False):
  ages = _service_ages(snapshot, now, 'carState', .3)
  if ages is None:
    return False, False
  try:
    # carState already retains OEM BSD and ORs fresh optional ONNX results.
    # Neither a turn signal nor an available ONNX service gates this display.
    original = (state.left_blindspot is True, state.right_blindspot is True)
    early = snapshot[1].get('pv5_early_bsd_ns')
    if not include_early or not isinstance(early, (list, tuple)) or len(early) != 2:
      return original
    # The sender already charged source age. Account for time since receive
    # independently; source and Jetson clocks have different epochs.
    elapsed = round(ages[0] * 1e9)
    return tuple(active or (type(remaining) is int and elapsed < remaining <= EARLY_MAX_AGE_NS)
                 for active, remaining in zip(original, early, strict=True))
  except (KeyError, TypeError, ValueError, AttributeError, OverflowError):
    return False, False


def lane_departure_sides(snapshot, now):
  ages = _service_ages(snapshot, now, 'carState', .3)
  if ages is None:
    return False, False
  warning = snapshot[1].get('pv5_ldw')
  if not isinstance(warning, (list, tuple)) or len(warning) != 2:
    return False, False
  sides, remaining_ns = warning
  if (type(sides) is not int or sides not in (1, 2, 3) or type(remaining_ns) is not int
      or not round(ages[0] * 1e9) < remaining_ns <= LDW_MAX_AGE_NS):
    return False, False
  return bool(sides & 1), bool(sides & 2)


def lane_departure_critical_fresh(snapshot, now):
  ages = _service_ages(snapshot, now, 'selfdriveState', OEM_LDW_MAX_AGE_NS / 1e9)
  if ages is None:
    return False
  remaining = snapshot[1].get('pv5_ldw_critical_ns')
  return type(remaining) is int and round(ages[0] * 1e9) < remaining <= OEM_LDW_MAX_AGE_NS


def side_object_mask(snapshot, now):
  if not isinstance(snapshot, (tuple, list)) or len(snapshot) != 2 or not isinstance(snapshot[1], dict):
    return 0
  hint = snapshot[1].get('pv5_side_object')
  if not isinstance(hint, (list, tuple)) or len(hint) != 2:
    return 0
  mask, ttl = hint
  ages = _service_ages(snapshot, now, 'carState', .15)
  if (ages is None or type(mask) is not int or mask not in (1, 2, 3) or type(ttl) is not int
      or not round(ages[0] * 1e9) < ttl <= SIDE_MAX_AGE_NS):
    return 0
  return mask
