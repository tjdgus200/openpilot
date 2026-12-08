import hashlib
import os
from types import SimpleNamespace as NS

import pytest

from openpilot.selfdrive.navigation import pv5_basemap_install as installer


ASSET = b'pinned basemap'


class Response:
  def __init__(self, data=ASSET, *, status=200, **headers):
    self.data = data
    self.status_code = status
    self.headers = headers

  def raise_for_status(self):
    pass

  def __enter__(self):
    return self

  def __exit__(self, *_):
    pass

  def iter_content(self, chunk_size):
    for offset in range(0, len(self.data), chunk_size):
      yield self.data[offset:offset + chunk_size]


@pytest.fixture
def map_paths(tmp_path, monkeypatch):
  monkeypatch.setattr(installer, 'ASSET_SIZE', len(ASSET))
  monkeypatch.setattr(installer, 'ASSET_SHA256', hashlib.sha256(ASSET).hexdigest())
  monkeypatch.setattr(installer, 'CHUNK_SIZE', 4)
  monkeypatch.setattr(installer, 'MIN_FREE_BYTES', 0)
  path = tmp_path / 'navigation' / 'pv5-basemap.pmtiles'
  monkeypatch.setattr(installer, 'PV5_BASEMAP_PATH', path)
  return path, path.with_name(f'.{path.name}.{installer.ASSET_RELEASE}.part')


def _no_request(*_, **__):
  pytest.fail('unexpected network request')


def test_verified_install_and_unchanged_final(map_paths):
  path, partial = map_paths

  def get(url, **kwargs):
    assert url == installer.ASSET_URL
    assert kwargs['stream']
    assert kwargs['headers'] == {'Accept-Encoding': 'identity'}
    assert not path.exists()
    return Response()

  assert installer.install(path, lambda: None, get)
  assert path.read_bytes() == ASSET
  assert not partial.exists()
  assert not installer.install(path, lambda: None, _no_request)


@pytest.mark.parametrize('response_ignores_range', [False, True])
def test_interrupted_and_resumed_transfer(map_paths, response_ignores_range):
  path, partial = map_paths
  prefix = ASSET[:4]
  with pytest.raises(ValueError, match='Incomplete'):
    installer.install(path, lambda: None, lambda *a, **k: Response(prefix))
  assert not path.exists()
  assert partial.read_bytes() == prefix

  def get(_, *, headers, **kwargs):
    assert headers['Range'] == 'bytes=4-'
    if response_ignores_range:
      return Response()
    return Response(ASSET[4:], status=206, **{'Content-Range': f'bytes 4-{len(ASSET) - 1}/{len(ASSET)}'})

  assert installer.install(path, lambda: None, get)
  assert path.read_bytes() == ASSET
  assert not partial.exists()


def test_wrong_range_does_not_damage_partial(map_paths):
  path, partial = map_paths
  partial.parent.mkdir()
  partial.write_bytes(ASSET[:4])
  with pytest.raises(ValueError, match='range'):
    installer.install(path, lambda: None, lambda *a, **k: Response(ASSET, status=206, **{'Content-Range': 'bytes 0-13/14'}))
  assert not path.exists()
  assert partial.read_bytes() == ASSET[:4]


def test_wrong_hash_clears_invalid_partial(map_paths):
  path, partial = map_paths
  with pytest.raises(ValueError, match='SHA-256'):
    installer.install(path, lambda: None, lambda *a, **k: Response(b'x' * len(ASSET)))
  assert not path.exists()
  assert partial.stat().st_size == 0
  assert installer.install(path, lambda: None, lambda *a, **k: Response())


def test_stops_on_onroad_transition(map_paths):
  path, partial = map_paths
  offroad = True

  def check():
    if not offroad:
      raise installer.OffroadEnded

  class OnroadResponse(Response):
    def iter_content(self, chunk_size):
      nonlocal offroad
      yield ASSET[:chunk_size]
      offroad = False
      yield ASSET[chunk_size:]

  with pytest.raises(installer.OffroadEnded):
    installer.install(path, check, lambda *a, **k: OnroadResponse())
  assert not path.exists()
  assert partial.read_bytes() == ASSET[:4]


