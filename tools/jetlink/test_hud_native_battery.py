"""Native CAN battery fields and auxiliary-source isolation for PV5 screen 8."""
from binascii import crc_hqx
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
from test_hud_can_cells import current_frame, event, frame, sweep, temp_page, voltage_frame
from openpilot.selfdrive.carrot.cluster.cluster_battery import (
    DRIVE_TEMP_FIELD, panel_labels, panel_from_wire, remote_panel,
)


def compressor_frame(rpm, *, bus=0, dlc=32):
    data = bytearray(32)
    data[13:15] = rpm.to_bytes(2, 'little')
    return frame(bytes(data[:dlc]), address=0x145, bus=bus)


def pack_heater_frame(deci_kw, *, bus=0, dlc=32):
    data = bytearray(32)
    data[18] = deci_kw
    return frame(bytes(data[:dlc]), address=0x25A, bus=bus)


def drive_temp_frame(raw, *, bus=0, dlc=32, valid_crc=True):
    data = bytearray(32)
    data[3:5] = b'\x01\x02'
    data[12:15] = bytes((88, raw, 89))
    checksum = crc_hqx(data[2:] + b'\x20\x01', 0) ^ 0x9F5B
    data[:2] = (checksum if valid_crc else checksum ^ 1).to_bytes(2, 'little')
    return frame(bytes(data[:dlc]), address=0x120, bus=bus)


