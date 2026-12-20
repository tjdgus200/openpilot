from dataclasses import replace
from pathlib import Path
import sys
from unittest import TestCase

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "cluster"))

from cluster_config import EGO_FORWARD_M, LIGHT_CLUSTER_THEME, VEHICLE_LENGTH_M
from cluster_models import LaneMarking, ModelPathPoint, SimulatorInput
from cluster_scene import (
    DRIVING_ASPHALT_COLOR,
    DRIVING_BSD_COLOR,
    DRIVING_LANE_COLOR,
    DRIVING_LEAD_BRAKE_COLOR,
    DRIVING_UNKNOWN_LANE_COLOR,
    build_cluster_scene,
    cluster_scene_state_key,
    render_scene_forward_m,
    driving_bsd_vehicle_cues,
    vehicle_box,
)
from cluster_simulator import ClusterSimulator


def model_line(x_m):
    return tuple(ModelPathPoint(forward, x_m) for forward in (0.0, 4.0, 20.0, 60.0))


def measured_markings():
    return tuple(
        LaneMarking(offset, model_points=model_line(lateral), model_index=index)
        for index, (offset, lateral) in enumerate(((-1.5, -3.8), (-.5, -1.), (.5, 1.), (1.5, 3.8)))
    )


def road_state(**changes):
    state = replace(
        ClusterSimulator().update(SimulatorInput(), 0.0),
        lanes=(),
        world_lane_markings=measured_markings(),
        left_lane_probability=.90,
        right_lane_probability=.90,
        left_road_edge_points=model_line(-4.5),
        right_road_edge_points=model_line(4.5),
        highlight_lane_offset=None,
        onroad=True,
    )
    return replace(state, **changes)


def warning_strips(state, color, *, enabled=True):
    return tuple(
        strip for strip in build_cluster_scene(state, show_road_surface=enabled).highlight_lanes
        if strip.color == color
    )


