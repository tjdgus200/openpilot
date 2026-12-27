"""PC-only fixtures use invented signals; they are not a PV5 PID specification."""
from dataclasses import replace
import json
from pathlib import Path
import sys
from types import SimpleNamespace as NS

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(Path(__file__).parent), str(ROOT / 'openpilot/selfdrive/carrot/cluster')]
import hud_battery as b
import hud_protocol
from cluster_battery import BatteryPanelData, DRIVE_TEMP_FIELD, finite_number, packet_from_metrics, panel_from_wire, remote_panel
from cluster_battery import battery_temperature_color
from cluster_config import CLUSTER_SCREEN_MODE_BATTERY, CLUSTER_SCREEN_MODE_PV5_AR, normalize_cluster_screen_mode
from cluster_live import standby_state
import cluster_renderer as renderer


def signal(name='max_temp_c', **kwargs):
    # All addresses, identifiers and offsets below are synthetic.
    return {'name': name, 'bus': 1, 'response_id': 0x612, 'did': 0xABCD,
            'offset': 0, 'size': 1, 'signed': True, **kwargs}


def profile(signals=None, **kwargs):
    return {'version': 1, 'validated': True, 'vehicle': 'KIA_PV5',
            'validation_reference': 'PC fixture only, not a vehicle profile',
            'signals': signals or [signal()], **kwargs}


def event(data, stamp=10.0, bus=1, address=0x612, valid=True):
    return NS(valid=valid, logMonoTime=int(stamp * 1e9), can=[NS(src=bus, address=address, dat=data)])


def single(payload):
    return bytes([len(payload)]) + payload


@pytest.mark.parametrize('change', [
    {'validated': False}, {'version': True}, {'vehicle': 'OTHER'}, {'validation_reference': ''},
    {'signals': [signal(name=['bad'])]}, {'signals': [signal(size=True)]},
    {'signals': [signal(offset=-1)]}, {'signals': [signal(bus=128)]},
    {'signals': [signal(scale=float('nan'))]}, {'signals': [signal(), signal()]},
    {'signals': [signal(endian='little')]}, {'signals': [signal(scale=0)]},
    {'signals': [signal(mask=255)]}, {'signals': [signal(signed=False, mask=256)]},
    {'validation_reference': '   '},
    {'signals': [signal(invalid_raw=[256])]}, {'signals': [signal(invalid_raw=[True])]},
])
def test_unverified_or_malformed_profiles_fail_closed(change):
    assert b.validate_profile(profile(**change), 'KIA_PV5') is None


def test_wrong_vehicle_and_no_profile_never_open_can(tmp_path):
    source = b.BatteryPublisher(tmp_path / 'missing')
    assert source.update('KIA_PV5', True, 10)['status'] == 'profile_required'
    assert source.socket is None and source.messaging is None
    path = tmp_path / 'profile'
    path.write_text(json.dumps(profile()))
    source = b.BatteryPublisher(path)
    assert source.update('OTHER', True, 10)['fields'] == {}
    assert source.socket is None
    assert source.update('KIA_PV5', False, 11) is None


def test_passive_socket_is_bounded_and_retired_on_page_or_vehicle_change(tmp_path, monkeypatch):
    queue = [event(single(b'\x62\xab\xcd\x20')) for _ in range(100)]
    opened, received = [], []
    def sub_sock(name, **kwargs):
        opened.append((name, kwargs))
        return object()
    def receive(sock):
        received.append(sock)
        return queue.pop(0) if queue else None
    # No publisher/send function exists on this stub. The production path
    # must operate through the receive-only API, not a mocked transmit API.
    api = NS(sub_sock=sub_sock, recv_one_or_none=receive)
    # This test exercises the bounded consumer, not native cereal bindings.
    monkeypatch.setitem(sys.modules, 'openpilot.cereal', NS(messaging=api))
    monkeypatch.setattr(b.time, 'monotonic', lambda: 10.0)
    path = tmp_path / 'profile'
    raw = json.dumps(profile())
    path.write_text(raw)
    source = b.BatteryPublisher(path)
    assert source.update('KIA_PV5', True, 10)['fields']['max_temp_c']['value'] == 32
    assert opened == [('can', {'conflate': False, 'timeout': 0})]
    assert len(received) == 16
    assert path.read_text() == raw
    assert source.update('OTHER', True, 10.1)['fields'] == {}
    assert source.socket is None and source.decoder is None
    assert source.update('OTHER', False, 10.2) is None
    assert source.report is None


