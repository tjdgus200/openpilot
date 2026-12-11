"""Exercise the PV5 battery receiver using receive-only fixtures."""
from collections import deque
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import hud_battery as h
from hud_protocol import HEADER, Publisher, SnapshotBuilder, age_warning_packet, encode_snapshot
from openpilot.selfdrive.carrot.cluster.cluster_battery import PV5_CAN_REGEN_LIMIT_FIELD, PV5_CAN_REGEN_LIMIT_KEY, remote_panel


WIRE_ORDER = (1, 27, 53, 79, 105, 14, 40, 66, 92)


def page(start, *, offset=0, kind=1):
    payload = bytearray(b'\xff' * 32)
    payload[3:5] = bytes((kind, start))
    for index in range(min(13, 109 - start)):
        payload[5 + 2 * index:7 + 2 * index] = (3700 + start + index + offset).to_bytes(2, 'little')
    return bytes(payload)


def frame(data, *, bus=0, address=0x215):
    return NS(src=bus, address=address, dat=data)


def voltage_frame(volts, *, bus=0, dlc=32, soc=0, regen_raw=0):
    data = bytearray(dlc)
    data[4:6] = regen_raw.to_bytes(2, 'little')
    data[10] = soc
    data[13:15] = round(volts * 10).to_bytes(2, 'little')
    return frame(bytes(data), bus=bus, address=0x235)


def current_frame(deciamps, *, soc=100, coolant=-1, bus=0, dlc=32):
    data = bytearray(32)
    data[5] = coolant & 0xff
    data[8:10] = deciamps.to_bytes(2, 'little', signed=True)
    data[15] = soc
    return frame(bytes(data[:dlc]), bus=bus, address=0x2FA)


def second_soc_frame(soc, *, fine=0, flags=0, volts=389):
    data = bytearray(voltage_frame(volts).dat)
    data[9] = (fine << 4) | flags
    data[10] = soc
    return frame(bytes(data), address=0x235)


def temp_page(start, values):
    # Last page padding intentionally contains sentinel values.
    payload = bytearray(b'\xff' * 32)
    payload[3:5] = bytes((2, start))
    for index, value in enumerate(values):
        payload[5 + 2 * index:7 + 2 * index] = value.to_bytes(2, 'little')
    return bytes(payload)


def event(stamp, *frames, valid=True):
    return NS(valid=valid, logMonoTime=round(stamp * 1e9), can=frames)


def sweep(stamp, **page_kwargs):
    return [event(stamp + index * .1125, frame(page(start, **page_kwargs)))
            for index, start in enumerate(WIRE_ORDER)]


