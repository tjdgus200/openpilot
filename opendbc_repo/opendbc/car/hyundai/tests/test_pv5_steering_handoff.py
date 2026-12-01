from itertools import product

import pytest

from opendbc.can import CANPacker, CANParser
from opendbc.can.parser import get_raw_value
from opendbc.car.hyundai.tests.test_pv5_steering_recovery import setup
from opendbc.car.hyundai.tests.test_steering_handover_controller import step as controller_step
from opendbc.car.hyundai.values import CAR


COMBINATIONS = tuple(product(range(3), (False, True)))


def setup_handoff(monkeypatch, mode, guide, *, camera=True, pv5=True, angle=True):
  controller, state, command, settings = setup(monkeypatch, False, camera=camera, angle=angle)
  if not pv5:
    controller.CP.carFingerprint = CAR.KIA_EV6
  state.out.gearShifter = 'drive'
  state.out.steeringPressed = False
  state.out.steeringTorque = 0
  state.cp = CANParser('hyundai_canfd_generated', [('MDPS', 100), ('WHEEL_SPEEDS', 100)], 0)
  state.rx_packer = CANPacker('hyundai_canfd_generated')
  settings.update(Pv5SteerRecoveryMode=mode, Pv5SteerDirectionGuide=guide)
  return controller, state, command, settings


def step(controller, state, command, *, fresh=True, mdps='valid'):
  if mdps == 'frozen_parser':
    return controller_step(controller, state, command, fresh=fresh)
  stamp = (controller.frame + 1) * 10_000_000
  frames = [state.rx_packer.make_can_msg('WHEEL_SPEEDS', state.cp.bus, {})]
  if mdps != 'silent':
    addr, payload, bus = state.rx_packer.make_can_msg('MDPS', state.cp.bus, {
      'STEERING_COL_TORQUE': state.out.steeringTorque,
      'STEERING_ANGLE_2': -state.out.steeringAngleDeg,
    })
    if mdps == 'bad_checksum':
      payload = bytes([payload[0] ^ 1]) + payload[1:]
    frames.append((addr, payload, bus))
  state.cp.update([(stamp, frames)])
  return controller_step(controller, state, command, fresh=fresh)


def steering_can_values(controller, messages, camera):
  address = 0xCB if camera else 0x12A
  payload = next(data for addr, data, _ in messages if addr == address)
  signals = controller.packer.dbc.addr_to_msg[address].sigs
  angle = signals['LKAS_ANGLE_CMD']
  torque = signals['LKAS_ANGLE_MAX_TORQUE']
  raw_angle = get_raw_value(payload, angle)
  if raw_angle >= 1 << (angle.size - 1):
    raw_angle -= 1 << angle.size
  return -(raw_angle * angle.factor + angle.offset), get_raw_value(payload, torque)


def check_can_angle(controller, output, messages, camera):
  angle, torque = steering_can_values(controller, messages, camera)
  assert angle == pytest.approx(output.steeringAngleDeg, abs=.050001)
  assert torque == pytest.approx(output.torqueOutputCan, abs=.5)


def replay_handoff(monkeypatch, mode, guide, *, camera=True, pv5=True, angle=True):
  controller, state, command, _ = setup_handoff(monkeypatch, mode, guide, camera=camera, pv5=pv5, angle=angle)
  command.actuators.torque = .1
  command.actuators.steeringAngleDeg = 11.
  trace = []
  for frame in range(390):
    state.out.steeringPressed = 90 <= frame < 140
    state.out.steeringTorque = 285 if state.out.steeringPressed else 0
    state.out.steeringAngleDeg = 3. if frame < 90 else min(7., 3. + (frame - 90) * .08)
    last = controller.apply_angle_last
    output, messages = step(controller, state, command)
    if angle:
      check_can_angle(controller, output, messages, camera)
      # 4 m/s^3 jerk and 1.2 s normalization in the existing physical limiter.
      assert abs(output.steeringAngleDeg - last) <= .364
      assert 0 <= output.torqueOutputCan <= 250
    trace.append((output.steeringAngleDeg, output.torqueOutputCan, messages))
  return trace


