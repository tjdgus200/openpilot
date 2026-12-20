"""Fresh OEM blind-spot indicators for presentation consumers."""

from opendbc.car.hyundai.lane_line_time import boot_time_ns as boot_time_ns
from opendbc.car.hyundai.pv5_rear_gap import REAR_INPUT_MAX_AGE_NS


def oem_bsd_remaining_ns(car_state, can_now_ns):
  """Return each asserted side's remaining lifetime in the sender's CAN clock."""
  if (not getattr(car_state, "pv5OemBlindspotValid", False) or
      not getattr(car_state, "canValid", False) or getattr(car_state, "canTimeout", True)):
    return 0, 0
  stamp = getattr(car_state, "pv5OemBlindspotMonoTime", 0)
  if type(stamp) is not int or not 0 < stamp <= can_now_ns:
    return 0, 0
  remaining = REAR_INPUT_MAX_AGE_NS - (can_now_ns - stamp)
  if remaining <= 0:
    return 0, 0
  left = remaining if getattr(car_state, "pv5OemBlindspotLeft", False) is True else 0
  right = remaining if getattr(car_state, "pv5OemBlindspotRight", False) is True else 0
  return left, right
