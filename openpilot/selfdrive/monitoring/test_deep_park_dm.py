import math
from types import SimpleNamespace
from unittest.mock import Mock
import weakref

import pytest

from openpilot.cereal import car, log
from openpilot.common import pv5_parked_dashcam
from openpilot.selfdrive.monitoring import dm2d


@pytest.mark.parametrize("park_mode", ["telemetry", "offroad"])
@pytest.mark.parametrize("enabled", [True, False])
def test_deep_park_quiesces_dm_and_rejects_parked_inputs_on_wake(monkeypatch, enabled, park_mode):
  class Done(Exception):
    pass

  class Socket:
    def __init__(self, service):
      self.service = service

  class Messages(dict):
    tick = 0
    now_ns = 100_000_000_000
    wake_ns = 0

    def update(self, timeout):
      self.tick += 1
      if self.tick == 49:
        raise Done
      polls.append(timeout)
      self.now_ns += timeout * 1_000_000
      if self.tick in (2, 3, 4):
        assert all(reference() is None for _, reference in socket_refs[:2])
      if self.tick == 4:
        self.wake_ns = self.now_ns
      self['deviceState'].started = park_mode != "offroad" or self.tick > 3
      self['deviceState'].pv5ParkOffroad = park_mode == "offroad" and self.tick < 3
      self['deviceState'].pv5ParkWakePending = park_mode == "offroad" and self.tick == 3
      self.logMonoTime['deviceState'] = self.now_ns
      pre_wake = 4 <= self.tick <= 5
      sensor_ns = self.wake_ns if pre_wake else self.now_ns
      self['carState'].steeringTouch.sampleMonoTime = sensor_ns
      self['carState'].steeringTouch.touched = self.tick == 4 or self.tick >= 7
      self['driverStateV2'].cameraFrameMonoTime = sensor_ns
      self.logMonoTime.update(dict.fromkeys(('carState', 'selfdriveState', 'driverStateV2'), self.now_ns))

    def all_checks(self, services):
      return True

  cs = car.CarState.new_message(canValid=True, gearShifter='drive', vEgo=20.)
  cs.steeringTouch.available = cs.steeringTouch.valid = True
  sm = Messages(carState=cs, selfdriveState=log.SelfdriveState.new_message(enabled=True),
                driverStateV2=log.DriverStateV2.new_message(), radarState=log.RadarState.new_message())
  sm['deviceState'] = log.DeviceState.new_message()
  sm.valid = {'deviceState': True}
  sm.logMonoTime = {}
  sm.updated = {'carParams': False, 'radarState': False, 'driverStateV2': True}
  polls, socket_refs, drains, published = [], [], [], []

  def sub_sock(service, *, conflate):
    assert conflate is False
    socket = Socket(service)
    socket_refs.append((service, weakref.ref(socket)))
    return socket

  def drain_sock(socket, *, wait_for_one):
    assert wait_for_one is False
    drains.append((sm.tick, socket.service))
    if socket.service == 'carControl':
      if sm.tick == 5:
        stale_cancel = car.CarControl.new_message()
        stale_cancel.cruiseControl.cancel = True
        return [SimpleNamespace(logMonoTime=sm.wake_ns, carControl=stale_cancel)]
      return []
    if sm.tick not in (4, 5, 6):
      return []
    sample = car.CarState.new_message(canValid=True)
    event = sample.init('buttonEvents', 1)[0]
    # The stale command must not suppress this genuine post-wake CANCEL.
    event.type, event.pressed = ('cancel' if sm.tick == 6 else 'gapAdjustCruise'), True
    stamp = sm.now_ns if sm.tick == 6 else sm.wake_ns
    return [SimpleNamespace(valid=True, logMonoTime=stamp, carState=sample)]

  def publish(service, packet):
    assert service == 'driverMonitoringState'
    published.append((sm.tick, packet.valid, packet.driverMonitoringState.to_dict()))

  def monitoring_packet(valid=True):
    msg = log.Event.new_message(valid=valid)
    msg.init('driverMonitoringState')
    return msg

  def record_interaction(timestamp):
    interactions.append((sm.tick, timestamp))

  def score_fallback(response, *_):
    fallback.append((sm.tick, response))

  class Rate:
    frame = 0

    def keep_time(self):
      self.frame += 1
      cadence.append(sm.tick)

  interactions, fallback, scored, cadence, resets = [], [], [], [], []
  monitor = SimpleNamespace(
    experimental=False, wheel_on_right=False, wheel_factor=1., settings=SimpleNamespace(_ALERT_MIN_SPEED=5.),
    get_state_packet=monitoring_packet, record_interaction=record_interaction,
    configure_context=Mock(), run_step=lambda state, **_: scored.append(state.tick),
    run_without_camera=score_fallback, update_parked_reset=lambda *_: resets.append(sm.tick),
    set_experimental=Mock(),
  )
  monitor_factory = Mock(return_value=monitor)
  params = SimpleNamespace(get_bool=lambda key: enabled and key == 'DriverMonitoringEnabled',
                           get_int=lambda _: 0)

  monkeypatch.delenv('REPLAY', raising=False)
  monkeypatch.setattr(dm2d, 'time', SimpleNamespace(monotonic=lambda: sm.now_ns / 1e9,
                                                  monotonic_ns=lambda: sm.now_ns))
  monkeypatch.setattr(pv5_parked_dashcam, 'supported', lambda _: True)
  monkeypatch.setattr(pv5_parked_dashcam, 'telemetry_only_requested', lambda *_: park_mode == 'telemetry' and sm.tick <= 3)
  monkeypatch.setattr(pv5_parked_dashcam, 'monitoring_pause_allowed', lambda *_: False)
  monkeypatch.setattr(dm2d.messaging, 'SubMaster', lambda *_, **__: sm)
  monkeypatch.setattr(dm2d.messaging, 'PubMaster', lambda _: SimpleNamespace(send=publish), raising=False)
  monkeypatch.setattr(dm2d.messaging, 'sub_sock', sub_sock, raising=False)
  monkeypatch.setattr(dm2d.messaging, 'drain_sock', drain_sock, raising=False)
  monkeypatch.setattr(dm2d, 'new_driver_monitor', monitor_factory)
  monkeypatch.setattr(dm2d, 'DmRatekeeper', lambda _: Rate())
  monkeypatch.setattr(dm2d, 'camera_sample_usable', lambda *_, **__: True)
  monkeypatch.setattr(dm2d, 'parked_reset_eligible', lambda *_, **__: False)
  monkeypatch.setattr(dm2d, 'stationary_pause_eligible', lambda *_, **__: False)

  with pytest.raises(Done):
    dm2d.run_dm2(params, experimental=False)

  assert [(tick, valid) for tick, valid, _ in published if tick <= 3] == [(1, False)]
  assert polls[:5] == [50, 100, 100, 100, 50]
  assert min(tick for tick, _ in drains) == min(cadence) == 4
  assert [service for service, _ in socket_refs] == ['carState', 'carControl'] * 2
  assert [tick for tick in resets if tick <= 3] == [1]
  monitor_factory.assert_called_once()

  wake_packet = published[1][2]
  assert wake_packet['cameraFrameMonoTime'] == 0
  if enabled:
    assert wake_packet['cameraUnavailable']
    assert fallback[:4] == [(4, False), (5, False), (6, True), (7, True)]
    assert interactions[:4] == [(4, -math.inf), (5, -math.inf), (6, (sm.wake_ns + 100_000_000) / 1e9),
                                (7, (sm.wake_ns + 150_000_000) / 1e9)]
    assert scored and min(scored) in (45, 46)
    assert published[-1][2]['cameraFrameMonoTime'] > sm.wake_ns
  else:
    assert wake_packet['dm2Disabled']
    assert not interactions and not fallback and not scored