def test_slow_reports_cache_values_for_one_second_without_renewing_receive_age(monkeypatch):
    source = b.BatteryPublisher()
    source.vehicle, source.next_profile = 'KIA_PV5', 100
    source.decoder = b.PassiveDecoder([signal()])
    source.messaging = NS(recv_one_or_none=lambda sock: None)
    monkeypatch.setattr(b.time, 'monotonic', lambda: 10.0)
    source.decoder.metrics['max_temp_c'] = 32, 10
    first = source.update('KIA_PV5', True, 10)
    source.decoder.metrics['max_temp_c'] = 33, 10.1
    assert source.update('KIA_PV5', True, 10.05) is first
    second = source.update('KIA_PV5', True, 10.5)
    assert second['fields']['max_temp_c'] == {'value': 32, 'age_s': pytest.approx(0.5)}
    third = source.update('KIA_PV5', True, 11)
    assert third['fields']['max_temp_c'] == {'value': 33, 'age_s': pytest.approx(0.9)}
    assert third['sampled_at'] == 11
    # A late worker emits once, rather than replaying missed report slots.
    assert source.update('KIA_PV5', True, 71)['fields'] == {}
    assert source.next_report == 72
    assert source.next_power_report == 71.5


def test_power_can_change_at_two_hz_without_refreshing_slow_values_or_stale_age(monkeypatch):
    source = b.BatteryPublisher()
    source.vehicle, source.next_profile = 'KIA_PV5', 100
    source.decoder = b.PassiveDecoder([signal()])
    source.messaging = NS(recv_one_or_none=lambda sock: None)
    monkeypatch.setattr(b.time, 'monotonic', lambda: 10.0)
    source.decoder.metrics = {'max_temp_c': (32, 10), 'pack_power_kw': (10, 10)}
    source.update('KIA_PV5', True, 10)
    source.decoder.metrics = {'max_temp_c': (33, 10.1), 'pack_power_kw': (-5, 10.1)}
    second = source.update('KIA_PV5', True, 10.5)
    assert second['fields']['pack_power_kw'] == {'value': -5, 'age_s': pytest.approx(.4)}
    assert second['fields']['max_temp_c'] == {'value': 32, 'age_s': pytest.approx(.5)}
    assert not hasattr(source.decoder, 'history')
    source.decoder.metrics.pop('pack_power_kw')
    assert 'pack_power_kw' not in source.update('KIA_PV5', True, 11.0)['fields']
    assert source.update('KIA_PV5', True, 15.2)['fields']['max_temp_c']['value'] == 33
    assert source.update('KIA_PV5', True, 70.2)['fields'] == {}
    source.close()
    assert not source.slow_metrics and source.next_power_report == 0


def test_can_admission_stops_after_budget_before_draining_queue(monkeypatch):
    source = b.BatteryPublisher()
    source.vehicle, source.next_profile = 'KIA_PV5', 100
    source.decoder = b.PassiveDecoder([signal()])
    queue = [event(single(b'\x62\xab\xcd\x20')) for _ in range(3)]
    source.messaging = NS(recv_one_or_none=lambda sock: queue.pop())
    clock = iter([10.0, 10.001, 10.003])
    monkeypatch.setattr(b.time, 'monotonic', lambda: next(clock))
    assert source.update('KIA_PV5', True, 10)['fields']['max_temp_c']['value'] == 32
    assert len(queue) == 2


