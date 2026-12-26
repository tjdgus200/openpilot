"""Admit the PV5 display-only park stage from continuously fresh observations."""
import time

from openpilot.common import pv5_parked_dashcam as dashcam

PARK_TELEMETRY_STOP = frozenset({
  'camerad', 'webcamerad', 'encoderd', 'stream_encoderd', 'carrot_vision_encoderd', 'carrot_webrtcd',
  'loggerd', 'proclogd', 'journald', 'micd', 'modeld', 'dmonitoringmodeld', 'signalcolord',
  'locationd', 'plannerd', 'radard', 'radarcan', 'xiaoge_data', 'carrot_cluster',
  'navd', 'mapsd', 'carrot_man', 'carrot_navi', 'feedbackd', 'cweb_push',
})
# Stop background housekeeping only after hardwared takes ownership of
# the parked CAN witness. Preserve transport, time, app, dashboard, diagnostics
# and the live DM lockout owner. Never signal processes outside the supervisor.
PARK_DASHBOARD_STOP = ('updated', 'pv5_basemap_install', 'statsd', 'deleter', 'tombstoned')
PARK_TELEMETRY_SERVICES = ('carState', 'carControl', 'selfdriveState', 'pandaStates')
_DEVICE_FRESH_NS = 1_500_000_000
_RECOVERY_STABLE_NS = 5_000_000_000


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
    self._pause_after_ns = 0
    self._recovery_since_ns = None
    self._leased_in_interval = False
    self._last_ns = self._last_boot_ns = self._session = 0
    self._stamps = ()
    self._park_reentry = False

  def update(self, sm, params, now_ns, boot_ns=None):
    self.watching = False
    cp = sm['carParams']
    device = sm['deviceState']
    session = device.startedMonoTime
    device_age = now_ns - sm.logMonoTime['deviceState']
    device_fresh = (sm.valid['deviceState'] and 0 < sm.logMonoTime['deviceState'] <= now_ns
                    and 0 <= device_age < _DEVICE_FRESH_NS)
    supported = (device_fresh and sm.valid['carParams'] and cp.brand == 'hyundai' and dashcam.supported_for(cp))
    if not supported:
      return self._reset()
    telemetry_opt_in = (params.get_bool(dashcam.TELEMETRY_ONLY_PARAM) and dashcam.setting_enabled(params))
    if not telemetry_opt_in:
      self._park_reentry = False
      return self._reset()

    # hardwared derives startedMonoTime from started_ts, resets it offroad,
    # and assigns a new monotonic epoch on each start. Carry a recovery latch
    # across its explicit deep-Park/wake markers instead of treating that
    # epoch change as proof that the parked fault episode ended.
    deep_park = bool(getattr(device, 'pv5ParkOffroad', False) or getattr(device, 'pv5ParkWakePending', False))
    if deep_park:
      self._park_reentry = True
    started_stamp_ok = ((device.started and 0 < session <= sm.logMonoTime['deviceState'])
                        or (not device.started and session == 0))
    if not started_stamp_ok:
      return self._reset()

    if not device.started:
      if not deep_park and self._park_reentry:
        if boot_ns is None:
          boot_ns = time.clock_gettime_ns(time.CLOCK_BOOTTIME) if hasattr(time, 'CLOCK_BOOTTIME') else now_ns
        panda_fresh = dashcam.fresh(sm.valid['pandaStates'], sm.logMonoTime['pandaStates'], boot_ns)
        ignition_off = (panda_fresh and len(sm['pandaStates']) > 0
                        and not any(p.ignitionLine or p.ignitionCan for p in sm['pandaStates']))
        if ignition_off:
          self._park_reentry = False
      return self._reset()

    if boot_ns is None:
      boot_ns = time.clock_gettime_ns(time.CLOCK_BOOTTIME) if hasattr(time, 'CLOCK_BOOTTIME') else now_ns

    # CarState is inspected only after the vehicle, setting, and DeviceState
    # admission above. Clear parked-fault evidence on a fresh, valid CAN
    # observation of a real non-Park gear, never on unknown/stale CAN state.
    car = sm['carState']
    gear = str(car.gearShifter)
    car_fresh = dashcam.fresh(sm.valid['carState'], sm.logMonoTime['carState'], now_ns)
    valid_nonpark = (car_fresh and sm.logMonoTime['carState'] > session and car.canValid and not car.canTimeout
                     and gear in ('drive', 'reverse', 'neutral'))
    if valid_nonpark:
      self._park_reentry = False

    state = sm['selfdriveState']
    self.watching = self.active or (state.parkedDashcamRequested
                                    and dashcam.fresh(sm.valid['selfdriveState'], sm.logMonoTime['selfdriveState'], now_ns))
    if (not _parked_panda_ready(sm, boot_ns)
        or any(sm.logMonoTime[k] <= session for k in ('carState', 'carControl', 'selfdriveState'))
        or not dashcam.recording_allowed(sm, now_ns) or not dashcam.telemetry_stationary(car)
        or str(state.alertStatus) == 'critical'
        or params.get_bool('IsDriverViewEnabled') or params.get_bool('CarrotVisionActive')):
      return self._reset()

    # Qualify alongside selfdrived while the full stack is still running.
    # Waiting for its pause before observing would add a second Park dwell.
    self.watching = True
    continuous = self._continuous(sm, now_ns, boot_ns, session, PARK_TELEMETRY_SERVICES)
    if not continuous:
      self.active = False
      self._observing = True
      self._qualification_started_ns = now_ns
      self._pause_after_ns = now_ns
      self._recovery_since_ns = now_ns
      self._leased_in_interval = False
    self._observe(sm, now_ns, boot_ns, session, PARK_TELEMETRY_SERVICES)

    if not (state.parkedDashcamRequested and state.parkedDashcamBlocking):
      self.active = False
      self._pause_after_ns = now_ns
      # Enrollment can wake the stack without interrupting safe Park evidence.
      # Require the original stable recovery interval after it requests pause again.
      if self._leased_in_interval:
        self._recovery_since_ns = None
      return False

    # In the deep stage modeld is stopped. A live selfdrived request, a live
    # disabled carControl, live ignition and a fresh parked CAN state retain the lease.
    if self.active:
      return True

    if self._recovery_since_ns is None:
      self._recovery_since_ns = now_ns
    if (now_ns - self._qualification_started_ns < dashcam.PARK_STANDBY_DELAY_NS
        or sm.logMonoTime['parkedDashcamState'] <= self._pause_after_ns
        or not dashcam.monitoring_pause_allowed(sm, now_ns)):
      return False
    if self._park_reentry:
      if now_ns - self._recovery_since_ns < _RECOVERY_STABLE_NS:
        return False
    self.active = True
    self._park_reentry = True
    self._leased_in_interval = True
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
    self._pause_after_ns = 0
    self._recovery_since_ns = None
    self._leased_in_interval = False
    self.active = False
    return False


