import sys
from types import SimpleNamespace
from weakref import ref

import pytest

from openpilot import cereal
from openpilot.cereal import car, log
from openpilot.selfdrive.ui.tests.test_pv5_critical_display import load_ui_module, make_ui
from openpilot.system.ui.lib.application import MousePos


class PaintRecorder:
  def __init__(self):
    self.calls = []
    self.enabled = False

  def record(self, name):
    return lambda *args, **kwargs: self.calls.append(name)

  def start(self):
    self.calls.clear()

  def finish(self):
    pass

  def call(self, name, callback, *args, **kwargs):
    return callback(*args, **kwargs)


@pytest.fixture
def layout(monkeypatch):
  paint = PaintRecorder()
  state = make_ui(size='none', status='normal')
  state.started_time = 100.0
  speed = car.CarState.new_message(vEgo=10., vEgoRaw=10., gearShifter='drive', canValid=True)
  state.sm['carState'] = speed
  state.sm['carParams'] = state.CP
  for name in ('carState', 'carParams'):
    state.sm.recv_frame[name] = 11
    state.sm.recv_time[name] = 100.0
    state.sm.updated[name] = True
  state.sm.valid = dict.fromkeys(state.sm, True)
  state.sm.alive = state.sm.valid.copy()
  state.sm.seen = state.sm.valid.copy()
  state.sm.logMonoTime = dict.fromkeys(state.sm, 100_000_000_000)
  for name in ('carrotNavi', 'carrotMan', 'gpsLocationExternal', 'modelV2', 'radarState', 'liveTracks',
               'roadCameraState', 'wideRoadCameraState'):
    state.sm[name] = None
    state.sm.seen[name] = False
    state.sm.valid[name] = False
    state.sm.alive[name] = False
  state.is_metric = True
  state.parked_dashcam_active = False
  clock = SimpleNamespace(now=100.0)
  params = {}
  state.params = SimpleNamespace(get=params.get, get_int=lambda key: params.get(key, 0), put_int_nonblocking=params.__setitem__)
  state.params_memory = state.params
  subscriptions = []

  class MapSubscriber(SimpleNamespace):
    pass

  def submaster(names):
    subscriber = MapSubscriber(seen=dict.fromkeys(names, False), valid=dict.fromkeys(names, False), recv_time={},
                               logMonoTime={}, update=paint.record('map_poll'))
    subscriptions.append((tuple(names), ref(subscriber)))
    return subscriber

  monkeypatch.setattr(cereal, 'messaging', SimpleNamespace(SubMaster=submaster, PubMaster=lambda _: SimpleNamespace(
    send=paint.record('debug'),
  ), new_message=lambda name, **kwargs: SimpleNamespace(uiDebug=SimpleNamespace())), raising=False)

  streams = SimpleNamespace(VISION_STREAM_ROAD=0, VISION_STREAM_WIDE_ROAD=1, VISION_STREAM_DRIVER=2)

  class CameraView:
    def __init__(self, _name, stream_type, **kwargs):
      self.stream_type = stream_type
      self.available_streams = [streams.VISION_STREAM_ROAD, streams.VISION_STREAM_WIDE_ROAD]
      self.client = None
      self._switching = False
      self._click_callback = paint.record('click')

    def _set_placeholder_color(self, _):
      pass

    def switch_stream(self, stream_type):
      self.stream_type = stream_type

    def resume_camera(self):
      paint.calls.append('resume_camera')

    def release_camera(self):
      paint.calls.append('release_camera')

    def hide_event(self):
      paint.calls.append('hide')

    def _render(self, rect):
      paint.calls.append('camera')

  hud = SimpleNamespace(layout_selector_visible=False, clean_layout_visible=False, user_interacting=lambda: False)

  def draw_hud(rect):
    paint.calls.append('hud')
    if hud.layout_selector_visible:
      paint.calls.append('selector')

  def set_clean_layout(clean_layout, *args, **kwargs):
    hud.layout_selector_visible = clean_layout is not None and not alert_get_alert(None, state.sm)
    hud.clean_layout_visible = clean_layout is not None

  hud.render = draw_hud
  hud.set_clean_layout = set_clean_layout
  hud.set_driving_feedback_mode = paint.record('feedback')
  preview = SimpleNamespace(active=False, wide=False, update=lambda *a, **kwargs: None)
  stubs = {
    'openpilot.common.params': SimpleNamespace(UnknownKeyName=KeyError),
    'msgq.visionipc': SimpleNamespace(VisionStreamType=streams),
    'openpilot.selfdrive.ui.ui_state': SimpleNamespace(ui_state=state, UIStatus=SimpleNamespace(DISENGAGED=0, OVERRIDE=1, ENGAGED=2)),
    'openpilot.selfdrive.ui.widgets.pv5_dashboard': SimpleNamespace(render_dashboard=paint.record('dashboard')),
    'openpilot.selfdrive.ui.onroad.driver_preview': SimpleNamespace(DriverPreview=lambda: SimpleNamespace(draw_onroad=paint.record('driver'))),
    'openpilot.selfdrive.ui.onroad.hud_renderer': SimpleNamespace(HudRenderer=lambda: hud),
    'openpilot.selfdrive.ui.onroad.model_renderer': SimpleNamespace(ModelRenderer=lambda: SimpleNamespace(
      render=paint.record('model'), _overlay=SimpleNamespace(release_during_frame=paint.record('release_model')),
    )),
    'openpilot.selfdrive.ui.render_diagnostics': SimpleNamespace(RenderDiagnostics=lambda _: paint),
    'openpilot.selfdrive.ui.overlay_state': SimpleNamespace(OverlayState=lambda: SimpleNamespace(update=paint.record('overlay'))),
    'openpilot.selfdrive.ui.onroad.cameraview': SimpleNamespace(CameraView=CameraView),
    'openpilot.selfdrive.ui.onroad.stopped_fov_preview': SimpleNamespace(StoppedFovPreview=lambda: preview),
  }
  for name, stub in stubs.items():
    monkeypatch.setitem(sys.modules, name, stub)

  alerts = load_ui_module(monkeypatch, 'openpilot.selfdrive.ui.onroad.alert_renderer', 'onroad/alert_renderer.py')
  alert_get_alert = alerts.AlertRenderer.get_alert
  # Keep real alert selection while observing its place in the road view draw order.
  monkeypatch.setattr(alerts, 'AlertRenderer', lambda: SimpleNamespace(
    get_alert=lambda sm: alert_get_alert(None, sm),
    render=lambda _: paint.calls.append('alert') if alert_get_alert(None, state.sm) else None,
  ))
  nav = load_ui_module(monkeypatch, 'openpilot.selfdrive.ui.onroad.pv5_navigation_view', 'onroad/pv5_navigation_view.py')
  real_nav_render = nav.Pv5NavigationView.render
  def render_map(self, *args):
    paint.calls.append('map')
    return real_nav_render(self, *args)
  monkeypatch.setattr(nav.Pv5NavigationView, 'render', render_map)
  monkeypatch.setattr(nav.Pv5NavigationView, '_text', staticmethod(paint.record('map_label')))
  monkeypatch.setattr(nav, 'gui_app', SimpleNamespace(font=lambda _: None))
  driving = load_ui_module(monkeypatch, 'openpilot.selfdrive.ui.onroad.pv5_driving_view', 'onroad/pv5_driving_view.py')
  road = load_ui_module(monkeypatch, 'openpilot.selfdrive.ui.onroad.pv5_summary_road', 'onroad/pv5_summary_road.py')
  real_road_render = road.Pv5RoadView.render
  road_instances = []
  road_rects = []
  class TracedRoadView(road.Pv5RoadView):
    def __init__(self):
      super().__init__()
      road_instances.append(ref(self))

    def render(self, rect, ui, now, compact=False):
      paint.calls.append('road_compact' if compact else 'road')
      road_rects.append((rect, compact))
      return real_road_render(self, rect, ui, now, compact=compact)

  monkeypatch.setattr(road, 'Pv5RoadView', TracedRoadView)
  monkeypatch.setattr(road, 'draw_text_ui_style', paint.record('road_label'))
  monkeypatch.setattr(driving, 'layout_label', paint.record('trip_label'))
  module = load_ui_module(monkeypatch, '_pv5_driving_layout_integration', 'onroad/augmented_road_view.py')
  monkeypatch.setattr(module, 'time', SimpleNamespace(monotonic=lambda: clock.now))
  monkeypatch.setattr(module, 'gui_app', SimpleNamespace(is_recording=lambda: False, font=lambda _: None))
  monkeypatch.setattr(module, 'TICI', True)
  monkeypatch.setattr(module, 'HARDWARE', SimpleNamespace(get_device_type=lambda: 'tizi'))
  monkeypatch.setattr(module.rl, 'begin_scissor_mode', paint.record('clip'))
  monkeypatch.setattr(module.rl, 'end_scissor_mode', paint.record('unclip'))
  monkeypatch.setattr(module.rl, 'draw_rectangle_rec', paint.record('rectangle'))
  monkeypatch.setattr(module.rl, 'draw_rectangle_rounded', paint.record('rounded'))
  monkeypatch.setattr(module.rl, 'draw_rectangle_rounded_lines_ex', paint.record('rounded_border'))
  monkeypatch.setattr(module.rl, 'draw_line_ex', paint.record('road_line'))
  monkeypatch.setattr(module.rl, 'draw_circle_v', paint.record('road_dot'))
  monkeypatch.setattr(module.rl, 'measure_text_ex', lambda font, text, size, spacing: module.rl.Vector2(len(text) * size, size))
  monkeypatch.setattr(module.AugmentedRoadView, '_update_calibration', paint.record('calibration'))
  monkeypatch.setattr(module.AugmentedRoadView, '_switch_stream_if_needed', paint.record('stream_check'))
  monkeypatch.setattr(module.AugmentedRoadView, '_draw_border_carrot', paint.record('border'))
  view = module.AugmentedRoadView()
  draw_summary = view._pv5_layout.draw_summary
  def render_summary(*args):
    paint.calls.append('summary')
    return draw_summary(*args)
  monkeypatch.setattr(view._pv5_layout, 'draw_summary', render_summary)
  rect = module.rl.Rectangle(0., 0., 2160., 1080.)
  return SimpleNamespace(module=module, state=state, clock=clock, calls=paint.calls, view=view, rect=rect, preview=preview,
                         subscriptions=subscriptions, map_services=nav.MAP_SERVICES, road_instances=road_instances,
                         road_rects=road_rects,
                         params=params)


