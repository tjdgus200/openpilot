import math
from types import SimpleNamespace

import pytest

from openpilot.selfdrive.carrot.tests.test_carrot_navi_route_bridge import _man


METERS_PER_DEGREE = 40008000 / 360


def _lonlat(point):
  return tuple(coordinate / METERS_PER_DEGREE for coordinate in point)


def _route(points):
  pytest.importorskip("shapely")
  man = _man()
  man.navi_points = [_lonlat(point) for point in points]
  man.navi_points_start_index = 0
  man.navi_points_active = man.navd_active = True
  man.carrot_serv = SimpleNamespace(
    active_carrot=2, bearing=90., nRoadLimitSpeed=45., position_source='device', position_heading_valid=True,
    autoNaviSpeedDecelRate=1.5, autoNaviSpeedCtrlEnd=7.,
  )
  man.sm = {"carState": SimpleNamespace(vEgo=20.)}
  return man


def _at(man, position, *, pv5=True):
  man.carrot_serv.vpPosPointLon, man.carrot_serv.vpPosPointLat = _lonlat(position)
  return man.carrot_navi_route(pv5=pv5)


@pytest.mark.parametrize("side", [-1., 1.])
@pytest.mark.parametrize("phase", [0., 2.5, 5., 7.5])
def test_pv5_compact_multivertex_turn_reduces_live_route_candidate(side, phase):
  points = [(0., 0.), (140., 0.)]
  heading = 0.
  for angle, length in [(38.6, 8.5), (11.1, 6.), (10.2, 26.), (24.7, 200.)]:
    heading += math.radians(angle * side)
    x, y = points[-1]
    points.append((x + length * math.cos(heading), y + length * math.sin(heading)))
  man = _route(points)
  position = (100. + phase, 0.)
  legacy = _at(man, position, pv5=False)
  compact = _at(man, position)

  assert compact[:2] == legacy[:2]
  assert compact[2] < legacy[2] - 5.


@pytest.mark.parametrize("before_turn", [10., 2.5, 0.])
def test_pv5_compact_turn_at_or_near_projection_on_short_remaining_route(before_turn):
  man = _route([(0., 0.), (80., 0.), (80., 45.)])
  position = (80. - before_turn, 0.)
  legacy = _at(man, position, pv5=False)
  compact = _at(man, position)

  assert compact[:2] == legacy[:2]
  assert legacy[2] == 300.
  assert compact[2] < 30.


def test_pv5_compact_turn_releases_on_following_straight():
  man = _route([(0., 0.), (80., 0.), (80., 70.)])
  assert _at(man, (77.5, 0.))[2] < 30.
  assert _at(man, (80., 0.))[2] < 30.
  # Rear support still contains the previous corner at this position.
  assert _at(man, (80., .1)) == _at(man, (80., .1), pv5=False)
  assert _at(man, (80., .1))[2] == 300.


@pytest.mark.parametrize(("points", "position"), [
  ([(0., 0.), (50., 0.), (50., 16.)], (49., 0.)),
  ([(0., 0.), (5., 0.), (5., 65.)], (0., 0.)),
])
def test_pv5_compact_turn_needs_actual_support_at_both_ends(points, position):
  man = _route(points)
  assert _at(man, position) == _at(man, position, pv5=False)
  assert _at(man, position)[2] == 300.


@pytest.mark.parametrize("angle", [6., 12., 20., 29.])
def test_pv5_compact_turn_keeps_mild_kink_at_existing_route_candidate(angle):
  man = _route([(0., 0.), (100., 0.), (300., 200. * math.tan(math.radians(angle)))])
  position = (60., 0.)
  assert _at(man, position) == _at(man, position, pv5=False)


@pytest.mark.parametrize(("offset", "position_source", "tightens"), [
  (0., "device", True),
  (24., "device", True),
  (26., "device", False),
  (40., "device", False),
  (0., "none", False),
])
def test_pv5_compact_turn_requires_a_matched_valid_pose(offset, position_source, tightens):
  man = _route([(0., 0.), (80., 0.), (80., 130.)])
  man.carrot_serv.position_source = position_source
  position = (60., -offset)
  legacy = _at(man, position, pv5=False)
  compact = _at(man, position)
  assert compact[:2] == legacy[:2]
  if tightens:
    assert compact[2] < legacy[2]
  else:
    assert compact[2] == legacy[2]


def test_pv5_compact_turn_cannot_raise_the_existing_route_envelope():
  points = [(0., 0.), (45., 0.)]
  heading = 0.
  for angle, length in [(35., 25.), (-35., 35.), (-60., 10.), (-35., 20.), (-90., 20.)]:
    heading += math.radians(angle)
    x, y = points[-1]
    points.append((x + length * math.cos(heading), y + length * math.sin(heading)))
  man = _route(points)
  position = (20., 0.)
  legacy = _at(man, position, pv5=False)

  # With compact targets alone, the legacy envelope's wait reset would
  # raise this ceiling from about 27 to 46 km/h.
  assert legacy[2] == pytest.approx(27.30, abs=.02)
  assert _at(man, position) == legacy


@pytest.mark.parametrize("east", [True, False])
@pytest.mark.parametrize("side", [-1., 1.])
def test_pv5_compact_turn_requires_travel_aligned_heading_in_either_direction(east, side):
  direction = 1. if east else -1.
  man = _route([(0., 0.), (direction * 80., 0.), (direction * 80., side * 130.)])
  position = (direction * 60., 0.)
  aligned = 90. if east else 270.

  man.carrot_serv.bearing = aligned
  assert _at(man, position)[2] < _at(man, position, pv5=False)[2]

  man.carrot_serv.bearing = (aligned + 180.) % 360.
  assert _at(man, position) == _at(man, position, pv5=False)

  man.carrot_serv.bearing = aligned
  man.carrot_serv.position_heading_valid = False
  assert _at(man, position) == _at(man, position, pv5=False)


@pytest.mark.parametrize("bearing", [0., 45., 90.])
def test_pv5_compact_turn_accepts_both_tangents_at_a_repeated_vertex(bearing):
  man = _route([(0., 0.), (80., 0.), (80., 0.), (80., 0.), (80., 70.)])
  man.carrot_serv.bearing = bearing
  position = (80., 0.)
  assert _at(man, position)[2] < _at(man, position, pv5=False)[2]
