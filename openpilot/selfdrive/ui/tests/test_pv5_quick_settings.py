from itertools import combinations
from unittest.mock import Mock, call

import pyray as rl
import pytest

from openpilot.selfdrive.ui.tests.test_pv5_driving_layout_integration import layout, sample  # noqa: F401
from openpilot.selfdrive.ui.onroad.pv5_driving_view import DISPLAY_VIEWS, LAYOUT_PARAM, DrivingView, Pv5DrivingLayout
from openpilot.selfdrive.ui.onroad.pv5_quick_settings import SWITCH_LABELS, Pv5QuickSettings, _controls, panel_rect
from openpilot.selfdrive.ui.onroad.pv5_touch import TouchTarget
from openpilot.system.ui.lib.application import MouseEvent, MousePos


@pytest.fixture
def settings():
  params = Mock()
  params.get.side_effect = lambda key, **kwargs: key == 'Pv5N16Noo' and kwargs.get('return_default', False)
  params.get_bool.return_value = False
  layout = Pv5DrivingLayout(params)
  return Pv5QuickSettings(params, layout), layout, params, rl.Rectangle(0, 0, 2160, 1080)


def center(rect):
  return rl.Vector2(rect.x + rect.width / 2, rect.y + rect.height / 2)


def tap(panel, rect, point, now=100.1):
  panel.press(rect, point)
  panel.release(rect, point, now)


def test_closed_panel_has_no_params_io(settings):
  panel, _, params, rect = settings
  target = center(_controls(rect)['Pv5N16Noo'])
  for now in range(100, 105):
    panel.render(rect, None, now)
    tap(panel, rect, target, now)
  assert params.mock_calls == []


@pytest.mark.parametrize(('key', 'writer', 'expected'), (
  ('Pv5N16Noo', 'put_bool_nonblocking', False),
  ('Pv5ModelNavMapPreview', 'put_bool_nonblocking', True),
  ('ShowCameraWithCluster', 'put_int_nonblocking', 1),
))
def test_switch_uses_registered_param_type_and_preserves_pending_write(settings, key, writer, expected):
  panel, _, params, rect = settings
  panel.open(100)
  target = center(_controls(rect)[key])
  tap(panel, rect, target)
  write = getattr(params, writer)
  write.assert_called_once_with(key, expected)
  assert type(write.call_args.args[1]) is type(expected)
  tap(panel, rect, target, 100.2)
  assert write.call_count == 2
  assert write.call_args.args == (key, type(expected)(not expected))


ATC = 'AutoTurnControl'
ATC_LAST_MODE = 'Pv5AtcLastMode'


@pytest.fixture
def atc_settings(settings):
  panel, layout, params, rect = settings
  values = {'Pv5N16Noo': True, ATC: 0, ATC_LAST_MODE: 1}
  params.get.side_effect = lambda key, **_: values.get(key)
  return panel, layout, params, rect, values


def atc_writes(params):
  params.put_bool_nonblocking.assert_not_called()
  writes = [entry.args[1] for entry in params.put_int_nonblocking.call_args_list if entry.args[0] == ATC]
  assert all(type(mode) is int for mode in writes)
  return writes


def test_atc_initial_enable_and_disable_before_write_acknowledgement(atc_settings):
  panel, _, params, rect, values = atc_settings
  target = center(_controls(rect)[ATC])
  panel.open(100)
  params.put_int_nonblocking.assert_not_called()
  tap(panel, rect, target)
  tap(panel, rect, target, 100.2)
  tap(panel, rect, target, 100.3)
  assert values[ATC] == 0
  assert atc_writes(params) == [1, 0, 1]


@pytest.mark.parametrize('mode', (1, 2, 3))
def test_atc_restores_mode_after_disable_and_panel_recreation(atc_settings, mode):
  panel, layout, params, rect, values = atc_settings
  values[ATC] = mode
  params.put_int_nonblocking.side_effect = values.__setitem__
  target = center(_controls(rect)[ATC])
  panel.open(100)
  tap(panel, rect, target)
  assert values[ATC] == 0
  assert values[ATC_LAST_MODE] == mode
  panel.close()

  reopened = Pv5QuickSettings(params, layout)
  reopened.open(101)
  tap(reopened, rect, target, 101.1)
  assert values[ATC] == mode
  assert atc_writes(params) == [0, mode]


