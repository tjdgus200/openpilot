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
