from types import SimpleNamespace as NS
import unittest

import numpy as np

from hud_ar_road import ArRoadSource, View
from openpilot.common.transformations.camera import DEVICE_CAMERAS, view_frame_from_device_frame
from openpilot.common.transformations.orientation import rot_from_euler


RECT = (0, 0, 1920, 480)
EOF_NS = 10_000_000_000
SHIFT_NS = 100_000_000_000
FID = 200
WIDE_FID = 412
LOCAL_EOF = (EOF_NS + SHIFT_NS) / 1e9
NOW = LOCAL_EOF + .15


def line(xs, y=0):
  return NS(x=xs, y=np.full_like(xs, y), z=np.zeros_like(xs))


def lead(track=41, d=22., y=0., v=-3., speed=17., **fields):
  values = dict(status=True, radar=True, radarTrackId=track, dRel=d, yRel=y, vRel=v, vLead=speed)
  return NS(**(values | fields))


class Snapshot:
  def __init__(self):
    self.source_monotonic_offset_ns = -SHIFT_NS
    self.data = {
      'carParams': NS(carFingerprint='KIA_PV5', notCar=False),
      'liveCalibration': NS(calStatus='calibrated', rpyCalib=(0., 0., 0.), height=(1.6,)),
      'carState': NS(vEgo=20.),
      'cameraOdometry': NS(frameId=FID, timestampEof=EOF_NS, trans=(20., 0., 0.), rot=(0., 0., 0.)),
      'modelV2': None,
      'radarState': None,
      'longitudinalPlan': None,
    }
    self.valid = dict.fromkeys(self.data, True)
    self.alive = dict.fromkeys(self.data, True)
    self.recv_time = dict.fromkeys(self.data, NOW - .02)
    self.generations = dict.fromkeys(self.data, EOF_NS + 30_000_000)
    self.publish(FID, EOF_NS)

  def __getitem__(self, service):
    return self.data[service]

  def publish(self, fid, eof_ns, offset=0.0):
    xs = np.linspace(0., 85., 33)
    mono = eof_ns + 30_000_000
    self.data['modelV2'] = NS(frameId=fid, timestampEof=eof_ns, position=line(xs, offset),
                              laneLines=[line(xs, y + offset) for y in (-5.4, -1.8, 1.8, 5.4)],
                              laneLineProbs=(.2, .9, .9, .2), leadsV3=())
    self.data['cameraOdometry'].frameId = fid
    self.data['cameraOdometry'].timestampEof = eof_ns
    self.data['radarState'] = NS(mdMonoTime=mono, carStateMonoTime=mono, leadOne=lead())
    self.generations['radarState'] = mono + 5_000_000
    self.data['longitudinalPlan'] = NS(modelMonoTime=mono, trafficState=0)
    self.generations['modelV2'] = mono
    self.generations['carState'] = mono


def capture(fid=FID, eof=EOF_NS, stamp=LOCAL_EOF, size=(1344, 760)):
  return (fid, eof, stamp, *size)