def sample(layout, *, time=100., speed=10., raw_speed=None, gear='drive', standstill=False):
  layout.clock.now = time
  state = layout.state.sm
  state['carState'].vEgo = speed
  state['carState'].vEgoRaw = speed if raw_speed is None else raw_speed
  state['carState'].gearShifter = gear
  state['carState'].standstill = standstill
  state.recv_time['carState'] = time
  state.logMonoTime['carState'] = round((time - .001) * 1e9)


def tap_view(layout, selection):
  view = layout.view
  box = view._pv5_layout._button_rect(view._content_rect, selection)
  point = MousePos(box.x + box.width / 2, box.y + box.height / 2)
  view._handle_mouse_press(point)
  view._handle_mouse_release(point)


def test_unreadable_session_params_retry_without_interrupting_camera(layout, monkeypatch):
  class DamagedParams:
    @property
    def notCar(self):
      raise ValueError('invalid field')

  layout.state.sm.seen['carParams'] = False
  layout.params['CarParams'] = b'session'
  monkeypatch.setattr(layout.module.messaging, 'log_from_bytes', lambda *_: DamagedParams(), raising=False)
  layout.view._render(layout.rect)
  assert 'camera' in layout.calls and 'selector' not in layout.calls
  layout.state.sm.seen['carParams'] = True
  layout.view._render(layout.rect)
  assert 'selector' in layout.calls


