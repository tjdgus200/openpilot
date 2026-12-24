import sys
import time
from types import SimpleNamespace
from weakref import ref

import pytest

from openpilot import cereal
from openpilot.cereal import car, log
from openpilot.selfdrive.ui.dm_preview import preview_rect
from openpilot.selfdrive.ui.tests.test_pv5_critical_display import load_ui_module, make_ui, rgba
from openpilot.system.ui.lib import application
from openpilot.system.ui.lib.application import GuiApplication, MousePos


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
    state.sm.logMonoTime[name] = 0
    state.sm.seen[name] = False
    state.sm.valid[name] = False
    state.sm.alive[name] = False
  state.is_metric = True
  state.parked_dashcam_active = False
  clock = SimpleNamespace(now=100.0)
  params = {'UsbGpuNavModel': True}
  state.params = SimpleNamespace(get=params.get, get_int=lambda key: params.get(key, 0), put_int_nonblocking=params.__setitem__)
  state.params_memory = state.params
  subscriptions = []
  camera_rects = []
  missing_streams = set()
  hud_rects = []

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
      self._stream_type = stream_type
      self.available_streams = [streams.VISION_STREAM_ROAD, streams.VISION_STREAM_WIDE_ROAD]
      self.client = None
      self._switching = False
      self._click_callback = paint.record('click')
      self.rect = None

    def _touch_valid(self):
      return True

    def _set_placeholder_color(self, _):
      pass

    @property
    def stream_type(self):
      return self._stream_type

    def switch_stream(self, stream_type):
      self._stream_type = stream_type

    def resume_camera(self):
      paint.calls.append('resume_camera')

    def release_camera(self):
      paint.calls.append('release_camera')

    def hide_event(self):
      paint.calls.append('hide')

    def _render(self, rect, *, fit_frame=False, frame_time=None):
      if self.stream_type in missing_streams:
        return False
      paint.calls.append('camera')
      camera_rects.append((rect, self.stream_type, fit_frame))
      return True

  hud = SimpleNamespace(layout_selector_visible=False, clean_layout_visible=False, user_interacting=lambda: False)

  def draw_hud(rect):
    paint.calls.append('hud')
    hud_rects.append(rect)
    if hud.pv5_touch_handler is not None and module.gui_app.mouse_events:
      hud.pv5_touch_handler(rect, None, hud.layout_selector_visible, clock.now)
    if hud.layout_selector_visible and (hud.clean_layout.selector_pinned or hud.clean_layout.menu_open(clock.now)):
      paint.calls.append('selector')

  def set_clean_layout(clean_layout, *args, **kwargs):
    if clean_layout is None and getattr(hud, 'clean_layout', None) is not None:
      hud.clean_layout.close_selector()
    hud.clean_layout = clean_layout
    hud.layout_selector_visible = clean_layout is not None and not alert_get_alert(None, state.sm)
    hud.clean_layout_visible = clean_layout is not None
    if clean_layout is not None and not hud.layout_selector_visible:
      clean_layout.close_selector()

  hud.render = draw_hud
  hud.set_clean_layout = set_clean_layout
  hud.set_driving_feedback_mode = paint.record('feedback')
  preview = SimpleNamespace(active=False, wide=False, update=lambda *a, **kwargs: None)
  stubs = {
    'openpilot.common.params': SimpleNamespace(UnknownKeyName=KeyError, Params=object),
    'msgq.visionipc': SimpleNamespace(VisionStreamType=streams),
    'openpilot.selfdrive.ui.ui_state': SimpleNamespace(ui_state=state, device=SimpleNamespace(awake=True), UIStatus=SimpleNamespace(DISENGAGED=0, OVERRIDE=1, ENGAGED=2)),
    'openpilot.selfdrive.ui.widgets.pv5_dashboard': SimpleNamespace(render_dashboard=paint.record('dashboard')),
    'openpilot.selfdrive.ui.onroad.driver_preview': SimpleNamespace(DriverPreview=lambda: driver),
    'openpilot.selfdrive.ui.onroad.hud_renderer': SimpleNamespace(HudRenderer=lambda: hud),
    'openpilot.selfdrive.ui.onroad.model_renderer': SimpleNamespace(ModelRenderer=lambda: SimpleNamespace(
      render=paint.record('model'), _overlay=SimpleNamespace(release_during_frame=paint.record('release_model')),
    )),
    'openpilot.selfdrive.ui.render_diagnostics': SimpleNamespace(RenderDiagnostics=lambda _: paint),
    'openpilot.selfdrive.ui.overlay_state': SimpleNamespace(OverlayState=lambda: SimpleNamespace(update=paint.record('overlay'))),
    'openpilot.selfdrive.ui.onroad.cameraview': SimpleNamespace(CameraView=CameraView),
    'openpilot.selfdrive.ui.onroad.stopped_fov_preview': SimpleNamespace(StoppedFovPreview=lambda: preview),
  }
  driver = SimpleNamespace(draw_onroad=paint.record('driver'))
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
  hud_road = load_ui_module(monkeypatch, 'openpilot.selfdrive.ui.onroad.pv5_hud_road', 'onroad/pv5_hud_road.py')
  monkeypatch.setattr(hud_road, 'draw_text_ui_style', paint.record('road_label'))
  monkeypatch.setattr(hud_road.rl, 'rl', SimpleNamespace(DrawTriangleStrip=paint.record('road_strip')))
  real_road_render = road.Pv5RoadView.render
  road_instances = []
  road_rects = []
  class TracedRoadView(road.Pv5RoadView):
    def __init__(self):
      super().__init__()
      road_instances.append(ref(self))

    def render(self, rect, ui, now, compact=False, target_fps=None):
      paint.calls.append('road_compact' if compact else 'road')
      road_rects.append((rect, compact))
      return real_road_render(self, rect, ui, now, compact=compact, target_fps=target_fps)

  monkeypatch.setattr(road, 'Pv5RoadView', TracedRoadView)
  monkeypatch.setattr(road, 'draw_text_ui_style', paint.record('road_label'))
  monkeypatch.setattr(driving, 'layout_label', paint.record('trip_label'))
  module = load_ui_module(monkeypatch, '_pv5_driving_layout_integration', 'onroad/augmented_road_view.py')
  monkeypatch.setattr(module, 'time', SimpleNamespace(monotonic=lambda: clock.now))
  monkeypatch.setattr(module, 'gui_app', SimpleNamespace(is_recording=lambda: False, font=lambda _: None,
                                                          request_render_fps=lambda fps: max(20, fps), mouse_events=[]))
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
  view.rect = rect
  return SimpleNamespace(module=module, state=state, clock=clock, calls=paint.calls, view=view, rect=rect, preview=preview,
                         subscriptions=subscriptions, map_services=nav.MAP_SERVICES, road_instances=road_instances,
                         road_rects=road_rects, camera_rects=camera_rects, hud_rects=hud_rects,
                         params=params, driving=driving, hud=hud, driver=driver, missing_streams=missing_streams)


def test_park_telemetry_view_releases_camera_and_draws_alert_on_top(layout):
  layout.view._render(layout.rect)
  assert 'camera' in layout.calls
  layout.calls.clear()
  layout.state.park_telemetry_only = True
  layout.state.sm['selfdriveState'].alertSize = 'small'
  layout.state.sm['selfdriveState'].alertText1 = 'Test notice'
  layout.view._render(layout.rect)
  assert 'release_camera' in layout.calls and 'trip_label' in layout.calls and 'alert' in layout.calls
  assert not {'hud', 'camera', 'road', 'driver_state', 'map_poll'} & set(layout.calls)
  layout.calls.clear()
  layout.state.park_telemetry_only = False
  layout.view._render(layout.rect)
  assert 'camera' in layout.calls


@pytest.mark.parametrize('hour,expected', [(0, '12:05 AM'), (1, '1:05 AM'), (11, '11:05 AM'),
                                           (12, '12:05 PM'), (13, '1:05 PM'), (23, '11:05 PM')])
def test_bottom_bar_clock_12_hour_boundaries(layout, hour, expected):
  local_time = time.struct_time((2026, 12, 1, hour, 5, 0, 1, 335, -1))
  assert layout.driving.format_pv5_clock(local_time) == expected


