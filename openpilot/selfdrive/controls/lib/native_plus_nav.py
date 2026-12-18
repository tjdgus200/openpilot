"""Navigation-only speed ceiling for the native-plus longitudinal mode."""
import math

from openpilot.selfdrive.carrot.carrot_man_input import CARROT_MAN_TIMEOUT, get_fresh_carrot_man


def navigation_limit(sm, now_ns, ratio):
  """Return the profile in km/h and the corresponding acceleration ceiling in m/s²."""
  absent = 0, math.inf
  nav = get_fresh_carrot_man(sm, now_ns * 1e-9)
  if nav is None:
    return absent
  stamp = sm.logMonoTime['carrotMan']
  if not 0 < stamp <= now_ns <= stamp + int(CARROT_MAN_TIMEOUT * 1e9):
    return absent

  kph = getattr(nav, 'modelPlusNavKph', 0)
  decel = getattr(nav, 'modelPlusNavDecel', 0.)
  cs = sm['carState']
  if (not 0 < kph < 250 or not 0 < cs.vCruise < 255 or not kph < cs.vCruise
      or not math.isfinite(decel) or decel <= 0.
      or not math.isfinite(cs.vEgo) or cs.vEgo < 0. or not .5 < ratio <= 1.5):
    return absent

  target = kph * min(1., ratio) / 3.6
  # Apply the current navigation speed error over one second, bounded by
  # the same configured deceleration rate used to build the approach profile.
  return kph, max(-min(2., decel), target - cs.vEgo)