def test_map_memory_failure_preserves_alerts_and_rate_limits_recovery(layout, monkeypatch):
  nav = sys.modules['openpilot.selfdrive.ui.onroad.pv5_navigation_view'].Pv5NavigationView
  attempts, released = [], []
  labels = []

  def render_map(self, *_):
    attempts.append(layout.clock.now)
    if len(attempts) <= 2:
      raise MemoryError()

  monkeypatch.setattr(nav, 'render', render_map)
  monkeypatch.setattr(nav, 'deactivate', lambda self: released.append(layout.clock.now))
  monkeypatch.setattr(layout.module, 'layout_label', lambda text, *args: labels.append(text))

  view = layout.view
  view._render(layout.rect)
  tap_view(layout, layout.module.DrivingView.MAP)
  alert = layout.state.sm['selfdriveState']
  alert.alertSize = 'small'
  alert.alertStatus = 'userPrompt'
  view._render(layout.rect)
  assert view._pv5_nav is None
  assert released == [100.]
  assert labels == ['지도 표시 준비 중']
  assert layout.calls.index('rectangle') < layout.calls.index('hud') < layout.calls.index('alert')

  alert.alertSize = 'none'
  sample(layout, time=100.1)
  view._render(layout.rect)
  assert attempts == [100.]
  assert 'selector' in layout.calls

  retry = 100. + layout.module.MAP_RETRY_SECONDS
  sample(layout, time=retry)
  view._render(layout.rect)
  assert attempts == released == [100., retry]
  assert view._pv5_nav is None

  tap_view(layout, layout.module.DrivingView.CAMERA)
  view._render(layout.rect)
  assert 'camera' in layout.calls
  tap_view(layout, layout.module.DrivingView.MAP)
  view._render(layout.rect)
  assert attempts == [100., retry, retry]  # Leaving the map resets the retry deadline.
  assert view._pv5_nav is not None


