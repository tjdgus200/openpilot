"""Independent speed ceilings for native plus and native enforcement modes."""
import math

from openpilot.selfdrive.carrot.carrot_man_input import CARROT_MAN_TIMEOUT, get_fresh_carrot_man


def navigation_limit(sm, now_ns, ratio, *, enforcement_only=False, stopped_residual=False):
  """Return the profile in km/h and the corresponding acceleration ceiling in m/s²."""
  absent = 0, math.inf
  nav = get_fresh_carrot_man(sm, now_ns * 1e-9)
  if nav is None:
    return absent
  stamp = sm.logMonoTime['carrotMan']
  if not 0 < stamp <= now_ns <= stamp + int(CARROT_MAN_TIMEOUT * 1e9):
    return absent

  if enforcement_only:
    # Older publishers have no isolated camera/section data. Never substitute
    # their broader road-limit, bump or school-zone profile for this input.
    kph = getattr(nav, 'modelEnforcementKph', 0)
    decel = getattr(nav, 'modelEnforcementDecel', 0.)
  else:
    kph = getattr(nav, 'modelPlusNavKph', 0)
    decel = getattr(nav, 'modelPlusNavDecel', 0.)
  cs = sm['carState']
  # Only the selector can qualify the tiny negative filter residual with all
  # wheels at zero on the original stopped PV5 track.
  ego = 0. if stopped_residual else cs.vEgo
  if (not 0 < kph < 250 or not 0 < cs.vCruise < 255 or not kph < cs.vCruise
      or not math.isfinite(decel) or decel <= 0.
      or not math.isfinite(ego) or ego < 0. or not .5 < ratio <= 1.5):
    return absent

  target = kph * min(1., ratio) / 3.6
  # Apply the current navigation speed error over one second, bounded by
  # the same configured deceleration rate used to build the approach profile.
  return kph, max(-min(2., decel), target - ego)
