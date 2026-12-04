from types import SimpleNamespace as NS

import pytest

from hud_bsd import warning_sides


def snapshot():
  return 10.0, {'sent': 100.0, 'received': {'carState': 99.95}, 'valid': {'carState': True}, 'alive': {'carState': True}}


@pytest.mark.parametrize('side', [0, 1])
def test_brightness_max_through_off_phases_then_immediate_auto_and_manual_override(side):
  from hud_bsd import WarningBrightness, WarningPulse
  brightness, pulse = WarningBrightness(), WarningPulse()
  warnings = (True, True)
  signals = (side == 0, side == 1)
  assert brightness.update(40, warnings, (False, False)) == 40
  for _ in range(20):
    pulse.update(warnings, signals)
    assert brightness.update(40, warnings, signals) == 100
  assert brightness.update(40, warnings, (False, False)) == 0
  assert brightness.update(40, (False, False), signals) == 0
  assert brightness.update(50, warnings, (False, False)) == 50
  assert brightness.update(50, warnings, signals) == 100
  assert brightness.update(50, (False, False), signals) == 0


def test_brightness_hook_expires_stale_snapshot_without_rendering(monkeypatch):
  import hud_health as hud
  import hud_protocol
  renderer = object.__new__(hud.HealthRenderer)
  state = NS(left_signal=True, right_signal=False, left_blindspot=True, right_blindspot=False)
  current = [snapshot()]
  monkeypatch.setattr(hud_protocol, 'read_snapshot', lambda: current[0])
  monkeypatch.setattr(hud.time, 'monotonic', lambda: 10.1)
  assert renderer.usb_brightness_setting(state, 40) == 100
  current[0] = None
  assert renderer.usb_brightness_setting(state, 40) == 0
  current[0] = snapshot()
  assert renderer.usb_brightness_setting(state, 40) == 100
  monkeypatch.setattr(hud.time, 'monotonic', lambda: 10.4)
  assert renderer.usb_brightness_setting(state, 40) == 0


def test_parked_brightness_preserves_bsd_and_restores_driving_setting(monkeypatch):
  import hud_health as hud
  import hud_protocol
  renderer = object.__new__(hud.HealthRenderer)
  state = NS(left_signal=False, right_signal=False, left_blindspot=True, right_blindspot=False)
  received, record = snapshot()
  now = received + .05
  record['parked_brightness'] = [20, .2]
  monkeypatch.setattr(hud_protocol, 'read_snapshot', lambda: (received, record))
  monkeypatch.setattr(hud.time, 'monotonic', lambda: now)
  assert renderer.usb_brightness_setting(state, 65) == 20
  state.left_signal = True
  assert renderer.usb_brightness_setting(state, 65) == 100
  state.left_signal = False
  assert renderer.usb_brightness_setting(state, 65) == 20

  now = received + .21
  assert renderer.usb_brightness_setting(state, 65) == 0  # Existing post-BSD auto.
  assert renderer.usb_brightness_setting(state, 67) == 67
  now = received + .05
  for parked in (None, [0, .2], [101, .2], [True, .2], [20, True], [20, .26], [20, float('nan')]):
    record['parked_brightness'] = parked
    assert renderer.usb_brightness_setting(state, 67) == 67
  record['parked_brightness'] = [1, .2]
  assert renderer.usb_brightness_setting(state, 67) == 1
  del record['parked_brightness']
  assert renderer.usb_brightness_setting(state, 67) == 67


@pytest.mark.parametrize('condition', ['parked', 'off', 'other_car', 'not_car', 'passive', 'reverse', 'resume',
                                       'stale', 'invalid', 'critical', 'can_charge', 'ble_charge',
                                       'charge_manual', 'charge_wide', 'charge_offroad', 'charge_stale_device',
                                       'charge_stale', 'charge_critical', 'charge_no_dashcam'])
