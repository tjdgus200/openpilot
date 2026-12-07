from dataclasses import replace
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "cluster"))

from cluster_live import standby_state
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
