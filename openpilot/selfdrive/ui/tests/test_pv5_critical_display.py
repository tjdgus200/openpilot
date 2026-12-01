import ast
import sys
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from openpilot import cereal
from openpilot.cereal import log
from openpilot.common.filter_simple import FirstOrderFilter
from openpilot.common.hud_attention_icon import CRITICAL_BACKGROUND
from openpilot.system.ui.lib import wrap_text


WIDTH, HEIGHT = 2160, 1080
RED = (181, 20, 37, 255)
YELLOW = (255, 240, 71, 255)
UI_DIR = Path(__file__).parents[1]


def load_ui_module(monkeypatch, name, path):
  spec = spec_from_file_location(name, UI_DIR / path)
  module = module_from_spec(spec)
  monkeypatch.setitem(sys.modules, name, module)
  spec.loader.exec_module(module)
  return module


@pytest.fixture
def display(monkeypatch):
  # Rendering reads a fixture message directly and never opens vehicle IPC sockets.
  monkeypatch.setattr(cereal, 'messaging', SimpleNamespace(SubMaster=object), raising=False)
  monkeypatch.setitem(sys.modules, 'openpilot.selfdrive.ui.ui_state', SimpleNamespace(ui_state=None, device=None))
  load_ui_module(monkeypatch, 'openpilot.selfdrive.ui.onroad.alert_renderer', 'onroad/alert_renderer.py')
  return load_ui_module(monkeypatch, 'openpilot.selfdrive.ui.critical_alert', 'critical_alert.py')


def rgba(color):
  if isinstance(color, tuple):
    return color
  return color.r, color.g, color.b, color.a


def make_ui(size='small', status='critical', title='BRAKE!', detail='Risk of Collision'):
  state = log.Event.new_message().init('selfdriveState')
  state.alertSize = size
  state.alertStatus = status
  state.alertText1 = title
  state.alertText2 = detail
  sm = type('Messages', (dict,), {})({'selfdriveState': state})
  sm.recv_frame = {'selfdriveState': 11}
  sm.recv_time = {'selfdriveState': 100.0}
  sm.updated = {'selfdriveState': True}
  return SimpleNamespace(started=True, started_frame=10, started_time=50., critical_alert_rendered_frame=-1, sm=sm,
                         CP=SimpleNamespace(carFingerprint='KIA_PV5', notCar=False))


@pytest.fixture
def draw_calls(monkeypatch, display):
  calls = []
  monkeypatch.setattr(display, 'C3_FAMILY', True)
  monkeypatch.setattr(display, 'gui_app', SimpleNamespace(width=WIDTH, height=HEIGHT,
                                                          font=lambda _: display.rl.Font()))
  monkeypatch.setattr(display, 'tr', lambda text: text)
  monkeypatch.setattr(display.rl, 'draw_rectangle',
                      lambda x, y, w, h, color: calls.append(('fill', (x, y, w, h), rgba(color))))
  monkeypatch.setattr(display, 'draw_driver_attention_icon', lambda *args: calls.append(('icon',)))

  def draw_text(text, x, y, size, color, **kwargs):
    calls.append(('text', text, x, y, size, rgba(color)))

  def measure(font, text, size, spacing=0):
    pixels = size * display.FONT_SCALE
    return display.rl.Vector2(len(text) * pixels * 0.55, pixels)

  monkeypatch.setattr(display, 'draw_text_ui_style', draw_text)
  monkeypatch.setattr(wrap_text, 'font_fallback', lambda font, _: font)
  monkeypatch.setattr(wrap_text, 'measure_text_cached', measure)
  monkeypatch.setattr(display, 'measure_text_cached', measure, raising=False)
  return calls


@pytest.mark.parametrize('size', ['none', 'small', 'mid', 'full'])
def test_c3_family_pv5_critical_is_opaque_and_keeps_both_lines(size, draw_calls, display):
  assert display.draw_critical_alert(make_ui(size=size))
  assert draw_calls[0] == ('fill', (0, 0, WIDTH, HEIGHT), RED)
  icon, title, detail = draw_calls[1:]
  assert icon == ('icon',)
  assert title[0:2] == ('text', 'BRAKE!')
  assert detail[0:2] == ('text', 'Risk of Collision')
  assert title[5] == detail[5] == YELLOW
  assert title[4] * display.FONT_SCALE >= 200
  assert detail[4] * display.FONT_SCALE >= 100
  assert title[3] < detail[3]


@pytest.mark.parametrize('c3_family,fingerprint,not_car', [
  (True, 'OTHER', False),
  (True, 'KIA_PV5', True),
  (False, 'KIA_PV5', False),
])
def test_legacy_critical_style_is_unchanged(c3_family, fingerprint, not_car, draw_calls, monkeypatch, display):
  monkeypatch.setattr(display, 'C3_FAMILY', c3_family)
  ui = make_ui()
  ui.CP.carFingerprint = fingerprint
  ui.CP.notCar = not_car
  assert display.draw_critical_alert(ui)
  assert draw_calls[0] == ('fill', (0, 0, WIDTH, HEIGHT), CRITICAL_BACKGROUND)
  assert draw_calls[1] == ('icon',)
  assert all(call[5] == (255, 255, 255, 255) for call in draw_calls[2:])