def test_snapshot_parked_brightness_only_for_confirmed_active_dashcam(monkeypatch, condition):
  from hud_protocol import SnapshotBuilder
  from openpilot.common import pv5_charge_display, pv5_parked_dashcam

  now = 100.0
  car = NS(gearShifter='park', standstill=True, canValid=True, canTimeout=False,
           vEgo=0.0, vEgoRaw=0.0, wheelSpeeds=NS(fl=0., fr=0., rl=0., rr=0.),
           gasPressed=False, stockAeb=False, cruiseState=NS(enabled=False))
  control = NS(enabled=False, latActive=False, longActive=False)
  selfdrive = NS(parkedDashcamRequested=True, enabled=False, active=False, state='disabled', alertStatus='normal')
  ack = NS(inferencePaused=True)
  cp = NS(carFingerprint='KIA_PV5', notCar=False, passive=False)
  device = NS(started=True, screenBrightnessPercent=5)
  wide = NS(exposureValPercent=15.)
  sm = {'carState': car, 'carControl': control, 'selfdriveState': selfdrive, 'parkedDashcamState': ack,
        'deviceState': device, 'wideRoadCameraState': wide}

  class SubMaster(dict):
    logMonoTime = dict.fromkeys(sm, 99_900_000_000)
    valid = dict.fromkeys(sm, True)
    alive = {**valid, 'wideRoadCameraState': False}
    recv_time = dict.fromkeys(sm, 99.9)

  builder = object.__new__(SnapshotBuilder)
  builder.sm = SubMaster(sm)
  builder.parked_brightness_percent = 20
  builder.steering_car_params = cp
  builder.settings = {}
  builder.battery = None
  builder.charge_obd = NS(update=lambda *a, **k: None, charge_port=lambda _: None)
  monkeypatch.setattr(pv5_parked_dashcam, 'supported', lambda replay=False: True)
  monkeypatch.setattr(pv5_charge_display, 'charge_hardware_supported', lambda: True)
  charging_case = 'charge' in condition
  if charging_case:
    car.pv5ChargeInputMonoTime = 99_950_000_000
  if condition == 'off':
    builder.parked_brightness_percent = 0
  elif condition == 'other_car':
    cp.carFingerprint = 'OTHER'
  elif condition == 'not_car':
    cp.notCar = True
  elif condition == 'passive':
    cp.passive = True
  elif condition == 'reverse':
    car.gearShifter = 'reverse'
  elif condition == 'resume':
    ack.inferencePaused = False
  elif condition == 'stale':
    builder.sm.logMonoTime['parkedDashcamState'] = 99_750_000_000
  elif condition == 'invalid':
    builder.sm.valid['parkedDashcamState'] = False
  elif condition == 'critical':
    selfdrive.alertStatus = 'critical'
  elif condition == 'ble_charge':
    car.pv5ChargeInputMonoTime = 0
    ble_record = {'version': 1, 'updated': 99.95, 'config_id': 'example', 'state': 'receiving',
                  'candidates': {'charge_port_candidate': 'ac'}, 'field_times': {'charge_port_candidate': 99.9}}
    builder.battery = NS(next_ble_read=100.3, ble_record=ble_record, ble_identity='example')
  elif condition == 'charge_manual':
    builder.settings['ClusterHudBrightness'] = 'NjU='
  elif condition == 'charge_wide':
    builder.sm.alive['wideRoadCameraState'] = True
  elif condition == 'charge_offroad':
    device.started = False
  elif condition == 'charge_stale_device':
    builder.sm.logMonoTime['deviceState'] = 98_900_000_000
  elif condition == 'charge_stale':
    car.pv5ChargeInputMonoTime = 99_500_000_000
  elif condition == 'charge_critical':
    selfdrive.alertStatus = 'critical'
  elif condition == 'charge_no_dashcam':
    builder.parked_brightness_percent = 0
    ack.inferencePaused = False

  source_now = round(now * 1e9)
  charging = builder.charging_display(now, source_now)
  assert charging == (charging_case and condition != 'charge_stale')
  expected = None
  if condition in ('parked', 'charge_stale'):
    expected = [20, .15]
  elif condition in ('can_charge', 'ble_charge', 'charge_no_dashcam'):
    expected = [80, .15]
  assert builder.parked_brightness(now, charging_source_now=source_now if charging else None) == expected
  assert device.screenBrightnessPercent == 5


def test_parked_brightness_survives_oversized_camera_metadata():
  import json
  from hud_protocol import encode_snapshot

  record = {'events': {}, 'cameras': {'jpeg': 'x' * (96 * 1024)}, 'parked_brightness': [10, .2]}
  packet = encode_snapshot(record)
  assert len(packet) <= 96 * 1024
  assert json.loads(packet)['parked_brightness'] == [10, .2]
  assert json.loads(packet)['cameras'] == {}


def test_parked_brightness_lifetime_accounts_for_usb_queueing():
  import json
  from hud_protocol import age_warning_packet, encode_snapshot

  body = encode_snapshot({'sent': 100., 'events': {}, 'parked_brightness': [80, .15]})
  assert json.loads(age_warning_packet(body, 100.03))['parked_brightness'] == [80, .12]
  assert 'parked_brightness' not in json.loads(age_warning_packet(body, 100.15))
  assert 'parked_brightness' not in json.loads(age_warning_packet(body, 99.99))


def test_main_brightness_resolver_preserves_stock_and_honors_warning_hook():
  import ast
  from pathlib import Path
  from cluster_config import normalize_cluster_brightness_percent
  from hud_bsd import WarningBrightness
  source = Path('openpilot/selfdrive/carrot/cluster/main.py').read_text(encoding='utf-8')
  tree = ast.parse(source)
  fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == 'resolved_usb_brightness')
  fn.returns = None
  for arg in fn.args.args + fn.args.kwonlyargs:
    arg.annotation = None
  env = {'normalize_cluster_brightness_percent': normalize_cluster_brightness_percent, 'DEFAULT_USB_BRIGHTNESS': 80}
  exec(compile(ast.Module(body=[fn], type_ignores=[]), '<brightness>', 'exec'), env)
  resolve = env['resolved_usb_brightness']
  live = NS(screen_brightness_percent=lambda: 35)
  assert resolve(40, live, auto_enabled=True) == 40
  assert resolve(0, live, auto_enabled=False) == 0
  policy = WarningBrightness()
  renderer = NS(usb_brightness_setting=lambda state, setting: policy.update(setting, state, (True, False)))
  assert resolve(40, live, auto_enabled=True, renderer=renderer, state=(True, False)) == 100
  assert resolve(40, live, auto_enabled=True, renderer=renderer, state=(False, False)) == 35
  assert resolve(60, live, auto_enabled=True, renderer=renderer, state=(False, False)) == 60


