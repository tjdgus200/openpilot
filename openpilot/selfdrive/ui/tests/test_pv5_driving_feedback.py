from types import SimpleNamespace
from unittest.mock import patch

import pytest
import pyray as rl

from openpilot.cereal import log
from openpilot.common.hud_attention_icon import DriverAttentionIcon
from openpilot.common.hud_driving_feedback import (
  DRIVING_POPUP_ENTER_SECONDS, DRIVING_POPUP_EXIT_SECONDS, DRIVING_POPUP_MOTION_SECONDS,
  DRIVING_POPUP_REPEAT_SECONDS, STEERING_WARNING_SERVICES,
  DrivingNoticeTracker, DrivingPopupSlide, driving_notice_events, driving_notice_text, driving_popup_colors, driving_popup_motion,
  pv5_steering_warning,
)
from openpilot.selfdrive.ui.onroad import pv5_driving_feedback as feedback
from openpilot.selfdrive.ui.onroad.pv5_driving_feedback import (
  Pv5DrivingFeedbackOverlay, sample_deceleration_popup, sample_driving_feedback,
)


class DrivingMessages:
  def __init__(self):
    services = ('modelV2', 'longitudinalPlan', 'carrotMan', 'radarState', *STEERING_WARNING_SERVICES)
    self.messages = {name: log.Event.new_message().init(name) for name in services}
    self.seen = dict.fromkeys(services, True)
    self.alive = self.seen.copy()
    self.valid = self.seen.copy()
    self.recv_frame = dict.fromkeys(services, 10)
    self.recv_time = dict.fromkeys(services, 100.0)
    self.logMonoTime = dict.fromkeys(services, 100_000_000_000)

  def __getitem__(self, service):
    return self.messages[service]


@pytest.mark.parametrize('direction', (-1, 1))
@pytest.mark.parametrize('demand,expected', ((0.79, 0), (0.8, 1), (0.89, 1), (0.9, 2), (1.0, 2)))
def test_steering_warning_thresholds(direction, demand, expected):
  sm = DrivingMessages()
  sm['carParams'].carFingerprint = 'KIA_PV5'
  sm['carParams'].maxLateralAccel = 4.0
  sm['carControl'].latActive = True
  sm['carState'].vEgo = 20.0
  dm = sm['driverMonitoringState']
  dm.activePolicy = 'vision'
  dm.visionPolicyState.faceDetected = True
  dm.visionPolicyState.isDistracted = True
  controls = sm['controlsState']
  controls.lateralControlState.init('angleState')
  controls.desiredCurvature = direction * demand / 100
  assert pv5_steering_warning(sm, 100.0) == expected

  controls.lateralControlState.init('torqueState')
  sm['carOutput'].actuatorsOutput.torque = direction * demand
  assert pv5_steering_warning(sm, 100.0) == expected


def test_steering_warning_requires_active_control_and_live_vision_for_escalation():
  sm = DrivingMessages()
  sm['carParams'].carFingerprint = 'KIA_PV5'
  sm['controlsState'].lateralControlState.init('torqueState')
  sm['carOutput'].actuatorsOutput.torque = 1.0
  sm['carControl'].latActive = True
  dm = sm['driverMonitoringState']
  dm.activePolicy = 'vision'
  dm.visionPolicyState.faceDetected = True
  assert pv5_steering_warning(sm, 100.0) == 1
  dm.visionPolicyState.isDistracted = True
  assert pv5_steering_warning(sm, 100.0) == 2
  sm.logMonoTime['driverMonitoringState'] -= 600_000_000
  assert pv5_steering_warning(sm, 100.0) == 1
  sm['carControl'].latActive = False
  assert pv5_steering_warning(sm, 100.0) == 0


@pytest.mark.parametrize('direction', (-1, 1))
def test_angle_limit_warning_is_separate_from_lateral_acceleration_and_dm(direction):
  from opendbc.car.hyundai.values import CarControllerParams
  sm = DrivingMessages()
  cp, cs = sm['carParams'], sm['carState']
  cp.carFingerprint, cp.steerControlType = 'KIA_PV5', 'angle'
  sm['carControl'].latActive = True
  sm['controlsState'].lateralControlState.init('angleState')
  limit = CarControllerParams.ANGLE_LIMITS.STEER_ANGLE_MAX
  cs.canValid = True
  cs.steeringAngleDeg = direction * (limit - 1)
  sm['carOutput'].actuatorsOutput.steeringAngleDeg = direction * limit
  sm['carControl'].actuators.steeringAngleDeg = direction * (limit + 10)
  # No lateral-acceleration or DM prerequisite: this is an angle-cap warning.
  assert pv5_steering_warning(sm, 100.0) == 3
  for name in ('carState', 'carControl', 'controlsState', 'carOutput'):
    sm.logMonoTime[name] -= 400_000_000
    assert pv5_steering_warning(sm, 100.0) == 0
    sm.logMonoTime[name] += 400_000_000
  for field in ('steeringPressed', 'steerFaultTemporary', 'steerFaultPermanent'):
    setattr(cs, field, True)
    assert pv5_steering_warning(sm, 100.0) == 0
    setattr(cs, field, False)
  cs.canValid = False
  assert pv5_steering_warning(sm, 100.0) == 0
  cs.canValid = True
  cp.carFingerprint = 'OTHER'
  assert pv5_steering_warning(sm, 100.0) == 0


@pytest.mark.parametrize('direction', (-1, 1))
@pytest.mark.parametrize('requested,applied,actual,expected', (
  (185, 175, 174, True), (178, 175, 175, False),
  (185, 170, 175, False), (185, 175, 160, False),
  (185, 175, 190, False), (185, 180, 174, False),
  (-185, 175, 175, False), (185, -175, 175, False),
  (185, 175, -175, False), (float('nan'), 175, 175, False),
  (185, float('inf'), 175, False), (185, 175, float('nan'), False),
))
def test_angle_limit_does_not_confuse_rate_limits_or_unwinding(direction, requested, applied, actual, expected):
  from openpilot.common.hud_driving_feedback import pv5_angle_limit_exceeded
  assert pv5_angle_limit_exceeded(direction * requested, direction * applied, direction * actual) is expected