@pytest.mark.parametrize('page,setting,gear,warning,parked_dashcam,expected', [
  ('INFO_BAR', True, 'drive', '', False, (True, True)),
  ('INFO_BAR', False, 'drive', '', False, (True, False)),
  ('INFO_BAR', True, 'park', '', False, (True, True)),
  ('INFO_BAR', True, 'drive', 'Take control', False, (False, False)),
  ('INFO_BAR', True, 'drive', '', True, (False, False)),
  ('CAMERA', True, 'drive', '', False, (True, True)),
  ('CAMERA', True, 'park', '', False, (False, False)),
  ('MAP', True, 'drive', '', False, (True, True)),
])
def test_model_nav_input_preview_follows_pv5_badge(layout, monkeypatch, page, setting, gear,
                                                             warning, parked_dashcam, expected):
  display = sys.modules['openpilot.selfdrive.ui.onroad.pv5_model_nav_display']
  status_reads, settings, image_reads = [], [], []
  layout.params[display.PREVIEW_PARAM] = setting
  layout.params[layout.driving.LAYOUT_PARAM] = int(getattr(layout.driving.DrivingView, page))
  layout.state.sm['carState'].gearShifter = gear
  ss = layout.state.sm['selfdriveState']
  ss.alertText1, ss.alertSize = warning, 'small' if warning else 'none'
  layout.state.parked_dashcam_active = parked_dashcam
  def get(key):
    if key == display.PREVIEW_PARAM:
      settings.append(key)
    return layout.params.get(key)
  monkeypatch.setattr(layout.state.params, 'get', get)
  monkeypatch.setattr(display, 'read_status', lambda *, now_ns: status_reads.append(now_ns) or {
    'updated_ns': now_ns, 'expires_ns': now_ns + 750_000_000, 'map_expires_ns': now_ns + 500_000_000,
    'map_state': 'ready', 'preview': True, 'map_image_ns': now_ns,
    'navigation_state': 'command', 'command': 15, 'distance_m': 100.,
  })
  monkeypatch.setattr(display, 'read_preview', lambda status, *, now_ns: image_reads.append(now_ns))
  monkeypatch.setattr(display, 'layout_label', lambda title, *a, **k: layout.calls.append(title))

  layout.view._render(layout.rect)
  show_status, show_map = expected
  assert bool(status_reads) == show_status
  assert bool(image_reads) == show_map
  assert len(settings) == int(show_status)
  shown_status = layout.view._pv5_layout.model_nav_labels
  assert shown_status == (('좌회전 100m', '지도 입력 있음') if show_status else None)
  assert ('모델 지도 입력' in layout.calls) == show_map
  if show_map:
    assert layout.calls.index('모델 지도 입력') < layout.calls.index('hud')
  if warning:
    assert 'alert' in layout.calls


@pytest.mark.parametrize('page', ['INFO_BAR', 'CAMERA', 'MAP', 'ROAD', 'SPLIT', 'DUAL_CAMERA'])
def test_model_nav_badge_and_card_primary_touch(layout, monkeypatch, page):
  display = sys.modules['openpilot.selfdrive.ui.onroad.pv5_model_nav_display']
  monkeypatch.setattr(display, 'read_status', lambda **kwargs: None)
  monkeypatch.setattr(display, 'layout_label', lambda *args: None)
  monkeypatch.setattr(layout.state.params, 'put_bool_nonblocking', layout.params.__setitem__, raising=False)
  layout.params[layout.driving.LAYOUT_PARAM] = int(getattr(layout.driving.DrivingView, page))
  layout.params[display.PREVIEW_PARAM] = False
  view = layout.view
  view._click_callback = lambda: pytest.fail('navigation touch leaked to canvas')
  view._render(layout.rect)
  nav = view._pv5_model_nav
  badge = layout.driving.nav_badge_rect(view._content_rect)

  def touch(box, dx=0, edge=False):
    x, y = box.x + box.width / 2, box.y + box.height / 2
    if edge:
      x = box.x + box.width - 1
    events = layout.module.gui_app.mouse_events
    for pressed in (True, False):
      point = layout.module.rl.Vector2(x if pressed else x + dx, y)
      events.append(SimpleNamespace(slot=0, pos=point, left_pressed=pressed, left_released=not pressed,
                                    left_down=pressed, t=layout.clock.now))
    view._render(layout.rect)
    events.clear()
    view._render(layout.rect)

  touch(badge, 4, edge=True)
  assert not layout.params[display.PREVIEW_PARAM]
  touch(badge, 48)
  assert not layout.params[display.PREVIEW_PARAM] and nav.card is None
  touch(badge)
  assert layout.params[display.PREVIEW_PARAM] and nav.card is not None
  width = nav.card.width
  touch(nav.card, 4, edge=True)
  assert not nav.expanded
  touch(nav.card)
  assert nav.card.width == pytest.approx(view._content_rect.width / 2) and nav.card.width > width
  touch(nav.card)
  assert nav.card.width == pytest.approx(width)
  touch(badge)
  assert not layout.params[display.PREVIEW_PARAM] and nav.card is None


def test_model_nav_map_upload_once_and_recover_after_source_expiry(layout, monkeypatch):
  display = sys.modules['openpilot.selfdrive.ui.onroad.pv5_model_nav_display']
  layout.params[display.PREVIEW_PARAM] = True
  sample = {
    'updated_ns': 100_000_000_000, 'expires_ns': 100_750_000_000, 'map_expires_ns': 100_300_000_000,
    'map_state': 'ready', 'preview': True, 'map_image_ns': 99_990_000_000,
    'navigation_state': 'zero', 'command': None, 'distance_m': None,
  }
  pixels = bytes([0, 255] * 32768)
  status_reads, image_reads, uploads, unloaded, draws, labels = [], [], [], [], [], []
  texture = SimpleNamespace(id=1)
  monkeypatch.setattr(display, 'read_status', lambda *, now_ns: status_reads.append(now_ns) or sample)
  monkeypatch.setattr(display, 'read_preview', lambda status, *, now_ns: image_reads.append(now_ns) or pixels)
  monkeypatch.setattr(display.rl, 'load_texture_from_image', lambda image: uploads.append(
    bytes(display.rl.ffi.buffer(image.data, len(pixels)))) or texture)
  monkeypatch.setattr(display.rl, 'set_texture_filter', lambda *a: None)
  monkeypatch.setattr(display.rl, 'update_texture', lambda texture, pointer: uploads.append(
    bytes(display.rl.ffi.buffer(pointer, len(pixels)))))
  monkeypatch.setattr(display.rl, 'unload_texture', unloaded.append)
  monkeypatch.setattr(display.rl, 'draw_texture_pro', lambda *args: draws.append(args))
  monkeypatch.setattr(display, 'layout_label', lambda title, *a: labels.append(title))
  preview = layout.view._pv5_model_nav
  assert preview.update(100., 1, 99., visible=True, preview_allowed=True) == ('안내 없음', '지도 입력 있음')
  preview.render(layout.rect, 264., None)
  assert uploads == [pixels]
  _, source, dest, *_ = draws[-1]
  assert (source.width, source.height) == (256, 256)
  assert dest.x > layout.rect.width / 2 and dest.x + dest.width <= layout.rect.width
  assert dest.y > 96 and dest.y + dest.height < layout.rect.height - 264.
  preview.update(100.25, 1, 99., visible=True, preview_allowed=True)
  assert len(image_reads) == len(uploads) == 1 and not unloaded
  assert preview.update(100.31, 1, 99., visible=True, preview_allowed=True) == ('안내 없음', '지도 입력 없음')
  assert len(status_reads) == 3
  for now in (100.32, 100.36, 100.49):
    assert preview.update(now, 1, 99., visible=True, preview_allowed=True) == ('안내 없음', '지도 입력 없음')
  preview.render(layout.rect, 264., None)
  assert len(status_reads) == 3 and len(image_reads) == 1
  assert not unloaded and len(draws) == 2
  assert labels[-1] == '직전 모델 지도'
  sample = dict(sample, updated_ns=100_500_000_000, expires_ns=101_250_000_000,
                map_image_ns=100_500_000_000, map_expires_ns=101_000_000_000)
  assert preview.update(100.51, 1, 99., visible=True, preview_allowed=True) == ('안내 없음', '지도 입력 있음')
  preview.render(layout.rect, 264., None)
  assert len(status_reads) == 4
  assert len(image_reads) == len(uploads) == 2
  assert len(draws) == 3 and labels[-1] == '모델 지도 입력'


@pytest.fixture
def model_nav_preview(layout, monkeypatch):
  display = sys.modules['openpilot.selfdrive.ui.onroad.pv5_model_nav_display']
  layout.params[display.PREVIEW_PARAM] = True
  events = SimpleNamespace(reads=[], draws=[], labels=[], uploads=[], unloaded=[])
  feed = SimpleNamespace(status={
    'updated_ns': 100_000_000_000, 'expires_ns': 100_750_000_000,
    'map_expires_ns': 100_200_000_000, 'map_state': 'ready', 'preview': True,
    'map_image_ns': 99_990_000_000, 'navigation_state': 'zero', 'command': None, 'distance_m': None,
  }, pixels=bytes([19]) * (256 * 256))

  def read_pixels(*args, **kwargs):
    events.reads.append(feed.pixels)
    return feed.pixels

  def upload(texture, data):
    texture.pixels = bytes(display.rl.ffi.buffer(data, 256 * 256))
    events.uploads.append(texture.pixels)

  def load(image):
    texture = SimpleNamespace(id=1)
    upload(texture, image.data)
    return texture

  monkeypatch.setattr(display, 'read_status', lambda *, now_ns: feed.status)
  monkeypatch.setattr(display, 'read_preview', read_pixels)
  monkeypatch.setattr(display.rl, 'load_texture_from_image', load)
  monkeypatch.setattr(display.rl, 'set_texture_filter', lambda *a: None)
  monkeypatch.setattr(display.rl, 'update_texture', upload)
  monkeypatch.setattr(display.rl, 'unload_texture', events.unloaded.append)
  monkeypatch.setattr(display.rl, 'draw_texture_pro', lambda texture, *a: events.draws.append(texture.pixels))
  monkeypatch.setattr(display, 'layout_label', lambda title, *a: events.labels.append(title))
  preview = layout.view._pv5_model_nav

  def draw(now, *, session=1, session_start=99., visible=True, preview_allowed=True):
    result = preview.update(now, session, session_start, visible=visible, preview_allowed=preview_allowed)
    preview.render(layout.rect, 264., None)
    return result

  return feed, events, draw, display.PREVIEW_PARAM


