import math
from types import SimpleNamespace

import pytest

from opendbc.car import Bus, structs
from opendbc.car.hyundai import interface
from opendbc.car.hyundai.carcontroller import apply_steer_angle_limits_physics
from opendbc.car.hyundai.hyundaicanfd import CanBus
from opendbc.car.hyundai.tests.test_pv5_gear import make_state as make_state
from opendbc.car.hyundai.tests.test_pv5_steering_handoff import setup_handoff, steering_can_values, step
from opendbc.car.hyundai.tests.test_pv5_yaw_source import yaw_frame


def curve_setup(monkeypatch, direction, enabled, *, pv5=True, angle=True):
  controller, state, command, settings = setup_handoff(monkeypatch, 2, False, pv5=pv5, angle=angle)
  controller.CP.safetyConfigs = [structs.CarParams.SafetyConfig()]
  controller.CAN = CanBus(controller.CP)
  settings['Pv5YawTrackingAssist'] = enabled
  state.out.vEgo = state.out.vEgoRaw = 15.0
  state.out.steeringAngleDeg = direction * 10.0
  command.actuators.steeringAngleDeg = direction * 12.0
  command.actuators.curvature = -direction * 0.004
  command.pv5YawTrackingHeadroomDeg = 1.0
  command.angularVelocity = [0.0, 0.0, math.radians(-direction * 2.2)]
  return controller, state, command, settings


def curve_step(controller, state, command, yaw_deg_s, *, corrupt_crc=False, mdps='valid', stale_headroom=False):
  stamp = (controller.frame + 1) * 10_000_000
  command.pv5YawTrackingMonoTime = max(0, stamp - 70_000_000) if stale_headroom else stamp
  source = controller.pv5_yaw_source
  if source is not None and yaw_deg_s is not None:
    frame = yaw_frame(controller.frame % 256, round(32768 + yaw_deg_s / .005), corrupt=corrupt_crc)
    source.update([(stamp, [frame])], stamp, stamp)
  return step(controller, state, command, mdps=mdps)


def replay_curve(monkeypatch, direction, enabled, *, scenario=None):
  controller, state, command, _ = curve_setup(monkeypatch, direction, enabled)
  # These fields belong to the controller output even if an incoming builder has values.
  command.actuators.pv5YawTrackingEnabled = not enabled
  command.actuators.pv5YawTrimDeg = -10.0
  if scenario == 'no_headroom':
    command.pv5YawTrackingHeadroomDeg = 0.0
  elif scenario == 'untrusted_headroom':
    command.pv5YawTrackingHeadroomDeg = math.nan
  elif scenario == 'yaw_disagreement':
    command.angularVelocity = [0.0, 0.0, math.radians(direction * 2.2)]
  elif scenario == 'invalid_gear':
    state.out.gearShifter = 'park'
  elif scenario == 'emergency':
    state.adrv_0x161 = {'ALERTS_1': 11}
    state.lfa_alt = {'LKAS_ANGLE_CMD': -7.0, 'LKAS_ANGLE_MAX_TORQUE': 110, 'LKAS_ANGLE_ACTIVE': 2}

  trace = []
  for frame in range(420):
    if scenario == 'override_recovery':
      state.out.steeringPressed = 260 <= frame < 300
      state.out.steeringTorque = 300 if state.out.steeringPressed else 0
    previous_angle = controller.apply_angle_last
    output, messages = curve_step(
      controller, state, command, None if scenario == 'missing_yaw' else direction * 2.2,
      corrupt_crc=scenario == 'wrong_checksum', mdps='silent' if scenario == 'missing_mdps' else 'valid',
      stale_headroom=scenario == 'stale_headroom',
    )
    angle, cap = steering_can_values(controller, messages, True)
    assert output.pv5YawTrackingEnabled == enabled
    if output.pv5YawTrimDeg:
      assert enabled and scenario in (None, 'override_recovery')
      assert not state.out.steeringPressed and cap == 250
      assert 0 < direction * output.pv5YawTrimDeg <= 1.0
      assert output.steeringAngleDeg == pytest.approx(command.actuators.steeringAngleDeg + output.pv5YawTrimDeg, abs=1e-6)
    if scenario is None and frame == 419:
      assert bool(output.pv5YawTrimDeg) == enabled
    if scenario == 'emergency':
      assert angle == pytest.approx(7.0)
      assert cap == 110
    else:
      assert angle == pytest.approx(output.steeringAngleDeg, abs=.050001)
      assert cap == pytest.approx(output.torqueOutputCan, abs=.5)
      assert abs(output.steeringAngleDeg - previous_angle) <= .364
      assert 0 <= cap <= 250
    trace.append((angle, output.torqueOutputCan, messages))
  return trace


