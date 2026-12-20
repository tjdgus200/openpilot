"""Supervise a single optional PV5 cache build without blocking UI startup."""
import os
import signal
import subprocess
import sys
import time

from openpilot.selfdrive.modeld import pv5_internal_model as native


class InternalModelPrep:
  def __init__(self):
    self.armed = False
    self.proc = None
    self.deadline = 0

  def arm(self):
    try:
      self.armed = native.pending() and native.available()
      self.deadline = time.monotonic_ns() + 30_000_000_000
    except Exception:
      self.armed = False

  def update(self, sm, now_ns, park_busy):
    if not self.armed:
      return
    try:
      device = sm['deviceState']
      pandas = sm['pandaStates']
      if (now_ns >= self.deadline or park_busy or device.started or device.pv5ParkOffroad or device.pv5ParkWakePending
          or any(p.ignitionLine or p.ignitionCan or p.controlsAllowed for p in pandas)):
        self.close()
        return
      # pandad uses CLOCK_BOOTTIME; hardwared uses the manager's monotonic clock.
      boot_ns = time.clock_gettime_ns(time.CLOCK_BOOTTIME)
      if not (sm.valid['deviceState'] and 0 < sm.logMonoTime['deviceState'] <= now_ns
              and now_ns - sm.logMonoTime['deviceState'] < 1_500_000_000
              and sm.valid['pandaStates'] and 0 < sm.logMonoTime['pandaStates'] <= boot_ns
              and boot_ns - sm.logMonoTime['pandaStates'] < 1_500_000_000
              and len(pandas) and all(str(p.pandaType) != 'unknown' for p in pandas)):
        if self.proc is not None:
          self.close()
        return
      if self.proc is None:
        self.proc = subprocess.Popen([sys.executable, '-m', 'openpilot.selfdrive.modeld.pv5_internal_model', '--prepare-pending'],
                                     start_new_session=True, stdin=subprocess.DEVNULL)
        self.deadline = now_ns + 480_000_000_000
      elif (code := self.proc.poll()) is not None:
        if code == 0:
          self.proc = None
          native.finish_pending(True)
          self.armed = False
        else:
          self.close()
    except Exception:
      self.close()

  def close(self):
    if not self.armed:
      return
    self.armed = False
    if self.proc is not None:
      # taskset and the nested ONNX compiler inherit this private process group.
      try:
        os.killpg(self.proc.pid, signal.SIGKILL)
      except OSError:
        pass
      try:
        self.proc.wait(timeout=.1)
      except (OSError, subprocess.TimeoutExpired):
        pass
      self.proc = None
    try:
      native.finish_pending(False)
    except Exception:
      # Even an unwritable boot marker cannot make a pending cache loadable.
      pass