def test_angle_limit_popup_preempts_lower_notices_and_is_red():
  slide = DrivingPopupSlide()
  slide.update(100., warning=2)
  popup = slide.update(100.1, warning=3)
  assert popup.warning == 3 and '조향각 한계' in popup.text
  assert slide.top(100.1, 24, 176, urgent=True) == 24
  assert driving_popup_colors(3, None) == driving_popup_colors(2, None)
  assert slide.update(105., warning=3).warning == 3


def test_feedback_uses_live_model_steering_and_center_status():
  sm = DrivingMessages()
  model = sm['modelV2']
  model.confidence = 'red'  # The old disengagement grade must not affect the lane display.
  model.laneLineProbs = [0.1, 0.95, 0.82, 0.1]
  controls = sm['controlsState']
  controls.lateralControlState.init('angleState')
  controls.desiredCurvature = -0.005
  controls.pv5LaneCenterStatus = 'off'
  assert not sample_driving_feedback(sm, 10, 100.1, 3.0).center_label
  controls.pv5LaneCenterStatus = 'waiting'
  controls.pv5LaneCenterWaitReason = 'inputs'
  sm['carState'].vEgo = 10
  sm['carControl'].latActive = True

  data = sample_driving_feedback(sm, 10, 100.0, 3.0)
  assert data.left_lane_probability == pytest.approx(0.95)
  assert data.right_lane_probability == pytest.approx(0.82)
  assert data.lane_confidence == pytest.approx(0.82)
  assert data.steer == pytest.approx(-1 / 6)
  assert data.center_label == '차선 · 입력 대기'
  assert data.center is None

  controls.pv5LaneCenterStatus = 'blindspot'
  assert sample_driving_feedback(sm, 10, 100.1, 3.0).center_label == '차선 · BSD 대기'

  controls.pv5LaneCenterStatus = 'correcting'
  controls.pv5LaneCenterFraction = -0.75
  model.laneLineProbs = [1., 0.30, 0.92, 1.]
  data = sample_driving_feedback(sm, 10, 100.2, 3.0)
  assert data.lane_confidence == pytest.approx(0.30)
  assert data.center == -0.75


def test_stale_and_previous_drive_samples_are_not_displayed():
  sm = DrivingMessages()
  sm['controlsState'].pv5LaneCenterStatus = 'correcting'
  sm['controlsState'].pv5LaneCenterFraction = 0.75
  sm['modelV2'].laneLineProbs = [1., 0.95, 0.82, 1.]
  for data in (sample_driving_feedback(sm, 11, 100.0, 3.0), sample_driving_feedback(sm, 10, 100.6, 3.0)):
    assert data.left_lane_probability is None
    assert data.right_lane_probability is None
    assert data.lane_confidence is None
    assert data.steer is None
    assert data.center is None
    assert data.center_label == ''


def test_overlay_is_visible_only_onroad_on_a_real_pv5():
  cp = SimpleNamespace(carFingerprint='KIA_PV5', maxLateralAccel=3.0, notCar=False)
  ui_state = SimpleNamespace(started=False, started_frame=10, CP=cp, sm=DrivingMessages())
  overlay = Pv5DrivingFeedbackOverlay()
  with patch('openpilot.selfdrive.ui.onroad.pv5_driving_feedback._draw_feedback') as draw:
    overlay.draw(None, None, ui_state)
    ui_state.started = True
    cp.carFingerprint = 'OTHER'
    overlay.draw(None, None, ui_state)
    cp.carFingerprint = 'KIA_PV5'
    cp.notCar = True
    overlay.draw(None, None, ui_state)
    draw.assert_not_called()

    cp.notCar = False
    overlay.draw(None, None, ui_state)
    draw.assert_called_once()

    with patch('openpilot.selfdrive.ui.onroad.pv5_driving_feedback._draw_large_feedback') as large:
      overlay.large = True
      overlay.warning = True
      overlay.draw(None, None, ui_state)
      large.assert_not_called()
      overlay.warning = False
      overlay.draw(None, None, ui_state)
      large.assert_called_once()
      draw.assert_called_once()


def braking_messages():
  sm = DrivingMessages()
  sm['carControl'].longActive = True
  sm['carState'].vEgo = 20.
  sm['carrotMan'].desiredSource = 'hda_bump'
  sm['carrotMan'].desiredSpeed = 55.
  sm['longitudinalPlan'].cruiseTarget = 55.
  sm['longitudinalPlan'].aTarget = -.2
  return sm


