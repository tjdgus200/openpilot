"""Cold transitions using the real nonblocking supervisor with controlled child lifetimes."""
from types import SimpleNamespace as NS

import pytest

from openpilot.system.manager.park_telemetry import PARK_INFERENCE, PARK_TELEMETRY_STOP, ParkInferenceHandoff
from openpilot.system.manager.test.process_stop_probe import load_process


def test_view_waits_for_inference_exit_and_new_memory_reading():
  gate = ParkInferenceHandoff()
  worker = NS(proc=NS(exitcode=None))
  processes = {'modeld': worker}
  assert not gate.defer_view(processes, False, False, 50, 100)
  assert gate.defer_view(processes, False, True, 50, 100)
  assert gate.defer_view(processes, True, True, 150, 200)
  worker.proc.exitcode = 0
  assert gate.defer_view(processes, True, True, 245, 250)
  assert gate.defer_view(processes, True, True, 245, 275)
  assert not gate.defer_view(processes, True, True, 290, 300)


@pytest.mark.parametrize('graceful', [True, False])
def test_unload_cold_start_and_rapid_drive_return(graceful):
  now = 0.
  ns = load_process(clock=NS(monotonic=lambda: now))
  starts, signals = [], []
  workers = {}
  for i, name in enumerate(PARK_INFERENCE):
    p = ns['PythonProcess'](name, 'unused', lambda *_: True)
    p.proc = NS(exitcode=None, pid=i + 1)
    p.signal = lambda sig, name=name: signals.append((name, sig))
    p.process_factory = lambda **kw: NS(exitcode=None, pid=11, start=lambda: starts.append(kw['args'][-1]))
    workers[name] = p
  old = [p.proc for p in workers.values()]
  gate = ParkInferenceHandoff()

  def tick(parked, stamp, ready=True, viewer=False):
    hold = gate.supervise(workers, parked, True, viewer, ready, stamp, stamp)
    ns['ensure_running'](workers.values(), True, not_run=PARK_TELEMETRY_STOP if parked else [], only_if_running=hold)

  tick(True, 100)
  assert signals == [(name, 2) for name in PARK_INFERENCE]
  assert all(p.shutting_down for p in workers.values())
  now = .1
  old[1].exitcode = old[2].exitcode = 0
  tick(False, 200)
  assert not starts and all(p.proc is None for p in list(workers.values())[1:])
  if not graceful:
    now = 5.1
    tick(False, 300)
    assert signals[-1] == ('modeld', 9) and not starts
  old[0].exitcode = 0 if graceful else -9
  tick(False, 400, viewer=True)
  assert not starts and all(p.proc is None for p in workers.values())
  tick(False, 500)
  tick(False, 500)
  tick(False, 600, ready=False)
  assert starts == ['dmonitoringmodeld']
  tick(False, 700)
  assert starts == ['dmonitoringmodeld', 'modeld', 'signalcolord']
  assert not gate.cold
  tick(False, 800, ready=False)
  assert len(starts) == 3 and all(not p.shutting_down for p in workers.values())
  assert not ns['reports']


def test_park_camera_teardown_reentry_and_ordinary_ignition():
  gate = ParkInferenceHandoff()
  camera = NS(proc=NS(exitcode=None), shutting_down=False, cmdline=['./camerad', '--park-view', 'wide'])
  processes = {'camerad': camera}
  assert not gate.supervise(processes, False, True, False, False, 0, 1)
  assert not gate.supervise(processes, True, False, False, True, 1, 2)
  assert gate.supervise(processes, False, True, False, True, 2, 3) == PARK_INFERENCE
  camera.cmdline = ['./camerad']
  camera.shutting_down = True
  assert gate.supervise(processes, False, True, False, True, 3, 4) == PARK_INFERENCE
  camera.proc = None
  assert gate.supervise(processes, False, True, False, True, 4, 5) == ('modeld', 'signalcolord')
  assert not gate.supervise(processes, True, True, False, True, 5, 6)
  assert gate.supervise(processes, False, True, False, True, 6, 7) == ('modeld', 'signalcolord')
  assert not gate.supervise(processes, False, False, False, False, 7, 8)
  assert not gate.supervise(processes, False, True, False, False, 8, 9)
