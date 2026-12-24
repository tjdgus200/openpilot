"""Display-only battery values. No CAN, diagnostics, or thermal-control commands."""
from dataclasses import dataclass
import math
from statistics import median


MAX_AGE_S = 5.0
BATTERY_HOLD_S = 60.0
CAN_MAX_AGE_S = 0.5
CAN_MODULE_TEMPS_MAX_AGE_S = 2.5
CAN_CELL_VOLTAGES_MAX_AGE_S = 2.5
PV5_CAN_SOC_FIELD = 'can_soc_235_percent'
PV5_CAN_REGEN_LIMIT_FIELD = 'can_regen_limit_kw'
PV5_CAN_REGEN_LIMIT_KEY = 'can_regen_limits'
CAN_SOC_FIELDS = (('can_soc_2fa_percent', '0x2FA'), (PV5_CAN_SOC_FIELD, '0x235'))
CAN_POWER_SOC_ESTIMATES = frozenset(('can_pack_power_kw', *(name for name, _ in CAN_SOC_FIELDS)))
# Legacy wire names for the raw compressor count and confirmed pack heater kW.
CAN_THERMAL_ESTIMATES = frozenset(('compressor_rpm_est', 'pack_heater_kw_est'))
PV5_COMPRESSOR_KW_FIELD = 'compressor_kw_est'
PV5_CABIN_PTC_KW_FIELD = 'cabin_ptc_kw_est'
PV5_CAN_CLIMATE_POWER_KEY = 'can_climate_power_estimates'
PV5_CAN_CLIMATE_POWER_FIELDS = frozenset((PV5_COMPRESSOR_KW_FIELD, PV5_CABIN_PTC_KW_FIELD))
# An older HUD bounds can_estimates to the original three power/SOC fields.
COOLANT_TEMP_B_FIELD = 'coolant_temp_b_c'
DRIVE_TEMP_FIELD = 'drive_temp_c_est'
# Model-paired Jetson painters import this symbol and look up the 'drive_cooling' label.
# Only the Python interface is shared. Never decode a legacy coolant sample as B13.
DRIVE_COOLING_TEMP_FIELD = DRIVE_TEMP_FIELD
CAN_WIRE_GROUPS = {
    'can_estimates': CAN_POWER_SOC_ESTIMATES,
    PV5_CAN_REGEN_LIMIT_KEY: frozenset((PV5_CAN_REGEN_LIMIT_FIELD,)),
    'can_thermal_estimates': CAN_THERMAL_ESTIMATES,
    # Older v1 HUDs bound the legacy thermal bucket to its original two fields.
    PV5_CAN_CLIMATE_POWER_KEY: PV5_CAN_CLIMATE_POWER_FIELDS,
    'can_coolant_estimates': frozenset((COOLANT_TEMP_B_FIELD,)),
    # Separate wire key so mixed-version pairs leave this reading blank.
    'can_drive_temp_estimates': frozenset((DRIVE_TEMP_FIELD,)),
}
CAN_WIRE_KEY = {name: key for key, names in CAN_WIRE_GROUPS.items() for name in names}
PASSIVE_CAN_SCALARS = frozenset(CAN_WIRE_KEY)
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
    # Unsigned centikilowatts, with the unverified all-ones code omitted.
    PV5_CAN_REGEN_LIMIT_FIELD: (0.0, 655.34),
    **{name: (0.0, 100.0) for name, _ in CAN_SOC_FIELDS},
    'cell_delta_mv': (0.0, 5000.0),
    'coolant_inlet_c': (-50.0, 130.0),  # Legacy wire key for temperature A.
    COOLANT_TEMP_B_FIELD: (0.0, 127.0),
    DRIVE_TEMP_FIELD: (-41.0, 212.0),  # B13 codes 1..254, offset -42.
    'thermal_power_kw': (0.0, 100.0),
    # Raw unsigned encodings, with the all-ones value withheld.
    'compressor_rpm_est': (0, 65534),
    'pack_heater_kw_est': (0.0, 25.4),
    PV5_COMPRESSOR_KW_FIELD: (0.0, 5.08),
    PV5_CABIN_PTC_KW_FIELD: (0.0, 2.52),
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