def test_unrelated_can_payload_is_not_copied_and_frame_scan_stays_bounded():
    decoder = b.PassiveDecoder([signal()])
    # No dat attribute: unrelated payloads must never be accessed or copied.
    skipped = [NS(src=1, address=0x613), NS(src=129, address=0x612), NS(src=0, address=0x612)]
    sample = event(single(b'\x62\xab\xcd\x20'))
    sample.can = skipped + sample.can
    decoder.consume(sample, 10)
    assert decoder.metrics['max_temp_c'] == (32, 10)
    decoder.metrics.clear()
    sample.can = [skipped[0]] * 512 + [event(single(b'\x62\xab\xcd\x21')).can[0]]
    decoder.consume(sample, 10)
    assert not decoder.metrics




def test_confirmed_heater_reading_is_independent_of_coolant_status():
    metrics = {'pack_heater_kw_est': (4.3, 100.)}
    heater = panel_from_wire(packet_from_metrics(metrics, 100.))
    assert heater.status == 'receiving' and heater.value('pack_heater_kw_est') == 4.3
    metrics[DRIVE_TEMP_FIELD] = (25., 100.)
    mixed = panel_from_wire(packet_from_metrics(metrics, 100.))
    assert mixed.status == 'unverified' and mixed.value('pack_heater_kw_est') == 4.3
    assert renderer.panel_labels(mixed, 'ko')[mixed.status] == '일부 항목 실차 미검증'


@pytest.mark.parametrize('has_inlet,has_outlet', [(True, False), (False, True), (True, True)])
def test_can_coolant_readings_do_not_make_panel_unverified(has_inlet, has_outlet):
    metrics = {}
    if has_inlet:
        metrics['coolant_inlet_c'] = (22., 100.)
    if has_outlet:
        metrics['coolant_temp_b_c'] = (0., 100.)
    legacy_pending = ('coolant_inlet_c',)
    packet = packet_from_metrics(metrics, 100., unverified=legacy_pending)
    if has_inlet:
        packet['fields']['coolant_inlet_c']['source'] = 'can'
    panel = panel_from_wire(packet)
    assert panel.status == 'receiving' and renderer.panel_labels(panel, 'en')['receiving'] == 'CAN data received'
    assert panel.value('coolant_inlet_c') == (22. if has_inlet else None)
    assert panel.value('coolant_temp_b_c') == (0. if has_outlet else None)

    metrics['pack_voltage_v'] = (388., 100.)
    pending = packet_from_metrics(metrics, 100., unverified=(*legacy_pending, 'pack_voltage_v'))
    if has_inlet:
        pending['fields']['coolant_inlet_c']['source'] = 'can'
    assert panel_from_wire(pending).status == 'unverified'


def test_pending_non_can_coolant_inlet_stays_unverified():
    packet = packet_from_metrics({'coolant_inlet_c': (22., 100.)}, 100., unverified=('coolant_inlet_c',))
    assert panel_from_wire(packet).status == 'unverified'


def test_thermal_power_does_not_infer_cooling_or_heating():
    decoder = b.PassiveDecoder([signal('thermal_power_kw', signed=False, scale=0.1)])
    decoder.decode_payload(1, 0x612, b'\x62\xab\xcd\x18', 10)
    panel = panel_from_wire(decoder.packet(10))
    assert panel.value('thermal_power_kw') == pytest.approx(2.4)
    assert panel.value('thermal_mode') is None


def test_explicit_thermal_mode_bitfield_and_short_payload_clear_old_values():
    mapping = signal('thermal_mode', signed=False, mask=0x30, shift=4,
                     modes={'0': 'idle', '1': 'cooling', '2': 'heating', '3': 'mixed'})
    assert b.validate_profile(profile([mapping]), 'KIA_PV5')
    decoder = b.PassiveDecoder([mapping])
    decoder.decode_payload(1, 0x612, b'\x62\xab\xcd\x91', 10)
    assert decoder.metrics['thermal_mode'] == ('cooling', 10)
    decoder.decode_payload(1, 0x612, b'\x62\xab\xcd', 11)
    assert 'thermal_mode' not in decoder.metrics