def test_camera_map_and_automatic_stop_summary(layout):
  view = layout.view
  view._render(layout.rect)
  assert 'camera' in layout.calls and 'selector' in layout.calls
  tap_view(layout, layout.module.DrivingView.MAP)
  view._render(layout.rect)
  assert 'map' in layout.calls and 'camera' not in layout.calls and 'model' not in layout.calls

  # The cluster may round creeping speed to zero. Even a stuck standstill flag
  # must not override a nonzero raw wheel-speed estimate.
  sample(layout, time=100.1, speed=.03, raw_speed=.02, standstill=True)
  view._render(layout.rect)
  assert 'map' in layout.calls and 'summary' not in layout.calls

  sample(layout, time=100.2, speed=0., standstill=True)
  view._render(layout.rect)
  assert 'map' in layout.calls
  sample(layout, time=100.6, speed=0., standstill=True)
  view._render(layout.rect)
  assert 'summary' in layout.calls

  sample(layout, time=100.7, speed=.2)
  view._render(layout.rect)
  assert 'map' in layout.calls and 'summary' not in layout.calls

  sample(layout, time=100.8, speed=0., gear='park')
  view._render(layout.rect)
  assert 'summary' in layout.calls
  tap_view(layout, layout.module.DrivingView.CAMERA)
  sample(layout, time=100.9, speed=2.)
  view._render(layout.rect)
  assert 'camera' in layout.calls and 'summary' not in layout.calls


def test_confirmed_parked_dashcam_releases_summary_and_retains_alerts(layout):
  view, modes = layout.view, layout.module.DrivingView
  view._render(layout.rect)
  tap_view(layout, modes.MAP)
  sample(layout, time=100.1, speed=0., gear='park')
  view._render(layout.rect)
  assert 'summary' in layout.calls and 'road_compact' in layout.calls
  assert layout.road_instances[-1]() is not None

  layout.state.parked_dashcam_active = True
  alert = layout.state.sm['selfdriveState']
  alert.alertSize = 'small'
  alert.alertStatus = 'userPrompt'
  view._render(layout.rect)
  assert {'camera', 'summary', 'road_compact', 'road', 'map', 'model'}.isdisjoint(layout.calls)
  assert 'alert' in layout.calls
  assert layout.road_instances[-1]() is None

  layout.state.parked_dashcam_active = False
  sample(layout, time=100.2, speed=2.)
  view._render(layout.rect)
  assert 'map' in layout.calls and 'summary' not in layout.calls


