"""Bounded, passive memory evidence around the manager's PV5 Park transitions."""
import time
from dataclasses import dataclass


_PROCESS_NAMES = ('card', 'controlsd', 'selfdrived', 'radarcan', 'plannerd', 'radard', 'locationd', 'carrot_navi',
                  'modeld', 'dmonitoringmodeld', 'camerad', 'dmonitoringd', 'pv5_park_view', 'ui', 'encoderd')
_SAMPLE_BUDGET_NS = 3_000_000
_PARK_SETTLE_NS = 6_000_000_000  # Covers the supervisor's existing 5-second stop grace.
# A prior cold wake peaked around 15s, with a memory low point near 24s.
_WAKE_SETTLE_NS = 25_000_000_000
_AFTER_LIMIT_NS = 30_000_000_000
_REPEAT_LIMIT_NS = 30_000_000_000


def _read_proc(path, limit):
  try:
    with open(path, 'rb') as stream:
      return stream.read(limit)
  except OSError:
    return b''


def _nonnegative(value):
  return int(value) if value.isdigit() and len(value) <= 20 else None


def _proc_counter(path, limit, field, unit=()):
  # A truncated last line must never look like a smaller counter.
  for line in _read_proc(path, limit).split(b'\n')[:-1]:
    if not line.startswith(field):
      continue
    fields = line.split()
    if len(fields) == 2 + len(unit) and fields[0] == field and tuple(fields[2:]) == unit:
      return _nonnegative(fields[1])
  return None


def _process_start_ticks(pid):
  # /proc/PID/stat has a parenthesized name that can contain spaces or ')'.
  # After the last ')' the state is field 3 and start time is field 22.
  stat = _read_proc(f'/proc/{pid}/stat', 1024)
  prefix, separator, fields = stat.rpartition(b')')
  if separator and stat.endswith(b'\n') and prefix.startswith(f'{pid} ('.encode()):
    parts = fields.split()
    if len(parts) >= 20:
      return _nonnegative(parts[19])
  return None


def _process_evidence(processes, deadline):
  evidence = {}
  for name in _PROCESS_NAMES:
    if time.monotonic_ns() >= deadline:
      return evidence, False
    process = processes.get(name)
    child = process.proc if process is not None else None
    if child is None:
      continue
    try:
      pid = child.pid
      exit_code = child.exitcode
      if isinstance(pid, int) and pid > 0:
        start_ticks = _process_start_ticks(pid) if exit_code is None else None
        # A child can exit during the stat read. Never attach a start time to
        # a recycled PID after the observed child has already exited.
        exit_code = child.exitcode
        evidence[name] = {'pid': pid, 'start_ticks': start_ticks if exit_code is None else None,
                          'exit_code': exit_code, 'stopping': bool(process.shutting_down)}
    except Exception:
      # A missing child attribute or failed read must not hide the other owners.
      continue
  return evidence, True


def _phase(started, parked_offroad, telemetry_only):
  if parked_offroad:
    return 'park_offroad'
  if telemetry_only:
    return 'telemetry_park'
  return 'running' if started else 'offroad'


def _transition(previous_phase, phase):
  if phase in ('park_offroad', 'telemetry_park') and phase != previous_phase:
    return phase
  if phase == 'running':
    if previous_phase == 'park_offroad':
      return 'park_offroad_wake'
    if previous_phase == 'telemetry_park':
      return 'telemetry_wake'
  return None


@dataclass(slots=True)
class _PendingSample:
  transition: str
  target: str
  started_ns: int
  device_ns: int
  peak_percent: int | None
  peak_device_ns: int
  oom: int | None = None
  pressure_logged: bool = False

  def after_status(self, phase, wake_preparing, now_ns, device_ns, percent):
    if (self.device_ns < device_ns <= self.started_ns + _AFTER_LIMIT_NS
        and percent is not None and (self.peak_percent is None or percent > self.peak_percent)):
      self.peak_percent = percent
      self.peak_device_ns = device_ns
    if phase != self.target:
      return 'superseded'
    if device_ns <= self.device_ns:
      return None
    elapsed_ns = now_ns - self.started_ns
    waking = self.transition.endswith('_wake')
    settle_ns = _WAKE_SETTLE_NS if waking else _PARK_SETTLE_NS
    if elapsed_ns >= _AFTER_LIMIT_NS:
      return 'window_elapsed'
    if elapsed_ns >= settle_ns and not (waking and wake_preparing):
      return 'observed'
    if waking and not self.pressure_logged and percent is not None and percent > 90:
      self.pressure_logged = True
      return 'pressure'
    return None


