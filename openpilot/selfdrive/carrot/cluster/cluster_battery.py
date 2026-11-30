"""Display-only battery values. No CAN, diagnostics, or thermal-control commands."""
from dataclasses import dataclass
import math
from statistics import median


MAX_AGE_S = 5.0
BATTERY_HOLD_S = 60.0
CAN_MAX_AGE_S = 0.5
CAN_SOC_FIELDS = (('can_soc_2fa_percent', '0x2FA'), ('can_soc_235_percent', '0x235'))
PASSIVE_CAN_SCALARS = frozenset(('can_pack_power_kw', *(name for name, _ in CAN_SOC_FIELDS)))
THERMAL_MODES = frozenset(('idle', 'cooling', 'heating', 'mixed'))
CHARGE_MODES = frozenset(('off', 'ac', 'dc'))
# Observed PV5 response topology, not a claim about physical pack geometry.
ARRAYS = {'cell_voltages_v': (108, 2.0, 4.5), 'module_temps_c': (15, -40.0, 90.0)}
LIMITS = {
    'soc_percent': (0.0, 100.0),
    'max_temp_c': (-50.0, 130.0),
    'min_temp_c': (-50.0, 130.0),
    'pack_power_kw': (-2000.0, 2000.0),
    'can_pack_power_kw': (-500.0, 500.0),
    **{name: (0.0, 100.0) for name, _ in CAN_SOC_FIELDS},
    'cell_delta_mv': (0.0, 5000.0),
    'coolant_inlet_c': (-50.0, 130.0),
    'thermal_power_kw': (0.0, 100.0),
    'dc_charge_80_min': (0.0, 3600.0),
    'temp_change_5min_c': (-180.0, 180.0),
    'pack_voltage_v': (150.0, 550.0),
    'pack_current_a': (-1000.0, 1000.0),
}
METRICS = frozenset((*LIMITS, *ARRAYS, 'thermal_mode', 'charge_mode'))
LEGACY_METRICS = METRICS - PASSIVE_CAN_SCALARS


def field_max_age_s(name):
    if name in PASSIVE_CAN_SCALARS:
        return CAN_MAX_AGE_S
    return MAX_AGE_S if name == 'pack_power_kw' else BATTERY_HOLD_S


def finite_number(value):
    try:
        return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)
    except OverflowError:
        return False


def battery_temperature_color(value):
    """Display reference only, not Kia BMS protection/operating thresholds.

    Classify the shown integer, matching the overview's existing .0f format.
    Unknown/out-of-contract input stays gray, never a white normal reading.
    """
    if not valid_value('max_temp_c', value):
        return (155, 160, 165)
    shown = round(value)
    if shown < 5:
        return (95, 175, 255)
    if shown >= 35:
        return (255, 80, 80)
    if shown < 10:
        return (160, 215, 255)
    if shown > 30:
        return (255, 215, 70)
    return (255, 255, 255)


def valid_value(name, value):
    if name == 'thermal_mode':
        return isinstance(value, str) and value in THERMAL_MODES
    if name == 'charge_mode':
        return isinstance(value, str) and value in CHARGE_MODES
    if name in ARRAYS:
        count, low, high = ARRAYS[name]
        return (isinstance(value, (list, tuple)) and len(value) == count
                and any(v is not None for v in value)
                and all(v is None or (finite_number(v) and low <= v <= high) for v in value))
    limits = LIMITS.get(name)
    return limits is not None and finite_number(value) and limits[0] <= value <= limits[1]


@dataclass(frozen=True, slots=True)
class BatteryPanelData:
    # Each field retains its own age. A fresh SOC must not revive an old temperature.
    fields: tuple[tuple[str, float | str | tuple, float], ...] = ()
    status: str = 'waiting'

    def value(self, name):
        return next((value for key, value, _ in self.fields if key == name), None)

    @property
    def oldest_age_s(self):
        return max((age for _, _, age in self.fields), default=None)