@pytest.mark.parametrize(('source_expiry_ns', 'clear_at'), [
  (100_125_000_000, 100.625),  # Source deadline precedes previous ready status expiry.
  (100_400_000_000, 100.750),  # Previous ready status expires first.
])
def test_model_nav_retains_only_one_bounded_previous_map_across_blank_publications(
    model_nav_preview, source_expiry_ns, clear_at):
  feed, events, draw, _ = model_nav_preview
  feed.status['map_expires_ns'] = source_expiry_ns
  assert draw(100.) == ('안내 없음', '지도 입력 있음')
  ready = feed.status
  original_pixels = feed.pixels
  for now, stamp_ns in ((100.25, 100_250_000_000), (100.50, 100_500_000_000)):
    feed.status = dict(ready, updated_ns=stamp_ns, expires_ns=stamp_ns + 750_000_000,
                       map_image_ns=stamp_ns, map_expires_ns=stamp_ns + 500_000_000,
                       map_state='blank', preview=False)
    assert draw(now) == ('안내 없음', '지도 빈 입력')
    assert events.labels[-1] == '직전 모델 지도'
  assert draw(clear_at - .01) == ('안내 없음', '지도 빈 입력')
  assert events.draws == [original_pixels] * 4
  assert events.reads == events.uploads == [original_pixels]
  assert not events.unloaded

  assert draw(clear_at) == ('안내 없음', '지도 빈 입력')
  assert len(events.unloaded) == 1 and len(events.draws) == 4
  assert events.labels[-2:] == ['모델 지도 입력', '표시할 지도 없음']
  assert draw(100.80) == ('안내 없음', '지도 빈 입력')
  assert len(events.unloaded) == 1 and len(events.draws) == 4

  feed.status = dict(ready, updated_ns=100_990_000_000, expires_ns=101_740_000_000,
                     map_image_ns=100_980_000_000, map_expires_ns=101_480_000_000)
  feed.pixels = bytes([27]) * (256 * 256)
  assert draw(101.10) == ('안내 없음', '지도 입력 있음')
  assert events.uploads == [original_pixels, feed.pixels]
  assert events.draws[-1] == feed.pixels and events.labels[-1] == '모델 지도 입력'


@pytest.mark.parametrize('interrupt', ['unknown', 'expired', 'no_payload', 'short_payload', 'preview_off',
                                       'session', 'hidden', 'warning'])
def test_model_nav_gap_retention_clears_on_invalid_or_hidden_preview(model_nav_preview, layout, interrupt):
  feed, events, draw, setting = model_nav_preview
  draw(100.)
  ready = feed.status
  feed.status = dict(ready, updated_ns=100_190_000_000, expires_ns=100_940_000_000,
                     map_image_ns=100_190_000_000, map_expires_ns=100_690_000_000,
                     map_state='blank', preview=False)
  assert draw(100.25) == ('안내 없음', '지도 빈 입력')
  assert events.labels[-1] == '직전 모델 지도'
  kwargs = {}
  if interrupt == 'unknown':
    feed.status = None
  elif interrupt == 'expired':
    feed.status = dict(feed.status, expires_ns=100_500_000_000, map_expires_ns=100_500_000_000)
  elif interrupt in ('no_payload', 'short_payload'):
    feed.status = dict(ready, updated_ns=100_490_000_000, expires_ns=101_240_000_000,
                       map_image_ns=100_490_000_000, map_expires_ns=100_990_000_000)
    feed.pixels = None if interrupt == 'no_payload' else bytes(256 * 256 - 1)
  elif interrupt == 'preview_off':
    layout.params[setting] = False
  elif interrupt == 'session':
    kwargs.update(session=2, session_start=100.40)
  elif interrupt == 'hidden':
    kwargs['visible'] = False
  else:
    kwargs['preview_allowed'] = False
  events.labels.clear()

  draw(100.50, **kwargs)
  assert len(events.unloaded) == 1 and len(events.draws) == 2
  assert '직전 모델 지도' not in events.labels
  if interrupt in ('unknown', 'expired', 'session'):
    assert events.labels[-1] == 'NOO 입력 확인 불가'
  elif interrupt in ('no_payload', 'short_payload'):
    assert events.labels[-1] == '미리보기 대기'
  else:
    assert not events.labels


def test_model_nav_refreshes_expiring_snapshot_before_regular_poll(layout, monkeypatch):
  display = sys.modules['openpilot.selfdrive.ui.onroad.pv5_model_nav_display']
  layout.params[display.PREVIEW_PARAM] = True
  first = {
    'updated_ns': 100_000_000_000, 'expires_ns': 100_750_000_000, 'map_expires_ns': 100_300_000_000,
    'map_state': 'ready', 'preview': True, 'map_image_ns': 99_990_000_000,
    'navigation_state': 'zero', 'command': None, 'distance_m': None,
  }
  second = dict(first, updated_ns=100_270_000_000, expires_ns=101_020_000_000,
                map_image_ns=100_200_000_000, map_expires_ns=100_700_000_000)
  status_reads, image_reads, unloaded = [], [], []

  def read_status(*, now_ns):
    status_reads.append(now_ns)
    return second if now_ns >= second['updated_ns'] else first

  monkeypatch.setattr(display, 'read_status', read_status)
  monkeypatch.setattr(display, 'read_preview', lambda status, *, now_ns: image_reads.append(status['map_image_ns'])
                      or bytes([255] * 65536))
  monkeypatch.setattr(display.rl, 'load_texture_from_image', lambda image: SimpleNamespace(id=1))
  monkeypatch.setattr(display.rl, 'set_texture_filter', lambda *a: None)
  monkeypatch.setattr(display.rl, 'update_texture', lambda *a: None)
  monkeypatch.setattr(display.rl, 'unload_texture', unloaded.append)
  preview = layout.view._pv5_model_nav
  for now in (100., 100.25, 100.28, 100.31, 100.32):
    assert preview.update(now, 1, 99., visible=True, preview_allowed=True) == ('안내 없음', '지도 입력 있음')
  assert len(status_reads) == 3
  assert image_reads == [first['map_image_ns'], second['map_image_ns']]
  assert not unloaded


@pytest.mark.parametrize('second_pixels', ['valid', 'missing', 'mismatched'])
def test_model_nav_draws_new_image_on_first_status_observation_after_early_refresh(layout, monkeypatch, second_pixels):
  display = sys.modules['openpilot.selfdrive.ui.onroad.pv5_model_nav_display']
  layout.params[display.PREVIEW_PARAM] = True
  first = {
    'updated_ns': 99_750_000_000, 'expires_ns': 100_500_000_000, 'map_expires_ns': 100_200_000_000,
    'map_state': 'ready', 'preview': True, 'map_image_ns': 99_700_000_000,
    'navigation_state': 'zero', 'command': None, 'distance_m': None,
  }
  second = dict(first, updated_ns=100_005_000_000, expires_ns=100_755_000_000,
                map_image_ns=99_990_000_000, map_expires_ns=100_490_000_000)
  third = dict(first, updated_ns=100_260_000_000, expires_ns=101_010_000_000,
               map_image_ns=100_250_000_000, map_expires_ns=100_750_000_000)
  first_id, second_id, third_id = (sample['map_image_ns'] for sample in (first, second, third))
  pixel_count = 256 * 256
  payloads = {first_id: bytes([11]) * pixel_count, second_id: bytes([22]) * pixel_count,
              third_id: bytes([33]) * pixel_count}
  if second_pixels == 'missing':
    payloads[second_id] = None
  elif second_pixels == 'mismatched':
    payloads[second_id] = bytes([22]) * (pixel_count - 1)
  status_reads, image_reads, uploads, draws, labels = [], [], [], [], []

  def read_status(*, now_ns):
    status_reads.append(now_ns)
    return next(sample for sample in (third, second, first) if sample['updated_ns'] <= now_ns)

  def read_preview(status, *, now_ns):
    image_id = status['map_image_ns']
    image_reads.append(image_id)
    return payloads[image_id]

  def load_texture(image):
    texture = SimpleNamespace(id=1)
    update_texture(texture, image.data)
    return texture

  def update_texture(texture, pointer):
    texture.pixels = bytes(display.rl.ffi.buffer(pointer, pixel_count))
    uploads.append(texture.pixels)

  monkeypatch.setattr(display, 'read_status', read_status)
  monkeypatch.setattr(display, 'read_preview', read_preview)
  monkeypatch.setattr(display.rl, 'load_texture_from_image', load_texture)
  monkeypatch.setattr(display.rl, 'set_texture_filter', lambda *a: None)
  monkeypatch.setattr(display.rl, 'update_texture', update_texture)
  monkeypatch.setattr(display.rl, 'unload_texture', lambda *a: None)
  monkeypatch.setattr(display.rl, 'draw_texture_pro', lambda texture, *args: draws.append(texture.pixels))
  monkeypatch.setattr(display, 'layout_label', lambda title, *a: labels.append(title))
  preview = layout.view._pv5_model_nav

  for now in (100., 100.20, 100.21, 100.22, 100.24):
    assert preview.update(now, 1, 99., visible=True, preview_allowed=True) == ('안내 없음', '지도 입력 있음')
  assert len(status_reads) == 2
  assert image_reads == [first_id, second_id]
  preview.render(layout.rect, 264., None)
  if second_pixels == 'valid':
    assert draws == [payloads[second_id]]
  else:
    assert not draws
    assert labels[-1] == '미리보기 대기'

  labels.clear()
  preview.update(100.27, 1, 99., visible=True, preview_allowed=True)
  preview.render(layout.rect, 264., None)
  assert draws[-1:] == [payloads[third_id]]
  assert labels == ['모델 지도 입력']

  for now in (100.28, 100.29, 100.53):
    preview.update(now, 1, 99., visible=True, preview_allowed=True)
  assert len(status_reads) == 4
  assert image_reads == [first_id, second_id, third_id]
  expected_uploads = [payloads[first_id]]
  if second_pixels == 'valid':
    expected_uploads.append(payloads[second_id])
  assert uploads == expected_uploads + [payloads[third_id]]