def test_layers_allocate_only_while_active_and_resume_after_stop(layout):
  view, modes = layout.view, layout.module.DrivingView
  view._render(layout.rect)
  assert 'model' in layout.calls
  assert not layout.road_instances and not layout.subscriptions

  tap_view(layout, modes.ROAD)
  view._render(layout.rect)
  assert 'road' in layout.calls and 'release_camera' in layout.calls
  assert {'camera', 'model', 'map', 'road_compact'}.isdisjoint(layout.calls)
  assert len(layout.road_instances) == 1 and not layout.subscriptions
  first_road = layout.road_instances[0]

  sample(layout, gear='park', speed=0.)
  view._render(layout.rect)
  assert 'road_compact' in layout.calls and 'road' not in layout.calls
  assert len(layout.road_instances) == 1 and first_road() is not None

  sample(layout, time=100.1)
  view._render(layout.rect)
  assert 'road' in layout.calls and 'road_compact' not in layout.calls
  tap_view(layout, modes.MAP)
  view._render(layout.rect)
  assert 'map' in layout.calls and 'map_poll' in layout.calls
  assert first_road() is None
  [(names, subscriber)] = layout.subscriptions
  assert tuple(layout.map_services) == names and subscriber() is not None

  sample(layout, time=100.2, gear='park', speed=0.)
  view._render(layout.rect)
  assert 'road_compact' in layout.calls and 'map_poll' not in layout.calls
  assert subscriber() is None

  sample(layout, time=100.3)
  view._render(layout.rect)
  assert 'map' in layout.calls and 'map_poll' in layout.calls
  assert len(layout.subscriptions) == 2 and layout.subscriptions[1][1]() is not None
  tap_view(layout, modes.CAMERA)
  view._render(layout.rect)
  assert 'camera' in layout.calls and 'model' in layout.calls
  assert {'road', 'road_compact', 'map', 'map_poll'}.isdisjoint(layout.calls)
  assert layout.subscriptions[1][1]() is None
  tap_view(layout, modes.MAP)
  view._render(layout.rect)
  subscriber = layout.subscriptions[-1][1]
  assert subscriber() is not None
  view.hide_event()
  assert subscriber() is None and 'hide' in layout.calls
  assert layout.params['Pv5CommaDrivingView'] == modes.MAP


def test_road_scene_and_compact_summary_clear_the_bottom_controls(layout):
  view = layout.view
  view._render(layout.rect)
  tap_view(layout, layout.module.DrivingView.ROAD)
  view._render(layout.rect)
  full, compact = layout.road_rects[-1]
  button = view._pv5_layout._button_rect(view._content_rect, layout.module.DrivingView.ROAD)
  assert not compact
  assert full.y + full.height < button.y

  sample(layout, time=100.25, gear='park', speed=0.)
  view._render(layout.rect)
  summary, compact = layout.road_rects[-1]
  assert compact
  assert summary.y + summary.height < button.y

  sample(layout, time=100.5, speed=1.)
  view._render(layout.rect)
  restored, compact = layout.road_rects[-1]
  assert not compact
  assert (restored.x, restored.y, restored.width, restored.height) == (full.x, full.y, full.width, full.height)


def test_road_view_uses_fresh_model_geometry_from_shared_subscription(layout):
  view, sm = layout.view, layout.state.sm
  model = log.ModelDataV2.new_message()
  model.position.x = [0., 10., 30.]
  model.position.y = [0., .5, 1.]
  sm['modelV2'] = model
  sm.seen['modelV2'] = sm.alive['modelV2'] = sm.valid['modelV2'] = True
  sm.recv_frame['modelV2'] = layout.state.started_frame + 1
  sm.recv_time['modelV2'] = 100.
  sm.logMonoTime['modelV2'] = 99_999_000_000
  view._render(layout.rect)
  tap_view(layout, layout.module.DrivingView.ROAD)
  view._render(layout.rect)
  assert layout.calls.count('road_line') == 2
  assert not layout.subscriptions

  sample(layout, time=100.6)
  # A replayed sample can arrive now even though its camera timestamp is old.
  sm.recv_time['modelV2'] = 100.6
  view._render(layout.rect)
  assert 'road_line' not in layout.calls and 'road_label' in layout.calls