def format_pack_power_kw(value, *, fixed=False):
    if value is None:
        return '--'
    text = f'{value:.2f}'
    if text == '-0.00':
        text = '0.00'
    return text if fixed else text.rstrip('0').rstrip('.')


def format_soc_percent(value):
    if value is None:
        return '--%'
    digits = f'{value:.2f}'.rstrip('0').rstrip('.')
    return f'{digits}%'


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
    if name == DRIVE_TEMP_FIELD and (not finite_number(value) or value % 1 != 0):
        return False
    limits = LIMITS.get(name)
    return limits is not None and finite_number(value) and limits[0] <= value <= limits[1]


@dataclass(frozen=True, slots=True)
class BatteryPanelData:
    # Each field retains its own age. A fresh SOC must not revive an old temperature.
    fields: tuple[tuple[str, float | str | tuple, float], ...] = ()
    status: str = 'waiting'
    can_module_temps_c: tuple[float, ...] | None = None
    can_module_temps_sampled_at: float | None = None
    pack_power_sampled_at: float | None = None
    can_cell_voltages_v: tuple[float, ...] | None = None
    coolant_inlet_from_can: bool = False

    def value(self, name):
        return next((value for key, value, _ in self.fields if key == name), None)

    def climate_power_kw(self):
        """Estimated compressor, cabin PTC and their sum, never pack or battery heater."""
        compressor = ptc = compressor_age = ptc_age = None
        for name, value, age in self.fields:
            if name not in PV5_CAN_CLIMATE_POWER_FIELDS:
                continue
            if not (finite_number(age) and 0 <= age <= CAN_MAX_AGE_S and valid_value(name, value)):
                continue
            if name == PV5_COMPRESSOR_KW_FIELD:
                compressor, compressor_age = value, age
            else:
                ptc, ptc_age = value, age
        # A common age is guaranteed by the producer for two valid readings from one frame.
        total = compressor + ptc if compressor_age is not None and compressor_age == ptc_age else None
        return compressor, ptc, total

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
    groups = {'fields': fields}
    for key, names in CAN_WIRE_GROUPS.items():
        bucket = record.get(key)
        if isinstance(bucket, dict) and len(bucket) <= len(names):
            groups[key] = bucket
    accepted = []
    coolant_inlet_from_can = False
    can_module_temps = can_module_temps_sampled_at = pack_power_sampled_at = can_cell_voltages = None
    sampled_at = record.get('sampled_at')
    for name in sorted(METRICS):
        group = groups.get(CAN_WIRE_KEY.get(name, 'fields'))
        item = group.get(name) if group is not None else None
        if not isinstance(item, dict):
            continue
        value, age = item.get('value'), item.get('age_s')
        if not valid_value(name, value) or not finite_number(age) or age < 0:
            continue
        age += elapsed_s
        if age <= field_max_age_s(name):
            value = tuple(value) if name in ARRAYS else value
            accepted.append((name, value, age))
            if name == 'coolant_inlet_c':
                coolant_inlet_from_can = item.get('source') == 'can'
            if (name == 'cell_voltages_v' and item.get('source') == 'can' and name not in pending
                    and age <= CAN_CELL_VOLTAGES_MAX_AGE_S and None not in value):
                can_cell_voltages = value
            if name == 'can_pack_power_kw' and finite_number(sampled_at) and sampled_at >= item['age_s']:
                pack_power_sampled_at = sampled_at - item['age_s']
            if (name == 'module_temps_c' and item.get('source') == 'can' and name not in pending
                    and age <= CAN_MODULE_TEMPS_MAX_AGE_S and all(v is not None and v >= 0 for v in value)
                    and finite_number(sampled_at) and sampled_at >= item['age_s']):
                can_module_temps = value
                can_module_temps_sampled_at = sampled_at - item['age_s']
    values = {key: value for key, value, _ in accepted}
    # Do not present a self-contradictory temperature range.
    if values.get('min_temp_c', -math.inf) > values.get('max_temp_c', math.inf):
        accepted = [entry for entry in accepted if entry[0] not in ('min_temp_c', 'max_temp_c', 'temp_change_5min_c')]
    status = record.get('status', 'waiting')
    if status not in ('waiting', 'profile_required', 'receiving'):
        status = 'waiting'
    if accepted:
        pending = set(pending)
        if coolant_inlet_from_can:
            # Older senders marked the confirmed passive inlet as unverified.
            pending.discard('coolant_inlet_c')
        status = ('unverified' if any(name in pending or name == DRIVE_TEMP_FIELD for name, _, _ in accepted)
                  else 'receiving')
    else:
        status = 'profile_required' if status == 'profile_required' else 'waiting'
    return BatteryPanelData(tuple(accepted), status, can_module_temps, can_module_temps_sampled_at,
                            pack_power_sampled_at, can_cell_voltages, coolant_inlet_from_can)


