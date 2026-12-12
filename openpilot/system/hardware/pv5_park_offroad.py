"""Transfer an already-qualified manager lease to an independent Park witness."""
from openpilot.common import pv5_parked_dashcam as dashcam
from openpilot.system.manager.park_telemetry import _parked_panda_ready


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
  def __init__(self, open_witness=_open_witness):
    self._open = open_witness
    self.receiver = self.admission = None
    self.active = False
    self.await_clear = False
    self.teardown_since = self.teardown_boot = self.panda_count = 0
    self.rearm_after = self.opened = self.last_boot = 0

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
    self.rearm_after = now + dashcam.SCREEN_OFF_DELAY_NS
    return False

  def update(self, sm, params, started_ts, running_allowed, now, boot):
    # The current onroad epoch must itself cover the full qualification time.
    stamp = sm.logMonoTime['managerState']
    fresh_manager = sm.valid['managerState'] and 0 < stamp <= now < stamp + dashcam.MANAGER_LEASE_NS
    if self.await_clear and fresh_manager and not sm['managerState'].pv5ParkTelemetryOnly:
      self.await_clear = False
      self.rearm_after = now + dashcam.SCREEN_OFF_DELAY_NS
    request = (started_ts is not None and fresh_manager and not self.await_clear
               and stamp - int(started_ts * 1e9) >= dashcam.SCREEN_OFF_DELAY_NS and now >= self.rearm_after
               and sm['managerState'].pv5ParkTelemetryOnly)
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
      if (parked and dashcam.recording_requested(self.admission, now)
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