def test_selector_requires_release_on_same_button_and_leaves_other_taps_alone(layout):
  view = layout.view
  view._render(layout.rect)
  box = view._pv5_layout._button_rect(view._content_rect, layout.module.DrivingView.MAP)
  inside, outside = MousePos(box.x + box.width / 2, box.y + box.height / 2), MousePos(80, 500)
  view._handle_mouse_press(inside)
  view._handle_mouse_release(outside)
  assert 'click' not in layout.calls
  view._render(layout.rect)
  assert 'camera' in layout.calls
  view._handle_mouse_press(outside)
  view._handle_mouse_release(outside)
  assert 'click' in layout.calls


@pytest.mark.parametrize('bad_input', ['invalid', 'dead', 'old_session', 'stale_receipt', 'stale_source'])
def test_missing_or_stale_park_cannot_force_summary(layout, bad_input):
  sample(layout, gear='park', speed=0.)
  sm = layout.state.sm
  if bad_input == 'invalid':
    sm.valid['carState'] = False
  elif bad_input == 'dead':
    sm.alive['carState'] = False
  elif bad_input == 'old_session':
    sm.recv_frame['carState'] = layout.state.started_frame - 1
  elif bad_input == 'stale_receipt':
    sm.recv_time['carState'] -= 1.
  else:
    sm.logMonoTime['carState'] -= 1_000_000_000
  layout.view._render(layout.rect)
  assert 'camera' in layout.calls and 'summary' not in layout.calls


@pytest.mark.parametrize('gear,page', [('drive', 'camera'), ('drive', 'road'), ('drive', 'map'), ('park', 'summary')])
def test_alert_layers_after_view_hud_and_selector_until_clear(layout, gear, page):
  sample(layout, gear=gear, speed=10. if gear == 'drive' else 0.)
  if page in ('road', 'map'):
    layout.view._render(layout.rect)
    tap_view(layout, layout.module.DrivingView[page.upper()])
  alert = layout.state.sm['selfdriveState']
  alert.alertSize = 'small'
  alert.alertStatus = 'userPrompt'
  layout.view._render(layout.rect)
  assert layout.calls.index(page) < layout.calls.index('hud') < layout.calls.index('alert')
  if 'selector' in layout.calls:
    assert layout.calls.index('selector') < layout.calls.index('alert')
  alert.alertStatus = 'critical'
  alert.alertSize = 'full'
  layout.view._render(layout.rect)
  assert layout.calls.index(page) < layout.calls.index('alert')
  alert.alertStatus = 'normal'
  alert.alertSize = 'none'
  layout.view._render(layout.rect)
  assert page in layout.calls and 'alert' not in layout.calls


@pytest.mark.parametrize('show_camera', [False, True])
def test_connected_jetson_keeps_map_summary_and_alerts(layout, show_camera):
  view = layout.view
  view.set_cluster_hud_connected(True, show_camera=show_camera)
  view._render(layout.rect)
  assert ('camera' in layout.calls) == show_camera
  assert ('model' in layout.calls) == show_camera
  assert 'selector' in layout.calls
  if not show_camera:
    assert 'rectangle' in layout.calls
  tap_view(layout, layout.module.DrivingView.MAP)
  view._render(layout.rect)
  assert 'map' in layout.calls and 'camera' not in layout.calls

  sample(layout, gear='park', speed=0.)
  alert = layout.state.sm['selfdriveState']
  alert.alertStatus = 'critical'
  alert.alertSize = 'full'
  layout.view._render(layout.rect)
  assert layout.calls.index('summary') < layout.calls.index('alert')
  assert 'camera' not in layout.calls
  alert.alertStatus = 'normal'
  alert.alertSize = 'none'
  layout.view._render(layout.rect)
  assert 'summary' in layout.calls and 'selector' in layout.calls and 'alert' not in layout.calls


