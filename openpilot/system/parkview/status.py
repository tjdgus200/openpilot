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

from openpilot.selfdrive.carrot.cluster.cluster_battery import finite_number, panel_from_wire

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
    self._can_display_identity = None
    self._can_display_cache = {}
    self._vehicle_display_cache = {}
    self._input_power_cache = {}

  def snapshot(self, details=False, *, admission_only=False):
    # Admission still consumes live messages and remembers display samples.
    # Media handlers only need the current Park decision and mode.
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
        boot_ns = raw.get("boot_ns", _boot_time_ns())
        if not (_is_pv5(cp) or (cp is None and deep_attested)):
          self._pause_battery()
          if cp is not None or self._can_display_identity is None:
            self._clear_can_display_cache()
            return self._unavailable()
          if admission_only:
            return self._unavailable()
          groups = _groups(None, None, self._vehicle_display_cache, now, self._input_power_cache)
          if details:
            groups.append(_battery_group(None, None, boot_ns, cache=self._can_display_cache,
                                         vehicle_cache=self._vehicle_display_cache))
            groups.append(_climate_group(self._can_display_cache, boot_ns))
          return {"parked": False, "mode": "unavailable", "groups": groups}

        self._can_display_identity = "KIA_PV5"
        car = _fresh(services, "carState", now, CAR_MAX_AGE_NS)
        if car is not None and _get(car, "canValid") is True and _get(car, "canTimeout") is False:
          self._remember_vehicle_fields(car, services["carState"]["log_mono_time"])
        control = _fresh(services, "carControl", now, STATE_MAX_AGE_NS)
        sd = _fresh(services, "selfdriveState", now, STATE_MAX_AGE_NS)
        pandas = _fresh_boot(services, "pandaStates", raw.get("boot_ns", _boot_time_ns()), DEVICE_MAX_AGE_NS)
        ignition = _any(pandas, lambda p: bool(_get(p, "ignitionLine", False) or _get(p, "ignitionCan", False)))
        parked = _park_admitted(device, car, control, sd, ignition)
        mode = "unavailable"
        if parked:
          mode = "low_power" if deep_attested else "parked"
        elif device is not None and _get(device, "started", False) and car is not None and _enum(_get(car, "gearShifter")) in ("drive", "reverse", "neutral"):
          mode = "onroad"
        peripheral = _fresh(services, "peripheralState", now, DEVICE_MAX_AGE_NS)
        if peripheral is not None:
          _remember_input_power(self._input_power_cache, peripheral, services["peripheralState"]["log_mono_time"])
        if admission_only:
          self._pause_battery()
          return {"parked": bool(parked), "mode": mode}
        groups = _groups(device, peripheral, self._vehicle_display_cache, now, self._input_power_cache)
        battery_packet = None
        if details and parked:
          battery, battery_packet = self._read_battery_group(raw, None)
          groups.append(battery)
        else:
          self._pause_battery()
          if details:
            groups.append(_battery_group(None, None, boot_ns, cache=self._can_display_cache,
                                         vehicle_cache=self._vehicle_display_cache))
        if details:
          climate_now = boot_ns if self._provider else _boot_time_ns()
          groups.append(_climate_group(self._can_display_cache, climate_now, battery_packet))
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

  def _read_battery_group(self, raw, car):
    # Never open a CAN subscriber unless the authenticated status endpoint
    # explicitly requested details and current Park admission succeeded.
    try:
      if self._battery is None:
        self._battery = self._battery_factory() if self._battery_factory is not None else _new_battery_publisher()
      source_now = raw.get("boot_ns", _boot_time_ns()) / 1e9
      packet = self._battery.parked_can(source_now, clock=lambda: _boot_time_ns() / 1e9, include_climate=True)
      for key, sample in self._battery.climate_samples.items():
        previous = self._can_display_cache.get(key)
        if previous is None or sample[1] >= previous[1]:
          self._can_display_cache[key] = sample
      if not isinstance(packet, dict):
        return _battery_group(None, car, raw.get("boot_ns", _boot_time_ns()), cache=self._can_display_cache,
                              vehicle_cache=self._vehicle_display_cache), None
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
                            *fresh_reading("voltage_sample"), *fresh_reading("current_sample"),
                            cache=self._can_display_cache, vehicle_cache=self._vehicle_display_cache), packet
    except Exception:
      self._pause_battery()
      return _battery_group(None, car, raw.get("boot_ns", _boot_time_ns()), cache=self._can_display_cache,
                            vehicle_cache=self._vehicle_display_cache), None

  def _pause_battery(self):
    # Keep at most one passive CAN subscription per StatusReader. Drop decoder
    # state when details are hidden; BatteryPublisher reuses its single socket
    # on a later details request, avoiding repeated reader-slot allocation.
    if self._battery is not None:
      try:
        self._battery.close(keep_can=True)
      except Exception:
        self._battery = None

  def _clear_can_display_cache(self):
    self._can_display_cache.clear()
    self._vehicle_display_cache.clear()
    self._input_power_cache.clear()
    self._can_display_identity = None

  def _remember_vehicle_fields(self, car, now):
    stamp = now / 1e9
    speed = _number(_get(car, "vEgo"))
    for name, value in (("gearShifter", _gear_ko(_get(car, "gearShifter"))),
                        ("speed_kmh", _fmt(speed * 3.6, " km/h") if speed is not None else None),
                        ("doorOpen", _bool_text(_get(car, "doorOpen"), "열림", "닫힘")),
                        ("parkingBrake", _bool_text(_get(car, "parkingBrake"), "체결", "해제")),
                        ("seatbeltUnlatched", _bool_text(_get(car, "seatbeltUnlatched"), "미착용", "착용"))):
      previous = self._vehicle_display_cache.get(name)
      if value is not None and value != "" and (previous is None or stamp >= previous[1]):
        self._vehicle_display_cache[name] = (value, stamp)
    tpms = _get(car, "tpms")
    for wheel in ("fl", "fr", "rl", "rr"):
      pressure = _number(_get(tpms, wheel)) if tpms is not None else None
      # CarState's absent TPMS parser leaves cereal's numeric defaults at zero.
      # Existing PV5 cluster rendering treats positive decoded values as psi.
      if pressure is not None and pressure > 0:
        key = f"tpms_{wheel}"
        previous = self._vehicle_display_cache.get(key)
        if previous is None or stamp >= previous[1]:
          self._vehicle_display_cache[key] = (pressure, stamp)
    charge_stamp = _number(_get(car, "pv5ChargeInputMonoTime"))
    if charge_stamp is not None and charge_stamp > 0:
      previous = self._vehicle_display_cache.get("charge_input_stamp")
      if previous is None or charge_stamp >= previous[0]:
        self._vehicle_display_cache["charge_input_stamp"] = (charge_stamp, stamp)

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
      self._clear_can_display_cache()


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