@pytest.mark.parametrize('turn_left,turn_right', [(False, False), (True, False), (False, True), (True, True)])
@pytest.mark.parametrize('bsd_left,bsd_right', [(False, False), (True, False), (False, True), (True, True)])
def test_warning_follows_bsd_without_turn_signal_gate(turn_left, turn_right, bsd_left, bsd_right):
  state = NS(left_signal=turn_left, right_signal=turn_right, left_blindspot=bsd_left, right_blindspot=bsd_right)
  assert warning_sides(state, snapshot(), 10.1) == (bsd_left, bsd_right)


def test_warning_does_not_require_signal_or_onnx_fields():
  assert warning_sides(NS(left_blindspot=True, right_blindspot=False), snapshot(), 10.1) == (True, False)


@pytest.mark.parametrize('left,right', [(False, False), (True, False), (False, True), (True, True)])
@pytest.mark.parametrize('cached_age,build_delay', [(0., .02), (.35, .02), (0., .35)])
def test_live_snapshot_timestamp_keeps_fresh_bsd_and_rejects_stale_data(monkeypatch, left, right,
                                                                     cached_age, build_delay):
  """SubMaster stamps received data inside update(), after packet() starts."""
  import base64
  import json
  from openpilot.cereal import log
  import openpilot.common.jetlink_status as status
  import hud_protocol as protocol
  from hud_bsd import lane_departure_sides

  clock = NS(now=100.)
  event = log.Event.new_message(carState={'leftBlindspot': left, 'rightBlindspot': right, 'canValid': True,
                                         'pv5OemLaneDepartureLeft': left, 'pv5OemLaneDepartureRight': right})
  cp = NS(carFingerprint='KIA_PV5', notCar=False)

  class SubMaster:
    updated = dict.fromkeys(protocol.SERVICES, False)
    updated['carState'] = True
    valid = alive = {'carState': True, 'carParams': True}
    logMonoTime = {'carState': 100_000_000_000}
    recv_time = {}

    def update(self, timeout):
      clock.now += .003
      self.recv_time['carState'] = clock.now - cached_age

    def __getitem__(self, key):
      return {'carState': event.carState, 'carParams': cp}[key]

  builder = object.__new__(protocol.SnapshotBuilder)
  builder.sm = SubMaster()
  builder.next_send, builder.next_params = 0., 200.
  builder.cached, builder.settings = {}, {}
  builder.host_release = builder.nav_map = None
  builder.network = NS(address=lambda: '')

  def camera_previews(snapshot=None):
    clock.now += build_delay
    return {}

  builder.camera_previews = camera_previews
  builder.battery_snapshot = lambda now: None
  monkeypatch.setattr(protocol.time, 'monotonic', lambda: clock.now)
  monkeypatch.setattr(status, 'badge', lambda snapshot=None: None)
  record = json.loads(builder.packet())
  assert record['sent'] >= record['received']['carState']
  assert record['sent'] == clock.now
  assert builder.next_send == pytest.approx(100.1)  # Existing 10 Hz cadence.
  with log.Event.from_bytes(base64.b64decode(record['events']['carState'])) as decoded:
    state = NS(left_blindspot=decoded.carState.leftBlindspot, right_blindspot=decoded.carState.rightBlindspot)
    expected = (left, right) if cached_age + build_delay + .05 <= .3 else (False, False)
    assert warning_sides(state, (10., record), 10.05) == expected
    assert lane_departure_sides((10., record), 10.05) == expected


@pytest.mark.parametrize('change', ['missing', 'stale_snapshot', 'stale_car', 'sum_stale', 'invalid', 'not_alive', 'nan', 'bad_type'])
def test_stale_invalid_or_missing_data_never_keeps_a_red_warning(change):
  state = NS(left_signal=True, right_signal=True, left_blindspot=True, right_blindspot=True)
  stamp, data = snapshot()
  now = 10.1
  if change == 'missing':
    assert warning_sides(state, None, now) == (False, False)
    return
  if change == 'stale_snapshot':
    now = 10.4
  elif change == 'stale_car':
    data['received']['carState'] = 99.6
  elif change == 'sum_stale':
    data['received']['carState'] = 99.75
  elif change == 'invalid':
    data['valid']['carState'] = False
  elif change == 'not_alive':
    data['alive']['carState'] = False
  elif change == 'nan':
    data['sent'] = float('nan')
  elif change == 'bad_type':
    data['sent'] = '100'
  assert warning_sides(state, (stamp, data), now) == (False, False)


