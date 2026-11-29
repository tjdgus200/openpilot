"""Display pattern of the two ego-lane boundaries from the PV5 OEM camera."""

# The standalone HUD ships without the vehicle CAN parser.
DISPLAY_MAX_AGE_NS = 250_000_000


def pv5_oem_lane_codes(car_state, source_now_ns):
  """Read a display observation in the publishing comma's monotonic clock."""
  marking = getattr(car_state, 'pv5LaneMarking', None)
  stamp = getattr(marking, 'displayMonoTime', 0)
  if (not stamp or source_now_ns is None or not car_state.canValid or car_state.canTimeout
      or not 0 <= source_now_ns - stamp <= DISPLAY_MAX_AGE_NS):
    return -1, -1
  left, right = marking.leftDisplayCode, marking.rightDisplayCode
  return (left if left in (0, 1) else -1, right if right in (0, 1) else -1)