@pytest.mark.parametrize('status', ['normal', 'userPrompt'])
def test_critical_clears_and_yields_to_regular_ui(status, draw_calls, display):
  ui = make_ui()
  assert display.draw_critical_alert(ui)
  draw_calls.clear()
  ui.sm['selfdriveState'].alertStatus = status
  assert not display.draw_critical_alert(ui)
  assert draw_calls == []


@pytest.mark.parametrize('title,detail,expected', [
  ('', '', ('TAKE CONTROL IMMEDIATELY',)),
  ('BRAKE!\nTAKE OVER', 'Risk of Collision\nSteer immediately', ('BRAKE!', 'TAKE OVER', 'Risk of Collision', 'Steer immediately')),
  ('manual takeover required ' * 8, 'CHECK TRAFFIC ' * 8, ('manual', 'CHECK')),
])
def test_critical_text_fits_and_retains_the_reason(title, detail, expected, draw_calls, display):
  assert display.draw_critical_alert(make_ui(title=title, detail=detail))
  lines = [call for call in draw_calls if call[0] == 'text']
  assert lines
  all_text = ' '.join(call[1] for call in lines)
  assert all(fragment in all_text for fragment in expected)
  for _, line, x, y, size, color in lines:
    pixels = size * display.FONT_SCALE
    line_width = len(line) * pixels * 0.55
    assert x - line_width / 2 >= 0 and x + line_width / 2 <= WIDTH
    assert y >= 0 and y + pixels <= HEIGHT
    assert color == YELLOW


def test_critical_overlay_draws_after_widgets_and_blocks_impact_prompt(draw_calls, monkeypatch, display):
  # The app's render loop is real. Device layouts and their services are represented
  # by a fake GUI generator that records when the underlying widgets paint.
  monkeypatch.setitem(sys.modules, 'openpilot.selfdrive.ui.layouts.main', SimpleNamespace(MainLayout=lambda: None))
  monkeypatch.setitem(sys.modules, 'openpilot.selfdrive.ui.mici.layouts.main', SimpleNamespace(MiciMainLayout=lambda: None))
  monkeypatch.setitem(sys.modules, 'openpilot.selfdrive.ui.impact_dashcam', SimpleNamespace(ImpactDashcamPrompt=None))
  app = load_ui_module(monkeypatch, 'pv5_critical_app_test', 'ui.py')

  state = make_ui()
  def update(*, update_device):
    assert not update_device  # one backlight decision after composing each frame
  state.update = update
  backlight = []
  gui = SimpleNamespace(frame=0, init_window=lambda _: None)

  def render():
    draw_calls.append(('widgets',))
    yield True
    gui.frame += 1
    state.sm['selfdriveState'].alertStatus = 'normal'
    draw_calls.append(('widgets',))
    yield True
    gui.frame += 1
    # The ordinary onroad timeout remains critical at 12 s while the global
    # fullscreen fallback has expired. Exercise the actual onroad renderer.
    state.sm['selfdriveState'].enabled = True
    state.sm.updated['selfdriveState'] = False
    alerts = sys.modules['openpilot.selfdrive.ui.onroad.alert_renderer']
    monkeypatch.setattr(alerts, 'ui_state', state)
    monkeypatch.setattr(alerts, 'gui_app', gui)
    monkeypatch.setattr(alerts, 'TICI', True)
    clock = SimpleNamespace(monotonic=lambda: 112.)
    monkeypatch.setattr(alerts, 'time', clock)
    monkeypatch.setattr(display, 'TICI', True)
    monkeypatch.setattr(display, 'time', clock)
    rect = alerts.rl.Rectangle(0, 0, WIDTH, HEIGHT)
    renderer = SimpleNamespace(get_alert=lambda sm: alerts.AlertRenderer.get_alert(None, sm),
                               _attention_icon=SimpleNamespace(scale=lambda *_: 0),
                               _draw_scc_popup_text=lambda *_: pytest.fail('unexpected SCC popup'),
                               _get_alert_rect=lambda *args: rect, _draw_background=lambda *args: None,
                               _draw_text=lambda *args, **kwargs: draw_calls.append(('onroad_alert',)))
    alerts.AlertRenderer._render(renderer, rect)
    yield True
    gui.frame += 1
    yield True  # a dialog replaces the onroad widget
    state.sm.updated['selfdriveState'] = True
    state.sm['selfdriveState'].alertStatus = 'critical'
    yield False  # an unrendered frame does not request light
    gui.frame += 1
    state.CP.carFingerprint = 'OTHER'
    yield True

  gui.render = render
  monkeypatch.setattr(app, 'gui_app', gui)
  monkeypatch.setattr(app, 'device', SimpleNamespace(update=lambda *, pv5_critical_alert_visible: backlight.append(pv5_critical_alert_visible)))
  monkeypatch.setattr(app, 'ui_state', state)
  monkeypatch.setattr(app, 'BIG_UI', True)
  monkeypatch.setattr(app, 'MainLayout', lambda: None)
  monkeypatch.setattr(app, 'gc', SimpleNamespace(disable=lambda: None))
  monkeypatch.setattr(app, 'set_core_affinity', lambda _: None)
  monkeypatch.setattr(app, 'ensure_ui_sched_other', lambda: None)
  monkeypatch.setattr(app, 'DisplayScheduler', lambda *args, **kwargs: SimpleNamespace(update=lambda *args, **kwargs: None))
  monkeypatch.setattr(app, 'ImpactDashcamPrompt', lambda: SimpleNamespace(render=lambda: draw_calls.append(('impact',))))

  app.main()

  assert [call[0] for call in draw_calls][:7] == ['widgets', 'fill', 'icon', 'text', 'text', 'widgets', 'impact']
  assert ('onroad_alert',) in draw_calls
  assert backlight == [True, False, True, False, False, None]


