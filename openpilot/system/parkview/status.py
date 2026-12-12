"""Read-only, freshness-gated PV5 overview for the phone Park viewer.

The authenticated viewer opens passive readers lazily and reuses their MSGQ slots.
"""
from __future__ import annotations

import math
import importlib.util
from pathlib import Path
import sys
import threading
import time
from typing import Any, Callable

DEVICE_MAX_AGE_NS = 1_500_000_000
CAR_MAX_AGE_NS = 300_000_000
STATE_MAX_AGE_NS = 1_500_000_000


def _get(obj: Any, key: str, default=None):
  if isinstance(obj, dict):
    return obj.get(key, default)
  try:
    return getattr(obj, key)
  except (AttributeError, TypeError):
    return default


def _fresh(services, name, now, max_age):
  row = services.get(name)
  if not isinstance(row, dict) or not row.get("valid"):
    return None
  stamp = row.get("log_mono_time", 0)
  if not isinstance(stamp, int) or not 0 < stamp <= now or now - stamp >= max_age:
    return None
  return row.get("data")


def _number(value):
  if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
    return None
  return value


def _fmt(value, suffix="", digits=0):
  value = _number(value)
  if value is None:
    return None
  return f"{value:.{digits}f}{suffix}"


def _enum(value):
  if value is None:
    return ""
  return str(value).split(".")[-1]


