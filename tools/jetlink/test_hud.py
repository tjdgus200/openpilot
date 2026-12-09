import base64
import json
from pathlib import Path
import sys
from types import SimpleNamespace

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).parent))
import hud_protocol as p
from hud_camera import preview_nv12, WIDTH, HEIGHT


def test_preview_preserves_full_camera_field_and_uv_order():
  width, height, stride = WIDTH * 2, HEIGHT * 2, WIDTH * 2 + 16
  y = np.arange(height * stride, dtype=np.uint8).reshape(height, stride)
  uv = np.zeros((height // 2, stride), np.uint8)
  uv[:, 0::2] = 71
  uv[:, 1::2] = 183
  frame = SimpleNamespace(width=width, height=height, stride=stride, uv_offset=height * stride,
                          data=y.tobytes() + uv.tobytes() + b'padding beyond NV12 planes')
  out = np.frombuffer(preview_nv12(frame), np.uint8)
  np.testing.assert_array_equal(out[:WIDTH * HEIGHT].reshape(HEIGHT, WIDTH), y[::2, :width:2])
  assert np.all(out[WIDTH * HEIGHT::2] == 71)
  assert np.all(out[WIDTH * HEIGHT + 1::2] == 183)


def test_stale_and_oversized_display_data_are_not_shown(tmp_path, monkeypatch):
  path = tmp_path / 'hud'
  monkeypatch.setattr(p, 'HUD_PACKET', path)
  monkeypatch.setattr(p.time, 'monotonic', lambda: 10.)
  for data in (p.HEADER.pack(9.) + b'{"version":1}', b'x' * (p.MAX_HUD_BYTES + 20), b'bad'):
    path.write_bytes(data)
    monkeypatch.setattr(p, '_next_snapshot_read', 0.)
    assert p.read_snapshot() is None
  path.write_bytes(p.HEADER.pack(9.9) + json.dumps({'version':1, 'params':{}}).encode())
  monkeypatch.setattr(p, '_next_snapshot_read', 0.)
  assert p.read_snapshot()[1]['version'] == 1


def test_publisher_does_not_replay_stale_or_duplicate_snapshots(tmp_path, monkeypatch):
  publisher = object.__new__(p.Publisher)
  publisher.path = tmp_path / 'publisher'
  publisher.last_sent = 0.
  monkeypatch.setattr(p.time, 'monotonic', lambda: 10.)
  assert publisher.packet() is None
  publisher.path.write_bytes(p.HEADER.pack(9.9) + b'latest')
  assert publisher.packet() == b'latest'
  assert publisher.packet() is None
  publisher.path.write_bytes(p.HEADER.pack(8.) + b'stale')
  assert publisher.packet() is None
  publisher.path.write_bytes(p.HEADER.pack(9.99) + b'x' * (96 * 1024 + 1))
  assert publisher.packet() is None


def test_hud_radar_reader_setup_failure_keeps_normal_subscription(monkeypatch):
  from openpilot import cereal

  class IpcError(Exception):
    pass

  def unavailable(service, *, conflate):
    assert service == 'radarState' and not conflate
    raise IpcError

  messaging = SimpleNamespace(IpcError=IpcError, sub_sock=unavailable, SubMaster=list)
  monkeypatch.setattr(cereal, 'messaging', messaging, raising=False)
  monkeypatch.setitem(sys.modules, 'openpilot.common.params', SimpleNamespace(Params=object))
  builder = p.SnapshotBuilder()
  assert builder.radar_input is None
  assert builder.sm.count('radarState') == 1


def test_hud_radar_reader_caps_nonblocking_reads_and_clears_optional_records():
  from collections import deque
  from hud_radar_source import HudRadarSource
  from openpilot.cereal import log

  queue = deque(log.Event.new_message(valid=True, logMonoTime=10_000_000_000 + i * 50_000_000,
      radarState={'mdMonoTime': 9_990_000_000 + i * 50_000_000}).as_reader() for i in range(10))
  calls = []

  def receive(**opts):
    assert opts == {'non_blocking': True}
    calls.append(True)
    return queue.popleft() if queue else None

  messaging = SimpleNamespace(
    sub_sock=lambda name, **opts: SimpleNamespace(receive=receive),
    log_from_bytes=lambda value: value,
    new_message=lambda name: log.Event.new_message(**{name: {}}),
  )
  source = HudRadarSource(messaging)
  sm = SimpleNamespace(data={}, recv_time={}, logMonoTime={}, valid={}, alive={}, updated={})
  source.update(sm, 10.36, record=True)
  assert len(calls) == 8 and len(queue) == 2 and len(source.history.records) == 8
  assert sm.logMonoTime['radarState'] == 10_350_000_000 and sm.recv_time['radarState'] == 10.35
  source.update(sm, 10.46, record=False)
  assert not source.history.records and sm.logMonoTime['radarState'] == 10_450_000_000
  queue.append(log.Event.new_message(valid=True, logMonoTime=10_500_000_000, radarState={}).as_reader())
  source.update(sm, 15., record=True)
  assert not sm.alive['radarState'] and not sm.valid['radarState'] and not sm.updated['radarState']
  assert sm.recv_time['radarState'] == 10.45
  source.close()
  assert source.socket is None


def test_hud_radar_reader_recovers_from_native_receive_error():
  from openpilot.cereal import log
  from hud_radar_source import HudRadarSource

  class IpcError(Exception):
    pass

  def radar(stamp):
    return log.Event.new_message(valid=True, logMonoTime=stamp, radarState={}).as_reader()

  outcomes = iter([radar(10_000_000_000), None, IpcError(), radar(10_100_000_000), None])

  def receive(*, non_blocking):
    assert non_blocking
    value = next(outcomes)
    if isinstance(value, IpcError):
      raise value
    return value

  messaging = SimpleNamespace(IpcError=IpcError, sub_sock=lambda *_, **__: SimpleNamespace(receive=receive),
                              log_from_bytes=lambda value: value,
                              new_message=lambda name: log.Event.new_message(**{name: {}}))
  reader = HudRadarSource(messaging)
  state = SimpleNamespace(data={}, recv_time={}, logMonoTime={}, valid={}, alive={}, updated={})
  reader.update(state, 10.01, record=True)
  assert state.valid['radarState'] and reader.history.records
  reader.update(state, 10.06, record=True)
  assert not state.valid['radarState'] and not state.updated['radarState'] and not reader.history.records
  reader.update(state, 10.11, record=True)
  assert state.valid['radarState'] and state.updated['radarState'] and reader.history.records


def test_hud_queue_wait_is_carried_without_rebasing_the_snapshot(tmp_path, monkeypatch):
  import hud

  source = {'sent': 15., 'hud_role_wait_ns': 0,
            'valid': {}, 'alive': {}, 'received': {}, 'mono': {}, 'events': {}}
  publisher = object.__new__(p.Publisher)
  publisher.path = tmp_path / 'publisher'
  publisher.last_sent = 0.
  publisher.path.write_bytes(p.HEADER.pack(15.0) + p.encode_snapshot(source))
  monkeypatch.setattr(p.time, 'monotonic', lambda: 15.25)
  delayed = json.loads(publisher.packet())
  assert delayed['sent'] == 15. and delayed['hud_role_wait_ns'] == 250_000_000
  monkeypatch.setattr(hud, 'read_snapshot', lambda: (25., delayed))
  remote = hud.RemoteSubMaster([])
  remote.update()
  assert 25_000_000_000 + remote.source_monotonic_offset_ns + remote.hud_role_wait_ns == 15_250_000_000
  assert 'hud_role_wait_ns' not in json.loads(p.age_warning_packet(p.encode_snapshot({'sent': 15.}), 15.25))


@pytest.mark.parametrize(('valid', 'alive', 'received', 'log_stamp', 'expected'), [
  (False, True, 99.99, 99_990_000_000, None),
  (True, False, 99.99, 99_990_000_000, None),
  (True, True, 99.50, 99_990_000_000, None),
  (True, True, 99.99, 99_500_000_000, None),
  (True, True, 99.99, 99_990_000_000, 5_000_000_000),
])
def test_publisher_only_sends_oem_bsd_clock_for_fresh_car_state(
    monkeypatch, valid, alive, received, log_stamp, expected):
  from openpilot.common import pv5_charge_display

  class DisplaySubMaster(SimpleNamespace):
    def __getitem__(self, service):
      assert service == 'carState'
      return SimpleNamespace(pv5OemBlindspotValid=True)

  builder = object.__new__(p.SnapshotBuilder)
  builder.sm = DisplaySubMaster(update=lambda _: None, updated=dict.fromkeys(p.SERVICES, False),
                               valid={'carState': valid}, alive={'carState': alive},
                               recv_time={'carState': received}, logMonoTime={'carState': log_stamp})
  builder.settings = {'ClusterHudScreenMode': 'OA=='}
  builder.next_send = 0.
  builder.next_params = 200.
  builder.cached = {}
  builder.host_release = builder.nav_map = None
  builder.network = SimpleNamespace(address=lambda: '')
  builder.camera_previews = lambda _: {}
  builder.battery_snapshot = lambda _: None
  builder.charging_display = lambda *_: False
  builder.early_bsd = builder.lane_departure = builder.lane_departure_critical = lambda _: None
  monkeypatch.setattr(p.time, 'monotonic', lambda: 100.)
  monkeypatch.setattr(pv5_charge_display, 'charge_source_now_ns', lambda: 105_000_000_000)
  record = json.loads(builder.packet())
  assert record.get('source_can_offset_ns') == expected


def test_optional_source_can_clock_does_not_refresh_oem_blindspot(monkeypatch):
  import hud
  from cluster_radar_roles import oem_bsd_observation
  from openpilot.cereal import log

  name = 'carState'
  event = log.Event.new_message(valid=True, logMonoTime=100_000_000_000, carState={
    'canValid': True, 'canTimeout': False, 'leftBlindspot': True, 'leftBlindspotOnnx': True,
    'pv5OemBlindspotValid': True, 'pv5OemBlindspotRight': True, 'pv5OemBlindspotMonoTime': 104_990_000_000,
  })
  record = {'sent': 100., 'source_can_offset_ns': 5_000_000_000, 'valid': {name: True}, 'alive': {name: True},
            'received': {name: 100.}, 'mono': {name: event.logMonoTime},
            'events': {name: base64.b64encode(event.to_bytes()).decode()}}
  remote = hud.RemoteSubMaster([name])
  monkeypatch.setattr(hud, 'read_snapshot', lambda: (20., record))
  remote.update()
  assert remote.generations[name] == event.logMonoTime
  can_now = 20_000_000_000 + remote.source_monotonic_offset_ns + remote.source_can_offset_ns
  assert oem_bsd_observation(remote[name], can_now) == (False, True, 140_000_000)
  assert oem_bsd_observation(remote[name], can_now + 140_000_000) == (False, False, 0)

  record.pop('source_can_offset_ns')
  monkeypatch.setattr(hud, 'read_snapshot', lambda: (20.1, record))
  remote.update()
  assert remote.source_can_offset_ns is None

  record['source_can_offset_ns'] = 5_000_000_000
  monkeypatch.setattr(hud, 'read_snapshot', lambda: (20.2, record))
  remote.update()
  monkeypatch.setattr(hud, 'read_snapshot', lambda: None)
  remote.update()
  assert remote.source_can_offset_ns is None and not remote.alive[name]


@pytest.mark.parametrize('missing_service', ('navRoute', 'navInstructionCarrot'))
def test_vehicle_nav_rejects_omitted_generation_then_recovers(missing_service, monkeypatch):
  import hud
  from cluster_live import OpenpilotLiveSource
  from openpilot.cereal import log

  services = ['navInstructionCarrot', 'navRoute']
  remote = hud.RemoteSubMaster(services)
  source = object.__new__(OpenpilotLiveSource)
  source.sm = remote

  def receive(local_time, source_time, route_id, omitted=None):
    events = {
      'navRoute': {'carrotRouteId': route_id, 'pv5VehicleGuidance': True},
      'navInstructionCarrot': {'pv5VehicleRouteId': route_id, 'pv5VehicleMonoTime': round((source_time - .1) * 1e9),
                               'maneuverType': 'turn', 'maneuverModifier': 'right', 'maneuverPrimaryText': '우회전',
                               'maneuverDistance': 180.},
    }
    source_ns = round(source_time * 1e9)
    record = {'sent': source_time, 'params': {hud.CLUSTER_SCREEN_MODE_PARAM: hud.NAV_DRIVE_SETTING},
              'valid': dict.fromkeys(services, True), 'alive': dict.fromkeys(services, True),
              'received': dict.fromkeys(services, source_time), 'mono': dict.fromkeys(services, source_ns),
              'events': {name: base64.b64encode(log.Event.new_message(valid=True, logMonoTime=source_ns,
                                                                     **{name: fields}).to_bytes()).decode()
                         for name, fields in events.items() if name != omitted}}
    monkeypatch.setattr(hud, 'read_snapshot', lambda: (local_time, record))
    remote.update()
    return source._vehicle_navi_turn(local_time)

  first = receive(20., 100., 17)
  assert (first.main_text, first.distance_m, first.turn_type) == ('우회전', 180., 13)
  assert receive(20.1, 100.1, 18, missing_service) is None
  assert not remote.valid[missing_service]
  assert receive(20.2, 100.2, 18) == first
  assert source._vehicle_navi_turn(22.2) is None
  monkeypatch.setattr(hud, 'read_snapshot', lambda: None)
  remote.update()
  assert source._vehicle_navi_turn(20.3) is None


def test_lane_probabilities_use_existing_model_snapshot_without_new_wire_fields(monkeypatch):
  import hud
  from openpilot.cereal import log
  from openpilot.common.hud_driving_feedback import lane_line_probabilities

  event = log.Event.new_message(modelV2={})
  event.modelV2.laneLineProbs = [1., .95, .82, 1.]
  event.modelV2.confidence = 'red'
  record = {'sent': 100., 'valid': {'modelV2': True}, 'alive': {'modelV2': True},
            'received': {'modelV2': 100.}, 'mono': {'modelV2': 100_000_000_000},
            'events': {'modelV2': base64.b64encode(event.to_bytes()).decode()}}
  monkeypatch.setattr(hud, 'read_snapshot', lambda: (100., record))
  remote = hud.RemoteSubMaster(['modelV2'])
  remote.update()
  left, right = lane_line_probabilities(remote['modelV2'])
  assert abs(left - .95) < 1e-6 and abs(right - .82) < 1e-6
  assert remote.valid['modelV2'] and remote.alive['modelV2']
  monkeypatch.setattr(hud, 'read_snapshot', lambda: None)
  remote.update()
  assert not remote.valid['modelV2'] and not remote.alive['modelV2']



@pytest.mark.parametrize("jetson_time", [40.0, 260.0])
def test_nav_drive_rebases_live_fields_without_renewing_stale_records(jetson_time, monkeypatch):
  import hud
  from cluster_live import OpenpilotLiveSource
  from openpilot.cereal import log

  name = 'carrotNavi'
  raw_ns = 120_000_000_000

  def meta(age_s):
    return {'present': True, 'sequence': 1, 'receivedMonoTimeNanos': raw_ns - round(age_s * 1e9),
            'sourceTimestampMillis': 123456}

  item_fields = {'vehicle': {'meta': meta(1)}, 'guidanceCurrent': {'meta': meta(1), 'distanceM': 120},
                 'guidanceNext': {'meta': meta(-1)}, 'laneCurrent': {'meta': meta(1)},
                 'laneAhead': [{'meta': meta(1)}], 'speed': {'meta': meta(8), 'roadLimitValid': True, 'roadLimitKph': 60},
                 'trafficSignal': {'meta': meta(2), 'visible': True, 'redValid': True, 'redOn': True},
                 'crossroad': {'meta': meta(1)}, 'route': {'meta': meta(16), 'remainingTimeSec': 500},
                 'navigationStatus': {'meta': meta(1), 'guidanceActive': True}}
  message = {'connected': True, 'schemaVersion': 1, 'generation': 3, 'sessionId': 'session', **item_fields}
  remote = hud.RemoteSubMaster([name])
  source = object.__new__(OpenpilotLiveSource)
  source.sm, source._carrot_navi_generation, source._carrot_navi = remote, (-1, False), None
  clock = [jetson_time]
  monkeypatch.setattr(hud.time, 'monotonic', lambda: clock[0])

  def snapshot(mode, sent, received, mono=raw_ns):
    payload = log.Event.new_message(logMonoTime=mono, valid=True, carrotNavi=message)
    record = {'sent': sent, 'valid': {name: True}, 'alive': {name: True}, 'received': {name: sent},
              'mono': {name: mono}, 'events': {name: base64.b64encode(payload.to_bytes()).decode()},
              'params': {'ClusterHudScreenMode': base64.b64encode(str(mode).encode()).decode()}}
    monkeypatch.setattr(hud, 'read_snapshot', lambda: (received, record))
    clock[0] = received
    remote.update()
    assert remote.updated[name]
    source._update_carrot_navi(remote[name])
    return remote[name]

  battery = snapshot(8, 120, jetson_time)
  assert battery.guidanceCurrent.meta.receivedMonoTimeNanos == raw_ns - 1_000_000_000
  assert battery.laneCurrent.meta.receivedMonoTimeNanos == round((jetson_time - 1) * 1e9)
  assert battery.trafficSignal.meta.receivedMonoTimeNanos == round((jetson_time - 2) * 1e9)

  # A settings change can arrive before the next original navigation event.
  nav = snapshot(10, 120.1, jetson_time + .1)
  local_ns = round((jetson_time - 1) * 1e9)
  for item in (nav.vehicle, nav.guidanceCurrent, nav.laneCurrent, nav.laneAhead[0], nav.crossroad, nav.navigationStatus):
    assert item.meta.receivedMonoTimeNanos == local_ns
    assert item.meta.sourceTimestampMillis == 123456
  assert not nav.guidanceNext.meta.present
  parsed = source._carrot_navi
  assert parsed.current.distance_m == 120 and parsed.current.meta.received_mono_s == jetson_time - 1
  assert parsed.speed is None and parsed.next is None
  assert parsed.traffic_light.red_on and parsed.traffic_light.meta.received_mono_s == jetson_time - 2
  assert parsed.route.remaining_time_s == 500 and parsed.route.meta.received_mono_s == jetson_time - 16

  # Repeated cereal publications carrying the very same item cannot extend
  # its lifetime via a changed USB relay delay.
  message['generation'] = 4
  repeated = snapshot(10, 120.2, jetson_time + 6.1, raw_ns + 200_000_000)
  assert repeated.guidanceCurrent.meta.receivedMonoTimeNanos == local_ns
  assert source._carrot_navi.current is None

  battery = snapshot(8, 120.3, jetson_time + 6.2, raw_ns + 200_000_000)
  assert not remote.carrot_navi_local_clock
  assert battery.guidanceCurrent.meta.receivedMonoTimeNanos == raw_ns - 1_000_000_000
  assert battery.laneCurrent.meta.receivedMonoTimeNanos == local_ns
  assert battery.trafficSignal.meta.receivedMonoTimeNanos == round((jetson_time - 2) * 1e9)


@pytest.mark.parametrize("jetson_time", [40.0, 260.0])
def test_battery_hud_traffic_uses_fresh_nav_data_and_never_a_missing_service(jetson_time, monkeypatch):
  import hud
  from cluster_live import OpenpilotLiveSource
  from cluster_navi import fresh_hud_traffic_light
  from openpilot.cereal import log

  name = "carrotNavi"
  remote = hud.RemoteSubMaster([name])
  source = object.__new__(OpenpilotLiveSource)
  source.sm, source._carrot_navi_generation, source._carrot_navi = remote, (-1, False), None
  source._carrot_navi_next_expiry_s = float("inf")
  clock = [jetson_time]
  monkeypatch.setattr(hud.time, "monotonic", lambda: clock[0])
  traffic = {"meta": {"present": True, "sequence": 4, "receivedMonoTimeNanos": 119_000_000_000},
             "visible": True, "redValid": True, "redOn": True, "redRemainSec": 14, "distanceM": 160}
  message = {"connected": True, "schemaVersion": 1, "generation": 4, "sessionId": "session-a",
             "trafficSignal": traffic}

  def receive(elapsed, *, mode=8, sent=120.0, valid=True, alive=True, include=True):
    mono = round(sent * 1e9)
    event = log.Event.new_message(logMonoTime=mono, valid=valid, carrotNavi=message)
    params = {} if mode is None else {"ClusterHudScreenMode": base64.b64encode(str(mode).encode()).decode()}
    record = {"sent": sent, "valid": {name: valid}, "alive": {name: alive}, "received": {name: sent},
              "mono": {name: mono}, "events": {name: base64.b64encode(event.to_bytes()).decode()} if include else {},
              "params": params}
    clock[0] = jetson_time + elapsed
    monkeypatch.setattr(hud, "read_snapshot", lambda: (clock[0], record))
    remote.update()
    if remote.updated[name]:
      source._update_carrot_navi(remote[name])
    return fresh_hud_traffic_light(source._current_carrot_navi(clock[0]), clock[0])

  fresh = receive(0, mode=None)
  assert fresh.red_on is True and fresh.straight_on is None
  assert fresh.red_s == 14 and fresh.distance_m == 160
  assert fresh.meta.received_mono_s == jetson_time - 1

  assert receive(.1, valid=False) is None
  assert receive(.2, alive=False) is None
  assert receive(.3, include=False) is None  # Even if valid/alive flags still arrive.
  assert receive(.4, mode=10) == fresh
  assert receive(.9, mode=8, sent=120.1) == fresh
  assert receive(1.0, sent=120.2) is None  # Reusing the same source reading cannot renew it.

  message["generation"] += 1
  traffic["meta"].update(sequence=5, receivedMonoTimeNanos=121_300_000_000)
  assert receive(1.4, sent=121.4).meta.sequence == 5
  monkeypatch.setattr(hud, "read_snapshot", lambda: None)
  remote.update()
  assert fresh_hud_traffic_light(source._current_carrot_navi(clock[0]), clock[0]) is None

  message.update(connected=False, generation=6)
  assert receive(1.5, sent=121.5) is None
  message.update(connected=True, generation=7, sessionId="session-b")
  traffic["meta"].update(sequence=1, receivedMonoTimeNanos=119_000_000_000)
  assert receive(1.6, sent=121.6) is None  # Expired on the sender before this session packet.
  message["generation"] += 1
  traffic["meta"].update(sequence=2, receivedMonoTimeNanos=121_800_000_000)
  assert receive(1.7, sent=121.7) is None  # Future source timestamp.
  message["generation"] += 1
  traffic["meta"].update(sequence=3, receivedMonoTimeNanos=121_750_000_000)
  traffic["visible"] = False
  assert receive(1.8, sent=121.8) is None
  message["generation"] += 1
  message.pop("trafficSignal")
  assert receive(1.9, sent=121.9) is None


def test_pv5_wheel_slip_over_jetlink_reaches_manual_driving_popup(tmp_path, monkeypatch):
  from dataclasses import replace
  from unittest.mock import Mock
  import hud
  import cluster_renderer
  from cluster_live import OpenpilotLiveSource, standby_state
  from cluster_models import ClusterAlert
  from cluster_renderer import ClusterUiRenderer
  from openpilot.cereal import log

  values = {'deviceState': {'started': True}, 'carParams': {'carFingerprint': 'KIA_PV5'},
            'carState': {'canValid': True, 'gearShifter': 'drive', 'gasPressed': True,
                         'pv5WheelSlipActive': True, 'pv5WheelSlipEpisode': 1},
            'selfdriveState': {'enabled': False}}
  path = tmp_path / 'hud'
  clock = [200.]
  monkeypatch.setattr(p, 'HUD_PACKET', path)
  monkeypatch.setattr(p, '_next_snapshot_read', 0.)
  monkeypatch.setattr(p.time, 'monotonic', lambda: clock[0])
  remote = hud.RemoteSubMaster(values)
  source = object.__new__(OpenpilotLiveSource)
  source.sm, source._energy_gauge_label, source._max_lateral_accel = remote, 'battery', 3.
  source._carrot_navi_media = None
  source._current_carrot_navi = lambda _: None

  def read_state(car_age=0.):
    sent = clock[0] - 100.
    received = dict.fromkeys(values, sent)
    received['carState'] -= car_age
    stamps = {name: round(receive * 1e9) for name, receive in received.items()}
    events = {name: base64.b64encode(log.Event.new_message(logMonoTime=stamps[name], valid=True,
                                                         **{name: value}).to_bytes()).decode()
              for name, value in values.items()}
    record = {'version': 1, 'sent': sent, 'valid': dict.fromkeys(values, True), 'alive': dict.fromkeys(values, True),
              'received': received, 'mono': stamps, 'events': events}
    path.write_bytes(p.HEADER.pack(clock[0]) + p.encode_snapshot(record))
    remote.update()
    return source._with_live_hud_state(standby_state())

  state = read_state()
  assert state.onroad and not remote['selfdriveState'].enabled
  assert state.driving_notices == ('wheelSlip',)
  renderer = ClusterUiRenderer()
  box, label = Mock(), Mock()
  monkeypatch.setattr(renderer, '_rounded_rect', box)
  monkeypatch.setattr(renderer, '_draw_text_with_stroke', label)
  for name in ('begin_scissor_mode', 'end_scissor_mode'):
    monkeypatch.setattr(cluster_renderer.rl, name, Mock())
  assert renderer._draw_driving_popup(state, 0)
  clock[0] += .23
  assert renderer._draw_driving_popup(state, 0)
  assert label.call_args.args[0] == '가속 중 휠 슬립 의심'
  assert 0 < label.call_args.args[2] < cluster_renderer.DESIGN_HEIGHT / 2
  assert box.call_args_list[-2].args[6] == (255, 217, 75, 255)
  for alert in (ClusterAlert(text1='Pay attention', size=2, status=1), ClusterAlert(text1='Brake', size=3, status=2)):
    assert not renderer._draw_driving_popup(replace(state, alert=alert), 0)
  assert not renderer._draw_driving_popup(replace(state, onroad=False), 0)

  assert renderer._draw_driving_popup(state, 0)
  clock[0] += .4
  stale = read_state(car_age=.31)
  assert not stale.driving_notices
  assert not renderer._draw_driving_popup(stale, 0)
  clock[0] += .1
  values['carState'].pop('pv5WheelSlipActive')
  values['carState'].pop('pv5WheelSlipEpisode')
  assert not read_state().driving_notices


def test_pv5_oem_lane_styles_over_jetlink(monkeypatch):
  import hud
  from dataclasses import replace
  from cluster_config import MUTED, RED, WHITE, YELLOW
  from cluster_live import OpenpilotLiveSource, live_route_parser, standby_state
  from cluster_scene import build_cluster_scene, rgba
  from openpilot.cereal import log

  services = ('carState', 'carParams', 'modelV2')
  source = object.__new__(OpenpilotLiveSource)
  source.services, source.sm = services, hud.RemoteSubMaster(services)
  source.parser, source._standby_state = live_route_parser(), standby_state()
  source.profile_enabled, source.timeout_ms, source.frames = False, 0, 0
  source._with_debug_state = source._with_live_hud_state = lambda state: state
  local_ns = 25_000_000_000
  snapshot = None
  monkeypatch.setattr(hud.time, 'monotonic', lambda: local_ns / 1e9)
  monkeypatch.setattr(hud.time, 'monotonic_ns', lambda: local_ns)
  monkeypatch.setattr(hud, 'read_snapshot', lambda: snapshot)

  def relay(left, right, *, offset_ns=0, valid=True, can_valid=True, blinker=False,
            maneuver='off', fingerprint='KIA_PV5', not_car=False, old_sender=False):
    nonlocal local_ns, snapshot
    local_ns += 50_000_000
    # The Jetson booted independently; the embedded observation uses comma time.
    source_ns = local_ns + 900_000_000_000
    sent = source_ns / 1e9
    values = {
      'carState': {
        'canValid': can_valid, 'gearShifter': 'drive', 'leftBlinker': blinker,
        'vEgo': 12., 'leftLaneLine': 21, 'rightLaneLine': 20,
        **({} if old_sender else {'pv5LaneMarking': {
          'displayMonoTime': source_ns + offset_ns, 'leftDisplayCode': left, 'rightDisplayCode': right,
        }}),
      },
      'carParams': {'brand': 'hyundai', 'carFingerprint': fingerprint, 'notCar': not_car},
      'modelV2': {
        'meta': {'laneChangeState': maneuver, 'laneChangeDirection': 'left' if blinker else 'none',
                 'pv5LaneColorLeft': 3, 'pv5LaneColorRight': 4, 'pv5LaneColorMonoTime': source_ns},
        'position': {'x': [0., 20., 50.], 'y': [0., 0., 0.]},
        'laneLines': [{'x': [0., 20., 50.], 'y': [y, y, y]} for y in (-5.4, -1.8, 1.8, 5.4)],
        'laneLineProbs': [.9] * 4,
      },
    }
    flags = dict.fromkeys(services, True)
    flags['carState'] = valid
    packet = json.loads(p.encode_snapshot({
      'version': 1, 'sent': sent, 'params': {}, 'mono': dict.fromkeys(services, source_ns),
      'received': dict.fromkeys(services, sent), 'valid': flags, 'alive': dict.fromkeys(services, True),
      'events': {name: base64.b64encode(log.Event.new_message(valid=flags[name], logMonoTime=source_ns,
                                                              **{name: value}).to_bytes()).decode()
                 for name, value in values.items()},
    }))
    snapshot = local_ns / 1e9, packet
    return source.update()

  fresh = relay(0, 1)
  expected_pts = [line.model_points for line in fresh.lanes]
  assert all(line.visible for line in fresh.lanes)
  assert [(line.style, line.color) for line in fresh.lanes] == [
    ('unknown', MUTED), ('dashed', WHITE), ('solid', WHITE), ('unknown', MUTED)]
  assert {rgba(MUTED), rgba(WHITE)} <= {strip.color for strip in build_cluster_scene(fresh).lane_markings}
  for maneuver in ('preLaneChange', 'laneChangeStarting', 'laneChangeFinishing'):
    active = relay(1, 0, blinker=True, maneuver=maneuver)
    assert [line.style for line in active.lanes] == ['unknown', 'solid', 'dashed', 'unknown']
    assert [line.model_points for line in active.lanes] == expected_pts
  one_side = relay(-1, 0)
  assert [line.style for line in one_side.lanes] == ['unknown', 'unknown', 'dashed', 'unknown']
  # BSD keeps its warning red. A model-only boundary is still thinner than an
  # OEM solid boundary, including when the lane-change background is lit.
  def bsd_width(state):
    scene = build_cluster_scene(replace(state, lanes=(replace(state.lanes[1], offset=-.5),),
                                        left_blindspot=True, highlight_lane='left', highlight_lane_offset=-1.))
    strip, = (s for s in scene.lane_markings if s.color == rgba(RED))
    return max(abs(r.x - l.x) for l, r in zip(strip.left, strip.right, strict=True))
  assert 0 < bsd_width(one_side) < bsd_width(relay(1, 0))
  for faults in ({'offset_ns': -250_000_001}, {'offset_ns': 1}, {'valid': False},
                 {'can_valid': False}, {'old_sender': True}):
    unknown = relay(1, 0, **faults)
    assert all(line.visible and line.style == 'unknown' and line.color == MUTED for line in unknown.lanes)
    assert [line.model_points for line in unknown.lanes] == expected_pts
    assert unknown.model_path == fresh.model_path
  classified = relay(0, 1, offset_ns=-150_000_000)
  assert classified.lanes[1].style == 'dashed'
  local_ns += 110_000_000  # Cached packet: OEM expires before model geometry.
  assert all(line.style == 'unknown' for line in source.update().lanes)
  local_ns += 160_000_000
  assert not source.update().lanes
  snapshot = None
  assert not source.update().lanes

  for other in ({'fingerprint': 'KIA_EV6'}, {'not_car': True}):
    legacy = relay(0, 1, **other)
    assert [(line.style, line.color) for line in legacy.lanes[1:3]] == [('solid', YELLOW), ('dashed', YELLOW)]
