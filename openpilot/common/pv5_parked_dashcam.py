"""Opt-in PV5 parked recording admission and model restart checks."""
import os
import time

PARAM = 'PV5ParkedDashcamTrial'
SCREEN_OFF_PARAM = 'Pv5DashcamScreenOff10Min'
TELEMETRY_ONLY_PARAM = 'Pv5ParkTelemetryOnly10Min'  # Keep the persisted key across the standby delay change.
MANAGER_LEASE_NS = 1_500_000_000
OFFROAD_PARK_LEASE_NS = 1_500_000_000  # deviceState is normally published at 2 Hz.
FRESH_NS = 250_000_000
PARK_ENTRY_DELAY_NS = 10_000_000_000
PEDAL_REARM_NS = 2_000_000_000
PARK_STANDBY_DELAY_NS = 600_000_000_000
SCREEN_OFF_DELAY_NS = 600_000_000_000


def supported(replay=False):
  return (not replay and os.path.isfile('/AGNOS')
          and not any(name in os.environ for name in ('REPLAY', 'SIMULATION', 'OPENPILOT_PREFIX', 'ZMQ')))


def supported_for(cp, replay=False):
  return supported(replay) and cp.carFingerprint == 'KIA_PV5' and not cp.notCar and not cp.passive


def requires_dual_road_cameras(cp, use_wide_camera, replay=False):
  return bool(use_wide_camera) and supported_for(cp, replay) and cp.brand == 'hyundai'


def setting_enabled(params):
  # The saved choice takes precedence over the legacy startup flag, including an explicit OFF.
  saved = params.get(PARAM)
  return os.environ.get('PV5_PARKED_DASHCAM_TRIAL') == '1' if saved is None else saved is True


def fresh(valid, stamp, now):
  return valid is True and stamp > 0 and 0 <= now - stamp < FRESH_NS


def parked(car, control):
  return (str(car.gearShifter) == 'park' and car.canValid and not car.canTimeout
          and not car.gasPressed and not car.stockAeb and not car.cruiseState.enabled
          and not control.enabled and not control.latActive and not control.longActive)


def recording_allowed(sm, now):
  if not all(fresh(sm.valid[k], sm.logMonoTime[k], now) for k in ('carState', 'carControl', 'selfdriveState')):
    return False
  state = sm['selfdriveState']
  return (not state.enabled and not state.active and str(state.state) == 'disabled'
          and parked(sm['carState'], sm['carControl']))


def recording_requested(sm, now):
  return recording_allowed(sm, now) and sm['selfdriveState'].parkedDashcamRequested


def monitoring_pause_allowed(sm, now):
  return (recording_requested(sm, now)
          and fresh(sm.valid['parkedDashcamState'], sm.logMonoTime['parkedDashcamState'], now)
          and sm['parkedDashcamState'].inferencePaused)


def telemetry_only_requested(sm, now_ns):
  """Consumers independently revoke a manager request on stale or unsafe vehicle state."""
  stamp = sm.logMonoTime.get('managerState', 0)
  return (sm.valid.get('managerState') is True and 0 < stamp <= now_ns < stamp + MANAGER_LEASE_NS
          and getattr(sm['managerState'], 'pv5ParkTelemetryOnly', False)
          and recording_requested(sm, now_ns) and telemetry_stationary(sm['carState'])
          and sm['selfdriveState'].parkedDashcamBlocking and str(sm['selfdriveState'].alertStatus) != 'critical')


def telemetry_stationary(car):
  return car.standstill and abs(car.vEgo) <= 0.01 and car.vEgoRaw == 0


def offroad_park_requested(sm, now_ns, *, include_wake=False):
  stamp = sm.logMonoTime.get('deviceState', 0)
  if not (sm.valid.get('deviceState') is True and 0 < stamp <= now_ns < stamp + OFFROAD_PARK_LEASE_NS):
    return False
  device = sm['deviceState']
  return not device.started and (getattr(device, 'pv5ParkOffroad', False)
                                 or (include_wake and getattr(device, 'pv5ParkWakePending', False)))


def quiet_park_notice(state):
  return str(state.alertStatus) == 'normal' and (str(state.alertSize) == 'none'
                                                or getattr(state, 'alertType', '') == 'dashcamMode/permanent')


