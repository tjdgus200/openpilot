import importlib
import os
import signal
import sys
import time
import subprocess
import traceback
from collections.abc import Callable, ValuesView
from abc import ABC, abstractmethod
from multiprocessing import Process, get_context

from setproctitle import setproctitle

from openpilot.cereal import car, log
import openpilot.cereal.messaging as messaging
from openpilot.common.basedir import BASEDIR
from openpilot.common.params import Params
from openpilot.common.swaglog import cloudlog
from openpilot.system.manager.process_crash import enable_fault_handler, flush_crash_reports, report_process_exit


def launcher(proc: str, name: str, *, park_wake: bool = False) -> None:
  enable_fault_handler()
  sentry = None
  try:
    # import the process
    mod = importlib.import_module(proc)

    # rename the process
    setproctitle(proc)

    # create new context since we forked
    messaging.reset_context()

    # add daemon name tag to logs
    cloudlog.bind(daemon=name)
    # A clean Park worker has no inherited Sentry client. With Connect off,
    # defer its SDK and registration stack until a fault actually needs it.
    if not park_wake or os.getenv("COMMA_CONNECT_ENABLED") == "1" or "openpilot.system.sentry" in sys.modules:
      from openpilot.system import sentry
      sentry.set_tag("daemon", name)

    # exec the process
    mod.main()
  except KeyboardInterrupt:
    cloudlog.warning(f"child {proc} got SIGINT")
  except Exception:
    # Print before Sentry/Params/network handling, which can itself wait or fail.
    traceback.print_exc()
    # can't install the crash handler because sys.excepthook doesn't play nice
    # with threads, so catch it here.
    if sentry is None:
      from openpilot.system import sentry
      sentry.set_tag("daemon", name)
    sentry.capture_exception()
    raise


def nativelauncher(pargs: list[str], cwd: str, name: str) -> None:
  os.environ['MANAGER_DAEMON'] = name

  # exec the process
  os.chdir(cwd)
  os.execvp(pargs[0], pargs)


def join_process(process: Process, timeout: float) -> None:
  # Process().join(timeout) will hang due to a python 3 bug: https://bugs.python.org/issue28382
  # We have to poll the exitcode instead
  t = time.monotonic()
  while time.monotonic() - t < timeout and process.exitcode is None:
    time.sleep(0.001)


class ManagerProcess(ABC):
  daemon = False
  sigkill = False
  should_run: Callable[[bool, Params, car.CarParams], bool]
  proc: Process | None = None
  enabled = True
  name = ""
  shutting_down = False
  _stop_started = 0.0
  _kill_sent = False
  restart_if_crash = False

  @abstractmethod
  def prepare(self) -> None:
    pass

  @abstractmethod
  def start(self) -> None:
    pass

  def restart(self) -> None:
    self.stop(sig=signal.SIGKILL)
    self.start()

  def stop(self, retry: bool = True, block: bool = True, sig: signal.Signals | None = None) -> int | None:
    if self.proc is None:
      return None

    if self.proc.exitcode is None:
      if not self.shutting_down:
        cloudlog.info(f"killing {self.name}")
        if sig is None:
          sig = signal.SIGKILL if self.sigkill else signal.SIGINT
        self.signal(sig)
        self.shutting_down = True
        self._stop_started = time.monotonic()
        self._kill_sent = sig == signal.SIGKILL

      if not block:
        # Supervision must never wait for a child, including on later ticks or
        # a rapid stop/start transition. Keep the original five-second grace,
        # then request SIGKILL once and reap on a subsequent tick.
        if retry and not self._kill_sent and time.monotonic() - self._stop_started >= 5:
          cloudlog.info(f"killing {self.name} with SIGKILL")
          self.signal(signal.SIGKILL)
          self._kill_sent = True
        return None

      join_process(self.proc, 5)

      # If process failed to die send SIGKILL
      if self.proc.exitcode is None and retry:
        cloudlog.info(f"killing {self.name} with SIGKILL")
        self.signal(signal.SIGKILL)
        self.proc.join()

    ret = self.proc.exitcode
    if ret not in (None, 0) and not self.shutting_down:
      report_process_exit(self.name, self.proc.pid, ret)
    cloudlog.info(f"{self.name} is dead with {ret}")

    if self.proc.exitcode is not None:
      self.shutting_down = False
      self._stop_started = 0.0
      self._kill_sent = False
      self.proc = None

    return ret

  def signal(self, sig: int) -> None:
    if self.proc is None:
      return

    # Don't signal if already exited
    if self.proc.exitcode is not None and self.proc.pid is not None:
      return

    # Can't signal if we don't have a pid
    if self.proc.pid is None:
      return

    cloudlog.info(f"sending signal {sig} to {self.name}")
    try:
      os.kill(self.proc.pid, sig)
    except ProcessLookupError:
      # The child can exit after the exitcode check. Let the next reap handle it.
      pass

  def get_process_state_msg(self):
    state = log.ManagerState.ProcessState.new_message()
    state.name = self.name
    if self.proc:
      state.running = self.proc.is_alive()
      state.shouldBeRunning = self.proc is not None and not self.shutting_down
      state.pid = self.proc.pid or 0
      state.exitCode = self.proc.exitcode or 0
    return state