class TestDrivingRoadAppearance(TestCase):
    def test_asphalt_requires_ordered_current_edges_and_stays_dark_in_light_theme(self):
        state = road_state()
        dark_asphalt = build_cluster_scene(state, theme=LIGHT_CLUSTER_THEME, show_road_surface=True).road_surface
        self.assertEqual(dark_asphalt.color, DRIVING_ASPHALT_COLOR)
        self.assertTrue(dark_asphalt.left)
        self.assertFalse(build_cluster_scene(state).road_surface.left)
        for change in (
            {"left_road_edge_points": ()},
            {"road_edges_fresh": False},
            {"right_road_edge_points": (
                ModelPathPoint(0.0, 4.5), ModelPathPoint(.101, -4.6),
                ModelPathPoint(.2, 4.5), ModelPathPoint(60.0, 4.5),
            )},
        ):
            with self.subTest(change=change):
                scene = build_cluster_scene(replace(state, **change), show_road_surface=True)
                self.assertFalse(scene.road_surface.left)

    def test_bsd_vehicle_cues_share_strip_gates_and_do_not_add_tracks(self):
        state = road_state(bsd_left=True, bsd_right=True)
        scene = build_cluster_scene(state, show_road_surface=True)
        left, right = scene.bsd_vehicle_cues
        self.assertEqual((left.strip, right.strip), warning_strips(state, DRIVING_BSD_COLOR))
        self.assertLess(left.vehicle.center.x, 0.0)
        self.assertGreater(right.vehicle.center.x, 0.0)
        for cue in (left, right):
            self.assertLess(cue.vehicle.center.y, EGO_FORWARD_M - VEHICLE_LENGTH_M * .8)
            self.assertGreaterEqual(cue.vehicle.center.y, cue.strip.left[0].y)
            self.assertLessEqual(cue.vehicle.center.y, cue.strip.left[-1].y)
            self.assertIsNone(cue.vehicle.longitudinal_m)
            self.assertIsNone(cue.measured_index)
            self.assertNotIn(cue.vehicle, scene.vehicles)
        no_warnings = build_cluster_scene(replace(state, road_edges_fresh=False), show_road_surface=True)
        self.assertFalse(no_warnings.bsd_vehicle_cues)
        self.assertEqual(scene.planned_path, no_warnings.planned_path)
        self.assertEqual(scene.radar_points, no_warnings.radar_points)

    def test_bsd_reuses_only_a_measured_vehicle_in_the_rear_quarter(self):
        state = road_state(bsd_left=True, bsd_right=True)
        left, right = warning_strips(state, DRIVING_BSD_COLOR)
        center = (left.left[0].x + left.right[0].x) * .5
        measured = vehicle_box(0, left.left[-1].y, 0, 3.5, (255, 255, 255), False,
                               source="radarPoint", radar_track_id=21, center_x_m_override=center)
        ahead = replace(measured, center=replace(measured.center, y=EGO_FORWARD_M + 1))
        summary = replace(measured, label="LR", source="carState", radar_track_id=None)
        left_cue, right_cue = driving_bsd_vehicle_cues((left, right), (ahead, summary, measured), 3.5)
        self.assertEqual(left_cue.measured_index, 2)
        self.assertIs(left_cue.vehicle, measured)
        self.assertIsNone(right_cue.measured_index)

    def test_amber_corridor_is_inside_the_ego_lane_and_ends_at_tracked_distance(self):
        state = road_state(
            lead_braking=True, lead_braking_distance_m=14.0, lead_braking_lateral_m=.3,
            model_path=(ModelPathPoint(0.0, 0.0), ModelPathPoint(9.0, .5), ModelPathPoint(30.0, .8)),
        )
        strip, = warning_strips(state, DRIVING_LEAD_BRAKE_COLOR)
        self.assertAlmostEqual(strip.left[0].y, EGO_FORWARD_M)
        self.assertAlmostEqual(strip.left[-1].y, render_scene_forward_m(14.0, state))
        self.assertLess(max(point.x for point in strip.right), 1.0)
        self.assertGreater(min(point.x for point in strip.left), -1.0)

        for change in (
            {"lead_braking": False},
            {"lead_braking_distance_m": None},
            {"lead_braking_lateral_m": 1.7},
            {"left_lane_probability": .39},
            {"model_path": ()},
            {"world_lane_geometry_fresh": False},
            {"road_edges_fresh": False},
        ):
            with self.subTest(change=change):
                self.assertEqual(warning_strips(replace(state, **change), DRIVING_LEAD_BRAKE_COLOR), ())
        self.assertFalse(warning_strips(state, DRIVING_LEAD_BRAKE_COLOR, enabled=False))

    def test_amber_corridor_stops_before_the_model_path_leaves_ego_lane(self):
        state = road_state(
            lead_braking=True, lead_braking_distance_m=20.0, lead_braking_lateral_m=0.0,
            model_path=(ModelPathPoint(0.0, 0.0), ModelPathPoint(4.0, .2), ModelPathPoint(10.0, 2.0)),
        )
        strip, = warning_strips(state, DRIVING_LEAD_BRAKE_COLOR)
        self.assertLessEqual(strip.right[-1].y, render_scene_forward_m(4.0, state))

    def test_bsd_uses_same_side_near_body_clearance_and_only_the_rear_adjacent_road(self):
        state = road_state(bsd_left=True, bsd_right=True)
        left, right = warning_strips(state, DRIVING_BSD_COLOR)
        self.assertTrue(all(-3.8 < point.x < -1.0 for point in (*left.left, *left.right)))
        self.assertTrue(all(1.0 < point.x < 3.8 for point in (*right.left, *right.right)))
        self.assertTrue(all(point.y < EGO_FORWARD_M - VEHICLE_LENGTH_M / 2 for point in (*left.left, *right.left)))

        left_far = list(state.world_lane_markings)
        left_far[1] = replace(left_far[1], model_points=model_line(-1.4))
        no_left = replace(state, world_lane_markings=tuple(left_far), left_signal=True)
        self.assertEqual(warning_strips(no_left, DRIVING_BSD_COLOR), (right,))
        self.assertEqual(warning_strips(replace(state, right_lane_probability=.26), DRIVING_BSD_COLOR), (left,))
        self.assertFalse(warning_strips(replace(state, bsd_left=False, bsd_right=False, left_blindspot=True), DRIVING_BSD_COLOR))
        self.assertFalse(warning_strips(replace(state, road_edges_fresh=False), DRIVING_BSD_COLOR))
        self.assertFalse(warning_strips(state, DRIVING_BSD_COLOR, enabled=False))

        narrowed = replace(state, right_road_edge_points=model_line(3.0))
        bounded_left, bounded_right = warning_strips(narrowed, DRIVING_BSD_COLOR)
        self.assertEqual(bounded_left, left)
        self.assertTrue(all(point.x < 3.0 for point in bounded_right.right))
        edge_blocks_lane = replace(state, right_road_edge_points=model_line(2.0))
        self.assertEqual(warning_strips(edge_blocks_lane, DRIVING_BSD_COLOR), (left,))

    def test_native_line_identity_follows_model_index_and_unknown_stays_gray(self):
        left, right = measured_markings()[1:3]
        shifted = (replace(left, offset=.6, style="dashed"), replace(right, offset=1.6, style="solid"))
        state = road_state(world_lane_markings=shifted, left_native_lane_kind="solid", right_native_lane_kind="dashed",
                           road_edges_fresh=False)
        scene = build_cluster_scene(state, show_road_surface=True)
        self.assertFalse(scene.road_surface.left)
        lane_strip, = (strip for strip in scene.lane_markings if strip.color == DRIVING_LANE_COLOR)
        # Only the dashed lane contributes multiple collapsed strip joins.
        dashed_joins = [a for a, b in zip(lane_strip.left, lane_strip.right, strict=True) if a == b and a.x > 0.0]
        self.assertGreater(len(dashed_joins), 2)
        unknown = build_cluster_scene(replace(state, right_native_lane_kind="unknown"), show_road_surface=True)
        marking, = (strip for strip in unknown.lane_markings if strip.color == DRIVING_UNKNOWN_LANE_COLOR)
        self.assertTrue(all(point.x > 0 for point in (*marking.left, *marking.right)))
        self.assertLess(max(b.x - a.x for a, b in zip(marking.left, marking.right, strict=True)), .10)
        stale = build_cluster_scene(replace(state, world_lane_geometry_fresh=False), show_road_surface=True)
        self.assertFalse(stale.lane_markings)

    def test_warning_inputs_invalidate_an_existing_scene_key(self):
        state = road_state(bsd_left=True, lead_braking=True)
        initial = cluster_scene_state_key(state)
        for change in (
            {"bsd_left": False, "bsd_right": True},
            {"world_lane_geometry_fresh": False},
            {"road_edges_fresh": False},
            {"left_lane_probability": 0.1},
            {"lead_braking": False},
            {"lead_braking_distance_m": 15.0, "lead_braking_lateral_m": 0.0},
        ):
            with self.subTest(change=change):
                self.assertNotEqual(initial, cluster_scene_state_key(replace(state, **change)))


