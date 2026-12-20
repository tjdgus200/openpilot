from binascii import crc_hqx
from types import SimpleNamespace
import struct

import pytest

from opendbc.car import structs
from opendbc.car.hyundai.pv5_oem_navi import Pv5OemNavi


def packet(counter, *, nav=True, active=False, tow=1000, angle=60, speed=1000):
  raw = bytearray(32 if nav else 16)
  raw[2] = counter
  if nav:
    raw[3:7] = tow.to_bytes(4, 'little')
    raw[9] = 9
    struct.pack_into('<iiHh', raw, 16, 1 << 29, 1 << 30, angle, speed)
  else:
    raw[6] = int(active)
  addr, bus, xor = (518, 0, 0x9f5b) if nav else (282, 2, 0x041d)
  raw[:2] = (crc_hqx(raw[2:] + addr.to_bytes(2, 'little'), 0) ^ xor).to_bytes(2, 'little')
  return addr, bytes(raw), bus


@pytest.fixture
def read():
  observer = Pv5OemNavi()
  def process(ms, *frames, valid=True):
    result = structs.CarState.new_message()
    result.canValid = valid
    observer.update([(int(ms * 1e6), frames)], SimpleNamespace(bus=0), result)
    return result
  return process


def test_decodes_both_with_independent_expiry(read):
  assert not read(1000, packet(254)).vehicleGps.sampleMonoTime
  read(1190, packet(255, nav=False))
  car = read(1200, packet(0), packet(0, nav=False, active=True))
  assert car.pv5LeadDepartureActive and car.pv5LeadDepartureMonoTime == 1200000000
  p = car.vehicleGps
  assert p.available and p.valid and p.pv5Can206 and p.headingValid
  assert (p.sampleMonoTime, p.latitude, p.longitude, p.headingDeg, p.speed, p.ageHint) == (1200000000, 45, 90, 60, 10, 4)
  assert not read(1261).pv5LeadDepartureMonoTime
  assert read(1400).vehicleGps.sampleMonoTime == p.sampleMonoTime
  assert not read(1651).vehicleGps.sampleMonoTime


@pytest.mark.parametrize('nav', [False, True])
@pytest.mark.parametrize('fault', ['crc', 'length', 'jump', 'repeat', 'rx_copy', 'wrong_bus', 'invalid_car', 'time'])
def test_no_fault_qualifies(read, nav, fault):
  step = 2 if nav else 1
  read(500, packet(0, nav=nav))
  a, b, bus = packet({'jump': 6, 'repeat': 0}.get(fault, step), nav=nav, active=True)
  if fault == 'crc': b = b[:-1] + bytes([b[-1] ^ 1])
  if fault == 'length': b = b[:-1]
  if fault == 'rx_copy': bus += 128
  if fault == 'wrong_bus': bus = 1
  r = read(490 if fault == 'time' else 510, (a, b, bus), valid=fault != 'invalid_car')
  assert not r.vehicleGps.sampleMonoTime and not r.pv5LeadDepartureMonoTime


def test_tow_week_wrap_and_freeze(read):
  read(1000, packet(0, tow=604799000))
  assert read(1200, packet(2, tow=0)).vehicleGps.sampleMonoTime
  for i in range(2, 18):
    car = read(1000 + i * 200, packet(2 * i, tow=0))
  assert not car.vehicleGps.sampleMonoTime
  assert read(4600, packet(36, tow=1000)).vehicleGps.sampleMonoTime


@pytest.mark.parametrize('kwargs', [dict(angle=360), dict(speed=-1), dict(tow=604800000)])
def test_invalid_measurement(read, kwargs):
  read(1000, packet(0))
  assert not read(1200, packet(2, **kwargs)).vehicleGps.sampleMonoTime
