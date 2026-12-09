"""Battery HUD wire compatibility and expiry."""
from pathlib import Path
import sys

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / 'tools/jetlink'), str(ROOT / 'openpilot/selfdrive/carrot/cluster')]
from openpilot.selfdrive.carrot.cluster.cluster_battery import (
    ARRAYS, METRICS, PASSIVE_CAN_SCALARS, field_max_age_s, packet_from_metrics, panel_from_wire, remote_panel,
)


CAN_THERMAL_ESTIMATES = frozenset({'compressor_rpm_est', 'pack_heater_kw_est'})


@pytest.mark.parametrize('name', sorted(METRICS))
def test_every_metric_expires_at_its_source_specific_deadline(name):
    value = ('idle' if name == 'thermal_mode' else 'off' if name == 'charge_mode' else
             [3.88] * 108 if name == 'cell_voltages_v' else [0] * 15 if name == 'module_temps_c' else
             420. if name == 'pack_voltage_v' else 1.)
    ttl = .5 if name in PASSIVE_CAN_SCALARS else 5. if name == 'pack_power_kw' else 60.
    assert field_max_age_s(name) == ttl
    packet = packet_from_metrics({name: (value, 100.)}, 100.)
    bucket = 'can_estimates' if name in PASSIVE_CAN_SCALARS else 'fields'
    if name in CAN_THERMAL_ESTIMATES:
        bucket = 'can_thermal_estimates'
    assert name in packet_from_metrics({name: (value, 100.)}, 100. + ttl)[bucket]
    assert name not in packet_from_metrics({name: (value, 100.)}, 100. + ttl + .01).get(bucket, {})
    assert panel_from_wire(packet, ttl).value(name) is not None
    assert panel_from_wire(packet, ttl + .01).value(name) is None


def test_v1_wire_preserves_legacy_fields_and_pending_names_with_can_extension():
    legacy = {'cell_voltages_v': ([3.88] * 108, 100.),
              'module_temps_c': ([20.] * 15, 100.),
              'soc_percent': (72., 100.), 'pack_power_kw': (-5., 100.)}
    can = {'can_pack_power_kw': (-.0399, 100.),
           'can_soc_2fa_percent': (71.5, 100.), 'can_soc_235_percent': (72.3, 100.)}
    old_packet = packet_from_metrics(legacy, 100., 'receiving', unverified=('soc_percent',))
    packet = packet_from_metrics(legacy | can, 100., 'receiving', unverified=('soc_percent', *can))
    assert {name: item for name, item in packet.items() if name != 'can_estimates'} == old_packet
    assert set(packet['can_estimates']) == set(can)
    complete = panel_from_wire(packet)
    assert complete.status == 'unverified'
    assert complete.value('soc_percent') == 72.
    assert complete.value('pack_power_kw') == -5.
    assert complete.value('can_pack_power_kw') == -.0399
    assert complete.value('can_soc_235_percent') == 72.3
    assert panel_from_wire(packet, .51) == panel_from_wire(old_packet, .51)


@pytest.mark.parametrize('invalid', [
    [],
    dict.fromkeys(('one', 'two', 'three', 'four')),
    {'can_pack_power_kw': {'value': 501., 'age_s': 0.}},
    {'can_soc_235_percent': {'value': 100.1, 'age_s': 0.}},
    {'can_soc_2fa_percent': {'value': 25., 'age_s': -1.}},
])
def test_invalid_v1_can_extension_preserves_legacy_battery(invalid):
    base = packet_from_metrics({'soc_percent': (72., 100.)}, 100., 'receiving')
    assert panel_from_wire(base | {'can_estimates': invalid}) == panel_from_wire(base)


def test_optional_thermal_extension_preserves_v1_wire_for_old_receivers():
    metrics = {'soc_percent': (72., 100.), 'can_pack_power_kw': (-4.5, 100.),
               'can_soc_2fa_percent': (71.5, 100.), 'can_soc_235_percent': (72.3, 100.)}
    original = packet_from_metrics(metrics, 100., 'receiving')
    thermal = dict.fromkeys(CAN_THERMAL_ESTIMATES, (0, 100.))
    extended = packet_from_metrics(metrics | thermal, 100., 'receiving', unverified=thermal)
    assert extended['can_estimates'] == original['can_estimates']
    assert {name: value for name, value in extended.items() if name != 'can_thermal_estimates'} == original
    assert set(extended['can_thermal_estimates']) == CAN_THERMAL_ESTIMATES
    assert all(panel_from_wire(extended).value(name) == 0 for name in CAN_THERMAL_ESTIMATES)


@pytest.mark.parametrize('invalid', [
    [],
    dict.fromkeys(('one', 'two', 'three')),
    {'compressor_rpm_est': {'value': -1, 'age_s': 0.}},
    {'compressor_rpm_est': {'value': 65535, 'age_s': 0.}},
    {'pack_heater_kw_est': {'value': 25.5, 'age_s': 0.}},
    {'pack_heater_kw_est': {'value': 2.5, 'age_s': -1.}},
])
def test_invalid_thermal_extension_preserves_v1_battery(invalid):
    base = packet_from_metrics({'soc_percent': (72., 100.), 'can_pack_power_kw': (-4.5, 100.)}, 100.)
    assert panel_from_wire(base | {'can_thermal_estimates': invalid}) == panel_from_wire(base)

def test_legacy_retained_values_expire_with_usb_transport():
    wire = packet_from_metrics({'soc_percent': (70., 100.)}, 106., 'retained')
    snapshot = (10., {'sent': 106., 'battery_hud': wire})
    assert remote_panel(snapshot, 10.2).value('soc_percent') == 70.
    assert not remote_panel(snapshot, 10.51).fields
