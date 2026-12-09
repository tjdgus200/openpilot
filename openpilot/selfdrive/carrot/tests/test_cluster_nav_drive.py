from dataclasses import replace
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "cluster"))

import cluster_live
import cluster_nav_drive
from cluster_live import OpenpilotLiveSource, standby_state
from cluster_models import DetectedVehicle, NaviGuidanceInfo, NaviItemMeta, NaviLiveState, NaviRouteInfo, NaviSpeedInfo, NaviStatusInfo, NaviVehicleInfo
from cluster_nav_drive import NaviPositionProgress, _display_lead, navigation_for_display, road_warning, route_progress


def _state(now, speed_kph=72.0, *, active=True, off_route=False, latitude=37.51, session_id="trip", virtual=False):
    meta = NaviItemMeta(round(now * 10), 0, now)
    navi = NaviLiveState(
        generation=1,
        session_id=session_id,
        vehicle=NaviVehicleInfo(meta, latitude, 127.05, 0.0, speed_kph, virtual_gps=virtual),
        current=NaviGuidanceInfo(meta, 480, 20, 14),
        speed=NaviSpeedInfo(meta, speed_kph, sdi_type=0, sdi_distance_m=451, sdi_speed_limit_kph=100),
        route=NaviRouteInfo(meta, 800, 150, 1200, 100, 2000),
        status=NaviStatusInfo(meta, "guidance", active, off_route, True),
    )
    return replace(standby_state(), onroad=True, speed_kph=speed_kph, navi_live=navi)


def test_frozen_fix_hides_navigation_after_40m_and_recovers_on_movement():
    tracker = NaviPositionProgress()
    for sample in range(8):
        now = sample * 0.25
        assert navigation_for_display(_state(now), tracker, now, True) is not None
    assert tracker.travelled_m == 35.0
    assert navigation_for_display(_state(2.0), tracker, 2.0, True) is None
    assert tracker.travelled_m == 40.0
    assert navigation_for_display(_state(2.25, speed_kph=0.0), tracker, 2.25, True) is None
    assert navigation_for_display(_state(2.5, latitude=37.511), tracker, 2.5, True) is not None
    assert tracker.travelled_m == 0.0


def test_stopped_vehicle_does_not_expire_navigation_with_fresh_packets():
    tracker = NaviPositionProgress()
    for sample in range(140):
        now = sample * 0.25
        assert navigation_for_display(_state(now, speed_kph=0), tracker, now, True) is not None
    assert tracker.travelled_m == 0.0


def test_stale_motion_unknown_fix_and_frame_gaps_do_not_count_as_ego_travel():
    tracker = NaviPositionProgress()
    for sample in range(12):
        now = sample * 0.25
        assert navigation_for_display(_state(now), tracker, now, False) is not None
    for now in range(5, 12):
        assert navigation_for_display(_state(now), tracker, now, True) is not None
    assert tracker.travelled_m == 0.0
    for sample in range(60):
        now = sample * 0.25 + 12
        assert navigation_for_display(_state(now, session_id="virtual", virtual=True), tracker, now, True) is not None
    assert tracker.position is None


def test_cancelled_or_off_route_guidance_does_not_reappear_when_status_expires():
    for inactive, off_route in ((False, False), (True, True)):
        tracker = NaviPositionProgress()
        assert navigation_for_display(_state(0.0), tracker, 0.0, True) is not None
        cancelled = _state(1.0, active=inactive, off_route=off_route)
        assert navigation_for_display(cancelled, tracker, 1.0, True) is None
        partial = _state(13.0)
        partial = replace(partial, navi_live=replace(partial.navi_live, status=cancelled.navi_live.status))
        assert navigation_for_display(partial, tracker, 13.0, True) is None
        assert navigation_for_display(_state(14.0), tracker, 14.0, True) is not None


def test_native_navigation_ttls_and_no_offroad_route_cues():
    state = _state(2.0)
    assert navigation_for_display(replace(state, onroad=False), NaviPositionProgress(), 2.0, True) is None
    aged = navigation_for_display(state, NaviPositionProgress(), 8.0, True)
    assert aged is not None and aged.speed is None and aged.current is None and aged.route is not None
    assert navigation_for_display(state, NaviPositionProgress(), 32.0, True) is None


