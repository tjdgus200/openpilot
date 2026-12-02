import math

import pytest

from opendbc.car.hyundai.pv5_yaw_tracking import Pv5YawTracking


def update(tracker, tick, desired=5., measured=3., **options):
  inputs = dict(now_ns=(tick + 1) * 10_000_000, sample_ns=(tick + 1) * 10_000_000, allowed=True, speed=15., headroom_deg=1.,
                direction_angle=-math.copysign(12., desired), wheelbase=3., steer_ratio=15.)
  inputs.update(options)
  return tracker.update(desired_rate=desired, measured_rate=measured, **inputs)


def test_proportional_only_at_sustained_underrotation():
  tracker = Pv5YawTracking()
  trace = [update(tracker, tick) for tick in range(150)]
  assert trace[:57] == [0.] * 57
  assert -.01 <= trace[57] < 0
  # (5 - 3 - 0.35) deg/s * gain 0.15 * wheelbase 3 * ratio 15 / speed 15.
  assert trace[-1] == pytest.approx(-.7425)
  assert trace[-1] == trace[-10]  # stationary error never accumulates after the slew ramp
  assert update(tracker, 150, measured=4.8) == 0.


@pytest.mark.parametrize('new_inputs', [
  dict(desired=-5., measured=3.),  # model reverses while the car still turns right
  dict(desired=-5., measured=-3.),  # measured and requested yaw reverse together
  dict(desired=4., measured=2.),  # unwinding but still under-rotating
  dict(desired=5., measured=6.),  # overshoot
  dict(desired=5., measured=0.),  # no confirmed response
  dict(allowed=False), dict(measured=None), dict(speed=0.), dict(headroom_deg=0.), dict(desired=math.nan),
  dict(now_ns=150_000_000), dict(now_ns=1_000_000_000),
])
def test_immediate_clear_and_requalification(new_inputs):
  tracker = Pv5YawTracking()
  for tick in range(70):
    delta = update(tracker, tick)
  assert delta < 0
  assert update(tracker, 70, **new_inputs) == 0.
  assert update(tracker, 71) == 0.


def test_limits_and_mirrored_response():
  for sign in (-1, 1):
    tracker = Pv5YawTracking()
    for tick in range(150):
      delta = update(tracker, tick, desired=sign * 5., measured=sign * 3., headroom_deg=.12)
    assert delta == pytest.approx(-sign * .12)


@pytest.mark.parametrize("delay_ticks", (12, 20, 24, 28, 32))
@pytest.mark.parametrize("speed", (6., 15., 28.))
def test_normally_delayed_turn_in_exit_and_s_bend_produce_no_added_angle(delay_ticks, speed):
  # Pure delay with no gain loss, followed by a reversal. A contemporaneous
  # P controller would see a large shortage during each rising ramp.
  rates = [0.] * 50 + [i * .08 for i in range(101)] + [8.] * 80 + [8. - i * .08 for i in range(201)] + [-8.] * 80
  tracker = Pv5YawTracking()
  for tick, requested in enumerate(rates):
    measured = rates[max(0, tick - delay_ticks)]
    assert update(tracker, tick, desired=requested, measured=measured, speed=speed) == 0.


def test_aligned_feedback_uses_physical_measurement_time_at_receive():
  tracker = Pv5YawTracking()
  for tick in range(200):
    # 320 ms true response plus 50 ms CAN age. Using the tick time instead
    # of the original sample time would produce a persistent artificial error.
    requested = 1. + .09 * tick
    measured = 1. + .09 * max(0, tick - 37)
    assert update(tracker, tick, desired=requested, measured=measured,
                  sample_ns=max(1, (tick - 4) * 10_000_000)) == 0.
