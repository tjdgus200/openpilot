"""Opt-in PV5 battery telemetry in the low-priority comma HUD worker.

PV5 cell voltages, module temperatures, their derived statistics, pack power,
displayed 0x235 SOC and the owner's raw coolant candidate use receive-only CAN
broadcasts. Optional scalar UDS replies still require a validated profile, and
the worker sends no diagnostic requests or flow control.
A separately configured BLE reader supplies a bounded RAM snapshot; this HUD
worker itself never opens Bluetooth or issues diagnostic requests.
"""
import json
from pathlib import Path
import time

from openpilot.common.pv5_charge_display import (
    CURRENT_SOC_ADDRESS, MAX_POWER_PAIR_GAP_S, VOLTAGE_ADDRESS, pack_current_deciamps, pack_voltage,
)
from openpilot.selfdrive.carrot.cluster.cluster_battery import (
    ARRAYS, CAN_CELL_VOLTAGES_MAX_AGE_S, CAN_MODULE_TEMPS_MAX_AGE_S, CAN_WIRE_GROUPS, METRICS, PASSIVE_CAN_SCALARS,
    field_max_age_s, finite_number, packet_from_metrics, valid_value,
)

PROFILE_PATH = Path('/data/jetlink/pv5-battery-profile.json')
MAX_PROFILE_BYTES = 8192
MAX_SIGNALS = 16
MAX_MESSAGE_BYTES = 1024
REPORT_INTERVAL_S = 1.0
POWER_INTERVAL_S = 0.5
# Match the existing v1 remote_panel receipt cache lifetime.
HUD_RECEIPT_CACHE_S = 0.5
CELL_ADDRESS = 0x215
SECOND_SOC_ADDRESS = 0x235
COMPRESSOR_ADDRESS = 0x145
PACK_HEATER_ADDRESS = 0x25A
BATTERY_BROADCASTS = frozenset((CELL_ADDRESS, VOLTAGE_ADDRESS, CURRENT_SOC_ADDRESS, SECOND_SOC_ADDRESS,
                                COMPRESSOR_ADDRESS, PACK_HEATER_ADDRESS))
POWER_BROADCASTS = frozenset((VOLTAGE_ADDRESS, CURRENT_SOC_ADDRESS))
CAN_COOLANT_MAX_AGE_S = 1.2
# Actual wire order interleaves even and odd pages. Place by index, not arrival.
CELL_STARTS = (1, 27, 53, 79, 105, 14, 40, 66, 92)
CELL_MAX_SWEEP_S = 1.25
TEMP_MAX_PAGE_GAP_S = 0.85
NATIVE_CAN_FIELDS = frozenset((
    'cell_voltages_v', 'cell_delta_mv', 'module_temps_c', 'max_temp_c', 'min_temp_c',
    'soc_percent', 'pack_power_kw', 'temp_change_5min_c', 'coolant_inlet_c',
))
NATIVE_FIELD_MAX_AGE_S = {
    'cell_voltages_v': CAN_CELL_VOLTAGES_MAX_AGE_S,
    'cell_delta_mv': CAN_CELL_VOLTAGES_MAX_AGE_S,
    'module_temps_c': CAN_MODULE_TEMPS_MAX_AGE_S,
    'max_temp_c': CAN_MODULE_TEMPS_MAX_AGE_S,
    'min_temp_c': CAN_MODULE_TEMPS_MAX_AGE_S,
    'coolant_inlet_c': CAN_COOLANT_MAX_AGE_S,
}
SOURCE_LIMITS = {
    'pack_voltage_v': (0.0, 1500.0), 'pack_current_a': (-2000.0, 2000.0),
    'max_cell_v': (0.0, 5.0), 'min_cell_v': (0.0, 5.0),
}
# Arrays and charge enums use dedicated decoders. Scalar profiles must not
# accept them as arbitrary one-byte signals.
PRODUCED = (METRICS - ARRAYS.keys() - PASSIVE_CAN_SCALARS - {'temp_change_5min_c', 'charge_mode'}) | SOURCE_LIMITS.keys()