class NativeProcess(ManagerProcess):
  def __init__(self, name, cwd, cmdline, should_run, enabled=True, sigkill=False):
    self.name = name
    self.cwd = cwd
    self.cmdline = cmdline
    self.should_run = should_run
    self.enabled = enabled
    self.sigkill = sigkill
    self.launcher = nativelauncher

  def prepare(self) -> None:
    pass

  def start(self) -> None:
    # Reap the previous child before restarting, without stalling supervision.
    if self.shutting_down:
      self.stop(block=False)

    if self.proc is not None:
      return

    cwd = os.path.join(BASEDIR, self.cwd)
    cloudlog.info(f"starting process {self.name}")
    self.proc = Process(name=self.name, target=self.launcher, args=(self.cmdline, cwd, self.name))
    self.proc.start()
    self.shutting_down = False


class PythonProcess(ManagerProcess):
  def __init__(self, name, module, should_run, enabled=True, sigkill=False, restart_if_crash=False, spawn=False):
    self.name = name
    self.module = module
    self.should_run = should_run
    self.enabled = enabled
    self.sigkill = sigkill
    self.launcher = launcher
    self.process_factory = get_context('spawn').Process if spawn else Process
    self._spawn_next = False
    self._park_wake = False
    self.restart_if_crash = restart_if_crash

  def prepare(self) -> None:
    if self.enabled:
      cloudlog.info(f"preimporting {self.module}")
      try:
        importlib.import_module(self.module)
      except Exception as e:
        print(f"failed to import {self.module}: {e}")

  def spawn_on_next_start(self, *, park_wake=False) -> None:
    self._spawn_next = True
    self._park_wake = park_wake

  def start(self) -> None:
    # Reap the previous child before restarting, without stalling supervision.
    if self.shutting_down:
      self.stop(block=False)

    if self.proc is not None:
      return

    # TODO: this is just a workaround for this tinygrad check:
    # https://github.com/tinygrad/tinygrad/blob/ac9c96dae1656dc220ee4acc39cef4dd449aa850/tinygrad/device.py#L26
    name = self.name if "modeld" not in self.name else "MainProcess"

    cloudlog.info(f"starting python {self.module}")
    factory = get_context('spawn').Process if self._spawn_next else self.process_factory
    options = {'kwargs': {'park_wake': True}} if self._park_wake and self.launcher is launcher else {}
    self.proc = factory(name=name, target=self.launcher, args=(self.module, self.name), **options)
    self.proc.start()
    self._spawn_next = False
    self._park_wake = False
    self.shutting_down = False


class DaemonProcess(ManagerProcess):
  """Python process that has to stay running across manager restart.
  This is used for athena so you don't lose SSH access when restarting manager."""
  def __init__(self, name, module, param_name, enabled=True):
    self.name = name
    self.module = module
    self.param_name = param_name
    self.enabled = enabled
    self.params = None

  @staticmethod
  def should_run(started, params, CP):
    return True

  def prepare(self) -> None:
    pass

  def start(self) -> None:
    if self.params is None:
      self.params = Params()

    pid = self.params.get(self.param_name)
    if pid is not None:
      try:
        os.kill(int(pid), 0)
        with open(f'/proc/{pid}/cmdline') as f:
          if self.module in f.read():
            # daemon is running
            return
      except (OSError, FileNotFoundError):
        # process is dead
        pass

    cloudlog.info(f"starting daemon {self.name}")
    proc = subprocess.Popen(['python', '-m', self.module],
                               stdin=open('/dev/null'),
                               stdout=open('/dev/null', 'w'),
                               stderr=open('/dev/null', 'w'),
                               preexec_fn=os.setpgrp)

    self.params.put(self.param_name, proc.pid)

  def stop(self, retry=True, block=True, sig=None) -> None:
    pass


def ensure_running(procs: ValuesView[ManagerProcess], started: bool, params=None, CP: car.CarParams=None,
                     not_run: list[str] | None=None, retain_running: tuple[str, ...]=(),
                     extra_running: tuple[str, ...]=(), only_if_running: tuple[str, ...]=()) -> list[ManagerProcess]:
  flush_crash_reports()
  if not_run is None:
    not_run = []

  running = []
  for p in procs:
    if p.proc is not None and p.proc.exitcode is not None:
      # Use the existing clean-interpreter restart exactly for the failed PV5
      # worker owner. Never fork its replacement from a multithreaded manager
      # with inherited library locks. All normal admission checks still apply.
      if (p.name == 'modeld' and isinstance(p, PythonProcess) and p.proc.exitcode and not p.shutting_down
          and started and p.enabled and p.name not in not_run and p.name not in only_if_running
          and getattr(CP, 'brand', '') == 'hyundai' and getattr(CP, 'carFingerprint', '') == 'KIA_PV5'
          and not getattr(CP, 'notCar', True)):
        try:
          from openpilot.selfdrive.modeld.pv5_internal_model import failed_crumbly_process
          if failed_crumbly_process(p.proc.pid):
            p.spawn_on_next_start()
        except Exception:
          cloudlog.error('Unable to check Crumbly restart marker')
      p.stop(block=False)

    retain = p.name in retain_running and p.proc is not None and not p.shutting_down
    force_run = p.name in extra_running
    existing_only = p.name not in only_if_running or (p.proc is not None and not p.shutting_down)
    if p.enabled and p.name not in not_run and existing_only and (retain or force_run or p.should_run(started, params, CP)):
      if p.restart_if_crash and p.proc is not None and not p.proc.is_alive():
        cloudlog.error(f'Restarting {p.name} (exitcode {p.proc.exitcode})')
        p.restart()
      running.append(p)
    else:
      p.stop(block=False)

  for p in running:
    p.start()

  return running
