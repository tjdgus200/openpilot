import numpy as np
import pytest

from openpilot.selfdrive.navigation.route import RouteTracker


def test_rejected_gps_cannot_poison_progress_and_block_recovery():
  route = np.array([[127., 37.], [127., 37.01]])
  tracker = RouteTracker(route)
  expected = tracker.update_pose(127., 37.001)
  progress = tracker.progress
  # This far-away fix projects forward on the same long segment but must
  # never become the monotonic progress floor for later, correct fixes.
  assert tracker.update_pose(127.01, 37.008) is None
  assert tracker.progress == progress
  assert tracker.update_pose(127., 37.001) == expected


def test_invalid_first_position_does_not_seed_route_progress():
  tracker = RouteTracker(np.array([[127., 37.], [127., 37.01]]))
  assert tracker.update_pose(128., 38.) is None
  assert tracker.progress == -np.inf
  assert tracker.update_pose(127., 37.001) is not None


def test_valid_positions_preserve_original_projection_and_extrapolation():
  route = np.array([[127., 37.], [127., 37.01]])
  original, guarded = RouteTracker(route), RouteTracker(route)
  for lat in np.linspace(37., 37.005, 50):
    expected = original.pose(original.project(127., lat) + 3.)
    assert guarded.update_pose(127., lat, 3.) == pytest.approx(expected)
    assert guarded.progress == original.progress


def test_extrapolation_rejection_also_retains_previous_progress():
  tracker = RouteTracker(np.array([[127., 37.], [127., 37.01]]))
  tracker.update_pose(127., 37.001)
  progress = tracker.progress
  assert tracker.update_pose(127., 37.002, 100.) is None
  assert tracker.progress == progress


def test_aligned_window_clips_and_rotates_forward_segment_to_heading():
  # A northbound route; ask for an eastbound map heading to prove rotation.
  route = np.array([[127., 37. + i * 0.0000090437] for i in range(501)])
  tracker = RouteTracker(route)
  pose = tracker.update_pose(127., 37.002)
  assert pose is not None
  center = tracker.center
  window = tracker.aligned_window(center, 90.)
  origin = tracker._point_at(center)
  scale = np.array([111320. * np.cos(np.radians(origin[1])), 110540.])
  local = (window - origin) * scale
  assert abs(np.linalg.norm(local[0]) - 30.) < 1.
  assert abs(np.linalg.norm(local[-1]) - 260.) < 2.
  # Use the nearest forward point to +10 m, never the route's behind segment.
  ahead = local[(local[:, 1] >= -1.) & (local[:, 0] > 0.)]
  near = ahead[np.argmin(np.abs(np.linalg.norm(ahead, axis=1) - 10.))]
  bearing = np.degrees(np.arctan2(near[0], near[1])) % 360.
  assert abs(bearing - 90.) < 0.5, f'forward point bearing was {bearing}'