def test_model_nav_status_distinguishes_unknown_and_zero_input(layout, monkeypatch):
  display = sys.modules['openpilot.selfdrive.ui.onroad.pv5_model_nav_display']
  layout.params[display.PREVIEW_PARAM] = True
  sample = {
    'updated_ns': 100_000_000_000, 'expires_ns': 100_750_000_000, 'map_expires_ns': 100_750_000_000,
    'map_state': 'blank', 'preview': False, 'map_image_ns': 99_990_000_000,
    'navigation_state': 'zero', 'command': None, 'distance_m': None,
  }
  monkeypatch.setattr(display, 'read_status', lambda *, now_ns: sample)
  monkeypatch.setattr(display, 'read_preview', lambda *a, **k: pytest.fail('blank or expired image must not be read'))
  labels = []
  monkeypatch.setattr(display, 'layout_label', lambda title, *a: labels.append(title))
  preview = layout.view._pv5_model_nav
  assert preview.update(100., 1, 99., visible=True, preview_allowed=True) == ('안내 없음', '지도 빈 입력')
  preview.render(layout.rect, 264., None)
  assert labels == ['모델 지도 입력', '표시할 지도 없음']
  assert preview.update(100.75, 1, 99., visible=True, preview_allowed=True) == ('안내 확인 불가', '지도 확인 불가')
  layout.params[display.PREVIEW_PARAM] = False
  preview.update(101., 1, 99., visible=True, preview_allowed=True)
  assert not preview.preview_visible and preview._texture is None


@pytest.fixture
def device_health(layout):
  sm = layout.state.sm
  sm['deviceState'] = SimpleNamespace(cpuUsagePercent=[0, 100], memoryUsagePercent=79, cpuTempC=[70, 74])
  for field in ('seen', 'valid', 'alive'):
    getattr(sm, field)['deviceState'] = True
  sm.recv_frame['deviceState'] = 9
  sm.recv_time['deviceState'] = 100.0
  sm.logMonoTime['deviceState'] = 100_000_000_000
  return layout.driving.CommaHealth(), sm


def test_bottom_bar_health_thresholds_and_core_aggregation(device_health):
  health, sm = device_health
  device = sm['deviceState']
  levels = [([0, 100], 79, [70, 74], ('50%', '79%', '74°C')),
            ([70, 90], 80, [70, 75], ('80%', '80%', '75°C')),
            ([80, 100], 90, [70, 90], ('90%', '90%', '90°C'))]
  colors = []
  for cpu, mem, chip, expected in levels:
    device.cpuUsagePercent, device.memoryUsagePercent, device.cpuTempC = cpu, mem, chip
    sm.recv_frame['deviceState'] += 1
    readings = health.sample(sm, 100.0)
    assert tuple(text for text, _ in readings) == expected
    colors.append([rgba(color)[:3] for _, color in readings])
  assert all(r >= 235 and g >= 235 and b >= 235 for r, g, b in colors[0])
  assert all(r >= 235 and 180 <= g < 235 and b < 140 for r, g, b in colors[1])
  assert all(r >= 235 and g < 120 and b < 140 for r, g, b in colors[2])


@pytest.mark.parametrize('fault', ['unseen', 'invalid', 'dead', 'stale_receipt', 'stale_source', 'future_source'])
def test_bottom_bar_health_invalidates_cached_readings(device_health, fault):
  health, sm = device_health
  assert [text for text, _ in health.sample(sm, 100.0)] == ['50%', '79%', '74°C']
  if fault in ('unseen', 'invalid', 'dead'):
    field = {'unseen': 'seen', 'invalid': 'valid', 'dead': 'alive'}[fault]
    getattr(sm, field)['deviceState'] = False
  elif fault == 'stale_receipt':
    sm.recv_time['deviceState'] -= 2.0
  else:
    sm.logMonoTime['deviceState'] += -2_000_000_000 if fault == 'stale_source' else 1_000_000
  readings = health.sample(sm, 100.0)
  assert len(readings) == 3 and all('--' in text for text, _ in readings)


def test_bottom_bar_health_handles_missing_sensors_independently(device_health):
  health, sm = device_health
  device = sm['deviceState']
  device.cpuUsagePercent = []
  device.cpuTempC = [float('nan'), 91.0, float('inf')]
  readings = health.sample(sm, 100.0)
  assert [text for text, _ in readings] == ['--', '79%', '91°C']
  assert rgba(readings[0][1]) == (155, 160, 165, 255)


@pytest.mark.parametrize('openpilot_long,lat_active,lat_state,long_active,override,stock_enabled,stamp,expected', [
  (True, True, 'active', True, False, True, 0, ('COMMA', 'COMMA')),
  (True, True, 'unknown', False, False, True, 0, ('COMMA', 'INACTIVE')),
  (True, False, 'unknown', False, False, True, 99_900_000_000, ('UNKNOWN', 'INACTIVE')),
  (True, False, 'paused', True, False, True, 0, ('PAUSED', 'COMMA')),
  (True, True, 'active', False, True, True, 0, ('COMMA', 'PAUSED')),
  (True, False, 'active', False, True, True, 0, ('UNKNOWN', 'PAUSED')),
  (False, False, 'off', False, False, True, 99_900_000_000, ('INACTIVE', 'STOCK')),
  (False, True, 'active', False, True, False, 99_900_000_000, ('COMMA', 'DRIVER')),
  (False, True, 'active', False, False, True, 0, ('COMMA', 'UNKNOWN')),
  (False, True, 'active', False, False, True, 99_749_000_000, ('COMMA', 'UNKNOWN')),
  (False, True, 'active', False, False, True, 100_010_000_000, ('COMMA', 'UNKNOWN')),
])
def test_a_bar_uses_fresh_ownership_evidence(layout, openpilot_long, lat_active, lat_state, long_active, override,
                                             stock_enabled, stamp, expected):
  cp = SimpleNamespace(openpilotLongitudinalControl=openpilot_long)
  state = car.CarState.new_message(canValid=True, gearShifter='drive', pv5OemCruiseMonoTime=stamp)
  state.cruiseState.enabled = stock_enabled
  control = car.CarControl.new_message(enabled=long_active or override, latActive=lat_active, longActive=long_active,
                                       pv5LateralState=lat_state, cruiseControl={'override': override})
  selfdrive = log.SelfdriveState.new_message(active=control.enabled, enabled=control.enabled)
  status = layout.driving.comma_control_status(state, control, selfdrive, cp, 100.)
  assert tuple(value.name for value in status) == expected
  state.canTimeout = True
  assert tuple(value.name for value in layout.driving.comma_control_status(state, control, selfdrive, cp, 100.)) == ('UNKNOWN', 'UNKNOWN')


@pytest.mark.parametrize('pedal', ['gasPressed', 'brakePressed'])
def test_cruise_status_follows_pedal_override_cancel_and_reengagement(layout, pedal):
  cp = SimpleNamespace(openpilotLongitudinalControl=True)
  state = car.CarState.new_message(canValid=True, gearShifter='drive', carrotCruise=1)
  control = car.CarControl.new_message(enabled=True, latActive=True, longActive=True)
  selfdrive = log.SelfdriveState.new_message(active=True, enabled=True)

  def status():
    return tuple(value.name for value in layout.driving.comma_control_status(state, control, selfdrive, cp, 100.))

  assert status() == ('COMMA', 'COMMA')
  setattr(state, pedal, True)
  assert status() == ('COMMA', 'PAUSED')  # Override/disengage has yet to reach carControl.
  if pedal == 'gasPressed':
    control.longActive = False
    control.cruiseControl.override = True
    assert status() == ('COMMA', 'PAUSED')
    setattr(state, pedal, False)
    assert status() == ('COMMA', 'PAUSED')  # Control still reports override on the first release sample.
    control.cruiseControl.override = False
    control.longActive = True
    assert status() == ('COMMA', 'COMMA')
    setattr(state, pedal, True)  # Also exercise DisengageOnAccelerator.

  selfdrive.active = selfdrive.enabled = False
  assert status() == ('COMMA', 'INACTIVE')  # An earlier active carControl does not hide the cancel.
  setattr(state, pedal, False)
  state.activateCruise = 1
  assert status() == ('COMMA', 'INACTIVE')  # A Carrot reengagement request is not an engagement.
  control.enabled = control.longActive = False
  selfdrive.active = selfdrive.enabled = True
  assert status() == ('COMMA', 'INACTIVE')  # Wait for both producers to confirm.
  control.enabled = control.longActive = True
  assert status() == ('COMMA', 'COMMA')