class TestArRoad(unittest.TestCase):
  def setUp(self):
    self.sm = Snapshot()
    self.source = ArRoadSource()

  def test_aspect_fit_matches_all_four_source_edges_and_projection(self):
    for (w, h), focal in [((1344, 760), 1141.5), ((1928, 1208), 2648.)]:
      view = View.for_frame(w, h, RECT)
      x, y, draw_w, draw_h = view.picture()
      self.assertGreater(x, 0.)
      self.assertAlmostEqual(y, 0.)
      self.assertAlmostEqual(draw_w, RECT[3] * w / h)
      self.assertAlmostEqual(draw_h, RECT[3])
      self.assertAlmostEqual(x + draw_w / 2, RECT[2] / 2)

      source_corners = np.array(((0., 0.), (w, 0.), (w, h), (0., h)))
      ray_y, ray_z = ((source_corners - (w / 2, h / 2)) * 10. / focal).T
      np.testing.assert_allclose(view.points(10., ray_y, ray_z),
                                 ((x, y), (x + draw_w, y), (x + draw_w, y + draw_h), (x, y + draw_h)),
                                 atol=1e-10)
      self.assertAlmostEqual(view.metre(10.), focal * draw_h / h / 10.)
      native_pixel = (w / 2 + focal * .1, h / 2 + focal * .15)
      preview_pixel = np.asarray(native_pixel) / (w, h) * (384, 240)
      panel_pixel = np.asarray((x, y)) + preview_pixel / (384, 240) * (draw_w, draw_h)
      np.testing.assert_allclose(view.points(10., 1., 1.5), panel_pixel)
    self.assertIsNone(View.for_frame(384, 240, RECT))

  def test_aspect_fit_uses_width_in_narrow_offset_destination(self):
    rect = (20, 40, 640, 640)
    height = 640 * 760 / 1344
    view = View.for_frame(1344, 760, rect)
    np.testing.assert_allclose(view.picture(), (20, 40 + (640 - height) / 2, 640, height))
    np.testing.assert_allclose(view.points(10., 0., 0.), (340, 360))

  def test_camera_mounting_pitch_moves_projected_horizon_without_moving_picture(self):
    straight = View.for_frame(1344, 760, RECT)
    tilted = View.for_frame(1344, 760, RECT, rpy=(0.0, 0.05, 0.0))
    self.assertEqual(straight.picture(), tilted.picture())
    self.assertLess(tilted.points(20., 0., 0.)[1], straight.points(20., 0., 0.)[1])

  def test_wide_lens_matches_ui_rotation_and_aspect_fit_picture(self):
    rpy = (.023, -.031, .041)
    wide_rpy = (.015, .047, -.027)
    point = np.array([10., 1., 1.5])
    view_from_calib = view_frame_from_device_frame @ rot_from_euler(wide_rpy) @ rot_from_euler(rpy)
    for device in (('tici', 'ar0231'), ('tizi', 'os04c10')):
      camera = DEVICE_CAMERAS[device].ecam
      view = View.for_frame(*camera.size, RECT, rpy, wide=True, wide_rpy=wide_rpy)
      pixel = camera.intrinsics @ view_from_calib @ point
      x, y, draw_w, draw_h = view.picture()
      expected = np.array((x, y)) + (pixel[:2] / pixel[2] / camera.size) * (draw_w, draw_h)
      np.testing.assert_allclose(view.points(*point), expected)
      self.assertEqual(view.picture(), View.for_frame(*camera.size, RECT, wide=True).picture())
    self.assertIsNone(View.for_frame(384, 240, RECT, wide=True))

  def test_wide_pair_uses_extra_frame_and_original_model_marks(self):
    self.sm['modelV2'].frameIdExtra = WIDE_FID
    self.sm['liveCalibration'].wideFromDeviceEuler = (0., .05, 0.)
    self.source.update(self.sm, NOW)
    narrow, _ = self.source.scene(capture(), RECT, NOW)
    wide_capture = capture(WIDE_FID, EOF_NS + 13_000_000, LOCAL_EOF + .013)
    road, view = self.source.scene(wide_capture, RECT, NOW, wide=True)
    self.assertIs(road, narrow)
    self.assertAlmostEqual(view.focal, 425.25)
    self.assertLess(view.points(20., 0., 0.)[1], RECT[3] / 2)
    self.assertIsNotNone(road.lead)
    for bad in (capture(), capture(WIDE_FID + 1, EOF_NS + 13_000_000, LOCAL_EOF + .013),
                capture(WIDE_FID, EOF_NS + 20_000_001, LOCAL_EOF + .020000001),
                capture(WIDE_FID, EOF_NS - 20_000_001, LOCAL_EOF - .020000001),
                capture(WIDE_FID, EOF_NS, LOCAL_EOF - .16),
                capture(WIDE_FID, EOF_NS, LOCAL_EOF, size=(1344, 759))):
      self.assertIsNone(self.source.scene(bad, RECT, NOW, wide=True))
    self.assertIsNone(self.source.scene(wide_capture, RECT, LOCAL_EOF + .351, wide=True))

    self.sm.publish(FID + 1, EOF_NS + 50_000_000, offset=2.)
    self.sm['modelV2'].frameIdExtra = WIDE_FID + 1
    self.source.update(self.sm, NOW)
    self.assertIs(self.source.scene(wide_capture, RECT, NOW, wide=True)[0], road)

  def test_wide_validity_preserves_narrow_and_cache_is_lens_specific(self):
    self.sm['modelV2'].frameIdExtra = FID
    self.sm['liveCalibration'].wideFromDeviceEuler = (0., 0., 0.)
    self.source.update(self.sm, NOW)
    _, narrow = self.source.scene(capture(), RECT, NOW)
    _, wide = self.source.scene(capture(), RECT, NOW, wide=True)
    self.assertAlmostEqual(narrow.focal, 1141.5)
    self.assertAlmostEqual(wide.focal, 425.25)
    self.assertAlmostEqual(self.source.scene(capture(), RECT, NOW)[1].focal, narrow.focal)

    # A newer calibration may be invalid even before another model publication.
    self.sm['liveCalibration'].wideFromDeviceEuler = (0., float('nan'), 0.)
    self.source.update(self.sm, NOW)
    self.assertIsNone(self.source.scene(capture(), RECT, NOW, wide=True))
    self.assertIsNotNone(self.source.scene(capture(), RECT, NOW))

  def test_wide_requires_calibration_extra_id_and_capture_before_model(self):
    for invalid_rpy in (None, (), (0., 0.), (0., float('inf'), 0.), (0., 1., 0.), (0., 10., 0.)):
      with self.subTest(invalid_rpy=invalid_rpy):
        self.sm['modelV2'].frameIdExtra = WIDE_FID
        self.sm['liveCalibration'].wideFromDeviceEuler = invalid_rpy
        self.source = ArRoadSource()
        self.source.update(self.sm, NOW)
        self.assertIsNone(self.source.scene(capture(WIDE_FID), RECT, NOW, wide=True))
        self.assertIsNotNone(self.source.scene(capture(), RECT, NOW))
    self.sm['liveCalibration'].wideFromDeviceEuler = (0., 0., 0.)
    for invalid_fid in (None, 0, -1, 2**32, float(WIDE_FID)):
      with self.subTest(invalid_fid=invalid_fid):
        self.sm['modelV2'].frameIdExtra = invalid_fid
        self.source = ArRoadSource()
        self.source.update(self.sm, NOW)
        self.assertIsNone(self.source.scene(capture(WIDE_FID), RECT, NOW, wide=True))
        self.assertIsNotNone(self.source.scene(capture(), RECT, NOW))
    self.sm['modelV2'].frameIdExtra = WIDE_FID
    self.sm.generations['modelV2'] = EOF_NS + 9_000_000
    self.source = ArRoadSource()
    self.source.update(self.sm, NOW)
    self.assertIsNone(self.source.scene(capture(WIDE_FID, EOF_NS + 10_000_000, LOCAL_EOF + .01), RECT, NOW, wide=True))

  def test_exact_pair_and_future_model_never_replace_it(self):
    self.source.update(self.sm, NOW)
    road, view = self.source.scene(capture(), RECT, NOW)
    self.assertAlmostEqual(view.u0, 960)
    self.assertAlmostEqual(view.v0, 240)
    self.assertAlmostEqual(road.height, 1.6)
    self.assertTrue(np.allclose(road.path, 0))
    self.assertIsNotNone(road.lead)
    self.sm.publish(FID + 1, EOF_NS + 50_000_000, offset=2.)
    self.source.update(self.sm, NOW)
    matched, _ = self.source.scene(capture(), RECT, NOW)
    np.testing.assert_array_equal(road.lanes, matched.lanes)

  def test_one_frame_reprojection_is_forward_only_and_keeps_current_primary(self):
    self.source.update(self.sm, NOW)
    first, _ = self.source.scene(capture(), RECT, NOW)
    sync, _ = self.source.scene(capture(FID + 1, EOF_NS + 50_000_000, LOCAL_EOF + .05), RECT, NOW)
    self.assertAlmostEqual(first.length - sync.length, 1.0)
    self.assertAlmostEqual(sync.lead[0], first.lead[0] - .15)
    self.assertEqual(sync.lead_m, first.lead_m)
    self.assertEqual(sync.lead_kph, first.lead_kph)
    self.assertEqual(sync.stop_alpha, 0.0)
    for bad in (capture(FID - 1, EOF_NS - 50_000_000, LOCAL_EOF - .05),
                capture(FID + 2, EOF_NS + 50_000_000, LOCAL_EOF + .05),
                capture(FID + 1, EOF_NS + 50_000_001, LOCAL_EOF + .05),
                capture(FID + 1, EOF_NS + 20_000_000, LOCAL_EOF + .02),
                capture(FID, EOF_NS + 20_000_000, LOCAL_EOF + .02)):
      self.assertIsNone(self.source.scene(bad, RECT, NOW))

  def test_exact_traffic_joins_both_sides_and_second_lists(self):
    radar = self.sm['radarState']
    left = lead(51, d=13., y=3.3)
    right = lead(52, d=17., y=-3.5, speed=5.)
    risk = lead(57, d=18., y=-1.65)
    radar.leadsLeft = (left, lead(53, d=37., y=3.7, speed=22.))
    radar.leadsRight = (right, risk)
    radar.leadsLeft2 = (left, lead(54, d=45., y=3.5))
    radar.leadsRight2 = (right, lead(55, d=60., y=-3.3))
    radar.leadsCutIn = (left, lead(56, d=12., y=1.5, speed=float('nan')))
    radar.leadCutInRisk = risk
    radar.pv5CutInCandidates = (lead(77, d=10., y=1.),)
    self.sm['modelV2'].frameIdExtra = WIDE_FID
    self.sm['liveCalibration'].wideFromDeviceEuler = (0., 0., 0.)
    self.source.update(self.sm, NOW)
    road, _ = self.source.scene(capture(), RECT, NOW)
    self.assertAlmostEqual(road.lead_kph, 61.2)
    self.assertEqual(road.lead_m, 22)
    self.assertFalse(road.lead_cutin)
    tracks = {point.track_id: point for point in road.traffic}
    self.assertEqual(len(road.traffic), 7)
    self.assertEqual(set(tracks), {51, 52, 53, 54, 55, 56, 57})
    self.assertEqual((tracks[51].x, tracks[51].y, tracks[51].distance_m), (14.52, -3.3, 13.))
    self.assertEqual(tracks[52].y, 3.5)
    self.assertAlmostEqual(tracks[52].speed_kph, 18.)
    self.assertEqual({track for track, point in tracks.items() if point.cutin}, {51, 56, 57})
    self.assertIsNone(tracks[56].speed_kph)
    wide, _ = self.source.scene(capture(WIDE_FID), RECT, NOW, wide=True)
    self.assertIs(wide, road)

  def test_traffic_deduplicates_lead_and_cutin_with_corroborating_geometry(self):
    radar = self.sm['radarState']
    radar.leadsLeft = (lead(49, d=22.1, y=.1), lead(56, d=12.1, y=3.4), lead(59, d=12.1, y=3.4, v=-7.))
    radar.leadsCutIn = (lead(41), lead(55, d=12., y=3.3))
    self.source.update(self.sm, NOW)
    road, _ = self.source.scene(capture(), RECT, NOW)
    self.assertTrue(road.lead_cutin)
    self.assertEqual([point.track_id for point in road.traffic], [55, 59])
    self.assertTrue(road.traffic[0].cutin)
    self.assertFalse(road.traffic[1].cutin)

  def test_traffic_rejects_malformed_untracked_and_ordinary_stationary_returns(self):
    radar = self.sm['radarState']
    radar.leadsLeft = None
    radar.leadsRight = (
      lead(44, d=10., y=-3., speed=0.),
      lead(46, d=14., y=-3., speed=1.8),
      lead(47, d=18., y=-3., speed=2.5),
      lead(48, d=20., y=999.),
      lead(51, d='bad'),
      lead(52, d=-1.),
      lead(53, d=30., y=-3., v=None),
      lead(54, d=65., radar=False),
      lead(-1, d=65.),
      lead(55, d=5., status=False),
    )
    self.sm['modelV2'].leadsV3 = (NS(prob=.9, x=(15.52,), y=(3.,)),)
    self.source.update(self.sm, NOW)
    road, _ = self.source.scene(capture(), RECT, NOW)
    self.assertEqual([point.track_id for point in road.traffic], [46, 47])

  def test_close_slow_radar_row_rejects_recorded_guardrail_echo(self):
    radar = self.sm['radarState']
    radar.leadOne = lead(54, d=44.8, y=.8, v=-3.0 / 3.6, speed=62.3 / 3.6)
    # Recorded narrow/wide pair at segment 22 model index 658. The three
    # farther echoes include a repeated ID in leadsRight2.
    radar.leadsRight = tuple(lead(track_id, d=d, y=y, v=v / 3.6, speed=kph / 3.6)
                             for track_id, d, y, v, kph in ((50, 7.2, -4.2, -57.2, 8.2),
                                                            (46, 9.0, -4.3, -58.8, 6.5),
                                                            (48, 10.7, -4.4, -59.8, 5.5),
                                                            (59, 12.4, -4.4, -61.2, 4.1),
                                                            (34, 14.2, -4.4, -62.3, 3.1)))
    radar.leadsRight2 = radar.leadsRight[:1]
    radar.leadsLeft = (lead(70, d=17., y=3.3, v=-56. / 3.6, speed=9.4 / 3.6),)
    self.sm['modelV2'].frameIdExtra = WIDE_FID
    self.sm['liveCalibration'].wideFromDeviceEuler = (0., 0., 0.)
    self.source.update(self.sm, NOW)
    road, _ = self.source.scene(capture(WIDE_FID), RECT, NOW, wide=True)
    self.assertEqual([point.track_id for point in road.traffic], [70])
    self.assertEqual(road.lead_m, 45)
    self.assertAlmostEqual(road.lead_kph, 62.3)

  def test_close_slow_tracks_with_independent_vehicle_evidence_are_kept(self):
    for evidence in ('vision', 'cutin', 'lead', 'different-side', 'only-two', 'slow-ego'):
      with self.subTest(evidence=evidence):
        sm, source = Snapshot(), ArRoadSource()
        ego = (10. if evidence == 'slow-ego' else 65.4) / 3.6
        target = lead(50, d=7.2, y=-4.2, speed=8.2 / 3.6, v=8.2 / 3.6 - ego)
        anchors = (lead(46, d=9.0, y=-4.3, speed=6.5 / 3.6, v=6.5 / 3.6 - ego),
                   lead(48, d=10.7, y=-4.4, speed=5.5 / 3.6, v=5.5 / 3.6 - ego))
        radar = sm['radarState']
        radar.leadsRight = target, *anchors
        if evidence == 'vision':
          sm['modelV2'].leadsV3 = (NS(prob=.9, x=(8.72,), y=(4.2,)),)
        elif evidence == 'cutin':
          radar.leadCutInRisk = target
        elif evidence == 'lead':
          radar.leadOne = target
        elif evidence == 'different-side':
          radar.leadsRight = target, anchors[0], lead(48, d=10.7, y=4.4, speed=5.5 / 3.6, v=5.5 / 3.6 - ego)
        elif evidence == 'only-two':
          radar.leadsRight = target, anchors[0]
          radar.leadsRight2 = anchors[:1]
        source.update(sm, NOW)
        road, _ = source.scene(capture(), RECT, NOW)
        if evidence == 'lead':
          self.assertIsNotNone(road.lead)
          self.assertAlmostEqual(road.lead_kph, 8.2)
        else:
          self.assertEqual([point.track_id for point in road.traffic], [50])
          self.assertEqual(road.traffic[0].cutin, evidence == 'cutin')

  def test_traffic_and_lead_labels_require_current_valid_radar(self):
    for issue in ('unpaired', 'stale', 'invalid', 'dead', 'radar-fault'):
      with self.subTest(issue=issue):
        sm, source = Snapshot(), ArRoadSource()
        radar = sm['radarState']
        radar.leadsLeft = (lead(75, d=15., y=3.2),)
        radar.leadsCutIn = (lead(41),)
        if issue == 'unpaired':
          radar.mdMonoTime += 50_000_000
        elif issue == 'stale':
          sm.recv_time['radarState'] = NOW - .251
        elif issue == 'invalid':
          sm.valid['radarState'] = False
        elif issue == 'dead':
          sm.alive['radarState'] = False
        else:
          radar.radarErrors = NS(radarFault=True)
        source.update(sm, NOW)
        road, _ = source.scene(capture(), RECT, NOW)
        self.assertFalse(road.traffic)
        self.assertIsNone(road.lead_kph)
        self.assertFalse(road.lead_cutin)

  def test_lead_speed_does_not_invent_missing_default_or_bad_values(self):
    for speed, v_rel, expected in ((0., -20., 0.), (0., -3., None), (None, -3., None),
                                   (float('nan'), -3., None), (-1., -3., None), (101., -3., None)):
      with self.subTest(speed=speed, v_rel=v_rel):
        sm, source = Snapshot(), ArRoadSource()
        sm['radarState'].leadOne = lead(speed=speed, v=v_rel)
        source.update(sm, NOW)
        road, _ = source.scene(capture(), RECT, NOW)
        self.assertIsNotNone(road.lead)
        self.assertEqual(road.lead_kph, expected)
    self.sm['radarState'].leadOne = lead(-1, radar=False)
    self.source.update(self.sm, NOW)
    road, _ = self.source.scene(capture(), RECT, NOW)
    self.assertAlmostEqual(road.lead_kph, 61.2)

  def test_replacement_uses_new_geometry_speed_and_cutin_together_without_old_mark(self):
    self.sm['radarState'].leadsCutIn = (lead(41), lead(51, d=10., y=-2.9))
    self.source.update(self.sm, NOW)
    next_capture = capture(FID + 1, EOF_NS + 50_000_000, LOCAL_EOF + .05)
    road, _ = self.source.scene(next_capture, RECT, NOW)
    self.assertFalse(road.traffic)
    self.assertEqual(road.lead_m, 22)
    self.assertAlmostEqual(road.lead_kph, 61.2)
    self.assertFalse(road.lead_cutin)
    self.sm.publish(FID + 1, EOF_NS + 50_000_000)
    self.sm['radarState'].leadOne = lead(70, d=70., speed=30.)
    self.sm['radarState'].leadsCutIn = (lead(70, d=70., speed=30.),)
    self.sm['radarState'].leadsLeft = (lead(41, d=22., y=.2),)
    self.source.update(self.sm, NOW)
    road, _ = self.source.scene(next_capture, RECT, NOW)
    self.assertEqual(road.lead_m, 70)
    self.assertAlmostEqual(road.lead[0], 71.52)
    self.assertEqual(road.lead_kph, 108.)
    self.assertTrue(road.lead_cutin)
    # Track 41 now appears only as the independently published adjacent car.
    self.assertEqual([car.track_id for car in road.traffic], [41])
    old, _ = self.source.scene(capture(), RECT, NOW)
    self.assertIsNone(old.lead)
    self.assertIsNone(old.lead_kph)
    self.assertFalse(old.lead_cutin)

  def test_missing_odometry_preserves_exact_pair_but_blocks_reprojection(self):
    self.sm['cameraOdometry'].timestampEof -= 1
    self.source.update(self.sm, NOW)
    self.assertIsNotNone(self.source.scene(capture(), RECT, NOW))
    self.assertIsNone(self.source.scene(capture(FID + 1, EOF_NS + 50_000_000, LOCAL_EOF + .05), RECT, NOW))

  def test_bad_identity_and_age_reject_geometry(self):
    self.source.update(self.sm, NOW)
    for bad in (capture(stamp=LOCAL_EOF - .16), capture(stamp=NOW + .01),
                capture(size=(1928, 1207)), capture(eof=0), capture(fid=-1)):
      self.assertIsNone(self.source.scene(bad, RECT, NOW))
    self.assertIsNone(self.source.scene(capture(), RECT, LOCAL_EOF + .351))

  def test_match_by_clock_does_not_take_newer_spatial_mark(self):
    self.sm['radarState'].mdMonoTime -= 50_000_000
    self.source.update(self.sm, NOW)
    road, _ = self.source.scene(capture(), RECT, NOW)
    self.assertIsNone(road.lead)

  def test_missing_optional_motion_radar_plan_fields_keep_exact_lane_geometry(self):
    self.sm.data['cameraOdometry'] = NS()
    self.sm.data['radarState'] = NS(mdMonoTime=self.sm.generations['modelV2'])
    self.sm.data['longitudinalPlan'] = NS(modelMonoTime=self.sm.generations['modelV2'])
    self.source.update(self.sm, NOW)
    road, _ = self.source.scene(capture(), RECT, NOW)
    self.assertIsNone(road.lead)
    self.assertEqual(road.stop_alpha, 0.)
    self.assertEqual(road.lanes.shape[0], 4)

  def test_model_restart_drops_geometry_from_old_epoch(self):
    self.source.update(self.sm, NOW)
    self.sm.publish(FID - 100, EOF_NS + 50_000_000)
    self.source.update(self.sm, NOW)
    self.assertIsNone(self.source.scene(capture(), RECT, NOW))
    self.assertIsNotNone(self.source.scene(capture(FID - 100, EOF_NS + 50_000_000, LOCAL_EOF + .05), RECT, NOW))

  def test_scope_and_input_invalidity_drop_existing_geometry(self):
    mutations = (
      lambda sm: setattr(sm['carParams'], 'notCar', True),
      lambda sm: setattr(sm['carParams'], 'carFingerprint', 'KIA_EV6'),
      lambda sm: setattr(sm['liveCalibration'], 'calStatus', 'invalid'),
      lambda sm: setattr(sm['liveCalibration'], 'height', (float('nan'),)),
      lambda sm: sm.valid.update(modelV2=False),
      lambda sm: sm.recv_time.update(liveCalibration=NOW - 1.01),
      lambda sm: sm['modelV2'].laneLines[1].x.__setitem__(7, float('nan')),
      lambda sm: sm['modelV2'].laneLines[1].x.__setitem__(7, 0.),
    )
    for mutate in mutations:
      with self.subTest(mutate=mutate):
        sm, source = Snapshot(), ArRoadSource()
        source.update(sm, NOW)
        self.assertIsNotNone(source.scene(capture(), RECT, NOW))
        sm.publish(FID + 1, EOF_NS + 50_000_000)
        mutate(sm)
        source.update(sm, NOW)
        self.assertIsNone(source.scene(capture(), RECT, NOW))
