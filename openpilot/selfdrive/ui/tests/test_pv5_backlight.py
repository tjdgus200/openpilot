import ast
import sys
import time
from collections import UserDict
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from openpilot.common.filter_simple import FirstOrderFilter
from openpilot.common.jetlink_status import jetson_connection_state
from openpilot.common import pv5_parked_dashcam
from openpilot.common.pv5_charge_display import stationary_park
from openpilot.selfdrive.ui.carrot_param_cache import TimedSnapshotCache


UI_STATE_PATH = Path(__file__).parents[1] / 'ui_state.py'


@pytest.fixture(scope='module')
def ui_state_tree():
  return ast.parse(UI_STATE_PATH.read_text(encoding='utf8'))


@pytest.fixture
def backlight_writer(ui_state_tree):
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

  sm = UserDict(selfdriveState=SimpleNamespace(alertStatus='normal'))
  ui = SimpleNamespace(started=True, sm=sm)
  log = SimpleNamespace(SelfdriveState=SimpleNamespace(AlertStatus=SimpleNamespace(critical='critical')))
  ui.light_sensor, ui.show_brightness_ratio = 100., .25
  ui.pv5_comma_brightness = True
  ui.parked_dashcam_brightness, ui.parked_dashcam_active = 7, False
  ui.sm['wideRoadCameraState'] = SimpleNamespace(exposureValPercent=0.)
  ui.sm.alive = {'wideRoadCameraState': True}
  ui.sm.valid = {'wideRoadCameraState': True}
  dev = SimpleNamespace(_offroad_brightness=50, _awake=True, _last_brightness=0, _brightness_thread=None,
                        _brightness_filter=FirstOrderFilter(25., 2., .05), _parked_brightness_active=False,
                        _brightness_timer=0)
  method = next(n for n in ast.walk(ui_state_tree) if isinstance(n, ast.FunctionDef) and n.name == '_update_brightness')
  env = {
    'ui_state': ui,
    'np': np,
    'log': log,
    'HARDWARE': SimpleNamespace(set_screen_brightness=commands.append),
    'threading': SimpleNamespace(Thread=Writer),
  }
  exec(compile(ast.Module(body=[method], type_ignores=[]), str(UI_STATE_PATH), 'exec'), env)
  return ui, dev, lambda visible: env['_update_brightness'](dev, pv5_critical_alert_visible=visible), complete, commands, live


def settle_backlight(backlight_writer):
  _, _, update, complete, commands, live = backlight_writer
  # Advance the existing 2 s filter with simulated 20 Hz frames.
  for _ in range(300):
    update(False)
    if live:
      complete()
  return commands[-1]


@pytest.mark.parametrize('device_type,tici,fingerprint,not_car,setting,pv5_comma,ratio', [
  ('tici', True, 'KIA_PV5', False, 72, True, .72),
  ('tizi', True, 'KIA_PV5', False, 1, True, .01),
  ('tizi', True, 'KIA_PV5', False, 100, True, 1.),
  ('tizi', True, 'KIA_PV5', False, 0, True, 0.),
  ('tizi', True, 'KIA_PV5', False, None, True, 0.),
  ('tizi', True, 'KIA_PV5', False, '72', True, 0.),
  ('tizi', True, 'KIA_PV5', False, True, True, 0.),
  ('tizi', True, 'KIA_PV5', False, -1, True, 0.),
  ('tizi', True, 'KIA_PV5', False, 101, True, 0.),
  ('tizi', True, 'KIA_PV5', True, 101, False, 1.01),
  ('tizi', True, 'OTHER', False, 101, False, 1.01),
  ('tizi', True, None, False, 101, False, 1.01),
  ('mici', True, 'KIA_PV5', False, 101, False, 1.01),
  ('pc', False, 'KIA_PV5', False, 101, False, 1.01),
])
def test_brightness_setting_is_validated_only_on_supported_real_pv5(
    monkeypatch, ui_state_tree, device_type, tici, fingerprint, not_car, setting, pv5_comma, ratio):
  cp = None if fingerprint is None else SimpleNamespace(carFingerprint=fingerprint, notCar=not_car,
                                                        alphaLongitudinalAvailable=False, openpilotLongitudinalControl=False)
  values = {'ShowCustomBrightness': setting, 'CarParamsPersistent': cp}
  ui = SimpleNamespace(CP=None, params=SimpleNamespace(get=values.get, get_int=lambda key: values.get(key, 0),
                                                       get_bool=lambda key: False), _update_pv5_jetlink_status=lambda _: None)
  monkeypatch.setitem(sys.modules, 'openpilot.common.jetlink_status', SimpleNamespace(badge=lambda: None))
  env = {
    'TICI': tici,
    'HARDWARE': SimpleNamespace(get_device_type=lambda: device_type),
    'time': time,
    'car': SimpleNamespace(CarParams=object),
    'messaging': SimpleNamespace(log_from_bytes=lambda value, _: value),
    'active_usbgpu_compiled_path': lambda: None,
    'usbgpu_compile_pending': lambda: False,
    'model_cache_dir': lambda: None,
    'read_big_model_status': lambda _: None,
    'delivery_badge': lambda _: None,
    'read_egpu_recovery': lambda: None,
    'recovery_badge': lambda _: None,
  }
  support = next(n for n in ui_state_tree.body if isinstance(n, ast.Assign)
                 and isinstance(n.targets[0], ast.Name) and n.targets[0].id == 'C3_FAMILY')
  update = next(n for n in ast.walk(ui_state_tree) if isinstance(n, ast.FunctionDef) and n.name == 'update_params')
  exec(compile(ast.Module(body=[support, update], type_ignores=[]), str(UI_STATE_PATH), 'exec'), env)
  env['update_params'](ui)
  assert ui.pv5_comma_brightness is pv5_comma
  assert ui.show_brightness_ratio == ratio


