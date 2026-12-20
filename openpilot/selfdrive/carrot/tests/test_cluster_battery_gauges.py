from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
import sys

import pytest

from openpilot.selfdrive.carrot import signal_display

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "cluster"))

import cluster_nav_drive
from cluster_config import DARK_CLUSTER_THEME
from cluster_models import NaviItemMeta, NaviLiveState, NaviTrafficLightInfo, TpmsInfo


def _nav_signal(age=0, **changes):
    traffic = NaviTrafficLightInfo(533, red_s=5, red_on=True, left_on=False,
                                   straight_on=False, meta=NaviItemMeta(1, 0, 100 - age))
    return NaviLiveState(1, "test", traffic_light=replace(traffic, **changes))


def _drawing_renderer():
    return SimpleNamespace(
        language="ko",
        _current_theme=lambda: DARK_CLUSTER_THEME,
        _ellipsize_text=lambda text, *args: text,
        _measure_text=lambda text, size: (len(text) * size * 0.6, size),
        _format_navi_distance=lambda value: f"{value} m",
        _rounded_rect=Mock(),
        _draw_text=Mock(),
    )


@pytest.mark.parametrize("navi", [
    _nav_signal(-0.1), _nav_signal(2.0), _nav_signal(1.5, red_s=1),
    _nav_signal(red_on=False), _nav_signal(red_s=None, red_on=None), None,
])
def test_battery_traffic_absent_expired_and_inactive_have_no_rail(monkeypatch, navi):
    renderer = _drawing_renderer()
    lamp = Mock()
    monkeypatch.setattr(cluster_nav_drive, "_draw_traffic_lamp", lamp)
    monkeypatch.setattr(signal_display, "display_requested", lambda: False)
    cluster_nav_drive.draw_battery_traffic_lights(renderer, navi, 100)
    renderer._rounded_rect.assert_not_called()
    renderer._draw_text.assert_not_called()
    lamp.assert_not_called()


def test_battery_nav_signal_has_precedence_over_opt_in_camera(monkeypatch):
    renderer = _drawing_renderer()
    camera_status = Mock(return_value=(2, False, True))
    monkeypatch.setattr(cluster_nav_drive, "_draw_traffic_lamp", Mock())
    monkeypatch.setattr(signal_display, "display_requested", lambda: True)
    monkeypatch.setattr(signal_display, "signal_display_status", camera_status)
    cluster_nav_drive.draw_battery_traffic_lights(renderer, _nav_signal(1), 100)
    assert renderer._rounded_rect.call_count == 1
    assert [call.args[0] for call in renderer._draw_text.call_args_list] == ["4초", "신호등 533 m"]
    camera_status.assert_not_called()


@pytest.mark.parametrize("enabled,status,shown", [
    (False, (1, False, True), False), (True, (1, False, True), True),
    (True, (2, False, True), True), (True, (3, False, True), False),
    (True, (1, True, True), False), (True, (2, False, False), False),
])
def test_battery_uses_only_consented_fresh_single_state_camera_signal(monkeypatch, enabled, status, shown):
    renderer = _drawing_renderer()
    lamp = Mock()
    monkeypatch.setattr(cluster_nav_drive, "_draw_traffic_lamp", lamp)
    monkeypatch.setattr(signal_display, "display_requested", lambda: enabled)
    monkeypatch.setattr(signal_display, "signal_display_status", lambda: status)
    cluster_nav_drive.draw_battery_traffic_lights(renderer, None, 100)
    if shown:
        renderer._rounded_rect.assert_called_once()
        assert [call.args[0] for call in renderer._draw_text.call_args_list] == ["카메라"]
        assert lamp.call_args.args[1] == ("red" if status[0] == 1 else "straight")
    else:
        renderer._rounded_rect.assert_not_called()
        renderer._draw_text.assert_not_called()
        lamp.assert_not_called()


@pytest.mark.parametrize(("psi", "text", "color"), [
    (30.9, "31", cluster_nav_drive.PV5_TIRE_RED),
    (31., "31", cluster_nav_drive.PV5_TIRE_AMBER),
    (39., "39", cluster_nav_drive.PV5_TIRE_AMBER),
    (39.6, "40", cluster_nav_drive.PV5_TIRE_WHITE),
    (41., "41", cluster_nav_drive.PV5_TIRE_WHITE),
    (42., "42", cluster_nav_drive.PV5_TIRE_WHITE),
    (48., "48", cluster_nav_drive.PV5_TIRE_WHITE),
    (48.6, "49", cluster_nav_drive.PV5_TIRE_AMBER),
    (None, "--", DARK_CLUSTER_THEME.muted),
    (0, "--", DARK_CLUSTER_THEME.muted),
    (float("nan"), "--", DARK_CLUSTER_THEME.muted),
])
def test_pv5_tire_display_bands(psi, text, color):
    assert cluster_nav_drive.pv5_tire_reading(psi, DARK_CLUSTER_THEME.muted) == (text, color)


def test_shared_tire_pressures_have_outside_numbers_and_suppress_missing_values():
    renderer = _drawing_renderer()
    cluster_nav_drive.draw_tire_pressures(renderer, TpmsInfo(36., 30., 35., None), DARK_CLUSTER_THEME, x=900, y=404, scale=.87)
    rectangles = renderer._rounded_rect.call_args_list
    bases = [call for call in rectangles if call.args[-1] == DARK_CLUSTER_THEME.faint]
    texts = renderer._draw_text.call_args_list
    assert len(bases) == 4
    assert [call.args[0] for call in texts] == ["36", "30", "35", "--", "psi"]
    assert texts[0].args[1] < bases[0].args[0] < bases[1].args[0] < texts[1].args[1]
    assert texts[1].args[4] == (255, 91, 91)
    assert texts[-1].args[1] > texts[3].args[1]
    renderer._rounded_rect.reset_mock()
    renderer._draw_text.reset_mock()
    cluster_nav_drive.draw_tire_pressures(renderer, TpmsInfo(0., float("nan"), None, None), DARK_CLUSTER_THEME, x=900, y=404)
    renderer._rounded_rect.assert_not_called()
    renderer._draw_text.assert_not_called()
