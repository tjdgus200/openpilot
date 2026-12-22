"""Transfer an already-qualified manager lease to an independent Park witness."""
from openpilot.common import pv5_parked_dashcam as dashcam
from openpilot.common.pv5_park_ssh import MAX_WINDOW_NS, registration_deadline
from openpilot.system.manager.park_telemetry import PARK_INFERENCE, _parked_panda_ready

_WAKE_POLL_NS = 500_000_000


def _open_witness(params):
  from openpilot.cereal import car, messaging
  from openpilot.system.hardware.pv5_park_receiver import ParkReceiver

  data = params.get('CarParams')
  if not data:
    return None
  cp = messaging.log_from_bytes(data, car.CarParams)
  if cp.brand != 'hyundai' or not dashcam.supported_for(cp):
    return None
  sm = messaging.SubMaster(['carState', 'carControl', 'selfdriveState'])
  return ParkReceiver(cp), sm


class ParkOffroad:
  def __init__(self, open_witness=_open_witness, wake_reader=registration_deadline):
    self._open = open_witness
    self._wake_reader = wake_reader
    self.receiver = self.admission = None
    self.active = False
    self.await_clear = False
    self.teardown_since = self.teardown_boot = self.panda_count = 0
    self.clear_stamp = self.release_after = self.opened = self.last_boot = 0
    self._wake_checked_boot = 0
    self._wake_deadline = None

  def _registration_wake_active(self, boot):
    if (not self._wake_checked_boot or not 0 <= boot - self._wake_checked_boot < _WAKE_POLL_NS):
      self._wake_deadline = self._wake_reader(boot)
      self._wake_checked_boot = boot
    deadline = self._wake_deadline
    return deadline is not None and 0 < deadline - boot <= MAX_WINDOW_NS

  def wake_pending(self, sm, params, ignition, now, boot):
    if not self.teardown_since:
      return False
    if not ignition:
      self.teardown_since = 0
      return False
    stamp = sm.logMonoTime['managerState']
    manager = sm['managerState']
    if (sm.valid['managerState'] and self.teardown_since < stamp <= now < stamp + dashcam.MANAGER_LEASE_NS
        and not manager.pv5ParkTelemetryOnly and params.get('IsOnroad') is False
        and self.teardown_boot < sm.logMonoTime['pandaStates'] and _parked_panda_ready(sm, boot)
        and len(sm['pandaStates']) >= self.panda_count
        and all(str(p.safetyModel) == 'noOutput' for p in sm['pandaStates'])):
      writers = {p.name: p for p in manager.processes if p.name in ('card', 'controlsd', 'selfdrived')}
      if len(writers) == 3 and all(not p.running and not p.shouldBeRunning for p in writers.values()):
        self.teardown_since = 0
        return False
    return not self.active

  def _release(self, now):
    self.active = False
    if self.receiver is not None:
      self.receiver.close()
    self.receiver = self.admission = None
    self.await_clear = True
    self.clear_stamp = 0
    self.release_after = now
    return False

  def update(self, sm, params, started_ts, running_allowed, now, boot):
    # Require a manager publication from this onroad epoch. A prior session's
    # parked lease must not authorize the new startup transition.
    start_ns = int(started_ts * 1e9) if started_ts is not None else 0
    stamp = sm.logMonoTime['managerState']
    fresh_manager = (started_ts is not None and sm.valid['managerState'] and start_ns < stamp <= now
                     and now < stamp + dashcam.MANAGER_LEASE_NS)
    if (self.await_clear and fresh_manager and stamp > self.release_after
        and not sm['managerState'].pv5ParkTelemetryOnly):
      self.await_clear = False
      self.clear_stamp = stamp
    request = (fresh_manager and not self.await_clear and stamp > self.clear_stamp
               and sm['managerState'].pv5ParkTelemetryOnly)
    if request:
      # A nonblocking stop can take several manager ticks. Do not start the
      # independent witness timeout or switch to the dashboard until all
      # inference owners, including optional disabled workers, are accounted for.
      owners = [p for p in sm['managerState'].processes if p.name in PARK_INFERENCE]
      request = (len(owners) == len(PARK_INFERENCE) and {p.name for p in owners} == set(PARK_INFERENCE)
                 and not any(p.running or p.shouldBeRunning for p in owners))
    # Read only while a current Park request is being considered or a witness
    # is active. A valid owner-created enrollment window revokes an existing
    # deep lease through the ordinary wake_pending teardown path.
    if (request or self.receiver is not None) and self._registration_wake_active(boot):
      if self.receiver is not None:
        return self._release(now)
      return False
    if self.receiver is None and not request:
      return False
    if (not running_allowed or not _parked_panda_ready(sm, boot)
        or not params.get_bool(dashcam.TELEMETRY_ONLY_PARAM) or not dashcam.setting_enabled(params)
        or params.get_bool('IsDriverViewEnabled') or params.get_bool('CarrotVisionActive')
        or (self.receiver is not None and not 0 <= boot - self.last_boot < dashcam.FRESH_NS)):
      return self._release(now)
    self.last_boot = boot
    try:
      if self.receiver is None:
        witness = self._open(params)
        if witness is None:
          return self._release(now)
        self.receiver, self.admission = witness
        self.opened = now
      parked = self.receiver.parked()
      if self.active:
        return True if parked else self._release(now)
      if not request or now - self.opened >= dashcam.MANAGER_LEASE_NS:
        return self._release(now)
      self.admission.update(0)
      state = self.admission['selfdriveState']
      witness_epoch_ready = (started_ts is not None
                             and all(self.admission.logMonoTime.get(k, 0) > start_ns
                                     for k in ('carState', 'carControl', 'selfdriveState')))
      if (parked and witness_epoch_ready and dashcam.recording_requested(self.admission, now)
          and dashcam.telemetry_stationary(self.admission['carState'])
          and state.parkedDashcamBlocking and str(state.alertStatus) != 'critical'):
        self.admission = None
        self.active = True
        self.teardown_since = now
        self.teardown_boot = boot
        self.panda_count = len(sm['pandaStates'])
      return self.active
    except Exception:
      # Receiver/parser setup and reads are optional to normal driving startup.
      return self._release(now)
