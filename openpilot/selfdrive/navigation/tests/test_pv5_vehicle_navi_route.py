from types import SimpleNamespace as NS

import numpy as np
import pytest

from openpilot.selfdrive.navigation.map_client import MapInput
from openpilot.selfdrive.navigation.renderer import EARTH_CIRCUMFERENCE
from openpilot.selfdrive.navigation.source import RouteSource, vehicle_route_status
from openpilot.selfdrive.navigation.vector_tile import Road, _oneway
from openpilot.selfdrive.navigation.pv5_vehicle_navi_route import _LocalRoadGraph, VehicleNaviRouteSynthesizer


def test_vehicle_source_priority_and_invalidation():
  source = RouteSource()
  assert source.select(False, vehicle_key='left') == []
  assert source.selected == ('vehicle', (), 'left')
  assert source.select(False, vehicle_key='left') is None
  assert source.select(False, vehicle_key='right') == []
  assert source.select(False, vehicle_key='left', mapbox_active=True) == []
  assert source.selected == ('mapbox', ())
  source.mapbox = ((37., 127.), (37.1, 127.1))
  assert len(source.select(False, vehicle_key='left')) == 2
  assert source.select(True, vehicle_key='left') == []
  assert source.selected == ('external', ())
  assert len(source.select(False, vehicle_key='left')) == 2
  source.mapbox = ()
  assert source.select(False, vehicle_key='left') == []
  assert source.select(False) == []
  assert source.selected == ('mapbox', ())


@pytest.mark.parametrize('tag,direction,headings', [
  ('yes', 1, {90}), ('-1', -1, {270}), (True, 1, {90}),
  ('no', 0, {90, 270}), (None, 0, {90, 270}),
])
def test_oneway_from_tile_tag_controls_graph_direction(tag, direction, headings):
  points = np.array([[-20., 0.], [20., 0.]])
  road = Road(points, 'major_road', 4096, oneway=_oneway({'oneway': tag}))
  assert road.oneway == direction
  graph = _LocalRoadGraph([(points, road)])
  assert {edge.heading for edge in graph.edges} == headings
  for heading in (90, 270):
    assert (graph.match_ego(heading) is not None) == (heading in headings)


@pytest.mark.parametrize('tagged,route_id,instruction_id,expected', [
  (False, 123, 0, (False, False)),
  (False, 123, 123, (True, False)),
  (True, 123, 0, (True, False)),
  (True, 124, 123, (True, False)),
  (True, 123, 123, (True, True)),
])
def test_vehicle_nav_source_crossover(tagged, route_id, instruction_id, expected):
  assert vehicle_route_status(NS(carrotRouteId=route_id, pv5VehicleGuidance=tagged),
                              NS(pv5VehicleRouteId=instruction_id)) == expected


def test_model_vehicle_pair_and_raster_are_independently_fresh(monkeypatch):
  from openpilot.selfdrive.navigation import map_client

  monkeypatch.setattr(map_client.time, 'monotonic', lambda: 10.)
  client = MapInput(pv5=True)
  client.client = NS(is_connected=lambda: True, recv=lambda _: None)
  model = NS(views={'nav_map': None}, spec=NS(sha256=map_client.model_spec('n16')['sha256']))

  class SubMaster(dict):
    pass

  sm = SubMaster(navInstructionCarrot=NS(pv5VehicleRouteId=123, pv5VehicleMonoTime=9_800_000_000,
                                         allManeuvers=[NS(type='turn', modifier='right', distance=80.)]),
                 navRoute=NS(carrotRouteId=123, pv5VehicleGuidance=True))
  sm.valid = {'navInstructionCarrot': True, 'navRoute': True}
  sm.recv_time = {'navInstructionCarrot': 9.9}
  result = client.update(model, sm, 0.)
  assert result['navigation'][10] == 1 and 'nav_map' not in result
  client.image, client.image_time, client.route_time = np.ones((256, 256), np.uint8), 9.9, 123
  assert client.update(model, sm, 0.)['nav_map'] is client.image
  client.route_time = 0  # mapsd marks an invalid OEM raster with the zero route ID
  assert 'nav_map' not in client.update(model, sm, 0.)
  model.spec.sha256 = 'other'
  assert client.update(model, sm, 0.) == {}
  model.spec.sha256 = client.n16_onnx_sha
  sm['navRoute'].carrotRouteId = 124
  assert client.update(model, sm, 0.) == {}
  sm['navRoute'].carrotRouteId = 123
  sm['navInstructionCarrot'].pv5VehicleMonoTime = 8_000_000_000
  assert client.update(model, sm, 0.) == {}
  sm['navInstructionCarrot'].pv5VehicleMonoTime = 9_800_000_000
  sm.recv_time['navInstructionCarrot'] = 8.
  assert client.update(model, sm, 0.) == {}


def _stock_route(synth, *lines, complete=True):
  gps = NS(longitude=0., latitude=0., bearing=0., speed=10., time=10.)
  instruction = NS(maneuverType='continue', maneuverModifier='straight', maneuverDistance=300.)
  roads = []
  for line in lines:
    points = np.array(line, dtype=float)
    merc = 0.5 + points * [1., -1.] / EARTH_CIRCUMFERENCE
    roads.append((merc, Road(points, 'major_road', 4096, oneway=1)))
  return synth.synthesize(gps, instruction, NS(view_roads=lambda lon, lat: (roads, complete)), now=10.)


def test_stock_route_unbranched_vertices_and_failure_reset():
  synth = VehicleNaviRouteSynthesizer()
  assert _stock_route(synth, complete=False) is None
  assert synth.last_failure == 'tiles'
  assert _stock_route(synth) is None
  assert synth.last_failure == 'no_roads'
  assert _stock_route(synth, [(-1.5, -150), (-1.5, -3), (-1.5, 2.8), (-1.2, 8), (-1., 350)]) is not None
  assert synth.last_failure is None


@pytest.mark.parametrize('direction', [-1, 1])
def test_stock_route_rejects_merge_or_fork(direction):
  synth = VehicleNaviRouteSynthesizer()
  junction = (-1.5, 2.8 * direction)
  main = [(-1.5, -150), junction, (-1.5, 350)]
  branch = [junction, (5, 350 * direction)][::direction]
  assert _stock_route(synth, main, branch) is None
  assert synth.last_failure == 'match_ego'


def test_stock_route_rejects_distinct_parallel_roads():
  synth = VehicleNaviRouteSynthesizer()
  assert _stock_route(synth, [(-4, -150), (-4, 350)], [(4, -150), (4, 350)]) is None
  assert synth.last_failure == 'match_ego'
  synth.reset()
  assert synth.last_failure is None
