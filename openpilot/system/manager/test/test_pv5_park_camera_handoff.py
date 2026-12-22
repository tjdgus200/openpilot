"""Exercise manager_thread camera handoff with fake process supervision."""
from types import SimpleNamespace as NS
from unittest.mock import Mock

import pytest

from openpilot.system.manager import manager, park_view


NOW = 20_000_000_000


class StopSupervision(Exception):
  pass


class FakeSubMaster(dict):
  def __init__(self, device, device_valid=True, device_fresh=True):
    if not hasattr(device, 'memoryUsagePercent'):
      device.memoryUsagePercent = 50
    super().__init__(deviceState=device,
                     carParams=NS(brand='hyundai', carFingerprint='KIA_PV5', notCar=False, passive=False),
                     pandaStates=[])
    self.updated = {'deviceState': True}
    self.valid = {'deviceState': device_valid, 'carParams': True}
    self.logMonoTime = {'deviceState': NOW - (1 if device_fresh else 1_500_000_000)}
    self.timeouts = []

  def update(self, timeout):
    self.timeouts.append(timeout)


class FakeProcess:
  def __init__(self, name, *, running=True, cmdline=None, shutting_down=False, exitcode=None):
    self.name = name
    if exitcode is not None:
      self.proc = NS(exitcode=exitcode, is_alive=lambda: False, pid=1234)
    else:
      self.proc = NS(exitcode=None, is_alive=lambda: True) if running else None
    self.cmdline = ['./camerad'] if cmdline is None else list(cmdline)
    self.enabled = True
    self.shutting_down = shutting_down
    self.stop_calls = []

  def stop(self, block=True):
    self.stop_calls.append(block)
    if not block:
      self.shutting_down = True

  def start(self):
    raise AssertionError('this manager cycle must not cold-start a fake process')