@pytest.mark.parametrize('last_mode', (None, -1, 4))
def test_atc_invalid_last_mode_uses_first_mode(atc_settings, last_mode):
  panel, _, params, rect, values = atc_settings
  values[ATC_LAST_MODE] = last_mode
  panel.open(100)
  tap(panel, rect, center(_controls(rect)[ATC]))
  assert atc_writes(params) == [1]


def test_atc_legacy_mode_defers_to_startup_migration(atc_settings):
  panel, _, params, rect, values = atc_settings
  values[ATC] = 4
  panel.open(100)
  tap(panel, rect, center(_controls(rect)[ATC]))
  params.put_int_nonblocking.assert_not_called()
  params.put_bool_nonblocking.assert_not_called()


def test_atc_rapid_disable_and_restore_preserves_active_mode(atc_settings):
  panel, _, params, rect, values = atc_settings
  values[ATC] = 3
  target = center(_controls(rect)[ATC])
  panel.open(100)
  tap(panel, rect, target)
  tap(panel, rect, target, 100.2)
  assert values[ATC_LAST_MODE] == 1
  assert call(ATC_LAST_MODE, 3) in params.put_int_nonblocking.call_args_list
  assert atc_writes(params) == [0, 3]


@pytest.mark.parametrize(('displayed', 'web_mode'), ((0, 2), (3, 0)))
def test_atc_tap_is_idempotent_when_web_already_matches_intent(atc_settings, displayed, web_mode):
  panel, _, params, rect, values = atc_settings
  values[ATC] = displayed
  panel.open(100)
  values[ATC] = web_mode
  tap(panel, rect, center(_controls(rect)[ATC]))
  assert panel._atc.value[0] == web_mode
  assert not panel._atc.has_pending_write
  params.put_int_nonblocking.assert_not_called()


@pytest.mark.parametrize(('displayed', 'web_mode'), ((0, 2), (3, 0)))
def test_atc_keeps_pressed_intent_when_refreshed_before_release(atc_settings, displayed, web_mode):
  panel, _, params, rect, values = atc_settings
  values[ATC] = displayed
  target = center(_controls(rect)[ATC])
  panel.open(100)
  panel.press(rect, target)
  values[ATC] = web_mode
  panel._refresh(100.5)
  assert panel._atc.value[0] == web_mode
  panel.release(rect, target, 100.6)
  params.put_int_nonblocking.assert_not_called()


def test_atc_disable_saves_latest_nonzero_web_mode(atc_settings):
  panel, _, params, rect, values = atc_settings
  values[ATC] = 1
  target = center(_controls(rect)[ATC])
  panel.open(100)
  values[ATC] = 3
  params.put_int_nonblocking.side_effect = values.__setitem__
  tap(panel, rect, target)
  assert params.put_int_nonblocking.call_args_list == [call(ATC_LAST_MODE, 3), call(ATC, 0)]
  tap(panel, rect, target, 100.2)
  assert atc_writes(params) == [0, 3]


def test_atc_enable_uses_latest_saved_web_mode(atc_settings):
  panel, _, params, rect, values = atc_settings
  panel.open(100)
  values[ATC_LAST_MODE] = 2
  tap(panel, rect, center(_controls(rect)[ATC]))
  params.put_int_nonblocking.assert_called_once_with(ATC, 2)


def test_reopen_refreshes_panel_state_before_cache_deadline(atc_settings):
  panel, _, params, rect, values = atc_settings
  panel.open(100)
  panel.close()
  values.update({ATC: 2, 'Pv5N16Noo': False, 'ShowCameraWithCluster': 1})
  params.get_bool.return_value = True
  panel.open(100.1)
  assert panel._atc.value[0] == 2
  assert {key: cache.value for key, cache in panel._switches.items()} == {
    'Pv5N16Noo': False, 'Pv5ModelNavMapPreview': True, 'ShowCameraWithCluster': True,
  }
  tap(panel, rect, center(_controls(rect)[ATC]), 100.2)
  assert atc_writes(params) == [0]