@pytest.mark.parametrize('openpilot_long,gear,passive,active,blocked,hold,park_brake,ctrl_enabled,long_active,expected', [
  (True, 'drive', False, False, False, False, False, False, False, 'INACTIVE'),
  (True, 'drive', False, False, False, False, False, True, True, 'INACTIVE'),  # Lack of confirmed engagement.
  (True, 'drive', False, True, False, False, False, True, False, 'INACTIVE'),  # Neither request nor override
  (True, 'park', False, True, False, False, False, True, True, 'INACTIVE'),
  (True, 'reverse', False, True, False, False, False, True, True, 'INACTIVE'),
  (True, 'drive', True, True, False, False, False, True, True, 'INACTIVE'),
  (True, 'drive', False, True, True, False, False, True, True, 'INACTIVE'),
  (True, 'drive', False, True, False, True, False, True, True, 'INACTIVE'),
  (True, 'drive', False, True, False, False, True, True, True, 'INACTIVE'),
  (True, 'drive', False, None, False, False, False, True, True, 'UNKNOWN'),  # Stale selfdriveState.
  (False, 'drive', False, None, False, False, False, True, False, 'STOCK'),
  (True, 'drive', False, True, False, False, False, True, True, 'PAUSED'),
])
def test_pedals_do_not_report_comma_pause_without_engagement(layout, openpilot_long, gear, passive, active, blocked, hold,
                                                         park_brake, ctrl_enabled, long_active, expected):
  cp = SimpleNamespace(openpilotLongitudinalControl=openpilot_long, passive=passive)
  state = car.CarState.new_message(canValid=True, gearShifter=gear, gasPressed=True, brakePressed=True, brakeHoldActive=hold,
                                   parkingBrake=park_brake, pv5OemCruiseMonoTime=99_900_000_000)
  state.cruiseState.enabled = True
  control = car.CarControl.new_message(enabled=ctrl_enabled, longActive=long_active)
  selfdrive = None if active is None else log.SelfdriveState.new_message(
    active=active, enabled=ctrl_enabled, parkedDashcamBlocking=blocked,
  )
  _, longitudinal = layout.driving.comma_control_status(state, control, selfdrive, cp, 100.)
  assert longitudinal.name == expected


def test_cruise_pre_enabled_waits_for_the_brake_at_a_stop(layout):
  cp = SimpleNamespace(openpilotLongitudinalControl=True)
  state = car.CarState.new_message(canValid=True, gearShifter='drive', standstill=True, brakePressed=True)
  control = car.CarControl.new_message(enabled=True, longActive=True, pv5LateralState='paused')
  selfdrive = log.SelfdriveState.new_message(enabled=True, state='preEnabled')

  def cruise():
    return layout.driving.comma_control_status(state, control, selfdrive, cp, 100.)[1].name

  assert cruise() == 'PAUSED'
  state.brakePressed = False
  assert cruise() == 'INACTIVE'
  selfdrive.state = 'enabled'
  selfdrive.active = True
  assert cruise() == 'COMMA'


def test_narrow_content_keeps_dm_clear_of_view_selectors(layout):
  driving = layout.driving
  content = driving.rl.Rectangle(30, 30, 1440, 810)
  selector = driving.Pv5DrivingLayout(layout.state.params)
  _, _, dm_width, dm_height = preview_rect(content.x, content.y, content.width, content.height, compact=False)
  dm_x, dm_y, dm_width, dm_height = selector.driver_position(content, dm_width, dm_height)
  for view in driving.DISPLAY_VIEWS:
    button = selector._button_rect(content, view)
    assert dm_x + dm_width <= button.x or dm_y + dm_height <= button.y


