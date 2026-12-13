"""Process admission for the owner-only PV5 Park View service."""
import time

from openpilot.system.parkview.status import (CAR_MAX_AGE_NS, DEVICE_MAX_AGE_NS, STATE_MAX_AGE_NS,
                                              _is_pv5, _park_admitted)


def _fresh_message(sm, name, now_ns, max_age_ns, after_ns=0):
  stamp = sm.logMonoTime[name]
  if sm.valid[name] and after_ns < stamp <= now_ns and now_ns - stamp < max_age_ns:
    return sm[name]
  return None


def park_view_deadline(sm, now_ns: int, boot_ns: int | None = None) -> tuple[int, int] | None:
  device = _fresh_message(sm, 'deviceState', now_ns, DEVICE_MAX_AGE_NS)
  if device is None or device.pv5ParkWakePending:
    return None

  device_deadline = sm.logMonoTime['deviceState'] + DEVICE_MAX_AGE_NS
  session = device.startedMonoTime
  if boot_ns is None:
    boot_ns = time.clock_gettime_ns(time.CLOCK_BOOTTIME) if hasattr(time, 'CLOCK_BOOTTIME') else now_ns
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
