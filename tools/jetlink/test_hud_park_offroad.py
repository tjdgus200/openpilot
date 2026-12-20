"""Offroad HUD admission, passive telemetry and independent sender/receiver expiry."""
import json
import time
from types import SimpleNamespace as NS

import pytest

from hud_protocol import SnapshotBuilder, age_warning_packet, offroad_park_display


def test_offroad_packet_has_only_current_device_event_and_can(monkeypatch):
  builder = object.__new__(SnapshotBuilder)
  builder.camera = None
  builder.battery_retry_at = 0.
  builder.cached = {'deviceState': 'hardwared', 'carState': 'old', 'selfdriveState': 'old', 'modelV2': 'old'}
  builder.settings = {'IsOnroad': 'MQ=='}
  builder.sm = NS(recv_time={'deviceState': 25.}, logMonoTime={'deviceState': 25_000_000_000},
                  valid={'deviceState': True}, alive={'deviceState': True})
  report = {'version': 1, 'sampled_at': 26., 'fields': {}}
  builder.battery = NS(parked_can=lambda now, clock: report, prepare_for_send=lambda value, now: value)
  monkeypatch.setattr(time, 'monotonic', lambda: 26.)
  wire = builder.parked_telemetry_packet(26., 26_000_000_000, offroad=True)
  record = json.loads(wire)
  assert record['events'] == {'deviceState': 'hardwared'}
  assert record['params']['IsOnroad'] == 'MA=='
  assert record['battery_hud']['parked'] is True and record['pv5_park_offroad_ns'] == 500_000_000
  assert 'parked_screen_off_ns' not in record and 'pv5_stop_motion' not in record
  packet = json.loads(age_warning_packet(wire, 26.25))
  assert packet['pv5_park_offroad_ns'] == 250_000_000
  assert offroad_park_display((900., packet), 900.249)
  assert not offroad_park_display((900., packet), 900.25)
  assert age_warning_packet(wire, 26.5) is None


@pytest.mark.parametrize('remaining', (None, True, 0, -1, 1_500_000_001, '100'))
def test_missing_or_invalid_park_attestation_never_owns_the_panel(remaining):
  assert not offroad_park_display((10., {'pv5_park_offroad_ns': remaining}), 10.)


def test_parked_renderer_can_reconnect_without_carstate_and_clears_on_expiry(monkeypatch):
  import hud
  import hud_health
  import hud_protocol
  from cluster_battery import packet_from_metrics
  from cluster_live import standby_state

  clock = [10.]
  monkeypatch.setattr(time, 'monotonic', lambda: clock[0])
  packet = {'sent': 30., 'pv5_park_offroad_ns': 125_000_000,
            'events': {}, 'valid': {}, 'alive': {}, 'received': {}, 'mono': {},
            'battery_hud': packet_from_metrics({'max_temp_c': (25., 30.)}, 30.)}
  snapshot = (10., packet)
  monkeypatch.setattr(hud, 'read_snapshot', lambda: snapshot)
  monkeypatch.setattr(hud_protocol, 'read_snapshot', lambda: snapshot)
  monkeypatch.setattr(hud_health, '_fresh', lambda *_: {})
  renderer = hud_health.HealthRenderer(screen_mode=hud_health.CLUSTER_SCREEN_MODE_FULLSCREEN_3D)
  observed = []
  monkeypatch.setattr(hud_health.ClusterUiRenderer, 'render', lambda self, state, *_:
                      observed.append((state.onroad, self._charging_dashboard_visible(state),
                                       state.battery.value('max_temp_c') if state.battery else None)))
  assert hud.dashboard_ready()
  renderer.render(standby_state())
  assert observed[-1] == (False, True, 25.)
  assert not renderer._vehicle_data_current and not renderer._nav_drive_vehicle_ready
  clock[0] = 10.125
  assert not hud.dashboard_ready()
  renderer.render(standby_state())
  assert observed[-1] == (False, False, None)


@pytest.mark.parametrize('peer', ({'carrot_host': 'jetson'}, {'carrot_host': 'android', 'carrot_hud_usb_v2': True}))
def test_standby_without_negotiated_jetson_hud_starts_no_publisher(monkeypatch, peer):
  from openpilot.selfdrive.modeld.jetlink import daemon
  awake = iter((True, False))
  monkeypatch.setattr(daemon, 'host_attached', lambda: True)
  monkeypatch.setattr(daemon, 'display_publisher', lambda *args: pytest.fail('unexpected display publisher'))
  monkeypatch.setattr(daemon, 'publish', lambda *args, **kwargs: None)
  monkeypatch.setattr(daemon.time, 'sleep', lambda *_: None)
  client = NS(state=lambda: {'carrot_hud_connected': True})
  connected = []
  params = NS(put_bool_nonblocking=lambda name, state: connected.append(state))
  daemon.serve_parked_display(client, peer, lambda: next(awake), params)
  assert connected == [False]


def test_detached_peer_does_not_start_parked_worker(monkeypatch):
  from openpilot.selfdrive.modeld.jetlink import daemon
  monkeypatch.setattr(daemon, 'host_attached', lambda: False)
  monkeypatch.setattr(daemon, 'display_publisher', lambda *args: pytest.fail('unexpected display publisher'))
  peer = {'carrot_host': 'jetson', 'carrot_hud_usb_v2': True}
  with pytest.raises(daemon.LinkError):
    daemon.serve_parked_display(None, peer, lambda: True, None)


def test_usb_owner_discards_packets_from_previous_park_epoch():
  from openpilot.selfdrive.modeld.jetlink import daemon
  sent = []
  client = NS(t=NS(send=lambda _, seq, payload: sent.append(payload[0])), _next_seq=lambda: 1)
  publisher = NS(park_telemetry_only=True, park_offroad_packet=False, packet=lambda: b'park')
  daemon.publish_parked_hud(client, publisher, lambda: True)
  assert sent == []
  publisher.park_offroad_packet = True
  daemon.publish_parked_hud(client, publisher, lambda: True)
  daemon.publish_parked_hud(client, publisher, lambda: False)
  daemon.publish_hud(client, publisher, include_media=False)
  assert sent == [b'park']