@pytest.mark.parametrize('theme', ['dark', 'light'])
@pytest.mark.parametrize('metric', [True, False])
@pytest.mark.parametrize('page,lat,long,stale', [
  ('camera', True, True, False),
  ('road', True, False, False),
  ('split', True, True, False),
  ('dual_camera', True, True, False),
  ('info_bar', True, True, False),
  ('map', False, True, False),
  ('map', True, True, True),
  ('summary', False, False, False),
  ('parked', False, False, False),
])
def test_bottom_bar_draws_in_each_pv5_view(layout, device_health, monkeypatch, page, lat, long, stale, theme, metric):
  health, sm = device_health
  driving, hud = layout.driving, layout.hud
  labels, gradients, chevron, backgrounds, wheels = [], [], [], [], []
  draw_line = driving.rl.draw_line_ex
  draw_rectangle = driving.rl.draw_rectangle_rec
  layout.params['ClusterHudTheme'] = theme
  layout.state.is_metric = metric

  def record_rectangle(rect, color):
    backgrounds.append(((rect.x, rect.y, rect.width, rect.height), rgba(color)))
    draw_rectangle(rect, color)

  def record_line(start, end, thickness, color):
    if rgba(color) == rgba(driving.MUTED):
      chevron.append((start, end, thickness))
    draw_line(start, end, thickness, color)

  def record_label(text, x, y, size, _font, _color=driving.INK, align='center'):
    labels.append((text, x, y, size, align))
    if text == 'CPU':
      layout.calls.append('health')

  monkeypatch.setattr(driving, 'layout_label', record_label)
  monkeypatch.setattr(driving, 'measure_text_cached', lambda _font, text, size: driving.rl.Vector2(len(text) * size * .75, size))
  monkeypatch.setattr(driving.rl, 'draw_rectangle_rec', record_rectangle)
  monkeypatch.setattr(driving.rl, 'draw_rectangle_gradient_v', lambda *args: gradients.append(args))
  monkeypatch.setattr(driving.rl, 'draw_line_ex', record_line)
  if page in ('road', 'map', 'split', 'dual_camera', 'info_bar'):
    layout.view._render(layout.rect)
    tap_view(layout, layout.module.DrivingView[page.upper()])
  if page in ('summary', 'parked'):
    sample(layout, gear='park', speed=0.)
    layout.state.parked_dashcam_active = page == 'parked'

  # Keep actual HUD and bottom-row code, stubbing unrelated HUD and draw resources.
  from openpilot.common.big_model_catalog import model_spec
  digest = model_spec('springbok')['sha256']
  layout.state.jetlink_status_snapshot = (
    {'updated': 99.9, 'state': 'ready', 'peer': {'carrot_host': 'jetson'}, 'sha256': digest},
    {'updated': 99.9, 'active': True, 'sha256': digest, 'live_model': 'springbok'},
  )
  real_hud = load_ui_module(monkeypatch, '_pv5_strip_test_hud', 'onroad/hud_renderer.py')
  monkeypatch.setattr(real_hud, 'charge_source_now_ns', lambda: int(layout.clock.now * 1e9))
  sm['carState'].pv5VehicleVoltageMv = 13876
  sm['carState'].pv5VehicleVoltageMonoTime = 99_900_000_000
  monkeypatch.setattr(driving.rl, 'draw_circle_v', lambda *_: None)
  real_hud.time = SimpleNamespace(localtime=lambda: time.struct_time((2026, 12, 1, 12, 5, 0, 1, 335, -1)), strftime=time.strftime)
  renderer = SimpleNamespace(
    _font_display=None, _comma_health=health, speed=36., set_speed=50., is_cruise_set=True,
    _show_tpms=0, _date_time_minute_key=None, _set_speed_feedback=real_hud.SetSpeedFeedback(),
    _control_feedback=driving.CommaControlFeedback(),
    _driving_feedback=SimpleNamespace(warning=False, sample=lambda *_: SimpleNamespace(steer=.5)),
    _exp_button=SimpleNamespace(set_enabled=lambda *_: None, render=wheels.append),
    _plot_renderer=SimpleNamespace(paint=lambda *_: None),
    _draw_mounting_angle=lambda *_: None, _draw_egpu_badge=lambda *_, **_kw: None,
    _draw_carrot_traffic_light=lambda *_: None, _draw_pv5_nav_advisory=lambda *_: None,
  )
  renderer._refresh_date_time_text = lambda now: real_hud.HudRenderer._refresh_date_time_text(renderer, now)
  sm['carrotMan'] = SimpleNamespace(postedSpeedLimitKph=100, postedSpeedLimitMonoTime=99_900_000_000)
  sm.seen['carrotMan'] = sm.valid['carrotMan'] = sm.alive['carrotMan'] = True
  sm.recv_time['carrotMan'] = 100.0
  lat_state = 'active' if lat else 'paused' if page == 'map' else 'off'
  # The road view sees the brake CAN sample before carControl can reflect the cancel.
  sm['carControl'] = car.CarControl.new_message(enabled=long or page == 'road', latActive=lat, longActive=long or page == 'road',
                                               pv5LateralState=lat_state)
  layout.state.CP.openpilotLongitudinalControl = True
  sm['selfdriveState'].active = sm['selfdriveState'].enabled = long or page == 'road'
  sm['carState'].brakePressed = page == 'road'
  sm['carState'].cruiseState.enabled = True
  sm['carState'].vCruiseCluster = 50.
  sm.seen['carControl'] = sm.valid['carControl'] = sm.alive['carControl'] = True
  sm.recv_frame['carControl'] = 11
  sm.recv_time['carControl'] = 99.6 if stale else 100.0
  sm.logMonoTime['carControl'] = 100_000_000_000
  monkeypatch.setattr(driving.rl, 'draw_ring', lambda *_: None)

  def draw_hud(rect):
    if hud.clean_layout_visible:
      renderer._clean_layout = layout.view._pv5_layout
      renderer._driving_feedback.warning = not hud.layout_selector_visible
      if lat:
        sm['modelV2'] = log.ModelDataV2.new_message()
        sm.seen['modelV2'] = sm.valid['modelV2'] = sm.alive['modelV2'] = True
        sm.recv_frame['modelV2'], sm.recv_time['modelV2'], sm.logMonoTime['modelV2'] = 11, 100., 99_900_000_000
      real_hud.HudRenderer._draw_clean_layout(renderer, rect, layout.clock.now)

  monkeypatch.setattr(hud, 'render', draw_hud)
  labels.clear()
  gradients.clear()
  chevron.clear()
  backgrounds.clear()
  layout.view._render(layout.rect)
  assert any(text == '12:05 PM' for text, *_ in labels)
  texts = [text for text, *_ in labels]
  assert ('Springbock • PV5' in texts) == (lat and page != 'parked')
  assert ('추론 모델' in texts) == (lat and page != 'parked')
  if page == 'parked':
    assert not {'CPU', 'MEM', '칩', '차량 12V', '13.9 V', '젯슨', '제한속도', '100', '62'}.intersection(texts)
    return

  steering = '상태 미확인' if stale else '켜짐' if lat else '일시정지' if lat_state == 'paused' else '꺼짐'
  cruise = '상태 미확인' if stale else '콤마 제어' if long else '일시정지' if page == 'road' else '운전자'
  wheel_color = driving.MUTED if stale else driving.ACCENT if lat else driving.CONTROL_PAUSED_INK if lat_state == 'paused' else driving.MUTED
  assert rgba(renderer._exp_button.pv5_wheel_color) == rgba(wheel_color)
  assert {'CPU', 'MEM', '칩', '50%', '79%', '74°C', '조향', '가감속', '설정 속도', steering, cruise}.issubset(texts)
  assert '제한속도' in texts
  posted_speed = '100' if metric else '62'
  assert (posted_speed in texts) == (page != 'summary')
  assert ('km/h' if metric else 'mph') in texts
  jetson_caption = '추론 중' if lat else '연결됨'
  assert {'젯슨', jetson_caption}.issubset(texts)
  choices = {'카메라', 'HUD 도로', '네이버 지도', '카메라+레이더', '일반각+광각', '정보 바만'}
  assert choices.isdisjoint(texts)
  background = {'split': 'road', 'dual_camera': 'camera', 'info_bar': 'rectangle'}.get(page, page)
  assert layout.calls.index(background) < layout.calls.index('health')
  assert 'selector' not in layout.calls
  content = layout.view._content_rect
  scale = driving.layout_scale(content)
  height = driving.DRIVING_BAR_HEIGHT * scale
  top = content.y + content.height - height
  assert not gradients
  assert ((content.x, top, content.width, height), rgba(driving.DRIVING_BAR_BG)) in backgrounds
  if page == 'info_bar':
    assert ((layout.rect.x, layout.rect.y, layout.rect.width, layout.rect.height), (0, 0, 0, 255)) in backgrounds
  if page in ('road', 'split') and theme == 'dark':
    scene, _ = layout.road_rects[-1]
    assert scene.y + scene.height == pytest.approx(top)
    assert ((scene.x, scene.y, scene.width, scene.height), (0, 0, 0, 255)) in backgrounds
  assert layout.view.alert_renderer.footer_clearance == pytest.approx(height)
  clock_hit = layout.view._pv5_layout._clock_rect(content)
  clock_lines = [(start, end, thickness) for start, end, thickness in chevron
                 if clock_hit.x <= start.x <= clock_hit.x + clock_hit.width
                 and clock_hit.y <= start.y <= clock_hit.y + clock_hit.height]
  assert len(clock_lines) == 2 and all(0 < thickness <= 3 for _, _, thickness in clock_lines)
  for text in ('CPU', 'MEM', '칩', '12:05 PM'):
    _, label_x, label_y, *_ = next(label for label in labels if label[0] == text)
    assert content.x <= label_x <= content.x + content.width / 2 + 90 * scale
    assert label_y == pytest.approx(content.y + 53 * scale)
  assert '차량 12V' not in texts
  voltage_label, = (label for label in labels if label[0] == '13.9 V')
  _, voltage_x, voltage_y, voltage_size, voltage_align = voltage_label
  assert clock_hit.x + 921 * scale < voltage_x < clock_hit.x + driving.DRIVING_HEADER_JETSON_OFFSET * scale
  assert voltage_y == pytest.approx(content.y + 53 * scale)
  assert voltage_size == pytest.approx(35 * scale)
  assert voltage_align == 'center'
  jetson_labels = [label for label in labels if label[0] in ('젯슨', jetson_caption)]
  assert len(jetson_labels) == 2
  jetson_x = clock_hit.x + driving.DRIVING_HEADER_JETSON_OFFSET * scale
  for text, label_x, label_y, *_ in jetson_labels:
    assert jetson_x < label_x < clock_hit.x + driving.DRIVING_HEADER_BASE_WIDTH * scale
    offset_y = (40 if text == '젯슨' else 66) if lat else 53
    assert label_y == pytest.approx(content.y + offset_y * scale)
  if lat:
    model_labels = [label for label in labels if label[0] in ('추론 모델', 'Springbock • PV5')]
    assert len(model_labels) == 2
    for text, label_x, label_y, *_ in model_labels:
      assert max(label[1] for label in jetson_labels) < label_x < driving.nav_badge_rect(content).x
      assert label_y == pytest.approx(content.y + (36 if text == '추론 모델' else 63) * scale)
  for text, fraction, delta_y in (('실제 속도', .032, 65), ('제한속도', .24, 65),
                                 ('조향', .4125, 71), ('가감속', .6595, 71), ('설정 속도', .886, 77)):
    _, label_x, label_y, *_ = next(label for label in labels if label[0] == text)
    assert label_x == pytest.approx(content.x + fraction * content.width)
    assert label_y == pytest.approx(top + delta_y * scale)
  assert wheels[-1].y + wheels[-1].height < content.y + driving.DRIVING_HEADER_HEIGHT * scale
  assert wheels[-1].x > content.x + content.width * .9
  assert wheels[-1].x > clock_hit.x + driving.DRIVING_HEADER_WIDTH * scale

  open_view_menu(layout)
  labels.clear()
  layout.view._render(layout.rect)
  assert choices.issubset(text for text, *_ in labels)

  sm['selfdriveState'].alertStatus = 'critical'
  sm['selfdriveState'].alertSize = 'full'
  labels.clear()
  layout.view._render(layout.rect)
  assert layout.calls.index('health') < layout.calls.index('alert')
  assert choices.isdisjoint(text for text, *_ in labels)

  if page == 'info_bar':
    assert driving.vehicle_voltage_text(SimpleNamespace(), 100_000_000_000) == '--'
    assert driving.vehicle_voltage_text(sm['carState'], 100_549_999_999) == '13.9 V'
    assert driving.vehicle_voltage_text(sm['carState'], 100_550_000_000) == '--'
    assert driving.vehicle_voltage_text(sm['carState'], 99_899_999_999) == '--'
    sm['carState'].pv5VehicleVoltageMonoTime = 99_349_999_999
    sm['carrotMan'].postedSpeedLimitMonoTime = 96_000_000_000
    labels.clear()
    layout.view._render(layout.rect)
    assert (posted_speed, content.x + .24 * content.width) not in [(text, x) for text, x, *_ in labels]
    assert ('--', content.x + .24 * content.width) in [(text, x) for text, x, *_ in labels]
    assert not {'차량 12V', '13.9 V'}.intersection(text for text, *_ in labels)
    assert ('--', voltage_x, voltage_y, voltage_size, voltage_align) in labels


def sample(layout, *, time=100., speed=10., raw_speed=None, gear='drive', standstill=False):
  layout.clock.now = time
  state = layout.state.sm
  state['carState'].vEgo = speed
  state['carState'].vEgoRaw = speed if raw_speed is None else raw_speed
  state['carState'].gearShifter = gear
  state['carState'].standstill = standstill
  state.recv_time['carState'] = time
  state.logMonoTime['carState'] = round((time - .001) * 1e9)


def box_center(box):
  return MousePos(box.x + box.width / 2, box.y + box.height / 2)


def tap(view, point):
  view._handle_mouse_press(point)
  view._handle_mouse_release(point)


def open_view_menu(layout):
  view, selector = layout.view, layout.view._pv5_layout
  tap(view, box_center(selector._clock_rect(view._content_rect)))
  assert selector.menu_open(layout.clock.now)


def tap_view(layout, selection):
  view, selector = layout.view, layout.view._pv5_layout
  if not selector.selector_pinned and not selector.menu_open(layout.clock.now):
    open_view_menu(layout)
  tap(view, box_center(selector._button_rect(view._content_rect, selection, selector.parked)))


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
  open_view_menu(layout)


def test_map_uses_full_driving_content_and_keeps_overlays_above_it(layout, monkeypatch):
  nav = sys.modules['openpilot.selfdrive.ui.onroad.pv5_navigation_view'].Pv5NavigationView
  rects, clips = [], []
  original = nav.render

  def render_map(self, rect, *args):
    rects.append((rect.x, rect.y, rect.width, rect.height))
    return original(self, rect, *args)

  def clip(*rect):
    clips.append(rect)
    layout.calls.append('clip')

  monkeypatch.setattr(nav, 'render', render_map)
  monkeypatch.setattr(layout.module.rl, 'begin_scissor_mode', clip)
  view = layout.view
  rect = layout.module.rl.Rectangle(18, 9, 2160, 1080)
  view._render(rect)
  tap_view(layout, layout.module.DrivingView.MAP)
  alert = layout.state.sm['selfdriveState']
  alert.alertSize = 'small'
  alert.alertStatus = 'userPrompt'
  view._render(rect)

  border = layout.module.UI_BORDER_SIZE
  content = (18 + border, 9 + border, 2160 - 2 * border, 1080 - 2 * border)
  assert rects == [content]
  assert clips[-1] == content
  sequence = ('clip', 'map', 'map_label', 'dashboard', 'hud', 'alert', 'driver', 'unclip', 'border')
  positions = [layout.calls.index(name) for name in sequence]
  assert positions == sorted(positions)
  assert not {'camera', 'model', 'selector'} & set(layout.calls)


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
  assert 'selector' not in layout.calls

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


