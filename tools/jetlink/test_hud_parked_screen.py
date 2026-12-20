import ast
import base64
import json
from pathlib import Path
from types import SimpleNamespace as NS
import time

import pytest

from hud_protocol import HEADER, PARK_TELEMETRY_SERVICES, Publisher, SnapshotBuilder, age_warning_packet, encode_snapshot
from openpilot.common import pv5_charge_display, pv5_parked_dashcam


def test_timer_requires_600_seconds_of_overlapping_fresh_park_evidence():
  timer = pv5_parked_dashcam.ParkedScreenTimeout()
  epoch = 10**12
  step = 10**8
  lifetime = 2 * step
  for sample in range(6000):
    assert not timer.update(epoch + sample * step, lifetime)
  off = epoch + 6000 * step
  assert timer.update(off, lifetime)
  assert timer.update(off + step, lifetime)
  assert not timer.update(off + 3 * step, lifetime)  # Previous lease expired.
  assert not timer.update(off + 2 * step, lifetime)  # Clock reversal.
  assert not timer.update(off + 2 * step, 0)


@pytest.mark.parametrize('fault', ('option_off', 'other_car', 'not_car', 'passive', 'reverse', 'motion',
                                  'invalid_can', 'gas', 'active_control', 'critical', 'visible_alert', 'stale', 'offroad',
                                  'charging_without_ack', 'charging_with_ack'))
def test_source_restarts_after_loss_of_confirmed_parked_dashcam(monkeypatch, fault):
  builder = object.__new__(SnapshotBuilder)
  builder.parked_screen_off_enabled = True
  builder.parked_screen_timeout = pv5_parked_dashcam.ParkedScreenTimeout()
  builder.steering_car_params = NS(carFingerprint='KIA_PV5', notCar=False, passive=False)
  monkeypatch.setattr(pv5_parked_dashcam, 'supported', lambda replay=False: True)
  monkeypatch.setattr(pv5_parked_dashcam, 'SCREEN_OFF_DELAY_NS', 100_000_000)
  services = dict(
    carState=NS(gearShifter='park', canValid=True, canTimeout=False, standstill=True,
                vEgo=0., vEgoRaw=0., gasPressed=False, stockAeb=False, cruiseState=NS(enabled=False)),
    carControl=NS(enabled=False, latActive=False, longActive=False),
    selfdriveState=NS(parkedDashcamRequested=True, enabled=False, active=False, state='disabled',
                      alertStatus='normal', alertSize='none'),
    parkedDashcamState=NS(inferencePaused=True), deviceState=NS(started=True),
  )

  class SubMaster(dict):
    logMonoTime = {}
    recv_time = {}
    valid = dict.fromkeys(services, True)
    alive = dict.fromkeys(services, True)

  builder.sm = SubMaster(services)

  def evaluate(offset, stale=False, suspend_ns=0):
    boot_now = 100_000_000_000 + offset + suspend_ns
    sent = 40. + offset / 1e9  # Deliberately a different clock domain.
    source_now = round(sent * 1e9)
    builder.sm.logMonoTime = dict.fromkeys(services, source_now - 50_000_000)
    builder.sm.recv_time = dict.fromkeys(services, sent - .05)
    if stale:
      builder.sm.logMonoTime['parkedDashcamState'] = source_now - pv5_parked_dashcam.FRESH_NS
    return builder.parked_screen_off_deadline(sent, boot_now)

  assert evaluate(0) is None
  assert evaluate(100_000_000) == 100_300_000_000
  changes = {
    'option_off': (builder, 'parked_screen_off_enabled', False),
    'other_car': (builder.steering_car_params, 'carFingerprint', 'OTHER'),
    'not_car': (builder.steering_car_params, 'notCar', True),
    'passive': (builder.steering_car_params, 'passive', True),
    'reverse': (services['carState'], 'gearShifter', 'reverse'),
    'motion': (services['carState'], 'vEgoRaw', .3),
    'invalid_can': (services['carState'], 'canValid', False),
    'gas': (services['carState'], 'gasPressed', True),
    'active_control': (services['carControl'], 'latActive', True),
    'critical': (services['selfdriveState'], 'alertStatus', 'critical'),
    'visible_alert': (services['selfdriveState'], 'alertSize', 'small'),
    'offroad': (services['deviceState'], 'started', False),
    'charging_without_ack': (services['parkedDashcamState'], 'inferencePaused', False),
  }
  if fault.startswith('charging_'):
    services['carState'].pv5ChargeInputMonoTime = 100_150_000_000
  if fault == 'charging_with_ack':
    assert evaluate(200_000_000) == 100_400_000_000
    # MONOTONIC resumes with no gap, but BOOTTIME proves the session was interrupted.
    assert evaluate(300_000_000, suspend_ns=5_000_000_000) is None
    assert evaluate(400_000_000, suspend_ns=5_000_000_000) == 105_600_000_000
    return
  if fault in changes:
    target, key, replacement = changes[fault]
    original = getattr(target, key)
    setattr(target, key, replacement)
  assert evaluate(200_000_000, stale=fault == 'stale') is None
  if fault in changes:
    setattr(target, key, original)
  assert evaluate(300_000_000) is None
  assert evaluate(400_000_000) == 100_600_000_000