@pytest.mark.parametrize('signals', [(False, False), (True, False), (False, True), (True, True)])
def test_two_point_five_hz_at_ten_fps_and_steady_without_same_side_signal(signals):
  from hud_bsd import WarningPulse
  pulse = WarningPulse()
  frames = [pulse.update((True, True), signals, now=i*.1) for i in range(100)]
  for side, signal in enumerate(signals):
    pattern = [255, 255, 0, 0]
    values = [frame[side] for frame in frames]
    assert values == (pattern * 25 if signal else [255] * 100)
    if signal:
      assert sum(value == 255 and (i == 0 or values[i - 1] == 0)
                 for i, value in enumerate(values)) == 25
  assert all(0 <= phase < 4 for phase in pulse.phase)
  # Turn cancellation immediately restores the steady warning, even in off phase.
  assert pulse.update((True, True), (False, False)) == (255, 255)
  assert pulse.update((True, True), signals) == (255, 255)
  assert pulse.update((False, False), signals) == (0, 0)
  assert pulse.update((True, True), signals) == (255, 255)


def test_render_uses_turn_request_not_lamp_phase_and_resets_on_stale(monkeypatch):
  import hud_health as hud
  import hud_protocol
  renderer = object.__new__(hud.HealthRenderer)
  renderer.screen_mode = 0
  state = NS(left_signal=True, right_signal=False, left_blindspot=True, right_blindspot=True)
  current = [snapshot()]
  clock = [10.]
  monkeypatch.setattr(hud_protocol, 'read_snapshot', lambda: current[0])
  monkeypatch.setattr(hud.time, 'monotonic', lambda: clock[0])
  monkeypatch.setattr(hud, '_fresh', lambda *args: {})
  outputs = []
  monkeypatch.setattr(hud.ClusterUiRenderer, 'render', lambda *args: outputs.append(renderer._bsd_alpha))
  # Arrow lamp brightness is deliberately opposite; request state owns flashing.
  for i in range(4):
    clock[0] = 10. + i * .1
    current[0] = snapshot()[0] + i * .1, snapshot()[1]
    renderer.render(state, (False, True))
  assert outputs == [(255, 255), (255, 255), (0, 255), (0, 255)]
  current[0] = None
  renderer.render(state)
  assert outputs[-1] == (0, 0)
  current[0] = clock[0], snapshot()[1]
  renderer.render(state)
  assert outputs[-1] == (255, 255)
  state.left_signal = False
  renderer.render(state)
  assert outputs[-1] == (255, 255)


def test_official_visual_bsd_augments_vehicle_bsd_before_hud_warning():
  from openpilot.selfdrive.carrot.xiaoge.xiaoge_vision import XiaogeVisionResult, apply_xiaoge_vision_result

  car = NS(leftLaneLine=0, rightLaneLine=0, leftBlindspot=True, rightBlindspot=False)
  vision = XiaogeVisionResult(-1, -1, False, 0, False, True, True, 100_000_000_000)
  apply_xiaoge_vision_result(car, vision, 100_100_000_000)
  state = NS(left_signal=False, right_signal=False,
             left_blindspot=car.leftBlindspot, right_blindspot=car.rightBlindspot)
  assert warning_sides(state, snapshot(), 10.1) == (True, True)
  assert car.leftBlindspot is True  # An ONNX clear never erases a native warning.


@pytest.mark.parametrize('oem_left,oem_right', [(False, False), (True, False), (False, True), (True, True)])
@pytest.mark.parametrize('vision_left,vision_right', [(False, False), (True, False), (False, True), (True, True)])
@pytest.mark.parametrize('vision_state', ['missing', 'invalid', 'stale', 'fresh'])
def test_vehicle_or_fresh_local_bsd_survives_usb_hud_snapshot(tmp_path, monkeypatch,
                                                           oem_left, oem_right, vision_left, vision_right, vision_state):
  import base64
  import json
  from openpilot.cereal import log
  from openpilot.selfdrive.carrot.xiaoge.xiaoge_vision import XiaogeVisionResult, apply_xiaoge_vision_result
  import hud_protocol as protocol
  from openpilot.selfdrive.modeld.jetlink.daemon import publish_hud

  event = log.Event.new_message(carState={
    'leftBlindspot': oem_left, 'rightBlindspot': oem_right, 'leftBlinker': False, 'rightBlinker': False,
  })
  vision = (None if vision_state == 'missing' else
            XiaogeVisionResult(-1, -1, False, 0, vision_left, vision_right,
                               vision_state != 'invalid', 100_000_000_000))
  apply_xiaoge_vision_result(event.carState, vision, 102_000_000_000 if vision_state == 'stale' else 100_100_000_000)
  _, record = snapshot()
  record.update(version=1, events={'carState': base64.b64encode(event.to_bytes()).decode()})
  publisher = object.__new__(protocol.Publisher)
  publisher.path, publisher.last_sent = tmp_path / 'hud', 0.
  publisher.media_socket = None
  publisher.path.write_bytes(protocol.HEADER.pack(10.) + protocol.encode_snapshot(record))
  monkeypatch.setattr(protocol.time, 'monotonic', lambda: 10.1)
  packets = []
  client = NS(_next_seq=lambda: 1, t=NS(send=lambda kind, seq, parts: packets.append((kind, b''.join(parts)))))
  publish_hud(client, publisher)
  assert len(packets) == 1 and packets[0][0] == protocol.HUD_MESSAGE
  received = json.loads(packets[0][1])
  with log.Event.from_bytes(base64.b64decode(received['events']['carState'])) as decoded:
    state = NS(left_signal=decoded.carState.leftBlinker, right_signal=decoded.carState.rightBlinker,
               left_blindspot=decoded.carState.leftBlindspot, right_blindspot=decoded.carState.rightBlindspot)
    assert warning_sides(state, (10., received), 10.1) == (
      oem_left or (vision_state == 'fresh' and vision_left), oem_right or (vision_state == 'fresh' and vision_right))
  # No second BSD channel or repeat of the same HUD snapshot.
  publish_hud(client, publisher)
  assert len(packets) == 1


