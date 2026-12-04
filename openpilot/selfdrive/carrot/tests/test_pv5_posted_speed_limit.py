from dataclasses import replace
from types import SimpleNamespace

import pytest

from openpilot.selfdrive.carrot.carrot_navi_control import parse_carrot_navi_control
from openpilot.selfdrive.carrot.pv5_posted_speed_limit import (
  NO_POSTED_SPEED_LIMIT, POSTED_SPEED_LIMIT_TTL_NS, current_posted_speed_limit_kph,
  legacy_posted_speed_limit_kph, select_posted_speed_limit,
)


RECEIVED_NS = 10_000_000_000


class SubMaster(dict):
  alive = {"carrotMan": True}
  valid = {"carrotMan": True}
  seen = {"carrotMan": True}
  recv_time = {"carrotMan": RECEIVED_NS * 1e-9}


@pytest.mark.parametrize(("raw", "expected"), [(10, 10), (120, 120), ("820", 80), (1120, 110), (2020, 200), (30.0, 30)])
def test_legacy_posted_limit_uses_actual_road_value(raw, expected):
  assert legacy_posted_speed_limit_kph(raw) == expected


@pytest.mark.parametrize("raw", [None, 0, 9, -30, float("inf"), float("nan"), True, {}, "unknown", 60.9, 211, 2030, 255])
def test_legacy_disallows_fallback_and_malformed_values(raw):
  assert legacy_posted_speed_limit_kph(raw) is None


def test_typed_posted_limit_excludes_camera_section_and_ahead():
  navi = parse_carrot_navi_control({
    "schemaVersion": 1, "connected": True, "sessionId": "test",
    "vehicle": {"meta": {"present": True, "receivedMonoTimeNanos": RECEIVED_NS},
                "latitude": 37.0, "longitude": 126.0, "virtualGps": False},
    "speed": {"meta": {"present": True, "receivedMonoTimeNanos": RECEIVED_NS + 1},
              "roadLimitValid": True, "roadLimitKph": 80,
              "sdiPresent": True, "sdiSpeedLimitKph": 50,
              "sectionPresent": True, "sectionActive": True, "sectionSpeedLimitKph": 60},
    "guidanceNext": {"meta": {"present": True}, "roadLimitKph": 60},
  })
  legacy = (50, RECEIVED_NS)
  assert select_posted_speed_limit(navi, legacy, RECEIVED_NS + 1) == (80, RECEIVED_NS)
  assert select_posted_speed_limit(navi, legacy, RECEIVED_NS) == NO_POSTED_SPEED_LIMIT
  assert select_posted_speed_limit(navi, legacy, RECEIVED_NS + POSTED_SPEED_LIMIT_TTL_NS) == NO_POSTED_SPEED_LIMIT
  rejected = (
    replace(navi, off_route=True),
    replace(navi, speed=replace(navi.speed, road_limit_kph=None)),
    replace(navi, speed=replace(navi.speed, received_mono_time_ns=0)),
    replace(navi, vehicle=replace(navi.vehicle, virtual_gps=True)),
    replace(navi, vehicle=replace(navi.vehicle, present=False)),
    replace(navi, vehicle=replace(navi.vehicle, received_mono_time_ns=0)),
  )
  for invalid_navi in rejected:
    assert select_posted_speed_limit(invalid_navi, legacy, RECEIVED_NS + 1) == NO_POSTED_SPEED_LIMIT


def test_legacy_receipt_expires_at_exact_ttl_without_heartbeat_renewal():
  assert select_posted_speed_limit(None, (70, RECEIVED_NS), RECEIVED_NS) == (70, RECEIVED_NS)
  assert select_posted_speed_limit(None, (70, RECEIVED_NS), RECEIVED_NS + POSTED_SPEED_LIMIT_TTL_NS) == NO_POSTED_SPEED_LIMIT


def test_consumer_checks_both_road_data_and_carrotman_delivery():
  old = SubMaster(carrotMan=SimpleNamespace(nRoadLimitSpeed=30, xSpdLimit=50,
                                          desiredSpeed=60, decelCameraTargetKph=45))
  assert current_posted_speed_limit_kph(old, RECEIVED_NS) is None
  fresh = SubMaster(carrotMan=SimpleNamespace(postedSpeedLimitKph=80, postedSpeedLimitMonoTime=RECEIVED_NS))
  assert current_posted_speed_limit_kph(fresh, RECEIVED_NS - 1) is None
  assert current_posted_speed_limit_kph(fresh, RECEIVED_NS) == 80
  assert current_posted_speed_limit_kph(fresh, RECEIVED_NS + 1_000_000_001) is None
  fresh.recv_time = {"carrotMan": (RECEIVED_NS + 2_900_000_000) * 1e-9}
  assert current_posted_speed_limit_kph(fresh, RECEIVED_NS + POSTED_SPEED_LIMIT_TTL_NS - 1) == 80
  assert current_posted_speed_limit_kph(fresh, RECEIVED_NS + POSTED_SPEED_LIMIT_TTL_NS) is None
  fresh.recv_time = SubMaster.recv_time
  fresh.seen = {"carrotMan": False}
  assert current_posted_speed_limit_kph(fresh, RECEIVED_NS) is None
  fresh.seen = {"carrotMan": True}
  fresh.alive = {"carrotMan": False}
  assert current_posted_speed_limit_kph(fresh, RECEIVED_NS) is None
  fresh.alive = {"carrotMan": True}
  fresh.valid = {"carrotMan": False}
  assert current_posted_speed_limit_kph(fresh, RECEIVED_NS) is None