class TestNativeBatteryFields(unittest.TestCase):
    def setUp(self):
        temp = self.enterContext(TemporaryDirectory())
        self.publisher = h.BatteryPublisher(Path(temp) / "absent-profile.json")
        self.publisher.sweeps = h.BatterySweeps(100.)
        metrics = {
            'cell_voltages_v': (3.812,) * 108,
            'cell_delta_mv': 12.,
            'module_temps_c': (39.,) * 15,
            'max_temp_c': 45.,
            'min_temp_c': 38.,
            'temp_change_5min_c': 3.,
            'soc_percent': 64.,
            'pack_power_kw': 7.,
            'pack_voltage_v': 385.,
            'pack_current_a': 17.,
            'coolant_inlet_c': 29.,
        }
        self.auxiliary = h.packet_from_metrics({name: (value, 100.) for name, value in metrics.items()},
                                               100., 'receiving', unverified=metrics)

    def merge(self, now):
        return self.publisher._with_can_battery(self.auxiliary, now)

    def feed(self, *events):
        for sample in events:
            self.publisher.sweeps.consume(sample, sample.logMonoTime / 1e9)

    def test_auxiliary_sources_cannot_fill_native_fields_when_can_is_absent(self):
        fields = {'pack_current_a', 'pack_voltage_v'}
        result = self.merge(100.2)
        self.assertEqual(set(result['fields']), fields)
        self.assertEqual(result['unverified_fields'], sorted(fields))
        self.assertEqual(set(self.auxiliary['fields']), fields | h.NATIVE_CAN_FIELDS)
        self.publisher.sweeps = None
        self.assertIs(self.merge(100.2), self.auxiliary)

    def test_extrema_and_spread_follow_complete_fresh_sweeps(self):
        self.feed(event(100.05, frame(temp_page(1, (2700,) * 13))))
        self.assertNotIn('max_temp_c', self.merge(100.2)['fields'])
        self.feed(event(100.65, frame(temp_page(14, (2534, 2856)))))
        self.feed(*sweep(100.7))
        result = self.merge(101.65)
        for name, value in (('min_temp_c', 25.34), ('max_temp_c', 28.56), ('cell_delta_mv', 107)):
            with self.subTest(name=name):
                item = result['fields'][name]
                self.assertEqual(item['value'], value)
                self.assertEqual(item['source'], 'can')
                self.assertNotIn(name, result['unverified_fields'])
        self.assertEqual(result['fields']['cell_delta_mv']['age_s'], result['fields']['cell_voltages_v']['age_s'])
        self.assertEqual(result['fields']['max_temp_c']['age_s'], result['fields']['module_temps_c']['age_s'])
        self.assertNotIn('max_temp_c', self.merge(102.56)['fields'])
        self.assertNotIn('module_temps_c', self.merge(102.56)['fields'])
        self.assertNotIn('cell_delta_mv', self.merge(103.21)['fields'])
        self.assertNotIn('cell_voltages_v', self.merge(103.21)['fields'])

    def test_interrupted_temperature_sweep_cannot_drive_extrema(self):
        self.feed(event(100.1, frame(temp_page(1, (2900,) * 13))),
                  event(100.7, frame(temp_page(14, (2800, 3000)))))
        self.assertEqual(panel_from_wire(self.merge(100.8)).value('max_temp_c'), 30.)
        self.feed(event(101., frame(temp_page(1, (2900,) * 13))),
                  event(101.6, frame(temp_page(14, (2900, 0xFFFF)))))
        broken = self.merge(101.7)
        self.assertNotIn('max_temp_c', broken['fields'])
        self.assertNotIn('min_temp_c', broken['fields'])
        self.assertNotIn('source', broken['fields']['module_temps_c'])
        self.assertIsNone(panel_from_wire(broken).can_module_temps_c)
        self.feed(event(102., frame(temp_page(1, (3100,) * 13))),
                  event(102.6, frame(temp_page(14, (3000, 3200)))))
        self.assertEqual(panel_from_wire(self.merge(102.7)).value('max_temp_c'), 32.)

    def test_send_age_accounts_for_snapshot_build_and_receiver_cache(self):
        self.feed(event(100., frame(temp_page(1, (2500,) * 13))),
                  event(100.6, frame(temp_page(14, (2450, 2700)))),
                  *sweep(100.7))
        battery = self.merge(101.9)
        fresh = self.publisher.prepare_for_send(battery, 101.96)
        self.assertIs(fresh, battery)
        delayed = self.publisher.prepare_for_send(battery, 102.10)
        self.assertEqual(delayed['sampled_at'], battery['sampled_at'])
        self.assertEqual(delayed['fields']['cell_delta_mv'], battery['fields']['cell_delta_mv'])
        self.assertEqual(delayed['unverified_fields'], battery['unverified_fields'])
        self.assertNotIn('max_temp_c', delayed['fields'])
        self.assertNotIn('min_temp_c', delayed['fields'])
        self.assertNotIn('module_temps_c', delayed['fields'])
        # The unmodified v1 renderer would retain max_temp_c at 2.59s.
        self.assertEqual(remote_panel((500., {'sent': 102.10, 'battery_hud': battery}), 500.49)
                         .value('max_temp_c'), 27.)
        self.assertIsNone(remote_panel((500., {'sent': 102.10, 'battery_hud': delayed}), 500.49)
                          .value('max_temp_c'))
        expired_cells = self.publisher.prepare_for_send(battery, 102.8)
        self.assertNotIn('cell_delta_mv', expired_cells['fields'])
        self.assertNotIn('cell_voltages_v', expired_cells['fields'])

    def test_coolant_can_age_is_preserved_through_send_and_legacy_receipt_cache(self):
        self.feed(event(100., current_frame(0, coolant=22)))
        battery = self.merge(100.6)
        fresh = self.publisher.prepare_for_send(battery, 100.69)
        self.assertIs(fresh, battery)
        record = {'sent': 100.69, 'battery_hud': fresh}
        self.assertEqual(remote_panel((500., record), 500.49).value('coolant_inlet_c'), 22)
        expired_at_send = self.publisher.prepare_for_send(battery, 100.71)
        self.assertNotIn('coolant_inlet_c', expired_at_send['fields'])
        self.assertEqual(set(expired_at_send['unverified_fields']), {'pack_current_a', 'pack_voltage_v'})
        self.assertNotIn('coolant_inlet_c', self.merge(101.21)['fields'])

    def test_coolant_temperature_b_is_independent_and_safe_for_legacy_wire(self):
        def coolant_b(raw, bus=0, dlc=32):
            payload = bytearray(dlc)
            payload[14], payload[18] = raw, 43
            return NS(address=0x25A, src=bus, dat=bytes(payload))

        self.feed(event(100., coolant_b(21, bus=2), coolant_b(21, dlc=24),
                        current_frame(0, coolant=22)))
        legacy = self.merge(100.125)
        self.assertNotIn('can_coolant_estimates', legacy)
        self.feed(event(100.125, coolant_b(0)))
        paired = self.merge(100.25)
        self.assertEqual(paired['fields'], legacy['fields'] | {
            'coolant_inlet_c': {'value': 22, 'age_s': .25, 'source': 'can'},
        } | {name: paired['fields'][name] for name in ('pack_voltage_v', 'pack_current_a')})
        self.assertEqual(paired['unverified_fields'], legacy['unverified_fields'])
        self.assertEqual(paired['can_coolant_estimates'], {'coolant_temp_b_c': {'value': 0, 'age_s': .125}})
        record = {'sent': 100.3125, 'battery_hud': paired}
        panel = remote_panel((500., record), 500.3125)
        self.assertEqual((panel.value('coolant_inlet_c'), panel.value('coolant_temp_b_c')), (22, 0))
        self.assertEqual(panel.status, 'unverified')
        self.assertIsNone(remote_panel((500., record), 500.375).value('coolant_temp_b_c'))
        self.feed(event(100.375, coolant_b(255)))
        rejected = self.merge(100.5)
        self.assertNotIn('can_coolant_estimates', rejected)
        self.assertEqual(rejected['fields']['coolant_inlet_c']['value'], 22)
        self.assertEqual(rejected['can_thermal_estimates']['pack_heater_kw_est']['value'], 4.3)

    def test_parked_can_preserves_passive_sweep_and_drops_auxiliary_report(self):
        publisher = self.publisher
        publisher.vehicle = 'KIA_PV5'
        publisher.decoder = object()
        publisher.report = self.auxiliary
        events = [event(100.1, frame(temp_page(1, (2700,) * 13))),
                  event(100.6, frame(temp_page(14, (2550, 2950))))]
        publisher.messaging = type('Messaging', (), {'recv_one_or_none': lambda *args: next(samples, None)})()
        samples = iter(events)
        publisher.socket = object()
        sweep = publisher.sweeps
        packet = publisher.parked_can(100.7, clock=lambda: 100.7)
        self.assertIs(publisher.sweeps, sweep)
        self.assertIsNone(publisher.decoder)
        self.assertEqual(panel_from_wire(packet).value('max_temp_c'), 29.5)
        self.assertNotIn('pack_voltage_v', packet['fields'])
        self.assertNotIn('max_temp_c', publisher.parked_can(102.61, clock=lambda: 102.61)['fields'])

    def test_send_age_preserves_unrelated_packets_but_expires_untagged_can_detail(self):
        self.feed(event(100., frame(temp_page(1, (2500,) * 13))),
                  event(100.6, frame(temp_page(14, (2450, 2700)))),
                  event(101.3, frame(temp_page(14, (2450, 2700)))))
        battery = self.merge(101.9)
        self.assertNotIn('source', battery['fields']['module_temps_c'])
        self.assertNotIn('module_temps_c', self.publisher.prepare_for_send(battery, 102.10)['fields'])
        for sweeps in (None, h.BatterySweeps(100., power_only=True)):
            with self.subTest(sweeps=sweeps):
                self.publisher.sweeps = sweeps
                self.assertIs(self.publisher.prepare_for_send(self.auxiliary, 102.1), self.auxiliary)


    def test_native_thermal_estimates_keep_zero_and_expire_independently_on_wire(self):
        self.feed(event(100., compressor_frame(4007)), event(100.25, pack_heater_frame(43)))
        packet = self.merge(100.375)
        self.assertEqual(packet['can_thermal_estimates'], {
            'compressor_rpm_est': {'value': 4007, 'age_s': .375},
            'pack_heater_kw_est': {'value': 4.3, 'age_s': .125},
        })
        outgoing = json.loads(json.dumps({'sent': 100.4375, 'battery_hud': packet}))
        at_deadline = remote_panel((500., outgoing), 500.0625)
        self.assertEqual(at_deadline.value('compressor_rpm_est'), 4007)
        expired = remote_panel((500., outgoing), 500.125)
        self.assertIsNone(expired.value('compressor_rpm_est'))
        self.assertEqual(expired.value('pack_heater_kw_est'), 4.3)
        self.assertNotIn('can_thermal_estimates', self.merge(100.875))
        self.feed(event(100.625, compressor_frame(0), pack_heater_frame(0)))
        zero = panel_from_wire(self.merge(100.75))
        self.assertEqual(zero.value('compressor_rpm_est'), 0)
        self.assertEqual(zero.value('pack_heater_kw_est'), 0)

    def test_thermal_frames_require_can0_and_native_dlc_and_clear_unavailable_samples(self):
        for source in (2, 0x80, 0x82, 0xc0):
            self.feed(event(100.0625, compressor_frame(4007, bus=source), pack_heater_frame(43, bus=source)))
        self.feed(event(100.125, compressor_frame(4007, dlc=24), pack_heater_frame(43, dlc=24)),
                  event(100.25, compressor_frame(4007), pack_heater_frame(43), valid=False))
        self.assertNotIn('can_thermal_estimates', self.merge(100.25))
        self.feed(event(100.25, compressor_frame(4007), pack_heater_frame(43)),
                  event(100.375, compressor_frame(0xFFFF)))
        self.assertEqual(set(self.merge(100.375)['can_thermal_estimates']), {'pack_heater_kw_est'})
        self.feed(event(100.5, pack_heater_frame(0xFF)))
        self.assertNotIn('can_thermal_estimates', self.merge(100.5))

    def test_parked_page_observes_same_frames_but_power_only_ignores_thermal(self):
        publisher = self.publisher
        publisher.vehicle = 'KIA_PV5'
        frames = (compressor_frame(4007), pack_heater_frame(43), voltage_frame(389), current_frame(-123))
        samples = iter((event(100.125, *frames),))
        publisher.messaging = type('Messaging', (), {'recv_one_or_none': lambda *args: next(samples, None)})()
        publisher.socket = object()
        parked = publisher.parked_can(100.25, clock=lambda: 100.25)
        parked_panel = panel_from_wire(parked)
        self.assertEqual(parked_panel.value('compressor_rpm_est'), 4007)
        self.assertEqual(parked_panel.value('pack_heater_kw_est'), 4.3)
        self.assertNotIn('can_thermal_estimates', publisher.parked_can(100.75, clock=lambda: 100.75))

        publisher.sweeps = h.BatterySweeps(101., power_only=True)
        samples = iter((event(101.125, *frames),))
        power = publisher.live_power(101.25, clock=lambda: 101.25)
        self.assertEqual(set(power['can_estimates']), {'can_pack_power_kw'})
        self.assertNotIn('can_thermal_estimates', power)


    def test_standard_screen_8_snapshot_carries_thermal_estimates(self):
        publisher = self.publisher
        publisher.vehicle = 'KIA_PV5'
        samples = iter((event(100.125, compressor_frame(4007), pack_heater_frame(43)),))
        publisher.messaging = type('Messaging', (), {'recv_one_or_none': lambda *args: next(samples, None)})()
        publisher.socket = object()
        builder = SnapshotBuilder.__new__(SnapshotBuilder)
        builder.battery, builder.battery_retry_at = publisher, 0.
        builder.params = NS(get=lambda _: b'8')

        class Source(dict):
            valid = {'carParams': True}

        builder.sm = Source(carParams=NS(carFingerprint='KIA_PV5', notCar=False))
        with patch.object(h.time, 'monotonic', return_value=100.25):
            wire = builder.battery_snapshot(100.25)
        panel = remote_panel((500., {'sent': 100.25, 'battery_hud': wire}), 500.)
        self.assertEqual(panel.value('compressor_rpm_est'), 4007)
        self.assertEqual(panel.value('pack_heater_kw_est'), 4.3)


    def test_drive_temp_label_and_legacy_isolation(self):
        data = bytearray(32)
        data[3:5] = (255).to_bytes(2, 'little')
        data[:2] = (crc_hqx(data[2:] + b'\x5d\x01', 0) ^ 0x9F5B).to_bytes(2, 'little')
        self.feed(event(100., frame(bytes(data), address=0x15D)))
        packet = self.merge(100.)
        self.assertNotIn('can_drive_temp_estimates', packet)
        self.assertNotIn('can_drive_cooling_estimates', packet)
        packet['can_drive_cooling_estimates'] = {'drive_cooling_temp_c_est': {'value': 25.5, 'age_s': 0.}}
        panel = panel_from_wire(packet)
        self.assertIsNone(panel.value(DRIVE_TEMP_FIELD))
        for lang, label in [('ko', '구동계 온도'), ('en', 'Drivetrain temp'), ('zh', '驱动系统温度')]:
            self.assertEqual(panel_labels(panel, lang)['drive_cooling'], label)

    def test_drive_temp_byte_range(self):
        for raw in range(256):
            with self.subTest(raw=raw):
                self.feed(event(100., drive_temp_frame(raw)))
                packet = self.merge(100.)
                self.assertNotIn('can_drive_cooling_estimates', packet)
                self.assertEqual(panel_from_wire(packet).value(DRIVE_TEMP_FIELD), raw - 42 if 0 < raw < 255 else None)

    def test_drive_temp_uses_b13_and_expires_end_to_end(self):
        heater = pack_heater_frame(23)
        heater_data = bytearray(heater.dat)
        heater_data[14] = 19
        heater.dat = bytes(heater_data)
        self.feed(event(100., drive_temp_frame(59), current_frame(0, coolant=22), heater))
        self.assertEqual(panel_from_wire(self.merge(100.)).value(DRIVE_TEMP_FIELD), 17.)
        self.feed(event(100.125, drive_temp_frame(100)))
        packet = self.merge(100.25)
        self.assertEqual(packet['can_drive_temp_estimates'], {
            DRIVE_TEMP_FIELD: {'value': 58., 'age_s': .125},
        })
        self.assertEqual(set(packet['can_coolant_estimates']), {'coolant_temp_b_c'})
        self.assertEqual(packet['fields']['coolant_inlet_c']['value'], 22)
        wire = json.loads(json.dumps({'sent': 100.3125, 'battery_hud': packet}))
        self.assertEqual(remote_panel((500., wire), 500.3125).value(DRIVE_TEMP_FIELD), 58.)
        self.assertIsNone(remote_panel((500., wire), 500.375).value(DRIVE_TEMP_FIELD))
        self.assertNotIn('can_drive_temp_estimates', self.merge(100.75))

    def test_drive_temp_estimate_rejects_wrong_source_and_malformed_values(self):
        for source in (2, 0x80, 0x82, 0xc0):
            self.feed(event(100., drive_temp_frame(69, bus=source)))
        self.feed(event(100.0625, drive_temp_frame(69), valid=False))
        self.assertNotIn('can_drive_temp_estimates', self.merge(100.0625))
        invalid_frames = (
            drive_temp_frame(69, dlc=24), drive_temp_frame(69, valid_crc=False),
            drive_temp_frame(0), drive_temp_frame(255),
        )
        for bad in invalid_frames:
            with self.subTest(frame=bad.dat.hex()):
                self.feed(event(100.125, drive_temp_frame(69)))
                self.assertEqual(panel_from_wire(self.merge(100.125)).value(DRIVE_TEMP_FIELD), 27.)
                self.feed(event(100.125, bad))
                self.assertNotIn('can_drive_temp_estimates', self.merge(100.125))

    def test_drive_temp_estimate_requires_pv5_live_battery_screen(self):
        publisher = self.publisher
        publisher.vehicle = 'KIA_PV5'
        builder = SnapshotBuilder.__new__(SnapshotBuilder)
        builder.battery, builder.battery_retry_at = publisher, 0.
        settings = {'screen': b'8'}
        builder.params = NS(get=lambda _: settings['screen'])

        class Source(dict):
            valid = {'carParams': True}

        builder.sm = Source(carParams=NS(carFingerprint='KIA_PV5', notCar=False))
        publisher.messaging = NS(recv_one_or_none=lambda *_: next(samples, None))
        publisher.socket = object()
        publisher._can_connection = publisher.messaging, publisher.socket
        samples = iter([event(100.125, drive_temp_frame(77))])
        with patch.object(h.time, 'monotonic', return_value=100.25):
            live = builder.battery_snapshot(100.25)
            self.assertEqual(panel_from_wire(live).value(DRIVE_TEMP_FIELD), 35.)
            parked = publisher.parked_can(100.25, clock=lambda: 100.25)
            self.assertNotIn('can_drive_temp_estimates', parked)
            settings['screen'] = b'9'
            samples = iter([event(100.25, drive_temp_frame(77), voltage_frame(385), current_frame(125))])
            power_only = builder.battery_snapshot(100.25)
            self.assertIsNotNone(panel_from_wire(power_only).value('can_pack_power_kw'))
            self.assertNotIn('can_drive_temp_estimates', power_only)
            self.assertEqual(builder.battery_retry_at, 0.)
            settings['screen'] = b'8'
            for fingerprint, not_car in (('KIA_PV5', True), ('KIA_EV6', False)):
                builder.sm['carParams'] = NS(carFingerprint=fingerprint, notCar=not_car)
                self.assertNotIn('can_drive_temp_estimates', builder.battery_snapshot(100.25))

    def test_drive_temp_estimate_wire_isolated_from_auxiliary_and_bad_data(self):
        key = 'can_drive_temp_estimates'
        packet = h.packet_from_metrics({DRIVE_TEMP_FIELD: (29., 100.)}, 100.)
        self.assertEqual(packet['fields'], {})
        self.assertEqual(panel_from_wire(packet).status, 'unverified')
        for bucket in ([], {DRIVE_TEMP_FIELD: {'value': 29., 'age_s': -1.}},
                       {DRIVE_TEMP_FIELD: {'value': True, 'age_s': 0.}},
                       {DRIVE_TEMP_FIELD: {'value': -42., 'age_s': 0.}},
                       {DRIVE_TEMP_FIELD: {'value': 32.5, 'age_s': 0.}},
                       {DRIVE_TEMP_FIELD: {'value': 213., 'age_s': 0.}},
                       {**packet[key], 'unknown': {}}):
            with self.subTest(bucket=bucket):
                self.assertIsNone(panel_from_wire({**packet, key: bucket}).value(DRIVE_TEMP_FIELD))
        old_wire = {**packet, 'fields': packet[key], key: {}}
        self.assertIsNone(panel_from_wire(old_wire).value(DRIVE_TEMP_FIELD))
        self.assertNotIn(DRIVE_TEMP_FIELD, h.PRODUCED)
