"""Adjacent-lane longitudinal gap policy used by Carrot and PV5 radar."""
import numpy as np


SIDE_LEAD_CLOSE_DREL = 5.0
SIDE_LEAD_MIN_GAP_BASE = 6.0
SIDE_LEAD_MIN_GAP_TIME = 0.30
SIDE_LEAD_MIN_GAP_MAX = 12.0
SIDE_LEAD_PROJECT_SEC = 1.5
SIDE_LEAD_TTC_MIN_CLOSING = 0.5
SIDE_LEAD_TTC_NEAR_MARGIN = 6.0


def side_lead_unsafe(v_ego: float, d_rel: float, v_rel: float) -> bool:
  if not 0.1 < d_rel < 160.0:
    return False
  v_ego = max(0.0, float(v_ego))

  if d_rel <= SIDE_LEAD_CLOSE_DREL:
    return True

  min_gap = float(np.clip(v_ego * SIDE_LEAD_MIN_GAP_TIME,
                          SIDE_LEAD_MIN_GAP_BASE,
                          SIDE_LEAD_MIN_GAP_MAX))

  # Slower side-lane vehicles matter most when ego is closing on them.
  closing_speed = max(0.0, -v_rel)
  if closing_speed > SIDE_LEAD_TTC_MIN_CLOSING:
    ttc = d_rel / closing_speed
    ttc_limit = float(np.interp(v_ego, [0.0, 15.0, 30.0], [2.0, 3.0, 3.5]))
    near_enough = d_rel < max(min_gap + SIDE_LEAD_TTC_NEAR_MARGIN, v_ego * 1.2)
    if near_enough and ttc < ttc_limit:
      return True

    projected_gap = d_rel + v_rel * SIDE_LEAD_PROJECT_SEC
    if projected_gap < min_gap:
      return True

  # Same-speed adjacent vehicles still need a basic speed-scaled gap.
  return d_rel < min_gap and v_rel < 1.0