def prepare_native_can_for_send(report, sent):
  # Leave the installed HUD's receipt cache window at the original CAN age.
  elapsed = sent - report['sampled_at']
  fields = report['fields']
  expired = {name for name, ttl in NATIVE_FIELD_MAX_AGE_S.items()
             if name in fields and not 0 <= elapsed <= ttl - HUD_RECEIPT_CACHE_S - fields[name]['age_s']}
  if not expired:
    return report
  result = {**report, 'fields': {name: item for name, item in fields.items() if name not in expired}}
  pending = [name for name in result.pop('unverified_fields', ()) if name not in expired]
  if pending:
    result['unverified_fields'] = pending
  return result


def integer(value, low, high):
    return type(value) is int and low <= value <= high


def validate_profile(value, vehicle):
    if (not isinstance(value, dict) or type(value.get('version')) is not int or value['version'] != 1
        or vehicle != 'KIA_PV5' or value.get('vehicle') != vehicle or value.get('validated') is not True
        or set(value) - {'version', 'vehicle', 'validated', 'validation_reference', 'signals'}):
        return None
    reference = value.get('validation_reference')
    if not isinstance(reference, str) or not reference.strip() or not 1 <= len(reference) <= 128:
        return None
    signals = value.get('signals')
    if not isinstance(signals, list) or not 1 <= len(signals) <= MAX_SIGNALS:
        return None
    names = set()
    for signal in signals:
        if not isinstance(signal, dict) or set(signal) - {
            'name', 'bus', 'response_id', 'did', 'offset', 'size', 'signed', 'scale', 'bias', 'modes', 'mask', 'shift', 'invalid_raw',
        }:
            return None
        name = signal.get('name')
        if not isinstance(name, str) or name not in PRODUCED or name in names:
            return None
        names.add(name)
        for field, low, high in (('bus', 0, 7), ('response_id', 1, 0x7FF), ('did', 0, 0xFFFF), ('offset', 0, 1020)):
            if not integer(signal.get(field), low, high):
                return None
        if type(signal.get('size')) is not int or signal['size'] not in (1, 2, 4):
            return None
        if type(signal.get('signed', False)) is not bool:
            return None
        bits = signal['size'] * 8
        low = -(1 << (bits - 1)) if signal.get('signed', False) else 0
        high = (1 << (bits - 1)) - 1 if signal.get('signed', False) else (1 << bits) - 1
        invalid = signal.get('invalid_raw', [])
        if not isinstance(invalid, list) or len(invalid) > 16 or any(not integer(v, low, high) for v in invalid):
            return None
        if 'mask' in signal:
            if signal.get('signed', False) or not integer(signal['mask'], 1, (1 << (signal['size'] * 8)) - 1):
                return None
            if not integer(signal.get('shift', 0), 0, signal['size'] * 8 - 1):
                return None
        elif 'shift' in signal:
            return None
        if name == 'thermal_mode':
            if 'scale' in signal or 'bias' in signal:
                return None
            modes = signal.get('modes')
            if not isinstance(modes, dict) or not 1 <= len(modes) <= 8:
                return None
            for code, mode in modes.items():
                if not isinstance(code, str) or not code.isascii() or not code.isdigit() or not valid_value(name, mode):
                    return None
        else:
            if 'modes' in signal:
                return None
            for field, default in (('scale', 1.0), ('bias', 0.0)):
                number = signal.get(field, default)
                if not finite_number(number) or abs(number) > 10000 or (field == 'scale' and number == 0):
                    return None
    return signals