def test_notices_use_fresh_confirmed_states_and_keep_detection_separate_from_braking():
  sm = braking_messages()
  sm['carState'].canValid = True
  sm['carState'].gearShifter = 'drive'
  radar = sm['radarState']
  radar.leadLeft.status = True
  radar.leadLeft.dRel = 10.
  radar.leadLeft.radar = True
  assert driving_notice_events(sm, 100., started_frame=10) == ()

  radar.leadCutInRisk.status = True
  radar.leadCutInRisk.radar = True
  radar.leadCutInRisk.dRel = 10.
  sm['carrotMan'].vTurnSpeed = -65
  assert driving_notice_events(sm, 100., started_frame=10) == ('cutin', 'curve')
  sm.logMonoTime['radarState'] += 200
  assert driving_notice_events(sm, 100.) == ('cutin', 'curve')
  sm.logMonoTime['radarState'] += 1_000_000
  assert driving_notice_events(sm, 100.) == ('curve',)
  sm.logMonoTime['radarState'] = 100_000_000_000

  sm['carControl'].latActive = True
  sm['modelV2'].meta.laneChangeDirection = 'left'
  sm['modelV2'].meta.laneChangeState = 'preLaneChange'
  assert driving_notice_events(sm, 100.) == ('cutin', 'curve')
  sm['modelV2'].meta.laneChangeState = 'laneChangeStarting'
  assert driving_notice_events(sm, 100.) == ('cutin', 'laneChange', 'curve')

  sm['longitudinalPlan'].longitudinalPlanSource = 'lead1'
  radar.leadTwo.status = True
  radar.leadTwo.dRel = 22.
  radar.leadTwo.aLeadK = -.6
  assert 'leadBrake' not in driving_notice_events(sm, 100.)
  radar.leadTwo.aLeadK = -1.2
  sm['longitudinalPlan'].aTarget = -1.1
  assert driving_notice_events(sm, 100.) == ('cutin', 'laneChange', 'leadBrake', 'curve')
  sm['carState'].gasPressed = True
  assert 'leadBrake' not in driving_notice_events(sm, 100.)
  sm['carState'].gasPressed = False
  sm['modelV2'].meta.laneChangeState = 'laneChangeFinishing'
  assert 'laneChange' in driving_notice_events(sm, 100.)
  sm['carControl'].latActive = False
  assert 'laneChange' not in driving_notice_events(sm, 100.)
  sm.logMonoTime['radarState'] -= 700_000_000
  assert driving_notice_events(sm, 100.) == ('curve',)
  assert driving_notice_events(sm, 100., started_frame=11) == ()
  sm['carState'].gearShifter = 'park'
  assert driving_notice_events(sm, 100.) == ()


def test_notice_priority_resumes_only_current_conditions_after_alerts():
  tracker = DrivingNoticeTracker()
  assert tracker.update(('curve',), 100.) == 'curve'
  assert tracker.update(('cutin', 'laneChange', 'curve'), 100.1, decelerating=True) == 'cutin'
  assert tracker.update(('laneChange', 'curve'), 100.2) == 'laneChange'
  assert tracker.update(('laneChange', 'curve'), 100.3, blocked=True) is None
  assert tracker.update(('laneChange', 'curve'), 100.4) == 'laneChange'
  assert tracker.update((), 101.) is None
  assert tracker.update(('laneChange',), 101.2) == 'laneChange'
  for now in (101.6, 102., 102.4, 102.8, 103.1):
    assert tracker.update(('laneChange',), now) == 'laneChange'
  assert tracker.update(('laneChange',), 103.3) == 'laneChange'
  assert tracker.update(('laneChange',), 103.5) == 'laneChange'
  assert tracker.update(('curve',), 103.6, decelerating=True) is None
  assert tracker.update(('curve',), 103.7) == 'curve'
  assert tracker.update((), 103.8, blocked=True) is None
  assert tracker.update((), 103.9) is None


def test_cutin_feedback_requires_same_confirmed_track_selected_by_the_plan_and_actual_deceleration():
  sm = braking_messages()
  sm['carState'].canValid = True
  sm['carState'].gearShifter = 'drive'
  radar = sm['radarState']
  for lead in (radar.leadCutInRisk, radar.leadOne):
    lead.status, lead.radar, lead.dRel = True, True, 18.
    lead.radarTrackId = 42
  sm['longitudinalPlan'].longitudinalPlanSource = 'lead0'
  assert driving_notice_events(sm, 100.) == ('cutinTrack',)
  sm['carState'].aEgo = -.3
  assert driving_notice_events(sm, 100.) == ('cutinBrake',)
  radar.leadOne.radarTrackId = 43
  assert driving_notice_events(sm, 100.) == ('cutin',)
  for lead in (radar.leadCutInRisk, radar.leadOne):
    lead.radarTrackId = -1
  assert driving_notice_events(sm, 100.) == ('cutin',)
  for lead in (radar.leadCutInRisk, radar.leadOne):
    lead.radarTrackId = 42
  sm['carState'].gasPressed = True
  assert driving_notice_events(sm, 100.) == ('cutin',)
  sm['carState'].gasPressed = False
  sm.valid['longitudinalPlan'] = False
  assert driving_notice_events(sm, 100.) == ('cutin',)
  sm.valid['radarState'] = False
  assert driving_notice_events(sm, 100.) == ()
  sm['carState'].canTimeout = True
  assert driving_notice_events(sm, 100.) == ()


def test_cutin_stage_dwell_never_retains_a_confirmation_without_fresh_evidence():
  tracker = DrivingNoticeTracker()
  assert tracker.update(('cutinTrack',), 10.) == 'cutin'
  assert tracker.update(('cutinTrack',), 10.1) == 'cutin'
  assert tracker.update(('cutinTrack',), 10.16) == 'cutinTrack'
  assert tracker.update(('cutinBrake',), 10.2) == 'cutin'
  assert tracker.update(('cutinBrake',), 10.36, decelerating=True) == 'cutinBrake'
  assert tracker.update((), 10.4) is None
  assert tracker.update(('cutinTrack',), 10.5, blocked=True) is None
  assert tracker.update(('cutinTrack',), 10.51) == 'cutin'
  assert tracker.update(('cutinTrack',), 10.67) == 'cutinTrack'
  assert tracker.update(('cutin',), 10.68) == 'cutin'


@pytest.mark.parametrize('notice', ('cutin', 'laneChange', 'curve'))
def test_notice_stays_for_entire_condition_and_exits_only_when_it_ends(notice):
  tracker, slide = DrivingNoticeTracker(), DrivingPopupSlide()
  assert slide.update(100., notice=tracker.update((notice,), 100.), lane_direction='left') is not None
  assert slide.top(100., 24., 100., urgent=False) < 24.
  for now in (100.3, 102.1, 105., 130.):
    active = tracker.update((notice,), now)
    assert active == notice
    popup = slide.update(now, notice=active, lane_direction='left')
    assert popup is not None
    assert slide.top(now, 24., 100., urgent=False) == 24.
  assert tracker.update((), 130.1) is None
  assert slide.update(130.1) is popup
  assert slide.top(130.1, 24., 100., urgent=False) == 24.
  assert slide.update(130.21) is popup
  assert slide.top(130.21, 24., 100., urgent=False) == pytest.approx(11.5)
  assert slide.update(130.1 + DRIVING_POPUP_EXIT_SECONDS) is None
  assert tracker.update((notice,), 130.4) == notice
  tracker.reset()
  assert tracker.update((), 130.5) is None