def packet_from_metrics(metrics, now, status='waiting', unverified=()):
    fields = {}
    packet = {'version': 1, 'sampled_at': now, 'status': status, 'fields': fields}
    for name, (value, stamp) in metrics.items():
        if name in METRICS and valid_value(name, value) and finite_number(stamp) and 0 <= now - stamp <= field_max_age_s(name):
            key = CAN_WIRE_KEY.get(name)
            target = fields if key is None else packet.setdefault(key, {})
            target[name] = {'value': value, 'age_s': now - stamp}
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


# Charging is inferred from the passive pack estimate while parked. The source
# has no verified plug-state signal, so the threshold and dwell reject brief
# negative readings and the grace accommodates a charger taper or short pause.
CHARGE_START_KW = 1.0
CHARGE_HOLD_KW = 0.1
CHARGE_START_S = 3.0
CHARGE_GRACE_S = 12.0
CHARGE_PARK_DISPLAY_HOLD_S = 1.0
CHARGE_SAMPLE_S = 1.0
CHARGE_HISTORY_LIMIT = 180


@dataclass(frozen=True, slots=True)
class ChargeSample:
    elapsed_s: float
    power_kw: float | None
    temp_min_c: float | None
    temp_mean_c: float | None
    temp_max_c: float | None
    begins_segment: bool = False
    begins_temp_segment: bool = False
    temp_elapsed_s: float | None = None


@dataclass(frozen=True, slots=True)
class ChargeHistory:
    elapsed_s: float
    current: ChargeSample
    samples: tuple[ChargeSample, ...]
    observed_energy_kwh: float | None = None
    peak_input_kw: float | None = None
    park_confirmed: bool = True


