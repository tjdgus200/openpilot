"""Exercise the actual manager admission/reap logic with isolated process handles."""
import importlib.util
import os
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from openpilot.selfdrive.modeld import pv5_cheddar_model as cheddar_model, pv5_internal_model as native

spec = importlib.util.spec_from_file_location('cc_process_probe', Path(__file__).with_name('process_stop_probe.py'))
probe = importlib.util.module_from_spec(spec)
spec.loader.exec_module(probe)


@pytest.fixture
def active(tmp_path, monkeypatch):
  monkeypatch.setattr(native, 'BOOT_PATH', tmp_path / 'boot.json')
  monkeypatch.setattr(native, 'boot_id', lambda: 'boot')
  native.atomic_json(native.BOOT_PATH, dict(boot='boot', selected=native.CRUMBLY, state='ready', effective=native.CRUMBLY))


@pytest.mark.parametrize('stage', ['requested', 'input_upload', 'warp', 'model_call', 'output_read', 'publish', 'reply', 'unknown'])
def test_runtime_timeout_latches_before_cleanup(active, monkeypatch, stage):
  model = cheddar_model.CheddarModelState.__new__(cheddar_model.CheddarModelState)
  model.camera_size = (1928, 1208)
  model.frame_count = 68
  model.prev_desire = np.zeros(8, np.float32)
  model.shared, model.progress_offset = bytearray(1), 0
  model.views = {k: np.zeros(8) for k in ('img', 'big_img', 'desire', 'traffic_convention', 'action_t', 'tfm', 'big_tfm')}
  model.inference_timeout = .15
  monkeypatch.setattr(cheddar_model, 'copy_camera_frame', lambda *args: None)
  writes = []
  model.process = SimpleNamespace(stdin=SimpleNamespace(write=writes.append))

  def receive(timeout):
    assert timeout == .15 and model.shared[0] == cheddar_model.STAGES.index('requested')
    model.shared[0] = 255 if stage == 'unknown' else cheddar_model.STAGES.index(stage)
    raise TimeoutError()

  def close():
    assert native.failed_crumbly_process(os.getpid())
    model.process = None

  model.close = close
  model._receive = receive
  inputs = {k: np.zeros(8) for k in ('desire_pulse', 'traffic_convention', 'action_t')}
  with pytest.raises(TimeoutError, match=f'frame=69, stage={stage}'):
    model.run(model.views, model.views, inputs, False)
  assert writes == [b'r'] and model.process is None and native.prepared_path() is None
  assert native._boot()['effective'] == native.CD210
  assert not native.failed_crumbly_process(os.getpid() + 1)


@pytest.mark.parametrize('case', ['active', 'blocked', 'other_car', 'not_car', 'wrong_pid', 'previous_boot', 'normal_exit',
                                  'stopping', 'other_process', 'invalid_marker', 'vega', 'warmup'])
def test_restart_scope(active, monkeypatch, case):
  if case in ('vega', 'warmup'):
    state = native._boot()
    state.update(effective=native.VEGA if case == 'vega' else native.CD210,
                 selected=native.VEGA if case == 'vega' else native.CRUMBLY)
    native.atomic_json(native.BOOT_PATH, state)
  native.record_loaded(False)
  if case == 'previous_boot':
    monkeypatch.setattr(native, 'boot_id', lambda: 'different')
  if case == 'invalid_marker':
    native.BOOT_PATH.write_text('{')
  ns = probe.load_process()
  starts = []

  def factory(method):
    def create(**kwargs):
      return SimpleNamespace(start=lambda: starts.append(method), exitcode=None, pid=100)
    return create

  ns['get_context'] = lambda method: SimpleNamespace(Process=factory(method))
  name = 'camerad' if case == 'other_process' else 'modeld'
  proc = ns['PythonProcess'](name, 'unused', lambda *_: True)
  proc.proc = SimpleNamespace(exitcode=int(case != 'normal_exit'), pid=os.getpid() + int(case == 'wrong_pid'))
  proc.shutting_down = case == 'stopping'
  proc.process_factory = factory('default')
  cp = SimpleNamespace(brand='hyundai', carFingerprint='other' if case == 'other_car' else 'KIA_PV5', notCar=case == 'not_car')
  ns['ensure_running']([proc], True, CP=cp, not_run=[name] if case == 'blocked' else [])
  if case == 'blocked':
    assert not starts and not proc._spawn_next
    return
  assert starts == ['spawn' if case == 'active' else 'default']
  proc.proc = None
  proc.start()
  assert starts[-1] == 'default'
