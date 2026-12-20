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


def weak_model(stamp=NOW):
  md = model()
  md["timestampEof"] = stamp
  # The two inner boundaries cannot be sampled, while current radar is valid.
  md["laneLines"][1]["x"] = []
  md["laneLines"][1]["y"] = []
  md["laneLines"][2]["x"] = []
  md["laneLines"][2]["y"] = []
  return md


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
    old_scan = {"pv5FrontScanMonoTime": NOW, "points": [point(1)]}
    current_model = model()
    current_model["timestampEof"] = NOW+201_000_000
    stale_radar = project_hud_lane_traffic(current_model, old_scan,
      now_ns=NOW+201_000_000, model_event_ns=NOW+201_000_000,
      tracks_event_ns=NOW+201_000_000)
    self.assertEqual(stale_radar.reason, "stale-or-unmeasured-radar")
    skewed = project_hud_lane_traffic(model(),
      {"pv5FrontScanMonoTime": NOW-150_000_000, "points": [point(1)]},
      now_ns=NOW, model_event_ns=NOW, tracks_event_ns=NOW)
    self.assertEqual(skewed.reason, "radar-model-time-mismatch")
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

  def test_weak_geometry_keeps_fresh_measured_track_neutral(self):
    md = weak_model()
    got = project_hud_lane_traffic(md,
      {"pv5FrontScanMonoTime": NOW, "points": [point(17, 24., -.35)]},
      now_ns=NOW, model_event_ns=NOW, tracks_event_ns=NOW)
    self.assertEqual(len(got.tracks), 1)
    self.assertEqual(got.tracks[0].track_id, 17)
    self.assertEqual((got.tracks[0].forward_m, got.tracks[0].lateral_m), (24., .35))
    self.assertEqual(got.tracks[0].lane_relation, "unknown")

  def test_stable_vehicle_gets_bounded_hold_across_weak_geometry(self):
    cache = HudLaneTrafficCache()
    md = model()
    tracks = {"pv5FrontScanMonoTime": NOW, "points": [point(17, 24., .35)]}
    first = cache.project(md, tracks, now_ns=NOW, model_event_ns=NOW,
                          tracks_event_ns=NOW)
    self.assertEqual(first.tracks[0].lane_relation, "ego")
    weak = weak_model(NOW+50_000_000)
    tracks["pv5FrontScanMonoTime"] = NOW+50_000_000
    second = cache.project(weak, tracks, now_ns=NOW+50_000_000,
      model_event_ns=NOW+50_000_000, tracks_event_ns=NOW+50_000_000)
    self.assertEqual(second.tracks[0].status, "held-lane-loss")
    self.assertEqual(second.tracks[0].lane_relation, "held_vehicle")
    self.assertEqual(second.tracks[0].track_id, 17)
    self.assertEqual((second.tracks[0].forward_m, second.tracks[0].lateral_m), (24., -.35))

  def test_unknown_track_cannot_promote_itself_to_held_vehicle(self):
    cache = HudLaneTrafficCache()
    weak = weak_model()
    tracks = {"pv5FrontScanMonoTime": NOW, "points": [point(21)]}
    got = cache.project(weak, tracks, now_ns=NOW, model_event_ns=NOW,
                        tracks_event_ns=NOW)
    self.assertEqual(got.tracks[0].lane_relation, "unknown")
    weak = weak_model(NOW+50_000_000)
    tracks["pv5FrontScanMonoTime"] = NOW+50_000_000
    next_got = cache.project(weak, tracks, now_ns=NOW+50_000_000,
      model_event_ns=NOW+50_000_000, tracks_event_ns=NOW+50_000_000)
    self.assertEqual(next_got.tracks[0].lane_relation, "unknown")

  def test_hold_expires_on_new_scans_and_never_reuses_old_scan(self):
    cache = HudLaneTrafficCache()
    md = model()
    tracks = {"pv5FrontScanMonoTime": NOW, "points": [point(9)]}
    cache.project(md, tracks, now_ns=NOW, model_event_ns=NOW, tracks_event_ns=NOW)
    weak = weak_model()
    for dt in (100_000_000, 200_000_000, 301_000_000):
      weak["timestampEof"] = NOW+dt
      tracks["pv5FrontScanMonoTime"] = NOW+dt
      got = cache.project(weak, tracks, now_ns=NOW+dt,
        model_event_ns=NOW+dt, tracks_event_ns=NOW+dt)
    self.assertEqual(got.tracks[0].lane_relation, "unknown")

    # A new model frame with the same frozen radar scan cannot extend the hold.
    frozen = {"pv5FrontScanMonoTime": NOW+301_000_000, "points": [point(9)]}
    weak["timestampEof"] = NOW+550_000_000
    got = cache.project(weak, frozen, now_ns=NOW+550_000_000,
      model_event_ns=NOW+550_000_000, tracks_event_ns=NOW+550_000_000)
    self.assertEqual(got.tracks, ())

  def test_cache_rejects_out_of_order_sources_and_resets_discontinuity(self):
    cache = HudLaneTrafficCache()
    md = model()
    tracks = {"pv5FrontScanMonoTime": NOW, "points": [point(3)]}
    cache.project(md, tracks, now_ns=NOW, model_event_ns=NOW, tracks_event_ns=NOW)
    weak = weak_model(NOW+40_000_000)
    tracks["pv5FrontScanMonoTime"] = NOW-10_000_000
    old = cache.project(weak, tracks, now_ns=NOW+40_000_000,
      model_event_ns=NOW+40_000_000, tracks_event_ns=NOW-10_000_000)
    self.assertEqual(old.tracks[0].lane_relation, "unknown")
    tracks["pv5FrontScanMonoTime"] = NOW+60_000_000
    weak = weak_model(NOW+60_000_000)
    recovered = cache.project(weak, tracks, now_ns=NOW+60_000_000,
      model_event_ns=NOW+60_000_000, tracks_event_ns=NOW+60_000_000)
    self.assertEqual(recovered.tracks[0].lane_relation, "unknown")

  def test_small_jitter_is_smoothed_but_jump_and_reused_id_clear_hold(self):
    cache = HudLaneTrafficCache()
    md = model()
    tracks = {"pv5FrontScanMonoTime": NOW, "points": [point(5, 20., 0.)]}
    cache.project(md, tracks, now_ns=NOW, model_event_ns=NOW, tracks_event_ns=NOW)
    md2 = model()
    md2["timestampEof"] = NOW+50_000_000
    tracks["pv5FrontScanMonoTime"] = NOW+50_000_000
    tracks["points"] = [point(5, 20., .12)]
    jitter = cache.project(md2, tracks, now_ns=NOW+50_000_000,
      model_event_ns=NOW+50_000_000, tracks_event_ns=NOW+50_000_000)
    self.assertLess(abs(jitter.tracks[0].lateral_m), .12)
    md3 = model()
    md3["timestampEof"] = NOW+100_000_000
    tracks["pv5FrontScanMonoTime"] = NOW+100_000_000
    tracks["points"] = [point(5, 20., 4.)]
    jumped = cache.project(md3, tracks, now_ns=NOW+100_000_000,
      model_event_ns=NOW+100_000_000, tracks_event_ns=NOW+100_000_000)
    self.assertNotEqual(jumped.tracks[0].lane_relation, "held_vehicle")

  def test_outside_road_and_radar_error_never_hold_prior_lane(self):
    cache = HudLaneTrafficCache()
    md = model()
    tracks = {"pv5FrontScanMonoTime": NOW, "points": [point(6)]}
    cache.project(md, tracks, now_ns=NOW, model_event_ns=NOW, tracks_event_ns=NOW)
    outside = model()
    outside["timestampEof"] = NOW+50_000_000
    tracks["pv5FrontScanMonoTime"] = NOW+50_000_000
    tracks["points"] = [point(6, 20., -9.)]
    got = cache.project(outside, tracks, now_ns=NOW+50_000_000,
      model_event_ns=NOW+50_000_000, tracks_event_ns=NOW+50_000_000)
    self.assertEqual(got.tracks[0].lane_relation, "outside_road")
    self.assertNotEqual(got.tracks[0].lane_relation, "held_vehicle")

    weak = weak_model(NOW+100_000_000)
    tracks["pv5FrontScanMonoTime"] = NOW+100_000_000
    tracks["points"] = [point(6)]
    tracks["errors"] = {"radarFault": True}
    failed = cache.project(weak, tracks, now_ns=NOW+100_000_000,
      model_event_ns=NOW+100_000_000, tracks_event_ns=NOW+100_000_000)
    self.assertEqual(failed.reason, "radar-error")
    tracks["errors"] = {}
    weak["timestampEof"] = NOW+150_000_000
    tracks["pv5FrontScanMonoTime"] = NOW+150_000_000
    recovered = cache.project(weak, tracks, now_ns=NOW+150_000_000,
      model_event_ns=NOW+150_000_000, tracks_event_ns=NOW+150_000_000)
    self.assertEqual(recovered.tracks[0].lane_relation, "unknown")

  def test_alternating_synthetic_lane_confidence_keeps_track_identity(self):
    cache = HudLaneTrafficCache()
    tracks = {"pv5FrontScanMonoTime": NOW,
      "points": [point(44, 32., -2.7)]}
    relations = []
    for i, confidence in enumerate((.95, .12, .93, .15, .91)):
      stamp = NOW+i*50_000_000
      md = model() if confidence > .5 else weak_model(stamp)
      md["timestampEof"] = stamp
      tracks["pv5FrontScanMonoTime"] = stamp
      got = cache.project(md, tracks, now_ns=stamp, model_event_ns=stamp,
                          tracks_event_ns=stamp)
      relations.append((got.tracks[0].track_id, got.tracks[0].lane_relation))
    self.assertTrue(all(tid == 44 for tid, _ in relations))
    self.assertEqual(relations[0][1], "right_adjacent")
    self.assertEqual(relations[1][1], "held_vehicle")

  @staticmethod
  def _frame(cache, ms, points, *, strong=False, delay=0, md=None):
    t = NOW + ms * 1_000_000
    md = md or (model() if strong else weak_model(t))
    md["timestampEof"] = t
    tracks = {"pv5FrontScanMonoTime": t, "points": points}
    return cache.project(md, tracks, now_ns=t + delay, model_event_ns=t, tracks_event_ns=t,
                         suppress_outside_road=True).tracks

  def test_cached_hold_deadline_and_current_scan_required(self):
    cache = HudLaneTrafficCache()
    pts = [point(7)]
    self._frame(cache, 0, pts, strong=True)
    self._frame(cache, 100, pts)
    self.assertEqual(self._frame(cache, 200, pts)[0].lane_relation, "held_vehicle")
    self.assertEqual(self._frame(cache, 200, pts, delay=100_000_000)[0].lane_relation, "held_vehicle")
    self.assertEqual(self._frame(cache, 200, pts, delay=100_000_001)[0].lane_relation, "unknown")
    for lost in ([], [point(7, measured=False)], [point(7), point(7, radarSource="scc")]):
      cache.reset()
      self._frame(cache, 0, pts, strong=True)
      self.assertFalse(self._frame(cache, 50, lost))
      self.assertEqual(self._frame(cache, 100, pts)[0].lane_relation, "unknown")

  def test_road_edge_excludes_even_when_lanes_are_weak(self):
    cache = HudLaneTrafficCache()
    pts = [point(1, y=-3.)]
    self._frame(cache, 0, pts, strong=True)
    md = weak_model()
    md["roadEdges"][1] = line(2.7)
    self.assertFalse(self._frame(cache, 50, pts, md=md))
    self.assertEqual(self._frame(cache, 100, pts)[0].lane_relation, "unknown")

  def test_sustained_motion_without_lanes_hysteresis_and_recycled_id(self):
    cache = HudLaneTrafficCache()
    for ms in range(0, 251, 50):
      p, = self._frame(cache, ms, [point(8, vRel=0., vLead=4.)])
      self.assertEqual(p.lane_relation, "moving_vehicle" if ms == 250 else "unknown")
      self.assertIsNone(p.lane_unit)
    p, = self._frame(cache, 300, [point(8, vRel=-1., vLead=3.)])
    self.assertEqual(p.lane_relation, "moving_vehicle")
    p, = self._frame(cache, 350, [point(8, vRel=-2., vLead=2.)])
    self.assertEqual(p.lane_relation, "unknown")
    for ms in range(400, 701, 50):
      p, = self._frame(cache, ms, [point(8, vRel=0., vLead=5.)])
    self.assertEqual(p.lane_relation, "moving_vehicle")
    p, = self._frame(cache, 750, [point(8, x=23., vRel=0., vLead=5.)])
    self.assertEqual(p.lane_relation, "unknown")

  def test_stationary_or_missing_speed_never_promotes_by_duration(self):
    cache = HudLaneTrafficCache()
    for ms in range(0, 501, 50):
      pts = [point(0, 20. - ms * .01, vLead=0., vRel=-10.), point(1, vRel=0.),
             point(2, vLead=float("nan"), vRel=0.), point(3, vLead=12.)]
      result = self._frame(cache, ms, pts)
      self.assertEqual([p.lane_relation for p in result], ["unknown"] * 4)


if __name__ == "__main__":
  unittest.main()
