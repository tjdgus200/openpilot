from types import SimpleNamespace

import pytest

from openpilot.system.manager import manager
from openpilot.system.manager import process as manager_process
from openpilot.system.manager.process import NativeProcess


class FakeProcess:
  def __init__(self, cmdline=None):
    self.cmdline = ['./camerad'] if cmdline is None else cmdline
    self.proc = None
    self.shutting_down = False
    self.stop_calls = []
    self.launched_cmdlines = []

  def stop(self, block=True):
    self.stop_calls.append(block)
    if self.proc is None:
      return
    if self.proc.exitcode is not None:
      self.proc = None
      self.shutting_down = False
    else:
      self.shutting_down = True

  def start(self):
    self.launched_cmdlines.append(list(self.cmdline))
    self.proc = SimpleNamespace(exitcode=None)
    self.shutting_down = False


def install_fake(monkeypatch, process):
  monkeypatch.setattr(manager, 'managed_processes', {'camerad': process})
  calls = []

  def ensure(procs, started, **kwargs):
    calls.append((started, kwargs, process.cmdline, process.proc))
    return []

  monkeypatch.setattr(manager, 'ensure_running', ensure)
  return calls


def install_native_process(monkeypatch):
  launches = []
  children = []
  signals = []

  class MockChild:
    def __init__(self, name, target, args):
      self.name, self.target, self.args = name, target, args
      self.exitcode = None
      self.pid = 100 + len(children)

    def start(self):
      self.argv = list(self.args[0])
      launches.append(self.argv)
      children.append(self)

    def is_alive(self):
      return self.exitcode is None

    def join(self, timeout=None):
      pass

  process = NativeProcess('camerad', 'openpilot/system/camerad', ['./camerad'],
                          lambda started, _params, _cp: started)
  monkeypatch.setattr(manager, 'managed_processes', {'camerad': process})
  monkeypatch.setattr(manager_process, 'Process', MockChild)
  monkeypatch.setattr(manager_process, 'flush_crash_reports', lambda: None)
  monkeypatch.setattr(manager_process.os, 'kill', lambda pid, sig: signals.append((pid, sig)))
  return process, launches, children, signals


@pytest.mark.parametrize('lens,expected', [
  ('road', ['./camerad', '--park-view', 'road']),
  ('wide', ['./camerad', '--park-view', 'wide']),
  ('driver', ['./camerad', '--park-view', 'driver']),
])
def test_selected_lens_uses_explicit_child_profile(monkeypatch, lens, expected):
  process = FakeProcess()
  calls = install_fake(monkeypatch, process)

  manager.ensure_running_with_park_camera(False, None, None, [], (), lens)

  assert process.cmdline == expected
  assert calls[-1][1]['extra_running'] == ('camerad',)


def test_profile_switch_waits_for_old_child_reap_before_relaunch(monkeypatch):
  process, launches, children, signals = install_native_process(monkeypatch)
  ensure_running = manager.ensure_running

  manager.ensure_running_with_park_camera(False, None, None, [], (), 'road')
  old_child = process.proc
  assert launches == [['./camerad', '--park-view', 'road']]

  # Request wide while road is still alive; the old argv is not relaunched.
  manager.ensure_running_with_park_camera(False, None, None, [], (), 'wide')
  assert process.cmdline == ['./camerad', '--park-view', 'wide']
  assert process.proc is old_child and process.shutting_down
  assert launches == [['./camerad', '--park-view', 'road']]

  # Reproduce an exit in the gap after reconcile but before ensure_running's
  # initial reap. The real ensure_running + NativeProcess must launch only wide.
  def exit_before_reap(*args, **kwargs):
    old_child.exitcode = 0
    return ensure_running(*args, **kwargs)

  monkeypatch.setattr(manager, 'ensure_running', exit_before_reap)
  manager.ensure_running_with_park_camera(False, None, None, [], (), 'wide')
  assert launches == [['./camerad', '--park-view', 'road'], ['./camerad', '--park-view', 'wide']]
  assert process.proc is children[-1] and process.proc is not old_child
  assert len([child for child in children if child.exitcode is None]) == 1
  assert signals


