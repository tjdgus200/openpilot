"""Receive-only PV5 park and stop display, using the existing HUD CAN reader."""
from binascii import crc_hqx
import math


WHEEL_ADDRESS = 0x0A0
GRADE_ADDRESS = 0x2C0
STOP_ADDRESSES = frozenset((WHEEL_ADDRESS, GRADE_ADDRESS))
WHEEL_CRC_ADDRESS = WHEEL_ADDRESS.to_bytes(2, 'little')
GRADE_CRC_ADDRESS = GRADE_ADDRESS.to_bytes(2, 'little')
STATE_TTL = .30
WHEEL_TTL = .25
GRADE_TTL = .60
MAX_WHEEL_GAP = .05
MAX_GRADE_GAP = .40
MAX_DISTANCE_CM = 9999


def stop_state(sm, now):
  """Return (park, zero speed, expiry) from the actual unrounded vehicle state."""
  cp = sm['carParams']
  if (getattr(cp, 'carFingerprint', None) != 'KIA_PV5'
      or getattr(cp, 'notCar', True) is not False or not getattr(sm, 'valid', {}).get('carParams')):
    return None
  if not (sm.valid.get('carState') and getattr(sm, 'alive', {}).get('carState')):
    return None
  stamp = sm.logMonoTime.get('carState', 0) / 1e9
  seen = sm.recv_time.get('carState', 0.)
  if not (0 < stamp <= now and 0 < seen <= now and now - min(stamp, seen) < STATE_TTL):
    return None
  cs = sm['carState']
  gear = str(getattr(cs, 'gearShifter', 'unknown'))
  speed = getattr(cs, 'vEgoRaw', None)
  if (not getattr(cs, 'canValid', False) or getattr(cs, 'canTimeout', True) or gear == 'unknown'
      or type(speed) not in (float, int) or not 0 <= speed < math.inf):
    return None
  return gear == 'park', getattr(cs, 'standstill', False) and speed == 0, min(stamp, seen) + STATE_TTL


class StopMotion:
  """A wheel-stream gap loses the stop total until a verified departure."""
  def __init__(self):
    self.reset()

  def reset(self):
    self.active = False
    self.park = False
    self.state_deadline = 0.
    self.admitted = 0.
    self.event_stamp = 0.
    self.grade = None
    self.last_grade = None
    self._reset_wheels()

  def _reset_wheels(self):
    self.broken = False
    self.last_wheel = None
    self.distance = None
    self.wheel_moving = False
    self.pulses = [0, 0, 0, 0]

  def _interrupt_wheels(self):
    self.broken = True
    self.distance = None

  def configure(self, state, now):
    if state is None:
      if self.active:
        self._interrupt_wheels()
      self.active = False
      self.grade = self.last_grade = None
      return
    park, zero, deadline = state
    if not (park or zero):
      self.reset()
      return
    if not self.active:
      self.admitted = now
    elif now >= self.state_deadline:
      self._interrupt_wheels()
    self.active, self.park, self.state_deadline = True, park, deadline

  def accept_event(self, stamp, now, valid):
    if not self.active or stamp < self.admitted:
      return False
    if not valid or stamp < self.event_stamp or not 0 <= now - stamp < WHEEL_TTL:
      self._interrupt_wheels()
      self.grade = self.last_grade = None
      return False
    self.event_stamp = stamp
    return True

  def feed(self, address, data, stamp):
    if address == WHEEL_ADDRESS:
      self._wheel(data, stamp)
    elif address == GRADE_ADDRESS:
      self._grade(data, stamp)

  def _wheel(self, data, stamp):
    if (len(data) != 24 or 255 in data[3:7]
        or int.from_bytes(data[:2], 'little') != (crc_hqx(data[2:] + WHEEL_CRC_ADDRESS, 0) ^ 0x819D)):
      self._interrupt_wheels()
      return
    # Revoke a stop if the raw stream saw the vehicle leave zero between
    # carState snapshots. Park remains eligible regardless of indicated speed.
    if not self.park and any(data[8:16]):
      self._reset_wheels()
      self.wheel_moving = True
      return
    self.wheel_moving = False
    previous = self.last_wheel
    counts = data[3:7]
    self.last_wheel = data[2], stamp, counts
    if self.broken or previous is None:
      return
    counter, previous_stamp, previous_counts = previous
    if (data[2] - counter) % 256 != 1 or not 0 <= stamp - previous_stamp <= MAX_WHEEL_GAP:
      self._interrupt_wheels()
      return

    deltas = [(count - old) % 255 for count, old in zip(counts, previous_counts, strict=True)]
    # One tick per 100 Hz frame covers micro-roll. Isolated large wheel jumps
    # and their corrections are ignored. Multiple implausible wheels lose the
    # measurement. Use the lower middle cumulative value so one (or two)
    # isolated positive pulses cannot create vehicle travel.
    if sum(delta > 1 for delta in deltas) > 1:
      self._interrupt_wheels()
      return
    if not any(delta == 1 for delta in deltas):
      if self.distance is None:
        self.distance = 0
      return
    for wheel, delta in enumerate(deltas):
      if delta == 1:
        self.pulses[wheel] += 1
    distances = sorted(count * (2.19 if wheel < 2 else 2.20) for wheel, count in enumerate(self.pulses))
    self.distance = min(round(distances[1]), MAX_DISTANCE_CM)

  def _grade(self, data, stamp):
    if (len(data) != 32
        or int.from_bytes(data[:2], 'little') != (crc_hqx(data[2:] + GRADE_CRC_ADDRESS, 0) ^ 0x9F5B)):
      self.grade = self.last_grade = None
      return
    previous = self.last_grade
    self.last_grade = data[2], stamp
    if previous is not None and ((data[2] - previous[0]) % 256 != 1 or not 0 <= stamp - previous[1] <= MAX_GRADE_GAP):
      self.grade = None
      return
    # CAN atlas @173+8 little endian, signed, one percent/count.
    raw = ((data[21] >> 5) | (data[22] << 3)) & 0xff
    self.grade = raw - 256 if raw >= 128 else raw

  def packet(self, now):
    if not self.active or (not self.park and self.wheel_moving) or not 0 < self.state_deadline - now <= STATE_TTL:
      return None
    wheel_left = WHEEL_TTL - (now - self.last_wheel[1]) if self.last_wheel is not None else 0.
    if wheel_left <= 0 and self.last_wheel is not None:
      self._interrupt_wheels()
    grade_left = GRADE_TTL - (now - self.last_grade[1]) if self.last_grade is not None else 0.
    return age_stop_packet((self.state_deadline - now, self.distance, wheel_left, self.grade, grade_left), 0.)


def age_stop_packet(packet, elapsed):
  """Withdraw stale values independently, retaining dashes while motion is fresh."""
  if not isinstance(packet, (list, tuple)) or len(packet) != 5:
    return None
  state_left, distance, wheel_left, grade, grade_left = packet
  if type(state_left) not in (int, float) or not 0 <= elapsed < state_left <= STATE_TTL:
    return None
  if (type(distance) is not int or not 0 <= distance <= MAX_DISTANCE_CM
      or type(wheel_left) not in (int, float) or not elapsed < wheel_left <= WHEEL_TTL):
    distance, wheel_left = None, elapsed
  if (type(grade) is not int or not -128 <= grade <= 127
      or type(grade_left) not in (int, float) or not elapsed < grade_left <= GRADE_TTL):
    grade, grade_left = None, elapsed
  return state_left - elapsed, distance, wheel_left - elapsed, grade, grade_left - elapsed
