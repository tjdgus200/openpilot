from types import SimpleNamespace as NS
from pathlib import Path
import struct
from tempfile import TemporaryDirectory

import unittest  # noqa: TID251 - portable PC navigation regression
from unittest.mock import patch  # noqa: TID251

from openpilot.selfdrive.navigation.helpers import NavigationPosition
from openpilot.selfdrive.navigation.renderer import EARTH_CIRCUMFERENCE, draw_segments_reference
from openpilot.selfdrive.navigation.tests.test_rendering import make_archive, road_tile
from openpilot.selfdrive.ui.onroad import pv5_navigation_state as view
from openpilot.selfdrive.ui.onroad.pv5_navigation_basemap import CachedBasemap


NOW = 100.
SEOUL_ROUTE = [(37.4982, 127.0276), (37.4988, 127.0276), (37.4997, 127.0282), (37.5004, 127.0296)]
FIX = NavigationPosition(37.4988, 127.0276, 105., 9., NOW, NOW)


class Signals(dict):
  def __init__(self):
    super().__init__()
    self.seen = dict.fromkeys(("carrotNavi", "navInstructionCarrot", "navRoute"), False)
    self.valid = self.seen.copy()
    self.recv_time = dict.fromkeys(self.seen, 0.)

  def put(self, name, value, age=0.):
    self[name] = value
    self.seen[name] = self.valid[name] = True
    self.recv_time[name] = NOW - age


def geometry(points):
  return [NS(latitude=lat, longitude=lon) for lat, lon in points]


def meta(sequence=1, age=0., present=True):
  return NS(present=present, sequence=sequence, receivedMonoTimeNanos=int((NOW - age) * 1e9))


def naver(*, session="a", sequence=1, points=SEOUL_ROUTE, off_route=False, active=True, guidance_age=0., route_age=0.):
  return NS(connected=True, schemaVersion=1, sessionId=session,
            guidanceCurrent=NS(meta=meta(age=guidance_age), mainText="강남역 방면 우회전", roadName="", turnType=13, distanceM=180),
            route=NS(meta=meta(sequence, route_age), polyline=geometry(points)),
            navigationStatus=NS(meta=meta(), offRoute=off_route, guidanceActive=active, routePresent=bool(points)))


class TestNavigationDisplay(unittest.TestCase):
  def setUp(self):
    self.signals = Signals()
    self.state = view.NavigationDisplayState()

  def update(self, fix=FIX, time=NOW):
    with patch.object(view, "navigation_position", return_value=fix):
      return self.state.sample(self.signals, time, 1920, 1000)

  def test_naver_route_and_fix_anchor(self):
    sm, state, update = self.signals, self.state, self.update
    sm.put("carrotNavi", naver())
    display = update()
    assert display.status == "경로선만 표시"
    assert display.source == "네이버 내비"
    assert display.guidance == view.Guidance("강남역 방면 우회전", "180 m", "↱")
    assert display.marker == (960., 640., 105.)
    assert len(display.lines) == 3
    self.assertAlmostEqual(display.lines[0][2], display.marker[0])
    self.assertAlmostEqual(display.lines[0][3], display.marker[1])
    cached = state.route
    sm.put("carrotNavi", naver(), age=.1)
    update()
    assert state.route is cached
    sm.put("carrotNavi", naver(session="b"))
    update()
    assert state.route is not cached


  def test_missing_fix_renders_overview_and_omits_marker(self):
    sm, update = self.signals, self.update
    sm.put("carrotNavi", naver())
    display = update(fix=None)
    assert "현재 위치 없음" in display.status
    assert display.marker is None and len(display.lines) == 3
    assert display.guidance is not None


  def test_reroute_discards_old_geometry_and_turn(self):
    sm, update = self.signals, self.update
    sm.put("carrotNavi", naver())
    assert update().lines
    sm.put("carrotNavi", naver(off_route=True))
    display = update()
    assert display.status == "경로 이탈 · 새 경로 대기"
    assert display.guidance is None and not display.lines and display.marker is not None
    sm.put("carrotNavi", naver(sequence=2))
    assert update().lines


  def test_geometry_deviation_keeps_measured_marker_without_snapping(self):
    sm, update = self.signals, self.update
    sm.put("carrotNavi", naver())
    other_road = NavigationPosition(37.5000, 127.0267, 278., 10., NOW, NOW)
    display = update(fix=other_road)
    assert display.marker == (960., 640., 278.)
    assert "경로 이탈" in display.status
    assert display.guidance is None and not display.lines


  def test_tbt_only_naver_owns_session_and_does_not_mix_legacy_route(self):
    sm, update = self.signals, self.update
    sm.put("carrotNavi", naver(points=[]))
    sm.put("navRoute", NS(carrotRouteId=1, coordinates=geometry(SEOUL_ROUTE)))
    sm.put("navInstructionCarrot", NS(maneuverType="turn", maneuverModifier="left",
                                    maneuverPrimaryText="", maneuverDistance=90.))
    display = update()
    assert display.guidance and display.guidance.arrow == "↱"
    assert not display.lines and display.status == "회전 안내만 수신"


  def test_legacy_route_and_instruction_expire_independently(self):
    sm, update = self.signals, self.update
    sm.put("navRoute", NS(carrotRouteId=1, coordinates=geometry(SEOUL_ROUTE)))
    instruction = NS(maneuverType="turn", maneuverModifier="left", maneuverPrimaryText="", maneuverDistance=1200.)
    sm.put("navInstructionCarrot", instruction)
    display = update()
    assert display.guidance == view.Guidance("좌회전", "1.2 km", "↰")
    assert display.lines
    sm.put("navRoute", sm["navRoute"], age=5.1)
    assert update().status == "회전 안내만 수신"
    sm.put("navInstructionCarrot", instruction, age=2.1)
    assert update().status == "경로 안내 없음"


  def test_oem_guidance_requires_matched_route_and_original_can_freshness(self):
    sm = self.signals
    sm.put("navInstructionCarrot", NS(maneuverType="turn", maneuverModifier="left",
                                    maneuverPrimaryText="좌회전", maneuverDistance=90.,
                                    pv5VehicleRouteId=17, pv5VehicleMonoTime=98_000_000_001))
    route = NS(pv5VehicleGuidance=True, carrotRouteId=17, coordinates=geometry(SEOUL_ROUTE))
    # The route marker identifies a generation and remains valid until replaced.
    sm.put("navRoute", route, age=60.)
    display = self.update()
    assert display.source == "순정 내비"
    assert display.guidance == view.Guidance("좌회전", "90 m", "↰")
    assert not display.lines and display.marker is not None
    assert self.update(time=NOW + .01).guidance is None

    sm.put("navRoute", NS(pv5VehicleGuidance=True, carrotRouteId=18, coordinates=()))
    assert self.update().guidance is None
    sm.put("navRoute", NS(carrotRouteId=17, coordinates=geometry(SEOUL_ROUTE)))
    display = self.update()
    assert display.guidance is None and not display.lines
    sm.put("navRoute", route)
    sm.valid["navRoute"] = False
    assert self.update().guidance is None

    sm.put("carrotNavi", naver())
    display = self.update()
    assert display.source == "네이버 내비" and display.guidance.arrow == "↱"
    assert display.lines


  def test_end_and_old_items_do_not_show_route_or_turn(self):
    sm, update = self.signals, self.update
    sm.put("carrotNavi", naver())
    assert update().guidance is not None
    for change in (dict(active=False), dict(guidance_age=6.1, route_age=30.1)):
      with self.subTest(change=change):
        sm.put("carrotNavi", naver(**change))
        display = update(fix=None)
        assert not display.lines and display.guidance is None and display.marker is None


  def test_invalid_and_oversized_routes_do_not_render(self):
    sm, update = self.signals, self.update
    malformed = ([(float("nan"), 127.), *SEOUL_ROUTE], [SEOUL_ROUTE[0]] * 2, SEOUL_ROUTE * 1025)
    for sequence, points in enumerate(malformed, start=1):
      with self.subTest(sequence=sequence):
        sm.put("carrotNavi", naver(points=points, sequence=sequence))
        assert update().status == "회전 안내만 수신"


