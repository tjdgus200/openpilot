from types import SimpleNamespace as NS
import unittest

import numpy as np

from hud_ar_road import ArRoadSource, View


RECT = (0, 0, 1920, 480)
EOF_NS = 10_000_000_000
SHIFT_NS = 100_000_000_000
FID = 200
LOCAL_EOF = (EOF_NS + SHIFT_NS) / 1e9
NOW = LOCAL_EOF + .15


def line(xs, y=0):
  return NS(x=xs, y=np.full_like(xs, y), z=np.zeros_like(xs))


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
    self.data['radarState'] = NS(mdMonoTime=mono, leadOne=NS(status=True, dRel=22., yRel=0., vRel=-3.))
    self.data['longitudinalPlan'] = NS(modelMonoTime=mono, trafficState=0)
    self.generations['modelV2'] = mono
    self.generations['carState'] = mono


def capture(fid=FID, eof=EOF_NS, stamp=LOCAL_EOF, size=(1344, 760)):
  return (fid, eof, stamp, *size)


class TestArRoad(unittest.TestCase):
  def setUp(self):
    self.sm = Snapshot()
    self.source = ArRoadSource()

  def test_center_crop_matches_projection_for_both_known_camera_sizes(self):
    for (w, h), focal in [((1344, 760), 1141.5), ((1928, 1208), 2648.)]:
      view = View.for_frame(w, h, RECT)
      x, y, draw_w, draw_h = view.picture()
      self.assertAlmostEqual(x, 0.0)
      self.assertAlmostEqual(draw_w, RECT[2])
      self.assertAlmostEqual(y + draw_h / 2, 176.)
      self.assertGreater(draw_h, RECT[3])
      native_pixel = (w / 2 + focal * .1, h / 2 + focal * .15)
      preview_pixel = np.asarray(native_pixel) / (w, h) * (384, 240)
      panel_pixel = np.asarray((x, y)) + preview_pixel / (384, 240) * (draw_w, draw_h)
      np.testing.assert_allclose(view.points(10., 1., 1.5), panel_pixel)
    self.assertIsNone(View.for_frame(384, 240, RECT))
    narrow = (20, 40, 640, 640)
    x, y, w, h = View.for_frame(1344, 760, narrow).picture()
    self.assertLessEqual(x, narrow[0])
    self.assertLessEqual(y, narrow[1])
    self.assertGreaterEqual(x + w, narrow[0] + narrow[2])
    self.assertGreaterEqual(y + h, narrow[1] + narrow[3])

  def test_camera_mounting_pitch_moves_projected_horizon_without_moving_crop(self):
    straight = View.for_frame(1344, 760, RECT)
    tilted = View.for_frame(1344, 760, RECT, rpy=(0.0, 0.05, 0.0))
    self.assertEqual(straight.picture(), tilted.picture())
    self.assertLess(tilted.points(20., 0., 0.)[1], straight.points(20., 0., 0.)[1])

  def test_exact_pair_and_future_model_never_replace_it(self):
    self.source.update(self.sm, NOW)
    road, view = self.source.scene(capture(), RECT, NOW)
    self.assertAlmostEqual(view.u0, 960)
    self.assertAlmostEqual(view.v0, 176)
    self.assertAlmostEqual(road.height, 1.6)
    self.assertTrue(np.allclose(road.path, 0))
    self.assertIsNotNone(road.lead)
    self.sm.publish(FID + 1, EOF_NS + 50_000_000, offset=2.)
    self.source.update(self.sm, NOW)
    matched, _ = self.source.scene(capture(), RECT, NOW)
    np.testing.assert_array_equal(road.lanes, matched.lanes)

  def test_one_frame_reprojection_is_forward_only_and_drops_positioned_marks(self):
    self.source.update(self.sm, NOW)
    first, _ = self.source.scene(capture(), RECT, NOW)
    sync, _ = self.source.scene(capture(FID + 1, EOF_NS + 50_000_000, LOCAL_EOF + .05), RECT, NOW)
    self.assertAlmostEqual(first.length - sync.length, 1.0)
    self.assertIsNone(sync.lead)
    self.assertEqual(sync.stop_alpha, 0.0)
    for bad in (capture(FID - 1, EOF_NS - 50_000_000, LOCAL_EOF - .05),
                capture(FID + 2, EOF_NS + 50_000_000, LOCAL_EOF + .05),
                capture(FID + 1, EOF_NS + 50_000_001, LOCAL_EOF + .05),
                capture(FID + 1, EOF_NS + 20_000_000, LOCAL_EOF + .02),
                capture(FID, EOF_NS + 20_000_000, LOCAL_EOF + .02)):
      self.assertIsNone(self.source.scene(bad, RECT, NOW))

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
