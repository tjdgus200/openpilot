"""PV5 left-positive yaw rate from the physical CAN-FD receive bus."""

from opendbc.car.hyundai.hyundaicanfd import hkg_can_fd_checksum


YAW_ADDRESS = 0x04A
YAW_BUS = 0
YAW_DLC = 32
YAW_MAX_AGE_NS = 60_000_000
YAW_MAX_ABS_DEG_S = 90.0
YAW_CONFIRM_FRAMES = 3


class Pv5YawSource:
  def __init__(self):
    self._reset()
    self._last_read_ns = 0
    self._last_update_ns = 0

  def _reset(self):
    self._timestamp_ns = 0
    self._counter = None
    self._consecutive = 0
    self._yaw_deg_s = None
    self._receipt_ns = 0
    self._age_at_receipt_ns = 0

  def update(self, can_packets, source_now_ns: int, receipt_ns: int):
    """Use BOOTTIME for live CAN event age and MONOTONIC for elapsed age."""
    if receipt_ns <= 0 or receipt_ns < self._last_update_ns:
      self._reset()
      self._last_update_ns = receipt_ns
      return
    self._last_update_ns = receipt_ns
    invalid_in_update = False
    previous_update_stamp = self._timestamp_ns
    if previous_update_stamp and not 0 <= source_now_ns - previous_update_stamp <= YAW_MAX_AGE_NS:
      self._reset()
      invalid_in_update = True
    for timestamp_ns, frames in can_packets:
      for address, data, source in frames:
        if address != YAW_ADDRESS or source != YAW_BUS:
          continue

        age_ns = source_now_ns - timestamp_ns
        if (timestamp_ns <= previous_update_stamp or not 0 <= age_ns <= YAW_MAX_AGE_NS or len(data) != YAW_DLC
            or int.from_bytes(data[:2], "little") != hkg_can_fd_checksum(address, None, data)):
          self._reset()
          invalid_in_update = True
          continue

        raw_yaw = int.from_bytes(data[8:10], "little")
        yaw_deg_s = (raw_yaw - 32768) * 0.005
        if raw_yaw in (0, 0xFFFF) or abs(yaw_deg_s) > YAW_MAX_ABS_DEG_S:
          self._reset()
          invalid_in_update = True
          continue

        counter = data[2]
        if self._counter is not None:
          elapsed_ns = timestamp_ns - self._timestamp_ns
          if elapsed_ns < 0 or counter == self._counter:
            self._reset()
            invalid_in_update = True
            continue
          if elapsed_ns > YAW_MAX_AGE_NS or counter != (self._counter + 1) % 256:
            self._reset()
            invalid_in_update = True

        self._counter = counter
        self._timestamp_ns = timestamp_ns
        self._consecutive = min(self._consecutive + 1, YAW_CONFIRM_FRAMES)
        self._yaw_deg_s = yaw_deg_s
        self._receipt_ns = receipt_ns
        self._age_at_receipt_ns = age_ns

    # A backlog containing a fault cannot restore yaw within the same tick.
    if invalid_in_update:
      self._consecutive = min(self._consecutive, 1)

  @property
  def sample_ns(self):
    """Time of the physical CAN sample expressed in the control loop's clock."""
    return self._receipt_ns - self._age_at_receipt_ns

  def read(self, now_ns: int) -> float | None:
    """Read yaw in deg/s using the receipt clock, or None on invalid input."""
    read_clock_valid = now_ns > 0 and now_ns >= self._last_read_ns
    self._last_read_ns = now_ns
    elapsed_ns = now_ns - self._receipt_ns
    if not read_clock_valid or elapsed_ns < 0 or self._age_at_receipt_ns + elapsed_ns > YAW_MAX_AGE_NS:
      self._reset()
      return None
    if self._consecutive < YAW_CONFIRM_FRAMES:
      return None
    return self._yaw_deg_s