class PassiveDecoder:
    """Reassemble only configured ECU replies on configured receive buses."""
    def __init__(self, signals, *, admitted_at=-1.):
        self.signals = signals
        self.addresses = {(s['bus'], s['response_id']) for s in signals}
        self.pending = {}
        self.metrics = {}
        self.last_event_stamp = admitted_at

    def feed(self, bus, address, data, stamp):
        key = bus, address
        if key not in self.addresses or not 0 < len(data) <= 64:
            return
        kind = data[0] >> 4
        if kind == 0:
            self.pending.pop(key, None)
            length, start = data[0] & 15, 1
            if length == 0 and len(data) > 8:
                length, start = data[1], 2
            if length and start + length <= len(data):
                self.decode_payload(bus, address, data[start:start + length], stamp)
        elif kind == 1:
            self.pending.pop(key, None)
            if len(data) < 3:
                return
            length = ((data[0] & 15) << 8) | data[1]
            if not len(data) - 2 < length <= MAX_MESSAGE_BYTES:
                return
            self.pending[key] = (length, bytearray(data[2:]), 1, stamp)
        elif kind == 2:
            item = self.pending.pop(key, None)
            if item is None:
                return
            length, buffer, sequence, first_stamp = item
            if data[0] & 15 != sequence or not 0 <= stamp - first_stamp <= 1.0:
                return
            buffer.extend(data[1:1 + length - len(buffer)])
            if len(buffer) == length:
                self.decode_payload(bus, address, bytes(buffer), stamp)
            else:
                self.pending[key] = length, buffer, (sequence + 1) & 15, first_stamp
        # Flow control is neither generated nor interpreted as telemetry.

    def decode_payload(self, bus, address, payload, stamp):
        if len(payload) < 3 or payload[0] != 0x62:
            return
        did, data = int.from_bytes(payload[1:3], 'big'), payload[3:]
        for signal in self.signals:
            if (signal['bus'], signal['response_id'], signal['did']) != (bus, address, did):
                continue
            start, size, name = signal['offset'], signal['size'], signal['name']
            if start + size > len(data):
                self.metrics.pop(name, None)
                continue
            raw = int.from_bytes(data[start:start + size], 'big', signed=signal.get('signed', False))
            if raw in signal.get('invalid_raw', ()):
                self.metrics.pop(name, None)
                continue
            if 'mask' in signal:
                raw = (raw & signal['mask']) >> signal.get('shift', 0)
            if name == 'thermal_mode':
                value = signal['modes'].get(str(raw))
            else:
                value = raw * signal.get('scale', 1.0) + signal.get('bias', 0.0)
            limits = SOURCE_LIMITS.get(name)
            valid = (finite_number(value) and limits[0] <= value <= limits[1]) if limits else valid_value(name, value)
            if valid:
                self.metrics[name] = value, stamp
            else:
                self.metrics.pop(name, None)
        configured = {signal['name'] for signal in self.signals}
        # These intermediate inputs are never sent to the HUD. Their sign and
        # scale must still be validated, even though voltage/current are hidden.
        for target, first, second, calculate in (
            ('pack_power_kw', 'pack_voltage_v', 'pack_current_a', lambda a, b: a * b / 1000.0),
            ('cell_delta_mv', 'max_cell_v', 'min_cell_v', lambda a, b: (a - b) * 1000.0),
        ):
            if target in configured:
                continue
            a, b = self.metrics.get(first), self.metrics.get(second)
            if a is not None and b is not None and abs(a[1] - b[1]) <= 0.1:
                value = calculate(a[0], b[0])
                if valid_value(target, value):
                    self.metrics[target] = value, min(a[1], b[1])
                    continue
            self.metrics.pop(target, None)

    def consume(self, event, now):
        stamp = event.logMonoTime / 1e9
        if not event.valid or not 0 <= now - stamp <= 1.0 or stamp < self.last_event_stamp:
            return
        self.last_event_stamp = stamp
        # All physical receive buses are below 128; returned TX echoes are not evidence.
        for index, frame in enumerate(event.can):
            if index >= 512:
                break
            # Skip unrelated traffic before copying its payload into Python.
            if (frame.src, frame.address) in self.addresses:
                self.feed(frame.src, frame.address, bytes(frame.dat), stamp)

    def packet(self, now):
        self.pending = {key: item for key, item in self.pending.items() if 0 <= now - item[3] <= 1.0}
        maximum = self.metrics.get('max_temp_c')
        minimum = self.metrics.get('min_temp_c')
        if maximum is not None and minimum is not None and minimum[0] > maximum[0]:
            for name in ('min_temp_c', 'max_temp_c'):
                self.metrics.pop(name, None)
        return packet_from_metrics({k: v for k, v in self.metrics.items() if k not in SOURCE_LIMITS}, now, 'receiving')


