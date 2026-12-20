import hashlib
from types import SimpleNamespace

import pytest

from openpilot.common import big_model_catalog
from openpilot.selfdrive.modeld import pv5_internal_model as native


@pytest.fixture
def boot(tmp_path, monkeypatch):
  identity = ['first-boot']
  from openpilot.common import repo_update
  monkeypatch.setattr(repo_update, 'LOCK_PATH', str(tmp_path / 'repo.lock'))
  monkeypatch.setattr(native, 'ROOT', tmp_path / 'cache')
  monkeypatch.setattr(big_model_catalog, 'storage', lambda: tmp_path / 'model-library-lock')
  monkeypatch.setattr(native, 'BOOT_PATH', tmp_path / 'boot.json')
  monkeypatch.setattr(native, 'available', lambda: True)
  monkeypatch.setattr(native, 'boot_id', lambda: identity[0])
  monkeypatch.setattr(native, '_build_identity', lambda: {'source': native.ONNX_SHA256})
  return identity


def mock_prepare(monkeypatch):
  events = []

  def download(path):
    events.append('download')
    path.write_bytes(b'onnx')

  def compile_model(onnx, target):
    events.append('compile')
    assert onnx.read_bytes() == b'onnx'
    artifact = b'built-locally'
    target.write_bytes(artifact)
    return {'size': len(artifact), 'sha256': hashlib.sha256(artifact).hexdigest()}

  monkeypatch.setattr(native, '_download', download)
  monkeypatch.setattr(native, '_compile', compile_model)
  return events


def test_selection_latches_on_real_reboot_and_reuses_verified_artifact(boot, monkeypatch):
  events = mock_prepare(monkeypatch)
  native.prepare_boot()
  assert native.status()['effective'] == native.CD210
  native.select(native.VEGA)
  native.prepare_boot()
  assert native.status()['reboot_required']
  assert native.prepared_path() is None and not events
  boot[0] = 'second-boot'
  native.prepare_boot()
  assert native.prepared_path().name == 'vega2-qcom.pkl'
  assert native.status()['effective'] == native.CD210
  assert events == ['download', 'compile']
  native.starting()
  assert native.status()['state'] == 'preparing'
  native.record_loaded(True)
  assert native.status()['effective'] == native.VEGA
  assert not native.status()['reboot_required']
  boot[0] = 'third-boot'
  native.prepare_boot()
  assert events == ['download', 'compile']
  assert native.prepared_path().is_file()


def test_preparation_error_and_incomplete_model_start_fall_back(boot, monkeypatch):
  def unavailable(_):
    raise TimeoutError
  monkeypatch.setattr(native, '_download', unavailable)
  native.select(native.VEGA)
  native.prepare_boot()
  assert native.prepared_path() is None and native.status()['reboot_required']
  boot[0] = 'failure-boot'
  native.prepare_boot()
  assert native.status()['state'] == 'fallback'
  assert native.status()['effective'] == native.CD210
  assert native.status()['selected'] == native.VEGA
  assert native.prepared_path() is None

  mock_prepare(monkeypatch)
  boot[0] = 'next-boot'
  native.prepare_boot()
  assert native.prepared_path() is not None
  native.starting()
  assert native.prepared_path() is None  # prior modeld never produced valid output
  assert native.status()['state'] == 'fallback'


def test_other_car_cannot_select_alternate(boot, monkeypatch):
  cp = SimpleNamespace(brand='hyundai', carFingerprint='KIA_PV5', notCar=False)
  assert native.supported_car(cp)
  cp.notCar = True
  assert not native.supported_car(cp)
  cp.notCar = False
  cp.carFingerprint = 'HYUNDAI_IONIQ_5_PE'
  assert not native.supported_car(cp)
  monkeypatch.setattr(native, 'available', lambda: False)
  native.prepare_boot()
  assert native.status() is None and not native.BOOT_PATH.exists()
  with pytest.raises(ValueError):
    native.select(native.VEGA)


def test_invalid_model_settings_default_to_cd210(boot, monkeypatch):
  events = mock_prepare(monkeypatch)
  native.atomic_json(native.ROOT / 'selection.json', {'selected': ['invalid']})
  native.prepare_boot()
  assert native.status()['selected'] == native.CD210
  assert native.prepared_path() is None and not events


