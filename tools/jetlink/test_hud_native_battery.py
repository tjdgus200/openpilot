"""Native CAN battery fields and auxiliary-source isolation for PV5 screen 8."""
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import hud_battery as h
from test_hud_can_cells import current_frame, event, frame, sweep, temp_page
from openpilot.selfdrive.carrot.cluster.cluster_battery import panel_from_wire, remote_panel


class TestNativeBatteryFields(unittest.TestCase):
    def setUp(self):
        self.publisher = h.BatteryPublisher()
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