@pytest.mark.parametrize('name', ('driverDistracted', 'driverUnresponsive'))
def test_driver_attention_icon_is_immediate_and_animates_once_per_stage(name):
  icon = DriverAttentionIcon()
  assert icon.scale('controlsMismatch/immediateDisable', 99.) == 0.
  assert icon.scale(f'{name}1/permanent', 100.) == pytest.approx(.82)
  assert .82 < icon.scale(f'{name}1/permanent', 100.16) < 1.
  assert icon.scale(f'{name}1/permanent', 100.6) == icon.scale(f'{name}1/permanent', 104.) == 1.
  assert icon.scale(f'{name}2/permanent', 104.1) == pytest.approx(.82)
  assert icon.scale(f'{name}3/permanent', 104.2) == pytest.approx(.82)
  assert icon.scale('', 104.4) == 0.
  assert icon.scale(f'{name}3/permanent', 105.) == pytest.approx(.82)


def test_popup_motion_repeats_gently_and_uses_actual_lane_change_direction():
  slide = DrivingPopupSlide()
  start = slide.motion_dots('curve', 100.)
  halfway = slide.motion_dots('curve', 100. + DRIVING_POPUP_MOTION_SECONDS / 2)
  settled = slide.motion_dots('curve', 101.)
  assert start != halfway != settled and len(settled) == 12
  assert slide.motion_dots('curve', 102.) != settled
  assert slide.motion_dots('curve', 101. + DRIVING_POPUP_REPEAT_SECONDS) is settled
  assert slide.motion_dots('bump', 103.) == start
  assert slide.motion_dots(None, 103.1) == ()
  assert slide.motion_dots('bump', 104.) == start
  assert driving_popup_motion(None, 'road', None) is None
  assert driving_popup_motion(None, 'bump', None) == 'bump'
  assert driving_popup_motion('laneChange', 'cam', None) is None
  left = driving_popup_motion('laneChange', 'cam', 'left')
  right = driving_popup_motion('laneChange', 'cam', 'right')
  slide.motion_dots(left, 105.)
  left_dots = slide.motion_dots(left, 106.)
  slide.motion_dots(right, 107.)
  assert slide.motion_dots(right, 108.) == tuple((-x, y) for x, y in left_dots)
  assert driving_popup_colors(0, left) == driving_popup_colors(0, right)
  assert len({driving_popup_colors(0, motion) for motion in ('camera', 'cutin', left)}) == 3
  assert driving_popup_colors(1, 'cutin') == ((77, 46, 9, 255), (255, 184, 66, 255))
  assert driving_popup_colors(2, left) == ((156, 18, 27, 255), (255, 78, 85, 255))


@pytest.mark.parametrize('key', ('laneLeft', 'laneRight', 'curve', 'bump'))
def test_popup_cached_repeat_preserves_shape_count_bounds_and_period(key):
  import math
  slide = DrivingPopupSlide()
  slide.motion_dots(key, 100.)
  base = slide.motion_dots(key, 101.)
  frames = [slide.motion_dots(key, 101. + i / 10) for i in range(25)]
  assert all(len(frame) == len(base) == 12 for frame in frames)
  assert any(frame != base for frame in frames)
  for frame in frames:
    for (x, y), (bx, by) in zip(frame, base, strict=True):
      assert math.hypot(x, y) <= math.hypot(bx, by) * 1.080001
      assert x * by == pytest.approx(y * bx)  # shape directions never rotate
  assert slide.motion_dots(key, 102.2) is slide.motion_dots(key, 104.7)
  assert slide.motion_dots(key, 102.201) is slide.motion_dots(key, 102.202)
  slide._exit_started = 104.8
  assert slide.motion_dots(key, 104.9) is base
  slide.reset()
  assert slide.motion_dots(None, 105.) == ()


def test_popup_motion_clock_faults_reset_without_restarting_text_or_growing_cache():
  from openpilot.common.hud_driving_feedback import _MOTION_DOTS, _motion_frames
  slide = DrivingPopupSlide()
  popup = slide.update(100., deceleration='Curve250m', decel_label='vturn')
  slide.top(100., 24., 100., urgent=False)
  start = slide.motion_dots(popup.motion, 100.)
  slide.top(100.3, 24., 100., urgent=False)
  hold_until = slide._hold_until
  later = slide.motion_dots(popup.motion, 102.2)
  slide.update(102.2, deceleration='Curve200m', decel_label='vturn')
  assert slide._hold_until == hold_until and slide.motion_dots(popup.motion, 102.2) is later
  for bad in (float('nan'), float('inf'), -float('inf')):
    assert len(slide.motion_dots('curve', bad)) == 12
    assert slide.motion_dots('curve', 103.) == start
  assert slide.motion_dots('curve', 99.) == start
  assert slide.motion_dots('unsupported', 104.) == ()
  for key in _MOTION_DOTS:
    slide.motion_dots(key, 105.)
    slide.motion_dots(key, 106.2)
  assert _motion_frames.cache_info().currsize <= 2


