"""Shared presentation contract for a PV5 OEM lane departure advisory."""

MODEL_LDW_ALERT = "ldw/permanent"
OEM_LDW_ALERT = "pv5OemLaneDeparture/permanent"
OEM_LDW_BSD_CRITICAL_ALERT = "pv5OemLaneDepartureBsd/permanent"
OEM_LDW_BSD_CRITICAL_TITLES = ("", "왼쪽 차선 이탈 위험", "오른쪽 차선 이탈 위험", "양쪽 차선 이탈 위험")
OEM_LDW_BSD_CRITICAL_REASON = "이탈 방향 사각지대에 물체 감지"
OEM_LDW_TITLES = ("", "왼쪽 차선 이탈 경고", "오른쪽 차선 이탈 경고", "양쪽 차선 이탈 경고")

OEM_LDW_MAX_AGE_NS = 250_000_000


def oem_ldw_alert_fresh(sm, now_ns):
  stamp = sm.logMonoTime['selfdriveState']
  return sm.valid['selfdriveState'] and stamp > 0 and 0 <= now_ns - stamp < OEM_LDW_MAX_AGE_NS


def oem_ldw_bsd_critical_fresh(sm, now_ns):
  if not oem_ldw_alert_fresh(sm, now_ns):
    return False
  stamp = sm.logMonoTime['selfdriveState']
  deadline = sm['selfdriveState'].pv5OemLdwBsdUntil
  return now_ns < deadline <= stamp + OEM_LDW_MAX_AGE_NS
