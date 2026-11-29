from types import SimpleNamespace

import pytest

from openpilot.cereal import log
from openpilot.common.pv5_lane_display import pv5_lane_display_codes


class Source(dict):
  pass


@pytest.fixture
def source():
  model = log.ModelDataV2.new_message()
  model.meta.pv5LaneColorLeft, model.meta.pv5LaneColorRight = 3, 2
  model.meta.pv5LaneColorMonoTime = 4_900_000_000
  sm = Source(carParams=SimpleNamespace(carFingerprint="KIA_PV5", notCar=False), modelV2=model)
  sm.valid = sm.alive = {"carParams": True, "modelV2": True}
  sm.logMonoTime = {"modelV2": 1_000_000_000}
  # Jetson normalized event time and Comma camera SOF have different origins.
  sm.source_boot_offset_ns = 4_000_000_000
  return sm


@pytest.mark.parametrize("delay, expected", [
  (0, (21, 10)), (150_000_000, (21, 10)), (150_000_001, (-1, -1)), (250_000_001, ()), (-1, ()),
])
def test_independent_geometry_and_paint_expiry(source, delay, expected):
  assert pv5_lane_display_codes(source, now_ns=1_000_000_000 + delay) == expected


@pytest.mark.parametrize("kind, code", list(enumerate((-1, 11, 10, 21, 20, 11, 21, 20, -1, 12, 12))))
def test_author_classes_use_existing_one_polyline_per_side(source, kind, code):
  source["modelV2"].meta.pv5LaneColorLeft = kind
  assert pv5_lane_display_codes(source, now_ns=1_000_000_000) == (code, 10)


def test_unknown_paint_retains_geometry_but_stale_model_hides_it(source):
  source.source_boot_offset_ns = None
  assert pv5_lane_display_codes(source, now_ns=1_000_000_000) == (-1, -1)
  source.valid["modelV2"] = False
  assert pv5_lane_display_codes(source, now_ns=1_000_000_000) == ()
  source["carParams"].notCar = True
  assert pv5_lane_display_codes(source, now_ns=1_000_000_000) is None