class BatterySweeps:
    """Collect PV5 battery broadcasts using the CAN event's clock."""
    def __init__(self, admitted_at, *, power_only=False):
        self.admitted_at = admitted_at
        self.power_only = power_only
        self.broadcasts = POWER_BROADCASTS if power_only else BATTERY_BROADCASTS
        self.last_event_stamp = -1.
        self.first_stamp = None
        self.pages = {}
        self.cell_sample = None
        self.cell_delta_mv = None
        self.temp_first = None
        self.temp_sample = None
        self.temp_interrupted = False
        self.voltage_sample = None
        self.coolant_sample = None
        self.scalar_samples = {}

    def consume(self, event, now):
        stamp = event.logMonoTime / 1e9
        if (not event.valid or not 0 <= now - stamp <= 1.0
            or stamp < max(self.admitted_at, self.last_event_stamp)):
            return
        self.last_event_stamp = stamp
        for index, frame in enumerate(event.can):
            if index >= 512:
                break
            address = frame.address
            if address not in self.broadcasts or frame.src != 0:
                continue
            data = bytes(frame.dat)
            if address == CELL_ADDRESS:
                self.feed(data, stamp)
            else:
                self._feed_scalar_frame(address, data, stamp)

    def _feed_scalar_frame(self, address, data, stamp):
        if address in (COMPRESSOR_ADDRESS, PACK_HEATER_ADDRESS):
            # R28/R01: raw compressor speed and tenths of kW are candidate scales.
            # A bad frame clears only its own display, while a received zero is meaningful.
            if address == COMPRESSOR_ADDRESS:
                name = 'compressor_rpm_est'
                value = int.from_bytes(data[13:15], 'little') if len(data) == 32 else None
            else:
                name = 'pack_heater_kw_est'
                value = data[18] / 10 if len(data) == 32 else None
            if valid_value(name, value):
                self.scalar_samples[name] = value, stamp
            else:
                self.scalar_samples.pop(name, None)
            return
        if address == CURRENT_SOC_ADDRESS and not self.power_only:
            self.coolant_sample = None
            if len(data) == 32 and data[5] != 0xFF:
                # Owner-selected signed byte at index 5. The all-ones
                # pattern is conservatively omitted pending a sentinel map.
                raw = int.from_bytes(data[5:6], 'little', signed=True)
                if valid_value('coolant_inlet_c', raw):
                    self.coolant_sample = raw, stamp
        if len(data) != 32:
            return
        if address == VOLTAGE_ADDRESS:
            voltage = pack_voltage(data)
            if voltage is not None:
                self.voltage_sample = voltage, stamp
            else:
                self.voltage_sample = None
                self.scalar_samples.pop('can_pack_power_kw', None)
        elif address == CURRENT_SOC_ADDRESS:
            if not self.power_only:
                self._feed_soc('can_soc_2fa_percent', data[15] * 5, stamp)
            self.scalar_samples.pop('can_pack_power_kw', None)
            current_raw = pack_current_deciamps(data)
            if self.voltage_sample is None or current_raw is None:
                return
            volts, voltage_stamp = self.voltage_sample
            if voltage_stamp <= stamp <= voltage_stamp + MAX_POWER_PAIR_GAP_S:
                # Integer product keeps the native 0.1 W resolution. Age from
                # the older sample keeps both inputs within the freshness limit.
                self.scalar_samples['can_pack_power_kw'] = volts * current_raw / 10000, voltage_stamp
        elif address == SECOND_SOC_ADDRESS:
            fine = data[9] >> 4
            # Only the high nibble is a fractional SOC count.
            tenths = data[10] * 5 + fine if fine <= 4 else -1
            self._feed_soc('can_soc_235_percent', tenths, stamp)

    def _feed_soc(self, name, tenths, stamp):
        if 0 <= tenths <= 1000:
            self.scalar_samples[name] = tenths / 10, stamp
        else:
            self.scalar_samples.pop(name, None)

    def feed(self, data, stamp):
        if len(data) != 32:
            if len(data) >= 4 and data[3] == 2:
                self.temp_first = None
                self.temp_interrupted = True
            return
        if data[3] == 1:
            self._feed_cells(data, stamp)
        elif data[3] == 2:
            self._feed_temps(data, stamp)

    def _feed_cells(self, data, stamp):
        start = data[4]
        if start == CELL_STARTS[0]:
            self.first_stamp = stamp
            self.pages.clear()
        if self.first_stamp is None:
            return
        # A missed/duplicate page or a long receive gap invalidates this sweep.
        if (start != CELL_STARTS[len(self.pages)]
            or not 0 <= stamp - self.first_stamp <= CELL_MAX_SWEEP_S):
            self.first_stamp = None
            self.pages.clear()
            return
        count = min(13, 109 - start)
        cells_mv = [int.from_bytes(data[i:i+2], 'little') for i in range(5, 5 + count * 2, 2)]
        if not all(2500 <= value <= 4500 for value in cells_mv):
            self.first_stamp = None
            self.pages.clear()
            return
        self.pages[start] = cells_mv
        if len(self.pages) == len(CELL_STARTS):
            cells = tuple(value for page in sorted(self.pages) for value in self.pages[page])
            self.cell_sample = tuple(value / 1000 for value in cells), self.first_stamp, stamp
            self.cell_delta_mv = max(cells) - min(cells)
            self.first_stamp = None
            self.pages.clear()


    def _feed_temps(self, data, stamp):
        start = data[4]
        first, self.temp_first = self.temp_first, None
        if start == 1:
            if first is not None:
                self.temp_interrupted = True
            count = 13
        elif start == 14 and first is not None and 0 < stamp - first[1] <= TEMP_MAX_PAGE_GAP_S:
            count = 2
        else:
            self.temp_interrupted = True
            return
        raw = [int.from_bytes(data[i:i+2], 'little') for i in range(5, 5 + count * 2, 2)]
        # The PV5 capture verifies positive centi-degrees. Reject words that
        # could encode unverified signed values instead of guessing below zero.
        if any(value > 9000 for value in raw):
            self.temp_interrupted = True
            return
        values = tuple(value / 100 for value in raw)
        if start == 1:
            self.temp_first = values, stamp
        else:
            self.temp_sample = first[0] + values, first[1], stamp
            self.temp_interrupted = False

    def fresh_temperature_source(self, now):
        # An interrupted sweep disqualifies the last pair as a current
        # temperature source. The detail chart may still show the aged pair.
        if self.temp_first is not None and now - self.temp_first[1] > TEMP_MAX_PAGE_GAP_S:
            self.temp_first = None
            self.temp_interrupted = True
        return not self.temp_interrupted


