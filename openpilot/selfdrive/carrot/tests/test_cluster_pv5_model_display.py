from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "cluster"))

from cluster_config import RADAR_TO_CAMERA_M
from cluster_models import DetectedVehicle, RadarPoint
from cluster_route_replay import RouteLogParser, blend_frames, frame_to_state
from cluster_scene import build_cluster_scene, hud_tracks_for_scene


START_NS = 10_000_000_000


def model_frame(*, fingerprint="KIA_PV5", not_car=False, current_prob=.9, compact=False, current_horizon=0.,
                ego_mps=20., lead_mps=15.):
    parser = RouteLogParser()
    parser._update_car_params(SimpleNamespace(carFingerprint=fingerprint, notCar=not_car))
    leads = [
        SimpleNamespace(prob=prob, x=(distance + RADAR_TO_CAMERA_M,), y=(lateral,), v=(lead_mps,))
        for prob, distance, lateral in ((current_prob, 34., 1.), (.99, 17., -2.), (.99, 25., 3.))
    ]
    if not compact:
        for lead, horizon in zip(leads, (current_horizon, 2., 4.), strict=True):
            lead.probTime = horizon
    model = SimpleNamespace(leadsV3=leads, velocity=SimpleNamespace(x=(ego_mps,)))
    parser._update_model_v2(model, START_NS / 1e9, hud_stamp=START_NS)
    return parser


def car_frame(parser, offset_ns=0, *, model_alive=True, ego_mps=20.):
    now_ns = START_NS + offset_ns
    car = SimpleNamespace(canValid=True, canTimeout=False, gearShifter="drive", gasPressed=False, vEgo=ego_mps)
    return parser._frame_from_car_state(
        car, now_ns / 1e9, hud_now_ns=now_ns, hud_car_stamp=now_ns,
        hud_alive={"modelV2": model_alive, "radarState": True, "liveTracks": True},
    )


def scene_vehicles(frame, *, world=True):
    scene = build_cluster_scene(frame_to_state(frame), show_road_surface=world)
    return tuple(vehicle for vehicle in scene.vehicles if vehicle.label)


@pytest.mark.parametrize("compact", [False, True])
def test_pv5_world_shows_only_current_model_hypothesis(compact):
    frame = car_frame(model_frame(compact=compact))
    assert [vehicle.label for vehicle in scene_vehicles(frame)] == ["M1"]
    assert {vehicle.label for vehicle in scene_vehicles(frame, world=False)} == {"M1", "M2", "M3"}


@pytest.mark.parametrize("params, offset, alive", [
    ({"current_prob": .49}, 0, True),
    ({"current_horizon": 2.}, 0, True),
    ({}, 251_000_000, True),
    ({}, 0, False),
])
def test_pv5_world_does_not_promote_future_or_stale_model(params, offset, alive):
    assert not scene_vehicles(car_frame(model_frame(**params), offset, model_alive=alive))


@pytest.mark.parametrize("fingerprint, not_car", [("KIA_EV6", False), ("KIA_PV5", True)])
def test_other_cars_keep_legacy_model_heads(fingerprint, not_car):
    frame = car_frame(model_frame(fingerprint=fingerprint, not_car=not_car))
    assert {vehicle.label for vehicle in scene_vehicles(frame)} == {"M1", "M2", "M3"}


@pytest.mark.parametrize("followed, track", [(True, 17), (False, 17), (False, None)])
def test_pv5_world_keeps_one_radar_role_and_independent_cutin(followed, track):
    frame = car_frame(model_frame())
    anchor = DetectedVehicle(
        "L1", 32., 1.1, "radarState", relative_speed_mps=-4., primary=True,
        radar_track_id=track, front_track_id=track, followed=followed, traffic_caution="caution",
    )
    cutin = DetectedVehicle("T88", 19., -1.5, "radarState", radar_track_id=88, cut_in_stage="confirmed")
    vehicles = {item.label: item for item in scene_vehicles(replace(frame, hud_track_vehicles=(anchor, cutin)))}
    assert set(vehicles) == {"L1", "T88"}
    assert vehicles["L1"].longitudinal_m == 32.
    assert vehicles["L1"].followed is followed
    assert vehicles["L1"].traffic_caution == "caution"
    assert vehicles["T88"].cut_in_stage == "confirmed"