@pytest.mark.parametrize('gear', ['park', 'drive'])
@pytest.mark.parametrize('can_valid,can_timeout', [(False, False), (True, True)])
def test_fresh_can_fault_cannot_force_summary(layout, gear, can_valid, can_timeout):
  state = layout.state.sm['carState']
  state.canValid = can_valid
  state.canTimeout = can_timeout
  for now in (100.1, 100.6):
    sample(layout, time=now, gear=gear, speed=0., standstill=True)
    layout.view._render(layout.rect)
    assert 'camera' in layout.calls and 'summary' not in layout.calls


def test_summary_trip_uses_fresh_drive_distance_and_does_not_accumulate_duplicates(layout):
  view, state, sm = layout.view, layout.state, layout.state.sm
  sample(layout, time=110., gear='park', speed=0.)
  sm['selfdriveState'].distanceTraveled = 120.
  view._render(layout.rect)
  assert view._pv5_layout.stats == (None, 10, None)

  sm.recv_time['selfdriveState'] = 110.
  sm.logMonoTime['selfdriveState'] = 109_999_000_000
  view._render(layout.rect)
  assert 'summary' in layout.calls
  assert view._pv5_layout.stats == (120., 10, 12.)
  view._render(layout.rect)
  assert view._pv5_layout.stats == (120., 10, 12.)

  # A new drive session resets both the accumulator and prior view selection.
  state.started_frame = 12
  state.started_time = 110.
  sm.recv_frame.update(dict.fromkeys(('carState', 'selfdriveState', 'carParams'), 12))
  sm['selfdriveState'].distanceTraveled = 0.
  view._render(layout.rect)
  assert view._pv5_layout.stats == (0., 0, None)


@pytest.mark.parametrize('fingerprint,not_car', [('OTHER', False), ('KIA_PV5', True)])
def test_other_car_and_not_car_keep_the_camera_and_overlays(layout, fingerprint, not_car):
  layout.state.CP.carFingerprint = fingerprint
  layout.state.CP.notCar = not_car
  layout.view._render(layout.rect)
  assert layout.calls.index('camera') < layout.calls.index('model') < layout.calls.index('hud')
  assert 'selector' not in layout.calls


def test_stopped_fov_preview_overrides_a_selected_map(layout):
  layout.view._render(layout.rect)
  tap_view(layout, layout.module.DrivingView.MAP)
  layout.preview.active = layout.preview.wide = True
  layout.view.set_cluster_hud_connected(True)
  layout.view._render(layout.rect)
  assert 'camera' in layout.calls
  assert layout.view.stream_type == layout.module.WIDE_CAM
  assert 'hud' in layout.calls
  assert {'selector', 'model', 'map', 'summary'}.isdisjoint(layout.calls)


@pytest.mark.parametrize('gear,blocking,age,summary', [
  ('park', True, 0.0, True),
  ('park', True, 0.3, False),
  ('park', False, 0.0, False),
  ('drive', True, 0.0, False),
])
def test_fov_preview_yields_only_to_fresh_park_transition_summary(layout, gear, blocking, age, summary):
  layout.preview.active = layout.preview.wide = True
  sample(layout, speed=0., gear=gear, standstill=True)
  layout.view._render(layout.rect)
  sample(layout, time=100.4, speed=0., gear=gear, standstill=True)
  sm = layout.state.sm
  sm['selfdriveState'].parkedDashcamBlocking = blocking
  sm.recv_time['selfdriveState'] = layout.clock.now - age
  sm.logMonoTime['selfdriveState'] = round((sm.recv_time['selfdriveState'] - .001) * 1e9)
  layout.view._render(layout.rect)
  assert ('summary' in layout.calls) is summary
  assert ('camera' in layout.calls) is not summary
