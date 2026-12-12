"""Admit the PV5 display-only park stage from continuously fresh observations."""
import time

from openpilot.common import pv5_parked_dashcam as dashcam

PARK_TELEMETRY_STOP = frozenset({
  'camerad', 'webcamerad', 'encoderd', 'stream_encoderd', 'carrot_vision_encoderd', 'carrot_webrtcd',
  'loggerd', 'proclogd', 'journald', 'micd', 'modeld', 'dmonitoringmodeld', 'signalcolord',
  'locationd', 'plannerd', 'radard', 'radarcan', 'xiaoge_data', 'carrot_cluster',
  'navd', 'mapsd', 'carrot_man', 'carrot_navi', 'feedbackd', 'cweb_push',
})
PARK_TELEMETRY_SERVICES = ('carState', 'carControl', 'selfdriveState', 'pandaStates')
_DEVICE_FRESH_NS = 1_500_000_000


def _parked_panda_ready(sm, boot_ns):
  # pandad is native: its Event.logMonoTime is CLOCK_BOOTTIME, which
  # advances during suspend. Python carControl/deviceState use MONOTONIC.
  if not dashcam.fresh(sm.valid['pandaStates'], sm.logMonoTime['pandaStates'], boot_ns):
    return False
  pandas = sm['pandaStates']
  return (len(pandas) > 0 and any(p.ignitionLine or p.ignitionCan for p in pandas)
          and all(str(p.pandaType) != 'unknown' and str(p.faultStatus) == 'none'
                  and not p.controlsAllowed and not p.heartbeatLost and not p.safetyRxChecksInvalid for p in pandas))


class ParkTelemetry:
  def __init__(self):
    self.active = False
    self.watching = False
    self._observing = False
    self._qualification_started_ns = 0
    self._last_ns = self._last_boot_ns = self._session = 0
    self._stamps = ()

  def update(self, sm, params, now_ns, boot_ns=None):
    self.watching = False
    cp = sm['carParams']
    device = sm['deviceState']
    session = device.startedMonoTime
    device_age = now_ns - sm.logMonoTime['deviceState']
    if (not device.started or not sm.valid['deviceState'] or not 0 < session <= sm.logMonoTime['deviceState']
        or not 0 <= device_age < _DEVICE_FRESH_NS
        or not sm.valid['carParams'] or cp.brand != 'hyundai' or not dashcam.supported_for(cp)
        or not params.get_bool(dashcam.TELEMETRY_ONLY_PARAM) or not dashcam.setting_enabled(params)):
      return self._reset()

    state = sm['selfdriveState']
    self.watching = self.active or (state.parkedDashcamRequested
                                    and dashcam.fresh(sm.valid['selfdriveState'], sm.logMonoTime['selfdriveState'], now_ns))
    if boot_ns is None:
      boot_ns = time.clock_gettime_ns(time.CLOCK_BOOTTIME) if hasattr(time, 'CLOCK_BOOTTIME') else now_ns
    if (not _parked_panda_ready(sm, boot_ns)
        or any(sm.logMonoTime[k] <= session for k in ('carState', 'carControl', 'selfdriveState'))
        or not dashcam.recording_requested(sm, now_ns) or not dashcam.telemetry_stationary(sm['carState'])
        or not state.parkedDashcamBlocking or str(state.alertStatus) == 'critical'
        or params.get_bool('IsDriverViewEnabled') or params.get_bool('CarrotVisionActive')):
      return self._reset()

    # In the deep stage modeld is stopped. A live selfdrived request, a live
    # disabled carControl, live ignition and a fresh parked CAN state retain the lease.
    if self.active and self._continuous(sm, now_ns, boot_ns, session, PARK_TELEMETRY_SERVICES):
      self._observe(sm, now_ns, boot_ns, session, PARK_TELEMETRY_SERVICES)
      return True

    self.active = False
    continuous = self._continuous(sm, now_ns, boot_ns, session, PARK_TELEMETRY_SERVICES)
    if not continuous:
      self._observing = True
      self._qualification_started_ns = now_ns
    self._observe(sm, now_ns, boot_ns, session, PARK_TELEMETRY_SERVICES)
    # The opt-in mode enters as soon as the existing selfdrived/model pause
    # handshake is fresh. There is no separate parked dwell in the manager.
    if (sm.logMonoTime['parkedDashcamState'] <= max(session, self._qualification_started_ns)
        or not dashcam.monitoring_pause_allowed(sm, now_ns)):
      return False
    if not continuous:
      return False
    self.active = True
    return self.active

  def _continuous(self, sm, now_ns, boot_ns, session, services):
    return (self._observing and self._session == session
            and 0 <= now_ns - self._last_ns < dashcam.FRESH_NS
            and 0 <= boot_ns - self._last_boot_ns < dashcam.FRESH_NS
            and len(self._stamps) >= len(services)
            and all(0 <= sm.logMonoTime[s] - last < dashcam.FRESH_NS
                    for s, last in zip(services, self._stamps, strict=False)))

  def _observe(self, sm, now_ns, boot_ns, session, services):
    self._last_ns = now_ns
    self._last_boot_ns = boot_ns
    self._session = session
    self._stamps = tuple(sm.logMonoTime[s] for s in services)

  def _reset(self):
    self._observing = False
    self._qualification_started_ns = 0
    self.active = False
    return False