def run_manager_cycle(monkeypatch, stage, lens, *, selfdrived_running=True, camerad_running=True,
                      blocked=False, device_valid=True, device_fresh=True, wake_pending=False, camera_ready=True,
                      camerad_shutting_down=False, camerad_exitcode=None, initial_cmdline=None,
                      memory_percent=50, view_allowed=True, view_running=True, view_configured=True, view_blocked=False,
                      camera_consumer=None, view_deferred=False, qualifying=False, cold_handoff=False):
  started = stage in ('telemetry', 'normal')
  device = NS(started=started, pv5ParkOffroad=stage == 'deep', pv5ParkWakePending=wake_pending, pv5ParkCameraReady=camera_ready,
              thermalStatus=0, startedMonoTime=1, memoryUsagePercent=memory_percent)
  sm = FakeSubMaster(device, device_valid, device_fresh)
  params = NS(get=lambda key: 'test-dongle' if key == 'DongleId' else None,
              get_bool=lambda _key: False, clear_all=Mock(), put_bool=Mock())
  camera = FakeProcess('camerad', running=camerad_running,
                       cmdline=initial_cmdline, shutting_down=camerad_shutting_down,
                       exitcode=camerad_exitcode)
  selfdrived = FakeProcess('selfdrived', running=selfdrived_running)
  viewer = FakeProcess('pv5_park_view', running=view_running)
  processes = {'camerad': camera, 'selfdrived': selfdrived, viewer.name: viewer}
  if camera_consumer is not None:
    processes[camera_consumer.name] = camera_consumer
  allow_viewer_start = (view_allowed and view_configured and not view_blocked
                        and (view_running or not (view_deferred or (device_valid and device_fresh and memory_percent > 90))))
  telemetry = NS(active=stage == 'telemetry', watching=stage == 'telemetry' or qualifying,
                 update=lambda *_args: stage == 'telemetry')
  supervisor_calls = []
  clear_camera_lease = Mock()
  view_lease = Mock(deadline=None)
  view_lease.publish.side_effect = lambda deadline: setattr(view_lease, 'deadline', deadline) or True

  def fake_supervisor(_processes, _started, **kwargs):
    if 'extra_running' not in kwargs:
      assert not _started
      view_lease.revoke.assert_called_once_with()
      view_lease.publish.assert_not_called()
      return []  # manager_thread's initial cold start
    supervisor_calls.append((_started, kwargs))
    blocked_camera = 'camerad' in kwargs['not_run']
    live = (camera.proc is not None and camera.proc.exitcode is None
            and camera.proc.is_alive() and not camera.shutting_down)
    retained = 'camerad' in kwargs.get('retain_running', ()) and live
    existing_ok = 'camerad' not in kwargs.get('only_if_running', ()) or live
    wanted = not blocked_camera and existing_ok and (_started or retained or 'camerad' in kwargs['extra_running'])
    assert ('pv5_park_view' in kwargs['extra_running']) is allow_viewer_start
    assert ('pv5_park_view' in kwargs.get('only_if_running', ())) is (
      allow_viewer_start and (view_deferred or (device_valid and device_fresh and memory_percent > 90)))
    revoked = view_running and not view_blocked and not allow_viewer_start
    assert viewer.stop_calls == ([False] if revoked else [])
    if revoked or (allow_viewer_start and not view_running):
      clear_camera_lease.assert_called_once_with()
    else:
      clear_camera_lease.assert_not_called()
    raise StopSupervision((wanted, tuple(camera.cmdline), tuple(kwargs['not_run']),
                           tuple(kwargs.get('retain_running', ())),
                           tuple(name for name in kwargs['extra_running'] if name != 'pv5_park_view'),
                           tuple(name for name in kwargs.get('only_if_running', ()) if name != viewer.name)))

  monkeypatch.setattr(manager, 'Params', lambda *_args: params)
  monkeypatch.setattr(manager, 'messaging', NS(
    SubMaster=lambda *_args, **_kwargs: sm,
    PubMaster=lambda *_args: NS(send=Mock())))
  monkeypatch.setattr(manager, 'managed_processes', processes)
  monkeypatch.setattr(manager, 'ParkTelemetry', lambda: telemetry)
  if cold_handoff:
    handoff = manager.ParkInferenceHandoff()
    handoff.cold = True
    monkeypatch.setattr(manager, 'ParkInferenceHandoff', lambda: handoff)
  monkeypatch.setattr(manager, 'XiaogeStartupGate', lambda: NS(update=lambda *_args: True))
  monkeypatch.setattr(manager, 'ensure_running', fake_supervisor)
  monkeypatch.setattr(manager, 'park_view_configured', lambda: view_configured)
  monkeypatch.setattr(manager, 'ParkViewAdmission',
                      lambda: NS(watching=False, update=lambda *_args: (NOW + 1, NOW + 1) if view_allowed else None))
  monkeypatch.setattr(manager, 'ParkViewAdmissionLease', lambda: view_lease)
  monkeypatch.setattr(manager, 'camera_lease_lens', lambda: lens)
  monkeypatch.setattr(manager, 'clear_camera_lease', clear_camera_lease)
  monkeypatch.setattr(manager, 'time', NS(monotonic_ns=lambda: NOW))
  monkeypatch.setattr(manager, 'cloudlog', Mock())
  monkeypatch.setattr(manager, 'write_onroad_params', Mock())
  monkeypatch.setattr(manager, 'clear_ignition_on_params', Mock())
  monkeypatch.setenv('BLOCK', ','.join(name for name, is_blocked in (('camerad', blocked), (viewer.name, view_blocked))
                                      if is_blocked))
  monkeypatch.delenv('NOBOARD', raising=False)

  with pytest.raises(StopSupervision) as stop:
    manager.manager_thread(NS(update=lambda *_args: False))
  assert len(supervisor_calls) == 1
  assert sm.timeouts == [100 if qualifying or stage == 'telemetry' or (view_running and not view_blocked) else 1000]
  if allow_viewer_start:
    view_lease.publish.assert_called_once_with((NOW + 1, NOW + 1))
  else:
    view_lease.publish.assert_not_called()
  return stop.value.args[0]