@pytest.mark.parametrize('camera', (False, True))
def test_all_toggle_combinations_use_actual_limited_can_outputs(monkeypatch, camera):
  traces = {flags: replay_handoff(monkeypatch, *flags, camera=camera) for flags in COMBINATIONS}
  for (mode, guide), trace in traces.items():
    stock = traces[0, False]
    assert trace[:90] == traces[mode, False][:90]
    if mode == 2 or guide:
      assert all(0 <= entry[1] <= 25 for entry in trace[90:140])
    assert trace[-1][:2] == pytest.approx(stock[-1][:2])
  for guide in (False, True):
    stock = traces[0, guide]
    simple = traces[1, guide]
    adaptive = traces[2, guide]
    assert any(abs(a[1] - b[1]) > 1. for a, b in zip(stock[140:245], simple[140:245], strict=True))
    assert any(abs(a[0] - b[0]) > .25 for a, b in zip(simple[165:245], adaptive[165:245], strict=True))


@pytest.mark.parametrize('pv5,angle', ((False, True), (True, False), (False, False)))
def test_toggles_leave_other_cars_and_torque_control_can_byte_identical(monkeypatch, pv5, angle):
  baseline = replay_handoff(monkeypatch, 0, False, pv5=pv5, angle=angle)
  for flags in COMBINATIONS[1:]:
    assert replay_handoff(monkeypatch, *flags, pv5=pv5, angle=angle) == baseline


def aligned_guide(monkeypatch, direction, mode=0):
  controller, state, command, settings = setup_handoff(monkeypatch, mode, True)
  command.actuators.steeringAngleDeg = direction * 10.
  for _ in range(90):
    step(controller, state, command)
  state.out.steeringPressed = True
  state.out.steeringTorque = direction * 285
  guide_angles = []
  previous_authority = 0.
  for tick in range(35):
    state.out.steeringAngleDeg = direction * (3. + tick * .1)
    out, messages = step(controller, state, command)
    check_can_angle(controller, out, messages, True)
    assert out.torqueOutputCan <= previous_authority + 2.5 + 1e-8
    previous_authority = out.torqueOutputCan
    if out.torqueOutputCan:
      guide_angles.append((out.steeringAngleDeg - state.out.steeringAngleDeg) * direction)
  assert guide_angles
  assert all(0 < offset <= 1.1 for offset in guide_angles)
  assert 0 < out.torqueOutputCan <= 25
  return controller, state, command, settings


@pytest.mark.parametrize('direction', (-1, 1))
@pytest.mark.parametrize('event', ('reverse_torque', 'wheel_outruns_command', 'fault', 'timeout', 'duplicate_time',
                                  'frozen_model', 'park', 'disengage', 'disable'))
def test_guide_yields_on_adverse_input(monkeypatch, direction, event):
  controller, state, command, settings = aligned_guide(monkeypatch, direction)
  if event == 'reverse_torque':
    state.out.steeringTorque *= -1
    for _ in range(6):
      state.out.steeringAngleDeg += direction * .1
      output, messages = step(controller, state, command)
      check_can_angle(controller, output, messages, True)
      assert output.torqueOutputCan == 0
    return
  if event == 'wheel_outruns_command':
    state.out.steeringAngleDeg = direction * 9.5
  if event == 'fault':
    state.out.steerFaultTemporary = True
  if event == 'timeout':
    state.out.canTimeout = True
  if event == 'park':
    state.out.gearShifter = 'park'
  if event == 'disengage':
    command.latActive = False
  if event == 'duplicate_time':
    output, messages = controller.update(command.as_reader(), state, controller.frame * 10_000_000)
  elif event == 'frozen_model':
    for _ in range(17):
      output, messages = step(controller, state, command, fresh=False)
  elif event == 'disable':
    settings['Pv5SteerDirectionGuide'] = False
    for _ in range(26):
      last_output = controller.previous_steering_authority
      output, messages = step(controller, state, command)
      assert output.torqueOutputCan <= last_output + 4.5 + 1e-8
    assert output.torqueOutputCan <= 25
    return
  else:
    output, messages = step(controller, state, command)
  check_can_angle(controller, output, messages, True)
  assert output.torqueOutputCan == 0


