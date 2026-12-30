from datetime import datetime, timezone
import time
from unittest.mock import Mock
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import pytest

from opendbc.can import CANPacker
from opendbc.car import Bus, structs
from opendbc.car.hyundai import pv5_carstate
from opendbc.car.hyundai.interface import CarInterface
from opendbc.car.hyundai.values import CAR, HyundaiFlags


CLOCK = dict(YEAR=26, MONTH=12, DATE=30, HOURS=7, MINUTES=4, SECONDS=12)


@pytest.fixture
def make_clock(monkeypatch):
  params = Mock()
  params.get_int.return_value = 0
  params.get_bool.side_effect = lambda key: key == "ControlsReady"
  params.get.return_value = "{0: {1264: 8}, 1: {1264: 8}, 2: {1264: 8}}"
  monkeypatch.setattr(pv5_carstate, "Params", lambda: params)

  def make(*, missing_zone=None):
    def load_zone(name):
      if name == missing_zone:
        raise ZoneInfoNotFoundError(name)
      return ZoneInfo(name)

    monkeypatch.setattr(pv5_carstate, "ZoneInfo", load_zone)
    cp = structs.CarParams(carFingerprint=CAR.KIA_PV5, brand="hyundai",
                          flags=int(HyundaiFlags.CANFD | HyundaiFlags.EV | HyundaiFlags.CANFD_CAMERA_SCC |
                                    HyundaiFlags.CANFD_ALT_BUTTONS), safetyConfigs=[{}])
    ci = CarInterface.__new__(CarInterface)
    ci.CP, ci.CS = cp, pv5_carstate.CarState(cp)
    ci.can_parsers = ci.CS.get_can_parsers(cp)
    ci.v_ego_cluster_seen = False
    ci.CS.controls_ready_count = 122
    pt = ci.can_parsers[Bus.pt]
    packer = CANPacker("hyundai_canfd_generated")
    start = time.monotonic_ns()
    counter = 0

    def receive(country, **fields):
      nonlocal counter
      counter += 1
      hda = packer.make_can_msg(pv5_carstate.CANFD_HDA_INFO_MSG, pt.bus,
                                {"CountryCode": country})
      frames = [hda, packer.make_can_msg("LOCAL_TIME", pt.bus, CLOCK | fields)]
      return ci.update([(start + counter * 20_000_000, frames)]).datetime

    return receive

  return make


def utc_ms(month, day, hour):
  return int(datetime(2026, month, day, hour, 4, 12, tzinfo=timezone.utc).timestamp() * 1000)


@pytest.mark.parametrize("unknown", [0, 1023])
def test_unknown_country_waits_then_latches_korean_zone(make_clock, monkeypatch, unknown):
  receive = make_clock()

  load_zone = Mock(wraps=ZoneInfo)
  monkeypatch.setattr(pv5_carstate, "ZoneInfo", load_zone)
  assert receive(unknown) == 0  # The existing first read registers the LOCAL_TIME parser.
  assert receive(unknown) == 0
  assert receive(410) == utc_ms(12, 29, 22)
  assert receive(unknown) == utc_ms(12, 29, 22)
  assert receive(410, MONTH=0) == 0
  assert receive(410) == utc_ms(12, 29, 22)
  load_zone.assert_not_called()


def test_unmapped_country_uses_utc_without_latching(make_clock):
  receive = make_clock()
  assert receive(999) == 0
  assert receive(999) == utc_ms(12, 30, 7)
  assert receive(410) == utc_ms(12, 29, 22)


def test_missing_zone_waits_then_uses_new_york_standard_and_daylight_time(make_clock):
  receive = make_clock(missing_zone="Asia/Seoul")
  assert receive(410) == 0
  assert receive(410) == 0
  assert receive(840) == utc_ms(12, 30, 12)
  assert receive(840, MONTH=7) == utc_ms(7, 30, 11)