class CellBroadcastTest(unittest.TestCase):
    def setUp(self):
        self.queue = deque()
        self.opens = []
        self.receives = 0
        self.now = 100.
        temp = self.enterContext(TemporaryDirectory())
        self.source = h.BatteryPublisher(Path(temp) / 'passive.json')
        self.enterContext(patch.dict(sys.modules, {'openpilot.cereal': NS(messaging=NS(
            sub_sock=self.open, recv_one_or_none=self.receive,
        ))}))
        self.enterContext(patch.object(h.time, 'monotonic', self.clock))

    def clock(self):
        return self.now

    def open(self, name, **kwargs):
        self.opens.append((name, kwargs))
        return object()

    def receive(self, sock):
        self.receives += 1
        return self.queue.popleft() if self.queue else None

    def poll(self, now, vehicle='KIA_PV5', active=True, admitted=True):
        self.now = now
        return self.source.update(vehicle, active, now, clock=self.clock, receive_cells=admitted)

    def test_complete_sweep_uses_wire_order_and_earliest_timestamp(self):
        self.poll(100.)
        events = sweep(100.01)
        self.queue.extend(events[:-1])
        packet = self.poll(100.81)
        self.assertNotIn('cell_voltages_v', packet['fields'])
        self.queue.append(events[-1])
        packet = self.poll(100.95)
        item = packet['fields']['cell_voltages_v']
        values = tuple((3700 + i) / 1000 for i in range(1, 109))
        self.assertEqual(item['value'], values)
        self.assertEqual(self.source.sweeps.cell_sample, (values, 100.01, 100.91))
        self.assertAlmostEqual(item['age_s'], .94)
        remote_wire = json.loads(json.dumps({'sent': packet['sampled_at'] + .01, 'battery_hud': packet}))
        panel = remote_panel((500., remote_wire), 500.02)
        self.assertEqual(panel.value('cell_voltages_v'), values)
        self.assertAlmostEqual(panel.oldest_age_s, .97)
        item = self.poll(101.6)['fields']['cell_voltages_v']
        self.assertAlmostEqual(item['age_s'], 1.59)
        self.assertNotIn('cell_voltages_v', self.poll(102.53)['fields'])

    def test_bad_sweeps_do_not_leak_previous_pages(self):
        for damage in ('wrong_bus', 'echo', 'wrong_address', 'bad_dlc', 'invalid', 'out_of_range',
                       'wrong_kind', 'duplicate', 'missing', 'late', 'out_of_order'):
            with self.subTest(damage=damage):
                assembler = h.BatterySweeps(100.)
                events = sweep(100.)
                stamp = 100.45
                data = page(105)
                cases = {
                    'wrong_bus': event(stamp, frame(data, bus=2)),
                    'echo': event(stamp, frame(data, bus=128)),
                    'wrong_address': event(stamp, frame(data, address=0x216)),
                    'bad_dlc': event(stamp, frame(data[:-1])),
                    'invalid': event(stamp, frame(data), valid=False),
                    'out_of_range': event(stamp, frame(page(105, offset=1200))),
                    'wrong_kind': event(stamp, frame(page(105, kind=2))),
                    'duplicate': event(stamp, frame(page(79))),
                    'missing': event(stamp),
                    'late': events[4],
                    'out_of_order': event(stamp - .2, frame(data)),
                }
                events[4] = cases[damage]
                if damage == 'late':
                    events[-1].logMonoTime = round(101.3 * 1e9)
                for msg in events:
                    assembler.consume(msg, msg.logMonoTime / 1e9)
                self.assertIsNone(assembler.cell_sample)
                for msg in sweep(102.):
                    assembler.consume(msg, msg.logMonoTime / 1e9)
                self.assertEqual(len(assembler.cell_sample[0]), 108)

    def test_page_vehicle_and_identity_gate_reuse_one_socket_without_old_data(self):
        self.poll(100., vehicle='OTHER')
        self.poll(100.01, admitted=False)
        self.assertFalse(self.opens)
        self.poll(100.02)
        self.assertEqual(self.opens, [('can', {'conflate': False, 'timeout': 0})])
        self.queue.extend(sweep(100.03))
        self.assertIsNone(self.poll(100.13, active=False))
        self.assertEqual(self.receives, 1)
        self.assertNotIn('cell_voltages_v', self.poll(100.98)['fields'])
        self.assertFalse(self.queue)
        events = sweep(101.01)
        self.queue.extend(events[:-1])
        self.poll(101.82)
        self.queue.append(events[-1])
        self.assertIn('cell_voltages_v', self.poll(101.94)['fields'])
        self.assertNotIn('cell_voltages_v', self.poll(102.0, admitted=False)['fields'])
        self.assertNotIn('cell_voltages_v', self.poll(102.05, vehicle='OTHER')['fields'])
        self.poll(102.1)
        self.assertEqual(len(self.opens), 1)

    def test_bounded_poll_can_catch_full_sweeps_at_lowest_hud_rate(self):
        self.poll(100.)
        pages = {(19 + i * 11): frame(page(start)) for i, start in enumerate(WIRE_ORDER)}
        unrelated = frame(None, bus=2, address=0x412)
        for start in range(1, 122, 10):
            for index in range(start, start + 10):
                frames = (unrelated,) * 69
                if index in pages:
                    frames += (pages[index],)
                self.queue.append(event(100. + index / 100., *frames))
            result = self.poll(100. + (start + 9) / 100.)
            self.assertFalse(self.queue)
        self.assertIn('cell_voltages_v', result['fields'])
        self.queue.extend(event(101.4, unrelated) for _ in range(100))
        reads = self.receives
        self.poll(101.4)
        self.assertEqual(self.receives - reads, 16)
        with patch.object(h.time, 'monotonic', side_effect=(101.4, 101.401, 101.403)):
            reads = self.receives
            self.source.update('KIA_PV5', True, 101.4, clock=self.clock, receive_cells=True)
            self.assertEqual(self.receives - reads, 1)

    def test_cells_and_coolant_expire_independently_of_soc(self):
        self.poll(100.)
        events = sweep(100.05)
        self.queue.extend(events[:-1])
        self.poll(100.86)
        self.queue.append(events[-1])
        report = self.poll(101.)
        self.assertEqual(report['fields']['cell_voltages_v']['value'][0], 3.701)
        self.assertEqual(report['fields']['cell_voltages_v']['source'], 'can')
        self.assertNotIn('soc_percent', report['fields'])
        self.assertNotIn('coolant_inlet_c', report['fields'])
        self.assertNotIn('unverified_fields', report)
        self.queue.append(event(101.05, current_frame(0, coolant=24)))
        report = self.poll(101.1)
        self.assertEqual(report['fields']['coolant_inlet_c']['value'], 24)
        self.assertEqual(report['fields']['coolant_inlet_c']['source'], 'can')
        self.assertNotIn('coolant_inlet_c', report.get('unverified_fields', ()))
        report = self.poll(102.6)
        self.assertNotIn('cell_voltages_v', report['fields'])
        self.assertNotIn('cell_delta_mv', report['fields'])
        self.assertNotIn('coolant_inlet_c', report['fields'])
        self.assertNotIn('unverified_fields', report)
        self.assertEqual(len(self.opens), 1)

    def test_temperature_pair_is_independent_and_keeps_slot_order_and_age(self):
        self.poll(100.)
        readings = tuple(range(1000, 1750, 50))
        temp_first = event(100.05, frame(temp_page(1, readings[:13])))
        temp_last = event(100.65, frame(temp_page(14, readings[13:])))
        voltage = sweep(100.01)
        self.queue.extend((voltage[0], temp_first))
        self.queue.extend(voltage[1:6])
        self.assertNotIn('module_temps_c', self.poll(100.64)['fields'])
        self.queue.append(temp_last)
        packet = self.poll(100.67)
        item = packet['fields']['module_temps_c']
        self.assertEqual(item['value'], tuple(value / 100 for value in readings))
        self.assertAlmostEqual(item['age_s'], .62)
        self.assertNotIn('cell_voltages_v', packet['fields'])
        self.queue.extend(voltage[6:])
        packet = self.poll(100.95)
        fields = packet['fields']
        self.assertAlmostEqual(fields['cell_voltages_v']['age_s'], .94)
        self.assertAlmostEqual(fields['module_temps_c']['age_s'], .9)
        remote_wire = json.loads(json.dumps({'sent': packet['sampled_at'], 'battery_hud': packet}))
        self.assertEqual(remote_panel((500., remote_wire), 500.02).value('module_temps_c'), item['value'])
        fields = self.poll(102.53)['fields']
        self.assertNotIn('cell_voltages_v', fields)
        self.assertIn('module_temps_c', fields)
        self.assertNotIn('module_temps_c', self.poll(102.56)['fields'])
        self.assertEqual(len(self.opens), 1)

    def test_temperature_pairs_reject_partial_late_and_out_of_contract_values(self):
        first = temp_page(1, (1500,) * 13)
        second = temp_page(14, (1850, 2400))
        cases = (
            ((100.6, second, 0),),                        # Starts midway through a sweep.
            ((100., first, 0), (100.9, second, 0)),       # Beyond the pairing tolerance.
            ((100., first, 0), (100.6, second, 2)),        # Mirrored bus.
            ((100., first, 0), (100.6, second, 128)),      # Returned transmit echo.
            ((100., first, 0), (100.6, second[:-1], 0)),   # Invalid DLC.
            ((100., first, 0), (100.6, temp_page(14, (1850, 0xffff)), 0)),
            ((100., temp_page(1, (9500,) * 13), 0), (100.6, second, 0)),
            ((100., first, 0), (100.6, temp_page(3, (1500,) * 13), 0), (100.7, second, 0)),
        )
        for entries in cases:
            with self.subTest(entries=entries):
                assembler = h.BatterySweeps(100.)
                for stamp, data, bus in entries:
                    assembler.consume(event(stamp, frame(data, bus=bus)), stamp)
                self.assertIsNone(assembler.temp_sample)
                assembler.consume(event(102., frame(first)), 102.)
                assembler.consume(event(102.6, frame(second)), 102.6)
                self.assertEqual(assembler.temp_sample, ((15.,) * 13 + (18.5, 24.), 102., 102.6))

    def test_temperature_needs_new_can_sweep_after_reentry(self):
        self.poll(100.)
        self.queue.append(event(100.05, frame(temp_page(1, (1600,) * 13))))
        self.assertNotIn('module_temps_c', self.poll(100.1)['fields'])
        self.queue.append(event(100.65, frame(temp_page(14, (1800, 1900)))))
        self.assertIsNone(self.poll(100.2, active=False))
        report = self.poll(100.7)
        self.assertNotIn('module_temps_c', report['fields'])
        self.assertNotIn('unverified_fields', report)
        self.queue.append(event(101., frame(temp_page(1, (2600,) * 13))))
        self.poll(101.1)
        self.queue.append(event(101.6, frame(temp_page(14, (2800, 2900)))))
        report = self.poll(101.65)
        self.assertEqual(report['fields']['module_temps_c']['value'], (26.,) * 13 + (28., 29.))
        self.assertNotIn('unverified_fields', report)
        report = self.poll(103.55)
        self.assertNotIn('module_temps_c', report['fields'])
        self.assertNotIn('max_temp_c', report['fields'])
        self.assertNotIn('unverified_fields', report)
        self.assertEqual(len(self.opens), 1)

    def test_shared_passive_scalar_socket_rejects_pre_activation_replies(self):
        signals = [{'name': name, 'bus': 1, 'response_id': 0x612, 'did': 0xABCD,
                    'offset': 0, 'size': 1, 'signed': False}
                   for name in ('thermal_power_kw', 'coolant_inlet_c')]
        self.source.path.write_text(json.dumps({'version': 1, 'vehicle': 'KIA_PV5',
                                                'validated': True, 'validation_reference': 'fixture',
                                                'signals': signals}), encoding='utf-8')
        self.poll(100.)
        def reply(stamp):
            return event(stamp, frame(b'\x04\x62\xab\xcd\x20', bus=1, address=0x612))
        self.queue.append(reply(100.05))
        self.poll(100.55)
        fields = self.poll(101.06)['fields']
        self.assertEqual(fields['thermal_power_kw']['value'], 32)
        self.assertNotIn('coolant_inlet_c', fields)
        self.poll(101.1, active=False)
        self.queue.append(reply(101.15))
        self.assertNotIn('thermal_power_kw', self.poll(101.2)['fields'])
        self.queue.append(reply(101.3))
        self.poll(101.4)
        fields = self.poll(102.25)['fields']
        self.assertEqual(fields['thermal_power_kw']['value'], 32)
        self.assertNotIn('coolant_inlet_c', fields)
        self.assertEqual(len(self.opens), 1)

    def test_coolant_validity_and_lifecycle_are_independent_of_pack_power(self):
        self.poll(100.)
        self.queue.append(event(100.01, voltage_frame(389), current_frame(123, coolant=-12),
                                second_soc_frame(136)))
        packet = self.poll(100.04)
        self.assertEqual(packet['fields']['coolant_inlet_c']['value'], -12)
        self.assertAlmostEqual(packet['fields']['coolant_inlet_c']['age_s'], .03)
        self.assertEqual(packet['can_estimates']['can_pack_power_kw']['value'], 4.7847)
        self.assertEqual(packet['can_estimates']['can_soc_235_percent']['value'], 68.)
        self.assertEqual(remote_panel((150., {'sent': 100.04, 'battery_hud': packet}), 150.).status,
                         'receiving')
        self.queue.extend((event(100.05, current_frame(0, coolant=28, bus=1)),
                           event(100.06, current_frame(0, coolant=29, bus=128)),
                           event(100.07, current_frame(0, coolant=30), valid=False),
                           event(100.08, second_soc_frame(139))))
        self.assertEqual(self.poll(100.09)['fields']['coolant_inlet_c']['value'], -12)
        for index, bad in enumerate((current_frame(121, coolant=28, dlc=31),
                                     current_frame(121, coolant=-51),
                                     current_frame(121, coolant=-1))):
            with self.subTest(bad=bad):
                stamp = 100.1 + index * .02
                self.queue.append(event(stamp, voltage_frame(389), current_frame(123, coolant=0)))
                self.assertEqual(self.poll(stamp + .001)['fields']['coolant_inlet_c']['value'], 0)
                self.queue.append(event(stamp + .005, bad))
                report = self.poll(stamp + .006)
                self.assertNotIn('coolant_inlet_c', report['fields'])
                self.assertNotIn('unverified_fields', report)
                self.assertEqual('can_pack_power_kw' in report.get('can_estimates', {}), len(bad.dat) == 32)
        self.queue.append(event(100.15, current_frame(12000, coolant=5)))
        report = self.poll(100.16)
        self.assertEqual(report['fields']['coolant_inlet_c']['value'], 5)
        self.assertNotIn('can_pack_power_kw', report['can_estimates'])
        self.assertIsNone(self.poll(100.17, active=False))
        self.queue.append(event(100.16, current_frame(0, coolant=51)))
        self.assertNotIn('coolant_inlet_c', self.poll(100.18)['fields'])
        self.queue.append(event(100.19, current_frame(0, coolant=32)))
        self.assertEqual(self.poll(100.2)['fields']['coolant_inlet_c']['value'], 32)
        self.assertNotIn('coolant_inlet_c', self.poll(100.21, vehicle='KIA_EV6')['fields'])

    def test_builder_requires_valid_real_carparams_for_can(self):
        builder = SnapshotBuilder.__new__(SnapshotBuilder)
        builder.battery, builder.battery_retry_at = self.source, 0.
        builder.params = NS(get=lambda _: b'8')
        cp = NS(carFingerprint='KIA_PV5', notCar=False)
        class Source(dict):
            valid = {'carParams': False}
        builder.sm = Source(carParams=cp)
        with patch.object(builder.battery, 'update', side_effect=AssertionError('unexpected BLE fallback')):
            self.assertEqual(builder.battery_snapshot(100.), {'version': 1, 'sampled_at': 100.,
                                                             'status': 'waiting', 'fields': {}})
        self.assertEqual(builder.battery_retry_at, 0.)
        cp.notCar = True
        builder.sm.valid['carParams'] = True
        builder.battery_snapshot(100.)
        self.assertFalse(self.opens)
        cp.notCar = False
        builder.battery_snapshot(100.)
        self.assertEqual(len(self.opens), 1)
        prev = self.source.sweeps
        builder.sm.valid['carParams'] = False
        self.assertEqual(builder.battery_snapshot(100.01)['status'], 'waiting')
        self.assertIsNone(self.source.sweeps)
        builder.sm.valid['carParams'] = True
        self.assertFalse(builder.battery_snapshot(100.02)['fields'])
        self.assertIsNot(self.source.sweeps, prev)
        self.assertEqual(len(self.opens), 1)
        builder.params.get = lambda _: b'0'
        self.assertIsNone(builder.battery_snapshot(100.03))
        self.assertTrue(self.source.sweeps.power_only)

    def test_regen_limit_is_independent_of_current_voltage_and_legacy_wire_fields(self):
        self.poll(100.)
        self.queue.append(event(100.10, voltage_frame(0, regen_raw=7285)))
        wire = self.poll(100.15)
        panel = remote_panel((150., {'sent': 100.15, 'battery_hud': wire}), 150.)
        self.assertEqual(panel.value(PV5_CAN_REGEN_LIMIT_FIELD), 72.85)
        self.assertNotIn('can_pack_power_kw', wire.get('can_estimates', {}))
        self.assertNotIn(PV5_CAN_REGEN_LIMIT_FIELD, wire['fields'])
        self.assertNotIn(PV5_CAN_REGEN_LIMIT_FIELD, wire['can_estimates'])

        self.queue.extend((
            event(100.20, voltage_frame(389, bus=2, regen_raw=14300)),
            event(100.25, voltage_frame(389, regen_raw=14300), valid=False),
        ))
        self.assertEqual(self.poll(100.30)[PV5_CAN_REGEN_LIMIT_KEY][PV5_CAN_REGEN_LIMIT_FIELD]['value'], 72.85)
        self.assertNotIn(PV5_CAN_REGEN_LIMIT_KEY, self.poll(100.61))

        self.queue.append(event(100.70, voltage_frame(389, regen_raw=0)))
        good = self.poll(100.75)
        self.assertEqual(good[PV5_CAN_REGEN_LIMIT_KEY][PV5_CAN_REGEN_LIMIT_FIELD]['value'], 0.)
        for stamp, bad in ((100.80, voltage_frame(389, dlc=24)), (100.90, voltage_frame(389, regen_raw=0xffff))):
            self.queue.append(event(stamp - .01, voltage_frame(389, regen_raw=14300)))
            self.assertIn(PV5_CAN_REGEN_LIMIT_KEY, self.poll(stamp - .005))
            self.queue.append(event(stamp, bad))
            self.assertNotIn(PV5_CAN_REGEN_LIMIT_KEY, self.poll(stamp))

    def test_regen_limit_remains_available_in_power_only_and_parked_packets(self):
        builder = SnapshotBuilder.__new__(SnapshotBuilder)
        builder.battery, builder.battery_retry_at = self.source, 0.
        builder.params = NS(get=lambda _: b'0')
        class Source(dict):
            valid = {'carParams': True}
        builder.sm = Source(carParams=NS(carFingerprint='KIA_PV5', notCar=False))
        self.assertIsNone(builder.battery_snapshot(self.now))
        self.queue.append(event(100.10, voltage_frame(389, regen_raw=14300)))
        self.now = 100.15
        wire = builder.battery_snapshot(self.now)
        self.assertNotIn('can_estimates', wire)
        self.assertEqual(wire[PV5_CAN_REGEN_LIMIT_KEY][PV5_CAN_REGEN_LIMIT_FIELD]['value'], 143.)
        self.assertEqual(len(self.opens), 1)
        self.now = 100.20
        self.source.parked_can(self.now, clock=self.clock)
        self.queue.append(event(100.25, voltage_frame(389, regen_raw=7276)))
        self.now = 100.30
        park_wire = self.source.parked_can(self.now, clock=self.clock)
        self.assertEqual(park_wire[PV5_CAN_REGEN_LIMIT_KEY][PV5_CAN_REGEN_LIMIT_FIELD]['value'], 72.76)
        self.assertEqual(len(self.opens), 1)

    def test_regen_limit_expires_over_source_queue_and_receiver_time(self):
        self.poll(100.)
        self.queue.append(event(100.10, voltage_frame(389, regen_raw=14300), current_frame(0)))
        packet = self.poll(100.15)
        for parked in (False, True):
            with self.subTest(parked=parked):
                wire = encode_snapshot({'sent': 100.20, 'battery_hud': packet, 'park_telemetry_only': parked})
                delivered = json.loads(age_warning_packet(wire, 100.55))
                panel = remote_panel((150., delivered), 150.04)
                self.assertEqual(panel.value(PV5_CAN_REGEN_LIMIT_FIELD), 143.)
                self.assertIsNone(remote_panel((150., delivered), 150.06).value(PV5_CAN_REGEN_LIMIT_FIELD))
                expired = json.loads(age_warning_packet(wire, 100.61))
                self.assertIsNone(remote_panel((150., expired), 150.).value(PV5_CAN_REGEN_LIMIT_FIELD))
                del delivered['battery_hud'][PV5_CAN_REGEN_LIMIT_KEY]
                self.assertIsNone(remote_panel((150., delivered), 150.).value(PV5_CAN_REGEN_LIMIT_FIELD))

    def test_publisher_accounts_for_regen_queue_wait_without_other_warning_metadata(self):
        self.poll(100.)
        self.queue.append(event(100.10, voltage_frame(389, regen_raw=14300)))
        packet = self.poll(100.33)
        publisher = Publisher.__new__(Publisher)
        publisher.last_sent = 0.
        publisher.path = self.source.path.with_suffix('.packet')
        publisher.path.write_bytes(HEADER.pack(100.35) + encode_snapshot({'sent': 100.35, 'battery_hud': packet}))
        self.now = 100.61
        delivered = json.loads(publisher.packet())
        self.assertEqual(delivered['sent'], 100.35)
        self.assertNotIn(PV5_CAN_REGEN_LIMIT_KEY, delivered['battery_hud'])

    def test_non_battery_driving_mode_sends_only_fresh_pack_power(self):
        builder = SnapshotBuilder.__new__(SnapshotBuilder)
        builder.battery, builder.battery_retry_at = self.source, 0.
        builder.params = NS(get=lambda _: b'0')
        class Source(dict):
            valid = {'carParams': True}
        builder.sm = Source(carParams=NS(carFingerprint='KIA_PV5', notCar=False))
        self.assertIsNone(builder.battery_snapshot(self.now))
        self.queue.extend((
            event(100.01, voltage_frame(389), frame(page(1)), second_soc_frame(136)),
            event(100.02, current_frame(-123, soc=131, coolant=31)),
        ))
        self.now = 100.03
        wire = builder.battery_snapshot(self.now)
        self.assertFalse(wire['fields'])
        self.assertIsNone(self.source.sweeps.coolant_sample)
        self.assertEqual(set(wire['can_estimates']), {'can_pack_power_kw'})
        self.assertEqual(remote_panel((150., {'sent': self.now, 'battery_hud': wire}), 150.).value('can_pack_power_kw'),
                         -4.7847)
        self.assertFalse(self.source.sweeps.pages)
        self.assertEqual(self.source.next_profile, 0.)
        self.now = 100.52
        self.assertIsNone(builder.battery_snapshot(self.now))

        builder.params.get = lambda _: b'8'
        builder.battery_snapshot(self.now)
        self.assertFalse(self.source.sweeps.power_only)
        self.assertEqual(len(self.opens), 1)
        builder.params.get = lambda _: b'6'
        self.assertIsNone(builder.battery_snapshot(self.now))
        self.assertIsNone(self.source.sweeps)

    def test_passive_scalars_follow_each_current_at_full_precision(self):
        self.poll(100.)
        self.queue.extend((
            event(100.01, voltage_frame(389)),
            event(100.02, current_frame(123, soc=131), second_soc_frame(136)),
            event(100.03, voltage_frame(400, soc=136)),
        ))
        packet = self.poll(100.04)
        fields = packet['can_estimates']
        self.assertEqual(fields['can_pack_power_kw']['value'], 4.7847)
        self.assertAlmostEqual(fields['can_pack_power_kw']['age_s'], .03)
        self.assertEqual(fields['can_soc_2fa_percent']['value'], 65.5)
        self.assertEqual(fields['can_soc_235_percent']['value'], 68.)
        self.assertNotIn('unverified_fields', packet)
        self.assertFalse(packet['fields'])
        self.queue.append(event(100.22, voltage_frame(387, soc=136), current_frame(-121, soc=130)))
        packet = self.poll(100.24)
        fields = packet['can_estimates']
        self.assertEqual(fields['can_pack_power_kw']['value'], -4.6827)
        self.assertAlmostEqual(fields['can_pack_power_kw']['age_s'], .02)
        self.assertAlmostEqual(fields['can_soc_235_percent']['age_s'], .02)
        remote_wire = json.loads(json.dumps({'sent': 100.25, 'battery_hud': packet}))
        panel = remote_panel((500., remote_wire), 500.02)
        self.assertEqual(panel.value('can_pack_power_kw'), -4.6827)
        self.assertEqual(panel.value('can_soc_2fa_percent'), 65.)
        self.assertEqual(panel.value('can_soc_235_percent'), 68.)
        self.assertEqual(panel.status, 'receiving')
        self.assertIsNone(remote_panel((500., remote_wire), 500.48).value('can_pack_power_kw'))
        self.assertFalse(self.poll(101.3).get('can_estimates', {}))
        self.assertEqual(len(self.opens), 1)

    def test_passive_power_pairs_fresh_sources_in_either_order(self):
        self.poll(100.)
        dc_link = bytearray(32)
        dc_link[16:18] = (420).to_bytes(2, 'little')
        self.queue.append(event(100.01, frame(bytes(dc_link), address=0x120), current_frame(10)))
        self.assertNotIn('can_pack_power_kw', self.poll(100.02).get('can_estimates', {}))
        self.queue.append(event(100.04, voltage_frame(389.1)))
        paired = self.poll(100.05)['can_estimates']['can_pack_power_kw']
        self.assertEqual(paired['value'], .3891)
        self.assertAlmostEqual(paired['age_s'], .04)
        self.queue.append(event(100.2, current_frame(-20), voltage_frame(385.4)))
        self.queue.append(event(100.19, voltage_frame(500)))
        paired = self.poll(100.22)['can_estimates']['can_pack_power_kw']
        self.assertEqual(paired['value'], -.7708)
        self.assertAlmostEqual(paired['age_s'], .02)
        self.queue.append(event(100.35, current_frame(30)))
        self.queue.append(event(100.46, voltage_frame(400)))
        self.assertNotIn('can_pack_power_kw', self.poll(100.47).get('can_estimates', {}))
        self.queue.append(event(100.49, current_frame(0)))
        paired = self.poll(100.50)['can_estimates']['can_pack_power_kw']
        self.assertEqual(paired['value'], 0.)
        self.assertAlmostEqual(paired['age_s'], .04)
        self.assertNotIn('can_pack_power_kw', self.poll(100.97).get('can_estimates', {}))

    def test_passive_scalar_rejects_invalid_data_independently_and_resets_admission(self):
        self.poll(100.)
        self.queue.extend((
            event(100.01, voltage_frame(400, bus=2), voltage_frame(400, bus=128)),
            event(100.02, voltage_frame(400, dlc=31), current_frame(12, soc=255), second_soc_frame(201)),
            event(100.03, voltage_frame(400), valid=False),
            event(100.04, second_soc_frame(200, volts=6553.5), current_frame(34, soc=0)),
        ))
        fields = self.poll(100.05).get('can_estimates', {})
        self.assertEqual(set(fields), {'can_soc_2fa_percent', 'can_soc_235_percent'})
        self.assertEqual(fields['can_soc_2fa_percent']['value'], 0.)
        self.assertEqual(fields['can_soc_235_percent']['value'], 100.)
        self.queue.append(event(100.06, voltage_frame(400), current_frame(123, soc=200)))
        self.assertIn('can_pack_power_kw', self.poll(100.07).get('can_estimates', {}))
        for invalid_current in (-32768, 32767):
            self.queue.append(event(self.now + .01, voltage_frame(399, soc=200),
                                    current_frame(invalid_current, soc=201)))
            fields = self.poll(self.now + .02).get('can_estimates', {})
            self.assertNotIn('can_pack_power_kw', fields)
            self.assertNotIn('can_soc_2fa_percent', fields)
            self.assertEqual(fields['can_soc_235_percent']['value'], 100.)
        self.queue.append(event(100.105, current_frame(-1, soc=170)))
        self.assertEqual(self.poll(100.12).get('can_estimates', {})['can_pack_power_kw']['value'], -.0399)
        self.queue.append(event(100.13, voltage_frame(0)))
        self.assertNotIn('can_pack_power_kw', self.poll(100.14).get('can_estimates', {}))
        self.queue.append(event(100.15, current_frame(123), second_soc_frame(255)))
        self.assertNotIn('can_soc_235_percent', self.poll(100.16).get('can_estimates', {}))
        self.assertIn('can_pack_power_kw', self.poll(100.16)['can_estimates'])
        self.queue.append(event(100.165, voltage_frame(400, dlc=31)))
        self.assertNotIn('can_pack_power_kw', self.poll(100.166).get('can_estimates', {}))
        self.assertFalse(self.poll(100.17, admitted=False).get('can_estimates', {}))
        self.queue.append(event(100.18, voltage_frame(400), current_frame(10), second_soc_frame(100)))
        self.assertFalse(self.poll(100.19).get('can_estimates', {}))
        self.queue.append(event(100.2, current_frame(10)))
        self.assertNotIn('can_pack_power_kw', self.poll(100.21).get('can_estimates', {}))
        self.assertEqual(len(self.opens), 1)

    def test_custom_passive_profile_cannot_publish_broadcast_fields(self):
        signal = {'bus': 1, 'response_id': 0x612, 'did': 0xABCD,
                  'offset': 0, 'size': 1, 'signed': False}
        for name in h.PASSIVE_CAN_SCALARS:
            self.assertIsNone(h.validate_profile({'version': 1, 'vehicle': 'KIA_PV5',
                                                  'validated': True, 'validation_reference': 'fixture',
                                                  'signals': [{**signal, 'name': name}]}, 'KIA_PV5'))

    def test_second_can_soc_fraction_survives_rollover_and_rejects_bad_values(self):
        self.poll(100.)
        increasing = [(10, fine, (50 + fine) / 10) for fine in range(5)]
        cycle = increasing + [(11, 0, 5.5)] + list(reversed(increasing))
        cases = cycle + [(0, 0, 0.), (199, 4, 99.9), (200, 0, 100.),
                         (200, 1, None), (0, 5, None), (132, 15, None), (255, 0, None)]
        for coarse, fine, expected in cases:
            self.queue.append(event(self.now + .01, second_soc_frame(coarse, fine=fine, flags=0xF)))
            item = self.poll(self.now + .02).get('can_estimates', {}).get('can_soc_235_percent')
            self.assertEqual(item['value'] if item else None, expected)
