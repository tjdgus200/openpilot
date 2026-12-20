from types import SimpleNamespace

import pytest

from openpilot.common.pv5_oem_bsd import oem_bsd_remaining_ns
from opendbc.car.hyundai.rear_gap import REAR_INPUT_MAX_AGE_NS


NOW = 1_000_000_000


def car_state(**fields):
  defaults = dict(canValid=True, canTimeout=False, pv5OemBlindspotValid=True,
                  pv5OemBlindspotMonoTime=NOW, pv5OemBlindspotLeft=True, pv5OemBlindspotRight=False)
  return SimpleNamespace(**(defaults | fields))


@pytest.mark.parametrize("left,right", [(True, False), (False, True), (True, True), (False, False)])
def test_valid_oem_bsd_reports_only_the_asserted_sides(left, right):
  cs = car_state(pv5OemBlindspotLeft=left, pv5OemBlindspotRight=right)
  expires = REAR_INPUT_MAX_AGE_NS
  assert oem_bsd_remaining_ns(cs, NOW) == (int(left) * expires, int(right) * expires)
  assert oem_bsd_remaining_ns(cs, NOW + expires - 1) == (int(left), int(right))
  assert oem_bsd_remaining_ns(cs, NOW + expires) == (0, 0)


@pytest.mark.parametrize("fields", [
  {"canValid": False}, {"canTimeout": True}, {"pv5OemBlindspotValid": False},
  {"pv5OemBlindspotMonoTime": 0}, {"pv5OemBlindspotMonoTime": NOW + 1}, {"pv5OemBlindspotMonoTime": float(NOW)},
])
def test_fault_missing_or_future_oem_timestamp_is_silent(fields):
  assert oem_bsd_remaining_ns(car_state(**fields), NOW) == (0, 0)


def test_legacy_derived_and_early_mirror_bsd_are_not_oem_evidence():
  cs = SimpleNamespace(canValid=True, canTimeout=False, leftBlindspot=True, rightBlindspot=True,
                       pv5HudBsdLeftUntil=NOW + 1, pv5HudBsdRightUntil=NOW + 1)
  assert oem_bsd_remaining_ns(cs, NOW) == (0, 0)