class ParkedScreenTimeout:
  """Track continuous, fresh parked dashcam observations on an existing display loop."""
  def __init__(self):
    self._since = None
    self._last = self._expires = 0

  def update(self, now_ns, remaining_ns):
    if not 0 < remaining_ns <= FRESH_NS:
      self._since = None
      return False
    if self._since is None or not self._last <= now_ns < self._expires:
      self._since = now_ns
    self._last = now_ns
    self._expires = now_ns + remaining_ns
    return now_ns - self._since >= SCREEN_OFF_DELAY_NS


def monitoring_ready(sm, now, after):
  service = 'driverMonitoringState'
  stamp = sm.logMonoTime[service]
  if stamp <= after or not fresh(sm.valid[service], stamp, now):
    return False
  dm = sm[service]
  if dm.dm2Disabled:
    # A fresh result from the user's existing disabled setting needs no frame.
    return True
  return not dm.cameraUnavailable and after < dm.cameraFrameMonoTime <= stamp


def pose_measurement_ready(sm, now, after):
  # A new locationd envelope can be valid before the estimator has taken its
  # first observation. Check the estimate's own timestamp as well.
  stamp = sm['livePose'].timestamp
  return after < stamp <= sm.logMonoTime['livePose'] and fresh(sm.valid['livePose'], stamp, now)


class ParkedDashcamRequest:
  """Wait in confirmed Park before pausing inference; revoke on the first failed observation."""
  def __init__(self, start_after=0):
    self.last = None
    self._park_since = None
    self._standby_since = None
    self._standby_last_boot = None
    self.entry_pending = False
    self.requested = False
    self.resume_after = start_after
    # Keep the epoch after model recovery so a restarted controlsd sees it too.
    self.last_resume = start_after
    self.pause_again_after = 0

  def update(self, allowed, now, *, parked_gas=False, standby=False, stationary=False, boot_ns=None):
    discontinuity = self.last is not None and not 0 <= now - self.last < FRESH_NS
    previously_qualified = self._park_since is not None and self.last - self._park_since >= PARK_ENTRY_DELAY_NS
    if discontinuity or (not allowed and not (parked_gas and previously_qualified)):
      self._park_since = None
    elif allowed and self._park_since is None:
      self._park_since = now
    standby_allowed = standby and allowed and stationary
    boot_discontinuity = (boot_ns is not None and self._standby_last_boot is not None
                          and not 0 <= boot_ns - self._standby_last_boot < FRESH_NS)
    if discontinuity or boot_discontinuity or not standby_allowed:
      self._standby_since = None
    elif self._standby_since is None:
      self._standby_since = now
    self._standby_last_boot = boot_ns if standby_allowed else None
    self.last = now

    # Keep inference running through short releases between pedal taps in Park.
    if parked_gas:
      self.pause_again_after = now + PEDAL_REARM_NS
    eligible = allowed and not discontinuity and now >= self.pause_again_after
    since, delay = (self._standby_since, PARK_STANDBY_DELAY_NS) if standby else (self._park_since, PARK_ENTRY_DELAY_NS)
    requested = eligible and since is not None and now - since >= delay
    self.entry_pending = eligible and not requested
    if self.requested and not requested:
      self.resume_after = max(self.resume_after, now)
      self.last_resume = self.resume_after
    self.requested = requested
    return self.requested

  def publish_state(self, state, registration_deadline):
    # Enrollment temporarily needs live producers. Keep the normal driver engagement block.
    registration_active = False
    if registration_deadline and hasattr(time, 'CLOCK_BOOTTIME'):
      registration_active = time.clock_gettime_ns(time.CLOCK_BOOTTIME) < registration_deadline
    state.parkedDashcamRequested = self.requested and not registration_active
    state.parkedDashcamBlocking = self.blocking
    state.pv5ParkedResumeMonoTime = self.last_resume

  @property
  def blocking(self):
    return self.entry_pending or self.requested or self.resume_after != 0

  def block_engagement(self, model_valid, camera_ns, plan_model_ns, downstream_ready):
    if self.entry_pending or self.requested:
      return True
    if self.resume_after:
      if not (model_valid and camera_ns > self.resume_after
              and plan_model_ns > self.resume_after and downstream_ready):
        return True
      self.resume_after = 0
    return False