def test_reopen_keeps_pending_atc_and_switch_until_acknowledged(atc_settings):
  panel, _, params, rect, values = atc_settings
  target = center(_controls(rect)[ATC])
  panel.open(100)
  tap(panel, rect, target)
  tap(panel, rect, center(_controls(rect)['Pv5N16Noo']), 100.1)
  panel.close()
  params.reset_mock()

  panel.open(100.2)
  params.get.assert_any_call(ATC, return_default=True)
  params.get.assert_any_call('Pv5N16Noo', return_default=True)
  assert panel._atc.value[0] == 1
  assert panel._atc.has_pending_write
  assert not panel._switches['Pv5N16Noo'].value
  assert panel._switches['Pv5N16Noo'].has_pending_write
  panel.close()

  values.update({ATC: 1, 'Pv5N16Noo': False})
  panel.open(100.3)
  assert not panel._atc.has_pending_write
  assert not panel._switches['Pv5N16Noo'].has_pending_write
  panel.close()

  values[ATC] = 2
  panel.open(100.4)
  assert panel._atc.value[0] == 2
  params.put_int_nonblocking.assert_not_called()


@pytest.mark.parametrize('view', DISPLAY_VIEWS)
def test_layout_selection_runs_through_existing_selector(settings, view):
  panel, layout, params, rect = settings
  opposite = DrivingView.ROAD if view == DrivingView.CAMERA else DrivingView.CAMERA
  layout.select(opposite, 99)
  params.reset_mock()
  panel.open(100)
  tap(panel, rect, center(_controls(rect)[view]))
  assert layout.selected is view
  params.put_int_nonblocking.assert_called_once_with(LAYOUT_PARAM, int(view))


@pytest.mark.parametrize('outside', (True, False))
def test_close_and_outside_taps_dismiss_without_setting_changes(settings, outside):
  panel, _, params, rect = settings
  panel.open(100)
  target = rl.Vector2(rect.x + rect.width - 8, rect.y + rect.height / 2) if outside else center(_controls(rect)['close'])
  tap(panel, rect, target)
  assert not panel.visible
  params.put_bool_nonblocking.assert_not_called()
  params.put_int_nonblocking.assert_not_called()


def test_cross_control_release_and_cancel_do_not_write(settings):
  panel, _, params, rect = settings
  panel.open(100)
  first = center(_controls(rect)['Pv5N16Noo'])
  second = center(_controls(rect)['Pv5ModelNavMapPreview'])
  panel.press(rect, first)
  panel.release(rect, second, 100.1)
  panel.press(rect, first)
  panel.cancel_press()
  panel.release(rect, first, 100.2)
  assert panel.visible
  params.put_bool_nonblocking.assert_not_called()
  params.put_int_nonblocking.assert_not_called()


def events(start, end, now, duration=.3, slot=0):
  return [
    MouseEvent(MousePos(start.x, start.y), slot, True, False, True, now - duration),
    MouseEvent(MousePos(end.x, end.y), slot, False, True, False, now),
  ]


@pytest.fixture
def route(layout):  # noqa: F811
  view = layout.view
  sample(layout, gear='drive', speed=10.)
  view._render(layout.rect)
  params = Mock()
  params.get.side_effect = lambda key, **kwargs: key == 'Pv5N16Noo' and kwargs.get('return_default', False)
  params.get_bool.return_value = False
  layout.state.params = params
  view._click_callback = Mock()

  def gesture(start, end, *, duration=.3, selector_visible=False, wheel=None, slot=0):
    layout.module.gui_app.mouse_events = events(start, end, layout.clock.now, duration, slot)
    return view._route_pv5_touch(layout.rect, wheel, selector_visible, layout.clock.now)

  return view, params, layout.rect, gesture

def test_right_swipe_opens_left_swipe_closes_and_neither_writes(route):
  view, params, rect, gesture = route
  gesture(rl.Vector2(400, 400), rl.Vector2(700, 400))
  assert view.quick_settings_visible
  params.get_bool.assert_called_once_with('Pv5ModelNavMapPreview')
  params.get.assert_any_call('Pv5N16Noo', return_default=True)
  params.get.assert_any_call(ATC, return_default=True)
  control = center(_controls(rect)[ATC])
  gesture(control, rl.Vector2(control.x - 160, control.y))
  assert not view.quick_settings_visible
  params.put_bool_nonblocking.assert_not_called()
  params.put_int_nonblocking.assert_not_called()
  view._click_callback.assert_not_called()