def panel_from_wire(record, elapsed_s=0.0):
    """Decode a bounded snapshot; malformed/expired individual values stay absent."""
    if not isinstance(record, dict) or type(record.get('version')) is not int or record['version'] != 1:
        return BatteryPanelData()
    if not finite_number(elapsed_s) or elapsed_s < 0:
        return BatteryPanelData()
    fields = record.get('fields')
    if not isinstance(fields, dict) or len(fields) > len(LEGACY_METRICS):
        return BatteryPanelData()
    pending = record.get('unverified_fields', [])
    if (not isinstance(pending, list) or len(pending) > len(LEGACY_METRICS)
            or any(not isinstance(name, str) or name not in LEGACY_METRICS for name in pending)):
        return BatteryPanelData()
    estimates = record.get('can_estimates', {})
    if not isinstance(estimates, dict) or len(estimates) > len(PASSIVE_CAN_SCALARS):
        estimates = {}
    accepted = []
    for name in sorted(METRICS):
        item = (estimates if name in PASSIVE_CAN_SCALARS else fields).get(name)
        if not isinstance(item, dict):
            continue
        value, age = item.get('value'), item.get('age_s')
        if not valid_value(name, value) or not finite_number(age) or age < 0:
            continue
        age += elapsed_s
        if age <= field_max_age_s(name):
            accepted.append((name, tuple(value) if name in ARRAYS else value, age))
    values = {key: value for key, value, _ in accepted}
    # Do not present a self-contradictory temperature range.
    if values.get('min_temp_c', -math.inf) > values.get('max_temp_c', math.inf):
        accepted = [entry for entry in accepted if entry[0] not in ('min_temp_c', 'max_temp_c', 'temp_change_5min_c')]
    status = record.get('status', 'waiting')
    if status not in ('waiting', 'profile_required', 'receiving'):
        status = 'waiting'
    if accepted:
        status = 'unverified' if any(name in PASSIVE_CAN_SCALARS or name in pending for name, _, _ in accepted) else 'receiving'
    else:
        status = 'profile_required' if status == 'profile_required' else 'waiting'
    return BatteryPanelData(tuple(accepted), status)


def packet_from_metrics(metrics, now, status='waiting', unverified=()):
    fields, estimates = {}, {}
    for name, (value, stamp) in metrics.items():
        if name in METRICS and valid_value(name, value) and finite_number(stamp) and 0 <= now - stamp <= field_max_age_s(name):
            target = estimates if name in PASSIVE_CAN_SCALARS else fields
            target[name] = {'value': value, 'age_s': now - stamp}
    packet = {'version': 1, 'sampled_at': now, 'status': status, 'fields': fields}
    # Older v1 receivers enforce the original field count and pending names.
    # This optional map leaves both legacy keys intact and is always provisional.
    if estimates:
        packet['can_estimates'] = estimates
    pending = sorted(name for name in fields if name in unverified)
    if pending:
        packet['unverified_fields'] = pending
    return packet


def remote_panel(snapshot, now):
    """Translate sender-relative ages without assuming synchronized host clocks."""
    if snapshot is None:
        return BatteryPanelData()
    received, record = snapshot
    if not isinstance(record, dict) or not finite_number(received) or not 0 <= now - received < 0.5:
        return BatteryPanelData()
    battery, sent = record.get('battery_hud'), record.get('sent')
    if not isinstance(battery, dict) or not finite_number(sent):
        return BatteryPanelData()
    sampled = battery.get('sampled_at')
    if not finite_number(sampled) or not 0 <= sent - sampled <= MAX_AGE_S:
        return BatteryPanelData()
    # Socket transit before the receiver timestamp cannot be measured from these clocks.
    return panel_from_wire(battery, sent - sampled + now - received)


@dataclass(frozen=True, slots=True)
class CellVoltageProfile:
    deviations_mv: tuple[float, ...]
    limit_mv: int
    spread_mv: float
    lowest_slot: int
    lowest_count: int
    lowest_v: float


