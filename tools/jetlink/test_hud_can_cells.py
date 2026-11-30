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
from hud_protocol import SnapshotBuilder
from openpilot.selfdrive.carrot import obd_battery
from openpilot.selfdrive.carrot.cluster.cluster_battery import remote_panel


WIRE_ORDER = (1, 27, 53, 79, 105, 14, 40, 66, 92)


def page(start, *, offset=0, kind=1):
    payload = bytearray(b'\xff' * 32)
    payload[3:5] = bytes((kind, start))
    for index in range(min(13, 109 - start)):
        payload[5 + 2 * index:7 + 2 * index] = (3700 + start + index + offset).to_bytes(2, 'little')
    return bytes(payload)


def frame(data, *, bus=0, address=0x215):
    return NS(src=bus, address=address, dat=data)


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
        config = Path(temp) / 'ble.json'
        self.enterContext(patch.object(obd_battery, 'CONFIG', config))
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

    def test_ble_scalar_and_fallback_cells_are_preserved(self):
        obd_battery.CONFIG.touch()
        ble_cells = [3.81] * 108
        def ble_packet(_record, _identity, now):
            return h.packet_from_metrics({'soc_percent': (64., 100.),
                                          'cell_voltages_v': (ble_cells, 100.)},
                                         now, unverified=('cell_voltages_v', 'soc_percent'))
        with patch.object(self.source, 'ble_packet', side_effect=ble_packet):
            self.poll(100.)
            events = sweep(100.05)
            self.queue.extend(events[:-1])
            self.poll(100.86)
            self.queue.append(events[-1])
            report = self.poll(101.)
            self.assertEqual(report['fields']['cell_voltages_v']['value'][0], 3.701)
            self.assertEqual(report['fields']['soc_percent']['value'], 64.)
            self.assertEqual(report['unverified_fields'], ['soc_percent'])
            report = self.poll(102.6)
            self.assertEqual(report['fields']['cell_voltages_v']['value'], ble_cells)
            self.assertEqual(report['unverified_fields'], ['cell_voltages_v', 'soc_percent'])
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

    def test_temperature_fallback_does_not_extend_or_mix_sources_across_reentry(self):
        obd_battery.CONFIG.touch()
        ble_temperature = (12.5,) * 15
        def ble_packet(_record, _identity, now):
            return h.packet_from_metrics({'module_temps_c': (ble_temperature, 100.)},
                                         now, unverified=('module_temps_c',))
        with patch.object(self.source, 'ble_packet', side_effect=ble_packet):
            self.poll(100.)
            self.queue.append(event(100.05, frame(temp_page(1, (1600,) * 13))))
            self.assertEqual(self.poll(100.1)['fields']['module_temps_c']['value'], ble_temperature)
            self.queue.append(event(100.65, frame(temp_page(14, (1800, 1900)))))
            self.assertIsNone(self.poll(100.2, active=False))
            report = self.poll(100.7)
            self.assertEqual(report['fields']['module_temps_c']['value'], ble_temperature)
            self.assertEqual(report['unverified_fields'], ['module_temps_c'])
            self.queue.append(event(101., frame(temp_page(1, (2600,) * 13))))
            self.poll(101.1)
            self.queue.append(event(101.6, frame(temp_page(14, (2800, 2900)))))
            report = self.poll(101.65)
            self.assertEqual(report['fields']['module_temps_c']['value'], (26.,) * 13 + (28., 29.))
            self.assertNotIn('unverified_fields', report)
            report = self.poll(103.55)
            self.assertEqual(report['fields']['module_temps_c']['value'], ble_temperature)
            self.assertEqual(report['unverified_fields'], ['module_temps_c'])
        self.assertEqual(len(self.opens), 1)

    def test_shared_passive_scalar_socket_rejects_pre_activation_replies(self):
        signal = {'name': 'max_temp_c', 'bus': 1, 'response_id': 0x612, 'did': 0xABCD,
                  'offset': 0, 'size': 1, 'signed': False}
        self.source.path.write_text(json.dumps({'version': 1, 'vehicle': 'KIA_PV5',
                                                'validated': True, 'validation_reference': 'fixture',
                                                'signals': [signal]}), encoding='utf-8')
        self.poll(100.)
        def reply(stamp):
            return event(stamp, frame(b'\x04\x62\xab\xcd\x20', bus=1, address=0x612))
        self.queue.append(reply(100.05))
        self.poll(100.55)
        self.assertEqual(self.poll(101.06)['fields']['max_temp_c']['value'], 32)
        self.poll(101.1, active=False)
        self.queue.append(reply(101.15))
        self.assertNotIn('max_temp_c', self.poll(101.2)['fields'])
        self.queue.append(reply(101.3))
        self.poll(101.4)
        self.assertEqual(self.poll(102.25)['fields']['max_temp_c']['value'], 32)
        self.assertEqual(len(self.opens), 1)

    def test_builder_requires_valid_real_carparams_for_can(self):
        builder = SnapshotBuilder.__new__(SnapshotBuilder)
        builder.battery, builder.battery_retry_at = self.source, 0.
        builder.params = NS(get=lambda _: b'8')
        cp = NS(carFingerprint='KIA_PV5', notCar=False)
        class Source(dict):
            valid = {'carParams': False}
        builder.sm = Source(carParams=cp)
        builder.battery_snapshot(100.)
        cp.notCar = True
        builder.sm.valid['carParams'] = True
        builder.battery_snapshot(100.)
        self.assertFalse(self.opens)
        cp.notCar = False
        builder.battery_snapshot(100.)
        self.assertEqual(len(self.opens), 1)
        builder.params.get = lambda _: b'0'
        self.assertIsNone(builder.battery_snapshot(100.01))
        self.assertIsNone(self.source.sweeps)
