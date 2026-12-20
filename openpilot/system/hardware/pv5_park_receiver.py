"""Receive-only PV5 Park witness for the interval when card is stopped."""

from openpilot.cereal import messaging

MAX_AGE_NS = 200_000_000
MAX_EVENTS = 128
MAX_FRAMES_PER_EVENT = 512


class ParkReceiver:
  def __init__(self, cp):
    from opendbc.can.dbc import DBC as CanDbc
    from opendbc.can.parser import get_raw_value
    from opendbc.car import Bus
    from opendbc.car.hyundai.pv5_carstate import get_canfd_gear_msg
    from opendbc.car.hyundai.pv5_hyundaicanfd import CanBus
    from opendbc.car.hyundai.lane_line_time import boot_time_ns
    from opendbc.car.hyundai.values import CAR, DBC, HyundaiFlags

    self.socket = None
    self._seen = {}
    self._ready = {}
    self._signals = {}
    self._clock = boot_time_ns
    self._raw = get_raw_value
    self._last_poll = self._start = self._event_time = 0
    if (cp is None or cp.notCar or cp.brand != "hyundai" or cp.carFingerprint != CAR.KIA_PV5
        or not cp.flags & HyundaiFlags.EV or not cp.flags & HyundaiFlags.CANFD or not cp.safetyConfigs):
      return
    self.bus = CanBus(cp).ECAN
    dbc = CanDbc(DBC[cp.carFingerprint][Bus.pt])
    gear = get_canfd_gear_msg(cp)
    signals = {"ACCELERATOR": ["ACCELERATOR_PEDAL"],
               "WHEEL_SPEEDS": [f"WHEEL_SPEED_{i}" for i in range(1, 5)]}
    signals.setdefault(gear, []).append("GEAR")  # Both PV5 DBC variants encode Park as zero.
    for name, fields in signals.items():
      msg = dbc.name_to_msg[name]
      self._signals[msg.address] = (msg, [msg.sigs[key] for key in fields], 2 if name == "ACCELERATOR" else 1)

  def close(self):
    self.socket = None
    self._seen.clear()
    self._ready.clear()
    self._last_poll = self._start = self._event_time = 0

  def _frame(self, frame, stamp):
    if frame.src != self.bus or frame.address not in self._signals:
      return True
    addr = frame.address
    msg, fields, step = self._signals[addr]
    data = frame.dat
    checksum = msg.sigs["CHECKSUM"]
    if (len(data) != msg.size or checksum.calc_checksum is None
        or self._raw(data, checksum) != checksum.calc_checksum(addr, checksum, bytearray(data))):
      return False
    counter = self._raw(data, msg.sigs["COUNTER"])
    previous = self._seen.get(addr)
    self._seen[addr] = (stamp, counter)
    if any(self._raw(data, field) != 0 for field in fields):
      return False
    if previous is None:
      return True
    prev_stamp, prev_counter = previous
    if stamp - prev_stamp > MAX_AGE_NS or counter != (prev_counter + step) % 256:
      return False
    self._ready[addr] = stamp
    return True

  def parked(self) -> bool:
    if not self._signals:
      return False
    try:
      if self.socket is None:
        self._start = self._clock()
        self.socket = messaging.sub_sock("can")
      now = self._clock()
      if now < max(self._last_poll, self._start):
        self.close()
        return False
      self._last_poll = now
      for _ in range(MAX_EVENTS):
        event = messaging.recv_one_or_none(self.socket)
        if event is None:
          end = self._clock()
          if end < now:
            self.close()
            return False
          self._last_poll = end
          return (len(self._ready) == len(self._signals)
                  and all(0 <= end - stamp <= MAX_AGE_NS for stamp in self._ready.values()))
        stamp = event.logMonoTime
        now = self._clock()
        if (not event.valid or not 0 < stamp <= now or now - stamp > MAX_AGE_NS
            or stamp < max(self._event_time, self._start) or now < self._last_poll
            or len(event.can) > MAX_FRAMES_PER_EVENT):
          break
        self._last_poll = now
        self._event_time = stamp
        if not all(self._frame(frame, stamp) for frame in event.can):
          break
    except Exception:
      # IPC disconnects and malformed events revoke the entire witness.
      pass
    self.close()
    return False