@pytest.fixture
def backlight_writer():
  # Exercise the production Device method with a controllable in-flight hardware write.
  commands, live = [], []

  class Writer:
    def __init__(self, *, target, args):
      self.target, self.args = target, args

    def start(self):
      assert not live
      live.append(self)

    def is_alive(self):
      return self in live

  def complete():
    writer = live.pop()
    writer.target(*writer.args)

  ui = make_ui(status='normal')
  ui.light_sensor, ui.show_brightness_ratio = 100., .25
  ui.parked_dashcam_brightness, ui.parked_dashcam_active = 7, False
  ui.sm['wideRoadCameraState'] = SimpleNamespace(exposureValPercent=0.)
  dev = SimpleNamespace(_offroad_brightness=50, _awake=True, _last_brightness=0, _brightness_thread=None,
                        _brightness_filter=FirstOrderFilter(25., 2., .05), _parked_brightness_active=False,
                        _brightness_timer=0)
  filename = UI_DIR / 'ui_state.py'
  tree = ast.parse(filename.read_text(encoding='utf8'))
  method = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == '_update_brightness')
  env = dict(ui_state=ui, np=np, log=log, HARDWARE=SimpleNamespace(set_screen_brightness=commands.append),
             threading=SimpleNamespace(Thread=Writer))
  exec(compile(ast.Module(body=[method], type_ignores=[]), str(filename), 'exec'), env)
  return ui, dev, lambda visible: env['_update_brightness'](dev, pv5_critical_alert_visible=visible), complete, commands, live


@pytest.mark.parametrize('mode,normal', [('manual', 25), ('auto', 80), ('park', 7)])
def test_pv5_backlight_maximum_and_restore(backlight_writer, mode, normal):
  ui, dev, update, complete, commands, live = backlight_writer
  if mode == 'auto':
    ui.show_brightness_ratio = 0
    dev._brightness_filter.x = normal
  ui.parked_dashcam_active = mode == 'park'
  for visible in (False, True, True, False):
    update(visible)
    if live:
      complete()
  assert commands == [normal, 100, normal]


def test_backlight_retries_latest_target_after_busy_write(backlight_writer):
  ui, dev, update, complete, commands, live = backlight_writer
  update(False)
  update(True)  # previous normal write is still running
  complete()
  update(True)
  ui.parked_dashcam_active = True
  update(False)  # cleared while the maximum write was still in flight
  complete()
  update(False)
  complete()
  assert commands == [25, 100, 7]
  update(True)
  complete()
  dev._awake = False
  update(False)
  complete()
  assert commands[-1] == 0 and not live


def test_old_critical_message_does_not_cover_new_drive_session(draw_calls, display):
  state = make_ui()
  state.started_frame = state.sm.recv_frame['selfdriveState'] + 1
  assert not display.draw_critical_alert(state)
  assert draw_calls == []


def test_system_timeout_uses_pv5_critical_style_and_resumes_after_recovery(draw_calls, monkeypatch, display):
  ui = make_ui(status='normal')
  ui.sm['selfdriveState'].enabled = True
  ui.sm.updated['selfdriveState'] = False
  monkeypatch.setattr(display, 'TICI', True)
  monkeypatch.setattr(display, 'time', SimpleNamespace(monotonic=lambda: 106.0))

  assert display.draw_critical_alert(ui)
  assert draw_calls[0] == ('fill', (0, 0, WIDTH, HEIGHT), RED)
  assert all(call[5] == YELLOW for call in draw_calls[2:])
  titles = ' '.join(call[1] for call in draw_calls[2:])
  assert display.ALERT_CRITICAL_TIMEOUT.text1 in titles
  assert display.ALERT_CRITICAL_TIMEOUT.text2 in titles

  draw_calls.clear()
  ui.sm.updated['selfdriveState'] = True
  assert not display.draw_critical_alert(ui)
  assert draw_calls == []
