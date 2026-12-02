import math

import pytest

from opendbc.car.hyundai.pv5_yaw_tracking import Pv5YawTracking


TICK_NS = 10_000_000
WHEELBASE = 2.995
STEER_RATIO = 16.0
BASE_CURVATURE = .004


def wheel_angle(curvature):
  return math.degrees(math.atan(curvature * WHEELBASE)) * STEER_RATIO


def request(tracker, tick, curvature, *, speed=15.0, steering_angle=None, measured=None, sample_age_ticks=0, allowed=True):
  desired_rate = math.degrees(curvature * speed)
  return tracker.update(
    now_ns=(tick + 1) * TICK_NS, sample_ns=max(1, tick + 1 - sample_age_ticks) * TICK_NS,
    allowed=allowed, desired_rate=desired_rate, measured_rate=.65 * desired_rate if measured is None else measured,
    speed=speed, headroom_deg=1.0, direction_angle=-wheel_angle(curvature) if steering_angle is None else steering_angle,
    wheelbase=WHEELBASE, steer_ratio=STEER_RATIO,
  )


@pytest.mark.parametrize('direction', (-1, 1))
def test_small_curvature_and_angle_jitter_keep_sustained_yaw_feedback(direction):
  tracker = Pv5YawTracking()
  corrections = []
  for tick in range(350):
    curvature = direction * BASE_CURVATURE * (1 + .002 * math.sin(tick * .31))
    angle = -wheel_angle(curvature) + .016 * math.sin(tick * .64)
    speed = 15.0 + .03 * math.sin(tick * .17)
    corrections.append(request(tracker, tick, curvature, speed=speed, steering_angle=angle))
  assert all(-direction * offset > .05 for offset in corrections[-100:])


@pytest.mark.parametrize('direction', (-1, 1))
def test_constant_curvature_under_deceleration_is_not_steering_unwind(direction):
  tracker = Pv5YawTracking()
  curvature = direction * BASE_CURVATURE
  for tick in range(150):
    trim = request(tracker, tick, curvature, speed=18.0)
  assert -direction * trim > .05

  for tick in range(150, 450):
    # 2 m/s² deceleration with the same steering curvature and underrotation.
    speed = 18.0 - .020 * (tick - 149)
    assert -direction * request(tracker, tick, curvature, speed=speed) > .05


@pytest.mark.parametrize('cue', ('curvature', 'wheel_angle'))
def test_slow_cumulative_unwind_stops_feedback(cue):
  tracker = Pv5YawTracking()
  angle = wheel_angle(BASE_CURVATURE)
  for tick in range(150):
    trim = request(tracker, tick, BASE_CURVATURE)
  assert trim < -.05

  for tick in range(150, 165):
    # No individual tick crosses the threshold. The decline from the recent
    # peak is visible to only one cue at a time.
    reduced = angle - .008 * (tick - 149)
    curvature = math.tan(math.radians(reduced / STEER_RATIO)) / WHEELBASE if cue == 'curvature' else BASE_CURVATURE
    trim = request(tracker, tick, curvature, steering_angle=-(reduced if cue == 'wheel_angle' else angle))
    if tick < 155:
      assert trim < -.05
  assert trim == 0.0
  assert request(tracker, 165, curvature, steering_angle=-(reduced if cue == 'wheel_angle' else angle)) == 0.0


@pytest.mark.parametrize('delay_center', (20, 26, 32))
def test_normally_delayed_turn_and_sensor_jitter_do_not_generate_trim(delay_center):
  tracker = Pv5YawTracking()
  speed = 15.0
  path = ([.002] * 60 + [.002 + tick * .000028 for tick in range(180)] + [.00704] * 80
          + [.00704 - tick * .000045 for tick in range(290)] + [-.00601] * 80)
  path = [curvature + 6e-6 * math.sin(tick * .47) for tick, curvature in enumerate(path)]
  for tick, curvature in enumerate(path):
    age_ticks = 1 + (tick // 8) % 3
    delay_ticks = max(20, min(32, round(delay_center + 2 * math.sin(tick * .19))))
    measured_curve = path[max(0, tick - age_ticks - delay_ticks)]
    measured = math.degrees(speed * measured_curve) + .018 * math.sin(tick * .73)
    assert request(tracker, tick, curvature, measured=measured, sample_age_ticks=age_ticks) == 0.0


@pytest.mark.parametrize('event', ('reversal', 'admission_loss'))
def test_reversal_and_handoff_or_limiter_cut_off_existing_trim(event):
  tracker = Pv5YawTracking()
  for tick in range(150):
    trim = request(tracker, tick, BASE_CURVATURE)
  assert trim < -.05

  curvature = -BASE_CURVATURE if event == 'reversal' else BASE_CURVATURE
  assert request(tracker, 150, curvature, allowed=event != 'admission_loss') == 0.0
  for tick in range(151, 207):
    assert request(tracker, tick, curvature) == 0.0
  for tick in range(207, 300):
    trim = request(tracker, tick, curvature)
  assert -math.copysign(1.0, curvature) * trim > .05