@pytest.mark.parametrize('direction', (-1, 1))
def test_yaw_feedback_reaches_actual_angle_can_without_changing_authority(monkeypatch, direction):
  stock = replay_curve(monkeypatch, direction, False)
  assisted = replay_curve(monkeypatch, direction, True)
  assert [row[1] for row in assisted] == [row[1] for row in stock]
  assert stock[-1][1] == 250.0
  angle_delta = direction * (assisted[-1][0] - stock[-1][0])
  assert 0.1 < angle_delta <= 1.000001
  assert assisted[-1][2] != stock[-1][2]
  assert all(row[0] == assisted[-1][0] for row in assisted[-100:])


@pytest.mark.parametrize('scenario', ('no_headroom', 'untrusted_headroom', 'stale_headroom', 'yaw_disagreement', 'invalid_gear',
                                      'missing_yaw', 'wrong_checksum', 'missing_mdps', 'emergency'))
def test_unqualified_yaw_feedback_keeps_stock_can_bytes(monkeypatch, scenario):
  stock = replay_curve(monkeypatch, 1, False, scenario=scenario)
  assert replay_curve(monkeypatch, 1, True, scenario=scenario) == stock


def test_driver_override_and_low_authority_recovery_disable_yaw_feedback(monkeypatch):
  stock = replay_curve(monkeypatch, 1, False, scenario='override_recovery')
  assisted = replay_curve(monkeypatch, 1, True, scenario='override_recovery')
  assert assisted[250][0] > stock[250][0]
  assert [row[1] for row in assisted] == [row[1] for row in stock]
  assert assisted[299][1] < 250.0
  assert assisted[299:320] == stock[299:320]


@pytest.mark.parametrize('reverse', (False, True))
def test_limited_nominal_angle_requires_new_yaw_qualification(monkeypatch, reverse):
  controller, state, command, _ = curve_setup(monkeypatch, 1, True)
  for _ in range(180):
    output, messages = curve_step(controller, state, command, 2.2)
  assert steering_can_values(controller, messages, True)[0] > 12.1

  # A same-direction jump isolates the nominal rate limiter from yaw sign checks.
  direction = -1.0 if reverse else 1.0
  yaw = direction * 2.2
  command.actuators.steeringAngleDeg = -12.0 if reverse else 35.0
  command.actuators.curvature = -direction * 0.004
  command.angularVelocity = [0.0, 0.0, math.radians(-yaw)]
  for _ in range(10):
    requested = command.actuators.steeringAngleDeg
    stock_angle = apply_steer_angle_limits_physics(
      requested, controller.apply_angle_last, state.out.vEgoRaw, state.out.steeringAngleDeg,
      command.latActive, controller.CP.wheelbase, controller.CP.steerRatio,
      controller.params.ANGLE_LIMITS.STEER_ANGLE_MAX, state.modelV2,
    )
    assert abs(stock_angle - requested) > 1.0
    output, messages = curve_step(controller, state, command, yaw)
    angle, cap = steering_can_values(controller, messages, True)
    assert output.steeringAngleDeg == pytest.approx(stock_angle, abs=1e-6)
    assert angle == pytest.approx(stock_angle, abs=.050001)
    assert cap == 250
    assert controller.pv5_yaw_tracking.offset == 0.0

  command.actuators.steeringAngleDeg = direction * 12.0
  for _ in range(100):
    output, _ = curve_step(controller, state, command, yaw)
    if abs(output.steeringAngleDeg - direction * 12.0) <= 1e-6:
      break
  else:
    pytest.fail('stock angle did not reach the requested angle')

  # Rebuild the 320 ms request history, then 250 ms of fresh yaw evidence.
  for _ in range(56):
    output, _ = curve_step(controller, state, command, yaw)
    assert output.steeringAngleDeg == pytest.approx(direction * 12.0)
  for _ in range(60):
    _, messages = curve_step(controller, state, command, yaw)
  angle, cap = steering_can_values(controller, messages, True)
  assert 12.1 < angle * direction <= 13.0
  assert cap == 250