def test_profile_specific_invalid_sensor_sentinel_does_not_become_a_temperature():
    decoder = b.PassiveDecoder([signal(invalid_raw=[127])])
    decoder.decode_payload(1, 0x612, b'\x62\xab\xcd\x20', 10)
    assert decoder.metrics['max_temp_c'][0] == 32
    decoder.decode_payload(1, 0x612, b'\x62\xab\xcd\x7f', 11)
    assert panel_from_wire(decoder.packet(11)).value('max_temp_c') is None


def test_only_fresh_valid_received_replies_match_a_validated_profile():
    decoder = b.PassiveDecoder(b.validate_profile(profile(), 'KIA_PV5'))
    raw = single(b'\x62\xab\xcd\xfe')
    for sample in (event(raw, bus=0), event(raw, bus=129), event(raw, valid=False),
                   event(raw, stamp=8), event(raw, stamp=11),
                   event(single(b'\x7f\x22\x31')), event(single(b'\x62\xab\xce\x20'))):
        decoder.consume(sample, 10)
    assert not decoder.metrics
    decoder.consume(event(raw), 10)
    assert decoder.metrics['max_temp_c'] == (-2, 10)
    assert panel_from_wire(decoder.packet(10)).value('max_temp_c') == -2
    assert panel_from_wire(decoder.packet(70.01)).value('max_temp_c') is None


def test_can_fd_extended_single_frame():
    decoder = b.PassiveDecoder([signal()])
    decoder.feed(1, 0x612, b'\x00\x04\x62\xab\xcd\x1e' + b'\x00' * 10, 10)
    assert decoder.metrics['max_temp_c'][0] == 30


def test_multiframe_sequence_length_and_timeout():
    decoder = b.PassiveDecoder([signal(offset=8)])
    payload = b'\x62\xab\xcd' + b'\x00' * 8 + b'\x20'
    first = bytes([0x10, len(payload)]) + payload[:6]
    last = b'\x21' + payload[6:]
    decoder.feed(1, 0x612, first, 10)
    decoder.feed(1, 0x612, b'\x22' + payload[6:], 10.1)
    assert not decoder.metrics and not decoder.pending
    decoder.feed(1, 0x612, first, 10)
    decoder.feed(1, 0x612, last, 11.1)
    assert not decoder.metrics
    decoder.feed(1, 0x612, first, 12)
    decoder.feed(1, 0x612, last, 12.1)
    assert decoder.metrics['max_temp_c'] == (32, 12.1)
    decoder.feed(1, 0x612, b'\x1f\xff\x62\xab\xcd\x00\x00\x00', 13)
    assert not decoder.pending


def test_derived_power_and_cell_spread_require_coherent_inputs():
    signals = [signal('pack_voltage_v', size=2, signed=False),
               signal('pack_current_a', offset=2, size=2, scale=0.1),
               signal('max_cell_v', offset=4, signed=False, scale=0.02),
               signal('min_cell_v', offset=5, signed=False, scale=0.02)]
    decoder = b.PassiveDecoder(signals)
    decoder.decode_payload(1, 0x612, b'\x62\xab\xcd\x01\x90\xff\x9c\xc8\xc7', 10)
    packet = decoder.packet(10)
    assert packet['fields']['pack_power_kw']['value'] == -4
    assert packet['fields']['cell_delta_mv']['value'] == pytest.approx(20)
    assert not (b.SOURCE_LIMITS.keys() & packet['fields'].keys())
    decoder.metrics['pack_current_a'] = (10, 11)
    decoder.decode_payload(1, 0x612, b'\x62\xab\xcd', 11)
    assert 'pack_power_kw' not in decoder.metrics




def test_inconsistent_temperature_range_discards_the_trend_history():
    decoder = b.PassiveDecoder([signal()])
    decoder.metrics = {'max_temp_c': (30, 10), 'min_temp_c': (31, 10)}
    assert decoder.packet(10)['fields'] == {}
    assert not hasattr(decoder, 'history')