# Only the previously qualified Park lease may initiate a cold restart.
# dmonitoringd owns the driver lockout state and is deliberately not an inference worker.
PARK_INFERENCE = ('modeld', 'dmonitoringmodeld', 'signalcolord')
PARK_CAMERA_BUFFER_CONSUMERS = (*PARK_INFERENCE, 'encoderd', 'stream_encoderd', 'carrot_vision_encoderd', 'xiaoge_data')


# Start the bus, sensors and road camera first. Defer the remaining heavy
# consumers until after a later device sample, and cold extras until modeld.
_WAKE_PERCEPTION = ('dmonitoringmodeld', 'modeld', 'signalcolord', 'locationd', 'plannerd', 'radard',
                    'radarcan', 'calibrationd', 'torqued', 'paramsd', 'lagd', 'controlsd', 'selfdrived')
_WAKE_EXTRAS = ('carrot_vision_encoderd', 'carrot_webrtcd', 'carrot_cluster', 'xiaoge_data',
                'feedbackd', 'cweb_push', 'navd', 'mapsd', 'statsd', 'tombstoned', 'deleter')


# After the first fresh model output, spread optional cold launches over
# later device observations. A new request never retires an existing owner.
_WAKE_LAST = ('feedbackd', 'statsd', 'cweb_push')
_WAKE_LATE = ('mapsd', *_WAKE_LAST)
_EXTRA_STAGE_TIMEOUT_NS = 5_000_000_000


