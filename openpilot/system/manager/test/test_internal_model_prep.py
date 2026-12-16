from types import SimpleNamespace as NS
from unittest.mock import Mock
import pytest

from openpilot.system.manager import internal_model_prep as prep


class Snapshot(dict):
  pass


NOW = 10_000_000_000


@pytest.fixture
def build(monkeypatch):
  sm = Snapshot(deviceState=NS(started=False, pv5ParkOffroad=False, pv5ParkWakePending=False),
                pandaStates=[NS(pandaType='redPanda', ignitionLine=False, ignitionCan=False, controlsAllowed=False)])
  sm.valid = {name: True for name in sm}
  sm.logMonoTime = {'deviceState': NOW, 'pandaStates': NOW + 5}
  fake = Mock(pid=123)
  fake.poll.return_value = None
  popen = Mock(return_value=fake)
  killed, finished = [], []
  monkeypatch.setattr(prep, 'time', NS(monotonic_ns=lambda: NOW, CLOCK_BOOTTIME=7, clock_gettime_ns=lambda _: NOW + 5))
  monkeypatch.setattr(prep, 'subprocess', NS(Popen=popen, DEVNULL=-3, TimeoutExpired=TimeoutError))
  monkeypatch.setattr(prep, 'os', NS(killpg=lambda pid, sig: killed.append(pid)))
  monkeypatch.setattr(prep, 'signal', NS(SIGKILL=9))
  monkeypatch.setattr(prep.native, 'pending', lambda: True)
  monkeypatch.setattr(prep.native, 'available', lambda: True)
  monkeypatch.setattr(prep.native, 'finish_pending', finished.append)
  job = prep.InternalModelPrep()
  job.arm()
  return job, sm, popen, killed, finished


@pytest.mark.parametrize('reason', ['started', 'pv5ParkOffroad', 'pv5ParkWakePending', 'ignitionLine', 'ignitionCan',
                                    'controlsAllowed', 'unknown', 'empty', 'stale', 'invalid', 'park', 'deadline', 'exit'])
def test_cancel_entire_build_group_before_driving(build, reason):
  job, sm, popen, killed, finished = build
  job.update(sm, NOW, False)
  assert popen.call_args.kwargs['start_new_session']
  if reason in ('started', 'pv5ParkOffroad', 'pv5ParkWakePending'):
    setattr(sm['deviceState'], reason, True)
  if reason in ('ignitionLine', 'ignitionCan', 'controlsAllowed'):
    setattr(sm['pandaStates'][0], reason, True)
  if reason == 'unknown':
    sm['pandaStates'][0].pandaType = 'unknown'
  if reason == 'empty':
    sm['pandaStates'] = []
  if reason == 'stale':
    sm.logMonoTime['pandaStates'] -= 1_500_000_000
  if reason == 'invalid':
    sm.valid['deviceState'] = False
  if reason == 'exit':
    job.close()
  job.update(sm, job.deadline if reason == 'deadline' else NOW, reason == 'park')
  job.close()
  assert killed == [123] and finished == [False] and not job.armed
  popen.return_value.wait.assert_called_once()
  popen.assert_called_once()


def test_wait_for_fresh_data_and_complete_once(build):
  job, sm, popen, killed, finished = build
  sm.valid['pandaStates'] = False
  job.update(sm, NOW, False)
  assert job.armed and not popen.called
  sm.valid['pandaStates'] = True
  job.update(sm, NOW, False)
  job.update(sm, NOW, False)
  assert not finished
  popen.return_value.poll.return_value = 0
  job.update(sm, NOW, False)
  job.close()
  assert finished == [True] and not killed
  popen.assert_called_once()


@pytest.mark.parametrize('reason', ['start_failed', 'nonzero', 'already_started', 'no_state'])
def test_failed_worker_never_publishes_ready(build, reason):
  job, sm, popen, killed, finished = build
  if reason == 'start_failed':
    popen.side_effect = OSError
  if reason == 'already_started':
    sm['deviceState'].started = True
  if reason == 'no_state':
    sm.valid['deviceState'] = False
  job.update(sm, job.deadline if reason == 'no_state' else NOW, False)
  popen.return_value.poll.return_value = 1
  job.update(sm, NOW, False)
  assert not job.armed and finished == [False]
  assert popen.called == (reason in ('start_failed', 'nonzero'))