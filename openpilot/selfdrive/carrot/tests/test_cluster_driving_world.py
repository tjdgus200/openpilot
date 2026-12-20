from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "cluster"))

from cluster_config import CLUSTER_SCREEN_MODE_BATTERY, CLUSTER_SCREEN_MODE_DEFAULT, CLUSTER_SCREEN_MODE_NAV_DRIVE
from cluster_live import standby_state
from cluster_models import ModelPathPoint
import cluster_renderer
from cluster_renderer import ClusterUiRenderer
from cluster_scene import build_cluster_scene, vehicle_box


@pytest.mark.parametrize("source", ["radarState", "modelV2.leadsV3", "carState", "CAN 0x162", "modelV2.leadsV3+radar:R7"])
def test_followed_road_vehicle_reuses_ego_mesh_without_outline(source):
    renderer = object.__new__(ClusterUiRenderer)
    renderer._vehicle_model = object()
    renderer._draw_shared_vehicle_mesh = Mock()
    renderer._draw_vehicle_shadow = Mock()
    renderer._draw_selected_vehicle_outline = Mock()
    renderer._draw_vehicle = Mock()
    vehicle = replace(vehicle_box(0, 20, .1, 3.6, (255, 180, 60), False,
                                  source=source, primary=True, longitudinal_m=14), followed=True)
    renderer._draw_scene_vehicle(vehicle, None, None, True)

    center, fx, fy, dimensions, tint = renderer._draw_shared_vehicle_mesh.call_args.args
    assert (center, fx, fy) == (vehicle.center, vehicle.forward_x, vehicle.forward_y)
    assert dimensions == renderer._traffic_vehicle_dimensions(vehicle, None)
    shadow, = renderer._draw_vehicle_shadow.call_args.args
    assert shadow.center == vehicle.center
    assert (shadow.width_m, shadow.length_m, shadow.height_m) == dimensions
    assert (tint.r, tint.g, tint.b) == cluster_renderer.TRAFFIC_BODY_FOLLOWED
    renderer._draw_selected_vehicle_outline.assert_not_called()
    renderer._draw_vehicle.assert_not_called()


@pytest.mark.parametrize("source,ident,style,enabled,asset,expected", [
    ("unknown", None, False, True, True, "legacy"),
    ("radarPoint", None, False, True, False, "body"),
    ("liveTracks", None, False, True, False, "body"),
    ("radarState", 0, True, True, True, "class"),
    ("radarState", 1, True, True, True, "class"),
    ("radarState", 2, True, True, True, "ego"),
    ("radarState", 7, True, True, True, "ego"),
    ("radarState", 2, False, True, True, "ego"),
    ("radarState", 2, True, True, False, "class"),
    ("radarState", None, False, True, False, "body"),
    ("radarState", None, False, False, True, "legacy"),
])
def test_vehicle_mesh_class_and_fallback_dispatch(source, ident, style, enabled, asset, expected):
    renderer = object.__new__(ClusterUiRenderer)
    renderer._vehicle_model = object() if asset else None
    renderer._draw_shared_vehicle_mesh = Mock()
    renderer._draw_world_track_model = Mock()
    renderer._draw_traffic_vehicle_faces = Mock()
    renderer._draw_vehicle_shadow = Mock()
    renderer._draw_vehicle = Mock()
    vehicle = vehicle_box(0, 20, .1, 3.6, (120, 140, 160), False, source=source, longitudinal_m=15)
    model = object() if style else None
    renderer._draw_scene_vehicle(vehicle, ident, model, enabled)
    assert renderer._draw_shared_vehicle_mesh.call_count == (expected == "ego")
    assert renderer._draw_world_track_model.call_count == (expected == "class")
    assert renderer._draw_traffic_vehicle_faces.call_count == (expected == "body")
    assert renderer._draw_vehicle.call_count == (expected == "legacy")
    if expected == "ego":
        center, fx, fy, dimensions, tint = renderer._draw_shared_vehicle_mesh.call_args.args
        assert dimensions == renderer._traffic_vehicle_dimensions(vehicle, ident)
        assert (center, fx, fy) == (vehicle.center, vehicle.forward_x, vehicle.forward_y)
        assert (tint.r, tint.g, tint.b) == cluster_renderer.TRAFFIC_BODY_NEUTRAL
    if expected == "class" and ident in cluster_renderer.ROAD_VEHICLE_CLASS_IDS:
        assert renderer._draw_world_track_model.call_args.args[:2] == (model, vehicle)
        tint = renderer._draw_world_track_model.call_args.args[2]
        assert (tint.r, tint.g, tint.b) == cluster_renderer.TRAFFIC_BODY_NEUTRAL