def test_ignition_after_download_defers_publication(map_paths, monkeypatch):
  path, partial = map_paths
  finished = False
  real_fsync = os.fsync

  def fsync(fd):
    nonlocal finished
    real_fsync(fd)
    finished = True

  def check():
    if finished:
      raise installer.OffroadEnded

  monkeypatch.setattr(os, 'fsync', fsync)
  with pytest.raises(installer.OffroadEnded):
    installer.install(path, check, lambda *a, **k: Response())
  assert not path.exists()
  assert partial.read_bytes() == ASSET
  assert installer.install(path, lambda: None, _no_request)


@pytest.mark.parametrize('content', [b'', b'user supplied map'])
def test_preserves_existing_path(map_paths, content):
  path, _ = map_paths
  path.parent.mkdir()
  path.write_bytes(content)
  assert not installer.install(path, lambda: None, _no_request)
  assert path.read_bytes() == content


def test_preserves_custom_map_arriving_during_download(map_paths):
  path, partial = map_paths

  def get(*a, **k):
    path.write_bytes(b'user supplied map')
    return Response()

  assert not installer.install(path, lambda: None, get)
  assert path.read_bytes() == b'user supplied map'
  assert not partial.exists()


def test_concurrent_attempt_cannot_write_partial(map_paths):
  path, _ = map_paths

  def get(*a, **k):
    with pytest.raises(BlockingIOError):
      installer.install(path, lambda: None, _no_request)
    return Response()

  assert installer.install(path, lambda: None, get)
  assert path.read_bytes() == ASSET


def test_insufficient_storage_starts_no_transfer(map_paths, monkeypatch):
  path, _ = map_paths
  monkeypatch.setattr(installer.shutil, 'disk_usage', lambda *_: NS(free=len(ASSET) - 1))
  with pytest.raises(OSError, match='Insufficient storage'):
    installer.install(path, lambda: None, _no_request)
  assert not path.exists()


@pytest.mark.parametrize(('started', 'offroad', 'brand', 'fingerprint', 'not_car', 'current', 'persistent', 'run'), [
  (False, True, '', '', False, None, b'pv5', True),
  (False, True, '', '', False, b'other', b'pv5', False),
  (False, True, '', '', False, b'pv5', b'other', True),
  (False, True, '', '', False, None, b'unknown', False),
  (False, True, 'hyundai', 'KIA_PV5', False, None, None, True),
  (False, True, 'hyundai', 'KIA_EV6', False, None, b'pv5', False),
  (False, True, '', '', True, None, b'pv5', False),
  (True, False, 'hyundai', 'KIA_PV5', False, b'pv5', b'pv5', False),
  (False, False, '', '', False, None, b'pv5', False),
])
def test_manager_vehicle_admission(map_paths, monkeypatch, started, offroad, brand, fingerprint, not_car, current, persistent, run):
  params = NS(get_bool=lambda key: offroad, get={'CarParams': current, 'CarParamsPersistent': persistent}.get)
  cp = NS(brand=brand, carFingerprint=fingerprint, notCar=not_car)
  monkeypatch.setattr(installer, 'is_pv5', lambda raw: raw == b'pv5')
  assert installer.should_run(started, params, cp) is run


@pytest.mark.parametrize(('started', 'onroad', 'offroad', 'valid', 'age', 'network', 'metered', 'allowed'), [
  (False, False, True, True, 0, 'wifi', False, True),
  (False, False, True, True, 0, 'cell5G', False, True),
  (False, False, True, True, 0, 'wifi', True, False),
  (False, False, True, True, 0, 'none', False, False),
  (True, False, True, True, 0, 'wifi', False, False),
  (False, True, True, True, 0, 'wifi', False, False),
  (False, False, False, True, 0, 'wifi', False, False),
  (False, False, True, False, 0, 'wifi', False, False),
  (False, False, True, True, installer.DEVICE_FRESH_NS, 'wifi', False, False),
  (False, False, True, True, -1, 'wifi', False, False),
])
def test_download_requires_fresh_unmetered_offroad_state(monkeypatch, started, onroad, offroad, valid, age, network, metered, allowed):
  class SM:
    logMonoTime = {'deviceState': 10_000_000_000}

    def __getitem__(self, _):
      return NS(started=started, networkType=network, networkMetered=metered)

  sm = SM()
  sm.valid = {'deviceState': valid}
  params = NS(get_bool={'IsOnroad': onroad, 'IsOffroad': offroad}.get)
  monkeypatch.setattr(installer.time, 'monotonic_ns', lambda: sm.logMonoTime['deviceState'] + age)
  assert installer.download_allowed(sm, params) is allowed
