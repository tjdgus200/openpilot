"""Receive-only convenience observations in the existing real PV5 CAN batch."""
from binascii import crc_hqx
import struct


class ConvenienceSignals:
  def __init__(self):
    self.reset()

  def reset(self):
    self._last = {}
    self._lead = None
    self._position = None
    self._tow = None

  def observe(self, address, data, stamp):
    # The two physical buses are selected at the call site. Captured 0x206
    # counters advance by two at 5 Hz. The 100 Hz camera increments by one.
    nav = address == 0x206
    size, step, xor, ttl = (32, 2, 0x9F5B, 450_000_000) if nav else (16, 1, 0x041D, 60_000_000)
    previous = self._last.pop(address, None)
    if nav:
      self._position = None
    else:
      self._lead = None
    if (stamp <= 0 or len(data) != size or
        (crc_hqx(data[2:] + address.to_bytes(2, 'little'), 0) ^ xor) != int.from_bytes(data[:2], 'little')):
      if nav:
        self._tow = None
      return
    self._last[address] = (data[2], stamp)
    coherent = previous and 0 < stamp - previous[1] <= ttl and (data[2] - previous[0]) % 256 == step
    if not nav:
      if coherent:
        self._lead = (stamp, bool(data[6] & 1))
      return

    tow = int.from_bytes(data[3:7], 'little')
    if not 0 <= tow < 604800000:
      self._tow = None
      return
    if not coherent or self._tow is None:
      self._tow = (tow, stamp)
      return
    # TOW runs slower than position updates. Do not renew it on duplicate packets.
    delta = (tow - self._tow[0]) % 604800000
    if delta:
      self._tow = (tow, stamp)
      if delta > 4000:
        return
    elif stamp - self._tow[1] > 3_000_000_000:
      return
    lat, lon, angle, speed = struct.unpack_from('<iiHh', data, 16)
    lat, lon, angle = lat * (180 / 2**31), lon * (180 / 2**31), angle & 511
    if (abs(lat) <= 85.05112878 and abs(lon) < 180 and (lat or lon) and angle < 360 and 0 <= speed <= 9000):
      self._position = dict(stamp=stamp, latitude=lat, longitude=lon, heading=angle, speed=speed * .01, ageHint=data[9] >> 1)

  def publish(self, now, car):
    if not getattr(car, 'canValid', False) or getattr(car, 'canTimeout', False):
      self.reset()
      return
    if self._lead and 0 <= now - self._lead[0] <= 60_000_000:
      car.pv5LeadDepartureMonoTime, car.pv5LeadDepartureActive = self._lead
    if self._position and 0 <= now - self._position['stamp'] <= 450_000_000:
      p = self._position
      valid = p['ageHint'] < 60 and str(car.gearShifter) != 'reverse'
      car.vehicleGps = dict(available=True, valid=valid, pv5Can206=True, sampleMonoTime=p['stamp'],
                            latitude=p['latitude'], longitude=p['longitude'], headingDeg=p['heading'],
                            headingValid=valid, speed=p['speed'], ageHint=p['ageHint'])