def test_camera_request_waits_until_hardware_confirms_cluster_restore(monkeypatch):
  for ready in (False, True):
    wanted, _, stopped, _, extra, _ = run_manager_cycle(
      monkeypatch, 'deep', 'wide', selfdrived_running=False, camerad_running=False, camera_ready=ready)
    assert wanted is ready
    assert ('camerad' in extra) is ready
    assert ('camerad' in stopped) is not ready
    assert set(manager.PARK_DASHBOARD_STOP) <= set(stopped)


def test_only_if_running_is_checked_after_reaping_a_raced_camera_exit():
  class ExitedProcess:
    name = 'camerad'
    enabled = True
    restart_if_crash = False
    shutting_down = False

    def __init__(self):
      self.proc = NS(exitcode=1, pid=99)
      self.starts = 0

    @staticmethod
    def should_run(*_args):
      return True

    def stop(self, block=False):
      self.proc = None

    def start(self):
      self.starts += 1

  process = ExitedProcess()
  manager.ensure_running([process], True, only_if_running=('camerad',))
  assert process.starts == 0
  assert process.proc is None

  # Existing callers retain their old behavior when the option is omitted.
  default_process = ExitedProcess()
  manager.ensure_running([default_process], True)
  assert default_process.starts == 1


@pytest.mark.parametrize('lens', ['road', 'wide', 'driver'])
def test_onroad_telemetry_lease_preserves_normal_road_camera_profile(monkeypatch, lens):
  wanted, cmdline, not_run, _retain, extra, _only = run_manager_cycle(monkeypatch, 'telemetry', lens)
  assert wanted
  assert cmdline == ('./camerad',)
  assert 'camerad' not in not_run
  assert 'modeld' in not_run
  assert extra == ()


def test_park_telemetry_camera_crash_is_deferred(monkeypatch):
  wanted, _cmdline, not_run, _retain, _extra, _only = run_manager_cycle(
    monkeypatch, 'telemetry', 'road', camerad_running=False, camerad_exitcode=1)
  assert 'camerad' in not_run
  assert not wanted


@pytest.mark.parametrize(('memory_percent', 'wanted'), [(89, True), (90, True), (91, False)])
def test_deep_park_cold_camera_start_respects_memory_threshold(monkeypatch, memory_percent, wanted):
  actual, _cmdline, not_run, _retain, _extra, only = run_manager_cycle(
    monkeypatch, 'deep', 'wide', selfdrived_running=False,
    camerad_running=False, memory_percent=memory_percent)
  assert actual is wanted
  assert 'camerad' not in not_run
  assert only == (('camerad',) if memory_percent > 90 else ())


@pytest.mark.parametrize(('stage', 'camera_running'), [('deep', False), ('telemetry', False), ('telemetry', True)])
def test_park_camera_waits_for_stopping_buffer_consumers(monkeypatch, stage, camera_running):
  worker = FakeProcess('modeld')
  wanted, _cmdline, not_run, _retain, _extra, only = run_manager_cycle(
    monkeypatch, stage, 'road', selfdrived_running=False, camerad_running=camera_running,
    camera_consumer=worker, view_deferred=True)
  assert worker.name in not_run and only == ('camerad',)
  assert wanted is camera_running

  worker.proc.exitcode = 0
  wanted, _cmdline, _not_run, _retain, _extra, only = run_manager_cycle(
    monkeypatch, stage, 'road', selfdrived_running=False, camerad_running=camera_running,
    camera_consumer=worker)
  assert wanted and only == ()


def test_driving_camera_does_not_wait_for_park_buffer_gate(monkeypatch):
  worker = FakeProcess('modeld', shutting_down=True)
  wanted, cmdline, not_run, _retain, _extra, only = run_manager_cycle(
    monkeypatch, 'normal', 'road', camerad_running=False, camera_consumer=worker)
  assert wanted and cmdline == ('./camerad',) and 'camerad' not in not_run and only == ()