@pytest.mark.parametrize("followed,stage,severity,expected", [
    (False, "", "", cluster_renderer.TRAFFIC_BODY_NEUTRAL),
    (False, "risk", "", cluster_renderer.TRAFFIC_BODY_RISK),
    (True, "risk", "", cluster_renderer.TRAFFIC_BODY_FOLLOWED),
    (True, "confirmed", "", cluster_renderer.TRAFFIC_BODY_CAUTION),
    (True, "", "caution", cluster_renderer.TRAFFIC_BODY_CAUTION),
    (True, "confirmed", "critical", cluster_renderer.TRAFFIC_BODY_CRITICAL),
])
def test_warning_keeps_ego_mesh_geometry_and_draws_one_prioritized_body_tint(followed, stage, severity, expected):
    renderer = object.__new__(ClusterUiRenderer)
    renderer._vehicle_model = object()
    renderer._draw_shared_vehicle_mesh = Mock()
    renderer._draw_traffic_vehicle_faces = Mock()
    renderer._draw_world_track_model = Mock()
    renderer._draw_vehicle_shadow = Mock()
    vehicle = vehicle_box(0., 20., 0., 3.6, (120, 140, 160), False,
                          source="radarState", longitudinal_m=15., primary=True, front_track_id=42)
    class_model = object()

    renderer._draw_scene_vehicle(vehicle, 2, class_model, True)
    baseline, = renderer._draw_shared_vehicle_mesh.call_args_list
    renderer._draw_shared_vehicle_mesh.reset_mock()
    colored = replace(vehicle, followed=followed, cut_in_stage=stage, traffic_caution=severity)
    renderer._draw_scene_vehicle(colored, 2, class_model, True)

    painted, = renderer._draw_shared_vehicle_mesh.call_args_list
    assert painted.args[:4] == baseline.args[:4]
    tint = painted.args[4]
    assert (tint.r, tint.g, tint.b) == expected
    renderer._draw_traffic_vehicle_faces.assert_not_called()
    renderer._draw_world_track_model.assert_not_called()


@pytest.mark.parametrize("theme", ["dark", "light"])
@pytest.mark.parametrize("severity,body", [
    ("", cluster_renderer.TRAFFIC_BODY_FOLLOWED),
    ("critical", cluster_renderer.TRAFFIC_BODY_CRITICAL),
])
def test_followed_vehicle_metrics_use_contrasting_winning_body_tint(theme, severity, body, monkeypatch):
    renderer = ClusterUiRenderer(screen_mode=CLUSTER_SCREEN_MODE_BATTERY, theme_mode=theme)
    renderer._draw_vehicle_metric_labels = Mock()
    monkeypatch.setattr(cluster_renderer, "world_to_screen_label_anchor",
                        lambda *_: SimpleNamespace(x=300., y=150.))
    vehicle = replace(vehicle_box(0., 20., 0., 3.6, (120, 140, 160), False,
                                  label="L1", source="radarState", longitudinal_m=15., absolute_speed_kph=55.,
                                  primary=True), followed=True, traffic_caution=severity)

    renderer._draw_vehicle_badges((vehicle,), object(), traffic_lane_width_m=3.6)
    labels, = renderer._draw_vehicle_metric_labels.call_args.args
    label, = labels
    assert label.color == cluster_renderer.traffic_vehicle_label_color(body, dark=theme == "dark")
    assert [line.text for line in label.lines] == ["15 m", "55 km/h"]


