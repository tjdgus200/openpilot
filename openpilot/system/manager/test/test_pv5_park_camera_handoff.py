"""Exercise manager_thread camera handoff with fake process supervision."""
from types import SimpleNamespace as NS
from unittest.mock import Mock

import pytest

from openpilot.system.manager import manager


NOW = 20_000_000_000


class StopSupervision(Exception):
  pass


class FakeSubMaster(dict):
  def __init__(self, device, device_valid=True, device_fresh=True):
    super().__init__(deviceState=device,
                     carParams=NS(brand='hyundai', carFingerprint='KIA_PV5', notCar=False, passive=False),
                     pandaStates=[])
    self.updated = {'deviceState': True}
    self.valid = {'deviceState': device_valid, 'carParams': True}
    self.logMonoTime = {'deviceState': NOW - (1 if device_fresh else 1_500_000_000)}

  def update(self, _timeout):
    return None


class FakeProcess:
  def __init__(self, name, *, running=True, cmdline=None, shutting_down=False):
    self.name = name
    self.proc = NS(exitcode=None, is_alive=lambda: True) if running else None
    self.cmdline = ['./camerad'] if cmdline is None else list(cmdline)
    self.enabled = True
    self.shutting_down = shutting_down
    self.stop_calls = []

  def stop(self, block=True):
    self.stop_calls.append(block)

  def start(self):
    raise AssertionError('this manager cycle must not cold-start a fake process')


def run_manager_cycle(monkeypatch, stage, lens, *, selfdrived_running=True, camerad_running=True,
                      blocked=False, device_valid=True, device_fresh=True, wake_pending=False,
                      camerad_shutting_down=False, initial_cmdline=None):
  started = stage in ('telemetry', 'normal')
  device = NS(started=started, pv5ParkOffroad=stage == 'deep', pv5ParkWakePending=wake_pending,
              thermalStatus=0, startedMonoTime=1)
  sm = FakeSubMaster(device, device_valid, device_fresh)
  params = NS(get=lambda key: 'test-dongle' if key == 'DongleId' else None,
              get_bool=lambda _key: False, clear_all=Mock(), put_bool=Mock())
  camera = FakeProcess('camerad', running=camerad_running,
                       cmdline=initial_cmdline, shutting_down=camerad_shutting_down)
  selfdrived = FakeProcess('selfdrived', running=selfdrived_running)
  processes = {'camerad': camera, 'selfdrived': selfdrived}
  telemetry = NS(active=stage == 'telemetry', watching=True,
                 update=lambda *_args: stage == 'telemetry')
  supervisor_calls = []

  def fake_supervisor(_processes, _started, **kwargs):
    if 'extra_running' not in kwargs:
      return []  # manager_thread's initial cold start
    supervisor_calls.append((_started, kwargs))
    blocked_camera = 'camerad' in kwargs['not_run']
    retained = 'camerad' in kwargs.get('retain_running', ()) and camerad_running
    wanted = not blocked_camera and (_started or retained or 'camerad' in kwargs['extra_running'])
    raise StopSupervision((wanted, tuple(camera.cmdline), tuple(kwargs['not_run']),
                           tuple(kwargs.get('retain_running', ())), tuple(kwargs['extra_running'])))

  monkeypatch.setattr(manager, 'Params', lambda *_args: params)
  monkeypatch.setattr(manager, 'messaging', NS(
    SubMaster=lambda *_args, **_kwargs: sm,
    PubMaster=lambda *_args: NS(send=Mock())))
  monkeypatch.setattr(manager, 'managed_processes', processes)
  monkeypatch.setattr(manager, 'ParkTelemetry', lambda: telemetry)
  monkeypatch.setattr(manager, 'XiaogeStartupGate', lambda: NS(update=lambda *_args: True))
  monkeypatch.setattr(manager, 'ensure_running', fake_supervisor)
  monkeypatch.setattr(manager, 'camera_lease_lens', lambda: lens)
  monkeypatch.setattr(manager, 'time', NS(monotonic_ns=lambda: NOW))
  monkeypatch.setattr(manager, 'cloudlog', Mock())
  monkeypatch.setattr(manager, 'write_onroad_params', Mock())
  monkeypatch.setattr(manager, 'clear_ignition_on_params', Mock())
  monkeypatch.setenv('BLOCK', 'camerad' if blocked else '')
  monkeypatch.delenv('NOBOARD', raising=False)

  with pytest.raises(StopSupervision) as stop:
    manager.manager_thread(NS(update=lambda *_args: False))
  assert len(supervisor_calls) == 1
  return stop.value.args[0]


@pytest.mark.parametrize('lens', ['road', 'wide', 'driver'])
def test_onroad_telemetry_lease_preserves_normal_road_camera_profile(monkeypatch, lens):
  wanted, cmdline, not_run, _retain, extra = run_manager_cycle(monkeypatch, 'telemetry', lens)
  assert wanted
  assert cmdline == ('./camerad',)
  assert 'camerad' not in not_run
  assert 'modeld' in not_run
  assert extra == ()


@pytest.mark.parametrize('camera_state', ['running', 'stopped', 'shutting_down'])
def test_deep_park_handoff_waits_until_selfdrived_exits(monkeypatch, camera_state):
  wanted, cmdline, not_run, retain, extra = run_manager_cycle(
    monkeypatch, 'deep', 'wide', selfdrived_running=True,
    camerad_running=camera_state != 'stopped', camerad_shutting_down=camera_state == 'shutting_down')
  assert cmdline == ('./camerad',)
  assert 'modeld' in not_run
  assert extra == ()
  if camera_state == 'running':
    assert wanted and 'camerad' not in not_run and 'camerad' in retain
  else:
    assert not wanted and 'camerad' in not_run


def test_deep_park_selects_leased_camera_after_selfdrived_exits(monkeypatch):
  wanted, cmdline, not_run, retain, extra = run_manager_cycle(
    monkeypatch, 'deep', 'wide', selfdrived_running=False)
  assert wanted
  assert cmdline == ('./camerad', '--park-view', 'wide')
  assert 'modeld' in not_run and 'camerad' not in not_run
  assert retain == ('dmonitoringd',)
  assert extra == ('camerad',)


@pytest.mark.parametrize('stage,lens,kwargs', [
  ('telemetry', None, {}),
  ('telemetry', 'unsupported', {}),
  ('telemetry', 'wide', {'blocked': True}),
  ('deep', None, {}),
  ('deep', 'road', {'device_valid': False}),
  ('deep', 'road', {'device_fresh': False}),
  ('deep', 'driver', {'wake_pending': True}),
])
def test_missing_or_unqualified_lease_preserves_manager_camera_stop(stage, lens, kwargs, monkeypatch):
  wanted, cmdline, not_run, _retain, extra = run_manager_cycle(
    monkeypatch, stage, lens, **kwargs)
  assert 'camerad' in not_run
  assert extra == ()
  assert not wanted
  assert cmdline == ('./camerad',)


def test_return_onroad_restores_normal_full_camera_profile(monkeypatch):
  wanted, cmdline, not_run, _retain, extra = run_manager_cycle(
    monkeypatch, 'normal', 'driver', initial_cmdline=['./camerad', '--park-view', 'driver'])
  assert wanted and cmdline == ('./camerad',)
  assert 'camerad' not in not_run
  assert extra == ()