def cell_voltage_profile(values):
    """One complete snapshot in channel order; a partial array has no pack statistics."""
    if not valid_value('cell_voltages_v', values) or None in values:
        return None
    center = median(values)
    # Bound float noise at axis boundaries, well below OBD measurement resolution.
    deviations = tuple(round((voltage - center) * 1000, 6) for voltage in values)
    extent = max(abs(deviation) for deviation in deviations)
    limit = next(limit for limit in (20, 50, 100, 200, 500, 1000, 2000, 5000) if extent <= limit)
    lowest = min(values)
    return CellVoltageProfile(deviations, limit, (max(values) - lowest) * 1000,
                              values.index(lowest) + 1, values.count(lowest), lowest)


def format_module_temperature(value):
    shown = f'{value:.1f}'.removesuffix('.0')
    return f'{shown}°C'


@dataclass(frozen=True, slots=True)
class ModuleTemperatureProfile:
    median_c: float
    hottest_slot: int
    hottest_c: float


def module_temperature_profile(values):
    """Temperatures in sensor-channel order, with ties resolved to the first slot."""
    if not valid_value('module_temps_c', values) or None in values:
        return None
    hottest = max(values)
    return ModuleTemperatureProfile(median(values), values.index(hottest) + 1, hottest)


def heat_color(value, reference, name):
    """Fixed minimum-relative scale; colors are diagnostic, not fault thresholds."""
    if not finite_number(value) or not finite_number(reference) or name not in ARRAYS:
        return (85, 90, 100)
    delta = abs(value - reference)
    knots = (0., 0.02, 0.06, 0.12) if name == 'cell_voltages_v' else (0., 1., 3., 8.)
    colors = ((55, 205, 115), (245, 215, 65), (255, 145, 45), (240, 65, 65))
    if delta == 0:
        return colors[0]
    for i in range(1, len(knots)):
        if delta <= knots[i]:
            ratio = (delta - knots[i-1]) / (knots[i] - knots[i-1])
            # A resolved nonzero difference must not disappear into the green
            # baseline. Keep absolute scales: tiny spreads are not all red.
            if i == 1:
                ratio = .25 + .75 * ratio
            return tuple(round(a + (b-a) * ratio) for a, b in zip(colors[i-1], colors[i], strict=True))
    return colors[-1]


class HeatmapLabels:
    """Two latest value plans, no history/age cache and no graphics ownership."""
    def __init__(self):
        self._plans = {}

    def get(self, name, values):
        count = ARRAYS[name][0]
        key = tuple(values) if valid_value(name, values) else None
        cached = self._plans.get(name)
        if cached is not None and cached[0] == key:
            return cached[1]
        available = [v for v in key if v is not None] if key is not None else []
        reference = min(available) if available else None
        spread = max(available) - reference if available else None
        cells = []
        for i in range(count):
            value = key[i] if key is not None else None
            color = heat_color(value, reference, name)
            ink = (16, 22, 28) if value is not None else (220, 220, 225)
            if name == 'cell_voltages_v':
                number, text = f'{i+1:03d}', f'{value:.2f}' if value is not None else '--'
            else:
                number = ''
                temperature = format_module_temperature(value) if value is not None else '--'
                text = f'T{i+1:02d}  {temperature}'
            cells.append((color, ink, number, text))
        plan = spread, tuple(cells)
        self._plans[name] = key, plan
        return plan


def charging_view(data, gear, speed, fresh_vehicle, stopped_for_s=0.0):
    # Preserve the existing P view; other gears require an observed full second
    # at exactly zero. This selects a layout, never authorizes extra OBD reads.
    return (fresh_vehicle is True and finite_number(speed) and isinstance(data, BatteryPanelData)
            and ((gear == 'P' and 0 <= speed <= 0.1)
                 or (speed == 0 and finite_number(stopped_for_s) and stopped_for_s >= 1.0)))


class StationaryBatteryView:
    """Two timestamps, no history buffer; gaps/invalid motion cancel the dwell."""
    def __init__(self):
        self.since = self.last = None

    def update(self, data, gear, speed, fresh_vehicle, now):
        if not finite_number(now):
            self.since = self.last = None
            return False
        stationary = fresh_vehicle is True and finite_number(speed) and speed == 0
        if not stationary:
            self.since = self.last = None
        else:
            if self.last is None or not 0 <= now - self.last <= 0.3:
                self.since = now
            self.last = now
        elapsed = now - self.since if self.since is not None else 0.0
        return charging_view(data, gear, speed, fresh_vehicle, elapsed)


