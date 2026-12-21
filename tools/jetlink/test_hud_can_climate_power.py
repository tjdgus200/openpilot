from binascii import crc_hqx
import json
from pathlib import Path
import sys
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))

import hud_battery as h
import hud_protocol
from openpilot.selfdrive.carrot.cluster.cluster_battery import (
    PV5_CABIN_PTC_KW_FIELD, PV5_CAN_CLIMATE_POWER_KEY, PV5_COMPRESSOR_KW_FIELD,
    packet_from_metrics, panel_from_wire, remote_panel,
)


def climate_frame(compressor=62, ptc=51):
    data = bytearray(32)
    data[2] = 29
    data[8:11] = (compressor | (ptc << 12)).to_bytes(3, 'little')
    data[11] = 0x47  # Independent field outside the guarded 12-bit envelope.
    data[:2] = (crc_hqx(data[2:] + b'\x90\x00', 0) ^ 0x9F5B).to_bytes(2, 'little')
    return bytes(data)


def receive(sweeps, data, stamp, *, bus=0, valid=True, now=None):
    event = NS(valid=valid, logMonoTime=round(stamp * 1e9), can=[NS(src=bus, address=0x090, dat=data)])
    sweeps.consume(event, stamp if now is None else now)


class TestClimatePower(unittest.TestCase):
    def setUp(self):
        self.sweeps = h.BatterySweeps(100.)

    def panel(self, now):
        return panel_from_wire(packet_from_metrics(self.sweeps.scalar_samples, now))

    def check_values(self, panel, compressor, ptc):
        self.assertEqual(panel.value(PV5_COMPRESSOR_KW_FIELD), compressor)
        self.assertEqual(panel.value(PV5_CABIN_PTC_KW_FIELD), ptc)

    def test_fresh_simultaneous_values_and_zero(self):
        receive(self.sweeps, climate_frame(), 100.1)
        self.check_values(self.panel(100.1), 1.24, 1.02)
        receive(self.sweeps, climate_frame(0, 0), 100.2)
        self.check_values(self.panel(100.2), 0., 0.)
        self.check_values(self.panel(100.701), None, None)

    def test_reject_invalid_fields_independently_without_stale_merge(self):
        cases = [
            (0xFF, 50, None, 1.),
            (0x100, 50, None, 1.),
            (50, 0x7F, 1., None),
            (50, 0x80, 1., None),
        ]
        for compressor, ptc, want_compressor, want_ptc in cases:
            with self.subTest(compressor=compressor, ptc=ptc):
                self.sweeps = h.BatterySweeps(100.)
                receive(self.sweeps, climate_frame(), 100.01)
                receive(self.sweeps, climate_frame(compressor, ptc), 100.1)
                self.check_values(self.panel(100.1), want_compressor, want_ptc)

    def test_bad_crc_and_truncated_frame_clear_only_new_estimates(self):
        for bad in (climate_frame()[:-1], climate_frame()[:-1] + b'\x01'):
            with self.subTest(data=bad):
                self.sweeps = h.BatterySweeps(100.)
                self.sweeps.scalar_samples.update(compressor_rpm_est=(42, 100.), pack_heater_kw_est=(4.2, 100.))
                receive(self.sweeps, climate_frame(), 100.01)
                receive(self.sweeps, bad, 100.1)
                panel = self.panel(100.1)
                self.check_values(panel, None, None)
                self.assertEqual(panel.value('compressor_rpm_est'), 42)
                self.assertEqual(panel.value('pack_heater_kw_est'), 4.2)

    def test_bus_event_age_and_scope(self):
        for kwargs in ({'bus': 2}, {'bus': 128}, {'valid': False}, {'now': 102.}, {'now': 100.}):
            receive(self.sweeps, climate_frame(), 100.1, **kwargs)
        receive(self.sweeps, climate_frame(), 99.9)
        self.check_values(self.panel(100.1), None, None)
        power_only = h.BatterySweeps(100., power_only=True)
        receive(power_only, climate_frame(), 100.1)
        self.assertFalse(power_only.scalar_samples)
        with patch.object(h.BatteryPublisher, '_drain_can', return_value=100.1) as drain:
            publisher = h.BatteryPublisher()
            self.assertNotIn(PV5_CAN_CLIMATE_POWER_KEY, publisher.update('OTHER', True, 100.1, receive_cells=True))
            self.assertIsNone(publisher.update('KIA_PV5', False, 100.1, receive_cells=True))
            drain.assert_not_called()

    def test_parked_can_uses_same_decoder_and_independent_wire_buckets(self):
        publisher = h.BatteryPublisher()
        def drain(now, clock):
            receive(publisher.sweeps, climate_frame(), now)
            publisher.sweeps.scalar_samples.update(compressor_rpm_est=(42, now), pack_heater_kw_est=(4.2, now))
            return now

        with patch.object(publisher, '_drain_can', side_effect=drain):
            packet = publisher.parked_can(100., clock=lambda: 100.)
        self.check_values(panel_from_wire(packet), 1.24, 1.02)
        self.assertEqual(set(packet['can_thermal_estimates']), {'compressor_rpm_est', 'pack_heater_kw_est'})
        self.assertEqual(set(packet[PV5_CAN_CLIMATE_POWER_KEY]), {PV5_COMPRESSOR_KW_FIELD, PV5_CABIN_PTC_KW_FIELD})
        legacy_packet = {key: val for key, val in packet.items() if key != PV5_CAN_CLIMATE_POWER_KEY}
        legacy_panel = panel_from_wire(legacy_packet)
        self.check_values(legacy_panel, None, None)
        self.assertEqual(legacy_panel.value('pack_heater_kw_est'), 4.2)

    def test_usb_queue_and_receipt_ages_in_normal_and_parked_packets(self):
        receive(self.sweeps, climate_frame(), 100.0)
        self.sweeps.scalar_samples['pack_heater_kw_est'] = (4.2, 100.)
        battery = packet_from_metrics(self.sweeps.scalar_samples, 100.125)
        for parked in (False, True):
            with self.subTest(parked=parked):
                wire = hud_protocol.encode_snapshot({'sent': 100.25, 'battery_hud': battery, 'park_telemetry_only': parked})
                record = json.loads(hud_protocol.age_warning_packet(wire, 100.375))
                self.check_values(remote_panel((200., record), 200.1), 1.24, 1.02)
                self.check_values(remote_panel((200., record), 200.126), None, None)
                expired = json.loads(hud_protocol.age_warning_packet(wire, 100.501))
                panel = remote_panel((200., expired), 200.)
                self.check_values(panel, None, None)
                self.assertEqual(panel.value('pack_heater_kw_est'), None if parked else 4.2)

    def test_optional_bucket_drops_before_existing_metadata_at_size_limit(self):
        battery = packet_from_metrics({
            'pack_heater_kw_est': (4.2, 100.), PV5_COMPRESSOR_KW_FIELD: (1.24, 100.),
        }, 100.)
        record = {'battery_hud': battery, 'pv5_side_object': (1, 50_000_000), 'cameras': {'road': 'sample'}}
        without_climate = {**record, 'battery_hud': {k: v for k, v in battery.items() if k != PV5_CAN_CLIMATE_POWER_KEY}}
        legacy_bytes = hud_protocol.encode_snapshot(without_climate)
        with patch.object(hud_protocol, 'HUD_SNAPSHOT_LIMIT', len(legacy_bytes)):
            self.assertEqual(hud_protocol.encode_snapshot(record), legacy_bytes)
        self.assertIn(PV5_CAN_CLIMATE_POWER_KEY, battery)