class ParkDriveWake:
  """Sequence only a cold dashboard exit. Existing controls own all admission checks."""
  def __init__(self):
    self._armed = False
    self._camera_after = 0
    self._session = 0
    self.preparing = False
    self._optional_since = None
    self._maps_released = None

  def optional_hold(self, sm, parked, now_ns, wake_hold):
    """Only delay launches already deferred by the Park wake sequence."""
    device = sm['deviceState']
    if parked or not device.started:
      self._optional_since = None
      self._maps_released = None
      return ()
    if 'mapsd' in wake_hold:
      self._optional_since = 0
      self._maps_released = None
      return ()
    if self._optional_since is None:
      return ()
    if not self._optional_since:
      self._optional_since = now_ns
    stamp = sm.logMonoTime['deviceState']
    fresh = sm.valid['deviceState'] and 0 < stamp <= now_ns < stamp + _DEVICE_FRESH_NS
    # Incomplete readiness or high pressure delays only the optional stage.
    # Bound both deferrals even when subsequent memory samples are absent.
    ready = fresh and not self.preparing and 0 < device.memoryUsagePercent <= 90
    if self._maps_released is None:
      if now_ns - self._optional_since < _EXTRA_STAGE_TIMEOUT_NS and not (ready and stamp > self._optional_since):
        return _WAKE_LATE
      self._maps_released = now_ns
    if now_ns - self._maps_released < _EXTRA_STAGE_TIMEOUT_NS and not (ready and stamp > self._maps_released):
      return _WAKE_LAST
    self._optional_since = self._maps_released = None
    return ()

  def update(self, sm, parked, now_ns, boot_ns=None):
    device = sm['deviceState']
    if parked or not device.started:
      self._armed = parked
      self._camera_after = self._session = 0
      self.preparing = bool(parked and device.pv5ParkWakePending)
      return ()
    if not self._armed:
      return ()

    epoch = device.startedMonoTime
    stamp = sm.logMonoTime['deviceState']
    fresh = sm.valid['deviceState'] and 0 < epoch <= stamp <= now_ns < stamp + _DEVICE_FRESH_NS
    self.preparing = True
    if not self._session and fresh:
      self._session = epoch
    elif fresh and self._session != epoch:
      self._camera_after = 0
      self._session = epoch
    if not self._camera_after:
      self._camera_after = now_ns
    if not fresh or stamp <= self._camera_after:
      return _WAKE_PERCEPTION + _WAKE_EXTRAS

    # A quick shift during model retirement keeps the existing startedMonoTime.
    # Reject a newly published envelope containing a pre-wake image in either case.
    after = max(epoch, self._camera_after)

    def current(name):
      return sm.logMonoTime[name] > after and dashcam.fresh(sm.valid[name], sm.logMonoTime[name], now_ns)

    # Keep the mandatory driving pipeline independent of optional services.
    if not current('modelV2'):
      return _WAKE_EXTRAS
    # AGNOS exposure timestamps include suspend time. Python message stamps
    # do not. Compare ages, never the two raw clock values.
    if boot_ns is None:
      boot_ns = time.clock_gettime_ns(time.CLOCK_BOOTTIME) if hasattr(time, 'CLOCK_BOOTTIME') else now_ns
    frame_age = boot_ns - sm['modelV2'].timestampEof
    if not 0 <= frame_age < min(dashcam.FRESH_NS, now_ns - after):
      return _WAKE_EXTRAS
    if current('selfdriveState') and current('carState') and current('carControl'):
      state, car = sm['selfdriveState'], sm['carState']
      if car.canValid and not car.canTimeout and (not state.parkedDashcamBlocking or str(car.gearShifter) == 'park'):
        self._armed = self.preparing = False
    return ()


class ParkInferenceHandoff:
  def __init__(self):
    self.cold = False
    self._dm_started_ns = None
    self._outgoing = False
    self._view_wait_ns = None

  def defer_view(self, processes, parked, qualifying, device_ns, now_ns):
    """Don't stack a cold viewer on workers still holding the outgoing model or image buffers."""
    if not (parked or qualifying):
      self._outgoing = False
      self._view_wait_ns = None
      return False
    if any((p := processes.get(name)) is not None and p.proc is not None and p.proc.exitcode is None
           for name in PARK_INFERENCE):
      self._outgoing = True
      return True
    if self._outgoing:
      # Require a pressure sample taken after observing the last exit. The
      # sample that woke this poll may still describe the pre-exit system.
      self._outgoing = False
      self._view_wait_ns = now_ns
    if self._view_wait_ns is not None:
      if not self._view_wait_ns < device_ns <= now_ns:
        return True
      self._view_wait_ns = None
    return False

  def supervise(self, processes, parked, started, viewer_retiring, memory_ready, device_ns, now_ns, *, defer_dm=False):
    """Return only-if-running gates. Never wait in manager or stop a live driving stack on pressure."""
    if parked:
      self.cold = True
      self._dm_started_ns = None
      # Signal these owners before the rest of the Park teardown. The normal
      # not_run list still reaps them and enforces the existing kill timeout.
      for name in PARK_INFERENCE:
        p = processes.get(name)
        if p is not None and p.proc is not None and not p.shutting_down:
          p.stop(block=False)
      return ()
    if not self.cold:
      return ()
    if not started:
      # Ordinary ignition-off ends the Park handoff.
      self.cold = False
      return ()

    camera = processes.get('camerad')
    old_camera = (camera is not None and camera.proc is not None and camera.proc.exitcode is None
                  and (camera.shutting_down or camera.cmdline != ['./camerad']))
    # On a quick reversal camerad may already be gone while the previous
    # clients still own its buffers. Wait for their actual exit before
    # allocating another pool. only_if_running keeps a live full camera,
    # and normal asynchronous supervision still reaps the retiring clients.
    retiring = any((p := processes.get(name)) is not None and p.shutting_down
                   and p.proc is not None and p.proc.exitcode is None for name in PARK_CAMERA_BUFFER_CONSUMERS)
    if retiring or viewer_retiring:
      self._dm_started_ns = None
      return (*PARK_INFERENCE, 'camerad')
    if old_camera or defer_dm:
      self._dm_started_ns = None
      return PARK_INFERENCE

    # Resume driver monitoring first. A newer device sample separates the
    # two cold allocations. No dependency on a DM frame (DM can be disabled).
    if self._dm_started_ns is None:
      self._dm_started_ns = now_ns
    if not memory_ready or device_ns <= self._dm_started_ns:
      return ('modeld', 'signalcolord')
    self.cold = False
    return ()