class StatusReader:
  """Format fresh telemetry; provider returns a coherent mapping per call.

  Provider shape: ``{now_ns, services: {service: {valid, log_mono_time,
  data}}, car_params: ...}``. No provider yields unavailable status.
  """

  def __init__(self, provider: Callable[[], dict] | None = None, clock_ns=time.monotonic_ns,
               battery_factory: Callable[[], Any] | None = None):
    self._provider = provider
    self._clock_ns = clock_ns
    self._lock = threading.Lock()
    self._sm = None
    self._battery = None
    self._battery_factory = battery_factory
    self._identity_epoch = None
    self._identity = None

  def snapshot(self, details=False):
    with self._lock:
      try:
        raw = self._provider() if self._provider is not None else self._read_live()
        now = raw.get("now_ns", self._clock_ns()) if isinstance(raw, dict) else 0
        services = raw.get("services", {}) if isinstance(raw, dict) else {}
        if not isinstance(now, int) or now <= 0 or not isinstance(services, dict):
          return self._unavailable()
        device = _fresh(services, "deviceState", now, DEVICE_MAX_AGE_NS)
        deep_attested = bool(device is not None and _get(device, "started") is False and _get(device, "pv5ParkOffroad", False)
                             and not _get(device, "pv5ParkWakePending", False))
        cp = raw.get("car_params")
        # hardwared only asserts pv5ParkOffroad after current CarParams has
        # passed PV5 identity checks. carParams stops publishing when card exits.
        if not (_is_pv5(cp) or (cp is None and deep_attested)):
          return self._unavailable()
        car = _fresh(services, "carState", now, CAR_MAX_AGE_NS)
        control = _fresh(services, "carControl", now, STATE_MAX_AGE_NS)
        sd = _fresh(services, "selfdriveState", now, STATE_MAX_AGE_NS)
        pandas = _fresh_boot(services, "pandaStates", raw.get("boot_ns", _boot_time_ns()), DEVICE_MAX_AGE_NS)
        ignition = _any(pandas, lambda p: bool(_get(p, "ignitionLine", False) or _get(p, "ignitionCan", False)))
        parked = _park_admitted(device, car, control, sd, ignition)
        if device is None and car is None:
          return self._unavailable()
        mode = "unavailable"
        if parked:
          mode = "low_power" if deep_attested else "parked"
        elif device is not None and _get(device, "started", False) and car is not None and _enum(_get(car, "gearShifter")) in ("drive", "reverse", "neutral"):
          mode = "onroad"
        if details and parked:
          battery_group = self._battery_group(raw, car)
        else:
          self._pause_battery()
          battery_group = None
        groups = _groups(device, car, _fresh(services, "peripheralState", now, DEVICE_MAX_AGE_NS))
        if battery_group is not None:
          groups = [g for g in groups if g["title"] != "배터리·충전"]
          groups.append(battery_group)
        return {"parked": bool(parked), "mode": mode, "groups": groups}
      except Exception:
        return self._unavailable()

  @staticmethod
  def _unavailable():
    return {"parked": False, "mode": "unavailable", "groups": []}

  def _read_live(self):
    from openpilot.cereal import messaging
    # The UI calls snapshot only after an authenticated phone request. Keep all
    # subscription ownership here so close() can release every live socket.
    if self._sm is None:
      self._sm = messaging.SubMaster(["deviceState", "carState", "carControl", "selfdriveState",
                                      "peripheralState", "pandaStates", "carParams"])
    self._sm.update(0)
    sm = self._sm
    services = {}
    for name in ("deviceState", "carState", "carControl", "selfdriveState", "peripheralState", "pandaStates"):
      services[name] = {"valid": bool(sm.valid[name]), "log_mono_time": int(sm.logMonoTime[name]), "data": sm[name]}
    device = sm["deviceState"]
    epoch = device.startedMonoTime if sm.valid["deviceState"] and device.started else None
    if epoch != self._identity_epoch:
      self._identity, self._identity_epoch = None, epoch
    if epoch:
      if sm.valid["carParams"] and sm.logMonoTime["carParams"] >= epoch:
        self._identity = sm["carParams"]
      elif self._identity is None:
        # card republishes every 50 s. The session-scoped CarParams is cleared
        # at the onroad transition and populated by the current card process.
        from openpilot.cereal import car
        from openpilot.common.params import Params
        encoded = Params().get("CarParams")
        if isinstance(encoded, bytes) and 0 < len(encoded) <= 1024 * 1024:
          self._identity = messaging.log_from_bytes(encoded, car.CarParams)
    cp = self._identity
    return {"now_ns": time.monotonic_ns(), "boot_ns": _boot_time_ns(), "services": services, "car_params": cp}

  def _battery_group(self, raw, car):
    # Never open a CAN subscriber unless the authenticated status endpoint
    # explicitly requested details and current Park admission succeeded.
    try:
      if self._battery is None:
        self._battery = self._battery_factory() if self._battery_factory is not None else _new_battery_publisher()
      source_now = raw.get("boot_ns", _boot_time_ns()) / 1e9
      packet = self._battery.parked_can(source_now, clock=lambda: _boot_time_ns() / 1e9)
      if not isinstance(packet, dict):
        return _battery_group(None, car, raw.get("boot_ns", _boot_time_ns()))
      sweeps = getattr(self._battery, "sweeps", None)
      def fresh_reading(name):
        sample = getattr(sweeps, name, None)
        if isinstance(sample, tuple) and len(sample) == 2:
          raw_value, stamp = sample
          age = source_now - stamp
          if 0 <= age <= 1.0 and _number(raw_value) is not None:
            return raw_value / 10.0, age
        return None, None
      return _battery_group(packet, car, raw.get("boot_ns", _boot_time_ns()),
                            *fresh_reading("voltage_sample"), *fresh_reading("current_sample"))
    except Exception:
      self._pause_battery()
      return _battery_group(None, car, raw.get("boot_ns", _boot_time_ns()))

  def _pause_battery(self):
    # Keep at most one passive CAN subscription per StatusReader. Drop decoder
    # state when details are hidden; BatteryPublisher reuses its single socket
    # on a later details request, avoiding repeated reader-slot allocation.
    if self._battery is not None:
      try:
        self._battery.close(keep_can=True)
      except Exception:
        self._battery = None

  def close(self):
    """Release owned sockets during service shutdown."""
    with self._lock:
      if self._sm is not None:
        for sock in getattr(self._sm, "sock", {}).values():
          try:
            sock.close()
          except Exception:
            pass
      self._sm = None
      if self._battery is not None:
        connection = getattr(self._battery, "_can_connection", None)
        if connection is not None:
          try:
            connection[1].close()
          except Exception:
            pass
        try:
          self._battery.close()
        except Exception:
          pass
        self._battery = None


def _is_pv5(cp):
  if cp is None or _get(cp, "notCar", False) or _get(cp, "passive", False) or _get(cp, "brand") != "hyundai":
    return False
  # CarParams serializes the enum as a symbolic string in Python bindings.
  return _enum(_get(cp, "carFingerprint")) == "KIA_PV5"


