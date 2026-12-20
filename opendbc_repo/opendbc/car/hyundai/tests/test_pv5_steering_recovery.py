from types import SimpleNamespace as NS

import pytest

from opendbc.car.hyundai import pv5_carcontroller as carcontroller, pv5_hyundaicanfd as hyundaicanfd
from opendbc.car.hyundai.tests.pv5_controller_fixture import setup_controller, step
from opendbc.car.hyundai.values import CAR


def setup(monkeypatch, enabled, **kwargs):
  controller, cs, cc, settings = setup_controller(monkeypatch, **kwargs)
  controller.CP.brand = 'hyundai'
  controller.CP.carFingerprint = CAR.KIA_PV5
  settings['Pv5SteerRecoveryMode'] = int(enabled)
  params = NS(get=lambda key: settings.get(key), get_int=lambda key: settings.get(key, 0),
              get_bool=lambda key: bool(settings.get(key, False)))
  monkeypatch.setattr(carcontroller, 'Params', lambda: params)
  monkeypatch.setattr(hyundaicanfd, 'Params', lambda: params)
  return controller, cs, cc, settings


@pytest.mark.parametrize('camera', (False, True))
def test_toggle_changes_authority_only_and_reaches_real_can(monkeypatch, camera):
  traces = []
  for enabled in (False, True):
    controller, cs, cc, _ = setup(monkeypatch, enabled, camera=camera)
    trace = []
    for frame in range(360):
      cs.out.steeringPressed = frame < 100
      cs.out.steeringTorque = 350 if frame < 100 else 0
      cs.out.steeringAngleDeg = 12 if frame < 200 else -3
      cc.actuators.steeringAngleDeg = 20 if frame < 200 else -10
      output, messages = step(controller, cs, cc)
      address, byte = (0xCB, 6) if camera else (0x12A, 12)
      payload = next(data for addr, data, _ in messages if addr == address)
      assert abs(payload[byte] - output.torqueOutputCan) <= .5
      assert 25 <= output.torqueOutputCan <= 250
      trace.append((output.steeringAngleDeg, output.torqueOutputCan))
    traces.append(trace)
  assert [x[0] for x in traces[0]] == [x[0] for x in traces[1]]
  assert [x[1] for x in traces[0]] != [x[1] for x in traces[1]]


def test_simple_recovery_does_not_depend_on_valid_model_uncertainty(monkeypatch):
  traces = []
  for uncertainty in (.1, .2, .3):
    controller, cs, cc, _ = setup(monkeypatch, True)
    cs.modelV2.position.yStd = [uncertainty] * 33
    trace = []
    for frame in range(320):
      cs.out.steeringPressed = frame < 100
      cs.out.steeringTorque = 350 if frame < 100 else 0
      output, _ = step(controller, cs, cc)
      trace.append(output.torqueOutputCan)
    traces.append(trace)
  assert traces[0] == traces[1] == traces[2]
  assert traces[0][-1] == 250


@pytest.mark.parametrize('fault', ('can', 'timeout', 'temporary', 'permanent', 'frozen', 'model'))
def test_simple_recovery_retains_input_fault_admission(monkeypatch, fault):
  controller, cs, cc, _ = setup(monkeypatch, True)
  cs.out.steeringPressed = False
  cs.out.steeringTorque = 0
  for _ in range(250):
    output, _ = step(controller, cs, cc)
  assert output.torqueOutputCan == 250
  if fault == 'model':
    cs.modelV2 = None
  elif fault != 'frozen':
    setattr(cs.out, {'can': 'canValid', 'timeout': 'canTimeout', 'temporary': 'steerFaultTemporary',
                     'permanent': 'steerFaultPermanent'}[fault], fault != 'can')
  for _ in range(25):
    output, _ = step(controller, cs, cc, fresh=fault not in ('frozen', 'model'))
  assert output.torqueOutputCan == 25