@pytest.mark.parametrize('layout', [0, 1])
@pytest.mark.parametrize('sides', [(True, False), (False, True), (True, True), (False, False)])
@pytest.mark.parametrize('now,alpha', [(10.0, 255), (10.1, 0)])
def test_warning_uses_physical_outer_thirds_and_vehicle_alerts_stay_last(monkeypatch, layout, sides, now, alpha):
  import hud_health as hud

  renderer = object.__new__(hud.HealthRenderer)
  renderer.width, renderer.height, renderer.language, renderer.panel_layout = 1920, 480, 'ko', layout
  renderer.host_health, renderer.host_telemetry_drawn = {'severity': 'ok'}, True
  renderer._bsd_warning, renderer._bsd_alpha = sides, (alpha, alpha)
  calls = []
  monkeypatch.setattr(hud.time, 'monotonic', lambda: now)
  for name in ('rl_push_matrix', 'rl_pop_matrix', 'rl_scalef'):
    monkeypatch.setattr(hud.rl, name, lambda *a: None)
  monkeypatch.setattr(hud.rl, 'rl_draw_render_batch_active', lambda: calls.append(('batch', ())))
  monkeypatch.setattr(hud.rl, 'draw_rectangle_gradient_h', lambda *a: calls.append(('gradient', a)))
  monkeypatch.setattr(hud.rl, 'draw_rectangle', lambda *a: calls.append(('edge', a)))
  monkeypatch.setattr(hud.rl, 'draw_triangle_fan', lambda points, count, color:
                      calls.append(('corner', ([(points[i].x, points[i].y) for i in range(count)], color))))
  monkeypatch.setattr(hud.ClusterUiRenderer, '_draw_alert_overlay', lambda *a: calls.append(('vehicle', ())))
  renderer._draw_alert_overlay(NS(size=3, text1='TAKE OVER', text2=''))
  assert (calls[0][0] == 'batch') == any(sides)
  gradients = [a for kind, a in calls if kind == 'gradient' and a[3] == 480]
  assert [a[:4] for a in gradients] == [rect for rect, active in zip([(0, 0, 640, 480), (1280, 0, 640, 480)], sides, strict=True) if active]
  assert [(a[4].a, a[5].a) for a in gradients] == [alpha for alpha, active in zip([(96, 0), (0, 96)], sides, strict=True) if active]
  sides = tuple(active and alpha > 0 for active in sides)
  edges = [a[:4] for kind, a in calls if kind == 'edge' and a[2] == 24]
  assert edges == [rect for rect, active in zip([(0, 72, 24, 336), (1896, 72, 24, 336)], sides, strict=True) if active]
  rails = [a[:4] for kind, a in calls if kind == 'gradient' and a[3] == 24]
  expected = ([(72, 0, 568, 24), (72, 456, 568, 24)] if sides[0] else [])
  expected += ([(1280, 0, 568, 24), (1280, 456, 568, 24)] if sides[1] else [])
  assert rails == expected
  assert not any(kind == 'edge' and a[3] in (24, 48) for kind, a in calls)
  corners = [a for kind, a in calls if kind == 'corner']
  assert len(corners) == 4 * sum(sides)
  for points, color in corners:
    assert len(points) == 20
    ox, oy = points[0]
    assert (ox, oy) in ((0, 0), (0, 480), (1920, 0), (1920, 480))
    assert color.a in (alpha, int(alpha * .3))
    assert all(0 <= y <= 480 and (0 <= x <= 72 or 1848 <= x <= 1920) for x, y in points)
    # Every triangle has consistent winding and nonzero area; the square
    # physical corner is filled, with no self-overlap within either layer.
    for (ax, ay), (bx, by) in zip(points[1:-1], points[2:], strict=True):
      assert (ax - ox) * (by - oy) - (ay - oy) * (bx - ox) < 0
    cx, cy = (72 if ox == 0 else 1848), (72 if oy == 0 else 408)
    radius = 48 if color.a == alpha else 24
    for x, y in points[2:-1]:
      assert (x - cx) ** 2 + (y - cy) ** 2 == pytest.approx(radius ** 2, abs=.02)
  for kind, a in calls:
    if kind == 'gradient' and a[3] in (24, 48):
      opacity = alpha if a[3] == 24 else int(alpha * .3)
      # Both top and bottom must fade in the correct physical direction,
      # including the halo; the off phase retains only the background gradient.
      assert (a[4].a, a[5].a) == ((opacity, 0) if a[0] < 640 else (0, opacity))
  for kind, rect in calls:
    if kind in ('edge', 'gradient'):
      x, y, w, h = rect[:4]
      assert 0 <= y < y + h <= 480
      assert 0 <= x < x + w <= 640 or 1280 <= x < x + w <= 1920
  assert calls[-1][0] == 'vehicle'