def panel_labels(data, language='en'):
    """Complete localized labels, shared by the renderer and PC checks."""
    retained = data.oldest_age_s is not None and data.oldest_age_s > MAX_AGE_S
    has_can = any(name in PASSIVE_CAN_SCALARS for name, _, _ in data.fields)
    if language == 'ko':
        return {
            'title': '배터리 종합', 'soc': 'OBD 잔량', 'can_power': 'CAN 팩 전력 추정', 'maximum': '최고 온도',
            'minimum': '최저 온도', 'spread': '온도차', 'consumption': '전체 소비 전력',
            'regeneration': '전체 회생 전력', 'coolant': '배터리 냉각수 입구',
            'charging_power': '배터리 충전 전력',
            'thermal': '열관리 상태 · 소비 전력', 'charge80': '급속충전 80% 예상 시간', 'minutes': '분',
            'cells': '셀 전압차', 'waiting': '배터리 데이터 수신 대기',
            'profile_required': 'PV5 신호 검증 · 프로필 등록 필요',
            'receiving': '이전 수신값 유지 · 최대 60초' if retained else ('CAN 수신 중' if has_can else '전력 5초 · 기타 60초 유효'), 'idle': '대기', 'cooling': '냉각 중',
            'unverified': '이전 수신값 유지 · 실차 미검증' if retained else ('관측값 · 실차 미검증' if has_can else 'OBD 관측값 · 실차 미검증'),
            'heating': '가열 중', 'mixed': '냉각·가열 작동',
        }
    if language == 'zh':
        return {
            'title': '电池信息', 'soc': 'OBD 电量', 'can_power': 'CAN 电池组功率估算', 'maximum': '最高温度',
            'minimum': '最低温度', 'spread': '温差', 'consumption': '总耗电功率',
            'regeneration': '总回收功率', 'coolant': '电池冷却液入口',
            'charging_power': '电池充电功率',
            'thermal': '热管理状态 · 功率', 'charge80': '快充至80%预计时间', 'minutes': '分钟',
            'cells': '电芯电压差', 'waiting': '等待电池数据',
            'profile_required': '需要验证PV5信号并安装配置',
            'receiving': '保留上次数据 · 最长60秒' if retained else ('正在接收 CAN 数据' if has_can else '功率5秒 · 其他60秒有效'), 'idle': '待机', 'cooling': '冷却中',
            'unverified': '保留上次数据 · 实车未验证' if retained else ('观测值 · 实车未验证' if has_can else 'OBD观测值 · 实车未验证'),
            'heating': '加热中', 'mixed': '冷却与加热运行',
        }
    return {
        'title': 'Battery overview', 'soc': 'OBD charge', 'can_power': 'Estimated CAN pack power', 'maximum': 'Maximum temp',
        'minimum': 'Minimum temp', 'spread': 'Spread', 'consumption': 'Total battery draw',
        'regeneration': 'Total regeneration', 'coolant': 'Battery coolant inlet',
        'charging_power': 'Battery charge power',
        'thermal': 'Thermal mode / electrical power', 'charge80': 'DC charge to 80% / estimate', 'minutes': 'min',
        'cells': 'Cell voltage spread', 'waiting': 'Waiting for battery data',
        'profile_required': 'PV5 signals need validation and a profile',
        'receiving': 'Last received values held / up to 60 s' if retained else ('CAN data received' if has_can else 'Power expires at 5 s / others 60 s'), 'idle': 'Standby', 'cooling': 'Cooling',
        'unverified': 'Last received values held / vehicle unverified' if retained else ('Observations · vehicle unverified' if has_can else 'OBD observations · vehicle unverified'),
        'heating': 'Heating', 'mixed': 'Cooling and heating',
    }