@pytest.mark.parametrize(('cold_handoff', 'shutting_down', 'exitcode', 'camera_running', 'camera_wanted'), [
  (True, True, None, False, False),   # The retiring encoder still owns old camera buffers.
  (True, True, 0, False, True),       # Its child exited before this supervision cycle.
  (True, False, None, False, True),   # A non-retiring process is part of normal driving.
  (True, True, None, True, True),     # An existing full-profile camera needs no cold allocation.
  (False, True, None, False, True),   # The special handoff never gates ordinary driving.
])
def test_driving_camera_cold_park_handoff(monkeypatch, cold_handoff, shutting_down, exitcode,
                                         camera_running, camera_wanted):
  encoder = FakeProcess('encoderd', shutting_down=shutting_down, exitcode=exitcode)
  wanted, cmdline, not_run, _retain, _extra, only = run_manager_cycle(
    monkeypatch, 'normal', None, camerad_running=camera_running, camera_consumer=encoder,
    view_running=False, view_allowed=False, cold_handoff=cold_handoff)
  assert cmdline == ('./camerad',)
  assert 'camerad' not in not_run
  assert wanted is camera_wanted
  if not camera_running:
    assert ('camerad' in only) is not camera_wanted


@pytest.mark.parametrize(('memory_percent', 'fresh'), [(90, True), (91, True), (91, False)])
def test_cold_viewer_start_checks_fresh_memory_pressure(monkeypatch, memory_percent, fresh):
  wanted, _cmdline, _not_run, _retain, _extra, only = run_manager_cycle(
    monkeypatch, 'deep', 'road', selfdrived_running=False, view_running=False,
    memory_percent=memory_percent, device_fresh=fresh)
  assert not wanted and only == ()


def test_pressure_clear_admits_cold_camera_start():
  device = NS(memoryUsagePercent=91)
  process = NS(proc=NS(exitcode=1, pid=42), shutting_down=False)
  retry = manager.ParkCameraRetryGate(cooldown_ns=30)
  assert manager.park_camera_memory_pressured(device, True, NOW - 1, NOW)
  assert retry.defer(process, NOW)
  process.proc = None  # generic supervision reaped the crash
  device.memoryUsagePercent = 90
  assert not manager.park_camera_memory_pressured(device, True, NOW, NOW + 1)
  assert retry.defer(process, NOW + 1)
  assert not retry.defer(process, NOW + 30)


def test_live_same_profile_park_camera_continues_under_memory_pressure(monkeypatch):
  wanted, _cmdline, not_run, retain, extra, only = run_manager_cycle(
    monkeypatch, 'deep', 'wide', selfdrived_running=False,
    initial_cmdline=['./camerad', '--park-view', 'wide'], memory_percent=93)
  assert wanted
  assert 'camerad' not in not_run
  assert extra == ('camerad',)
  assert only == ('camerad',)


def test_live_full_camera_continues_during_telemetry_memory_pressure(monkeypatch):
  wanted, cmdline, not_run, _retain, extra, only = run_manager_cycle(
    monkeypatch, 'telemetry', 'road', memory_percent=93)
  assert wanted
  assert cmdline == ('./camerad',)
  assert 'camerad' not in not_run
  assert extra == ()
  assert only == ('camerad',)


def test_pressure_profile_switch_does_not_cold_start_wrong_profile(monkeypatch):
  wanted, cmdline, not_run, _retain, extra, only = run_manager_cycle(
    monkeypatch, 'deep', 'wide', selfdrived_running=False, memory_percent=93)
  assert not wanted
  assert cmdline == ('./camerad', '--park-view', 'wide')
  assert 'camerad' not in not_run
  assert extra == ('camerad',)  # The lease requests this profile, but only a live child may continue.
  assert only == ('camerad',)


def test_camera_crash_does_not_delay_normal_driving_startup(monkeypatch):
  wanted, _cmdline, not_run, _retain, _extra, _only = run_manager_cycle(
    monkeypatch, 'normal', 'road', camerad_running=False, camerad_exitcode=1)
  assert 'camerad' not in not_run
  assert wanted


