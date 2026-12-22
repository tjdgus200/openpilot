"""Exercise the dashboard wake gates at the ordinary deviceState cadence."""
from types import SimpleNamespace as NS

from openpilot.system.manager.park_telemetry import (
  PARK_DASHBOARD_STOP, PARK_INFERENCE, PARK_TELEMETRY_STOP, ParkDriveWake, ParkInferenceHandoff,
)


TICK_NS = 500_000_000


class WakeScenario:
  def __init__(self):
    self.now = 10 * TICK_NS
    self.boot_offset = 0
    self.device = NS(started=False, startedMonoTime=0, pv5ParkWakePending=False)
    self.sm = NS(logMonoTime={}, valid={})
    self.samples = {
      'deviceState': self.device,
      'modelV2': NS(timestampEof=0),
      'selfdriveState': NS(parkedDashcamBlocking=True),
      'carState': NS(canValid=True, canTimeout=False, gearShifter='drive'),
      'carControl': NS(),
    }
    self.wake = ParkDriveWake()
    self.handoff = ParkInferenceHandoff()

  def tick(self, *, parked=False, device_updated=True, memory_ready=True, model=None, car_current=True):
    self.now += TICK_NS
    if device_updated:
      self.sm.logMonoTime['deviceState'] = self.now
    for key in self.samples:
      self.sm.valid[key] = True
    for key in ('selfdriveState', 'carState', 'carControl'):
      self.sm.logMonoTime[key] = self.now if car_current else self.now - TICK_NS
    self.sm.logMonoTime['modelV2'] = self.now if model is not None else self.now - TICK_NS
    self.samples['modelV2'].timestampEof = {
      'old_frame': self.device.startedMonoTime, 'retiring': self.now - 2*TICK_NS, 'future': self.now + 1,
      'delayed': self.now - 50_000_000, 'expired': self.now - 250_000_000,
    }.get(model, self.now) + self.boot_offset
    sm = SampleMap(self.samples, self.sm.logMonoTime, self.sm.valid)
    staged = self.wake.update(sm, parked, self.now, self.now + self.boot_offset)
    inference = self.handoff.supervise({}, parked, self.device.started, False, memory_ready,
                                       sm.logMonoTime['deviceState'], self.now,
                                       defer_dm='dmonitoringmodeld' in staged)
    return set(staged) | set(inference)

  def start(self):
    self.device.started = True
    self.device.startedMonoTime = self.now + TICK_NS
    self.device.pv5ParkWakePending = False


class SampleMap(dict):
  def __init__(self, values, stamps, valid):
    super().__init__(values)
    self.logMonoTime = stamps
    self.valid = valid


def test_dashboard_expands_to_camera_then_dm_then_model_and_checks_live_drive_inputs():
  scenario = WakeScenario()
  assert scenario.tick(parked=True) == set()
  scenario.device.pv5ParkWakePending = True
  assert scenario.tick(parked=True) == set()
  assert scenario.wake.preparing
  scenario.start()

  first = scenario.tick()
  assert set(PARK_INFERENCE) | {'controlsd', 'selfdrived', 'navd'} <= first
  assert first.isdisjoint({'camerad', 'card', 'sensord', 'pandad', 'hardwared', 'ui', 'jetlinkd'})
  assert scenario.tick(device_updated=False) == first

  dm = scenario.tick()
  assert {'modeld', 'signalcolord', 'navd'} <= dm
  assert dm.isdisjoint({'camerad', 'dmonitoringmodeld', 'controlsd', 'selfdrived'})
  assert scenario.tick(device_updated=False) == dm
  assert scenario.tick(memory_ready=False) == dm

  assert scenario.tick(model='old_frame') == dm - {'modeld', 'signalcolord'}
  assert scenario.wake.preparing
  assert scenario.tick() == dm - {'modeld', 'signalcolord'}

  assert scenario.tick(model='current', car_current=False) == set()
  assert scenario.wake.preparing
  assert scenario.tick(model='current') == set()
  assert scenario.wake.preparing  # Live selfdrived still blocks engagement in Drive.
  scenario.samples['selfdriveState'].parkedDashcamBlocking = False
  assert scenario.tick(model='current') == set()
  assert not scenario.wake.preparing


def test_rapid_shift_during_inference_shutdown_does_not_reuse_last_park_frame():
  scenario = WakeScenario()
  scenario.start()
  scenario.tick(parked=True)
  epoch = scenario.device.startedMonoTime
  scenario.samples['selfdriveState'].parkedDashcamBlocking = False
  assert 'controlsd' in scenario.tick()
  assert scenario.wake.preparing
  assert 'modeld' in scenario.tick()
  assert 'navd' in scenario.tick(model='retiring')
  assert 'navd' in scenario.tick(model='future')
  assert scenario.wake.preparing and epoch == scenario.device.startedMonoTime
  assert not scenario.tick(model='current')
  assert not scenario.wake.preparing


def test_native_camera_boot_clock_can_differ_from_python_message_time():
  scenario = WakeScenario()
  scenario.boot_offset = 120_000_000_000
  scenario.tick(parked=True)
  scenario.start()
  scenario.tick()
  scenario.tick()
  scenario.samples['selfdriveState'].parkedDashcamBlocking = False
  assert 'navd' in scenario.tick(model='expired')
  assert 'navd' in scenario.tick(model='future')
  assert scenario.wake.preparing
  assert not scenario.tick(model='delayed')
  assert not scenario.wake.preparing


def test_repark_restarts_camera_stage_and_ignition_off_clears_cold_wake():
  scenario = WakeScenario()
  scenario.tick(parked=True)
  scenario.start()
  first = scenario.tick()
  assert scenario.tick() < first

  scenario.device.started = False
  scenario.tick(parked=True)
  assert not scenario.wake.preparing
  scenario.start()
  assert scenario.tick() == first
  scenario.device.started = False
  assert scenario.tick() == set()
  assert not scenario.wake.preparing and not scenario.handoff.cold

  scenario.start()
  assert scenario.tick(memory_ready=False) == set()
  assert not scenario.wake.preparing


def test_dashboard_only_stop_list_keeps_required_services_outside_park_stops():
  assert set(PARK_DASHBOARD_STOP) == {'updated', 'pv5_basemap_install', 'statsd', 'deleter', 'tombstoned'}
  assert PARK_TELEMETRY_STOP.isdisjoint(PARK_DASHBOARD_STOP)
  assert (PARK_TELEMETRY_STOP | set(PARK_DASHBOARD_STOP)).isdisjoint({
    'pandad', 'hardwared', 'ui', 'jetlinkd', 'pv5_park_view', 'carrot_server', 'dmonitoringd', 'timed', 'modem',
  })