@pytest.mark.parametrize("mode", [CLUSTER_SCREEN_MODE_BATTERY, CLUSTER_SCREEN_MODE_NAV_DRIVE])
def test_camera_vehicle_uses_small_filled_body_without_frame(mode, monkeypatch):
    renderer = object.__new__(ClusterUiRenderer)
    renderer.screen_mode = mode
    renderer._camera_overlay_screen_xy = Mock(return_value=(200., 230.))
    renderer._camera_overlay_track_frame = Mock(return_value=cluster_renderer.rl.Rectangle(140., 150., 120., 100.))
    renderer._vehicle_overlay_label = Mock(return_value="")
    triangle = Mock()
    frame = Mock()
    monkeypatch.setattr(cluster_renderer.rl, "draw_triangle", triangle)
    monkeypatch.setattr(cluster_renderer.rl, "draw_rectangle_rounded_lines_ex", frame)
    car = replace(vehicle_box(0., 20., 0., 3.6, (120, 140, 160), False,
                              source="radarState", longitudinal_m=15.),
                  followed=True, cut_in_stage="confirmed", traffic_caution="critical")
    renderer._draw_camera_overlay_vehicle(car, object(), 0., 0)
    triangles = [call.args for call in triangle.call_args_list]
    assert len(triangles) == 4
    body = cluster_renderer.TRAFFIC_BODY_CRITICAL
    shades = [tuple(getattr(args[3], channel) for channel in "rgb") for args in triangles]
    assert shades == [tuple(round(.74 * channel) for channel in body)] * 2 + [body] * 2
    xs = [p.x for args in triangles for p in args[:3]]
    ys = [p.y for args in triangles for p in args[:3]]
    assert max(xs) - min(xs) == cluster_renderer.CAMERA_TRAFFIC_BODY_MAX_WIDTH_PX
    assert max(ys) - min(ys) == cluster_renderer.CAMERA_TRAFFIC_BODY_MAX_HEIGHT_PX
    frame.assert_not_called()


def test_traffic_vehicle_size_grows_with_distance_without_double_compaction():
    renderer = ClusterUiRenderer(screen_mode=CLUSTER_SCREEN_MODE_BATTERY)
    car = vehicle_box(0., 20., 0., 3.6, (120, 140, 160), False, source="radarState", longitudinal_m=6.7)
    sizes = [renderer._traffic_vehicle_dimensions(replace(car, longitudinal_m=d), ident)
             for d in (6.7, 14., 30., 60.) for ident in (None, 2)]
    assert sizes[::2] == sizes[1::2]  # Classification alone does not shrink a car.
    old = renderer._compact_vehicle_display(car)
    assert sizes[0][0] > old.width_m * 1.30
    assert sizes[0][2] > old.height_m * 1.80
    assert sizes[0][1] < car.length_m * .70
    for close, far in zip(sizes[::2], sizes[2::2], strict=False):
        assert all(near_axis < far_axis for near_axis, far_axis in zip(close, far, strict=True))
    assert renderer._traffic_vehicle_dimensions(replace(car, longitudinal_m=100.), 2) == sizes[-1]