def test_live_switching_is_bounded_and_deactivation_still_clears_can(monkeypatch):
  controller, cs, cc, settings = setup(monkeypatch, False)
  for _ in range(110):
    output, _ = step(controller, cs, cc)
  settings['Pv5SteerRecoveryMode'] = 1
  last = output.torqueOutputCan
  for _ in range(55):
    output, _ = step(controller, cs, cc)
    assert output.torqueOutputCan <= last + 1.875 + 1e-8
    last = output.torqueOutputCan
  assert controller.pv5_steer_recovery_mode == 1
  settings['Pv5SteerRecoveryMode'] = 0
  for _ in range(55):
    output, _ = step(controller, cs, cc)
    assert output.torqueOutputCan <= last + 1.5 + 1e-8
    last = output.torqueOutputCan
  assert controller.pv5_steer_recovery_mode == 0
  cc.latActive = False
  output, messages = step(controller, cs, cc)
  assert output.torqueOutputCan == 0
  assert next(data[6] for addr, data, _ in messages if addr == 0xCB) == 0
  assert not controller.simple_steer_recovery.enabled


@pytest.mark.parametrize('angle,pv5', ((False, True), (True, False), (False, False)))
def test_other_platforms_and_torque_control_ignore_toggle(monkeypatch, angle, pv5):
  traces = []
  for enabled in (False, True):
    controller, cs, cc, settings = setup(monkeypatch, enabled, angle=angle)
    if not pv5:
      controller.CP.carFingerprint = CAR.KIA_EV6
    assert settings['Pv5SteerRecoveryMode'] == int(enabled)

    def forbidden(*args, **kwargs):
      pytest.fail('PV5 recovery applied outside PV5 angle steering')
    monkeypatch.setattr(controller.simple_steer_recovery, 'update', forbidden)
    trace = []
    for _ in range(120):
      output, messages = step(controller, cs, cc)
      trace.append((output.steeringAngleDeg, output.torqueOutputCan, messages))
    traces.append(trace)
    assert controller.pv5_steer_recovery_mode == 0
  assert traces[0] == traces[1]


@pytest.mark.parametrize('camera', (False, True))
def test_timing_settings_do_not_change_off_controller_or_can(monkeypatch, camera):
  traces = []
  for release, recovery in ((100, 1000), (500, 3000)):
    controller, cs, cc, settings = setup(monkeypatch, False, camera=camera)
    settings.update(Pv5SteerReleaseMs=release, Pv5SteerRecoveryMs=recovery)
    trace = []
    for frame in range(600):
      cs.out.steeringPressed = frame % 210 < 35
      cs.out.steeringTorque = 350 if cs.out.steeringPressed else 0
      cs.out.steeringAngleDeg = 12 if frame < 200 else -3
      cc.actuators.steeringAngleDeg = 20 if frame < 200 else -10
      output, messages = step(controller, cs, cc)
      trace.append((output.to_dict(), messages))
    traces.append(trace)
  assert traces[0] == traces[1]


@pytest.mark.parametrize('camera', (False, True))
def test_settings_reach_controller_and_can_with_same_angle_commands(monkeypatch, camera):
  traces = []
  for release, recovery in ((100, 1000), (200, 1500), (500, 3000)):
    controller, cs, cc, settings = setup(monkeypatch, True, camera=camera)
    settings.update(Pv5SteerReleaseMs=release, Pv5SteerRecoveryMs=recovery)
    trace = []
    for frame in range(500):
      cs.out.steeringPressed = frame < 100
      cs.out.steeringTorque = 350 if frame < 100 else 0
      output, messages = step(controller, cs, cc)
      address, byte = (0xCB, 6) if camera else (0x12A, 12)
      payload = next(data for addr, data, _ in messages if addr == address)
      assert abs(payload[byte] - output.torqueOutputCan) <= .5
      assert 25 <= output.torqueOutputCan <= 250
      trace.append((output.steeringAngleDeg, output.torqueOutputCan))
    assert controller.simple_steer_release_ms == release
    assert controller.simple_steer_recovery_ms == recovery
    assert trace[-1][1] == 250
    traces.append(trace)
  assert [x[0] for x in traces[0]] == [x[0] for x in traces[1]] == [x[0] for x in traces[2]]
  assert next(i for i, x in enumerate(traces[0]) if i > 100 and x[1] == 250) < next(
    i for i, x in enumerate(traces[1]) if i > 100 and x[1] == 250) < next(
    i for i, x in enumerate(traces[2]) if i > 100 and x[1] == 250)