@pytest.mark.parametrize('mode', (0, 2))
def test_after_guide_release_tracking_lag_cannot_trap_authority(monkeypatch, mode):
  controller, state, command, _ = aligned_guide(monkeypatch, 1, mode=mode)
  state.out.steeringPressed = False
  state.out.steeringTorque = 0
  previous = controller.previous_steering_authority
  for tick in range(380):
    # Once the unresisted release is established, emulate a sudden but small
    # lag and a persistently slow steering response to the model.
    if tick == 130:
      state.out.steeringAngleDeg -= 3.
    output, messages = step(controller, state, command)
    check_can_angle(controller, output, messages, True)
    assert output.torqueOutputCan - previous <= 1.5 + 1e-8
    if tick >= 130:
      assert previous - output.torqueOutputCan <= 1e-8
    previous = output.torqueOutputCan
  assert output.steeringAngleDeg - state.out.steeringAngleDeg > 1.
  assert output.torqueOutputCan == 250.


@pytest.mark.parametrize('mdps', ('silent', 'frozen_parser'))
def test_stale_mdps_yields_with_or_without_other_real_can_frames(monkeypatch, mdps):
  controller, state, command, _ = aligned_guide(monkeypatch, 1)
  last_mdps = state.cp.ts_nanos['MDPS']['STEERING_ANGLE_2']
  for tick in range(1, 8):
    output, messages = step(controller, state, command, mdps=mdps)
    check_can_angle(controller, output, messages, True)
    assert state.cp.ts_nanos['MDPS']['STEERING_ANGLE_2'] == last_mdps
    wheel_stamp = state.cp.ts_nanos['WHEEL_SPEEDS']['COUNTER']
    assert wheel_stamp == last_mdps + (tick * 10_000_000 if mdps == 'silent' else 0)
    assert state.cp.can_valid and not state.cp.bus_timeout
    assert controller.pv5_steering_handoff.guide_active == (tick <= 5)
  assert output.torqueOutputCan == 0


def test_bad_mdps_packet_revokes_guide_before_cached_input_expires(monkeypatch):
  controller, state, command, _ = aligned_guide(monkeypatch, 1)
  last_mdps = state.cp.ts_nanos['MDPS']['STEERING_ANGLE_2']
  state.out.steeringAngleDeg += .1
  output, messages = step(controller, state, command, mdps='bad_checksum')
  check_can_angle(controller, output, messages, True)
  assert state.cp.ts_nanos['MDPS']['STEERING_ANGLE_2'] == last_mdps
  assert state.cp.message_states[0xEA].last_invalid_nanos == last_mdps + 10_000_000
  assert state.cp.can_valid
  assert output.torqueOutputCan == 0


def receive_oem_steering(controller, state, *, alerts, angle_active=2, angle_message='valid'):
  if not hasattr(state, 'cp_cam'):
    state.cp_cam = CANParser('hyundai_canfd_generated', [('ADRV_0x161', 50), ('LFA_ALT', 100), ('LFA', 100)], 2)
  bus = state.cp_cam.bus
  stamp = (controller.frame + 1) * 10_000_000
  frames = [
    state.rx_packer.make_can_msg('ADRV_0x161', bus, {'ALERTS_1': alerts}),
    state.rx_packer.make_can_msg('LFA', bus, {'LKA_ACTIVE': 2}),
  ]
  if angle_message != 'silent':
    addr, payload, src = state.rx_packer.make_can_msg('LFA_ALT', bus, {
      'LKAS_ANGLE_ACTIVE': angle_active, 'LKAS_ANGLE_CMD': -12., 'LKAS_ANGLE_MAX_TORQUE': 84,
    })
    if angle_message == 'bad_checksum':
      payload = bytes([payload[0] ^ 1]) + payload[1:]
    frames.append((addr, payload, src))
  state.cp_cam.update([(stamp, frames)])
  state.adrv_0x161 = state.cp_cam.vl['ADRV_0x161']
  state.lfa_alt = state.cp_cam.vl['LFA_ALT']
  state.lfa = state.cp_cam.vl['LFA']