def test_early_bsd_new_packet_is_visual_only_and_uses_remote_age():
  state = NS(left_blindspot=False, right_blindspot=True)
  received, record = snapshot()
  record['pv5_early_bsd_ns'] = [50_000_000, 0]
  assert warning_sides(state, (received, record), received + .04, include_early=True) == (True, True)
  assert warning_sides(state, (received, record), received + .04) == (False, True)
  assert warning_sides(state, (received, record), received + .05, include_early=True) == (False, True)
  for bad in ([True, 0], [65_000_001, 0], None, [50_000_000], ['50000000', 0]):
    record['pv5_early_bsd_ns'] = bad
    assert warning_sides(state, (received, record), received + .04, include_early=True) == (False, True)


def test_early_bsd_packet_lifetime_vehicle_scope_and_size():
  import json

  from hud_protocol import HUD_SNAPSHOT_LIMIT, SnapshotBuilder, encode_snapshot, bsd_remaining_ns

  class Inputs(dict):
    valid = {'carState': True, 'carParams': True}
    alive = {'carState': True}
    logMonoTime = {'carState': 10_000_000_000}

  builder = object.__new__(SnapshotBuilder)
  source = NS(pv5HudBsdLeftUntil=10_060_000_000, pv5HudBsdRightUntil=0, canValid=True, canTimeout=False)
  cp = NS(carFingerprint='KIA_PV5', notCar=False)
  builder.sm = Inputs(carState=source, carParams=cp)
  assert builder.early_bsd(10.02) == (40_000_000, 0)
  assert builder.early_bsd(10.06) is None
  assert builder.early_bsd(9.999) is None
  source.pv5HudBsdLeftUntil += 10_000_000  # Past physical deadline.
  assert builder.early_bsd(10.03) is None
  assert bsd_remaining_ns(NS(canValid=True, canTimeout=False), 10_000_000_000, 10_020_000_000) == (0, 0)
  source.pv5HudBsdLeftUntil = 10_060_000_000
  cp.notCar = True
  assert builder.early_bsd(10.02) is None
  cp.notCar = False
  cp.carFingerprint = 'KIA_EV6'
  assert builder.early_bsd(10.02) is None

  existing_packet = {'events': {}, 'cameras': {'image': 'x' * (HUD_SNAPSHOT_LIMIT - 50)}}
  full = {**existing_packet, 'pv5_early_bsd_ns': (40_000_000, 0)}
  assert json.loads(encode_snapshot(full)) == existing_packet


def test_early_bsd_packet_charges_model_budget_and_builder_wait():
  import json

  from hud_protocol import age_warning_packet

  body = b'{"sent":100.0,"events":{},"pv5_early_bsd_ns":[40000000,20000000]}'
  aged = json.loads(age_warning_packet(body, 100.03))
  assert aged == {'sent': 100.0, 'events': {}, 'pv5_early_bsd_ns': [10_000_000, 0]}
  for stamp in (99.999, 100.04, 100.20):
    assert json.loads(age_warning_packet(body, stamp)) == {'sent': 100.0, 'events': {}}


@pytest.mark.parametrize('side,mask', [((True, False), 1), ((False, True), 2), ((True, True), 3)])
def test_oem_lane_departure_snapshot_is_scoped_and_expiring(side, mask):
  import json

  from hud_bsd import lane_departure_sides
  from hud_protocol import SnapshotBuilder, age_warning_packet, encode_snapshot

  class Inputs(dict):
    valid = {'carState': True, 'carParams': True}
    alive = {'carState': True}
    logMonoTime = {'carState': 99_900_000_000}
    recv_time = {'carState': 99.95}

  builder = object.__new__(SnapshotBuilder)
  car = NS(canValid=True, canTimeout=False, pv5OemLaneDepartureLeft=side[0], pv5OemLaneDepartureRight=side[1])
  cp = NS(carFingerprint='KIA_PV5', notCar=False)
  builder.sm = Inputs(carState=car, carParams=cp)
  assert builder.lane_departure(100.) == (mask, 200_000_000)
  record = {**snapshot()[1], 'pv5_ldw': builder.lane_departure(100.)}
  aged = json.loads(age_warning_packet(encode_snapshot(record), 100.05))
  assert aged['pv5_ldw'] == [mask, 150_000_000]
  assert lane_departure_sides((10., aged), 10.14) == side
  assert lane_departure_sides((10., aged), 10.15) == (False, False)
  for value in (None, [True, 200_000_000], [4, 200_000_000], [mask, True], [mask, 300_000_001]):
    assert lane_departure_sides((10., {**record, 'pv5_ldw': value}), 10.) == (False, False)
  assert lane_departure_sides(snapshot(), 10.) == (False, False)
  assert lane_departure_sides((10., {**record, 'valid': {'carState': False}}), 10.) == (False, False)
  assert builder.lane_departure(100.2) is None
  assert builder.lane_departure(99.94) is None
  cp.carFingerprint = 'KIA_EV6'
  assert builder.lane_departure(100.) is None
  cp.carFingerprint, cp.notCar = 'KIA_PV5', True
  assert builder.lane_departure(100.) is None
  cp.notCar, car.canTimeout = False, True
  assert builder.lane_departure(100.) is None