class TestOfflineBasemap(unittest.TestCase):
  @staticmethod
  def populate(directory):
    archive = make_archive(road_tile("bridge"), leaf=True)
    root, root_length, _, _, leaf, leaf_length, data, data_length = struct.unpack_from("<8Q", archive, 8)
    ranges = ((0, 127), (root, root_length), (leaf, leaf_length), (data, data_length))
    for offset, length in ranges:
      (directory / f"{offset}-{length}").write_bytes(archive[offset:offset + length])
    (directory / "version").write_text(f'"fixture" {len(archive)}', encoding="ascii")
    return directory / f"{data}-{data_length}"

  def test_georeferenced_roads_are_read_from_existing_range_cache(self):
    with TemporaryDirectory() as path:
      directory = Path(path)
      self.populate(directory)
      basemap = CachedBasemap(directory, rasterize=draw_segments_reference)
      try:
        scale = EARTH_CIRCUMFERENCE / view.VIEW_HEIGHT_METERS
        layer = basemap.render((.5, .5), scale, 2.)
        assert layer is not None
        assert layer.pixels.shape == (400, 720, 4)
        x, y = map(int, layer.anchor)
        assert layer.pixels[y, x, 3] > 0
        assert layer.pixels[:20, :20, 3].max() == 0
        east = 10. / EARTH_CIRCUMFERENCE
        shifted = basemap.render((.5 + east, .5), scale, 2.)
        assert shifted is not None and shifted.pixels[y - 20, x - 8, 3] > 0
        assert shifted.pixels[y - 20, x, 3] == 0
      finally:
        basemap.close()
      assert basemap.renderer is None

  def test_missing_or_replaced_cache_returns_no_road_layer(self):
    with TemporaryDirectory() as path:
      directory = Path(path)
      basemap = CachedBasemap(directory, rasterize=draw_segments_reference)
      scale = EARTH_CIRCUMFERENCE / view.VIEW_HEIGHT_METERS
      assert basemap.render((.5, .5), scale, 2.) is None
      data = self.populate(directory)
      assert basemap.render((.5, .5), scale, 2.) is not None
      (directory / "version").write_text('"replaced" 127', encoding="ascii")
      data.unlink()
      assert basemap.render((.5, .5), scale, 2.) is None
      assert basemap.renderer is None