@pytest.mark.parametrize(('end', 'duration', 'slot', 'available'), (
  ((100, 400), .3, 0, True),
  ((420, 650), .3, 0, True),
  ((700, 400), 1.5, 0, True),
  ((700, 400), .3, 1, True),
  ((700, 400), .3, 0, False),
))
def test_rejected_gesture_has_no_param_io(route, end, duration, slot, available):
  view, params, _, gesture = route
  view._quick_available = available
  gesture(rl.Vector2(400, 400), rl.Vector2(*end), duration=duration, slot=slot)
  assert not view.quick_settings_visible
  assert not params.mock_calls
  view._click_callback.assert_not_called()


def test_atc_touch_routes_through_open_quick_settings(route):
  _, params, rect, gesture = route
  gesture(rl.Vector2(400, 400), rl.Vector2(700, 400))
  control = center(_controls(rect)[ATC])
  assert gesture(control, control) == (False, False)
  assert atc_writes(params) == [1]


def test_wheel_tap_remains_reachable_and_wheel_swipe_does_not_open_panel(route):
  view, params, _, gesture = route
  start = rl.Vector2(440, 440)
  wheel = rl.Rectangle(400, 400, 100, 100)
  assert gesture(start, start, wheel=wheel) == (False, True)
  assert gesture(start, rl.Vector2(740, 440), wheel=wheel) == (False, False)
  assert not view.quick_settings_visible
  assert not params.mock_calls
  view._click_callback.assert_not_called()


def test_dismiss_cancels_pending_panel_touch(route):
  view, params, rect, gesture = route
  gesture(rl.Vector2(400, 400), rl.Vector2(700, 400))
  control = center(_controls(rect)['Pv5N16Noo'])
  view._quick_settings.press(rect, control)
  view._pv5_touch.press(TouchTarget.PANEL, control, 1., 101.)
  view.dismiss_quick_settings()
  assert not view.quick_settings_visible
  assert view._pv5_touch.target is None
  assert gesture(control, control) == (False, False)
  params.put_bool_nonblocking.assert_not_called()
  params.put_int_nonblocking.assert_not_called()


def test_render_routes_same_frame_touch_and_urgent_alert_preempts_panel(layout, monkeypatch):  # noqa: F811
  view, rect = layout.view, layout.rect
  sample(layout, gear='drive', speed=10.)
  panel_draw = Mock()
  monkeypatch.setattr(Pv5QuickSettings, 'render', panel_draw)
  get = layout.state.params.get
  params = Mock()
  params.get.side_effect = lambda key, **kwargs: True if key == 'Pv5N16Noo' and kwargs.get('return_default') else get(key)
  params.get_bool.return_value = False
  layout.state.params = params
  app = layout.module.gui_app

  app.mouse_events = events(rl.Vector2(400, 400), rl.Vector2(700, 400), layout.clock.now)
  view._render(rect)
  assert view.quick_settings_visible
  panel_draw.assert_called_once()
  params.put_bool_nonblocking.assert_not_called()

  control = center(_controls(view._content_rect)['Pv5N16Noo'])
  app.mouse_events = events(control, control, layout.clock.now)
  view._render(rect)
  params.put_bool_nonblocking.assert_called_once_with('Pv5N16Noo', False)

  alert = layout.state.sm['selfdriveState']
  alert.alertSize = 'full'
  alert.alertStatus = 'critical'
  params.reset_mock()
  panel_draw.reset_mock()
  view._render(rect)
  assert not view.quick_settings_visible and 'alert' in layout.calls
  panel_draw.assert_not_called()
  params.put_bool_nonblocking.assert_not_called()


@pytest.mark.parametrize('width', (2100, 1800))
def test_large_targets_fit_available_content(width):
  rect = rl.Rectangle(30, 30, width, 1020)
  panel = panel_rect(rect)
  controls = _controls(rect)
  assert panel.width == pytest.approx(width * .70)
  assert panel.height == pytest.approx(970)
  assert ATC in SWITCH_LABELS
  assert controls['close'].height >= 108
  assert all(controls[key].height >= 144 for key in SWITCH_LABELS)
  assert all(controls[view].height >= 124 for view in DISPLAY_VIEWS)
  for box in controls.values():
    assert panel.x <= box.x < box.x + box.width <= panel.x + panel.width
    assert panel.y <= box.y < box.y + box.height <= panel.y + panel.height
  for left, right in combinations(controls.values(), 2):
    assert not rl.check_collision_recs(left, right)
