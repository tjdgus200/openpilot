from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "cluster"))

from cluster_config import CLUSTER_SCREEN_MODE_BATTERY, CLUSTER_SCREEN_MODE_DEFAULT, CLUSTER_SCREEN_MODE_NAV_DRIVE
from cluster_live import standby_state
from cluster_models import ModelPathPoint
from cluster_renderer import ClusterUiRenderer
from cluster_scene import build_cluster_scene, vehicle_box


@pytest.mark.parametrize("source,compact", [
    ("radarState", True), ("modelV2.leadsV3", True), ("carState", False),
    ("CAN 0x162", False), ("modelV2.leadsV3+radar:R7", True),
])
def test_existing_road_vehicle_can_reuse_ego_mesh_with_same_display_footprint(source, compact):
    renderer = object.__new__(ClusterUiRenderer)
    renderer._vehicle_model = object()
    renderer._draw_vehicle_model = Mock()
    renderer._draw_vehicle_shadow = Mock()
    renderer._draw_selected_vehicle_outline = Mock()
    renderer._draw_vehicle = Mock()
    vehicle = vehicle_box(0, 20, .1, 3.6, (255, 180, 60), False, source=source, cut_in=True, longitudinal_m=14)
    expected = renderer._compact_vehicle_display(vehicle) if compact else vehicle

    renderer._draw_scene_vehicle(vehicle, None, None, True)

    assert renderer._draw_vehicle_model.call_args.args == (expected,)
    assert renderer._draw_vehicle_shadow.call_args.args == (expected,)
    assert renderer._draw_selected_vehicle_outline.call_args.args[0] == expected
    tint = renderer._draw_vehicle_model.call_args.kwargs["tint"]
    assert tint.r > tint.g > tint.b
    renderer._draw_vehicle.assert_not_called()


@pytest.mark.parametrize("source,ident,style,enabled,asset,expected", [
    ("radarPoint", None, False, True, True, "legacy"),
    ("liveTracks", None, False, True, True, "legacy"),
    ("radarState", 0, True, True, True, "class"),
    ("radarState", 1, True, True, True, "class"),
    ("radarState", 2, True, True, True, "mesh"),
    ("radarState", 7, True, True, True, "mesh"),
    ("radarState", 2, True, True, False, "class"),
    ("radarState", None, False, True, False, "legacy"),
    ("radarState", None, False, False, True, "legacy"),
])
def test_vehicle_mesh_class_and_fallback_dispatch(source, ident, style, enabled, asset, expected):
    renderer = object.__new__(ClusterUiRenderer)
    renderer._vehicle_model = object() if asset else None
    renderer._draw_vehicle_model = Mock()
    renderer._draw_world_track_model = Mock()
    renderer._draw_vehicle_shadow = Mock()
    renderer._draw_vehicle = Mock()
    vehicle = vehicle_box(0, 20, .1, 3.6, (120, 140, 160), False, source=source, longitudinal_m=15)
    renderer._draw_scene_vehicle(vehicle, ident, object() if style else None, enabled)
    assert renderer._draw_vehicle_model.call_count == (expected == "mesh")
    assert renderer._draw_world_track_model.call_count == (expected == "class")
    assert renderer._draw_vehicle.call_count == (expected == "legacy")
    if expected == "mesh":
        drawn = renderer._draw_vehicle_model.call_args.args[0]
        assert (drawn.width_m, drawn.length_m, drawn.height_m) == renderer._classified_vehicle_dimensions(vehicle, ident)
        assert (drawn.center, drawn.forward_x, drawn.forward_y) == (vehicle.center, vehicle.forward_x, vehicle.forward_y)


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