def _boot_time_ns():
  return time.clock_gettime_ns(time.CLOCK_BOOTTIME) if hasattr(time, "CLOCK_BOOTTIME") else time.monotonic_ns()


def _fresh_boot(services, name, now, max_age):
  row = services.get(name)
  if not isinstance(row, dict) or not row.get("valid"):
    return None
  stamp = row.get("boot_mono_time", row.get("log_mono_time", 0))
  if not isinstance(stamp, int) or not 0 < stamp <= now or now - stamp >= max_age:
    return None
  return row.get("data")


def _any(values, predicate):
  if values is None:
    return False
  try:
    return any(predicate(value) for value in values)
  except TypeError:
    return False


def _park_admitted(device, car, control, sd, ignition=False):
  if device is not None:
    if _get(device, "pv5ParkWakePending", False):
      return False
    if _get(device, "pv5ParkOffroad", False):
      return _get(device, "started") is False and (car is None or _enum(_get(car, "gearShifter")) == "park")
  # Fallback admission requires a currently fresh passive witness set.
  if car is None or control is None or sd is None or device is None:
    return False
  return ignition and _live_park_witness(device, car, control, sd)


def _groups(device, car, peripheral):
  groups = []
  def add(title, **items):
    groups.append({"title": title, "items": [{"label": k, "value": v} for k, v in items.items()]})
  if car is not None:
    speed = _number(_get(car, "vEgo"))
    add("차량", **{"속도": _fmt(speed * 3.6, " km/h") if speed is not None else None,
                   "변속기": _gear_ko(_get(car, "gearShifter")),
                   "문": _bool_text(_get(car, "doorOpen"), "열림", "닫힘"),
                   "안전벨트": _bool_text(_get(car, "seatbeltUnlatched"), "미착용", "착용")})
  if peripheral is not None:
    add("차량 전원", **{"전압": _fmt(_get(peripheral, "voltage"), " mV"),
                       "전류": _fmt(_get(peripheral, "current"), " mA")})
  if device is not None:
    add("기기·네트워크", **{"소비 전력": _fmt(_get(device, "powerDrawW"), " W", 1),
                           "저장 공간": _fmt(_get(device, "freeSpacePercent"), "%"),
                           "메모리 사용량": _fmt(_get(device, "memoryUsagePercent"), "%"),
                           "네트워크": _network_ko(_get(device, "networkType")),
                           "신호": _network_strength_ko(_get(device, "networkStrength"))})
    add("기기 온도", **{"CPU": _max_temp(_get(device, "cpuTempC")), "GPU": _max_temp(_get(device, "gpuTempC")),
                       "메모리": _fmt(_get(device, "memoryTempC"), " °C", 1),
                       "SoC": _fmt(_get(device, "bottomSocTempC"), " °C", 1),
                       "팬 설정": _fmt(_get(device, "fanSpeedPercentDesired"), "%")})
  return groups


def _bool_text(value, yes, no):
  return yes if value is True else no if value is False else None


def _gear_ko(value):
  return {"park": "주차", "drive": "주행", "reverse": "후진", "neutral": "중립"}.get(_enum(value))


def _network_ko(value):
  return {"wifi": "Wi-Fi", "cell2G": "2G", "cell3G": "3G", "cell4G": "4G", "cell5G": "5G",
          "ethernet": "이더넷", "none": "연결 안 됨"}.get(_enum(value))


def _network_strength_ko(value):
  return {"poor": "약함", "moderate": "보통", "good": "좋음", "great": "매우 좋음",
          "unknown": "알 수 없음"}.get(_enum(value))


def _max_temp(values):
  try:
    valid = [_number(v) for v in values]
    valid = [v for v in valid if v is not None]
    return _fmt(max(valid), " °C", 1) if valid else None
  except TypeError:
    return None


def _new_battery_publisher():
  """Load the established receive-only decoder without importing UI startup."""
  module_path = Path(__file__).resolve().parents[3] / "tools" / "jetlink" / "hud_battery.py"
  if not module_path.is_file():
    raise FileNotFoundError(module_path)
  jetlink_dir = str(module_path.parent)
  inserted = jetlink_dir not in sys.path
  if inserted:
    sys.path.insert(0, jetlink_dir)
  try:
    spec = importlib.util.spec_from_file_location("_pv5_parkview_hud_battery", module_path)
    if spec is None or spec.loader is None:
      raise ImportError("BatteryPublisher loader unavailable")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.BatteryPublisher()
  finally:
    if inserted:
      try:
        sys.path.remove(jetlink_dir)
      except ValueError:
        pass