@pytest.mark.parametrize('key', ('camera', 'cutin', 'cutinTrack', 'cutinBrake', 'leadBrake', 'section', 'school'))
def test_static_icons_never_prepare_animation_tables(key, monkeypatch):
  from openpilot.common import hud_driving_feedback as motion
  def forbidden(*args):
    raise AssertionError('Static camera must not prepare an animation table')
  monkeypatch.setattr(motion, '_motion_frames', forbidden)
  slide = DrivingPopupSlide()
  for now in (0., .5, 1., 2.2, 3600., float('nan'), float('inf')):
    assert slide.motion_dots(key, now) == ()
  assert driving_popup_motion(None, 'cam', None) == 'camera'
  assert driving_popup_motion(None, 'waze', None) == 'camera'
  assert driving_popup_motion(None, 'section', None) == 'section'
  assert driving_popup_motion(None, 'school', None) == 'school'
  assert slide._motion_enter == slide._motion_repeat == ()


@pytest.mark.parametrize('key', ('cutin', 'cutinTrack', 'cutinBrake', 'leadBrake', 'section', 'school'))
def test_static_notice_draws_one_atlas_tile_and_keeps_copy(key, monkeypatch):
  from openpilot.common.hud_driving_feedback import STATIC_NOTICE_ROWS
  sm = braking_messages()
  state = SimpleNamespace(CP=SimpleNamespace(carFingerprint='KIA_PV5', notCar=False),
                          started=True, started_frame=10, sm=sm)
  overlay = Pv5DrivingFeedbackOverlay()
  overlay.notice_texture = SimpleNamespace(id=1, width=128, height=480)
  monkeypatch.setattr(feedback.time, 'monotonic', lambda: 100.)
  monkeypatch.setattr(feedback, 'pv5_steering_warning', lambda *args, **kwargs: 0)
  notice = key if key not in ('section', 'school') else None
  monkeypatch.setattr(feedback, 'driving_notice_events', lambda *args, **kwargs: (notice,) if notice else ())
  monkeypatch.setattr(feedback, 'sample_deceleration_popup', lambda *args: '구역 감속' if notice is None else None)
  sm['carrotMan'].desiredSource = key if notice is None else 'road'
  monkeypatch.setattr(feedback.rl, 'draw_rectangle_rounded', lambda *_: None)
  monkeypatch.setattr(feedback.rl, 'draw_rectangle_rounded_lines_ex', lambda *_: None)
  def no_dots(*args):
    raise AssertionError('Static notice must not draw animated dots')
  monkeypatch.setattr(feedback.rl, 'draw_circle_v', no_dots)
  # Stage confirmation affects timing, not the final shape or text.
  if notice == 'leadBrake':
    from openpilot.common.hud_driving_feedback import LeadBrakeSample
    braking = LeadBrakeSample(7, -1.2, -1.3)
    monkeypatch.setattr(feedback, 'lead_brake_sample', lambda *args, **kwargs: braking)
    overlay._popup_started_frame = 10
    overlay._driving_notices.update((notice,), 99.6, lead_brake=braking)
  if notice in ('cutinTrack', 'cutinBrake'):
    overlay._popup_started_frame = 10
    overlay._driving_notices.update((notice,), 99.)
  with patch.object(feedback.rl, 'draw_texture_pro') as draw, patch.object(feedback, 'draw_text_ui_style') as text:
    overlay.draw_popup(rl.Rectangle(30, 30, 2100, 1020), None, state, 80.)
    if key.startswith('cutin'):
      # PV5 retired continuous risk/tracking/braking banners. Confirmed cut-ins
      # now arrive through the regular selfdriveState alert renderer instead.
      assert draw.call_count == text.call_count == 0
      return
    assert draw.call_count == 1 and text.call_count >= 1
    source = draw.call_args.args[1]
    assert (source.x, source.y, source.width, source.height) == (0, 96 * STATIC_NOTICE_ROWS[key], 128, 96)
    dest = draw.call_args.args[2]
    assert dest.width == pytest.approx(116.64) and dest.height == pytest.approx(87.48)
    assert overlay.popup_slide._motion_enter == overlay.popup_slide._motion_repeat == ()


@pytest.mark.parametrize('viewport', (800., 1400., 2100.))
def test_large_camera_icon_stays_inside_popup_and_clear_of_copy(viewport, monkeypatch):
  sm = braking_messages()
  sm['carrotMan'].desiredSource = 'cam'
  sm['carrotMan'].decelCameraTargetKph = 50
  sm['carrotMan'].decelCameraDistanceM = 250
  state = SimpleNamespace(CP=SimpleNamespace(carFingerprint='KIA_PV5', notCar=False),
                          started=True, started_frame=10, sm=sm, jetlink_badge=('jetSON', 'active'))
  overlay = Pv5DrivingFeedbackOverlay()
  overlay.camera_texture = SimpleNamespace(id=1, width=128, height=96)
  now = 100.
  monkeypatch.setattr(feedback.time, 'monotonic', lambda: now)
  monkeypatch.setattr(feedback.rl, 'draw_rectangle_rounded_lines_ex', lambda *_: None)
  with patch.object(feedback.rl, 'draw_rectangle_rounded') as box_draw, \
       patch.object(feedback.rl, 'draw_texture_pro') as icon_draw, \
       patch.object(feedback, 'draw_text_ui_style') as text_draw:
    rect = rl.Rectangle(30, 30, viewport, 1020)
    overlay.draw_popup(rect, None, state, 80.)
    now = 100.3
    overlay.draw_popup(rect, None, state, 80.)
    box, icon = box_draw.call_args.args[0], icon_draw.call_args.args[2]
    assert rect.x <= box.x <= icon.x and icon.x + icon.width < box.x + box.width <= rect.x + viewport
    assert box.y < icon.y and icon.y + icon.height < box.y + box.height
    title = text_draw.call_args_list[-2].args
    # The reserved text column begins after the image, including at a narrow viewport.
    scale = box.width / 1312.
    text_left = box.x + 152 * scale
    assert icon.x + icon.width + 8 * scale < text_left < title[1]


def test_attention_panel_clears_pv5_speed_box_and_preserves_other_layouts():
  from openpilot.common.hud_attention_icon import attention_panel_rect
  rect = rl.Rectangle(70, 670, 2020, 340)
  moved = attention_panel_rect(rect, True)
  assert moved.x > 600 and moved.x + moved.width == rect.x + rect.width
  assert moved.y == rect.y and moved.height == rect.height
  assert attention_panel_rect(rect, False) is rect