def test_pressure_does_not_delay_driving_camera_startup(monkeypatch):
  wanted, _cmdline, not_run, _retain, _extra, only = run_manager_cycle(
    monkeypatch, 'normal', 'wide', camerad_running=False, memory_percent=93)
  assert wanted
  assert 'camerad' not in not_run
  assert only == ()


def test_retry_cooldown_only_delays_cold_starts_after_camera_recovery():
  gate = manager.ParkCameraRetryGate(cooldown_ns=30)
  process = NS(proc=NS(exitcode=1, pid=7), shutting_down=False)
  assert gate.defer(process, 100)
  # Generic supervision reaps the exited child in that tick.
  process.proc = None
  assert gate.defer(process, 120)
  # Driving can restore a healthy full-profile child before the cooldown ends.
  process.proc = NS(exitcode=None, is_alive=lambda: True, pid=8)
  assert not gate.defer(process, 121)
  # Re-parking with this already-running healthy camera must preserve it.
  assert not gate.defer(process, 122)
  process.proc = None
  assert not gate.defer(process, 130)

  # A later failure gets its own bounded cold-start delay.
  process.proc = NS(exitcode=1, pid=9)
  assert gate.defer(process, 131)
  process.proc = None
  assert gate.defer(process, 132)


def test_intentional_camera_stop_does_not_start_retry_cooldown():
  gate = manager.ParkCameraRetryGate(cooldown_ns=30)
  process = NS(proc=NS(exitcode=0, pid=7), shutting_down=True)
  assert not gate.defer(process, 100)


