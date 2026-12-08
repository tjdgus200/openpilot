from dataclasses import replace
from pathlib import Path
import sys
from types import SimpleNamespace as NS

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "cluster"))

from cluster_models import DetectedVehicle
from cluster_route_replay import CORNER_RADAR_OBJECTS_EXT_FLAGS, RouteLogParser, frame_to_state
from cluster_scene import build_cluster_scene


def parser_for(car_fingerprint="KIA_PV5", *, not_car=False):
  parser = RouteLogParser(recompute_cutins=False)
  parser._update_car_params(NS(carFingerprint=car_fingerprint, notCar=not_car, brand="hyundai",
                               extFlags=CORNER_RADAR_OBJECTS_EXT_FLAGS))
  return parser


def target(track_id, source, distance, lateral, *, speed=12., measured=True):
  return NS(trackId=track_id, radarSource=source, measured=measured,
            dRel=distance, yRel=-lateral, vRel=0., vLead=speed, yvRel=0.)


def draw(parser, now, *, deduplicate=False, **changes):
  frame = parser._frame_from_car_state(NS(vEgo=12.), now)
  return build_cluster_scene(replace(frame_to_state(frame), **changes), show_track_roles=True,
                             deduplicate_radar_markers=deduplicate)


def test_corner_support_and_presence_do_not_displace_independent_front_detections():
  parser = parser_for()
  front = target(17, "frontRadar", 39., 0.1)
  corner = target(201, "corner235", 22., 2.9)
  parser._update_live_tracks(NS(points=[front, corner]), 1.)
  assert {point.radar_track_id for point in parser._radar_points_from_current_state(1.05)} == {17, 201}
  extra = DetectedVehicle("model-neighbor", 64., -3.3, source="modelV2")
  scene = draw(parser, 1.05, detected_vehicles=(extra,))
  assert any(box.front_track_id == 17 for box in scene.vehicles)
  assert any(box.label == extra.label for box in scene.vehicles)
  assert [point.radar_track_id for point in scene.radar_points] == [201]

  parser._update_live_tracks(NS(points=[front]), 1.1)
  assert [point.radar_track_id for point in parser._radar_points_from_current_state(1.15)] == [17]
  assert not parser._radar_points_from_current_state(1.15, live_tracks_current=False)
  assert not parser._radar_points_from_current_state(1.4)
  assert not parser._radar_points_from_current_state(1.)


def test_corner_body_requires_distinct_consistent_measured_samples_and_expires():
  parser = parser_for()
  moving = target(201, "corner235", 28., 2.9)
  stationary = target(202, "corner235", 28., -3.5, speed=0.)
  unmeasured = target(203, "corner235", 40., 6., measured=False)
  batch = NS(points=[moving, stationary, unmeasured])
  for sample_t in (1., 1., 1.05):
    parser._update_live_tracks(batch, sample_t)
    scene = draw(parser, sample_t)
    assert {point.radar_track_id for point in scene.radar_points} == {201, 202, 203}
    assert all(point.color == (116, 126, 136, 180) for point in scene.radar_points)
  parser._update_live_tracks(batch, 1.1)
  scene = draw(parser, 1.1)
  assert [box.radar_track_id for box in scene.vehicles if box.radar_track_id is not None] == [201]
  assert {point.radar_track_id for point in scene.radar_points} == {202, 203}
  parser._update_live_tracks(batch, 1.1)
  assert any(box.radar_track_id == 201 for box in draw(parser, 1.1).vehicles)

  parser._update_live_tracks(NS(points=[target(201, "corner235", 36., 2.9)]), 1.15)
  assert [point.radar_track_id for point in draw(parser, 1.15).radar_points] == [201]
  assert not draw(parser, 1.45).radar_points
  parser._update_live_tracks(batch, 1.5, valid=False)
  assert not parser._radar_points_from_current_state(1.5)


def test_corner_body_confirmation_supports_five_hz_source_samples():
  parser = parser_for()
  batch = NS(points=[target(201, "corner235", 28., 2.9)])
  for source_t in (1., 1.2, 1.4):
    parser._update_live_tracks(batch, source_t + 20., source_t=source_t)
  assert parser._radar_points_from_current_state(21.6, live_tracks_now_s=1.6)[0].promotion_held
  assert not parser._radar_points_from_current_state(21.7, live_tracks_now_s=1.7)


def test_corner_role_draws_immediately_and_front_summary_stays_a_marker():
  parser = parser_for()
  summary = DetectedVehicle("RF", 15., 3.1, source="CAN 0x162")
  role = DetectedVehicle("corner-cut-in", 19., 1., source="radarState", radar_track_id=201, cut_in_stage="risk")
  parser._update_live_tracks(NS(points=[target(201, "corner235", 19., 1.)]), 1.)
  scene = draw(parser, 1., detected_vehicles=(summary,), hud_track_vehicles=(role,))
  assert [box.label for box in scene.vehicles if box.radar_track_id == 201] == ["corner-cut-in"]
  assert [(point.label, point.source) for point in scene.radar_points] == [("RF", "cornerRadar")]


def test_only_compatible_corner_observations_are_collapsed_with_a_front_track():
  parser = parser_for()
  front = target(17, "frontRadar", 39., 0.1)
  overlapping = target(201, "corner235", 39.3, 0.2)
  incompatible = target(202, "corner235", 39.2, 0.2)
  incompatible.vRel = -4.
  adjacent = target(203, "corner235", 39.2, 3.)
  parser._update_live_tracks(NS(points=[front, overlapping, incompatible, adjacent]), 1.)
  scene = draw(parser, 1., deduplicate=True)
  assert [box.front_track_id for box in scene.vehicles if box.front_track_id is not None] == [17]
  assert {point.radar_track_id for point in scene.radar_points} == {202, 203}


@pytest.mark.parametrize("car_fingerprint,not_car", [("OTHER_CAR", False), ("KIA_PV5", True)])
def test_other_vehicle_and_notcar_keep_legacy_corner_feed(car_fingerprint, not_car):
  parser = parser_for(car_fingerprint, not_car=not_car)
  front = target(17, "frontRadar", 39., 0.1)
  corner = target(201, "corner235", 22., 2.9)
  parser._update_live_tracks(NS(points=[front, corner]), 1.)
  assert [point.radar_track_id for point in parser._radar_points_from_current_state(1.05)] == [201]
  assert any(box.radar_track_id == 201 for box in draw(parser, 1.05).vehicles)