def test_compiled_file_with_same_size_but_wrong_hash_is_not_loaded(boot, monkeypatch):
  mock_prepare(monkeypatch)
  native.select(native.VEGA)
  boot[0] = 'next-boot'
  native.prepare_boot()
  pkl = native.prepared_path()
  pkl.write_bytes(b'?' * pkl.stat().st_size)
  assert native.prepared_path() is None
  assert native.status()['state'] == 'fallback'


def test_crumbly_is_pv5_only_cached_separately_and_deferred(boot, monkeypatch):
  from openpilot.selfdrive.modeld import pv5_cheddar_runtime as cheddar_runtime
  events = []

  def download(path, size, digest):
    assert size == 69_699_272 and digest == cheddar_runtime.MODEL_SHA256
    events.append('download')
    path.write_bytes(b'graph')

  def compile_model(onnx, pkl, *, crumbly):
    assert crumbly and onnx.read_bytes() == b'graph'
    events.append('compile')
    pkl.write_bytes(b'checked')
    return {'size': 7, 'sha256': hashlib.sha256(b'checked').hexdigest()}

  monkeypatch.setattr(native, '_download', download)
  monkeypatch.setattr(native, '_compile', compile_model)
  native.prepare_boot()
  assert {'id': native.CRUMBLY, 'name': 'Crumbly Cheddar'} in native.status()['models']
  native.select(native.CRUMBLY)
  assert native.status()['reboot_required'] and native.prepared_path() is None and not events
  boot[0] = 'crumbly'
  native.prepare_boot()
  assert native.pending() and not events and native.prepared_path() is None
  native.finish_pending(native.prepare_pending())
  path = native.prepared_path()
  assert path.parent.name == native.CRUMBLY and path.read_bytes() == b'checked'
  assert native.starting() == native.CRUMBLY
  assert native.status()['effective'] == native.CD210
  native.record_loaded(True)
  assert native.status()['effective'] == native.CRUMBLY
  boot[0] = 'reuse'
  native.prepare_boot()
  assert events == ['download', 'compile']
  assert native.prepared_path() == path
  native.starting()
  assert native.prepared_path() is None
  assert native.status()['state'] == 'fallback'
  native.select(native.CD210)
  boot[0] = 'back'
  native.prepare_boot()
  assert native.status()['effective'] == native.CD210 and not native.status()['reboot_required']


def test_crumbly_network_failure_does_not_use_vega_or_break_cd210(boot, monkeypatch):
  mock_prepare(monkeypatch)
  native.select(native.VEGA)
  boot[0] = 'vega'
  native.prepare_boot()
  vega = native.prepared_path()
  native.select(native.CRUMBLY)
  boot[0] = 'offline'
  def offline(*args):
    raise OSError('offline')
  monkeypatch.setattr(native, '_download', offline)
  native.prepare_boot()
  assert native.pending()
  with pytest.raises(OSError, match='offline'):
    native.prepare_pending()
  native.finish_pending(False)
  assert native.prepared_path() is None and vega.read_bytes() == b'built-locally'
  assert native.status()['state'] == 'fallback' and native.status()['effective'] == native.CD210
  assert native.status()['selected'] == native.CRUMBLY


def test_crumbly_worker_fault_invalidates_this_boot(boot, monkeypatch):
  from openpilot.selfdrive.modeld.pv5_cheddar_model import CheddarModelState
  native.atomic_json(native.BOOT_PATH, dict(boot=boot[0], selected=native.CRUMBLY, effective=native.CRUMBLY, state='ready'))
  closed = []
  worker = CheddarModelState.__new__(CheddarModelState)
  worker.close = lambda: closed.append(True)
  from io import BytesIO
  from types import SimpleNamespace
  worker.process = SimpleNamespace(stdin=BytesIO())
  def timeout(_deadline):
    raise TimeoutError('no reset response')
  worker._receive = timeout
  with pytest.raises(TimeoutError):
    worker.reset()
  assert worker.process.stdin.getvalue() == b'z'
  worker.process = None
  assert closed and native.status()['state'] == 'fallback' and native.status()['effective'] == native.CD210
