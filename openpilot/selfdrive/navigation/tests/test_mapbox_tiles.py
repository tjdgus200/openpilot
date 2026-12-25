import gzip
from types import SimpleNamespace as NS

import numpy as np
import pytest
import requests

from openpilot.selfdrive.navigation.mapbox_tiles import MAX_TILE_BYTES, MapboxTiles, MapboxTransientError, mapbox_access_token
from openpilot.selfdrive.navigation.renderer import road_style, MAJOR, MINOR, MapRenderer, Position
from openpilot.selfdrive.navigation.tests.test_rendering import field, road_tile, varint
from openpilot.selfdrive.navigation.vector_tile import decode_roads


@pytest.mark.parametrize('road_class,structure,style', [('motorway', 'bridge', MAJOR), ('service', 'tunnel', MINOR)])
def test_streets_v8_uses_training_style_and_level(road_class, structure, style):
  geometry = b''.join(varint(v) for v in [9, 4096, 0, 10, 0, 8192])
  feature = field(2, b'\x00\x00\x01\x01') + field(3, 2) + field(4, geometry)
  layer = (field(15, 2) + field(1, b'road') + field(2, feature) + field(3, b'class') + field(3, b'structure')
           + field(4, field(1, road_class.encode())) + field(4, field(1, structure.encode())) + field(5, 4096))
  road, = decode_roads(field(3, layer))
  assert road_style(road) == style
  assert road.bridge == (structure == 'bridge') and road.tunnel == (structure == 'tunnel')
  assert road.points.tolist() == [[2048, 0], [2048, 4096]]
  assert not decode_roads(field(3, layer.replace(road_class.encode(), b'railway_'[:len(road_class)])))


def test_mapbox_network_error_never_exposes_key(monkeypatch):
  def fail(*args, **kwargs):
    raise requests.RequestException('url?access_token=secret')
  monkeypatch.setattr(requests, 'Session', lambda: NS(get=fail))
  with pytest.raises(OSError, match='^Mapbox tiles unavailable$'):
    MapboxTiles('secret').get(15, 0, 0)


@pytest.mark.parametrize('env,stored,expected', [('', b'  pk.stored\n', 'pk.stored'), (' \t', b' \n', ''),
                                                (' pk.env\t', 'pk.unused', 'pk.env')])
def test_mapbox_provider_key(monkeypatch, env, stored, expected):
  monkeypatch.setenv('MAPBOX_TOKEN', env)
  assert mapbox_access_token(NS(get=lambda key: stored), pv5=True) == expected


def tile_response(status, body):
  from io import BytesIO
  response = requests.Response()
  response.status_code = status
  response.url = 'https://example.test/tile?access_token=private'
  response.raw = BytesIO(body)
  return response


def test_empty_tile_is_present_but_no_roads_does_not_make_map_valid(monkeypatch):
  tiles = MapboxTiles('  pk.test\n', pv5=True)
  def fetch(url, *, params, **kwargs):
    assert params == {'access_token': 'pk.test'}
    return tile_response(404, b'Not found')
  monkeypatch.setattr(tiles.session, 'get', fetch)
  renderer = MapRenderer(tiles)
  rendered = renderer.render(Position(0., 0., 0.), np.array([[0., 0.], [0., .001]]))
  assert rendered.complete and rendered.route_present and np.isinf(rendered.road_distance)
  assert not rendered.valid


@pytest.mark.parametrize('wrapped', [False, True])
def test_normal_and_residual_gzip_tiles(monkeypatch, wrapped):
  tiles = MapboxTiles('pk.test', pv5=True)
  data = road_tile()
  body = gzip.compress(data) if wrapped else data
  monkeypatch.setattr(tiles.session, 'get', lambda *a, **kw: tile_response(200, body))
  assert tiles.get(15, 0, 0) == data


@pytest.mark.parametrize('status,body,error', [
  (401, b'', 'Mapbox tiles unavailable'), (403, b'', 'Mapbox tiles unavailable'), (500, b'', 'Mapbox tiles unavailable'),
  (200, gzip.compress(b'road')[:-1], 'Mapbox tiles unavailable'), (200, b'\x1f\x8b' + b'bad-header', 'Mapbox tiles unavailable'),
  (200, b'x' * (MAX_TILE_BYTES + 1), 'Map tile response exceeds limits'),
  (200, gzip.compress(b'x' * MAX_TILE_BYTES) + gzip.compress(b'x'), 'Map tile response exceeds limits'),
])
def test_tile_failures_allow_retry(monkeypatch, status, body, error):
  tiles = MapboxTiles('pk.test', pv5=True)
  replies = iter([(status, body), (200, road_tile())])
  monkeypatch.setattr(tiles.session, 'get', lambda *a, **kw: tile_response(*next(replies)))
  renderer = MapRenderer(tiles)
  with pytest.raises(OSError, match=f'^{error}$') as exc:
    renderer.roads(0, 0)
  assert isinstance(exc.value, MapboxTransientError) == (status == 500)
  assert len(renderer.roads(0, 0)[0]) > 0