@pytest.mark.parametrize('mode,guide', ((0, True), (1, True), (2, False), (2, True)))
def test_handoff_preserves_oem_emergency_packet_then_respects_its_last_angle(monkeypatch, mode, guide):
  controller, state, command, _ = setup_handoff(monkeypatch, mode, guide)
  command.actuators.steeringAngleDeg = 10.
  for tick in range(90):
    state.out.steeringPressed = tick >= 60
    state.out.steeringTorque = 285 if state.out.steeringPressed else 0
    state.out.steeringAngleDeg = 3. if tick < 60 else 3. + (tick - 60) * .1
    step(controller, state, command)
  receive_oem_steering(controller, state, alerts=11)
  _, messages = step(controller, state, command)
  assert steering_can_values(controller, messages, True) == pytest.approx((12., 84))
  receive_oem_steering(controller, state, alerts=0)
  output, messages = step(controller, state, command)
  check_can_angle(controller, output, messages, True)
  assert abs(output.steeringAngleDeg - 12.) <= .364


@pytest.mark.parametrize('reason', ('stale', 'rejected', 'inactive', 'missing'))
def test_oem_emergency_does_not_seed_from_unavailable_active_lfa_alt(monkeypatch, reason):
  traces = []
  for enabled in (False, True):
    controller, state, command, _ = setup_handoff(monkeypatch, 2 if enabled else 0, enabled)
    command.actuators.steeringAngleDeg = 10.
    state.out.steeringAngleDeg = 4.
    for _ in range(70):
      step(controller, state, command)
    receive_oem_steering(controller, state, alerts=0)
    step(controller, state, command)
    if reason == 'stale':
      for _ in range(6):
        step(controller, state, command)
    angle_message = {'stale': 'silent', 'rejected': 'bad_checksum', 'inactive': 'valid', 'missing': 'silent'}[reason]
    receive_oem_steering(controller, state, alerts=11, angle_active=1 if reason == 'inactive' else 2,
                         angle_message=angle_message)
    if reason == 'missing':
      state.lfa_alt = None
    _, messages = step(controller, state, command)
    traces.append(messages)
    assert any(addr == 0x12A for addr, _, _ in messages)
    if reason == 'missing':
      assert not any(addr == 0xCB for addr, _, _ in messages)
    else:
      assert steering_can_values(controller, messages, True) == pytest.approx((12., 84))
    receive_oem_steering(controller, state, alerts=0)
    output, messages = step(controller, state, command)
    check_can_angle(controller, output, messages, True)
    if enabled:
      assert abs(output.steeringAngleDeg - state.out.steeringAngleDeg) <= .364
  assert traces[0] == traces[1]


def test_adaptive_recovery_cancels_inflight_ramp_on_driver_repress(monkeypatch):
  traces = []
  for mode in (0, 2):
    controller, state, command, _ = setup_handoff(monkeypatch, mode, False)
    command.actuators.steeringAngleDeg = 12.
    trace = []
    for frame in range(390):
      state.out.steeringPressed = 90 <= frame < 125 or 175 <= frame < 225
      state.out.steeringTorque = 300 if state.out.steeringPressed else 0
      state.out.steeringAngleDeg = 3. if frame < 175 else 7.
      last = controller.apply_angle_last
      output, messages = step(controller, state, command)
      check_can_angle(controller, output, messages, True)
      assert abs(output.steeringAngleDeg - last) <= .364
      trace.append((output.steeringAngleDeg, output.torqueOutputCan))
    traces.append(trace)
  assert traces[0][165][0] != pytest.approx(traces[1][165][0])
  assert traces[1][175][1] == 0
  assert traces[1][195] == pytest.approx((7., 0.))
  assert traces[1][240][0] == pytest.approx(7.)
  assert 7. < traces[1][270][0] < traces[0][270][0]
  assert traces[1][-1][0] == pytest.approx(traces[0][-1][0])