def test_exit_between_reconcile_and_ensure_running_uses_new_argv(monkeypatch):
  old_child = SimpleNamespace(exitcode=None)
  process = FakeProcess(['./camerad'])
  process.proc = old_child
  calls = []
  monkeypatch.setattr(manager, 'managed_processes', {'camerad': process})

  def ensure(procs, started, **kwargs):
    # Simulate the old child exiting after reconciliation, then the top of
    # ensure_running reaping it and NativeProcess.start launching the new argv.
    old_child.exitcode = 0
    process.stop(block=False)
    if 'camerad' in kwargs['extra_running'] and 'camerad' not in kwargs['not_run']:
      process.start()
    calls.append(list(process.cmdline))
    return []

  monkeypatch.setattr(manager, 'ensure_running', ensure)
  manager.ensure_running_with_park_camera(False, None, None, [], (), 'driver')

  assert calls == [['./camerad', '--park-view', 'driver']]
  assert process.launched_cmdlines == [['./camerad', '--park-view', 'driver']]


def test_stream_end_restores_normal_command_after_child_exits(monkeypatch):
  process, launches, children, _signals = install_native_process(monkeypatch)
  ensure_running = manager.ensure_running

  manager.ensure_running_with_park_camera(False, None, None, [], (), 'driver')
  old_child = process.proc
  assert launches == [['./camerad', '--park-view', 'driver']]

  # Onroad/wake revokes the lease, restores normal argv, and does not overlap
  # the old child while its nonblocking shutdown is pending.
  manager.ensure_running_with_park_camera(True, None, None, [], (), None)
  assert process.cmdline == ['./camerad']
  assert process.proc is old_child and process.shutting_down
  assert launches == [['./camerad', '--park-view', 'driver']]

  def exit_before_reap(*args, **kwargs):
    old_child.exitcode = 0
    return ensure_running(*args, **kwargs)

  monkeypatch.setattr(manager, 'ensure_running', exit_before_reap)
  manager.ensure_running_with_park_camera(True, None, None, [], (), None)
  assert launches == [['./camerad', '--park-view', 'driver'], ['./camerad']]
  assert process.proc is children[-1] and process.proc is not old_child
  assert len([child for child in children if child.exitcode is None]) == 1


def test_missing_or_stale_lease_never_forces_camera(monkeypatch):
  process = FakeProcess()
  calls = install_fake(monkeypatch, process)

  manager.ensure_running_with_park_camera(False, None, None, [], (), None)

  assert process.cmdline == ['./camerad']
  assert calls[-1][1]['extra_running'] == ()


def test_normal_onroad_camerad_is_not_restarted_without_a_profile_change(monkeypatch):
  child = SimpleNamespace(exitcode=None)
  process = FakeProcess()
  process.proc = child
  calls = install_fake(monkeypatch, process)

  manager.ensure_running_with_park_camera(True, None, None, [], (), None)

  assert process.proc is child
  assert process.stop_calls == []
  assert process.cmdline == ['./camerad']
  assert calls[-1][1]['extra_running'] == ()


def test_ignore_or_block_still_suppresses_forced_camera(monkeypatch):
  process = FakeProcess()
  calls = install_fake(monkeypatch, process)

  manager.ensure_running_with_park_camera(False, None, None, ['camerad'], (), 'road')

  assert calls[-1][1]['not_run'] == ['camerad']
  assert calls[-1][1]['extra_running'] == ('camerad',)
  # ensure_running owns the final enabled/not_run decision; this helper does
  # not start processes itself or bypass manager ignore/BLOCK policy.
  assert process.proc is None


@pytest.mark.parametrize('lens', ['road', 'wide', 'driver', 'bad', None])
def test_park_camera_admission_requires_valid_lens_and_fresh_deep_park(lens):
  device = SimpleNamespace(pv5ParkOffroad=True, pv5ParkWakePending=False, pv5ParkCameraReady=True)
  now = 10_000_000_000
  admitted = manager.park_camera_admitted(device, True, now - 10, now, False, False, lens)
  assert admitted is (lens in ('road', 'wide', 'driver'))
  assert not manager.park_camera_admitted(device, True, now - 1_500_000_000, now, False, False, lens)
  assert not manager.park_camera_admitted(device, True, now - 10, now, True, False, lens)
  assert not manager.park_camera_admitted(device, True, now - 10, now, False, True, lens)
  device.pv5ParkCameraReady = False
  assert not manager.park_camera_admitted(device, True, now - 10, now, False, False, lens)
  del device.pv5ParkCameraReady
  assert not manager.park_camera_admitted(device, True, now - 10, now, False, False, lens)
