from dataclasses import replace
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "cluster"))

from cluster_config import CLUSTER_CAMERA_VIEW_MODE_ROAD_CAMERA, CLUSTER_RADAR_DISPLAY_DETAIL
from cluster_live import standby_state
from cluster_models import DetectedVehicle, RadarPoint
from cluster_scene import build_cluster_scene


def live_track(track_id, distance_m, lateral_m, speed_mps=-2.0, **changes):
  return RadarPoint(f"T{track_id}", distance_m, lateral_m, "liveTracks", relative_speed_mps=speed_mps,
                    front_track_id=track_id, radar_track_id=track_id, **changes)


def draw(state, *, labeled=(), track_roles=True, deduplicate=True):
  return build_cluster_scene(state, labeled_front_points=labeled, show_track_roles=track_roles,
                             deduplicate_radar_markers=deduplicate)


@pytest.mark.parametrize("camera", (0, CLUSTER_CAMERA_VIEW_MODE_ROAD_CAMERA))
@pytest.mark.parametrize("track_roles", (False, True))
def test_overlapping_hud_markers_keep_one_in_world_and_camera(camera, track_roles):
  state = replace(standby_state(), onroad=True, camera_view_mode=camera, radar_display_mode=CLUSTER_RADAR_DISPLAY_DETAIL,
                  radar_points=(live_track(31, 30.0, 0.2), live_track(32, 30.2, 0.3)))
  assert len(draw(state, track_roles=track_roles, deduplicate=False).radar_points) == 2
  scene = draw(state, track_roles=track_roles)
  assert [point.radar_track_id for point in scene.radar_points] == [31]
  assert len(state.radar_points) == 2


def test_hud_overlap_keeps_distinct_distance_lanes_motion_and_does_not_chain():
  state = replace(standby_state(), radar_display_mode=CLUSTER_RADAR_DISPLAY_DETAIL, radar_points=(
    live_track(31, 30.0, 0.2),
    live_track(32, 30.8, 0.3),
    live_track(33, 31.6, 0.2),
    live_track(34, 30.1, 2.6),
    live_track(35, 30.2, 0.3, speed_mps=4.0),
    live_track(36, 30.4, 0.3, lateral_speed_mps=-2.0),
    live_track(37, 31.05, 0.3, speed_mps=None),
    live_track(38, 31.5, 0.3, lateral_speed_mps=2.0),
  ))
  scene = draw(state)
  assert {item.front_track_id for item in (*scene.radar_points, *scene.vehicles)
          if item.front_track_id is not None} == {31, 33, 34, 35, 36, 37, 38}


def test_hud_overlap_keeps_the_followed_lead_and_independent_risk_roles():
  lead = DetectedVehicle("L1", 30.0, 0.2, "radarState", relative_speed_mps=-2.0, primary=True,
                         followed=True, front_track_id=31, radar_track_id=31, traffic_caution="critical")
  nearby_risk = live_track(35, 30.3, 0.2, cut_in_stage="confirmed", traffic_caution="caution")
  state = replace(standby_state(), hud_track_vehicles=(lead,), radar_display_mode=CLUSTER_RADAR_DISPLAY_DETAIL,
                  radar_points=(live_track(32, 30.2, 0.3), nearby_risk))
  scene = draw(state)
  tracks = {item.radar_track_id: item for item in (*scene.vehicles, *scene.radar_points)
            if item.radar_track_id is not None}
  assert tracks.keys() == {31, 35}
  box, point = tracks[31], tracks[35]
  assert (box.radar_track_id, box.primary, box.followed, box.traffic_caution) == (31, True, True, "critical")
  assert (point.radar_track_id, point.cut_in_stage, point.traffic_caution) == (35, "confirmed", "caution")


def test_restored_class_keeps_its_measured_anchor_without_redrawing_a_corner_duplicate():
  front = live_track(34, 32.0, 2.8)
  separate_class = live_track(35, 32.3, 2.9)
  corner = RadarPoint("RF", 32.1, 2.95, "cornerRadar", relative_speed_mps=-2.0)
  state = replace(standby_state(), radar_display_mode=CLUSTER_RADAR_DISPLAY_DETAIL, radar_points=(corner, front))
  scene = draw(state, labeled=(front,))
  assert [point.front_track_id for point in scene.radar_points] == [34]
  assert not any(box.label == corner.label for box in scene.vehicles)
  assert scene.radar_points[0].lateral_m == front.lateral_m

  distinct = draw(state, labeled=(front, separate_class))
  assert {point.front_track_id for point in distinct.radar_points} == {34, 35}