@pytest.mark.parametrize('pv5,status', [(True, 429), (True, 503), (False, 503)])
def test_mapbox_http_retry_classification(monkeypatch, pv5, status):
  tiles = MapboxTiles('pk.test', pv5=pv5)
  monkeypatch.setattr(tiles.session, 'get', lambda *a, **kw: tile_response(status, b''))
  with pytest.raises(OSError, match='^Mapbox tiles unavailable$') as exc:
    tiles.get(15, 0, 0)
  assert isinstance(exc.value, MapboxTransientError) == (pv5 and status == 503)


def test_incomplete_http_response_does_not_mask_download_error(monkeypatch):
  def fail(*args, **kwargs):
    raise requests.RequestException('private', response=requests.Response())
  monkeypatch.setattr(requests, 'Session', lambda: NS(get=fail))
  with pytest.raises(OSError, match='^Mapbox tiles unavailable$') as exc:
    MapboxTiles('secret', pv5=True).get(15, 0, 0)
  assert not isinstance(exc.value, MapboxTransientError)


@pytest.mark.parametrize('error,is_transient', [
  (requests.Timeout, True), (requests.ConnectionError, True),
  (requests.exceptions.SSLError, False), (requests.exceptions.ProxyError, False),
])
def test_pv5_mapbox_network_error_is_sanitized(monkeypatch, error, is_transient):
  def fail(*args, **kwargs):
    raise error('url?access_token=secret')
  monkeypatch.setattr(requests, 'Session', lambda: NS(get=fail))
  with pytest.raises(OSError, match='^Mapbox tiles unavailable$') as exc:
    MapboxTiles('secret', pv5=True).get(15, 0, 0)
  assert isinstance(exc.value, MapboxTransientError) == is_transient


def test_invalid_mvt_is_not_an_empty_tile(monkeypatch):
  tiles = MapboxTiles('pk.test', pv5=True)
  replies = iter([b'\x00', road_tile()])
  monkeypatch.setattr(tiles.session, 'get', lambda *a, **kw: tile_response(200, next(replies)))
  renderer = MapRenderer(tiles)
  with pytest.raises(ValueError):
    renderer.roads(0, 0)
  assert len(renderer.roads(0, 0)[0]) > 0


@pytest.mark.parametrize('identity,env,stored,expected', [
  (b'pv5', ' \t', b' pk.saved\n', ('pk.saved', None, True)),
  (b'pv5', '\n', b' \t', ('', (1, 2), True)),
  (b'pv5', ' pk.env ', b'pk.saved', ('pk.env', None, True)),
  (b'other', ' \t', b'pk.saved', (' \t', None, False)),
  (b'simulation', '', b'  ', ('  ', None, False)),
  (None, '', b'', ('', None, False)),
])
def test_mapsd_provider_precedence(monkeypatch, identity, env, stored, expected):
  from openpilot.selfdrive.navigation import mapsd
  monkeypatch.setenv('MAPBOX_TOKEN', env)
  from openpilot.cereal import car
  if identity:
    identity = car.CarParams.new_message(brand='hyundai', carFingerprint='OTHER' if identity == b'other' else 'KIA_PV5',
                                         notCar=identity == b'simulation').to_bytes()
  monkeypatch.setattr(mapsd, 'local_revision', lambda path: (1, 2))
  params = NS(get={'MapboxPublicKey': stored, 'CarParams': identity}.get)
  assert mapsd.map_provider_settings(params, True, False) == expected


def test_other_vehicle_retains_original_http_and_token_semantics(monkeypatch):
  tiles = MapboxTiles('  pk.other\t')
  data = gzip.compress(road_tile())
  replies = iter([(404, b''), (200, data)])
  def fetch(url, *, params, **kwargs):
    assert params == {'access_token': '  pk.other\t'}
    return tile_response(*next(replies))
  monkeypatch.setattr(tiles.session, 'get', fetch)
  with pytest.raises(OSError, match='^Mapbox tiles unavailable$'):
    tiles.get(15, 0, 0)
  assert tiles.get(15, 0, 0) == data
