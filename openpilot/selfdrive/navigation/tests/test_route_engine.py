from concurrent.futures import Future
import json
from types import SimpleNamespace as NS

import pytest

from openpilot.selfdrive.navd import navd
from openpilot.selfdrive.navd.helpers import Coordinate, coordinate_from_param


@pytest.fixture
def engine(monkeypatch):
  values = {'MapboxPublicKey': 'pk.test', 'NavDestination': json.dumps({'latitude': 37.01, 'longitude': 127.01})}
  params = NS(get=values.get, remove=lambda key: values.pop(key, None))
  temporary = {}
  memory = NS(get=temporary.get, remove=lambda key: temporary.pop(key, None))
  monkeypatch.setattr(navd, 'Params', lambda path=None: memory if path == '/dev/shm/params' else params)
  published = []
  engine = navd.RouteEngine(None, NS(send=lambda name, value: published.append((name, value))))
  engine.last_position = Coordinate(37., 127.)
  engine.temporary_values = temporary
  engine.refresh_token()
  yield engine, values, published
  engine.executor.shutdown(wait=True)


def response():
  return {'routes': [{'legs': [{'annotation': {'maxspeed': [{'speed': 50, 'unit': 'km/h'}]}, 'steps': [
    {'distance': 100., 'duration': 12., 'geometry': {'coordinates': [[127., 37.], [127.01, 37.01]]}},
  ]}]}]}


def pending(engine):
  engine.pending = Future()
  engine.pending_destination = Coordinate(37.01, 127.01)
  engine.pending_token = 'pk.test'
  engine.pending_waypoints = ''


def test_pending_network_never_blocks_or_emits_old_instructions(engine):
  engine, _, published = engine
  pending(engine)
  engine.poll_route()
  engine.send_instruction()
  assert not published[-1][1].valid
  engine.pending.set_result(response())
  engine.poll_route()
  assert engine.step_idx == 0
  assert engine.route_geometry[0][0].annotations['maxspeed'] == pytest.approx(50 / 3.6)


@pytest.mark.parametrize('change', ['destination', 'clear', 'key', 'waypoints'])
def test_late_result_is_discarded_after_user_changes(engine, change):
  engine, values, published = engine
  pending(engine)
  engine.pending.set_result(response())
  if change == 'destination':
    values['NavDestination'] = json.dumps({'latitude': 38., 'longitude': 128.})
  elif change == 'clear':
    values['NavDestination'] = ''
  elif change == 'key':
    values['MapboxPublicKey'] = 'pk.new'
    engine.refresh_token()
  else:
    values['NavDestinationWaypoints'] = '[[127,37]]'
  engine.poll_route()
  assert engine.route is None and engine.pending is None
  assert not published


@pytest.mark.parametrize('value', ['', 'bad json', '[]', '{"latitude":NaN,"longitude":127}'])
def test_invalid_saved_destination_is_cleared(value):
  assert coordinate_from_param('NavDestination', NS(get=lambda _: value)) == (None, None)


def test_destination_change_immediately_clears_old_route_during_request(engine):
  engine, values, published = engine
  pending(engine)
  engine.pending.set_result(response())
  engine.poll_route()
  pending(engine)  # an old reroute is still downloading
  values['NavDestination'] = json.dumps({'latitude': 38., 'longitude': 128.})
  engine.recompute_route()
  engine.send_instruction()
  assert engine.route is None and not published[-1][1].valid
  assert len(published[-2][1].navRouteNavd.coordinates) == 0


def test_temporary_destination_precedes_persistent_destination(engine):
  engine, _, _ = engine
  engine.temporary_values['NavDestinationTemporary'] = json.dumps({'latitude': 38., 'longitude': 128.})
  assert engine.destination_from_params()[0] == Coordinate(38., 128.)
  engine.params_memory.remove('NavDestinationTemporary')
  assert engine.destination_from_params()[0] == Coordinate(37.01, 127.01)


@pytest.mark.parametrize('change', ['replace', 'clear'])
def test_temporary_destination_rejects_late_route_response(engine, change):
  engine, values, published = engine
  values['NavDestination'] = ''
  engine.temporary_values['NavDestinationTemporary'] = json.dumps({'latitude': 37.01, 'longitude': 127.01})
  pending(engine)
  engine.pending.set_result(response())
  if change == 'replace':
    engine.temporary_values['NavDestinationTemporary'] = json.dumps({'latitude': 38., 'longitude': 128.})
  else:
    engine.params_memory.remove('NavDestinationTemporary')
  engine.poll_route()
  assert engine.route is None and not published


def test_arrival_clears_temporary_destination_without_restarting_route(engine, monkeypatch):
  engine, values, _ = engine
  values['NavDestination'] = ''
  engine.temporary_values['NavDestinationTemporary'] = json.dumps({'latitude': 37.01, 'longitude': 127.01})
  pending(engine)
  engine.pending.set_result(response())
  engine.poll_route()
  engine.last_position = Coordinate(37.02, 127.02)
  monkeypatch.setattr(navd, 'distance_along_geometry', lambda *args: 150.)
  engine.send_instruction()
  assert not engine.temporary_values
  assert engine.destination_from_params() == (None, None)
  engine.recompute_route()
  assert engine.route is None and engine.pending is None


def test_external_navigation_retains_session_destination_and_resumes(engine, monkeypatch):
  engine, values, published = engine
  values['NavDestination'] = ''
  destination = json.dumps({'latitude': 38., 'longitude': 128.})
  engine.temporary_values['NavDestinationTemporary'] = destination

  class Subscriber(dict):
    updated = {'managerState': False}
    valid = {'carrotMan': True}
    alive = {'carrotMan': True}

    def update(self, timeout):
      pass

  engine.sm = Subscriber(carrotMan=NS(activeCarrot=1))
  engine.resend_at = None
  engine.gps_ok = True
  monkeypatch.setattr(engine, 'update_location', lambda: None)
  calls = []
  monkeypatch.setattr(engine, 'recompute_route', lambda: calls.append(engine.destination_from_params()[0]))
  engine.update()
  assert not calls and not published[-1][1].valid
  assert engine.temporary_values['NavDestinationTemporary'] == destination
  engine.sm['carrotMan'].activeCarrot = 0
  engine.update()
  assert calls == [Coordinate(38., 128.)]
  assert engine.temporary_values['NavDestinationTemporary'] == destination


@pytest.mark.parametrize('pv5', [False, True])
def test_refresh_token_strips_whitespace_and_ignores_blank_env(engine, monkeypatch, pv5):
  from openpilot.cereal import car
  engine, values, _ = engine
  values['CarParams'] = car.CarParams.new_message(brand='hyundai', carFingerprint='KIA_PV5' if pv5 else 'OTHER').to_bytes()
  monkeypatch.setenv('MAPBOX_TOKEN', '   \n')
  values['MapboxPublicKey'] = '  pk.trimmed-token \n'
  engine.refresh_token()
  assert engine.mapbox_token == ('pk.trimmed-token' if pv5 else '   \n')
  monkeypatch.setenv('MAPBOX_TOKEN', ' pk.env-token\t')
  engine.refresh_token()
  assert engine.mapbox_token == ('pk.env-token' if pv5 else ' pk.env-token\t')