def test_pv5_jetlink_status_reuses_one_poll_and_expires_at_render_time(monkeypatch, ui_state_tree):
  reads, legacy_badge_snapshots = [], []
  snapshot = ({'updated': 20., 'state': 'ready', 'peer': {'carrot_host': 'jetson'}, 'sha256': 'a' * 64},
              {'updated': 20., 'active': True, 'sha256': 'a' * 64})
  cache = TimedSnapshotCache(None, lambda: reads.append(1) or tuple(dict(value) for value in snapshot), interval=1.)
  ui = SimpleNamespace(jetlink_status_snapshot=None, _jetlink_status_cache=cache)
  monkeypatch.setitem(sys.modules, 'openpilot.common.jetlink_status', SimpleNamespace(badge=legacy_badge_snapshots.append))
  method = next(n for n in ast.walk(ui_state_tree) if isinstance(n, ast.FunctionDef) and n.name == '_update_pv5_jetlink_status')
  env = {}
  exec(compile(ast.Module(body=[method], type_ignores=[]), str(UI_STATE_PATH), 'exec'), env)
  update = env['_update_pv5_jetlink_status']
  for now in (20., 20.05, 20.5, 20.99, 21., 21.05):
    update(ui, now)
  assert len(reads) == len(legacy_badge_snapshots) == 2
  assert ui.jetlink_status_snapshot is legacy_badge_snapshots[-1]
  assert jetson_connection_state(ui.jetlink_status_snapshot, 22.99, model_output_fresh=True) == 'active'
  assert jetson_connection_state(ui.jetlink_status_snapshot, 23., model_output_fresh=True) == 'unknown'


@pytest.mark.parametrize('light_sensor,expected', [(0., 10), (60., 28), (100., 100)])
def test_pv5_automatic_backlight_uses_base_cie(backlight_writer, light_sensor, expected):
  ui, *_ = backlight_writer
  ui.show_brightness_ratio = 0.
  ui.light_sensor = light_sensor
  ui.sm['wideRoadCameraState'].exposureValPercent = 100. - light_sensor
  assert settle_backlight(backlight_writer) == expected


@pytest.mark.parametrize('manual_percent', [1, 25, 72, 100])
def test_pv5_manual_backlight_is_fixed_when_camera_is_dark_or_missing(backlight_writer, manual_percent):
  ui, dev, *_ = backlight_writer
  dev._brightness_timer = 20
  ui.show_brightness_ratio = manual_percent / 100.
  ui.light_sensor = 0.
  assert settle_backlight(backlight_writer) == manual_percent
  ui.light_sensor = -1.
  ui.sm.alive['wideRoadCameraState'] = False
  assert settle_backlight(backlight_writer) == manual_percent
  assert dev._brightness_timer == 20


def test_pv5_automatic_backlight_falls_back_if_camera_is_invalid(backlight_writer):
  ui, dev, *_ = backlight_writer
  ui.show_brightness_ratio = 0.
  ui.sm.valid['wideRoadCameraState'] = False
  assert settle_backlight(backlight_writer) == dev._offroad_brightness


@pytest.mark.parametrize('pv5_comma,started,ratio,expected', [
  (False, True, 0., 80),
  (False, True, .5, 14),
  (True, False, .5, 50),
  (False, False, .5, 50),
])
def test_legacy_and_offroad_backlight_are_preserved(backlight_writer, pv5_comma, started, ratio, expected):
  ui, *_ = backlight_writer
  ui.pv5_comma_brightness, ui.started, ui.show_brightness_ratio = pv5_comma, started, ratio
  if ratio:
    ui.light_sensor = 60.
    ui.sm['wideRoadCameraState'].exposureValPercent = 40.
  assert settle_backlight(backlight_writer) == expected


