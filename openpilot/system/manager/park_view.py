"""Process admission for the owner-only PV5 Park View service."""
import time

from openpilot.common.pv5_parked_dashcam import PARK_STANDBY_DELAY_NS
from openpilot.system.parkview.status import (CAR_MAX_AGE_NS, DEVICE_MAX_AGE_NS, STATE_MAX_AGE_NS,
                                              _is_pv5, _park_admitted)

_LIVE_WITNESSES = ('deviceState', 'carParams', 'carState', 'carControl', 'selfdriveState', 'pandaStates')


def _boot_time_ns(now_ns):
  return time.clock_gettime_ns(time.CLOCK_BOOTTIME) if hasattr(time, 'CLOCK_BOOTTIME') else now_ns


def _fresh_message(sm, name, now_ns, max_age_ns, after_ns=0):
  stamp = sm.logMonoTime[name]
  if sm.valid[name] and after_ns < stamp <= now_ns and now_ns - stamp < max_age_ns:
    return sm[name]
  return None


def _park_witness_deadline(sm, now_ns: int, boot_ns: int, device) -> tuple[int, int] | None:
  if device.pv5ParkWakePending:
    return None

  device_deadline = sm.logMonoTime['deviceState'] + DEVICE_MAX_AGE_NS
  session = device.startedMonoTime
  if not device.started:
    # hardwared independently attests real PV5 Park after card stops. Reject
    # a contradictory fresh gear from the outgoing stack during handoff.
    if session != 0 or not device.pv5ParkOffroad:
      return None
    car = _fresh_message(sm, 'carState', now_ns, CAR_MAX_AGE_NS)
    if _park_admitted(device, car, None, None):
      return device_deadline, boot_ns + (device_deadline - now_ns)
    return None

  identity_ns = sm.logMonoTime['carParams']
  if (device.pv5ParkOffroad or not 0 < session <= sm.logMonoTime['deviceState']
      or not sm.valid['carParams'] or not session <= identity_ns <= now_ns
      or not _is_pv5(sm['carParams'])):
    return None

  car = _fresh_message(sm, 'carState', now_ns, CAR_MAX_AGE_NS, session)
  control = _fresh_message(sm, 'carControl', now_ns, STATE_MAX_AGE_NS, session)
  selfdrive = _fresh_message(sm, 'selfdriveState', now_ns, STATE_MAX_AGE_NS, session)
  # Native Panda messages use BOOTTIME, which advances during suspend.
  pandas = _fresh_message(sm, 'pandaStates', boot_ns, DEVICE_MAX_AGE_NS)
  ignition = bool(pandas) and any(str(p.pandaType) != 'unknown' and (p.ignitionLine or p.ignitionCan) for p in pandas)
  if not _park_admitted(device, car, control, selfdrive, ignition):
    return None

  deadline = min(device_deadline, sm.logMonoTime['carState'] + CAR_MAX_AGE_NS,
                 sm.logMonoTime['carControl'] + STATE_MAX_AGE_NS, sm.logMonoTime['selfdriveState'] + STATE_MAX_AGE_NS)
  boot_deadline = min(boot_ns + (deadline - now_ns), sm.logMonoTime['pandaStates'] + DEVICE_MAX_AGE_NS)
  return deadline, boot_deadline


class ParkViewAdmission:
  """Track continuous live Park evidence before granting viewer access."""
  def __init__(self):
    self._park_since = None
    self._last_clocks = (0, 0)
    self._deadline = (0, 0)
    self._session = 0
    self._stamps = ()
    self._device_witness = (0, 0, 0)

  @property
  def watching(self) -> bool:
    return self._park_since is not None

  def update(self, sm, now_ns: int, boot_ns: int | None = None) -> tuple[int, int] | None:
    if boot_ns is None:
      boot_ns = _boot_time_ns(now_ns)
    device = _fresh_message(sm, 'deviceState', now_ns, DEVICE_MAX_AGE_NS)
    if boot_ns <= 0 or device is None:
      self._park_since = None
      return None

    stamp = sm.logMonoTime['deviceState']
    if stamp > self._device_witness[0]:
      self._device_witness = (stamp, boot_ns, boot_ns + stamp + DEVICE_MAX_AGE_NS - now_ns)
    deadline = _park_witness_deadline(sm, now_ns, boot_ns, device)
    if deadline is None:
      self._park_since = None
      # A contradicted or revoked offroad sample cannot later qualify when
      # the conflicting gear or the wake observation disappears.
      if not device.started and stamp == self._device_witness[0]:
        self._device_witness = (stamp, boot_ns, 0)
      return None

    if not device.started:
      # hardwared's deep Park witness is entered only after the standby dwell.
      # It can replace the live witness even if manager (re)starts in deep Park.
      self._park_since = None
      deep_stamp, deep_boot_ns, deep_deadline = self._device_witness
      # MONOTONIC pauses during suspend. Never translate an already seen
      # DeviceState sample into a new BOOTTIME lease on resume.
      if stamp == deep_stamp and deep_boot_ns <= boot_ns < deep_deadline:
        return deadline[0], min(deadline[1], deep_deadline)
      return None

    stamps = tuple(sm.logMonoTime[service] for service in _LIVE_WITNESSES)
    # A new snapshot has to overlap both clocks of the previous witness lease.
    # A fresh snapshot after an unobserved gap starts a new dwell.
    if (self._park_since is None or device.startedMonoTime != self._session
        or not self._last_clocks[0] <= now_ns < self._deadline[0]
        or not self._last_clocks[1] <= boot_ns < self._deadline[1]
        or any(stamp < previous for stamp, previous in zip(stamps, self._stamps, strict=True))):
      self._park_since = now_ns
    self._last_clocks = (now_ns, boot_ns)
    self._deadline = deadline
    self._session = device.startedMonoTime
    self._stamps = stamps
    return deadline if now_ns - self._park_since >= PARK_STANDBY_DELAY_NS else None
