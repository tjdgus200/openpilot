from types import SimpleNamespace as NS
import unittest

from hud_ar_road import ArRoadSource
from test_hud_ar_road import EOF_NS, FID, LOCAL_EOF, NOW, RECT, WIDE_FID, Snapshot, capture, lead


FRAME_NS = 50_000_000


class TestArLeadContinuity(unittest.TestCase):
  def setUp(self):
    self.sm = Snapshot()
    self.source = ArRoadSource()
    self.sm['carState'].vEgo = 0.
    self.sm['cameraOdometry'].trans = (0., 0., 0.)
    self.sm['radarState'].leadOne = lead(d=5., v=0., speed=0.)
    self.source.update(self.sm, NOW)
    self.assertStationaryLead(self.road(0, NOW))

  def road(self, frame, now):
    scene = self.source.scene(capture(FID + frame, EOF_NS + frame * FRAME_NS,
                                      LOCAL_EOF + frame * FRAME_NS / 1e9), RECT, now)
    self.assertIsNotNone(scene)
    return scene[0]

  def assertStationaryLead(self, road):
    self.assertIsNotNone(road.lead)
    self.assertGreater(road.lead_alpha, 0.)
    self.assertEqual(road.lead_m, 5)
    self.assertEqual(road.lead_kph, 0.)

  def publish_frame(self, frame, radar_lead, *, model_delay=0, car_delay_ns=0, now=None):
    if now is None:
      now = NOW + frame * FRAME_NS / 1e9
    self.sm.publish(FID + frame, EOF_NS + frame * FRAME_NS)
    self.sm.recv_time.update(dict.fromkeys(self.sm.data, now - .02))
    radar = self.sm['radarState']
    radar.leadOne = radar_lead
    radar.mdMonoTime -= model_delay * FRAME_NS
    radar.carStateMonoTime -= car_delay_ns
    return now

  def test_fresh_same_track_keeps_stationary_speed_during_car_state_skew(self):
    now = self.publish_frame(1, lead(d=5., v=0., speed=0.), car_delay_ns=10_000_000)
    self.source.update(self.sm, now)
    self.assertStationaryLead(self.road(1, now))

  def test_fresh_same_track_survives_one_model_frame_of_lag(self):
    now = self.publish_frame(1, lead(d=5., v=0., speed=0.), model_delay=1)
    self.source.update(self.sm, now)
    self.assertStationaryLead(self.road(1, now))

  def test_fresh_same_track_survives_next_camera_frame_reprojection(self):
    now = self.publish_frame(1, lead(d=5., v=0., speed=0.))
    self.source.update(self.sm, now)
    self.assertStationaryLead(self.road(1, now))
    self.assertStationaryLead(self.road(2, now))

  def test_fresh_explicit_loss_clears_cached_scene_before_next_model(self):
    self.assertStationaryLead(self.road(0, NOW))
    now = NOW + .02
    self.sm['radarState'].leadOne = lead(status=False)
    self.sm.generations['radarState'] += 20_000_000
    self.sm.recv_time['radarState'] = now - .005
    self.source.update(self.sm, now)
    for frame in (0, 1):
      with self.subTest(frame=frame):
        road = self.road(frame, now)
        self.assertIsNone(road.lead)
        self.assertIsNone(road.lead_kph)

  def test_different_track_does_not_inherit_stationary_speed(self):
    now = self.publish_frame(1, lead(track=70, d=7., v=2., speed=None), car_delay_ns=10_000_000)
    self.source.update(self.sm, now)
    self.assertIsNone(self.road(1, now).lead_kph)

  def test_stale_radar_does_not_keep_a_previous_lead(self):
    original_radar = self.sm['radarState']
    original_time = self.sm.generations['radarState']
    original_recv = self.sm.recv_time['radarState']
    now = self.publish_frame(1, lead(d=5., v=0., speed=0.), now=original_recv + .251)
    self.sm.data['radarState'] = original_radar
    self.sm.generations['radarState'] = original_time
    self.sm.recv_time['radarState'] = original_recv
    self.source.update(self.sm, now)
    road = self.road(1, now)
    self.assertIsNone(road.lead)
    self.assertIsNone(road.lead_kph)

  def test_loss_and_reacquisition_leave_old_narrow_and_wide_pictures_blank(self):
    self.source = ArRoadSource()
    self.sm['liveCalibration'].wideFromDeviceEuler = (0., 0., 0.)
    self.sm['modelV2'].frameIdExtra = WIDE_FID
    self.source.update(self.sm, NOW)
    old_wide = capture(WIDE_FID, EOF_NS + 13_000_000, LOCAL_EOF + .013)
    narrow = capture()
    for picture, wide in ((narrow, False), (old_wide, True)):
      self.assertStationaryLead(self.source.scene(picture, RECT, NOW, wide=wide)[0])

    lost_at = NOW + .02
    self.sm['radarState'].leadOne = lead(status=False)
    self.sm.generations['radarState'] += 20_000_000
    self.sm.recv_time['radarState'] = lost_at - .005
    self.source.update(self.sm, lost_at)
    for picture, wide in ((narrow, False), (old_wide, True)):
      with self.subTest(wide=wide, state='lost'):
        self.assertLeadAbsent(self.source.scene(picture, RECT, lost_at, wide=wide)[0])

    now = self.publish_frame(1, lead(d=5., v=0., speed=0.))
    self.sm['modelV2'].frameIdExtra = WIDE_FID + 1
    self.source.update(self.sm, now)
    new_wide = capture(WIDE_FID + 1, EOF_NS + 63_000_000, LOCAL_EOF + .063)
    self.assertStationaryLead(self.road(1, now))
    self.assertStationaryLead(self.source.scene(new_wide, RECT, now, wide=True)[0])
    for picture, wide in ((narrow, False), (old_wide, True)):
      with self.subTest(wide=wide, state='reacquired'):
        self.assertLeadAbsent(self.source.scene(picture, RECT, now, wide=wide)[0])

  def test_cached_scene_expires_with_radar_before_picture_even_without_update(self):
    for wait_ns in (0, 65_000_000):
      with self.subTest(wait_ns=wait_ns):
        self.source = ArRoadSource()
        self.sm.hud_role_wait_ns = wait_ns
        self.source.update(self.sm, NOW)
        expiry = LOCAL_EOF + .035 + .25 - wait_ns / 1e9
        self.assertStationaryLead(self.road(0, expiry - .001))
        self.assertLeadAbsent(self.road(0, expiry + .001))

  def test_late_paired_radar_populates_same_picture_after_initial_absence(self):
    self.source = ArRoadSource()
    self.sm.valid['radarState'] = False
    self.sm.alive['radarState'] = False
    self.sm.generations['radarState'] = 0
    self.source.update(self.sm, NOW)
    self.assertLeadAbsent(self.road(0, NOW))
    now = NOW + .02
    self.sm.valid['radarState'] = self.sm.alive['radarState'] = True
    self.sm.generations['radarState'] = self.sm.generations['modelV2'] + 25_000_000
    self.sm.recv_time['radarState'] = now - .005
    self.source.update(self.sm, now)
    self.assertStationaryLead(self.road(0, now))
    now = self.publish_frame(1, lead(d=5., v=0., speed=0.))
    self.source.update(self.sm, now)
    self.assertStationaryLead(self.road(0, now))

  def test_future_positive_waits_for_its_model_without_consuming_it(self):
    radar = self.sm['radarState']
    radar.leadOne = lead(track=51, d=29., speed=10., v=10.)
    radar.mdMonoTime += FRAME_NS
    self.sm.generations['radarState'] += FRAME_NS
    self.source.update(self.sm, NOW + .01)
    self.assertLeadAbsent(self.road(0, NOW + .01))
    now = self.publish_frame(1, radar.leadOne)
    self.source.update(self.sm, now)
    road = self.road(1, now)
    self.assertEqual((road.lead_m, road.lead_kph), (29, 36.))

  def test_no_unpaired_admission_or_projection_of_anonymous_target(self):
    for frame in (1, 2):
      now = self.publish_frame(frame, lead(track=99), model_delay=1)
      self.source.update(self.sm, now)
      self.assertLeadAbsent(self.road(frame, now))
    vision = lead(track=-1, radar=False)
    now = self.publish_frame(3, vision)
    self.source.update(self.sm, now)
    self.assertIsNotNone(self.road(3, now).lead)
    self.assertLeadAbsent(self.road(4, now))
    now = self.publish_frame(4, vision, model_delay=1)
    self.source.update(self.sm, now)
    self.assertLeadAbsent(self.road(4, now))

  def test_intermediate_loss_in_usb_history_breaks_same_id_continuity(self):
    first = self.sm.generations['radarState']
    now = self.publish_frame(1, lead(d=5., v=0., speed=0.), model_delay=1)
    self.sm.hud_radar_refs = ((first + 1, first, None, None),
                              (first + FRAME_NS, self.sm['radarState'].mdMonoTime, 41, None))
    self.source.update(self.sm, now)
    self.assertLeadAbsent(self.road(0, now))
    self.assertLeadAbsent(self.road(1, now))

  def test_skew_bound_and_absent_speed_do_not_create_stationary_reading(self):
    for frame, skew, rel in ((1, 100_000_001, 0.), (2, 10_000_000, 1.)):
      now = self.publish_frame(frame, lead(d=5., v=rel, speed=0.), car_delay_ns=skew)
      self.source.update(self.sm, now)
      road = self.road(frame, now)
      self.assertIsNotNone(road.lead)
      self.assertIsNone(road.lead_kph)
    now = self.publish_frame(3, lead(d=5., v=0., speed=0.), model_delay=2)
    self.sm['radarState'].mdMonoTime -= 1
    self.source.update(self.sm, now)
    self.assertLeadAbsent(self.road(3, now))

  def test_moving_lead_updates_speed_and_distance_through_exact_and_delayed_frames(self):
    self.source = ArRoadSource()
    self.sm['carState'].vEgo = 16.
    self.sm['cameraOdometry'].trans = (16., 0., 0.)
    last = None
    for frame, (delay, distance, speed) in enumerate(((0, 22., 8.), (1, 21.6, 8.5), (0, 21.2, 9.),
                                                      (1, 20.85, 9.), (0, 20.5, 9.5), (0, 20.18, 10.))):
      with self.subTest(frame=frame, delay=delay):
        now = self.publish_frame(frame, lead(d=distance, v=speed - 16., speed=speed), model_delay=delay)
        self.source.update(self.sm, now)
        road = self.road(frame, now)
        self.assertIsNotNone(road.lead)
        self.assertAlmostEqual(road.lead_kph, speed * 3.6)
        self.assertLessEqual(abs(road.lead_m - distance), 1.)
        if last is not None:
          self.assertLess(road.lead[0], last.lead[0])
        last = road
    self.assertLess(last.lead_m, 22)
    reprojected = self.road(frame + 1, now)
    self.assertLess(reprojected.lead[0], last.lead[0])
    self.assertAlmostEqual(reprojected.lead_kph, 36.)

  def test_radar_errors_and_invalid_state_revoke_cached_primary(self):
    for issue in ('invalid', 'dead', 'canError', 'radarFault', 'wrongConfig', 'radarUnavailableTemporary'):
      with self.subTest(issue=issue):
        self.setUp()
        now = NOW + .02
        self.sm.generations['radarState'] += 20_000_000
        self.sm.recv_time['radarState'] = now - .005
        if issue == 'invalid':
          self.sm.valid['radarState'] = False
        elif issue == 'dead':
          self.sm.alive['radarState'] = False
        else:
          self.sm['radarState'].radarErrors = NS(**{issue: True})
        self.source.update(self.sm, now)
        self.assertLeadAbsent(self.road(0, now))

  def assertLeadAbsent(self, road):
    self.assertIsNone(road.lead)
    self.assertIsNone(road.lead_kph)