def test_camera_map_and_park_only_trip_summary(layout):
  view = layout.view
  view._render(layout.rect)
  assert 'camera' in layout.calls and 'selector' not in layout.calls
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
  assert 'map' in layout.calls and 'summary' not in layout.calls

  sample(layout, time=100.7, speed=0., gear='neutral', standstill=True)
  view._render(layout.rect)
  assert 'map' in layout.calls and 'summary' not in layout.calls

  sample(layout, time=100.8, speed=0., gear='park')
  view._render(layout.rect)
  assert 'summary' in layout.calls
  tap_view(layout, layout.module.DrivingView.CAMERA)
  sample(layout, time=100.9, speed=0., gear='drive', standstill=True)
  view._render(layout.rect)
  assert 'camera' in layout.calls and 'summary' not in layout.calls


@pytest.mark.parametrize('gear,dashcam,alert_status', [
  ('drive', False, 'normal'), ('park', False, 'userPrompt'), ('park', True, 'critical'),
])
def test_info_bar_only_keeps_alerts_and_never_opens_background_views(layout, gear, dashcam, alert_status):
  view, modes = layout.view, layout.module.DrivingView
  view._render(layout.rect)
  assert 'camera' in layout.calls and 'model' in layout.calls
  tap_view(layout, modes.INFO_BAR)
  assert layout.params['Pv5CommaDrivingView'] == 5
  layout.preview.active = True  # Even an explicit FOV preview cannot cover the info bar.
  layout.state.parked_dashcam_active = dashcam
  sample(layout, speed=0.0, gear=gear)
  alert = layout.state.sm['selfdriveState']
  if alert_status != 'normal':
    alert.alertSize = 'full' if alert_status == 'critical' else 'small'
    alert.alertStatus = alert_status
  view._render(layout.rect)

  assert {'release_camera', 'release_model', 'rectangle', 'hud'} <= set(layout.calls)
  assert {'camera', 'model', 'overlay', 'summary', 'road_compact', 'map', 'road',
          'driver', 'dashboard', 'border', 'selector'}.isdisjoint(layout.calls)
  assert ('alert' in layout.calls) == (alert_status != 'normal')
  if alert_status != 'normal':
    assert layout.calls.index('hud') < layout.calls.index('alert')
  assert layout.hud.clean_layout_visible
  assert view.alert_renderer.footer_clearance == pytest.approx(layout.driving.driving_bar_height(view._content_rect))
  assert not layout.road_instances and not layout.subscriptions

  alert.alertSize = 'none'
  layout.preview.active = False
  view._render(layout.rect)
  assert 'selector' not in layout.calls
  open_view_menu(layout)
  view._render(layout.rect)
  assert 'selector' in layout.calls
  tap_view(layout, modes.CAMERA)
  layout.state.parked_dashcam_active = False
  sample(layout, gear='drive', speed=2.0)
  view._render(layout.rect)
  assert 'camera' in layout.calls and 'model' in layout.calls


def test_info_bar_only_restores_saved_web_selection_before_camera_renders(layout):
  layout.params[layout.driving.LAYOUT_PARAM] = 5
  layout.view._render(layout.rect)
  assert layout.view._pv5_layout.selected == layout.driving.DrivingView.INFO_BAR
  assert 'hud' in layout.calls and 'camera' not in layout.calls
  assert 'resume_camera' not in layout.calls and 'release_camera' not in layout.calls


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
  content = view._content_rect
  footer_top = content.y + content.height - layout.driving.driving_bar_height(content)
  assert not compact
  assert full.y + full.height == pytest.approx(footer_top)

  sample(layout, time=100.25, gear='park', speed=0.)
  view._render(layout.rect)
  summary, compact = layout.road_rects[-1]
  assert compact
  assert summary.y + summary.height < footer_top

  sample(layout, time=100.5, speed=1.)
  view._render(layout.rect)
  restored, compact = layout.road_rects[-1]
  assert not compact
  assert (restored.x, restored.y, restored.width, restored.height) == (full.x, full.y, full.width, full.height)


def test_split_persists_through_park_and_view_recreation(layout):
  view, modes = layout.view, layout.module.DrivingView
  view._render(layout.rect)
  tap_view(layout, modes.SPLIT)
  assert layout.params['Pv5CommaDrivingView'] == 3

  # A new UI reads the preference through the usual layout update path.
  view = layout.module.AugmentedRoadView()
  view._render(layout.rect)
  assert view._pv5_layout.selected == modes.SPLIT
  assert 'camera' in layout.calls and 'road' in layout.calls

  sample(layout, time=100.1, gear='park', speed=0.)
  view._render(layout.rect)
  assert 'road_compact' in layout.calls and 'camera' not in layout.calls
  assert layout.params['Pv5CommaDrivingView'] == 3
  sample(layout, time=100.2)
  view._render(layout.rect)
  assert 'camera' in layout.calls and 'road' in layout.calls
  assert 'road_compact' not in layout.calls


def test_web_preference_updates_on_poll_during_same_drive(layout):
  view = layout.view
  key = layout.driving.LAYOUT_PARAM
  reads = []
  get = layout.state.params.get

  def read(param):
    if param == key:
      reads.append(layout.clock.now)
    return get(param)

  layout.state.params.get = read
  view._render(layout.rect)
  assert 'camera' in layout.calls
  layout.params[key] = 1
  for i in range(1, 10):
    sample(layout, time=100.0 + .05 * i)
    view._render(layout.rect)
    assert 'camera' in layout.calls

  sample(layout, time=100.5)
  view._render(layout.rect)
  assert 'road' in layout.calls and 'camera' not in layout.calls
  assert reads == [100., 100.5]

  layout.params[key] = 3
  layout.state.parked_dashcam_active = True
  sample(layout, time=101., gear='park', speed=0.)
  view._render(layout.rect)
  assert view._pv5_layout.parked
  assert 'road' not in layout.calls
  layout.state.parked_dashcam_active = False
  sample(layout, time=101.1, gear='park', speed=0.)
  view._render(layout.rect)
  assert 'road_compact' in layout.calls
  sample(layout, time=101.2)
  view._render(layout.rect)
  assert 'camera' in layout.calls and 'road' in layout.calls
  assert reads == [100., 100.5, 101.]


def test_touch_selection_waits_for_async_write_and_accepts_next_web_value(layout):
  view, modes = layout.view, layout.driving.DrivingView
  key = layout.driving.LAYOUT_PARAM
  writes = []
  layout.state.params.put_int_nonblocking = lambda name, value: writes.append((name, value))
  view._render(layout.rect)
  tap_view(layout, modes.ROAD)
  assert writes == [(key, 1)] and key not in layout.params

  sample(layout, time=100.5)
  view._render(layout.rect)
  assert 'road' in layout.calls

  layout.params.update(writes)
  sample(layout, time=101.)
  view._render(layout.rect)
  assert 'road' in layout.calls
  layout.params[key] = 3
  sample(layout, time=101.5)
  view._render(layout.rect)
  assert 'camera' in layout.calls and 'road' in layout.calls
  assert writes == [(key, 1)]


def test_touch_can_return_to_original_view_while_earlier_write_is_queued(layout):
  view, modes = layout.view, layout.driving.DrivingView
  key = layout.driving.LAYOUT_PARAM
  writes = []
  layout.state.params.put_int_nonblocking = lambda name, value: writes.append((name, value))
  view._render(layout.rect)
  tap_view(layout, modes.ROAD)
  sample(layout, time=100.1)
  tap_view(layout, modes.CAMERA)
  assert writes == [(key, 1), (key, 0)]

  # The original value can look like acknowledgement before either write lands.
  sample(layout, time=100.65)
  view._render(layout.rect)
  assert 'camera' in layout.calls
  layout.params.update(writes[:1])
  sample(layout, time=100.9)
  view._render(layout.rect)
  assert 'camera' in layout.calls
  layout.params.update(writes[1:])
  sample(layout, time=101.15)
  view._render(layout.rect)
  assert 'camera' in layout.calls


def test_driving_view_param_resumes_reads_after_error_and_defaults_to_camera(layout):
  view, modes = layout.view, layout.driving.DrivingView
  key = layout.driving.LAYOUT_PARAM
  get = layout.state.params.get
  layout.params[key] = 1
  view._render(layout.rect)
  assert view._pv5_layout.selected == modes.ROAD

  def fail(param):
    if param == key:
      raise OSError("Params read failed")
    return get(param)

  layout.state.params.get = fail
  sample(layout, time=100.5)
  view._render(layout.rect)
  assert view._pv5_layout.selected == modes.ROAD

  layout.state.params.get = get
  for i, invalid in enumerate((None, "invalid", 6, 7, -1, 256), start=1):
    layout.params[key] = invalid
    sample(layout, time=100.5 + .5 * i)
    view._render(layout.rect)
    assert view._pv5_layout.selected == modes.CAMERA


