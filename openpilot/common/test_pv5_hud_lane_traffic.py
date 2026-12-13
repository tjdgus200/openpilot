import unittest

from openpilot.common.pv5_hud_lane_traffic import (
  HudLaneTrafficCache, MODEL_TTL_NS, project_hud_lane_traffic,
)

NOW = 10_000_000_000


def line(offset, slope=0.):
  xs = [0., 10., 20., 40., 80., 100.]
  return {"x": xs, "y": [offset + slope*x for x in xs]}


def model(curve=0., probs=None, edges=None, edge_stds=None):
  return {"timestampEof": NOW, "frameId": 1,
          "laneLines": [line(y, curve) for y in (-5.4, -1.8, 1.8, 5.4)],
          "laneLineProbs": probs or [.9, .95, .95, .9],
          "laneLineStds": [.2]*4,
          "roadEdges": edges or [line(-7.), line(7.)],
          "roadEdgeStds": edge_stds or [.2, .2]}


def point(tid, x=20., y=0., **kw):
  return {"trackId": tid, "dRel": x, "yRel": y, "measured": True,
          "radarSource": "frontRadar", **kw}


def run(md=None, points=(), **kw):
  tracks = {"pv5FrontScanMonoTime": NOW, "points": list(points)}
  args = dict(now_ns=NOW, model_event_ns=NOW, tracks_event_ns=NOW)
  args.update(kw)
  return project_hud_lane_traffic(md or model(), tracks, **args)