def _live_park_witness(device, car, control, sd):
  speed = _number(_get(car, "vEgo"))
  raw_speed = _number(_get(car, "vEgoRaw"))
  return (bool(_get(device, "started", False))
          and _enum(_get(car, "gearShifter")) == "park"
          and _get(car, "canValid") is True and _get(car, "canTimeout") is False
          and _get(car, "standstill") is True and speed is not None and raw_speed is not None
          and abs(speed) <= 0.1 and abs(raw_speed) <= 0.1 and not _get(car, "gasPressed", True)
          and _get(control, "enabled") is False and _get(control, "latActive") is False
          and _get(control, "longActive") is False and _get(sd, "enabled") is False
          and _get(sd, "active") is False and _enum(_get(sd, "state")) == "disabled")


def _packet_item(packet, name):
  if not isinstance(packet, dict):
    return None
  for key in ("fields", "can_estimates", "can_thermal_estimates", "can_coolant_estimates",
              "can_drive_cooling_estimates", "can_regen_limits"):
    group = packet.get(key)
    item = group.get(name) if isinstance(group, dict) else None
    if isinstance(item, dict):
      age, value = item.get("age_s"), item.get("value")
      if _number(age) is not None and age >= 0 and value is not None:
        return value, age
  return None


def _aged_label(label, packet, name):
  item = _packet_item(packet, name)
  if item is None:
    return label + " (수신 대기)", None
  return f"{label} (CAN {item[1]:.1f}초 전)", item[0]


def _battery_group(packet, car, now_boot_ns, voltage_v=None, voltage_age=None, current=None, current_age=None):
  entries = []
  def add(label, name, suffix="", digits=1):
    display_label, raw_value = _aged_label(label, packet, name)
    entries.append({"label": display_label, "value": _fmt(raw_value, suffix, digits)})
  add("배터리 잔량", "can_soc_235_percent", "%")
  if _packet_item(packet, "can_soc_235_percent") is None:
    add("배터리 잔량 보조값", "can_soc_2fa_percent", "%")
  entries.append({"label": f"배터리 전압 (CAN {voltage_age:.1f}초 전)" if voltage_v is not None else "배터리 전압 (수신 대기)",
                  "value": _fmt(voltage_v, " V", 1)})
  power = _packet_item(packet, "can_pack_power_kw")
  entries.append({"label": f"팩 전력 (CAN {power[1]:.1f}초 전)" if power else "팩 전력 (수신 대기)",
                  "value": _fmt(power[0], " kW", 2) if power else None})
  entries.append({"label": f"팩 전류 (CAN {current_age:.1f}초 전)" if current is not None else "팩 전류 (수신 대기)",
                  "value": _fmt(current, " A", 1)})
  add("최고 배터리 온도", "max_temp_c", " °C")
  add("최저 배터리 온도", "min_temp_c", " °C")
  add("냉각수 입구 온도", "coolant_inlet_c", " °C")
  add("배터리 히터 전력", "pack_heater_kw_est", " kW", 2)
  stamp = _number(_get(car, "pv5ChargeInputMonoTime")) if car is not None else None
  age = (now_boot_ns - stamp) / 1e9 if stamp is not None and stamp > 0 else None
  charge_evidence = "입력 감지 중" if age is not None and 0 <= age < 0.5 else None
  entries.append({"label": f"충전 입력 증거 (차량 {age:.1f}초 전)" if charge_evidence else "충전 입력 증거 (사용 불가)",
                  "value": charge_evidence})
  if isinstance(packet, dict):
    entries.append({"label": "데이터 상태", "value": "수신 중" if any(_packet_item(packet, n) is not None for n in
                      ("can_soc_235_percent", "can_pack_power_kw", "max_temp_c", "min_temp_c")) else "CAN 데이터 대기"})
  else:
    entries.append({"label": "데이터 상태", "value": "CAN 데이터 대기"})
  return {"title": "배터리·충전", "items": entries}