@pytest.mark.parametrize("condition", (
    "vehicle", "both", "phone_only", "legacy_phone", "phone_cache", "none", "expired", "future",
    "wrong_generation", "invalid_route", "queue_delay", "other_car", "not_car", "offroad", "disconnected",
))
def test_mode_9_draws_current_vehicle_guidance_only(condition, monkeypatch):
    now = 20.
    monkeypatch.setattr(cluster_nav_drive.time, "monotonic", lambda: now)
    monkeypatch.setattr(cluster_live, "driving_notice_events", lambda *_: ())
    monkeypatch.setattr(cluster_live, "lead_brake_sample", lambda *_: None)
    source = object.__new__(OpenpilotLiveSource)
    source._max_lateral_accel, source._energy_gauge_label = 3., "battery"
    source._carrot_navi_media = None
    phone = _state(now).navi_live if condition in ("both", "phone_only", "phone_cache") else None
    source._current_carrot_navi = lambda _: phone
    source._live_cluster_alert = lambda *_: None
    source.sm = SimpleNamespace(steering_warning=0, source_monotonic_offset_ns=80_000_000_000,
                                hud_role_wait_ns=100_000_000 if condition == "queue_delay" else 0)
    stamp = {"expired": 98_000_000_000, "future": 100_000_000_001, "queue_delay": 98_099_999_999}
    messages = {
        "deviceState": SimpleNamespace(started=condition != "offroad"),
        "carParams": SimpleNamespace(carFingerprint="other" if condition == "other_car" else "KIA_PV5",
                                     notCar=condition == "not_car"),
        "carrotMan": SimpleNamespace(remote="192.168.1.2" if condition == "legacy_phone" else ""),
        "carrotNavi": SimpleNamespace(connected=condition in ("both", "phone_only")),
        "navInstructionCarrot": SimpleNamespace(pv5VehicleRouteId=17, pv5VehicleMonoTime=stamp.get(condition, 99_999_999_999),
                                                maneuverType="turn", maneuverModifier="left",
                                                maneuverPrimaryText="좌회전", maneuverDistance=150.),
        "navRoute": SimpleNamespace(carrotRouteId=18 if condition == "wrong_generation" else 17,
                                    pv5VehicleGuidance=True),
    }
    if condition in ("none", "phone_only"):
        messages.pop("navInstructionCarrot")
        messages.pop("navRoute")
    source._service_data = messages.get
    source._service_alive = lambda service: service in messages and (service, condition) != ("navInstructionCarrot", "disconnected")
    source._service_valid = lambda service: service in messages and (service, condition) != ("navRoute", "invalid_route")
    source._service_receive_time = lambda service: now - .2 if service in messages else None
    state = source._with_live_hud_state(standby_state())
    assert state.external_nav_active == (condition in ("both", "phone_only", "legacy_phone"))

    renderer = Mock(language="ko", _nav_drive_position=NaviPositionProgress(), is_metric=True)
    renderer._format_navi_distance.side_effect = lambda distance: f"{distance:g} m"
    renderer._ellipsize_text.side_effect = lambda text, *_: text
    monkeypatch.setattr(cluster_nav_drive, "_draw_vehicle_info", Mock())
    monkeypatch.setattr(cluster_nav_drive, "_draw_traffic_lights", Mock())
    monkeypatch.setattr(cluster_nav_drive, "_draw_warning_chip", Mock())
    route_progress_draw = Mock()
    monkeypatch.setattr(cluster_nav_drive, "_draw_route_progress", route_progress_draw)

    cluster_nav_drive.draw_nav_drive(renderer, state, (False, False), state.onroad)
    copy = [call.args[0] for call in renderer._draw_text.call_args_list]
    if condition in ("vehicle", "phone_cache"):
        assert "150 m" in copy and "좌회전" in copy
        assert state.vehicle_navi_turn is not None
        assert renderer._draw_nav_drive_turn.call_args.args[0] == 12
        assert not route_progress_draw.called and not any("도착" in value for value in copy)
    else:
        assert "150 m" not in copy and "좌회전" not in copy
        assert state.vehicle_navi_turn is None
    assert ("480 m" in copy) == (condition in ("both", "phone_only"))


def test_warning_uses_nearest_supported_sign_and_800m_window():
    speed = _state(1.0).navi_live.speed
    assert road_warning(speed) == (0, 451, 100)
    assert road_warning(replace(speed, sdi_distance_m=801)) is None
    assert road_warning(replace(speed, sdi_type=2, sdi_distance_m=100)) is None
    assert road_warning(replace(speed, sdi_distance_m=800)) == (0, 800, 100)
    assert road_warning(replace(speed, secondary_sdi_type=22, secondary_sdi_distance_m=90)) == (22, 90, None)


def test_neutral_route_progress_requires_consistent_remaining_distance():
    route = _state(1.0).navi_live.route
    assert route_progress(route) == pytest.approx(0.6)
    assert route_progress(replace(route, remaining_distance_m=0)) is None
    assert route_progress(replace(route, remaining_distance_m=route.total_distance_m + 1)) is None


def test_lead_text_matches_the_highlighted_car_when_another_car_is_closer():
    lead = DetectedVehicle('L1', 14.0, 0.0, 'radarState', primary=True, followed=True)
    cutin = DetectedVehicle('L2', 9.0, 2.1, 'radarState', primary=True, cut_in_stage='confirmed')
    state = replace(standby_state(), detected_vehicles=(cutin, lead))
    assert _display_lead(state) is lead
    selected = replace(cutin, followed=True)
    assert _display_lead(replace(state, hud_track_vehicles=(replace(lead, followed=False), selected))) is selected
    assert _display_lead(replace(state, hud_track_vehicles=())) is None