def test_each_field_expires_independently_and_zero_is_not_missing():
    record = packet_from_metrics({'soc_percent': (0, 10), 'max_temp_c': (20, -49),
                                  'thermal_mode': ('idle', 10), 'thermal_power_kw': (0, 10)}, 10)
    panel = panel_from_wire(record, 2)
    assert panel.value('soc_percent') == 0
    assert panel.value('thermal_power_kw') == 0
    assert panel.value('thermal_mode') == 'idle'
    assert panel.value('max_temp_c') is None
    assert panel_from_wire({'version': True, 'fields': {}}).fields == ()
    assert not finite_number(10 ** 1000)


@pytest.mark.parametrize('value', [True, '32', float('nan'), float('inf'), 150, None])
def test_bad_temperature_is_never_formatted_as_real(value):
    record = {'version': 1, 'fields': {'max_temp_c': {'value': value, 'age_s': 0}}}
    assert panel_from_wire(record).value('max_temp_c') is None


@pytest.mark.parametrize('value,color', [(-50, (95, 175, 255)), (0, (95, 175, 255)), (4, (95, 175, 255)),
                                       (5, (160, 215, 255)), (9, (160, 215, 255)),
                                       (10, (255, 255, 255)), (30, (255, 255, 255)),
                                       (31, (255, 215, 70)), (34, (255, 215, 70)),
                                       (35, (255, 80, 80)), (130, (255, 80, 80)),
                                       (4.49, (95, 175, 255)), (4.5, (95, 175, 255)),
                                       (9.5, (255, 255, 255)), (30.6, (255, 215, 70)), (34.6, (255, 80, 80))])
def test_temperature_display_reference_colors_follow_visible_integer(value, color):
    assert battery_temperature_color(value) == color


@pytest.mark.parametrize('value', [True, None, '40', float('nan'), float('inf'), -51, 131])
def test_unknown_or_invalid_temperature_is_gray(value):
    assert battery_temperature_color(value) == (155, 160, 165)


def test_remote_ages_do_not_require_synchronized_clocks_or_reset_each_snapshot():
    record = packet_from_metrics({'max_temp_c': (32, 99999)}, 100000)
    snapshot = 10.0, {'sent': 100001.0, 'battery_hud': record}
    panel = remote_panel(snapshot, 10.2)
    assert panel.value('max_temp_c') == 32
    assert panel.oldest_age_s == pytest.approx(2.2)
    assert remote_panel(snapshot, 10.51).fields == ()
    record['sampled_at'] = 100002
    assert remote_panel(snapshot, 10.2).fields == ()


def test_optional_source_failure_does_not_break_other_snapshots():
    builder = object.__new__(hud_protocol.SnapshotBuilder)
    builder.params = NS(get=lambda key: b'8')
    builder.sm = {'carParams': NS(carFingerprint='KIA_PV5')}
    builder.battery_retry_at = 0
    calls = []
    class Broken:
        vehicle = 'KIA_PV5'

        def update(self, vehicle, enabled, now, *, clock, receive_cells):
            calls.append(('update', receive_cells))
            if len(calls) == 1:
                raise OSError('private details must not be forwarded')
            return {'version': 1, 'sampled_at': now, 'status': 'receiving', 'fields': {}}

        def close(self, *, keep_can=False):
            calls.append(('close', keep_can))
            self.vehicle = None

    broken = builder.battery = Broken()
    result = builder.battery_snapshot(10)
    assert result == {'version': 1, 'sampled_at': 10, 'status': 'waiting', 'fields': {}}
    assert calls == [('update', False), ('close', True)]
    assert builder.battery is broken and builder.battery_retry_at == 15
    assert builder.battery_snapshot(11)['fields'] == {}
    builder.params = NS(get=lambda key: b'0')
    assert builder.battery_snapshot(12) is None
    assert calls == [('update', False), ('close', True)]
    builder.params = NS(get=lambda key: b'8')
    assert builder.battery_snapshot(15)['status'] == 'receiving'
    assert calls[-1] == ('update', False)