@pytest.mark.parametrize('mode,legacy_simple,legacy_adaptive,expected', (
  (None, False, False, 0),
  (None, True, False, 1),
  (None, False, True, 2),
  (None, True, True, 2),
  (0, True, True, 0),
  (1, False, True, 1),
  (2, True, False, 2),
  (-1, True, True, 0),
  (3, True, True, 0),
  (True, True, True, 0),
  ('bad', True, True, 0),
))
def test_mode_selection_and_legacy_migration(monkeypatch, mode, legacy_simple, legacy_adaptive, expected):
  controller, state, command, settings = setup_handoff(monkeypatch, mode, True)
  if mode is None:
    settings.pop('Pv5SteerRecoveryMode')
  settings['Pv5SimpleSteerRecovery'] = legacy_simple
  settings['Pv5SoftSteerReentry'] = legacy_adaptive
  step(controller, state, command)
  assert controller.pv5_steer_recovery_mode == expected
  assert controller.simple_steer_recovery.enabled == (expected == 1)
  assert controller.pv5_steer_direction_guide


@pytest.mark.parametrize('next_mode', (0, 1))
def test_switching_from_adaptive_while_pressed_cannot_restore_authority_in_one_tick(monkeypatch, next_mode):
  controller, state, command, settings = setup_handoff(monkeypatch, 2, False)
  command.actuators.steeringAngleDeg = 11.
  state.out.steeringAngleDeg = 4.
  for _ in range(100):
    step(controller, state, command)
  state.out.steeringPressed = True
  state.out.steeringTorque = 300
  output, _ = step(controller, state, command)
  assert output.torqueOutputCan == 0
  settings['Pv5SteerRecoveryMode'] = next_mode
  for _ in range(55):
    prior = output.torqueOutputCan
    output, messages = step(controller, state, command)
    check_can_angle(controller, output, messages, True)
    assert output.torqueOutputCan <= prior + 1.5 + 1e-8
  assert controller.pv5_steer_recovery_mode == next_mode
  assert controller.simple_steer_recovery.enabled == (next_mode == 1)


def release_trace(monkeypatch, wheel, target, *, fresh=True, mdps='valid'):
  controller, state, command, _ = setup_handoff(monkeypatch, 2, False)
  command.actuators.steeringAngleDeg = target
  state.out.steeringAngleDeg = wheel
  for _ in range(100):
    step(controller, state, command)
  state.out.steeringPressed = True
  state.out.steeringTorque = 300
  for _ in range(65):
    output, messages = step(controller, state, command)
    check_can_angle(controller, output, messages, True)
    assert output.torqueOutputCan == 0
  state.out.steeringPressed = False
  state.out.steeringTorque = 0
  trace = []
  for _ in range(210):
    previous_angle = controller.apply_angle_last
    output, messages = step(controller, state, command, fresh=fresh, mdps=mdps)
    check_can_angle(controller, output, messages, True)
    assert abs(output.steeringAngleDeg - previous_angle) <= .364
    trace.append((output.steeringAngleDeg, output.torqueOutputCan))
  return trace


@pytest.mark.parametrize('direction', (-1, 1))
def test_adaptive_recovery_near_angle_joins_before_large_gap(monkeypatch, direction):
  near = release_trace(monkeypatch, direction * 4.5, direction * 5.)
  far = release_trace(monkeypatch, direction * 4.5, direction * 12.)
  for trace in (near, far):
    assert all(authority == 0 for _, authority in trace[:19])
    assert trace[-1][1] == 250
    rises = [after[1] - before[1] for before, after in zip(trace, trace[1:], strict=False)]
    assert max(rises) <= 1.5 + 1e-8
  near_start = next(tick for tick, (angle, _) in enumerate(near) if abs(angle - near[-1][0]) < 1e-8)
  far_start = next(tick for tick, (angle, _) in enumerate(far) if abs(angle - far[-1][0]) < 1e-8)
  assert near_start >= 19
  assert near_start < far_start
  assert far[near_start][0] == pytest.approx(direction * 4.5, abs=.5)
  assert abs(far[-1][0]) > abs(near[-1][0])


@pytest.mark.parametrize('fault', ('frozen_model', 'stale_mdps'))
def test_adaptive_recovery_stale_input_prevents_full_authority(monkeypatch, fault):
  trace = release_trace(monkeypatch, 4.5, 12., fresh=fault != 'frozen_model',
                        mdps='silent' if fault == 'stale_mdps' else 'valid')
  assert all(0 <= authority <= 25 for _, authority in trace)