def test_live_setting_disable_clears_yaw_source_and_restores_stock_angle(monkeypatch):
  controller, state, command, settings = curve_setup(monkeypatch, 1, True)
  for _ in range(180):
    _, messages = curve_step(controller, state, command, 2.2)
  assert steering_can_values(controller, messages, True)[0] > 12.1

  settings['Pv5YawTrackingAssist'] = False
  for _ in range(55):
    output, messages = curve_step(controller, state, command, 2.2)
    assert output.torqueOutputCan == 250.0
  assert controller.pv5_yaw_source is None
  assert steering_can_values(controller, messages, True) == (12.0, 250)
  assert not output.pv5YawTrackingEnabled and output.pv5YawTrimDeg == 0.0


@pytest.mark.parametrize('pv5,angle', ((False, True), (True, False)))
def test_yaw_setting_never_creates_source_outside_pv5_angle_scope(monkeypatch, pv5, angle):
  controller, state, command, _ = curve_setup(monkeypatch, 1, True, pv5=pv5, angle=angle)
  step(controller, state, command)
  assert controller.pv5_yaw_source is None


@pytest.mark.parametrize('replay', (False, True))
@pytest.mark.parametrize('enabled', (False, True))
def test_interface_feeds_raw_yaw_to_its_controller_on_real_ecan(make_state, monkeypatch, replay, enabled):
  ci, packer, _ = make_state()
  ci.CC, state, command, _ = curve_setup(monkeypatch, 1, enabled)
  step(ci.CC, state, command)  # Poll the existing runtime setting before any CAN arrives.
  bus = ci.can_parsers[Bus.pt].bus
  assert bus == ci.CC.CAN.ECAN == 0

  # Suspend separates BOOTTIME used by SocketCAN stamps from the monotonic apply clock.
  source_stamp = 5_000_000_000
  receipt_stamp = source_stamp if replay else 3_000_000_000
  source_age = 0 if replay else 20_000_000
  clock_reads = []

  def clock_gettime_ns(clock):
    assert clock == interface.time.CLOCK_BOOTTIME
    clock_reads.append('boottime')
    return source_stamp + source_age

  def monotonic_ns():
    clock_reads.append('monotonic')
    return receipt_stamp

  monkeypatch.setattr(interface, 'REPLAY', replay)
  monkeypatch.setattr(interface, 'time', SimpleNamespace(CLOCK_BOOTTIME=7, clock_gettime_ns=clock_gettime_ns, monotonic_ns=monotonic_ns))
  for counter in range(3):
    source_stamp += 10_000_000
    receipt_stamp += 10_000_000
    frames = [yaw_frame(counter, 33168, source=bus),
              packer.make_can_msg('ACCELERATOR', bus, {'GEAR': 5, 'COUNTER': counter})]
    ci.update([(source_stamp, frames)])
  assert ci.can_parsers[Bus.pt].dat[frames[1][0]] == frames[1][1]
  assert clock_reads == (['boottime', 'monotonic'] * 3 if enabled and not replay else [])

  source = ci.CC.pv5_yaw_source
  if enabled:
    last_valid = receipt_stamp + 60_000_000 - source_age
    assert source.read(last_valid) == pytest.approx(2.0)
    assert source.read(last_valid + 1) is None
  else:
    assert source is None