def test_pv5_ar_reuses_full_battery_snapshot_only_for_live_pv5():
  class SM(dict):
    valid = {'carParams': True}

  builder = object.__new__(hud_protocol.SnapshotBuilder)
  builder.params = NS(get=lambda key: str(CLUSTER_SCREEN_MODE_PV5_AR).encode())
  builder.sm = SM(carParams=NS(carFingerprint='KIA_PV5', notCar=False))
  builder.battery_retry_at = 0
  builder.configure_stop_motion = lambda now: None
  calls = []

  class Battery:
    vehicle = None

    def update(self, vehicle, enabled, now, *, clock, receive_cells):
      calls.append((vehicle, enabled, receive_cells))
      return {'version': 1, 'sampled_at': now, 'status': 'receiving', 'fields': {}}

    def prepare_for_send(self, packet, now):
      return packet

  builder.battery = Battery()
  assert builder.battery_snapshot(10)['status'] == 'receiving'
  assert calls == [('KIA_PV5', True, True)]

  builder.sm = SM(carParams=NS(carFingerprint='OTHER', notCar=False))
  assert builder.battery_snapshot(11) is None
  assert calls == [('KIA_PV5', True, True)]



def test_battery_layout_has_no_removed_fields_and_preserves_alert_order(monkeypatch):
    ui = object.__new__(renderer.ClusterUiRenderer)
    ui.language, ui.panel_layout, ui.screen_mode = 'ko', 0, CLUSTER_SCREEN_MODE_BATTERY
    ui.theme_mode = 1
    ui.width, ui.height = 1920, 480
    texts = []
    ui._rounded_rect = lambda *a: None
    ui._ellipsize_text = lambda text, *a: text
    ui._draw_text = lambda text, *a, **kw: texts.append(text)
    monkeypatch.setattr(renderer.rl, 'draw_line_ex', lambda *a: None)
    ui._draw_battery_panel(standby_state())
    assert {'배터리 종합', '--%', '컴프레서 원시값', '--', '팩 히터', '-- kW'} <= set(texts)
    assert not any(word in text for word in ('SOH', '팩 전압', '보조배터리', '전류') for text in texts)
    assert '배터리 데이터 수신 대기' in texts
    calls = []
    ui._profile_start = lambda: 0
    ui._profile_add = lambda *a: None
    ui._render_world = lambda *a: calls.append('world')
    ui._draw_hud = lambda *a: calls.append('hud')
    ui._draw_alert_overlay = lambda *a: calls.append('vehicle_alert')
    ui.render(standby_state(), (False, False))
    assert calls == ['world', 'hud', 'vehicle_alert']


@pytest.mark.parametrize('power,expected,green', [
    (-5.5, '-5.5', True), (0., '0', False), (-.0001, '0', False),
    (5.5, '5.5', False), (5.556, '5.56', False), (None, '--', False),
])
def test_regeneration_sign_green_and_no_eta_or_temperature_history_row(monkeypatch, power, expected, green):
    ui = object.__new__(renderer.ClusterUiRenderer)
    ui.language, ui.panel_layout, ui.screen_mode = 'ko', 0, CLUSTER_SCREEN_MODE_BATTERY
    ui.theme_mode, ui.width, ui.height = 1, 1920, 480
    texts = []
    ui._rounded_rect = lambda *a: None
    ui._ellipsize_text = lambda text, *a: text
    ui._draw_text = lambda text, *args, **kw: texts.append((text, args))
    monkeypatch.setattr(renderer.rl, 'draw_line_ex', lambda *a: None)
    metrics = {'dc_charge_80_min': (37, 10)}
    if power is not None:
        metrics['pack_power_kw'] = (power, 10)
    state = replace(standby_state(), battery=panel_from_wire(packet_from_metrics(metrics, 10)))
    ui._draw_battery_panel(state)
    text, args = next((text, args) for text, args in texts if args[1] == 201 and text.endswith(' kW'))
    assert text == f'{expected} kW'
    assert (args[3] == (80, 235, 140)) == green
    assert not any('80%' in text for text, _ in texts)
    assert not any('5분' in text for text, _ in texts)