class TestDrivingBsdProjection(TestCase):
    @staticmethod
    def renderer_and_cues(mode, state, zoom, viewport_offset=0, panel_layout=0):
        import math
        from unittest.mock import patch

        import pyray as rl

        from cluster_renderer import ClusterUiRenderer

        renderer = ClusterUiRenderer(screen_mode=mode)
        renderer.set_panel_layout(panel_layout)
        scene = renderer._scene_for_state(state, False, renderer._current_theme())
        p, t = scene.camera.position, scene.camera.target
        fovy = math.degrees(2 * math.atan(math.tan(math.radians(scene.camera.fovy_deg) / 2) / zoom))
        camera = rl.Camera3D(rl.Vector3(p.x, p.y, p.z), rl.Vector3(t.x, t.y, t.z), rl.Vector3(0, 0, 1),
                             fovy, rl.CameraProjection.CAMERA_PERSPECTIVE)
        with (patch.object(rl, "draw_rectangle_rec") as draw,
              patch.object(rl, "draw_rectangle_rounded") as glyph):
            renderer._draw_bsd_edge_tabs(*renderer._bsd_edge_cues(scene, camera, viewport_offset))
        return renderer, scene, camera, [call.args[0] for call in draw.call_args_list], glyph.call_args_list

    def test_zoom_tab_tracks_the_adjacent_lane_projection_and_clears_with_bsd(self):
        import pyray as rl

        from cluster_config import CLUSTER_SCREEN_MODE_NAV_DRIVE, DESIGN_HEIGHT, DESIGN_WIDTH

        state = road_state(bsd_left=True, bsd_right=True)
        _, normal_scene, normal_camera, normal_cues, normal_glyphs = self.renderer_and_cues(
            CLUSTER_SCREEN_MODE_NAV_DRIVE, state, 1.0,
        )
        self.assertFalse(normal_cues)
        self.assertFalse(normal_glyphs)
        self.assertEqual(len(normal_scene.bsd_vehicle_cues), 2)

        def project(v):
            return rl.get_world_to_screen_ex(
                rl.Vector3(v.x + normal_scene.scene_shift_x_m, v.y, v.z), normal_camera, DESIGN_WIDTH, DESIGN_HEIGHT,
            )

        ego = normal_scene.vehicles[0]
        for cue in normal_scene.bsd_vehicle_cues:
            self.assertGreater(project(cue.vehicle.center).y - project(ego.center).y, 30)
            self.assertLess(project(cue.vehicle.center).y, DESIGN_HEIGHT)

        for camera_mode, near_clipped_zoom in ((0, 1.5), (1, 1.25)):
            camera_state = replace(state, camera_view_mode=camera_mode)
            _, _, _, modest_cues, _ = self.renderer_and_cues(CLUSTER_SCREEN_MODE_NAV_DRIVE, camera_state, near_clipped_zoom)
            self.assertEqual(len(modest_cues), 2 if camera_mode == 0 else 0)
            for zoom in (1.75, 2.0):
                with self.subTest(camera=camera_mode, zoom=zoom):
                    _, scene, camera, cues, glyphs = self.renderer_and_cues(CLUSTER_SCREEN_MODE_NAV_DRIVE, camera_state, zoom)
                    left_cue, right_cue = cues
                    clipped_tabs = []
                    for cue, tab in zip(scene.bsd_vehicle_cues, cues, strict=True):
                        v = cue.vehicle.center
                        center = rl.get_world_to_screen_ex(
                            rl.Vector3(v.x + scene.scene_shift_x_m, v.y, v.z), camera, DESIGN_WIDTH, DESIGN_HEIGHT,
                        )
                        if center.y >= DESIGN_HEIGHT - 4:
                            clipped_tabs.append(tab)
                    if camera_mode == 1 and zoom == 2.0:
                        self.assertEqual(len(clipped_tabs), 2)
                    self.assertEqual(len(glyphs), 2 * len(clipped_tabs))
                    for body, tab in zip(glyphs[::2], clipped_tabs, strict=True):
                        rect, _, _, color = body.args
                        self.assertGreater(color.r, color.g)
                        self.assertEqual(rect.x < DESIGN_WIDTH / 2, tab.x < DESIGN_WIDTH / 2)
                        self.assertAlmostEqual(rect.y + rect.height, DESIGN_HEIGHT - 3)
                    self.assertLess(left_cue.x + left_cue.width, DESIGN_WIDTH / 2)
                    self.assertGreater(right_cue.x, DESIGN_WIDTH / 2)

                    def edge_x(vertices, y):
                        near, far = (rl.get_world_to_screen_ex(
                            rl.Vector3(v.x + scene.scene_shift_x_m, v.y, v.z), camera, DESIGN_WIDTH, DESIGN_HEIGHT,
                        ) for v in vertices)
                        return far.x + (near.x - far.x) * (y - far.y) / (near.y - far.y)

                    warnings = (strip for strip in scene.highlight_lanes if strip.color == DRIVING_BSD_COLOR)
                    for cue, strip in zip(cues, warnings, strict=True):
                        self.assertEqual(cue.height, 10)
                        self.assertEqual(cue.y + cue.height, DESIGN_HEIGHT)
                        for y in (cue.y, cue.y + cue.height):
                            self.assertGreaterEqual(cue.x + .001, edge_x(strip.left, y))
                            self.assertLessEqual(cue.x + cue.width - .001, edge_x(strip.right, y))

        _, _, _, stale_cues, stale_glyphs = self.renderer_and_cues(
            CLUSTER_SCREEN_MODE_NAV_DRIVE, replace(state, road_edges_fresh=False), 2.0,
        )
        self.assertFalse(stale_cues)
        self.assertFalse(stale_glyphs)
        _, _, _, legacy_cues, legacy_glyphs = self.renderer_and_cues(
            CLUSTER_SCREEN_MODE_NAV_DRIVE,
            replace(state, bsd_left=False, bsd_right=False, left_blindspot=True, right_signal=True), 2.0,
        )
        self.assertFalse(legacy_cues)
        self.assertFalse(legacy_glyphs)

    def test_edge_tab_clip_stops_at_the_battery_panel_on_either_layout(self):
        from cluster_config import CLUSTER_PANEL_LAYOUT_DRIVING_RIGHT, CLUSTER_SCREEN_MODE_BATTERY, CLUSTER_SCREEN_MODE_NAV_DRIVE
        from cluster_renderer import CAMERA_BACKGROUND_W, NAVI_LIVE_PANEL_W

        state = road_state(bsd_left=True, bsd_right=True)
        _, _, _, full_cues, _ = self.renderer_and_cues(CLUSTER_SCREEN_MODE_NAV_DRIVE, state, 2.0)
        left_cue, right_cue = full_cues
        shift = int(CAMERA_BACKGROUND_W - right_cue.x - right_cue.width / 2)
        _, _, _, left_layout, _ = self.renderer_and_cues(CLUSTER_SCREEN_MODE_BATTERY, state, 2.0, shift)
        self.assertEqual(len(left_layout), 2)
        self.assertAlmostEqual(left_layout[-1].x + left_layout[-1].width, CAMERA_BACKGROUND_W, delta=.001)

        shift = int(NAVI_LIVE_PANEL_W - left_cue.x - left_cue.width / 2)
        _, _, _, right_layout, _ = self.renderer_and_cues(
            CLUSTER_SCREEN_MODE_BATTERY, state, 2.0, shift, CLUSTER_PANEL_LAYOUT_DRIVING_RIGHT,
        )
        self.assertEqual(len(right_layout), 2)
        self.assertAlmostEqual(right_layout[0].x, NAVI_LIVE_PANEL_W, delta=.001)