def _remember_input_power(cache, peripheral, stamp):
  voltage_mv = _number(_get(peripheral, "voltage"))
  current_ma = _number(_get(peripheral, "current"))
  volts = voltage_mv / 1000 if voltage_mv is not None else None
  amps = current_ma / 1000 if current_ma is not None else None
  watts = volts * amps if volts is not None and amps is not None else None
  for key, value in (("voltage", volts), ("current", amps), ("power", watts)):
    if value is not None and stamp >= cache.get(key, (None, 0))[1]:
      cache[key] = (value, stamp)


def _groups(device, peripheral, vehicle_cache, now_ns, power_cache):
  groups = []
  now = now_ns / 1e9

  def add(title, **items):
    groups.append({"title": title, "items": [{"label": k, "value": v} for k, v in items.items()]})

  def vehicle_row(label, key, suffix=""):
    entry = vehicle_cache.get(key)
    if entry is None or entry[1] > now:
      return {"label": label, "value": None}
    value, stamp = entry
    age = now - stamp
    if age > CAR_MAX_AGE_NS / 1e9:
      label += f" (최근 값 · 차량 {age:.1f}초 전)"
    return {"label": label, "value": f"{value:.0f}{suffix}" if suffix else value}

  if vehicle_cache:
    rows = [vehicle_row(label, key) for label, key in
            (("속도", "speed_kmh"), ("변속기", "gearShifter"), ("운전석 문", "doorOpen"),
             ("안전벨트", "seatbeltUnlatched"), ("주차 브레이크", "parkingBrake"))]
    groups.append({"title": "차량", "items": rows})
    tires = [vehicle_row(label, "tpms_" + wheel, " psi") for wheel, label in
             (("fl", "앞 왼쪽"), ("fr", "앞 오른쪽"), ("rl", "뒤 왼쪽"), ("rr", "뒤 오른쪽"))]
    if any(item["value"] is not None for item in tires):
      groups.append({"title": "타이어 공기압", "items": tires})
  if peripheral is not None or power_cache:
    rows = []
    for key, label, unit, digits in (("voltage", "전압", " V", 3), ("current", "전류", " A", 3),
                                     ("power", "콤마 입력 전력", " W", 2)):
      value, stamp = power_cache.get(key, (None, now_ns))
      age_ns = now_ns - stamp
      if value is not None and age_ns >= DEVICE_MAX_AGE_NS:
        label += f" (최근 값 · {age_ns / 1e9:.1f}초 전)"
      rows.append({"label": label, "value": _fmt(value, unit, digits) if age_ns >= 0 else None})
    groups.append({"title": "차량 전원", "items": rows})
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