def test_mode_selection_defaults_and_valid_zero_rendering():
    assert normalize_cluster_screen_mode('battery') == normalize_cluster_screen_mode(8) == 8
    assert normalize_cluster_screen_mode(11) == CLUSTER_SCREEN_MODE_PV5_AR
    assert normalize_cluster_screen_mode(12) == normalize_cluster_screen_mode(None) == 8
    assert normalize_cluster_screen_mode('nav-drive') == normalize_cluster_screen_mode(10) == 10
    assert normalize_cluster_screen_mode('yolo') == 9
    assert normalize_cluster_screen_mode('default') == normalize_cluster_screen_mode(b'') == 8
    assert renderer.ClusterUiRenderer().screen_mode == 8
    # Existing numeric choices are not silently changed by the new default.
    for mode in range(-1, 12):
        assert normalize_cluster_screen_mode(str(mode).encode()) == mode
    data = panel_from_wire(packet_from_metrics({'soc_percent': (0, 10), 'max_temp_c': (0, 10)}, 10))
    state = replace(standby_state(), battery=data)
    assert state.battery.value('soc_percent') == 0
    assert isinstance(state.battery, BatteryPanelData)


@pytest.mark.parametrize('language', ['ko', 'en', 'zh'])
@pytest.mark.parametrize('layout', [0, 1])
@pytest.mark.parametrize('maximum,minimum', [(36, 28), (0, -10), (130, -50), (None, 28), (36, None), (None, None)])
def test_temperature_pair_keeps_large_type_and_small_spread_without_fabricating_missing_values(monkeypatch, language, layout, maximum, minimum):
    ui = object.__new__(renderer.ClusterUiRenderer)
    ui.language, ui.panel_layout, ui.screen_mode = language, layout, CLUSTER_SCREEN_MODE_BATTERY
    ui.theme_mode, ui.width, ui.height = 1, 1920, 480
    texts = []
    ui._rounded_rect = lambda *a: None
    ui._ellipsize_text = lambda text, *a: text
    ui._draw_text = lambda text, *args, **kw: texts.append((text, args, kw))
    monkeypatch.setattr(renderer.rl, 'draw_line_ex', lambda *a: None)
    metrics = {name: (value, 10) for name, value in (('max_temp_c', maximum), ('min_temp_c', minimum),
                                                  ('coolant_inlet_c', maximum)) if value is not None}
    metrics['coolant_temp_b_c'] = (7, 10)
    data = panel_from_wire(packet_from_metrics(metrics, 10))
    ui._draw_battery_panel(replace(standby_state(), battery=data))
    temperatures = [(text, args, kw) for text, args, kw in texts if args[1] == 121 and args[2] == 66 and text != '--%']
    assert [text for text, _, _ in temperatures] == [f'{maximum}°C' if maximum is not None else '--°C', '|',
                                                     f'{minimum}°C' if minimum is not None else '--°C']
    assert all(kw.get('anchor') == 'center' for _, _, kw in temperatures)
    assert temperatures[0][1][3] == battery_temperature_color(maximum)
    assert temperatures[2][1][3] == battery_temperature_color(minimum)
    coolant = [(text, args, kw) for text, args, kw in texts if args[1:3] == (231, 26)]
    heading = {'ko': '배터리 냉각수 온도', 'en': 'Battery coolant temp.', 'zh': '电池冷却液温度'}
    assert any(text == heading[language] and args[1:3] == (231, 20) for text, args, _ in texts)
    expected_inlet = f'In {maximum}°C' if maximum is not None else 'In --°C'
    assert [entry[0] for entry in coolant] == ['|', expected_inlet, 'Out 7°C']
    assert [entry[1][3] for entry in coolant[1:]] == [battery_temperature_color(maximum), battery_temperature_color(7)]
    assert all(entry[2].get('anchor') == 'right' for entry in coolant[1:])
    assert coolant[1][1][0] < coolant[0][1][0] < coolant[2][1][0]
    positions = [args[0] for _, args, _ in temperatures]
    assert positions == sorted(positions) and positions[1] - positions[0] == pytest.approx(positions[2] - positions[1])
    panel_x = ui._information_panel_x(renderer.NAVI_LIVE_PANEL_X)
    assert panel_x < positions[0] < positions[2] < panel_x + renderer.NAVI_LIVE_PANEL_W
    details = [(text, args) for text, args, _ in texts if args[1:3] == (169, 20)]
    assert len(details) == 1 and details[0][1][2] == 20
    expected_spread = f'{maximum-minimum}°C' if maximum is not None and minimum is not None else '--°C'
    assert details[0][0].endswith(expected_spread)
    assert positions[1] < details[0][1][0] < positions[2]