@pytest.mark.parametrize('mode,normal', [('manual', 25), ('auto', 28), ('park', 7)])
def test_pv5_backlight_maximum_and_restore(backlight_writer, mode, normal):
  ui, dev, update, complete, commands, live = backlight_writer
  if mode == 'auto':
    ui.show_brightness_ratio = 0.
    ui.light_sensor = 60.
    ui.sm['wideRoadCameraState'].exposureValPercent = 40.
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
  update(True)
  complete()
  assert commands[-1] == 0 and not live


@pytest.fixture
def parked_screen(ui_state_tree):
  clock = SimpleNamespace(now_ns=1_000_000_000, suspend_ns=0)
  state = SimpleNamespace(alertStatus='normal', alertSize='none', parkedDashcamRequested=True,
                          enabled=False, active=False, state='disabled')
  car = SimpleNamespace(gearShifter='park', canValid=True, canTimeout=False, gasPressed=False, stockAeb=False,
                        cruiseState=SimpleNamespace(enabled=False), standstill=True, vEgo=0., vEgoRaw=0.)
  sm = UserDict(carState=car, selfdriveState=state, parkedDashcamState=SimpleNamespace(inferencePaused=True),
                carControl=SimpleNamespace(enabled=False, latActive=False, longActive=False))
  sm.valid = dict.fromkeys(sm, True)
  sm.logMonoTime = dict.fromkeys(sm, clock.now_ns)
  ui = SimpleNamespace(ignition=True, sm=sm, parked_dashcam_active=True, pv5_comma_brightness=True,
                       parked_dashcam_screen_off_enabled=True, charge_dashcam_active=True)
  power, render = [], []
  gui = SimpleNamespace(target_fps=20, big_ui=lambda: True, mouse_events=[], is_recording=lambda: False,
                        set_should_render=render.append)
  env = {
    'BACKLIGHT_OFFROAD': 50, 'FirstOrderFilter': FirstOrderFilter, 'Callable': Callable,
    'gui_app': gui, 'threading': SimpleNamespace(Thread=object), 'PC': False, 'ui_state': ui,
    'time': SimpleNamespace(monotonic=lambda: clock.now_ns / 1e9, monotonic_ns=lambda: clock.now_ns),
    'charge_source_now_ns': lambda: clock.now_ns + clock.suspend_ns,
    'HARDWARE': SimpleNamespace(set_display_power=power.append), 'cloudlog': SimpleNamespace(debug=lambda _: None),
    'pv5_parked_dashcam': pv5_parked_dashcam, 'stationary_park': stationary_park,
    'log': SimpleNamespace(SelfdriveState=SimpleNamespace(AlertStatus=SimpleNamespace(normal='normal'),
                                                         AlertSize=SimpleNamespace(none='none'))),
  }
  cls = next(n for n in ui_state_tree.body if isinstance(n, ast.ClassDef) and n.name == 'Device')
  exec(compile(ast.Module(body=[cls], type_ignores=[]), str(UI_STATE_PATH), 'exec'), env)
  dev = env['Device']()
  dev._update_brightness = lambda **_: None

  def step(delta_ns=125_000_000, *, stale=(), critical_visible=False, suspend_ns=0, preparing=False):
    clock.now_ns += delta_ns
    clock.suspend_ns += suspend_ns
    for source in sm.keys() - set(stale):
      sm.logMonoTime[source] = clock.now_ns
    dev.update(pv5_critical_alert_visible=critical_visible, pv5_park_drive_preparing=preparing)

  def reach_timeout(*, include_boundary=True):
    step(0)
    for _ in range(4799):
      step()
    assert dev.awake
    if include_boundary:
      step()

  return ui, dev, gui, power, render, step, reach_timeout


def test_parked_screen_power_off_at_ten_minutes_with_touch_rearm(parked_screen):
  _, dev, gui, power, render, step, reach_timeout = parked_screen
  reach_timeout(include_boundary=False)
  step(124_999_999)
  assert dev.awake and power == []
  step(1)
  assert not dev.awake and power == [False] and render == [False]
  gui.mouse_events = [SimpleNamespace(left_down=True)]
  step()
  assert dev.awake and power == [False, True] and render == [False, True]
  gui.mouse_events.clear()
  step()
  assert dev.awake