def _binary_state(value, yes, no):
  if value is True or (type(value) is int and value == 1):
    return yes
  if value is False or (type(value) is int and value == 0):
    return no
  return None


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


def _battery_group(packet, car, now_boot_ns, voltage_v=None, voltage_age=None, current=None, current_age=None,
                   cache=None, vehicle_cache=None):
  cache = cache if isinstance(cache, dict) else {}
  vehicle_cache = vehicle_cache if isinstance(vehicle_cache, dict) else {}
  now_s = now_boot_ns / 1e9
  def cached(name, value, age):
    if value is not None and _number(value) is not None and _number(age) is not None and age >= 0:
      stamp = now_s - age
      previous = cache.get(name)
      if previous is None or stamp >= previous[1]:
        cache[name] = (value, stamp)
    entry = cache.get(name)
    if entry is None:
      return None
    held_value, stamp = entry
    held_age = now_s - stamp
    if held_age < 0:
      cache.pop(name, None)
      return None
    return held_value, held_age
  entries = []
  def append_cached(label, name, suffix="", digits=1, raw_value=None, age=None):
    item = cached(name, raw_value, age)
    age_text = (f"최근 값 · CAN {item[1]:.1f}초 전" if item and item[1] > 1.5
                else f"CAN {item[1]:.1f}초 전" if item else "수신 대기")
    display_label, raw_value = f"{label} ({age_text})", item[0] if item else None
    entries.append({"label": display_label, "value": _fmt(raw_value, suffix, digits)})
    return item
  def add(label, name, suffix="", digits=1):
    item = _packet_item(packet, name)
    return append_cached(label, name, suffix, digits, *(item or (None, None)))
  # Populate the independent thermal cache even though these rows are rendered
  # in their own group below.
  for name in ("coolant_inlet_c", "coolant_temp_b_c", "pack_heater_kw_est", "compressor_rpm_est"):
    item = _packet_item(packet, name)
    cached(name, *(item or (None, None)))
  add("배터리 잔량", "can_soc_235_percent", "%")
  secondary_soc = _packet_item(packet, "can_soc_2fa_percent")
  secondary_soc = cached("can_soc_2fa_percent", *(secondary_soc or (None, None)))
  if cached("can_soc_235_percent", None, None) is None or secondary_soc is not None:
    add("배터리 잔량 보조값", "can_soc_2fa_percent", "%")
  append_cached("배터리 전압", "pack_voltage_v", " V", 1, voltage_v, voltage_age)
  power_raw = _packet_item(packet, "can_pack_power_kw")
  append_cached("팩 전력", "can_pack_power_kw", " kW", 2, *(power_raw or (None, None)))
  append_cached("팩 전류", "pack_current_a", " A", 1, current, current_age)
  add("최고 배터리 온도", "max_temp_c", " °C")
  add("최저 배터리 온도", "min_temp_c", " °C")
  add("BMS 회생 한도", "can_regen_limit_kw", " kW", 2)
  cell_array = _packet_item(packet, "cell_voltages_v")
  cells = cell_array[0] if cell_array is not None else None
  valid_cells = isinstance(cells, (tuple, list)) and len(cells) == 108 and all(_number(v) is not None for v in cells)
  highest, lowest = (max(cells), min(cells)) if valid_cells else (None, None)
  delta = (highest - lowest) * 1000 if valid_cells else None
  age = cell_array[1] if valid_cells else None
  append_cached("셀 최고 전압", "max_cell_v", " V", 3, highest, age)
  append_cached("셀 최저 전압", "min_cell_v", " V", 3, lowest, age)
  append_cached("셀 전압차", "cell_delta_mv", " mV", 0, delta, age)
  charge_stamp = _number(_get(car, "pv5ChargeInputMonoTime")) if car is not None else None
  previous_charge = vehicle_cache.get("charge_input_stamp")
  if charge_stamp is not None and charge_stamp > 0 and (previous_charge is None or charge_stamp >= previous_charge[0]):
    vehicle_cache["charge_input_stamp"] = (charge_stamp, now_s)
    previous_charge = vehicle_cache["charge_input_stamp"]
  charge_age = (now_boot_ns - previous_charge[0]) / 1e9 if previous_charge is not None else None
  charge_text = f"마지막 입력 증거 · 차량 {charge_age:.1f}초 전" if charge_age is not None and charge_age >= 0 else "수신 기록 없음"
  entries.append({"label": "충전 입력 증거", "value": charge_text})
  received = any(_packet_item(packet, name) is not None for name in cache)
  state = "수신 중" if received or valid_cells or voltage_v is not None or current is not None else (
    "최근 값 보관 중" if cache else "CAN 데이터 대기")
  entries.append({"label": "데이터 상태", "value": state})
  return {"title": "배터리·충전", "items": entries}