@pytest.mark.parametrize('stored_mode,enabled', [(None, True), (b'8', True), (b'0', False), (b'7', False)])
def test_publisher_matches_default_and_saved_page_selection(stored_mode, enabled, monkeypatch):
    builder = object.__new__(hud_protocol.SnapshotBuilder)
    builder.params = NS(get=lambda key: stored_mode)
    builder.sm = {'carParams': NS(carFingerprint='KIA_PV5')}
    builder.battery, builder.battery_retry_at = None, 0
    calls = []
    class Source:
        def update(self, *args, **kwargs):
            assert kwargs['clock'] is hud_protocol.time.monotonic
            calls.append(args)
            return {'status': 'profile_required', 'fields': {}}
    monkeypatch.setattr(b, 'BatteryPublisher', Source)
    result = builder.battery_snapshot(10)
    assert bool(calls) == enabled
    assert (result is not None) == enabled


def test_battery_update_does_not_invalidate_the_driving_scene_cache():
    from cluster_scene import cluster_scene_state_key
    state = standby_state()
    battery = panel_from_wire(packet_from_metrics({'max_temp_c': (32, 10)}, 10))
    assert cluster_scene_state_key(state) == cluster_scene_state_key(replace(state, battery=battery))


@pytest.mark.parametrize('stationary', [False, True])
@pytest.mark.parametrize('language,expected,unknown', [
    ('ko', '15센서 중앙 15.5°C · 최고 T07 17.5°C', '15센서 요약 --'),
    ('en', '15 med. 15.5°C / Max T07 17.5°C', '15-sensor summary --'),
])
def test_complete_sensor_statistics_in_battery_panel_and_expire_independently(monkeypatch, stationary, language, expected, unknown):
    ui = renderer.ClusterUiRenderer(language=language, screen_mode=CLUSTER_SCREEN_MODE_BATTERY)
    ui._charging_dashboard_active = stationary
    drawn = []
    monkeypatch.setattr(renderer.rl, 'draw_line_ex', lambda *args: None)
    ui._rounded_rect = lambda *args: None
    ui._ellipsize_text = lambda text, *args: text
    ui._draw_text = lambda text, *args, **kwargs: drawn.append(text)
    temperatures = [15.5] * 15
    temperatures[6] = temperatures[11] = 17.5

    def draw(values, stamp, elapsed):
        data = panel_from_wire(packet_from_metrics(
            {'module_temps_c': (values, stamp), 'max_temp_c': (41., 70.), 'min_temp_c': (1., 70.)}, 70.), elapsed)
        drawn.clear()
        ui._draw_battery_panel(replace(standby_state(), battery=data))
        assert '41°C' in drawn

    draw(temperatures, 10., 0.)
    assert drawn.count(expected) == 1
    cached = ui._module_temperature_cache
    draw(list(temperatures), 11., 0.)
    assert ui._module_temperature_cache is cached
    draw(temperatures, 10., .001)
    assert expected not in drawn and unknown in drawn
    draw([None, *temperatures[1:]], 70., 0.)
    assert expected not in drawn and unknown in drawn