@pytest.mark.parametrize('width,height', [(2160, 1080), (1500, 870)])
def test_split_has_equal_panes_and_one_full_width_hud(layout, width, height, monkeypatch):
  view, module = layout.view, layout.module
  rect = module.rl.Rectangle(0, 0, width, height)
  view._render(rect)
  view.switch_stream(module.WIDE_CAM)
  tap_view(layout, module.DrivingView.SPLIT)
  assert not layout.road_instances
  alert = layout.state.sm['selfdriveState']
  alert.alertSize = 'full'
  alert.alertStatus = 'critical'
  clips = []
  def clip(*bounds):
    clips.append(bounds)
    layout.calls.append('clip')
  monkeypatch.setattr(module.rl, 'begin_scissor_mode', clip)
  view._render(rect)

  assert layout.calls.count('camera') == layout.calls.count('road') == 1
  assert layout.calls.count('hud') == layout.calls.count('alert') == 1
  assert all(layout.calls.index(layer) < layout.calls.index('hud') for layer in ('camera', 'road'))
  assert layout.calls.index('hud') < layout.calls.index('alert')
  assert {'model', 'map', 'selector'}.isdisjoint(layout.calls)
  assert not layout.subscriptions
  left, stream, fit_frame = layout.camera_rects[-1]
  right, compact = layout.road_rects[-1]
  content = view._content_rect
  assert stream == module.ROAD_CAM and fit_frame and not compact
  assert left.x == content.x and left.x + left.width == right.x
  assert left.width == right.width == content.width / 2
  assert left.y == right.y == content.y and left.height == right.height
  assert left.height < content.height
  assert layout.hud_rects[-1] == content
  content_clip = (int(content.x), int(content.y), int(content.width), int(content.height))
  road_clip = (int(right.x), int(right.y), int(right.width), int(right.height))
  assert clips == [content_clip, road_clip, content_clip]
  assert layout.calls.index('road') < max(i for i, op in enumerate(layout.calls) if op == 'clip') < layout.calls.index('hud')


@pytest.mark.parametrize('width,height', [(2160, 1080), (1440, 810)])
def test_dual_camera_uses_two_equal_panes_and_one_alert(layout, width, height):
  view, modes = layout.view, layout.driving.DrivingView
  rect = layout.module.rl.Rectangle(0, 0, width, height)
  view._render(rect)
  tap_view(layout, modes.DUAL_CAMERA)
  assert layout.params[layout.driving.LAYOUT_PARAM] == 4
  alert = layout.state.sm['selfdriveState']
  alert.alertSize, alert.alertStatus = 'full', 'critical'
  view._render(rect)
  assert layout.calls.count('camera') == 2
  assert layout.calls.count('hud') == layout.calls.count('alert') == 1
  assert layout.calls.index('hud') < layout.calls.index('alert')
  assert {'road', 'map', 'model', 'selector'}.isdisjoint(layout.calls)
  (left, stream_l, fit_l), (right, stream_r, fit_r) = layout.camera_rects[-2:]
  assert (stream_l, stream_r) == (layout.module.ROAD_CAM, layout.module.WIDE_CAM)
  assert fit_l and fit_r and left.width == right.width == view._content_rect.width / 2
  assert left.x == view._content_rect.x and left.x + left.width == right.x
  assert left.y == right.y and left.height == right.height
  assert layout.hud_rects[-1] == view._content_rect


def test_web_dual_camera_releases_on_park_and_handles_a_missing_feed(layout):
  view, key = layout.view, layout.driving.LAYOUT_PARAM
  view._render(layout.rect)
  layout.params[key] = 4
  sample(layout, time=100.5)
  view._render(layout.rect)
  assert layout.calls.count('camera') == 2 and not layout.road_instances and not layout.subscriptions

  layout.missing_streams.add(layout.module.WIDE_CAM)
  view._render(layout.rect)
  assert layout.calls.count('camera') == 1 and layout.camera_rects[-1][1] == layout.module.ROAD_CAM
  layout.missing_streams.clear()
  view._render(layout.rect)
  assert layout.calls.count('camera') == 2

  view.set_cluster_hud_connected(True, show_camera=False)
  view._render(layout.rect)
  assert 'camera' not in layout.calls and 'release_camera' in layout.calls
  view.set_cluster_hud_connected(False)
  view._render(layout.rect)
  assert layout.calls.count('camera') == 2
  sample(layout, time=101., gear='park', speed=0.)
  view._render(layout.rect)
  assert 'summary' in layout.calls and 'camera' not in layout.calls and 'release_camera' in layout.calls
  sample(layout, time=101.1, gear='drive', speed=0.)
  view._render(layout.rect)
  assert layout.calls.count('camera') == 2 and layout.params[key] == 4


def test_split_camera_suppression_and_fov_preview_keep_selection(layout):
  view, module = layout.view, layout.module
  view._render(layout.rect)
  tap_view(layout, module.DrivingView.SPLIT)
  view._render(layout.rect)
  assert 'camera' in layout.calls and 'road' in layout.calls
  road = layout.road_instances[-1]

  view.set_cluster_hud_connected(True, show_camera=False)
  view._render(layout.rect)
  assert 'release_camera' in layout.calls and 'road' in layout.calls
  assert 'camera' not in layout.calls and road() is not None
  assert len(layout.road_instances) == 1

  layout.preview.active = layout.preview.wide = True
  view._render(layout.rect)
  _, stream, fit_frame = layout.camera_rects[-1]
  assert stream == module.WIDE_CAM and not fit_frame
  assert {'model', 'road', 'selector'}.isdisjoint(layout.calls)
  assert road() is None

  layout.preview.active = False
  view.set_cluster_hud_connected(True, show_camera=True)
  view._render(layout.rect)
  _, stream, fit_frame = layout.camera_rects[-1]
  assert stream == module.ROAD_CAM and fit_frame
  assert 'road' in layout.calls and layout.params['Pv5CommaDrivingView'] == 3

  tap_view(layout, module.DrivingView.CAMERA)
  road = layout.road_instances[-1]
  view._render(layout.rect)
  assert 'camera' in layout.calls and 'model' in layout.calls
  assert not layout.camera_rects[-1][2] and road() is None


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
  assert 'road_strip' in layout.calls
  assert not layout.subscriptions

  sample(layout, time=100.6)
  # A replayed sample can arrive now even though its camera timestamp is old.
  sm.recv_time['modelV2'] = 100.6
  view._render(layout.rect)
  assert 'road_strip' not in layout.calls and 'road_label' in layout.calls


def test_selector_requires_release_on_same_button_and_leaves_other_taps_alone(layout):
  view = layout.view
  view._render(layout.rect)
  open_view_menu(layout)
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


@pytest.mark.parametrize('end', ['selection', 'outside', 'timeout', 'alert', 'preview'])
def test_clock_menu_is_opt_in_and_closes_on_invalidation(layout, end):
  view, selector = layout.view, layout.view._pv5_layout
  view._render(layout.rect)
  assert 'selector' not in layout.calls
  hidden_map = box_center(selector._button_rect(view._content_rect, layout.driving.DrivingView.MAP))
  tap(view, hidden_map)
  assert selector.selected == layout.driving.DrivingView.CAMERA

  view._render(layout.rect)
  open_view_menu(layout)
  assert 'click' not in layout.calls
  view._render(layout.rect)
  assert 'selector' in layout.calls
  if end == 'selection':
    tap_view(layout, layout.driving.DrivingView.ROAD)
    assert selector.selected == layout.driving.DrivingView.ROAD
    assert layout.params['Pv5CommaDrivingView'] == layout.driving.DrivingView.ROAD
  elif end == 'outside':
    tap(view, MousePos(80, 500))
    assert selector.selected == layout.driving.DrivingView.CAMERA
  elif end == 'timeout':
    sample(layout, time=106.0)
  elif end == 'alert':
    layout.state.sm['selfdriveState'].alertStatus = 'critical'
    layout.state.sm['selfdriveState'].alertSize = 'full'
  else:
    layout.preview.active = layout.preview.wide = True

  view._render(layout.rect)
  assert 'selector' not in layout.calls and not selector.menu_open(layout.clock.now)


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
  assert 'selector' not in layout.calls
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
  assert 'summary' in layout.calls and 'selector' not in layout.calls and 'alert' not in layout.calls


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
  key = layout.driving.LAYOUT_PARAM
  reads = []
  get = layout.state.params.get

  def read(name):
    if name == key:
      reads.append(name)
      return 3
    return get(name)

  layout.state.params.get = read
  layout.state.CP.carFingerprint = fingerprint
  layout.state.CP.notCar = not_car
  layout.view._render(layout.rect)
  assert layout.calls.index('camera') < layout.calls.index('model') < layout.calls.index('hud')
  assert 'selector' not in layout.calls and not reads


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


def test_app_pacing_returns_to_default_and_preserves_recording(monkeypatch):
  app = object.__new__(GuiApplication)
  app._target_fps = app._active_target_fps = 20
  app._frame_target_fps = None
  app._record_enabled = False
  rates = []
  monkeypatch.setattr(application, 'RECORD', False)
  monkeypatch.setattr(application, 'OFFSCREEN', False)
  monkeypatch.setattr(application.rl, 'set_target_fps', rates.append)

  for requested in (10, 15, 20, 25, 25, 30):
    assert app.request_render_fps(requested) == max(20, requested)
    app._apply_frame_target_fps()
  app._apply_frame_target_fps()
  assert rates == [25, 30, 20]

  app.request_render_fps(30)
  app._record_enabled = True
  app._apply_frame_target_fps()
  assert app.request_render_fps(30) == 20
  app._apply_frame_target_fps()
  assert rates == [25, 30, 20]

  app._record_enabled = False
  monkeypatch.setattr(application, 'OFFSCREEN', True)
  app.request_render_fps(25)
  app._apply_frame_target_fps()
  assert app._active_target_fps == 25 and rates == [25, 30, 20]

def test_non_noo_model_has_no_touch_card(layout):
  layout.params['UsbGpuNavModel'] = False
  layout.params['Pv5ModelNavMapPreview'] = True
  layout.view._render(layout.rect)
  assert layout.view._pv5_layout.model_nav_labels is None
  assert layout.view._pv5_model_nav.card is None
