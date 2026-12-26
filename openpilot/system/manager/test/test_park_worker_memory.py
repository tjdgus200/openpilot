"""Regression coverage for the PV5 Park wake memory budget."""
import ast
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace as NS
from unittest.mock import Mock

import pytest

from openpilot.system.manager.park_telemetry import ParkDriveWake
from openpilot.system.manager.test.process_stop_probe import load_process


def test_spawn_bootstrap_does_not_build_a_second_manager():
  # This is the name under which multiprocessing executes the script in a
  # fresh interpreter. No native device libraries or test stubs are required.
  script = Path(__file__).parents[1] / 'manager.py'
  result = subprocess.run([sys.executable, '-B', '-c', """
import runpy, sys
runpy.run_path(sys.argv[1], run_name='__mp_main__')
assert 'openpilot.system.manager.process_config' not in sys.modules
assert 'openpilot.system.athena.registration' not in sys.modules
assert 'openpilot.system.sentry' not in sys.modules
""", str(script)], capture_output=True, text=True, timeout=10)
  assert result.returncode == 0, result.stderr


def test_one_shot_park_worker_retains_spawn_and_crash_recovery_contract():
  ns = load_process()
  spawn, default = Mock(), Mock()
  ns['get_context'] = Mock(return_value=NS(Process=spawn))
  worker = ns['PythonProcess']('modeld', 'worker.module', lambda *_: True)
  worker.process_factory = default
  worker.spawn_on_next_start(park_wake=True)
  worker.start()
  worker.start()
  ns['get_context'].assert_called_once_with('spawn')
  spawn.assert_called_once_with(name='MainProcess', target=ns['launcher'], args=('worker.module', 'modeld'),
                               kwargs={'park_wake': True})
  worker.proc = None
  worker.start()
  default.assert_called_once_with(name='MainProcess', target=ns['launcher'], args=('worker.module', 'modeld'))
  worker.proc = None
  worker.spawn_on_next_start(park_wake=True)
  worker.spawn_on_next_start()  # Explicit clean crash restart wins.
  worker.start()
  assert 'kwargs' not in spawn.call_args.kwargs


@pytest.mark.parametrize('park,connect,fault', [(False, False, False), (True, False, False),
                                               (True, True, False), (True, False, True)])
def test_worker_defers_only_unused_reporting_client(monkeypatch, park, connect, fault):
  import openpilot.system
  module = ast.parse((Path(__file__).parents[1] / 'process.py').read_text(encoding='utf-8'))
  launcher = next(n for n in module.body if isinstance(n, ast.FunctionDef) and n.name == 'launcher')
  reporting = Mock()
  monkeypatch.delitem(sys.modules, 'openpilot.system.sentry', raising=False)
  monkeypatch.setattr(openpilot.system, 'sentry', reporting, raising=False)
  monkeypatch.setenv('COMMA_CONNECT_ENABLED', '1' if connect else '0')
  main = Mock(side_effect=RuntimeError('worker failed') if fault else None)
  ns = dict(sys=sys, os=os, enable_fault_handler=Mock(), traceback=Mock(), setproctitle=Mock(),
            messaging=Mock(), cloudlog=Mock(), importlib=NS(import_module=lambda _: NS(main=main)))
  exec(compile(ast.Module(body=[launcher], type_ignores=[]), 'process.py', 'exec'), ns)
  if fault:
    with pytest.raises(RuntimeError, match='worker failed'):
      ns['launcher']('module', 'proclogd', park_wake=park)
    reporting.capture_exception.assert_called_once_with()
    ns['traceback'].print_exc.assert_called_once_with()
  else:
    ns['launcher']('module', 'proclogd', park_wake=park)
    reporting.capture_exception.assert_not_called()
  assert reporting.set_tag.called == (not park or connect or fault)
  main.assert_called_once_with()
  ns['messaging'].reset_context.assert_called_once_with()
  ns['cloudlog'].bind.assert_called_once_with(daemon='proclogd')


def test_cold_extras_wait_for_successive_memory_samples_only():
  wake = ParkDriveWake()
  class Samples(dict):
    valid = {'deviceState': True}
    logMonoTime = {'deviceState': 1}

  sm = Samples(deviceState=NS(started=True, memoryUsagePercent=70))
  def step(tick, held=(), *, parked=False, fresh=True):
    if fresh:
      sm.logMonoTime['deviceState'] = tick
    return set(wake.optional_hold(sm, parked, tick, held))

  assert not step(1)
  assert not step(2, ('mapsd',))
  late = {'mapsd', 'statsd', 'feedbackd', 'cweb_push'}
  assert step(3) == late
  assert step(4, fresh=False) == late
  wake.preparing = True
  assert step(5) == late
  wake.preparing = False
  for pressure in (0, 91, 98):
    sm['deviceState'].memoryUsagePercent = pressure
    assert step(pressure + 10) == late
  sm['deviceState'].memoryUsagePercent = 90
  assert step(110) == late - {'mapsd'}
  assert step(111, fresh=False) == late - {'mapsd'}
  assert not step(112)
  assert not step(113)
  assert not step(114, ('mapsd',))
  assert step(115) == late
  assert not step(116, parked=True)
  assert not step(117)
  assert not step(118, ('mapsd',))
  sm.valid['deviceState'] = False
  assert step(119) == late
  assert step(5_000_000_119) == late - {'mapsd'}
  assert not step(10_000_000_119)
  assert not step(10_000_000_120, ('mapsd',))
  sm['deviceState'].started = False
  assert not step(10_000_000_121)
  sm['deviceState'].started = True
  assert not step(10_000_000_122)


def test_esim_client_is_loaded_on_demand(monkeypatch):
  from openpilot.system.hardware.tici import hardware, lpa
  client = Mock()
  monkeypatch.setattr(lpa, 'TiciLPA', client)
  board = hardware.Tici()
  client.assert_not_called()
  assert board.get_sim_lpa() is client.return_value
  client.assert_called_once_with()


def test_optional_wake_hold_does_not_retire_live_extras_or_override_block():
  ns = load_process()
  p = ns['PythonProcess']('mapsd', 'unused', lambda *_: True)
  p.start, p.stop = Mock(), Mock()
  p.proc = NS(exitcode=None)
  assert ns['ensure_running']([p], True, only_if_running=('mapsd',)) == [p]
  p.stop.assert_not_called()
  assert not ns['ensure_running']([p], True, only_if_running=('mapsd',), not_run=['mapsd'])
  p.stop.assert_called_once_with(block=False)
  p.proc = None
  assert not ns['ensure_running']([p], True, only_if_running=('mapsd',))