@pytest.mark.parametrize('camera_state', ['running', 'stopped', 'shutting_down'])
def test_deep_park_handoff_waits_until_selfdrived_exits(monkeypatch, camera_state):
  wanted, cmdline, not_run, retain, extra, _only = run_manager_cycle(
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
  wanted, cmdline, not_run, retain, extra, _only = run_manager_cycle(
    monkeypatch, 'deep', 'wide', selfdrived_running=False)
  assert wanted
  assert cmdline == ('./camerad', '--park-view', 'wide')
  assert 'modeld' in not_run and 'camerad' not in not_run
  assert retain == ('dmonitoringd',)
  assert extra == ('camerad',)


def test_deep_park_camera_crash_is_deferred(monkeypatch):
  wanted, _cmdline, not_run, _retain, _extra, _only = run_manager_cycle(
    monkeypatch, 'deep', 'wide', selfdrived_running=False,
    camerad_running=False, camerad_exitcode=1)
  assert 'camerad' in not_run
  assert not wanted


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
  wanted, cmdline, not_run, _retain, extra, _only = run_manager_cycle(
    monkeypatch, stage, lens, **kwargs)
  assert 'camerad' in not_run
  assert extra == ()
  assert not wanted
  assert cmdline == ('./camerad',)


def test_return_onroad_restores_normal_full_camera_profile(monkeypatch):
  wanted, cmdline, not_run, _retain, extra, _only = run_manager_cycle(
    monkeypatch, 'normal', 'driver', initial_cmdline=['./camerad', '--park-view', 'driver'])
  assert wanted and cmdline == ('./camerad',)
  assert 'camerad' not in not_run
  assert extra == ()


def test_old_camera_lease_cannot_keep_a_camera_running_without_view_admission(monkeypatch):
  wanted, cmdline, not_run, _retain, extra, _only = run_manager_cycle(
    monkeypatch, 'deep', 'wide', selfdrived_running=False, view_allowed=False)
  assert not wanted and cmdline == ('./camerad',)
  assert 'camerad' in not_run and extra == ()


@pytest.mark.parametrize('view_configured,view_blocked', [(True, False), (False, False), (True, True)])
def test_cold_viewer_admission_is_scoped_and_clears_old_lease(monkeypatch, view_configured, view_blocked):
  wanted, cmdline, not_run, _retain, extra, _only = run_manager_cycle(
    monkeypatch, 'deep', 'wide', selfdrived_running=False, view_running=False,
    view_configured=view_configured, view_blocked=view_blocked)
  assert not wanted and cmdline == ('./camerad',)
  assert 'camerad' in not_run and extra == ()


@pytest.mark.parametrize('late_enrollment', [False, True])
def test_manager_grants_after_park_dwell_revokes_and_allows_repark(monkeypatch, late_enrollment):
  tick = 100_000_000
  boot_offset = 20_000_000_000
  threshold_index = 1 + park_view.PARK_VIEW_DWELL_NS // tick
  # Routine deviceState ticks are at indices divisible by 5. The dwell
  # threshold occurs between those ticks and must be able to start the viewer.
  grant_index = threshold_index + 4 if late_enrollment else threshold_index
  drive_index = grant_index + 1
  exit_index = drive_index + 2
  repark_index = exit_index + 1
  reopen_index = repark_index + park_view.PARK_VIEW_DWELL_NS // tick
  device = NS(started=True, startedMonoTime=1, pv5ParkOffroad=False, pv5ParkWakePending=False)
  sm = FakeSubMaster(device)
  sm['carState'] = NS(gearShifter='drive', canValid=True, canTimeout=False, standstill=True, vEgo=0., vEgoRaw=0., gasPressed=False)
  sm['carControl'] = NS(enabled=False, latActive=False, longActive=False)
  sm['selfdriveState'] = NS(enabled=False, active=False, state='disabled')
  sm['pandaStates'] = [NS(pandaType='redPanda', ignitionLine=True, ignitionCan=False)]
  sm.valid = dict.fromkeys(sm, True)
  sm.logMonoTime['carParams'] = 1
  camera = FakeProcess('camerad', running=False)
  viewer = FakeProcess('pv5_park_view', running=False)
  camera.get_process_state_msg = viewer.get_process_state_msg = Mock()
  events = []
  camera_lease = None
  viewer_pids = []
  view_lease = NS(deadline=(NOW + 1, NOW + boot_offset + 1))

  def poll_index():
    return len(sm.timeouts) - 1

  def now_ns():
    return NOW + poll_index() * tick

  def poll(timeout):
    nonlocal camera_lease
    sm.timeouts.append(timeout)
    index = poll_index()
    sm.updated['deviceState'] = index % 5 == 0 or index in (1, repark_index)
    if sm.updated['deviceState']:
      sm.logMonoTime['deviceState'] = now_ns() - 1
    for service in ('carState', 'carControl', 'selfdriveState'):
      sm.logMonoTime[service] = now_ns() - 1
    sm.logMonoTime['pandaStates'] = now_ns() + boot_offset - 1
    sm['carState'].gearShifter = 'park' if 1 <= index <= grant_index or index >= repark_index else 'drive'
    if index == drive_index + 1:
      # An in-flight atomic camera lease write wins the first unlink while the
      # killed child is still being retired.
      camera_lease = 'driver'
    if index == exit_index:
      assert camera_lease == 'driver'
      # Generic supervision can reap the old child between watcher ticks.
      viewer.proc = None
      viewer.shutting_down = False

  def publish(deadline):
    assert poll_index() in (grant_index, reopen_index)
    view_lease.deadline = deadline
    events.append('grant')
    return True

  def revoke():
    view_lease.deadline = None
    events.append('revoke')

  def clear_camera():
    nonlocal camera_lease
    camera_lease = None
    events.append('clear_camera')

  def supervise(_processes, _started, **kwargs):
    if 'extra_running' not in kwargs:
      assert events == ['revoke']  # A stale grant is gone before cold supervision.
      return []
    if kwargs['extra_running'] == (viewer.name,):
      assert view_lease.deadline is not None
      assert viewer.proc is None
      assert camera_lease is None
      pid = len(viewer_pids) + 1
      viewer_pids.append(pid)
      viewer.proc = NS(pid=pid, exitcode=None, is_alive=lambda: True)
      if poll_index() == reopen_index:
        raise StopSupervision
      return [viewer]
    if poll_index() <= grant_index:
      assert events == ['revoke']
      return []
    assert _started and 'camerad' not in kwargs['not_run']
    assert camera.cmdline == ['./camerad']
    assert view_lease.deadline is None
    if poll_index() == drive_index:
      assert not sm.updated['deviceState']
      assert viewer.stop_calls == [False]
      assert events == ['revoke', 'grant', 'clear_camera', 'revoke', 'clear_camera']
    if poll_index() >= exit_index:
      assert camera_lease is None
    return []

  sm.update = poll
  view_lease.publish = publish
  view_lease.revoke = revoke
  params = NS(get=lambda _key: 'test-dongle', get_bool=lambda _key: False, clear_all=Mock())
  monkeypatch.setattr(manager, 'Params', lambda *_args: params)
  monkeypatch.setattr(manager, 'messaging', NS(SubMaster=lambda *_args, **_kwargs: sm,
                                               PubMaster=lambda *_args: NS(send=Mock()),
                                               new_message=lambda *_args, **_kwargs: NS(managerState=NS())))
  monkeypatch.setattr(manager, 'managed_processes', {camera.name: camera, viewer.name: viewer})
  monkeypatch.setattr(manager, 'ParkTelemetry', lambda: NS(active=False, watching=False, update=lambda *_args: False))
  monkeypatch.setattr(manager, 'XiaogeStartupGate', lambda: NS(update=lambda *_args: False))
  monkeypatch.setattr(manager, 'ensure_running', supervise)
  monkeypatch.setattr(manager, 'park_view_configured', lambda: not late_enrollment or poll_index() > threshold_index)
  monkeypatch.setattr(park_view, '_boot_time_ns', lambda now: now + boot_offset)
  monkeypatch.setattr(manager, 'ParkViewAdmissionLease', lambda: view_lease)
  monkeypatch.setattr(manager, 'camera_lease_lens', lambda: camera_lease)
  monkeypatch.setattr(manager, 'clear_camera_lease', clear_camera)
  monkeypatch.setattr(manager, 'time', NS(monotonic_ns=now_ns))
  monkeypatch.setattr(manager, 'cloudlog', Mock())
  monkeypatch.setattr(manager, 'write_onroad_params', Mock())
  monkeypatch.setattr(manager, 'clear_ignition_on_params', Mock())
  monkeypatch.setenv('BLOCK', '')

  with pytest.raises(StopSupervision):
    manager.manager_thread(NS(update=lambda *_args: False))
  assert sm.timeouts[:exit_index + 1] == [1000, 1000] + [100] * (exit_index - 1)
  assert events == ['revoke', 'grant', 'clear_camera', 'revoke', 'clear_camera', 'clear_camera', 'grant', 'clear_camera']
  assert viewer_pids == [1, 2]



def test_park_view_failed_starts_follow_normal_supervision_until_revocation(monkeypatch):
  from openpilot.system.manager import process

  sm = FakeSubMaster(NS(started=True, pv5ParkOffroad=False, pv5ParkWakePending=False))
  camera = FakeProcess('camerad', running=False)
  camera.enabled = False
  camera.get_process_state_msg = Mock()
  viewer = process.PythonProcess('pv5_park_view', 'unused', lambda *_args: False, sigkill=True)
  viewer.get_process_state_msg = Mock()
  children = []
  starts = []
  signals = []
  publications = []
  manager_states = []
  crash_reports = Mock()

  def tick():
    return len(sm.timeouts) - 1

  def poll(timeout):
    sm.timeouts.append(timeout)
    sm.updated['deviceState'] = tick() % 5 == 0
    if tick() == 24:
      assert viewer.proc is children[-1] and viewer.shutting_down
      viewer.proc.exitcode = -int(process.signal.SIGKILL)
    if tick() == 26:
      raise StopSupervision

  def new_child(**_kwargs):
    child = NS(pid=len(children) + 1, exitcode=None, is_alive=lambda: child.exitcode is None)

    def start():
      starts.append(tick())
      if child.pid < 3:
        child.exitcode = 1

    child.start = start
    children.append(child)
    return child

  view_lease = NS(deadline=None)

  def publish(deadline):
    publications.append(tick())
    view_lease.deadline = deadline
    return True

  view_lease.publish = publish
  view_lease.revoke = lambda: setattr(view_lease, 'deadline', None)
  clear_camera = Mock()
  params = NS(get=lambda key: 'test-dongle' if key == 'DongleId' else None,
              get_bool=lambda _key: False, clear_all=Mock())
  sm.update = poll
  viewer.process_factory = new_child
  viewer.signal = lambda sig: signals.append((tick(), sig))

  # Exercise the Linux stop policy with simulated signals, including on a PC.
  monkeypatch.setattr(process, 'signal', NS(SIGKILL=9))
  monkeypatch.setattr(process, 'cloudlog', Mock())
  monkeypatch.setattr(process, 'flush_crash_reports', Mock())
  monkeypatch.setattr(process, 'report_process_exit', crash_reports)
  monkeypatch.setattr(manager, 'Params', lambda *_args: params)
  monkeypatch.setattr(manager, 'messaging', NS(SubMaster=lambda *_args, **_kwargs: sm,
                                               PubMaster=lambda *_args: NS(send=lambda *_args: manager_states.append(tick())),
                                               new_message=lambda *_args, **_kwargs: NS(managerState=NS())))
  monkeypatch.setattr(manager, 'managed_processes', {camera.name: camera, viewer.name: viewer})
  monkeypatch.setattr(manager, 'ParkTelemetry', lambda: NS(active=False, watching=False, update=lambda *_args: False))
  monkeypatch.setattr(manager, 'XiaogeStartupGate', lambda: NS(update=lambda *_args: True))
  monkeypatch.setattr(manager, 'ParkViewAdmission',
                      lambda: NS(watching=False, update=lambda *_args: None if tick() == 11 else (NOW + 1, NOW + 1)))
  monkeypatch.setattr(manager, 'ParkViewAdmissionLease', lambda: view_lease)
  monkeypatch.setattr(manager, 'park_view_configured', lambda: True)
  monkeypatch.setattr(manager, 'clear_camera_lease', clear_camera)
  monkeypatch.setattr(manager, 'time', NS(monotonic_ns=lambda: NOW + tick() * 100_000_000))
  monkeypatch.setattr(manager, 'cloudlog', Mock())
  monkeypatch.setattr(manager, 'write_onroad_params', Mock())
  monkeypatch.setenv('BLOCK', '')

  with pytest.raises(StopSupervision):
    manager.manager_thread(NS(update=lambda *_args: False))

  assert starts == [0, 5, 10, 25], starts
  assert signals == [(11, process.signal.SIGKILL)]
  assert sm.timeouts[11:25] == [100] * 14
  assert not set(range(11, 24)).intersection(publications)
  assert {11, 15, 20}.issubset(manager_states)
  assert crash_reports.call_count == 2
  assert viewer.proc is children[-1] and not viewer.shutting_down


@pytest.mark.parametrize('stage', ['telemetry', 'deep'])
@pytest.mark.parametrize('name', ['modeld', 'dmonitoringmodeld', 'signalcolord'])
def test_park_frees_inference_before_a_cold_viewer(monkeypatch, stage, name):
  worker = FakeProcess(name)
  _, _, not_run, _, _, _ = run_manager_cycle(monkeypatch, stage, None, view_running=False, camera_consumer=worker,
                                             view_deferred=True)
  assert name in not_run and worker.stop_calls == [False]
  worker.proc.exitcode = 0
  run_manager_cycle(monkeypatch, stage, None, view_running=False, camera_consumer=worker)


def test_view_dwell_winning_race_cannot_stop_onroad_inference(monkeypatch):
  worker = FakeProcess('modeld')
  wanted, _, not_run, _, _, _ = run_manager_cycle(monkeypatch, 'normal', None, view_running=False, camera_consumer=worker,
                                                  view_deferred=True, qualifying=True)
  assert wanted and worker.name not in not_run and not worker.stop_calls
  run_manager_cycle(monkeypatch, 'normal', None, view_running=False, camera_consumer=worker)
  assert not worker.stop_calls