class HudLaneTrafficTests(unittest.TestCase):
  def test_measured_coordinate_is_not_center_snapped(self):
    got, = run(points=[point(4, 10., -.6304)]).tracks
    self.assertEqual((got.forward_m, got.lateral_m), (10., .6304))
    self.assertEqual(got.lane_relation, "ego")

  def test_curve_alignment_and_front_radar_origin_offset(self):
    got, = run(model(curve=.02), [point(4, 20., 2.5)]).tracks
    self.assertEqual(got.forward_m, 20.)
    self.assertEqual(got.lane_relation, "left_adjacent")
    self.assertEqual(got.lateral_m, -2.5)

  def test_boundary_band_is_neutral(self):
    got, = run(points=[point(1, 10., -1.8)]).tracks
    self.assertEqual(got.lane_relation, "unknown")
    self.assertEqual(got.status, "ambiguous-boundary")

  def test_outer_lane_requires_qualified_confidence(self):
    md = model(probs=[.2, .95, .95, .9])
    got, = run(md, [point(1, 10., 4.)]).tracks
    self.assertEqual(got.lane_relation, "unknown")

  def test_road_edge_conflict_makes_lane_neutral(self):
    md = model(edges=[line(-.5), line(7.)])
    got, = run(md, [point(1, 10., 0.)]).tracks
    self.assertEqual(got.lane_relation, "unknown")

  def test_outside_road_suppression_is_optional(self):
    tracks = [point(1, 10., -9.)]
    visible, = run(points=tracks).tracks
    self.assertEqual(visible.lane_relation, "outside_road")
    self.assertEqual(run(points=tracks, suppress_outside_road=True).tracks, ())

  def test_track_zero_is_valid_but_duplicate_identity_across_sources_is_not(self):
    got, = run(points=[point(0)]).tracks
    self.assertEqual(got.track_id, 0)
    result = run(points=[point(8), point(8, radarSource="scc")])
    self.assertEqual(result.tracks, ())

  def test_source_range_fault_and_time_guards(self):
    self.assertEqual(run(points=[point(1, 1.99), point(2, 80.01),
                                point(3, radarSource="scc"),
                                point(4, measured=False)]).tracks, ())
    stale = run(points=[point(1)], now_ns=NOW+201_000_000)
    self.assertEqual(stale.reason, "stale-model")
    tracks = {"pv5FrontScanMonoTime": NOW, "points": [point(1)],
              "errors": {"radarFault": True}}
    got = project_hud_lane_traffic(model(), tracks, now_ns=NOW,
      model_event_ns=NOW, tracks_event_ns=NOW)
    self.assertEqual(got.reason, "radar-error")

  def test_capnp_like_lane_arrays_are_read_once_per_frame(self):
    class Counted:
      def __init__(self, values): self.values, self.nreads = values, 0
      def __len__(self): return len(self.values)
      def __getitem__(self, i): self.nreads += 1; return self.values[i]
    lines, arrays = [], []
    for y in (-5.4, -1.8, 1.8, 5.4):
      x, yy = Counted([0., 10., 20., 40., 80., 100.]), Counted([y]*6)
      lines.append(type("Line", (), {"x": x, "y": yy})())
      arrays.extend((x, yy))
    edges = [type("Line", (), {"x": Counted([0., 10., 20., 40., 80., 100.]),
      "y": Counted([-7.]*6)})(), type("Line", (), {"x": Counted([0., 10., 20., 40., 80., 100.]),
      "y": Counted([7.]*6)})()]
    md = type("Model", (), {"timestampEof": NOW, "laneLines": lines,
      "laneLineProbs": [.9, .95, .95, .9], "laneLineStds": [.2]*4,
      "roadEdges": edges, "roadEdgeStds": [.2, .2]})()
    tracks = type("Tracks", (), {"pv5FrontScanMonoTime": NOW,
      "points": [point(1, 10., 0.), point(2, 20., .2)]})()
    result = project_hud_lane_traffic(md, tracks, now_ns=NOW,
      model_event_ns=NOW, tracks_event_ns=NOW)
    self.assertEqual(len(result.tracks), 2)
    self.assertTrue(all(a.nreads == 6 for a in arrays))

  def test_cache_reuses_one_source_frame_without_rereading_geometry(self):
    class Counted:
      def __init__(self, values): self.values, self.nreads = values, 0
      def __len__(self): return len(self.values)
      def __getitem__(self, i): self.nreads += 1; return self.values[i]
    md = model()
    arrays = []
    for lane in md["laneLines"] + md["roadEdges"]:
      lane["x"], lane["y"] = Counted(lane["x"]), Counted(lane["y"])
      arrays.extend((lane["x"], lane["y"]))
    tracks = {"pv5FrontScanMonoTime": NOW, "points": [point(1)]}
    cache = HudLaneTrafficCache()
    args = dict(now_ns=NOW, model_event_ns=NOW, tracks_event_ns=NOW)
    first = cache.project(md, tracks, **args)
    # Same source timestamps mean a mutable builder object is not a new frame.
    md["laneLines"][1]["y"] = [4.]*6
    tracks["points"][0]["dRel"] = 30.
    second = cache.project(md, tracks, now_ns=NOW+1, model_event_ns=NOW,
                           tracks_event_ns=NOW)
    self.assertIs(second, first)
    self.assertEqual(second.tracks[0].forward_m, 20.)
    self.assertTrue(all(a.nreads == 6 for a in arrays))

  def test_cache_invalidates_when_source_stamp_changes(self):
    cache = HudLaneTrafficCache()
    md, tracks = model(), {"pv5FrontScanMonoTime": NOW, "points": [point(1)]}
    first = cache.project(md, tracks, now_ns=NOW, model_event_ns=NOW,
                          tracks_event_ns=NOW)
    tracks["points"][0]["dRel"] = 30.
    md["timestampEof"] = NOW + 1
    second = cache.project(md, tracks, now_ns=NOW+1, model_event_ns=NOW+1,
                           tracks_event_ns=NOW)
    self.assertIsNot(second, first)
    self.assertEqual(second.tracks[0].forward_m, 30.)

  def test_cache_clears_immediately_on_invalid_or_stale_input(self):
    cache = HudLaneTrafficCache()
    md, tracks = model(), {"pv5FrontScanMonoTime": NOW, "points": [point(1)]}
    first = cache.project(md, tracks, now_ns=NOW, model_event_ns=NOW,
                          tracks_event_ns=NOW)
    invalid = cache.project(md, tracks, now_ns=NOW+1, model_event_ns=NOW,
                            tracks_event_ns=NOW, tracks_valid=False)
    self.assertEqual(invalid.status, "unknown")
    self.assertEqual(invalid.tracks, ())
    tracks["points"][0]["dRel"] = 31.
    recovered = cache.project(md, tracks, now_ns=NOW+2, model_event_ns=NOW,
                              tracks_event_ns=NOW)
    self.assertIsNot(recovered, first)
    self.assertEqual(recovered.tracks[0].forward_m, 31.)
    stale = cache.project(md, tracks, now_ns=NOW+MODEL_TTL_NS+1,
                          model_event_ns=NOW, tracks_event_ns=NOW)
    self.assertEqual(stale.status, "unknown")
    self.assertEqual(stale.tracks, ())

  def test_cache_rechecks_future_inputs_and_resets_on_clock_reversal(self):
    cache = HudLaneTrafficCache()
    future_model = model()
    future_model["timestampEof"] = NOW + 10
    tracks = {"pv5FrontScanMonoTime": NOW + 10, "points": [point(1)]}
    future = cache.project(future_model, tracks, now_ns=NOW,
                           model_event_ns=NOW+10, tracks_event_ns=NOW+10)
    self.assertEqual(future.status, "unknown")
    current = cache.project(future_model, tracks, now_ns=NOW+10,
                            model_event_ns=NOW+10, tracks_event_ns=NOW+10)
    self.assertEqual(current.status, "projected")
    old_now = 1_000_000_000
    reconnect_model = model()
    reconnect_model["timestampEof"] = old_now
    reconnect_tracks = {"pv5FrontScanMonoTime": old_now, "points": [point(2)]}
    reconnect = cache.project(reconnect_model, reconnect_tracks, now_ns=old_now,
      model_event_ns=old_now, tracks_event_ns=old_now)
    self.assertEqual(reconnect.status, "projected")
    self.assertEqual(reconnect.tracks[0].track_id, 2)


if __name__ == "__main__":
  unittest.main()