class BatteryPublisher:
    def __init__(self, profile_path=PROFILE_PATH):
        self.path = profile_path
        self._can_connection = None
        self.sweeps = None
        self.vehicle = None
        self.next_profile = self.next_report = self.next_power_report = 0.0
        self.decoder = self.socket = None
        self.report = None
        self.messaging = None
        self.profile_bytes = None
        self.slow_metrics = {}
        self.ble_record = None
        self.ble_enabled = False
        self.ble_identity = None
        self.next_ble_read = 0.0
        self.ble_cache_identity = None
        self.ble_metrics = {}
        self.ble_cells = {}
        self.ble_unverified = set()

    def close(self, *, keep_can=False):
        if not keep_can:
            self._can_connection = None
        self.sweeps = None
        self.socket = self.decoder = self.messaging = None
        self.report = self.profile_bytes = None
        self.vehicle = None
        self.next_profile = self.next_report = self.next_power_report = 0.0
        self.slow_metrics = {}
        self.ble_record = None
        self.ble_enabled = False
        self.ble_identity = None
        self.next_ble_read = 0.0
        self.ble_cache_identity = None
        self.ble_metrics = {}
        self.ble_cells = {}
        self.ble_unverified = set()

    def ble_packet(self, record, identity, now):
        """One bounded last-good value per field, scoped to the enrolled config."""
        from openpilot.selfdrive.carrot.obd_battery import CELL_BLOCKS, snapshot_packet
        if identity is None or identity != self.ble_cache_identity:
            self.ble_metrics.clear()
            self.ble_cells.clear()
            self.ble_unverified.clear()
            self.ble_cache_identity = identity
        packet = snapshot_packet(record, now, identity)
        pending = packet.get('unverified_fields', ())
        for name, item in packet['fields'].items():
            stamp = packet['sampled_at'] - item['age_s']
            if name == 'cell_voltages_v':
                ages = item.get('page_ages_s', [item['age_s']] * len(CELL_BLOCKS))
                start = 0
                for index, (_, count) in enumerate(CELL_BLOCKS):
                    if ages[index] is not None:
                        page_stamp = packet['sampled_at'] - ages[index]
                        previous = self.ble_cells.get(index)
                        if previous is None or page_stamp > previous[1]:
                            self.ble_cells[index] = tuple(item['value'][start:start+count]), page_stamp
                    start += count
                self.ble_unverified.discard(name)
                if name in pending:
                    self.ble_unverified.add(name)
                continue
            previous = self.ble_metrics.get(name)
            if previous is None or stamp > previous[1]:
                value = tuple(item['value']) if name in ARRAYS else item['value']
                self.ble_metrics[name] = value, stamp
                self.ble_unverified.discard(name)
                if name in pending:
                    self.ble_unverified.add(name)
        # Four fixed page caches, with independent original ages. A new page
        # never revives an old page; all valid slots use the oldest retained age
        # on the unchanged HUD wire, so older receivers also expire safely.
        self.ble_cells = {index: page for index, page in self.ble_cells.items()
                          if 0 <= now - page[1] <= field_max_age_s('cell_voltages_v')}
        if self.ble_cells:
            cells = []
            for index, (_, count) in enumerate(CELL_BLOCKS):
                page = self.ble_cells.get(index)
                cells.extend(page[0] if page is not None else (None,) * count)
            self.ble_metrics['cell_voltages_v'] = tuple(cells), min(page[1] for page in self.ble_cells.values())
        else:
            self.ble_metrics.pop('cell_voltages_v', None)
        # Reconnect/setup/status writes never renew an observation. No history,
        # disk persistence, BLE operations or additional thread in this worker.
        self.ble_metrics = {name: item for name, item in self.ble_metrics.items()
                            if 0 <= now - item[1] <= field_max_age_s(name)}
        self.ble_unverified.intersection_update(self.ble_metrics)
        return packet_from_metrics(self.ble_metrics, now, packet['status'], unverified=self.ble_unverified)

    def _open_can(self):
        if self._can_connection is None:
            from openpilot.cereal import messaging
            self._can_connection = messaging, messaging.sub_sock('can', conflate=False, timeout=0)
        self.messaging, self.socket = self._can_connection

    def _drain_can(self, now, clock):
        if self.sweeps is not None and self.socket is None:
            self._open_can()
        started = time.monotonic()
        for _ in range(16):
            if time.monotonic() - started >= 0.002:
                break
            event = self.messaging.recv_one_or_none(self.socket)
            if event is None:
                break
            observed_now = clock() if self.sweeps is not None and clock is not None else now
            if self.sweeps is not None:
                self.sweeps.consume(event, observed_now)
            if self.decoder is not None:
                self.decoder.consume(event, observed_now)
        return clock() if self.sweeps is not None and clock is not None else now

    def _with_can_battery(self, report, now):
        if self.sweeps is None or self.sweeps.power_only:
            return report
        can_packet = packet_from_metrics(self.sweeps.scalar_samples, now)
        observed = {}
        for name, sample in (('cell_voltages_v', self.sweeps.cell_sample),
                             ('module_temps_c', self.sweeps.temp_sample)):
            if sample is not None:
                values, first, last = sample
                ttl = CAN_MODULE_TEMPS_MAX_AGE_S if name == 'module_temps_c' else CAN_CELL_VOLTAGES_MAX_AGE_S
                if not 0 <= now - last <= now - first <= ttl:
                    continue
                item = {'value': values, 'age_s': now - first}
                observed[name] = item
                if name == 'cell_voltages_v':
                    item['source'] = 'can'
                    observed['cell_delta_mv'] = {**item, 'value': self.sweeps.cell_delta_mv}
                elif self.sweeps.fresh_temperature_source(now):
                    item['source'] = 'can'
                    observed['max_temp_c'] = {**item, 'value': max(values)}
                    observed['min_temp_c'] = {**item, 'value': min(values)}
        # Only native CAN supplies these fields on screen 8. An absent or
        # expired broadcast must not bring a BLE or UDS sample back into view.
        # Rebase the base report ages to the same clock as the CAN fields.
        # Each HUD tick can carry the latest passive samples at their native cadence.
        elapsed = now - report['sampled_at']
        pending = set(report.get('unverified_fields', ())) - NATIVE_CAN_FIELDS
        if self.sweeps.coolant_sample is not None:
            value, stamp = self.sweeps.coolant_sample
            age = now - stamp
            if 0 <= age <= CAN_COOLANT_MAX_AGE_S:
                # Retain the v1 inlet slot for installed HUDs. This candidate
                # has no verified sensor location or temperature calibration.
                observed['coolant_inlet_c'] = {'value': value, 'age_s': age, 'source': 'can'}
                pending.add('coolant_inlet_c')
        fields = {name: {**item, 'age_s': item['age_s'] + elapsed}
                  for name, item in report['fields'].items() if name not in NATIVE_CAN_FIELDS}
        fields.update(observed)
        result = {**report, 'sampled_at': now, 'fields': fields}
        for key in CAN_WIRE_GROUPS:
            if key in can_packet:
                result[key] = can_packet[key]
            else:
                result.pop(key, None)
        if observed or any(key in can_packet for key in CAN_WIRE_GROUPS):
            result['status'] = 'receiving'
        result.pop('unverified_fields', None)
        if pending:
            result['unverified_fields'] = sorted(pending)
        return result

    def prepare_for_send(self, report, sent):
        if self.sweeps is None or self.sweeps.power_only:
            return report
        return prepare_native_can_for_send(report, sent)

    def update(self, vehicle, enabled, now, *, clock=None, receive_cells=False):
        if not enabled:
            self.close(keep_can=True)
            return None
        if vehicle != self.vehicle or (self.sweeps is not None and self.sweeps.power_only):
            self.close(keep_can=True)
            self.vehicle = vehicle
        if vehicle != 'KIA_PV5' or not receive_cells:
            if self.sweeps is not None and self.decoder is None:
                self.socket = self.messaging = None
            self.sweeps = None
        elif self.sweeps is None:
            self.sweeps = BatterySweeps(clock() if clock is not None else now)
        # Bounded RAM read at 2 Hz; no Bluetooth, subprocess or vehicle requests
        # on the USB HUD worker. BLE connection/response waits run elsewhere.
        from openpilot.selfdrive.carrot.obd_battery import CONFIG, SNAPSHOT, config_id, configuration, read_json
        if now >= self.next_ble_read:
            self.next_ble_read = now + POWER_INTERVAL_S
            self.ble_enabled = vehicle == 'KIA_PV5' and CONFIG.is_file()
            self.ble_record = None
            self.ble_identity = None
            if self.ble_enabled:
                try:
                    self.ble_identity = config_id(configuration(read_json(CONFIG)))
                    self.ble_record = read_json(SNAPSHOT)
                except (OSError, ValueError, TypeError):
                    pass
        if self.ble_enabled:
            # Compare against the post-read clock. Neither a newly published
            # snapshot nor a just-expired field may use the earlier IO time.
            self.decoder = None
            self.report = None
            self.slow_metrics.clear()
            if self.sweeps is not None:
                now = self._drain_can(now, clock)
            else:
                self.socket = self.messaging = None
                if clock is not None:
                    now = clock()
            return self._with_can_battery(self.ble_packet(self.ble_record, self.ble_identity, now), now)
        self.ble_metrics.clear()
        self.ble_cells.clear()
        self.ble_unverified.clear()
        self.ble_cache_identity = None
        if now >= self.next_profile:
            self.next_profile = now + 5.0
            try:
                with self.path.open('rb') as file:
                    raw = file.read(MAX_PROFILE_BYTES + 1)
                signals = validate_profile(json.loads(raw) if len(raw) <= MAX_PROFILE_BYTES else None, vehicle)
            except (OSError, ValueError, TypeError):
                raw, signals = None, None
            if raw != self.profile_bytes or signals is None or self.decoder is None:
                if self.sweeps is None:
                    self.socket = self.messaging = None
                self.decoder = None
                self.report = None
                self.slow_metrics = {}
                self.next_report = self.next_power_report = 0.0
                self.profile_bytes = raw
                if signals is not None:
                    # A reused socket can have replies from before this
                    # profile was enabled or before the panel was opened.
                    admitted_at = now if self._can_connection is not None else -1.
                    self._open_can()
                    self.decoder = PassiveDecoder(signals, admitted_at=admitted_at)
        if self.decoder is not None or self.sweeps is not None:
            now = self._drain_can(now, clock)
        if self.decoder is not None:
            if self.report is None or now >= self.next_report:
                self.next_report = now + REPORT_INTERVAL_S
                # Validate ranges at 1 Hz. Preserve receive stamps in the cache.
                self.decoder.packet(now)
                self.slow_metrics = {k: v for k, v in self.decoder.metrics.items()
                                     if k in METRICS and k != 'pack_power_kw' and k not in SOURCE_LIMITS}
            if self.report is None or now >= self.next_power_report:
                self.next_power_report = now + POWER_INTERVAL_S
                metrics = dict(self.slow_metrics)
                if 'pack_power_kw' in self.decoder.metrics:
                    metrics['pack_power_kw'] = self.decoder.metrics['pack_power_kw']
                # Rebase ages, never refresh receive stamps. The existing 10 Hz
                # HUD worker supplies the cadence; no new wakeup or CAN request.
                self.report = packet_from_metrics(metrics, now, 'receiving')
        elif self.report is None or now >= self.next_report:
            self.next_report = now + REPORT_INTERVAL_S
            self.report = packet_from_metrics({}, now, 'profile_required')
        return self._with_can_battery(self.report, now)

    def live_power(self, now, *, clock):
        """Send only fresh CAN power outside screen 8 using the same receive slot."""
        if self.sweeps is None or not self.sweeps.power_only:
            self.close(keep_can=True)
            self.vehicle = 'KIA_PV5'
            self.sweeps = BatterySweeps(clock(), power_only=True)
        now = self._drain_can(now, clock)
        packet = packet_from_metrics(self.sweeps.scalar_samples, now, 'receiving')
        return packet if 'can_estimates' in packet else None

    def parked_can(self, now, *, clock):
        """Keep the existing passive CAN sweep running with no BLE/profile work."""
        if self.vehicle != 'KIA_PV5' or self.sweeps is None or self.sweeps.power_only:
            self.close(keep_can=True)
            self.vehicle = 'KIA_PV5'
            self.sweeps = BatterySweeps(now)
        self.decoder = None
        now = self._drain_can(now, clock)
        return self._with_can_battery(packet_from_metrics({}, now), now)