def test_transport_sends_only_remaining_boottime_lease(monkeypatch):
  deadline = 110_180_000_000
  wire = encode_snapshot({'version': 1, 'sent': 100., 'parked_screen_off_ns': deadline, 'events': {}})
  monkeypatch.setattr(pv5_charge_display, 'charge_source_now_ns', lambda: 110_050_000_000)
  assert json.loads(age_warning_packet(wire, 100.03))['parked_screen_off_ns'] == 130_000_000
  assert 'parked_screen_off_ns' not in json.loads(age_warning_packet(wire, 99.99))
  monkeypatch.setattr(pv5_charge_display, 'charge_source_now_ns', lambda: deadline)
  assert 'parked_screen_off_ns' not in json.loads(age_warning_packet(wire, 100.03))


def test_deep_park_snapshot_carries_can_and_no_model_or_video(monkeypatch):
  camera_calls = []
  builder = object.__new__(SnapshotBuilder)
  builder.camera = NS(close=lambda: camera_calls.append('closed'))
  builder.battery_retry_at = 0.
  builder.cached = {'modelV2': 'stale geometry', 'carState': 'park'}
  builder.settings = {'IsOnroad': 'MQ=='}
  builder.parked_screen_timeout = object()
  state = NS(alertStatus='normal', alertSize='small', alertType='dashcamMode/permanent')
  class SubMaster(dict):
    recv_time = dict.fromkeys(PARK_TELEMETRY_SERVICES, 99.99)
    logMonoTime = {**dict.fromkeys(PARK_TELEMETRY_SERVICES, 99_990_000_000), 'carControl': 99_980_000_000}
    valid = alive = dict.fromkeys(PARK_TELEMETRY_SERVICES, True)
  builder.sm = SubMaster(selfdriveState=state, carParams=NS(carFingerprint='KIA_PV5', notCar=False),
                         carState=NS(gearShifter='park', vEgoRaw=0., canValid=True, canTimeout=False, standstill=True))
  battery = {'version': 1, 'sampled_at': 100., 'status': 'receiving',
             'fields': {'max_temp_c': {'value': 26., 'age_s': 1.96, 'source': 'can'}}}
  builder.battery = NS(parked_can=lambda now, clock: battery, prepare_for_send=lambda value, now: value)
  monkeypatch.setattr(time, 'monotonic', lambda: 100.)
  packet = builder.parked_telemetry_packet(100., 110_000_000_000)
  record = json.loads(packet)
  assert record['events'] == {'carState': 'park'}
  assert 'cameras' not in record and 'nav_map_preview' not in record
  assert record['battery_hud'] == {**battery, 'parked': True}
  assert builder.target_fps == 10 and builder.next_send == 100.1
  assert builder.camera is None and camera_calls == ['closed']
  monkeypatch.setattr(pv5_charge_display, 'charge_source_now_ns', lambda: 110_050_000_000)
  sent = json.loads(age_warning_packet(packet, 100.05))
  assert sent['sent'] == 100.05 and sent['parked_screen_off_ns'] == 180_000_000
  assert 'max_temp_c' not in sent['battery_hud']['fields']  # Already too old after queuing.
  assert 'park_telemetry_only' not in sent
  state.alertType = 'differentWarning'
  assert 'parked_screen_off_ns' not in json.loads(builder.parked_telemetry_packet(100., 110_000_000_000))