def test_oem_lane_departure_flash_brightness_and_settings_restore(monkeypatch):
  import hud_health as hud
  import hud_protocol

  renderer = object.__new__(hud.HealthRenderer)
  renderer.screen_mode = 0
  state = NS(left_blindspot=False, right_blindspot=False, left_signal=False, right_signal=False)
  clock = NS(now=10.)
  _, data = snapshot()
  record = {**data, 'pv5_ldw': [1, 250_000_000]}
  current = NS(snapshot=(10., record))
  monkeypatch.setattr(hud_protocol, 'read_snapshot', lambda: current.snapshot)
  monkeypatch.setattr(hud.time, 'monotonic', lambda: clock.now)
  monkeypatch.setattr(hud, '_fresh', lambda *args: {})
  monkeypatch.setattr(hud.ClusterUiRenderer, 'render', lambda *args: None)

  for now, alpha in ((10., 255), (10.1, 255), (10.2, 0), (10.3, 0), (10.4, 255)):
    clock.now = now
    current.snapshot = now, record
    renderer.render(state)
    assert renderer._lane_departure_alpha == (alpha, 0)
    assert renderer.usb_brightness_setting(state, 40) == 100
  clock.now, current.snapshot = 10.65, (10.4, record)
  renderer.render(state)
  assert renderer._lane_departure_alpha == (0, 0)
  assert renderer.usb_brightness_setting(state, 40) == 40
  current.snapshot = (clock.now, record)
  renderer.render(state)
  assert renderer._lane_departure_alpha == (255, 0)
  current.snapshot = (clock.now, data)
  assert renderer.usb_brightness_setting(state, 40) == 40


def test_oem_lane_departure_survives_optional_snapshot_budget(monkeypatch):
  import json

  import hud_protocol

  core = {'version': 1, 'events': {'carState': 'e' * 200}, 'cameras': {},
          'pv5_early_bsd_ns': [10_000_000, 0], 'pv5_ldw': [1, 200_000_000]}
  labels = [{'fixture': 'wide' * 40}, {'fixture': 'recent'}]
  preferred = hud_protocol.encode_snapshot({**core, 'radar_labels': labels[1:]})
  monkeypatch.setattr(hud_protocol, 'HUD_SNAPSHOT_LIMIT', len(preferred))
  combined = {**core, 'cameras': {'jpeg': 'x' * 200}, 'radar_labels': labels}
  assert hud_protocol.encode_snapshot(combined) == preferred
  assert json.loads(preferred)['pv5_ldw'] == [1, 200_000_000]

  # If even the minimal original packet would overflow with LDW, it has
  # lower wire priority than the existing BSD and serialized carState.
  original = {k: v for k, v in core.items() if k != 'pv5_ldw'}
  original_body = hud_protocol.encode_snapshot(dict(original))
  monkeypatch.setattr(hud_protocol, 'HUD_SNAPSHOT_LIMIT', len(original_body))
  assert hud_protocol.encode_snapshot(dict(original)) == original_body
  assert hud_protocol.encode_snapshot(dict(core)) == original_body


@pytest.mark.parametrize('bsd, expected', [((False, False), ('amber', 'amber')),
                                        ((True, False), ('red', 'amber')),
                                        ((False, True), ('amber', 'red')),
                                        ((True, True), ('red', 'red'))])