class ParkMemoryEvidence:
  def __init__(self, log_event):
    self._log_event = log_event
    self._phase = None
    self._last_stamp = 0
    self._last_transition_ns = {}
    self._pending = None

  def observe(self, processes, now_ns, device_ns, *, started, parked_offroad, telemetry_only,
              wake_preparing, memory_usage_percent):
    """Capture before reconciliation and on a later, already scheduled fresh tick."""
    try:
      self._observe(processes, now_ns, device_ns, _phase(started, parked_offroad, telemetry_only),
                    wake_preparing, memory_usage_percent)
    except Exception:
      # Optional diagnostics cannot affect the manager's supervision path.
      pass

  def _observe(self, processes, now_ns, device_ns, phase, wake_preparing, memory_usage_percent):
    if not 0 < device_ns <= now_ns or device_ns < self._last_stamp:
      return
    fresh_sample = device_ns > self._last_stamp
    previous_phase, self._phase = self._phase, phase
    self._last_stamp = device_ns
    percent = memory_usage_percent if type(memory_usage_percent) is int and 0 <= memory_usage_percent <= 100 else None

    pending = self._pending
    status = None
    if pending is not None:
      status = pending.after_status(phase, wake_preparing, now_ns, device_ns, percent if fresh_sample else None)
    transition = _transition(previous_phase, phase)
    new_transition = (transition is not None
                      and now_ns - self._last_transition_ns.get(transition, -_REPEAT_LIMIT_NS) >= _REPEAT_LIMIT_NS)
    if status is None and not new_transition:
      return
    if status is not None and status != 'pressure':
      self._pending = None
    if new_transition:
      self._last_transition_ns[transition] = now_ns
      self._pending = _PendingSample(transition, phase, now_ns, device_ns, percent, device_ns)

    # A reversal shares one snapshot for the outgoing after and incoming before.
    deadline = time.monotonic_ns() + _SAMPLE_BUDGET_NS
    available = _proc_counter('/proc/meminfo', 4096, b'MemAvailable:', (b'kB',))
    oom = _proc_counter('/proc/vmstat', 16384, b'oom_kill') if time.monotonic_ns() < deadline else None
    owners, complete = _process_evidence(processes, deadline)
    fields = dict(phase=phase, monotonic_ns=now_ns, device_mono_ns=device_ns, wake_preparing=bool(wake_preparing),
                  memory_usage_percent=percent, mem_available_kb=available, kernel_oom_kill_count=oom,
                  processes=owners, process_sampling_complete=complete)
    if status is not None:
      self._record(pending, status, fields)
    if new_transition:
      self._pending.oom = oom
      self._record(self._pending, None, fields)

  def _record(self, pending, after_status, fields):
    oom = fields['kernel_oom_kill_count']
    delta = None
    if after_status is not None and pending.oom is not None and oom is not None and oom >= pending.oom:
      delta = oom - pending.oom
    peak_elapsed = None if pending.peak_percent is None else (pending.peak_device_ns - pending.device_ns) // 1_000_000
    try:
      self._log_event('pv5_park_memory', transition=pending.transition, transition_ns=pending.started_ns,
                      sample='before' if after_status is None else 'pressure' if after_status == 'pressure' else 'after',
                      after_status=after_status,
                      kernel_oom_kill_delta=delta, peak_memory_usage_percent=pending.peak_percent,
                      peak_device_elapsed_ms=peak_elapsed, **fields)
    except Exception:
      # Keep the next transition's evidence even if an outgoing event fails.
      pass