@pytest.mark.parametrize('alert_type, size', (('dashcamMode/permanent', 'none'), ('other/permanent', 'small')))
def test_deep_wire_hides_only_normal_dashcam_label(monkeypatch, alert_type, size):
  from openpilot.cereal import log
  builder = object.__new__(SnapshotBuilder)
  builder.next_send, builder.next_params = 0., float('inf')
  builder.was_deep_park = True
  builder.cached = {}
  state = log.SelfdriveState.new_message(alertType=alert_type, alertSize='small', alertStatus='normal')
  class SubMaster(dict):
    valid = dict.fromkeys(PARK_TELEMETRY_SERVICES, True)
    logMonoTime = dict.fromkeys(PARK_TELEMETRY_SERVICES, 99_990_000_000)
    updated = {**dict.fromkeys(PARK_TELEMETRY_SERVICES, False), 'selfdriveState': True}

    def update(self, _):
      pass

  builder.sm = SubMaster(selfdriveState=state)
  builder.parked_telemetry_packet = lambda *_: builder.cached['selfdriveState']
  monkeypatch.setattr(pv5_parked_dashcam, 'telemetry_only_requested', lambda *_: True)
  event = base64.b64decode(builder.packet())
  with log.Event.from_bytes(event) as decoded:
    assert str(decoded.selfdriveState.alertSize) == size
  assert str(state.alertSize) == 'small'


def test_snapshot_publisher_pauses_media_until_a_regular_packet_returns(monkeypatch, tmp_path):
  publisher = object.__new__(Publisher)
  publisher.path = tmp_path / 'snapshot'
  publisher.last_sent = 0.
  publisher.media_socket = NS(recv=lambda _: b'media')
  monkeypatch.setattr(time, 'monotonic', lambda: 100.2)
  park = {'version': 1, 'sent': 100.1, 'park_telemetry_only': True,
          'battery_hud': {'sampled_at': 100.1, 'fields': {}}}
  publisher.path.write_bytes(HEADER.pack(100.1) + encode_snapshot(park))
  assert publisher.packet()
  assert publisher.media_packet() is None
  publisher.path.write_bytes(HEADER.pack(100.2) + encode_snapshot({'version': 1, 'sent': 100.2}))
  assert publisher.packet()
  assert publisher.media_packet() == b'media'


@pytest.mark.parametrize('field, elapsed, gear, status, size, expected', (
  (190_000_000, .1, 'P', 0, 0, None), (190_000_000, .1, 'P', 2, 3, 100),
  (190_000_000, .1, 'P', 0, 1, 33), (190_000_000, .1, 'D', 0, 0, 33),
  (190_000_000, .2, 'P', 0, 0, 33), (190_000_000, -.1, 'P', 0, 0, 33),
  (True, .01, 'P', 0, 0, 33), (251_000_000, .1, 'P', 0, 0, 33), (None, .1, 'P', 0, 0, 33),
))
def test_hud_blanks_hardware_backlight_only_while_fresh_and_parked(monkeypatch, field, elapsed, gear, status, size, expected):
  import hud_protocol
  from openpilot.common.pv5_lane_departure_alert import OEM_LDW_BSD_CRITICAL_ALERT

  # The control hook runs before rendering and needs no native raylib context.
  tree = ast.parse(Path(__file__).with_name('hud_health.py').read_text(encoding='utf8'))
  method = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == 'usb_brightness_setting')
  scope = dict(time=time, OEM_LDW_BSD_CRITICAL_ALERT=OEM_LDW_BSD_CRITICAL_ALERT,
               PARKED_FRESH_NS=pv5_parked_dashcam.FRESH_NS)
  exec(compile(ast.Module(body=[method], type_ignores=[]), '<HUD brightness>', 'exec'), scope)
  monkeypatch.setattr(time, 'monotonic', lambda: 50. + elapsed)
  monkeypatch.setattr(hud_protocol, 'read_snapshot', lambda: (50., {'parked_screen_off_ns': field}))
  state = NS(pv5_hud_gear=gear, alert=NS(status=status, size=size), onroad=True)
  assert scope['usb_brightness_setting'](NS(), state, 33) == expected
