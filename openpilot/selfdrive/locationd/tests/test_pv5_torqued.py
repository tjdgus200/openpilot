import pytest

from openpilot.cereal import car
from openpilot.selfdrive.locationd import torqued


def car_params(*, brand='hyundai', fingerprint='KIA_PV5', steer='angle', tuning='pid', not_car=False):
  cp = car.CarParams.new_message(brand=brand, carFingerprint=fingerprint, steerControlType=steer, notCar=not_car)
  cp.lateralTuning.init(tuning)
  if tuning == 'torque':
    cp.lateralTuning.torque.latAccelFactor = 2.0
    cp.lateralTuning.torque.friction = 0.25
  return cp


def run_torqued(monkeypatch, cp, settings, stop_frame):
  published, saved, reads = {}, {}, []
  inputs = None

  class EndOfFrames(Exception):
    pass

  class Inputs:
    frame = -1
    updated = {'carState': True}
    logMonoTime = {'carState': 1_000_000_000}

    def __init__(self, services, *, poll):
      nonlocal inputs
      assert services == ['carControl', 'carOutput', 'carState', 'liveCalibration', 'livePose', 'liveDelay']
      assert poll == 'livePose'
      inputs = self

    def update(self):
      self.frame += 1
      if self.frame > stop_frame:
        raise EndOfFrames

    def all_checks(self):
      return self.frame not in (0, 10)

    def __getitem__(self, service):
      assert service == 'carState'
      return car.CarState.new_message()

  class Publisher:
    def __init__(self, services):
      assert services == ['liveTorqueParameters']

    def send(self, service, msg):
      assert service == 'liveTorqueParameters'
      assert inputs.frame not in published
      data = msg if isinstance(msg, bytes) else msg.to_bytes()
      published[inputs.frame] = torqued.messaging.log_from_bytes(data)

  class Params:
    def get(self, key, *, block=False):
      reads.append(key)
      if key == 'CarParams':
        assert block
        return cp.to_bytes()
      return settings.get(key)

    def put_nonblocking(self, key, data):
      assert key == 'LiveTorqueParameters'
      assert inputs.frame in published
      assert inputs.frame not in saved
      saved[inputs.frame] = torqued.messaging.log_from_bytes(data)
      settings[key] = data

  monkeypatch.setattr(torqued, 'Params', Params)
  monkeypatch.setattr(torqued, 'config_realtime_process', lambda *args: None)
  monkeypatch.setattr(torqued.messaging, 'SubMaster', Inputs)
  monkeypatch.setattr(torqued.messaging, 'PubMaster', Publisher)
  with pytest.raises(EndOfFrames):
    torqued.main()
  return published, saved, reads


@pytest.mark.parametrize('debug', ['0', '1'])
def test_angle_pid_publishes_input_health_without_estimation(monkeypatch, debug):
  monkeypatch.setenv('DEBUG', debug)
  torque_cp = car_params(steer='torque', tuning='torque')
  old_msg = torqued.messaging.new_message('liveTorqueParameters', valid=True)
  old_msg.liveTorqueParameters.version = torqued.VERSION
  old_msg.liveTorqueParameters.useParams = True
  old_msg.liveTorqueParameters.liveValid = True
  old_msg.liveTorqueParameters.latAccelFactorFiltered = 1.75
  old_msg.liveTorqueParameters.points = [[0.1, 0.2]]
  settings = {'CarParamsPrevRoute': torque_cp.to_bytes(), 'LiveTorqueParameters': old_msg.to_bytes()}

  def unexpected_estimator(*args, **kwargs):
    pytest.fail('Angle/PID daemon constructed the torque estimator')

  with monkeypatch.context() as mp:
    mp.setattr(torqued, 'TorqueEstimator', unexpected_estimator)
    published, saved, reads = run_torqued(mp, car_params(), settings, stop_frame=240)

  assert list(published) == list(range(0, 241, 5))
  assert list(saved) == [0, 240]
  assert reads == ['CarParams']
  for frame, msg in list(published.items()) + list(saved.items()):
    assert msg.which() == 'liveTorqueParameters'
    assert msg.valid == (frame not in (0, 10))
    assert msg.logMonoTime > 0
    torque = msg.liveTorqueParameters
    assert torque.version == torqued.VERSION
    assert torque.decay == torqued.MIN_FILTER_DECAY
    assert not torque.useParams
    assert not torque.liveValid
    assert torque.totalBucketPoints == torque.calPerc == torque.maxResets == 0
    assert torque.latAccelFactorRaw == torque.latAccelOffsetRaw == torque.frictionCoefficientRaw == 0
    assert torque.latAccelFactorFiltered == torque.latAccelOffsetFiltered == torque.frictionCoefficientFiltered == 0
    assert len(torque.points) == 0

  # A later torque route with a matching restore key can still use this param.
  published, _, reads = run_torqued(monkeypatch, car_params(steer='torque', tuning='torque'), settings, stop_frame=0)
  assert reads == ['CarParams', 'CarParamsPrevRoute', 'LiveTorqueParameters']
  torque = published[0].liveTorqueParameters
  assert torque.useParams and not torque.liveValid
  assert torque.totalBucketPoints == torque.calPerc == 0
  assert torque.latAccelFactorFiltered == 2.0
  assert torque.frictionCoefficientFiltered == 0.25


@pytest.mark.parametrize(('changes', 'use_params'), [
  ({'steer': 'torque', 'tuning': 'torque'}, True),
  ({'tuning': 'torque'}, True),
  ({'steer': 'torque'}, False),
  ({'tuning': 'lqrDEPRECATED'}, False),
  ({'fingerprint': 'KIA_EV6'}, False),
  ({'fingerprint': ''}, False),
  ({'brand': 'mock'}, False),
  ({'not_car': True}, False),
])
def test_other_configurations_keep_the_estimator(monkeypatch, changes, use_params):
  calls = []

  class Estimator(torqued.TorqueEstimator):
    def handle_log(self, t, which, msg):
      calls.append((t, which))
      super().handle_log(t, which, msg)

  monkeypatch.setattr(torqued, 'TorqueEstimator', Estimator)
  published, saved, reads = run_torqued(monkeypatch, car_params(**changes), {}, stop_frame=10)

  assert reads == ['CarParams', 'CarParamsPrevRoute', 'LiveTorqueParameters']
  assert calls == [(1.0, 'carState')] * 9
  assert list(published) == [0, 5, 10]
  assert list(saved) == [0]
  for frame, msg in published.items():
    assert msg.valid == (frame == 5)
    assert msg.liveTorqueParameters.maxResets == 1
    assert msg.liveTorqueParameters.useParams == use_params
    factor, friction = (2.0, 0.25) if use_params else (0.0, 0.0)
    assert msg.liveTorqueParameters.latAccelFactorFiltered == factor
    assert msg.liveTorqueParameters.frictionCoefficientFiltered == friction
