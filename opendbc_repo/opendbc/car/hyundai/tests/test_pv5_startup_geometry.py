from binascii import crc_hqx
from types import SimpleNamespace

import pytest

from opendbc.car import structs
from opendbc.car.hyundai.pv5_oem_navi import OEM_LANE_GEOMETRY_ADDRESS, Pv5OemNavi


def lane_packet(counter=0, *, left=-350, right=350, lq=3, rq=3, lcurve=100, rcurve=-100):
  word = 0
  for base, curve_start, pos, quality, curve in (
      (24, 64, left, lq, lcurve), (96, 128, right, rq, rcurve)):
    word |= (quality & 7) << base
    word |= (pos & 0x3FFF) << (base + 5)
    word |= (curve & 0xFFFF) << curve_start
  raw = bytearray(word.to_bytes(32, 'little'))
  raw[2] = counter & 0xFF
  crc = crc_hqx(raw[2:] + OEM_LANE_GEOMETRY_ADDRESS.to_bytes(2, 'little'), 0) ^ 0x9F5B
  raw[:2] = crc.to_bytes(2, 'little')
  return OEM_LANE_GEOMETRY_ADDRESS, bytes(raw), 2


@pytest.fixture
def reader():
  obj = Pv5OemNavi()
  def read(ms, *frames, ret=None):
    result = ret or structs.CarState.new_message()
    obj.update([(int(ms * 1e6), frames)], SimpleNamespace(bus=0), result)
    return result
  return read


def test_publishes_signed_geometry_after_two_contiguous_observations(reader):
  assert reader(1000, lane_packet(255)).pv5OemLaneGeometry.monoTime == 0
  result = reader(1050, lane_packet(0))
  geometry = result.pv5OemLaneGeometry
  assert geometry.monoTime == 1_050_000_000
  assert geometry.left.quality == geometry.right.quality == 3
  assert geometry.left.position == pytest.approx(-350 * .0039625)
  assert geometry.right.position == pytest.approx(350 * .0039625)


@pytest.mark.parametrize('bad', [
  lane_packet(1, lq=2), lane_packet(1, rq=4),
  lane_packet(1, left=-511), lane_packet(1, right=511),
  lane_packet(1, lcurve=32767), lane_packet(1, rcurve=-32768),
  lane_packet(1, left=300, right=-300),
])
def test_invalid_geometry_does_not_publish(reader, bad):
  reader(1000, lane_packet(0))
  result = reader(1050, bad)
  assert result.pv5OemLaneGeometry.monoTime == 0


@pytest.mark.parametrize('gap,counter', [(101, 1), (50, 2)])
def test_requires_contiguous_counter_and_at_most_100ms_gap(reader, gap, counter):
  reader(1000, lane_packet(0))
  result = reader(1000 + gap, lane_packet(counter))
  assert result.pv5OemLaneGeometry.monoTime == 0


def test_bus_checksum_length_and_expiry(reader):
  first = lane_packet(1)
  reader(1000, lane_packet(0))
  addr, data, bus = first
  assert reader(1050, (addr, data[:-1], bus)).pv5OemLaneGeometry.monoTime == 0
  assert reader(1060, (addr, data, 1)).pv5OemLaneGeometry.monoTime == 0
  corrupted = bytearray(data)
  corrupted[-1] ^= 1
  assert reader(1070, (addr, bytes(corrupted), bus)).pv5OemLaneGeometry.monoTime == 0
  reader(1100, lane_packet(1))
  assert reader(1150, lane_packet(2)).pv5OemLaneGeometry.monoTime == 1_150_000_000
  assert reader(1351).pv5OemLaneGeometry.monoTime == 0


def test_old_test_mock_without_schema_field_is_safe(reader):
  mock = SimpleNamespace(canValid=True, canTimeout=False)
  assert reader(1000, lane_packet(0), ret=mock) is mock
  assert reader(1050, lane_packet(1), ret=mock) is mock