def test_traffic_footprint_and_label_share_dimensions_for_rotated_vehicle_in_narrow_lane():
    renderer = ClusterUiRenderer(screen_mode=CLUSTER_SCREEN_MODE_NAV_DRIVE)
    car = replace(vehicle_box(0., 20., 0., 3.6, (120, 140, 160), False,
                              source="radarState", longitudinal_m=28.),
                  front_track_id=42, forward_x=1., forward_y=0., right_x=0., right_y=-1.)
    renderer.hud_track_classes = {42: 2}
    renderer._draw_traffic_vehicle = Mock()
    renderer._draw_vehicle_shadow = Mock()
    renderer._draw_scene_vehicle(car, 2, None, True, 2.4)

    drawn, dimensions, _, _ = renderer._draw_traffic_vehicle.call_args.args
    assert drawn.center == car.center
    width, length, height = dimensions
    assert length <= 2.4 * .82
    assert width < renderer._traffic_vehicle_dimensions(car, 2, 3.6)[0]
    shadow, = renderer._draw_vehicle_shadow.call_args.args
    assert shadow.center == car.center
    assert (shadow.width_m, shadow.length_m, shadow.height_m) == dimensions
    assert renderer._track_label_height(car, car.height_m, 2.4) == pytest.approx(.035 + height)
    unknown = cluster_renderer.RadarPointMarker(car.center, .12, (0, 0, 0, 255), "T88", 28., 0., front_track_id=88)
    assert renderer._track_label_height(unknown, unknown.center.z, 2.4) == unknown.center.z


def test_drive_meshes_scope_excludes_offroad_reverse_park_camera_and_other_modes():
    renderer = object.__new__(ClusterUiRenderer)
    state = replace(standby_state(), onroad=True, gear_text="D")
    for mode in (CLUSTER_SCREEN_MODE_BATTERY, CLUSTER_SCREEN_MODE_NAV_DRIVE):
        renderer.screen_mode = mode
        assert renderer._uses_driving_world_meshes(state)
        assert not renderer._uses_driving_world_meshes(replace(state, gear_text="P"))
        assert not renderer._uses_driving_world_meshes(replace(state, pv5_hud_gear="R"))
        assert not renderer._uses_driving_world_meshes(replace(state, onroad=False))
        assert not renderer._uses_driving_world_meshes(replace(state, surround_view_active=True))
        assert not renderer._uses_driving_world_meshes(replace(state, camera_view_mode=2))
    renderer.screen_mode = CLUSTER_SCREEN_MODE_DEFAULT
    assert not renderer._uses_driving_world_meshes(state)


def test_road_fill_uses_both_ordered_edges_and_remains_opt_in():
    state = replace(standby_state(),
                    left_road_edge_points=(ModelPathPoint(1., -4.), ModelPathPoint(25., -4.), ModelPathPoint(50., -4.)),
                    right_road_edge_points=(ModelPathPoint(1., 4.), ModelPathPoint(25., 4.), ModelPathPoint(50., 4.)))
    assert not build_cluster_scene(state).road_surface.left
    scene = build_cluster_scene(state, show_road_surface=True)
    assert scene.road_surface.left
    assert all(l.x < r.x and l.z < 0 for l, r in zip(scene.road_surface.left, scene.road_surface.right, strict=True))
    assert not build_cluster_scene(replace(state, left_road_edge_points=()), show_road_surface=True).road_surface.left
    crossed = replace(state, right_road_edge_points=(ModelPathPoint(1., 4.), ModelPathPoint(30., -5.), ModelPathPoint(50., -5.)))
    assert not build_cluster_scene(crossed, show_road_surface=True).road_surface.left


def test_cached_road_surface_expires_without_erasing_stale_model_edges():
    renderer = ClusterUiRenderer(screen_mode=CLUSTER_SCREEN_MODE_BATTERY)
    state = replace(standby_state(), onroad=True, gear_text="D", lanes=(),
                    left_road_edge_points=(ModelPathPoint(1., -3.), ModelPathPoint(25., -3.)),
                    right_road_edge_points=(ModelPathPoint(1., 3.), ModelPathPoint(25., 3.)))
    theme = renderer._current_theme()
    fresh_scene = renderer._scene_for_state(state, False, theme)
    assert fresh_scene.road_surface.left
    stale = replace(state, road_edges_fresh=False)
    stale_scene = renderer._scene_for_state(stale, False, theme)
    assert stale_scene is not fresh_scene and not stale_scene.road_surface.left
    assert stale_scene.road_edges == fresh_scene.road_edges
    assert renderer._scene_for_state(state, False, theme).road_surface.left