def test_comma_popup_draws_lane_change_only_after_start(monkeypatch):
  sm = braking_messages()
  state = SimpleNamespace(CP=SimpleNamespace(carFingerprint='KIA_PV5', notCar=False),
                          started=True, started_frame=10, sm=sm)
  sm['carState'].canValid = True
  sm['carState'].gearShifter = 'drive'
  sm['carControl'].latActive = True
  sm['modelV2'].meta.laneChangeDirection = 'left'
  sm['modelV2'].meta.laneChangeState = 'preLaneChange'
  overlay = Pv5DrivingFeedbackOverlay()
  now = 100.
  monkeypatch.setattr(feedback.time, 'monotonic', lambda: now)
  monkeypatch.setattr(feedback, 'pv5_steering_warning', lambda *args, **kwargs: 0)
  monkeypatch.setattr(feedback.rl, 'draw_rectangle_rounded', lambda *_: None)
  monkeypatch.setattr(feedback.rl, 'draw_rectangle_rounded_lines_ex', lambda *_: None)
  monkeypatch.setattr(feedback.rl, 'draw_circle_v', lambda *_: None)
  rect = rl.Rectangle(30, 30, 2100, 1020)
  with patch.object(feedback, 'draw_text_ui_style') as label:
    overlay.draw_popup(rect, None, state, None)
    label.assert_not_called()
    sm['modelV2'].meta.laneChangeState = 'laneChangeStarting'
    overlay.draw_popup(rect, None, state, None)
    assert label.call_args.args[0] == '자동 차선 변경 중'
    sm['modelV2'].meta.laneChangeState = 'off'
    now = 100.30
    overlay.draw_popup(rect, None, state, None)
    assert label.call_args.args[0] == '자동 차선 변경 중'
    assert label.call_args.args[2] == 122.
    now = 101.29
    overlay.draw_popup(rect, None, state, None)
    assert label.call_args.args[0] == '자동 차선 변경 중'
    now = 101.30
    overlay.draw_popup(rect, None, state, None)
    assert label.call_args.args[2] == 122.
    now += DRIVING_POPUP_EXIT_SECONDS / 2
    overlay.draw_popup(rect, None, state, None)
    assert label.call_args.args[2] == pytest.approx(102.)
    now = 101.30 + DRIVING_POPUP_EXIT_SECONDS
    label.reset_mock()
    overlay.draw_popup(rect, None, state, None)
    label.assert_not_called()


def test_model_switch_notice_uses_completed_handoff_and_shows_once(monkeypatch):
  overlay = Pv5DrivingFeedbackOverlay()
  rect = rl.Rectangle(30, 30, 2100, 1020)
  state = SimpleNamespace(CP=SimpleNamespace(carFingerprint='KIA_PV5', notCar=False),
                          started=True, started_frame=10, started_time=95., sm=DrivingMessages())
  now = 100.
  link = {'updated': 90., 'state': 'loading'}
  state.jetlink_status_snapshot = (link, {'updated': 99.95, 'active': False})
  monkeypatch.setattr(feedback.time, 'monotonic', lambda: now)
  monkeypatch.setattr(feedback.rl, 'draw_rectangle_rounded', lambda *_: None)

  with patch.object(feedback, 'draw_text_ui_style') as label:
    overlay.draw_popup(rect, None, state, None)
    label.assert_not_called()

    # The Jetson link can still be loading, or already report the next model.
    state.jetlink_status_snapshot = (link, {'updated': 99.95, 'active': False, 'model_switch_internal_at': 99.8})
    overlay.draw_popup(rect, None, state, None)
    assert label.call_args.args[0] == feedback.MODEL_SWITCH_NOTICE
    now = 100.2
    state.jetlink_status_snapshot = ({'updated': now, 'state': 'ready'},
                                     {'updated': now, 'active': True, 'model_switch_internal_at': 99.8})
    overlay.draw_popup(rect, None, state, None)
    assert label.call_count == 2

    # A vehicle warning immediately supersedes the notice. Its end does not replay it.
    overlay.warning = True
    overlay.draw_popup(rect, None, state, None)
    overlay.warning = False
    overlay.draw_popup(rect, None, state, None)
    assert label.call_count == 2

    now = 101.
    state.jetlink_status_snapshot = (link, {'updated': now, 'model_switch_internal_at': 100.9})
    overlay.draw_popup(rect, None, state, None)
    assert label.call_count == 3
    now += feedback.MODEL_SWITCH_NOTICE_SECONDS
    overlay.draw_popup(rect, None, state, None)
    assert label.call_count == 3


@pytest.mark.parametrize('stamp,updated,started_time,compact,fingerprint,not_car', [
  (96.9, 100., 95., False, 'KIA_PV5', False),
  (99.8, 100., 99.9, False, 'KIA_PV5', False),
  (100.1, 100.2, 95., False, 'KIA_PV5', False),
  (99.8, 99.7, 95., False, 'KIA_PV5', False),
  ('99.8', 100., 95., False, 'KIA_PV5', False),
  (99.8, 100., 95., True, 'KIA_PV5', False),
  (99.8, 100., 95., False, 'OTHER', False),
  (99.8, 100., 95., False, 'KIA_PV5', True),
])
def test_model_switch_notice_rejects_old_or_out_of_scope_events(monkeypatch, stamp, updated, started_time, compact, fingerprint, not_car):
  overlay = Pv5DrivingFeedbackOverlay(compact=compact)
  state = SimpleNamespace(CP=SimpleNamespace(carFingerprint=fingerprint, notCar=not_car),
                          started=True, started_frame=10, started_time=started_time, sm=DrivingMessages(),
                          jetlink_status_snapshot=({}, {'updated': updated, 'model_switch_internal_at': stamp}))
  monkeypatch.setattr(feedback.time, 'monotonic', lambda: 100.)
  with patch.object(feedback, 'draw_text_ui_style') as label:
    overlay.draw_popup(rl.Rectangle(30, 30, 2100, 1020), None, state, None)
    label.assert_not_called()