def _climate_power_items(packet, now_s):
  # These estimates describe the latest parked snapshot. The historical CAN
  # cache can outlive source expiry or a malformed update, so do not use it here.
  sampled_at = _get(packet, "sampled_at")
  elapsed = now_s - sampled_at if finite_number(sampled_at) else -1
  compressor, ptc, total = panel_from_wire(packet, elapsed).climate_power_kw()
  return [
    {"label": "압축기 전력 추정", "value": _fmt(compressor, " kW", 2)},
    {"label": "실내 PTC 히터 전력 추정", "value": _fmt(ptc, " kW", 2)},
    {"label": "압축기·PTC 합계 추정", "value": _fmt(total, " kW", 2)},
  ]


def _climate_group(cache, now_boot_ns, packet=None):
  """Show independently aged, receive-only PV5 thermal/CAN values."""
  now_s = now_boot_ns / 1e9
  fields = (
    ("실내 공조 상태 추정", "pv5_hvac_on", "", 0),
    ("송풍 단계 추정", "pv5_blower_stage", "단", 0),
    ("송풍기 부하 지표 추정", "pv5_blower_load_index", "", 0),
    ("외기 온도 추정", "pv5_ambient_c", " °C", 1),
    ("실내 온도 추정", "pv5_cabin_temp_primary_c", " °C", 1),
    ("공기 유입 모드 추정", "pv5_recirc_code", "", 0),
    ("송풍 목표 원시 카운트", "pv5_blower_target_count", "", 0),
    ("송풍 실제 원시 카운트", "pv5_blower_actual_count", "", 0),
    ("공조 제어기 전압 추정", "pv5_climate_controller_voltage_v", " V", 1),
    ("압축기 운전 상태 추정", "pv5_compressor_running_candidate", "", 0),
    ("배터리 히터 전력", "pack_heater_kw_est", " kW", 2),
    ("배터리 냉각수 In", "coolant_inlet_c", " °C", 0),
    ("배터리 냉각수 Out", "coolant_temp_b_c", " °C", 0),
    ("컴프레서 원시 카운트", "compressor_rpm_est", "", 0),
  )
  items = _climate_power_items(packet, now_s)
  for label, key, suffix, digits in fields:
    entry = cache.get(key)
    age = now_s - entry[1] if entry else -1
    value = None
    if age >= 0:
      raw = entry[0]
      if key in ("pv5_hvac_on", "pv5_compressor_running_candidate"):
        value = _binary_state(raw, "가동" if key == "pv5_compressor_running_candidate" else "켜짐",
                              "정지" if key == "pv5_compressor_running_candidate" else "꺼짐")
      elif key == "pv5_recirc_code":
        value = {1: "내기 순환", 2: "외기 유입"}.get(raw)
      else:
        value = _fmt(raw, suffix, digits)
      label += f" (최근 값 · CAN {age:.1f}초 전)" if age > 1.5 else f" (CAN {age:.1f}초 전)"
    else:
      label += " (수신 대기)"
    items.append({"label": label, "value": value})
  return {"title": "공조·열관리", "items": items}