@pytest.mark.parametrize('status', [0, 2])
def test_oem_lane_departure_draws_same_side_below_red_and_critical(monkeypatch, bsd, expected, status):
  import hud_health as hud

  renderer = object.__new__(hud.HealthRenderer)
  renderer.width, renderer.height, renderer.language = 1920, 480, 'ko'
  renderer.host_health, renderer.host_telemetry_drawn = {'severity': 'ok'}, True
  renderer._bsd_warning, renderer._bsd_alpha = bsd, (0, 0)
  renderer._lane_departure_alpha = (255, 255)
  for name in ('rl_draw_render_batch_active', 'rl_push_matrix', 'rl_pop_matrix', 'rl_scalef',
               'draw_rectangle', 'draw_triangle_fan'):
    monkeypatch.setattr(hud.rl, name, lambda *args: None)
  gradients = []
  monkeypatch.setattr(hud.rl, 'draw_rectangle_gradient_h', lambda *args: gradients.append(args))
  calls = []
  monkeypatch.setattr(hud.ClusterUiRenderer, '_draw_alert_overlay', lambda *args: calls.append(len(gradients)))
  renderer._draw_alert_overlay(NS(status=status, size=3, text1='ALERT', text2=''))
  colors = {'amber': hud.LANE_DEPARTURE_AMBER, 'red': hud.BSD_RED}
  shades = [(args[0], args[4] if args[0] == 0 else args[5]) for args in gradients if args[3] == 480]
  assert [(x, (color.r, color.g, color.b)) for x, color in shades] == [
    (x, colors[color]) for x, color in zip((0, 1280), expected, strict=True) if status != 2 or color == 'red']
  assert calls == [len(gradients)]


@pytest.mark.parametrize('delay,valid,alive,critical,expected', [
  (0., True, True, True, 150_000_000),
  (.04, True, True, True, 110_000_000),
  (.15, True, True, True, 0),
  (0., False, True, True, 0),
  (0., True, False, True, 0),
  (0., True, True, False, 0),
])
def test_critical_oem_ldw_snapshot_budgets_c3_delay(delay, valid, alive, critical, expected):
  import json

  from openpilot.cereal import log
  from openpilot.common.pv5_lane_departure_alert import OEM_LDW_BSD_CRITICAL_ALERT
  from hud_bsd import lane_departure_critical_fresh
  from hud_protocol import SnapshotBuilder, age_warning_packet, encode_snapshot

  class Services(dict):
    logMonoTime = {'selfdriveState': 100_000_000_000}
    recv_time = {'selfdriveState': 100.}

  state = log.SelfdriveState.new_message(alertStatus='critical', alertSize='full',
    alertType=OEM_LDW_BSD_CRITICAL_ALERT if critical else 'stockCritical',
    pv5OemLdwBsdUntil=100_150_000_000)
  builder = object.__new__(SnapshotBuilder)
  builder.sm = Services(selfdriveState=state)
  builder.sm.valid = {'selfdriveState': valid}
  builder.sm.alive = {'selfdriveState': alive}
  sent = 100. + delay
  assert builder.lane_departure_critical(sent) == expected
  snapshot = dict(sent=sent, received=builder.sm.recv_time, valid=builder.sm.valid, alive=builder.sm.alive, events={})
  if expected:
    snapshot['pv5_ldw_critical_ns'] = expected
  wire = encode_snapshot(snapshot)
  sent_to_usb = .012
  received = json.loads(age_warning_packet(wire, sent + sent_to_usb))
  assert received.get('pv5_ldw_critical_ns', 0) == (expected - 12_000_000 if expected else 0)
  assert lane_departure_critical_fresh((10., received), 10.05) is bool(expected)
  assert not lane_departure_critical_fresh((10., received), 10.14)
  assert not lane_departure_critical_fresh((10., received), 9.99)


def test_critical_oem_ldw_expiry_clears_only_the_oem_overlay_and_brightness(monkeypatch):
  from dataclasses import replace

  from cluster_live import standby_state
  from cluster_models import ClusterAlert
  from openpilot.common.pv5_lane_departure_alert import OEM_LDW_BSD_CRITICAL_ALERT
  import hud_health as hud
  import hud_protocol

  renderer = object.__new__(hud.HealthRenderer)
  renderer.screen_mode = 8
  record = {'sent': 100., 'received': {'selfdriveState': 99.99},
            'valid': {'selfdriveState': True}, 'alive': {'selfdriveState': True}, 'pv5_ldw_critical_ns': 140_000_000}
  frame = NS(now=10., snapshot=(10., record))
  monkeypatch.setattr(hud_protocol, 'read_snapshot', lambda: frame.snapshot)
  monkeypatch.setattr(hud.time, 'monotonic', lambda: frame.now)
  monkeypatch.setattr(hud, '_fresh', lambda *args: {})
  rendered = []
  monkeypatch.setattr(hud.ClusterUiRenderer, 'render', lambda self, state, *args: rendered.append(state.alert))
  special = ClusterAlert('TAKE CONTROL', size=3, status=2, alert_type=OEM_LDW_BSD_CRITICAL_ALERT)
  stock = replace(special, alert_type='stockCritical')
  state = replace(standby_state(), alert=special)

  for now, snap, alert, expected, brightness in (
    (10.1, (10., record), special, special, 100),
    (10.14, (10., record), special, None, 40),
    (10.1, (10., {**record, 'pv5_ldw_critical_ns': True}), special, None, 40),
    (10.1, (10., {**record, 'valid': {'selfdriveState': False}}), special, None, 40),
    (10.1, None, special, None, 40),
    (10.1, None, stock, stock, 40),
  ):
    frame.now, frame.snapshot = now, snap
    current = replace(state, alert=alert)
    renderer.render(current)
    assert rendered[-1] == expected
    assert renderer.usb_brightness_setting(current, 40) == brightness