@pytest.mark.parametrize('compact', [False, True])
def test_manual_pv5_wheel_slip_draws_yellow_and_yields_to_vehicle_alert(monkeypatch, compact):
  sm = DrivingMessages()
  cp, cs = sm['carParams'], sm['carState']
  cp.carFingerprint = 'KIA_PV5'
  cs.canValid, cs.gearShifter = True, 'drive'
  cs.pv5WheelSlipActive, cs.pv5WheelSlipEpisode = True, 1
  assert not sm['carControl'].latActive and not sm['carControl'].longActive
  state = SimpleNamespace(CP=cp, started=True, started_frame=10, sm=sm)
  overlay = Pv5DrivingFeedbackOverlay(compact=compact)
  rect = rl.Rectangle(0, 0, 800 if compact else 2100, 480 if compact else 1020)
  monkeypatch.setattr(feedback.time, 'monotonic', lambda: 100.)
  monkeypatch.setattr(feedback.rl, 'draw_rectangle_rounded', lambda *_: None)
  with patch.object(feedback, 'draw_text_ui_style') as label, patch.object(feedback.rl, 'draw_rectangle_rounded_lines_ex') as outline:
    overlay.draw_popup(rect, None, state, None)
    assert label.call_args.args[0] == '가속 중 휠 슬립 의심'
    accent = outline.call_args.args[-1]
    assert (accent.r, accent.g, accent.b, accent.a) == (255, 217, 75, 255)
    overlay.warning = True
    label.reset_mock()
    overlay.draw_popup(rect, None, state, None)
    label.assert_not_called()
    overlay.warning = False
    overlay.draw_popup(rect, None, state, None)
    assert label.call_args.args[0] == '가속 중 휠 슬립 의심'
    label.reset_mock()
    sm.valid['carState'] = False
    overlay.draw_popup(rect, None, state, None)
    label.assert_not_called()


@pytest.mark.parametrize('condition', ['other', 'notCar', 'noCan', 'timeout', 'park', 'stale', 'previousFrame', 'false', 'zero'])
def test_wheel_slip_notice_rejects_invalid_or_previous_detector_state(condition):
  sm = DrivingMessages()
  cp, cs = sm['carParams'], sm['carState']
  cp.carFingerprint = 'KIA_PV5' if condition != 'other' else 'OTHER'
  cp.notCar = condition == 'notCar'
  cs.canValid, cs.canTimeout = condition != 'noCan', condition == 'timeout'
  cs.gearShifter = 'park' if condition == 'park' else 'drive'
  cs.pv5WheelSlipActive, cs.pv5WheelSlipEpisode = condition != 'false', int(condition != 'zero')
  if condition == 'stale':
    sm.logMonoTime['carState'] -= 400_000_000
  assert driving_notice_events(sm, 100., started_frame=11 if condition == 'previousFrame' else 10) == ()


def test_wheel_slip_notice_yields_to_existing_popup_priorities():
  tracker = DrivingNoticeTracker()
  assert tracker.update(('wheelSlip',), 100.) == 'wheelSlip'
  assert tracker.update(('wheelSlip', 'curve'), 100.1, decelerating=True) == 'wheelSlip'
  assert tracker.update(('wheelSlip', 'cutin'), 100.2) == 'cutin'
  assert tracker.update(('wheelSlip', 'laneChange'), 100.25) == 'laneChange'
  assert tracker.update(('wheelSlip',), 100.3, blocked=True) is None


def test_comma_deceleration_uses_active_plan_and_fresh_inputs():
  sm = braking_messages()
  assert sample_deceleration_popup(sm, 10, 100., 80.) == '방지턱 감속'
  assert sample_deceleration_popup(sm, 10, 100., None) is None
  assert sample_deceleration_popup(sm, 11, 100., 80.) is None
  sm.recv_time['carrotMan'] = 98.
  assert sample_deceleration_popup(sm, 10, 100., 80.) is None
  sm.recv_time['carrotMan'] = 100.
  sm['longitudinalPlan'].cruiseTarget = 50.
  assert sample_deceleration_popup(sm, 10, 100., 80.) is None
  sm['longitudinalPlan'].cruiseTarget = 55.
  sm['carControl'].longActive = False
  assert sample_deceleration_popup(sm, 10, 100., 80.) is None


@pytest.mark.parametrize('source', ('cam', 'hda', 'waze'))
def test_camera_popup_uses_final_camera_target_and_live_distance(source, monkeypatch):
  sm = braking_messages()
  carrot = sm['carrotMan']
  carrot.desiredSource = source
  carrot.decelCameraTargetKph = 50
  carrot.decelCameraDistanceM = 250
  state = SimpleNamespace(CP=SimpleNamespace(carFingerprint='KIA_PV5', notCar=False),
                          started=True, started_frame=10, sm=sm, jetlink_badge=('jetSON', 'active'))
  monkeypatch.setattr(feedback.time, 'monotonic', lambda: 100.)
  right_edges = []
  monkeypatch.setattr(feedback.rl, 'draw_rectangle_rounded', lambda box, *_: right_edges.append(box.x + box.width))
  monkeypatch.setattr(feedback.rl, 'draw_rectangle_rounded_lines_ex', lambda *_: None)
  monkeypatch.setattr(feedback.rl, 'draw_circle_v', lambda *_: None)
  overlay = Pv5DrivingFeedbackOverlay()
  overlay.camera_texture = SimpleNamespace(id=1, width=128, height=96)
  textures = []
  monkeypatch.setattr(feedback.rl, 'draw_texture_pro', lambda *args: textures.append(args))
  with patch.object(feedback, 'draw_text_ui_style') as draw:
    overlay.draw_popup(rl.Rectangle(30, 30, 2100, 1020), None, state, 80.)
    title, detail = (call.args for call in draw.call_args_list)
    assert title[0] == '과속카메라 단속 50 km/h 감속 중'
    assert detail[0] == '250 m 남음' and detail[2] > title[2]
    assert right_edges[0] < 1680
    assert len(textures) == 1 and textures[0][0] is overlay.camera_texture
    dest = textures[0][2]
    assert dest.width == pytest.approx(64.8 * 1.8) and dest.height == pytest.approx(48.6 * 1.8)
    assert overlay.popup_slide._motion_enter == overlay.popup_slide._motion_repeat == ()
  carrot.decelCameraDistanceM = 120
  assert sample_deceleration_popup(sm, 10, 100., 80.).endswith('120 m 남음')
  carrot.decelCameraDistanceM = 0
  assert sample_deceleration_popup(sm, 10, 100., 80.) == '과속카메라 감속 중\n목표 50 km/h'
  carrot.decelCameraTargetKph = 0
  assert sample_deceleration_popup(sm, 10, 100., 80.) in ('단속 구간 감속', '제한속도 적용')


