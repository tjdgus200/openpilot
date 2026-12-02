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
                                       'stale', 'invalid', 'critical'])
def test_snapshot_parked_brightness_only_for_confirmed_active_dashcam(monkeypatch, condition):
  from hud_protocol import SnapshotBuilder
  from openpilot.common import pv5_parked_dashcam

  now = 100.0
  car = NS(gearShifter='park', standstill=True, canValid=True, canTimeout=False,
           vEgo=0.0, vEgoRaw=0.0, wheelSpeeds=NS(fl=0., fr=0., rl=0., rr=0.),
           gasPressed=False, stockAeb=False, cruiseState=NS(enabled=False))
  control = NS(enabled=False, latActive=False, longActive=False)
  selfdrive = NS(parkedDashcamRequested=True, enabled=False, active=False, state='disabled', alertStatus='normal')
  ack = NS(inferencePaused=True)
  cp = NS(carFingerprint='KIA_PV5', notCar=False, passive=False)
  sm = {'carState': car, 'carControl': control, 'selfdriveState': selfdrive, 'parkedDashcamState': ack}

  class SubMaster(dict):
    logMonoTime = dict.fromkeys(sm, 99_900_000_000)
    valid = dict.fromkeys(sm, True)

  builder = object.__new__(SnapshotBuilder)
  builder.sm = SubMaster(sm)
  builder.parked_brightness_percent = 20
  builder.steering_car_params = cp
  monkeypatch.setattr(pv5_parked_dashcam, 'supported', lambda replay=False: True)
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

  assert builder.parked_brightness(now) == ([20, .15] if condition == 'parked' else None)


def test_parked_brightness_survives_oversized_camera_metadata():
  import json
  from hud_protocol import encode_snapshot

  record = {'events': {}, 'cameras': {'jpeg': 'x' * (96 * 1024)}, 'parked_brightness': [10, .2]}
  packet = encode_snapshot(record)
  assert len(packet) <= 96 * 1024
  assert json.loads(packet)['parked_brightness'] == [10, .2]
  assert json.loads(packet)['cameras'] == {}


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

  clock = NS(now=100.)
  event = log.Event.new_message(carState={'leftBlindspot': left, 'rightBlindspot': right})

  class SubMaster:
    updated = dict.fromkeys(protocol.SERVICES, False)
    updated['carState'] = True
    valid = alive = {'carState': True}
    logMonoTime = {'carState': 100_000_000_000}
    recv_time = {}

    def update(self, timeout):
      clock.now += .003
      self.recv_time['carState'] = clock.now - cached_age

    def __getitem__(self, key):
      assert key == 'carState'
      return event.carState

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

  from hud_protocol import age_early_bsd_packet

  body = b'{"sent":100.0,"events":{},"pv5_early_bsd_ns":[40000000,20000000]}'
  aged = json.loads(age_early_bsd_packet(body, 100.03))
  assert aged == {'sent': 100.0, 'events': {}, 'pv5_early_bsd_ns': [10_000_000, 0]}
  for stamp in (99.999, 100.04, 100.20):
    assert json.loads(age_early_bsd_packet(body, stamp)) == {'sent': 100.0, 'events': {}}