@pytest.mark.parametrize('enabled,angle,pv5', ((True, True, True), (False, True, True), (True, False, True), (True, True, False)))
def test_extra_settings_reads_only_existing_poll_for_enabled_pv5_angle(monkeypatch, enabled, angle, pv5):
  controller, cs, cc, settings = setup(monkeypatch, enabled, angle=angle)
  if not pv5:
    controller.CP.carFingerprint = CAR.KIA_EV6
  reads = []

  def get(key):
    if key in ('Pv5SteerReleaseMs', 'Pv5SteerRecoveryMs'):
      reads.append((controller.frame, key))
      raise ValueError('corrupt test setting')
    return settings.get(key, 0)

  params = NS(get=get, get_int=lambda key: settings.get(key, 0), get_bool=lambda key: bool(settings.get(key, False)))
  monkeypatch.setattr(carcontroller, 'Params', lambda: params)
  for _ in range(120):
    step(controller, cs, cc)
  expected = [(frame, key) for frame in (0, 50, 100) for key in ('Pv5SteerReleaseMs', 'Pv5SteerRecoveryMs')]
  assert reads == (expected if enabled and angle and pv5 else [])
  assert controller.simple_steer_release_ms == 200
  assert controller.simple_steer_recovery_ms == 1500


def test_polled_live_edits_wait_for_next_driver_release(monkeypatch):
  controller, cs, cc, settings = setup(monkeypatch, True)
  settings.update(Pv5SteerReleaseMs=500, Pv5SteerRecoveryMs=3000)
  for frame in range(180):
    cs.out.steeringPressed = frame < 100
    cs.out.steeringTorque = 350 if frame < 100 else 0
    step(controller, cs, cc)
  assert controller.simple_steer_recovery.timing_locked
  settings.update(Pv5SteerReleaseMs=100, Pv5SteerRecoveryMs=1000)
  for _ in range(80):
    previous = controller.previous_steering_authority
    output, _ = step(controller, cs, cc)
    assert output.torqueOutputCan <= previous + .75 + 1e-8
  assert controller.simple_steer_release_ms == 100
  assert controller.simple_steer_recovery_ms == 1000
  assert controller.simple_steer_recovery.release_seconds == .5
  assert controller.simple_steer_recovery.recovery_seconds == 3
  cs.out.steeringPressed = True
  cs.out.steeringTorque = 350
  for _ in range(100):
    step(controller, cs, cc)
  cs.out.steeringPressed = False
  cs.out.steeringTorque = 0
  for _ in range(30):
    step(controller, cs, cc)
  assert controller.simple_steer_recovery.release_seconds == .1
  assert controller.simple_steer_recovery.recovery_seconds == 1


@pytest.mark.parametrize('camera', (False, True))
@pytest.mark.parametrize('direction', (-1, 1))
def test_feedback_accelerates_both_real_can_paths_without_changing_angle_commands(monkeypatch, camera, direction):
  traces = []
  for adaptive in (False, True):
    controller, cs, cc, _ = setup(monkeypatch, True, camera=camera)
    cs.out.vEgoRaw = 15.
    cs.out.steeringAngleDeg = direction * 20.
    cc.actuators.steeringAngleDeg = direction * 30.
    if not adaptive:
      monkeypatch.setattr(controller.simple_steer_recovery, '_update_boost', lambda *args: None)
    trace = []
    for frame in range(480):
      cs.out.steeringPressed = frame < 100
      cs.out.steeringTorque = direction * 350 if frame < 100 else 0
      output, messages = step(controller, cs, cc)
      address, byte = (0xCB, 6) if camera else (0x12A, 12)
      payload = next(data for addr, data, _ in messages if addr == address)
      assert abs(payload[byte] - output.torqueOutputCan) <= .5
      assert 25 <= output.torqueOutputCan <= 250
      trace.append((output.steeringAngleDeg, output.torqueOutputCan))
    traces.append(trace)
  assert [x[0] for x in traces[0]] == [x[0] for x in traces[1]]
  assert [x[1] for x in traces[0][:120]] == [x[1] for x in traces[1][:120]]
  def reaches(trace, cap):
    return next(i for i, sample in enumerate(trace) if i >= 100 and sample[1] >= cap)
  assert reaches(traces[1], 80) < reaches(traces[0], 80)
  assert reaches(traces[1], 250) < reaches(traces[0], 250)