@pytest.mark.parametrize('source', ('vturn', 'route'))
def test_curve_popup_uses_applied_plan_target(source):
  sm = braking_messages()
  sm['carrotMan'].desiredSource = source
  sm['carrotMan'].vTurnSpeed = -45
  assert sample_deceleration_popup(sm, 10, 100., 80.) == '커브 감속 중\n목표 55 km/h'
  assert driving_notice_text('curve', -45) == '전방 커브 접근\n예상 45 km/h'


def test_popup_slides_once_and_urgent_or_vehicle_alert_takes_priority(monkeypatch):
  state = SimpleNamespace(CP=SimpleNamespace(carFingerprint='KIA_PV5', notCar=False),
                          started=True, started_frame=10, sm=braking_messages())
  overlay = Pv5DrivingFeedbackOverlay()
  rect = rl.Rectangle(30, 30, 2100, 1020)
  now, warning = 100., 0
  frames = []
  dots = []
  monkeypatch.setattr(feedback.time, 'monotonic', lambda: now)
  monkeypatch.setattr(feedback, 'pv5_steering_warning', lambda *args, **kwargs: warning)
  monkeypatch.setattr(feedback.rl, 'draw_rectangle_rounded', lambda box, *_: frames.append((box.y, box.width, box.height)))
  monkeypatch.setattr(feedback.rl, 'draw_rectangle_rounded_lines_ex', lambda *_: None)
  monkeypatch.setattr(feedback.rl, 'draw_circle_v', lambda *args: dots.append(args))
  with patch.object(feedback, 'draw_text_ui_style') as label:
    overlay.draw_popup(rect, None, state, 80.)
    assert frames[-1] == (-48., 1232., 136.)
    assert len(dots) == 12
    assert label.call_args.args[0] == '방지턱 감속'
    now += DRIVING_POPUP_ENTER_SECONDS / 2
    warning = 1
    overlay.draw_popup(rect, None, state, 80.)
    assert frames[-1][0] == pytest.approx(41.25)
    assert label.call_args.args[0] == '조향 요구량 높음'
    warning = 2
    overlay.draw_popup(rect, None, state, 80.)
    assert frames[-1][0] == 54.
    assert label.call_args.args[0] == '전방 주시, 조향 요구량 높음'
    assert len(dots) == 12
    warning = 1
    overlay.draw_popup(rect, None, state, 80.)
    assert label.call_args.args[0] == '전방 주시, 조향 요구량 높음'
    overlay.warning = True
    overlay.draw_popup(rect, None, state, 80.)
    assert len(frames) == 4
    overlay.warning = False
    overlay.draw_popup(rect, None, state, 80.)
    assert frames[-1][0] == -48.


def test_popup_hold_does_not_restart_for_updated_distance_or_queue_lower_priority():
  slide = DrivingPopupSlide()
  slide.update(100., deceleration='카메라 감속 중\n250 m 남음', decel_label='cam')
  assert slide.top(100., 24., 100., urgent=False) < 24.
  assert slide.update(100.1, deceleration='카메라 감속 중\n240 m 남음', decel_label='cam').text.endswith('240 m 남음')
  assert slide.update(100.12, notice='curve').motion == 'camera'
  assert slide.top(100.3, 24., 100., urgent=False) == 24.
  assert slide.update(101., deceleration='카메라 감속 중\n200 m 남음', decel_label='cam').text.endswith('200 m 남음')
  assert slide.top(101., 24., 100., urgent=False) == 24.
  assert slide.update(101.29).motion == 'camera'
  assert slide.update(101.30).motion == 'camera'
  assert slide.top(101.30, 24., 100., urgent=False) == 24.
  assert slide.update(101.41).motion == 'camera'
  assert slide.top(101.41, 24., 100., urgent=False) == pytest.approx(11.5)
  assert slide.update(101.30 + DRIVING_POPUP_EXIT_SECONDS) is None


def test_popup_exit_is_interrupted_and_same_event_gets_a_fresh_hold():
  slide = DrivingPopupSlide()
  assert slide.update(100., warning=1).warning == 1
  slide.top(100., 24., 100., urgent=False)
  assert slide.top(100.25, 24., 100., urgent=False) == 24.
  assert slide.update(101.25).warning == 1
  assert slide.update(101.35, warning=1).warning == 1
  assert slide.top(101.35, 24., 100., urgent=False) == 24.
  assert slide.update(102.34).warning == 1
  assert slide.top(102.34, 24., 100., urgent=False) == 24.
  assert slide.update(102.35).warning == 1
  assert slide.top(102.45, 24., 100., urgent=False) < 24.
  assert slide.update(102.45, warning=2).warning == 2
  assert slide.top(102.45, 24., 100., urgent=True) == 24.
  slide.reset()
  assert slide.update(102.46) is None