class ChargeSession:
    """Process-local observations for the active charge, sampled off the same HUD packet."""
    def __init__(self):
        self._reset()

    def _reset(self):
        self._candidate = None
        self._last_frame = None
        self._last_incoming = None
        self._samples = ()
        self._history = None
        self._interval = CHARGE_SAMPLE_S
        self._power_break = self._temp_break = False
        self._temp_stamp = self._temp_elapsed = None
        self._last_park = None
        self._waiting_history = None
        self._park_gap = False
        self._reset_power_totals()

    def _reset_power_totals(self):
        self._observed_kwh = self._peak_kw = None
        self._power_stamp = self._previous_kw = None

    def _observe_power(self, power, stamp):
        # Measure intervals in the sender's clock; a cached HUD packet is one observation.
        if power is None or stamp is None:
            self._previous_kw = None
            return
        if self._power_stamp is not None:
            elapsed = stamp - self._power_stamp
            if elapsed < -1e-6:
                self._previous_kw = None
                return
            if elapsed <= 1e-6:
                return
            if self._previous_kw is not None and elapsed <= CAN_MAX_AGE_S:
                self._observed_kwh = (self._observed_kwh or 0.) + (self._previous_kw + power) * elapsed / 7200.
        self._power_stamp, self._previous_kw = stamp, power
        self._peak_kw = power if self._peak_kw is None else max(self._peak_kw, power)

    def update(self, data, parked, now):
        if parked is False or not finite_number(now):
            self._reset()
            return None
        if self._last_frame is not None:
            frame_gap = now - self._last_frame
            if frame_gap < 0 or (self._last_incoming is not None and now - self._last_incoming >= CHARGE_GRACE_S):
                self._reset()
            elif frame_gap > CAN_MAX_AGE_S:
                self._previous_kw = None
                if self._history is None:
                    self._candidate = None
                self._power_break = self._temp_break = True
        self._last_frame = now
        if parked is not True:
            self._previous_kw = None
            self._park_gap = True
            if self._history is None:
                self._candidate = None
                return None
            long_gap = now - self._last_park > CHARGE_PARK_DISPLAY_HOLD_S
            self._power_break |= long_gap or data.value('can_pack_power_kw') is None
            self._temp_break |= long_gap or data.can_module_temps_c is None
            if long_gap:
                return None
            if self._waiting_history is None:
                elapsed = self._history.elapsed_s
                unavailable = ChargeSample(elapsed, None, None, None, None, True, True)
                self._waiting_history = ChargeHistory(elapsed, unavailable, self._history.samples,
                                                      self._observed_kwh, self._peak_kw, park_confirmed=False)
            return self._waiting_history
        resumed, self._park_gap = self._park_gap, False
        if resumed and self._last_park is not None and now - self._last_park > CHARGE_PARK_DISPLAY_HOLD_S:
            self._power_break = self._temp_break = True
        self._last_park = now
        self._waiting_history = None

        raw_power = data.value('can_pack_power_kw')
        power = max(0.0, -raw_power) if valid_value('can_pack_power_kw', raw_power) else None
        temps = data.can_module_temps_c
        stamp = data.can_module_temps_sampled_at
        if stamp is not None and self._temp_stamp is not None and stamp < self._temp_stamp - 1e-6:
            temps = None
        if self._history is None:
            if power is None or power < CHARGE_START_KW:
                self._candidate = None
                return None
            if self._candidate is None:
                self._temp_stamp = self._temp_elapsed = None
                self._candidate = now, self._sample(0.0, power, temps, data)
                self._reset_power_totals()
        start, first = self._candidate
        self._observe_power(power, data.pack_power_sampled_at)
        if self._history is None:
            if now - start < CHARGE_START_S:
                return None
            self._samples = (first,)
            self._power_break = self._temp_break = False

        if power is not None and power > CHARGE_HOLD_KW:
            self._last_incoming = now
        elapsed = now - start
        self._power_break |= power is None
        self._temp_break |= temps is None
        previous = self._history.current if self._history is not None else None
        if (not resumed and previous is not None and elapsed - previous.elapsed_s < CHARGE_SAMPLE_S
                and (previous.power_kw is None) == (power is None)
                and (previous.temp_min_c is None) == (temps is None)):
            return self._history
        current = self._sample(elapsed, power, temps, data)
        if elapsed - self._samples[-1].elapsed_s >= self._interval:
            self._samples += (current,)
            self._power_break = self._temp_break = False
            if len(self._samples) >= CHARGE_HISTORY_LIMIT:
                self._compact()
        self._history = ChargeHistory(elapsed, current, self._samples, self._observed_kwh, self._peak_kw)
        return self._history

    def _sample(self, elapsed, power, temps, data):
        temperature = (None, None, None)
        temp_elapsed = None
        if temps is not None:
            stamp = data.can_module_temps_sampled_at
            if stamp is None or self._temp_stamp is None or stamp - self._temp_stamp > 1e-6:
                # Publish a point only for a new sweep. Its first frame's age
                # already includes sender processing and time since USB reception.
                age = next((age for name, _, age in data.fields if name == 'module_temps_c'), 0.0)
                self._temp_elapsed = max(self._temp_elapsed or 0.0, elapsed - age)
                self._temp_stamp = stamp
            temp_elapsed = self._temp_elapsed
            temperature = min(temps), sum(temps) / len(temps), max(temps)
        return ChargeSample(elapsed, power, *temperature, self._power_break, self._temp_break, temp_elapsed)

    def _compact(self):
        # Preserve actual timestamps, the first and latest observation, and
        # breaks crossed by any dropped point. The next interval doubles.
        points = [self._samples[0]]
        for i in range(2, len(self._samples), 2):
            dropped, kept = self._samples[i - 1:i + 1]
            points.append(ChargeSample(kept.elapsed_s, kept.power_kw, kept.temp_min_c, kept.temp_mean_c, kept.temp_max_c,
                                       kept.begins_segment or dropped.begins_segment or dropped.power_kw is None,
                                       kept.begins_temp_segment or dropped.begins_temp_segment or dropped.temp_min_c is None,
                                       kept.temp_elapsed_s))
        if points[-1].elapsed_s != self._samples[-1].elapsed_s:
            points.append(self._samples[-1])
        self._samples = tuple(points)
        self._interval *= 2.0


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
    has_can = data.coolant_inlet_from_can or any(name in PASSIVE_CAN_SCALARS or name == COOLANT_TEMP_B_FIELD for name, _, _ in data.fields)
    if language == 'ko':
        return {
            'title': '배터리 종합', 'soc': '배터리 잔량', 'can_power': '전력 사용량', 'maximum': '최고 온도',
            'minimum': '최저 온도', 'spread': '온도차', 'consumption': '전체 소비 전력',
            'regeneration': '전체 회생 전력', 'coolant': '배터리 냉각수 온도',
            'drive_cooling': '구동계 온도', 'charging_power': '배터리 충전 전력',
            'compressor_raw': '컴프레서 원시값', 'pack_heater': '팩 히터',
            'thermal': '열관리 상태 · 소비 전력', 'charge80': '급속충전 80% 예상 시간', 'minutes': '분',
            'cells': '셀 전압차', 'waiting': '배터리 데이터 수신 대기',
            'profile_required': 'PV5 신호 검증 · 프로필 등록 필요',
            'receiving': '이전 수신값 유지 · 최대 60초' if retained else ('CAN 수신 중' if has_can else '전력 5초 · 기타 60초 유효'), 'idle': '대기', 'cooling': '냉각 중',
            'unverified': '이전 수신값 유지 · 실차 미검증' if retained else ('일부 항목 실차 미검증' if has_can else 'OBD 관측값 · 실차 미검증'),
            'heating': '가열 중', 'mixed': '냉각·가열 작동',
        }
    if language == 'zh':
        return {
            'title': '电池信息', 'soc': '电池电量', 'can_power': '电池组功率', 'maximum': '最高温度',
            'minimum': '最低温度', 'spread': '温差', 'consumption': '总耗电功率',
            'regeneration': '总回收功率', 'coolant': '电池冷却液温度',
            'drive_cooling': '驱动系统温度', 'charging_power': '电池充电功率',
            'compressor_raw': '压缩机原始值', 'pack_heater': '电池加热器',
            'thermal': '热管理状态 · 功率', 'charge80': '快充至80%预计时间', 'minutes': '分钟',
            'cells': '电芯电压差', 'waiting': '等待电池数据',
            'profile_required': '需要验证PV5信号并安装配置',
            'receiving': '保留上次数据 · 最长60秒' if retained else ('正在接收 CAN 数据' if has_can else '功率5秒 · 其他60秒有效'), 'idle': '待机', 'cooling': '冷却中',
            'unverified': '保留上次数据 · 实车未验证' if retained else ('部分数据未经实车验证' if has_can else 'OBD观测值 · 实车未验证'),
            'heating': '加热中', 'mixed': '冷却与加热运行',
        }
    return {
        'title': 'Battery overview', 'soc': 'Battery SOC', 'can_power': 'Pack power usage', 'maximum': 'Maximum temp',
        'minimum': 'Minimum temp', 'spread': 'Spread', 'consumption': 'Total battery draw',
        'regeneration': 'Total regeneration', 'coolant': 'Battery coolant temp.',
        'drive_cooling': 'Drivetrain temp', 'charging_power': 'Battery charge power',
        'compressor_raw': 'Raw compressor', 'pack_heater': 'Pack heater',
        'thermal': 'Thermal mode / electrical power', 'charge80': 'DC charge to 80% / estimate', 'minutes': 'min',
        'cells': 'Cell voltage spread', 'waiting': 'Waiting for battery data',
        'profile_required': 'PV5 signals need validation and a profile',
        'receiving': 'Last received values held / up to 60 s' if retained else ('CAN data received' if has_can else 'Power expires at 5 s / others 60 s'), 'idle': 'Standby', 'cooling': 'Cooling',
        'unverified': 'Last received values held / vehicle unverified' if retained else ('Some fields unverified' if has_can else 'OBD observations · vehicle unverified'),
        'heating': 'Heating', 'mixed': 'Cooling and heating',
    }
