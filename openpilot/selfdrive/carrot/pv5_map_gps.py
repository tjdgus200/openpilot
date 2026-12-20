"""Shared position for PV5 navigation. Preserve original fix times across handovers."""
from dataclasses import dataclass
import math

from opendbc.car.hyundai.lane_line_time import boot_time_ns

DEVICE, VEHICLE, BLEND, UNAVAILABLE = 1, 2, 3, 4
METRES = math.pi * 6371000 / 180


@dataclass(frozen=True)
class Sample:
  lat: float
  lon: float
  bearing: float
  speed: float
  stamp: float
  cost: float  # relative selection penalty, not measured accuracy
  lifetime: float

  def project(self, now):
    # Only align short differences in measurement time, never extend the fix lifetime.
    dist = self.speed * min(.6, now - self.stamp) if self.speed > .5 else 0.
    angle = math.radians(self.bearing)
    return (self.lat + dist * math.cos(angle) / METRES,
            self.lon + dist * math.sin(angle) / (METRES * math.cos(math.radians(self.lat))))


def distance(a, b):
  return METRES * math.hypot(b[0] - a[0], (b[1] - a[1]) * math.cos(math.radians(a[0])))


class Track:
  def __init__(self):
    self.last = None
    self.run = 0
    self.stuck = 0.
    self.token = None

  def check(self, fix, now, ego, token):
    if (fix is None or not 0 < fix.stamp <= now < fix.stamp + fix.lifetime
        or not -85 <= fix.lat <= 85 or not -180 < fix.lon < 180 or not (fix.lat or fix.lon)
        or not 0 <= fix.bearing < 360 or not 0 <= fix.speed <= 90
        or not 0 < fix.cost <= 35 or (ego is not None and abs(fix.speed - ego) > max(5., ego * .35))):
      self.__init__()
      return None
    prev = self.last
    if prev and token == self.token:
      if now >= prev.stamp + prev.lifetime:
        return None
      return prev if self.run >= 2 else None
    if prev:
      dt = fix.stamp - prev.stamp
      if dt <= 0 or token < self.token:
        self.__init__()
        return None
      if dt > prev.lifetime:
        self.__init__()
      else:
        step = distance((prev.lat, prev.lon), (fix.lat, fix.lon))
        travel = (prev.speed + fix.speed) * .5 * dt
        if step > 7 + 1.7 * travel:
          # Discard a single bad measurement without making it the next anchor.
          self.run = 0
          return None
        self.stuck = self.stuck + travel if step < .05 else 0.
    self.last, self.token = fix, token
    self.run = 0 if self.stuck > 6 else min(2, self.run + 1)
    return fix if self.run >= 2 else None


class MapGPS:
  def __init__(self):
    self.device, self.vehicle = Track(), Track()
    self.winner = None
    self.last = None

  def choose(self, now, device, vehicle):
    if self.last is not None and (now < self.last[0] or now - self.last[0] > 2.):
      self.last = self.winner = None
    usable = {}
    for source, sample in ((DEVICE, device), (VEHICLE, vehicle)):
      if sample is None or not sample.stamp <= now < sample.stamp + sample.lifetime:
        continue
      pos = sample.project(now)
      if self.last is not None and distance(self.last[1], pos) > 14 + (now - self.last[0]) * (sample.speed + 5):
        continue
      usable[source] = (sample, pos, sample.cost + 4 * (now - sample.stamp))
    if not usable:
      return {'source': UNAVAILABLE}
    best = min(usable, key=lambda key: usable[key][2])
    if self.winner in usable and usable[self.winner][2] <= usable[best][2] + 1.5:
      best = self.winner
    self.winner = best
    fix, pos, cost = usable[best]
    stamp, until = fix.stamp, fix.stamp + fix.lifetime
    source = best
    if len(usable) == 2:
      other, point, penalty = usable[3 - best]
      angle = abs((other.bearing - fix.bearing + 180) % 360 - 180)
      # Never average across parallel streets, conflicting courses or a weak receiver.
      if (distance(pos, point) <= 8 and max(cost, penalty) <= 12 and max(cost, penalty) <= 3 * min(cost, penalty)
          and abs(fix.speed - other.speed) <= 3 and (fix.speed < 2 or angle <= 30)):
        w = cost**2 / (cost**2 + penalty**2)
        pos = tuple(a + w * (b - a) for a, b in zip(pos, point, strict=True))
        source = BLEND
        stamp, until = min(stamp, other.stamp), min(until, other.stamp + other.lifetime)
    self.last = now, pos
    return dict(source=source, latitude=pos[0], longitude=pos[1], bearing=fix.bearing,
                speed=fix.speed, stamp=int(stamp * 1e9), until=int(until * 1e9))

  def update(self, sm, service, now):
    car, gps = sm['carState'], sm[service]
    car_ok = (sm.alive['carState'] and sm.valid['carState'] and car.canValid and not car.canTimeout
              and 0 <= now - sm.recv_time['carState'] < .3 and 0 <= car.vEgo <= 90)
    ego = car.vEgo if car_ok else None
    device = vehicle = None
    token = stamp = 0
    if sm.alive[service] and sm.valid[service] and gps.hasFix and 0 < gps.horizontalAccuracy <= 25:
      received = sm.recv_time[service]
      token = gps.unixTimestampMillis or int(received * 1e3)
      device = Sample(gps.latitude, gps.longitude, gps.bearingDeg, gps.speed, received, max(2., gps.horizontalAccuracy), 1.6)
    if car_ok and str(car.gearShifter) != 'reverse':
      obs = car.vehicleGps
      stamp = obs.sampleMonoTime
      # Convert CAN CLOCK_BOOTTIME to Python monotonic exactly once per source stamp.
      if obs.pv5Can206 and obs.valid and obs.headingValid and stamp and obs.ageHint < 60:
        age = (boot_time_ns() - stamp) / 1e9
        if 0 <= age < .45:
          cost = 3.5 + max(0, obs.ageHint - 2) * .5
          vehicle = Sample(obs.latitude, obs.longitude, obs.headingDeg, obs.speed, now - age, cost, .45)
    return self.choose(now, self.device.check(device, now, ego, token), self.vehicle.check(vehicle, now, ego, stamp))