def test_pv5_world_uses_raw_measured_front_radar_and_keeps_different_motion():
    frame = car_frame(model_frame())
    point = RadarPoint("T17", 32., 1.1, "liveTracks", relative_speed_mps=-4., absolute_speed_kph=57.6,
                       valid=1, front_track_id=17, radar_track_id=17)
    state = frame_to_state(replace(frame, radar_points=(point,)))
    scene = build_cluster_scene(state, show_road_surface=True)
    draws = [item for item in (*scene.vehicles, *scene.radar_points) if item.label]
    assert [item.label for item in draws] == ["T17"]
    assert draws[0].longitudinal_m == 32.
    other = replace(point, relative_speed_mps=2., absolute_speed_kph=79.2)
    scene = build_cluster_scene(replace(state, radar_points=(other,)), show_road_surface=True)
    assert {item.label for item in (*scene.vehicles, *scene.radar_points) if item.label} == {"M1", "T17"}
    assert not next(item for item in scene.vehicles if item.label == "M1").followed


def test_stopped_pv5_world_keeps_one_body_at_best_measured_front_track():
    frame = car_frame(model_frame(ego_mps=0., lead_mps=0.), ego_mps=0.)
    point = RadarPoint("T17", 33., 1., "liveTracks", relative_speed_mps=0., absolute_speed_kph=0.,
                       valid=1, front_track_id=17, radar_track_id=17)
    unmeasured = replace(point, label="T16", longitudinal_m=34., valid=0, front_track_id=None, radar_track_id=16)
    second = replace(point, label="T18", longitudinal_m=31.5, front_track_id=18, radar_track_id=18)
    frame = replace(frame, radar_points=(second, unmeasured, point))
    scene = build_cluster_scene(frame_to_state(frame), show_road_surface=True)
    traffic_bodies = {item.label: item for item in scene.vehicles if item.label}
    assert set(traffic_bodies) == {"T17"}
    body = traffic_bodies["T17"]
    assert body.longitudinal_m == 33.
    assert body.front_track_id == 17
    assert not (body.followed or body.cut_in_stage or body.traffic_caution)
    assert {item.label for item in scene.radar_points} == {"T16", "T18"}


def test_nonfinite_radar_role_does_not_suppress_current_model():
    frame = car_frame(model_frame())
    anchor = DetectedVehicle(
        "L1", float("nan"), 1., "radarState", relative_speed_mps=-5., radar_track_id=17, followed=True,
    )
    vehicles, _ = hud_tracks_for_scene(frame_to_state(replace(frame, hud_track_vehicles=(anchor,))))
    assert any(vehicle.label == "M1" for vehicle in vehicles)


def test_pv5_world_keeps_model_vehicle_separate_from_nearby_cutin_role():
    frame = car_frame(model_frame())
    cutin = DetectedVehicle("T88", 34., 1.1, "radarState", relative_speed_mps=-5.,
                            radar_track_id=88, front_track_id=88, cut_in_stage="confirmed")
    point = RadarPoint("T88", 34., 1.1, "liveTracks", relative_speed_mps=-5., valid=1,
                       front_track_id=88, radar_track_id=88)
    vehicles = {item.label: item for item in scene_vehicles(replace(
        frame, hud_track_vehicles=(cutin,), radar_points=(point,),
    ))}
    assert set(vehicles) == {"M1", "T88"}
    assert vehicles["T88"].cut_in_stage == "confirmed"
    assert not vehicles["M1"].cut_in_stage


def test_pv5_world_replay_expires_model_evidence_inside_car_state_gap():
    parser = model_frame()
    left, right = car_frame(parser), car_frame(parser, 600_000_000)
    assert not scene_vehicles(blend_frames(left, right, .45))