def test_deep_park_screen_uses_manager_timeout_and_wakes_for_alerts(parked_screen):
  ui, dev, gui, power, render, step, _ = parked_screen
  step(0)
  ui.parked_dashcam_screen_off_enabled = ui.parked_dashcam_active = False
  ui.park_telemetry_only = True
  gui.is_recording = lambda: True
  step(11_000_000_000)
  assert not dev.awake and power == [False] and render == [False]
  gui.mouse_events = [SimpleNamespace(left_down=True)]
  step()
  gui.mouse_events = []
  step()
  assert dev.awake
  step(11_000_000_000)
  assert not dev.awake
  ui.sm['selfdriveState'].alertSize = 'small'
  ui.sm['selfdriveState'].alertType = 'overheat/permanent'
  step()
  assert dev.awake
  ui.sm['selfdriveState'].alertType = 'dashcamMode/permanent'
  step()
  assert not dev.awake
  ui.park_telemetry_only = False
  step()
  assert dev.awake


def test_deep_park_requires_manager_and_independent_vehicle_evidence(parked_screen):
  ui, _, _, _, _, _, _ = parked_screen
  sm = ui.sm
  now = sm.logMonoTime['selfdriveState']
  sm['managerState'] = SimpleNamespace(pv5ParkTelemetryOnly=True)
  sm['selfdriveState'].parkedDashcamBlocking = True
  sm.valid['managerState'] = True
  sm.logMonoTime['managerState'] = now
  assert pv5_parked_dashcam.telemetry_only_requested(sm, now)
  sm['carState'].vEgoRaw = .03
  assert not pv5_parked_dashcam.telemetry_only_requested(sm, now)
  sm['carState'].vEgoRaw = 0.
  sm['carControl'].latActive = True
  assert not pv5_parked_dashcam.telemetry_only_requested(sm, now)
  sm['carControl'].latActive = False
  sm['selfdriveState'].alertStatus = 'critical'
  assert not pv5_parked_dashcam.telemetry_only_requested(sm, now)
  sm['selfdriveState'].alertStatus = 'normal'
  sm['managerState'] = SimpleNamespace()
  assert not pv5_parked_dashcam.telemetry_only_requested(sm, now)
  sm['managerState'].pv5ParkTelemetryOnly = True
  sm.logMonoTime['managerState'] = now + 1
  assert not pv5_parked_dashcam.telemetry_only_requested(sm, now)


@pytest.mark.parametrize('wake', ['disabled', 'drive', 'unknown', 'moving', 'stale', 'no_ack', 'critical', 'prompt', 'clock_gap',
                                  'suspend'])
def test_parked_screen_wakes_and_restarts_on_lost_confirmation_or_alert(parked_screen, wake):
  ui, dev, _, power, _, step, reach_timeout = parked_screen
  reach_timeout()
  assert not dev.awake
  if wake == 'disabled':
    ui.parked_dashcam_screen_off_enabled = False
  elif wake in ('drive', 'unknown'):
    ui.sm['carState'].gearShifter = wake
  elif wake == 'moving':
    ui.sm['carState'].vEgoRaw = .2
  elif wake == 'no_ack':
    ui.sm['parkedDashcamState'].inferencePaused = False
  elif wake == 'critical':
    ui.sm['selfdriveState'].alertStatus = 'critical'
  elif wake == 'prompt':
    ui.sm['selfdriveState'].alertSize = 'mid'
  step(250_000_000 if wake in ('stale', 'clock_gap') else 125_000_000,
       stale=('carState',) if wake == 'stale' else (), suspend_ns=10_000_000_000 if wake == 'suspend' else 0)
  assert dev.awake and power == [False, True]


@pytest.mark.parametrize('reason', ['other_car', 'charge_only'])
def test_parked_screen_leaves_panel_on_outside_supported_mode(parked_screen, reason):
  ui, dev, _, power, _, step, reach_timeout = parked_screen
  if reason == 'other_car':
    ui.pv5_comma_brightness = False
  else:
    ui.parked_dashcam_active = False  # Charging display alone has no parked dashcam ACK.
  reach_timeout()
  assert dev.awake and power == []


def test_parked_screen_preserves_active_ui_recording(parked_screen):
  _, dev, gui, power, render, step, reach_timeout = parked_screen
  gui.is_recording = lambda: True
  reach_timeout()
  assert not dev.awake and power == [False] and render == []
  gui.is_recording = lambda: False
  step()
  assert not dev.awake and power == [False] and render == [False]


def test_drive_preparing_wakes_dark_park_screen_until_ready(parked_screen):
  _, dev, _, power, render, step, reach_timeout = parked_screen
  reach_timeout()
  assert not dev.awake
  step(preparing=True)
  assert dev.awake and power[-1] is True and render[-1] is True
  step()
  assert not dev.awake and power[-1] is False and render[-1] is False
