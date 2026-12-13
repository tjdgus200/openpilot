"""Offline integration checks for the deep Park gate and existing restart admission."""
import ast
from collections import UserDict
from pathlib import Path
from types import MethodType, SimpleNamespace
import unittest
from unittest.mock import patch

from openpilot.common import pv5_parked_dashcam as dashcam
from openpilot.system.manager.park_telemetry import PARK_TELEMETRY_STOP, ParkTelemetry
from openpilot.system.manager.test.process_stop_probe import load_process


TICK_NS = 100_000_000
PLAN_SERVICES = ('longitudinalPlan', 'livePose', 'radarState', 'liveCalibration', 'liveParameters', 'driverAssistance')


class Messages(UserDict):
  def __init__(self):
    car = SimpleNamespace(gearShifter='park', standstill=True, canValid=True, canTimeout=False,
                          vEgo=0.0, vEgoRaw=0.0, gasPressed=False, stockAeb=False,
                          cruiseState=SimpleNamespace(enabled=False))
    control = SimpleNamespace(enabled=False, latActive=False, longActive=False)
    state = SimpleNamespace(enabled=False, active=False, state='disabled', alertStatus='normal',
                            parkedDashcamRequested=False, parkedDashcamBlocking=False)
    panda = SimpleNamespace(pandaType='tres', ignitionLine=False, ignitionCan=True, faultStatus='none',
                            heartbeatLost=False, safetyRxChecksInvalid=False, controlsAllowed=False)
    super().__init__(carParams=SimpleNamespace(brand='hyundai', carFingerprint='KIA_PV5', notCar=False, passive=False),
                     deviceState=SimpleNamespace(started=True, startedMonoTime=1,
                                                 pv5ParkOffroad=False, pv5ParkWakePending=False),
                     pandaStates=[panda],
                     carState=car, carControl=control, selfdriveState=state,
                     parkedDashcamState=SimpleNamespace(inferencePaused=False),
                     managerState=SimpleNamespace(pv5ParkTelemetryOnly=False),
                     controlsState=SimpleNamespace(pv5SteeringZeroWaiting=False),
                     modelV2=SimpleNamespace(timestampEof=0),
                     longitudinalPlan=SimpleNamespace(modelMonoTime=0),
                     livePose=SimpleNamespace(inputsOK=True, sensorsOK=True, posenetOK=True, timestamp=0),
                     driverMonitoringState=SimpleNamespace(dm2Disabled=False, cameraUnavailable=False,
                                                           cameraFrameMonoTime=0))
    self.valid = dict.fromkeys((*self, *PLAN_SERVICES), True)
    self.logMonoTime = dict.fromkeys(self.valid, 0)
    self.alive = self.valid

  def all_checks(self, services):
    return all(self.valid[service] for service in services)


class TestParkTelemetryIntegration(unittest.TestCase):
  def setUp(self):
    device_support = patch.object(dashcam, 'supported', return_value=True)
    device_support.start()
    self.addCleanup(device_support.stop)
    self.messages = Messages()
    self.gate = ParkTelemetry()
    self.settings = {dashcam.TELEMETRY_ONLY_PARAM: True, dashcam.PARAM: True}
    self.params = SimpleNamespace(get=self.settings.get, get_bool=lambda key: self.settings.get(key, False))
    self.now = 0
    self.boot_offset = 0
    self.events = SimpleNamespace(names=[])
    self.events.add = self.events.names.append
    self.selfdrived = SimpleNamespace(sm=self.messages, events=self.events, parked_dashcam_enabled=True,
                                      parked_telemetry_only_enabled=True,
                                      parked_dashcam=dashcam.ParkedDashcamRequest(), enabled=False, active=False,
                                      state_machine=SimpleNamespace(state='disabled'), params=self.params, car_state_valid=True,
                                      car_state_mono_time=0)
    source = Path(__file__).resolve().parents[3] / 'selfdrive/selfdrived/selfdrived.py'
    methods = [node for node in ast.walk(ast.parse(source.read_text(encoding='utf-8')))
               if isinstance(node, ast.FunctionDef) and node.name in ('update_parked_dashcam', '_parked_camera_stop_expected')]
    clock = SimpleNamespace(monotonic_ns=lambda: self.now, CLOCK_BOOTTIME=7,
                            clock_gettime_ns=lambda _: self.now + self.boot_offset)
    namespace = dict(time=clock, pv5_parked_dashcam=dashcam,
                     EventName=SimpleNamespace(dashcamMode='dashcam', selfdriveInitializing='initializing',
                                               pv5SteeringZeroChecking='steering_zero'),
                     State=SimpleNamespace(disabled='disabled'))
    exec(compile(ast.Module(body=methods, type_ignores=[]), str(source), 'exec'), namespace)
    self.update_request = namespace['update_parked_dashcam']
    self.selfdrived._parked_camera_stop_expected = MethodType(namespace['_parked_camera_stop_expected'], self.selfdrived)

  def tick(self, *, model_running=True, live_can=True, live_panda=True, continuity_fault=False,
           device_stage=None, registration_wake=False):
    self.now += TICK_NS
    sm = self.messages
    if self.now == TICK_NS or self.now % (5 * TICK_NS) == 0:
      sm.logMonoTime['deviceState'] = self.now
    if device_stage == 'deep_offroad':
      sm['deviceState'].started = False
      sm['deviceState'].startedMonoTime = 0
      sm['deviceState'].pv5ParkOffroad = True
      sm['deviceState'].pv5ParkWakePending = False
      sm.logMonoTime['deviceState'] = self.now
    elif device_stage == 'wake_start':
      sm['deviceState'].started = True
      sm['deviceState'].startedMonoTime = self.now
      sm['deviceState'].pv5ParkOffroad = False
      sm['deviceState'].pv5ParkWakePending = False
      sm.logMonoTime['deviceState'] = self.now
    if live_can:
      sm.logMonoTime['carState'] = sm.logMonoTime['carControl'] = self.now
    if continuity_fault:
      # Still fresh to consumers, but not a strictly newer service sample for
      # ParkTelemetry's cross-tick continuity check.
      sm.logMonoTime['carControl'] = self.now - 2 * TICK_NS
    if live_panda:
      sm.logMonoTime['pandaStates'] = self.now + self.boot_offset
    self.selfdrived.car_state_mono_time = sm.logMonoTime['carState']
    self.events.names[:] = ['existing_alert']
    self.update_request(self.selfdrived, sm['carState'])
    request = self.selfdrived.parked_dashcam
    if registration_wake:
      boot = self.now + self.boot_offset
      clock = SimpleNamespace(CLOCK_BOOTTIME=7, clock_gettime_ns=lambda _: boot)
      with patch.object(dashcam, 'time', clock):
        request.publish_state(sm['selfdriveState'], boot + TICK_NS)
    else:
      request.publish_state(sm['selfdriveState'], 0)
    sm.logMonoTime['selfdriveState'] = self.now
    if model_running:
      sm['parkedDashcamState'].inferencePaused = dashcam.recording_requested(sm, self.now)
      sm.logMonoTime['parkedDashcamState'] = self.now
    active = self.gate.update(sm, self.params, self.now, self.now + self.boot_offset)
    sm['managerState'].pv5ParkTelemetryOnly = active
    sm.logMonoTime['managerState'] = self.now
    return active

  def enter(self):
    target = self.now + TICK_NS + dashcam.PARK_STANDBY_DELAY_NS
    while self.now + TICK_NS < target:
      self.assertFalse(self.tick())
      self.assertFalse(self.messages['selfdriveState'].parkedDashcamRequested)
    self.assertTrue(self.tick())
    self.assertEqual(self.now, target)

  def test_opt_in_enters_at_ten_minutes_with_fresh_pause_without_another_dwell(self):
    self.enter()
    self.assertEqual(self.now, TICK_NS + dashcam.PARK_STANDBY_DELAY_NS)
    self.assertTrue(self.messages['managerState'].pv5ParkTelemetryOnly)

  def test_registration_resumes_producers_in_park_and_requires_a_new_pause_ack_on_exit(self):
    self.enter()
    for _ in range(3):
      self.assertFalse(self.tick(registration_wake=True))
      self.assertFalse(self.messages['parkedDashcamState'].inferencePaused)
      self.assertTrue(self.messages['selfdriveState'].parkedDashcamBlocking)
      self.assertFalse(self.messages['selfdriveState'].enabled)
      self.assertIn('initializing', self.events.names)
    self.assertFalse(self.tick(model_running=False))
    self.assertTrue(self.messages['selfdriveState'].parkedDashcamRequested)
    # A previous deep lease requires five continuous seconds of fresh Park data.
    for _ in range(49):
      self.assertFalse(self.tick())
    self.assertTrue(self.tick())

  def test_shifting_out_of_park_during_registration_keeps_the_recovery_gate(self):
    self.enter()
    self.assertFalse(self.tick(registration_wake=True))
    self.messages['carState'].gearShifter = 'drive'
    self.assertFalse(self.tick(registration_wake=True))
    self.assertEqual(self.messages['selfdriveState'].pv5ParkedResumeMonoTime, self.now)
    self.assertTrue(self.messages['selfdriveState'].parkedDashcamBlocking)
    self.assertIn('initializing', self.events.names)

  def test_telemetry_opt_out_does_not_enter_deep_park(self):
    self.settings[dashcam.TELEMETRY_ONLY_PARAM] = False
    self.selfdrived.parked_telemetry_only_enabled = False
    self.assertFalse(self.tick())
    self.assertFalse(self.messages['managerState'].pv5ParkTelemetryOnly)

  def test_live_opt_in_cannot_reuse_an_ordinary_dashcam_pause(self):
    self.settings[dashcam.TELEMETRY_ONLY_PARAM] = False
    self.selfdrived.parked_telemetry_only_enabled = False
    for _ in range((dashcam.PARK_ENTRY_DELAY_NS // TICK_NS) + 1):
      self.assertFalse(self.tick())
    self.assertTrue(self.messages['selfdriveState'].parkedDashcamRequested)
    self.settings[dashcam.TELEMETRY_ONLY_PARAM] = True
    self.assertFalse(self.tick())  # Manager may observe the setting before selfdrived does.
    self.assertTrue(self.messages['selfdriveState'].parkedDashcamRequested)
    self.selfdrived.parked_telemetry_only_enabled = True
    self.enter()

  def test_pre_epoch_vehicle_and_pause_samples_do_not_qualify_new_startup(self):
    sm = self.messages
    self.now = TICK_NS
    sm['deviceState'].startedMonoTime = self.now - 10
    sm.logMonoTime['deviceState'] = self.now
    sm['selfdriveState'].parkedDashcamRequested = True
    sm['selfdriveState'].parkedDashcamBlocking = True
    sm['parkedDashcamState'].inferencePaused = True
    sm.logMonoTime['pandaStates'] = self.now + self.boot_offset
    for service in ('carState', 'carControl', 'selfdriveState', 'parkedDashcamState'):
      sm.logMonoTime[service] = self.now - 20
    self.assertFalse(self.gate.update(sm, self.params, self.now, self.now + self.boot_offset))

    self.now += 1
    for service in ('carState', 'carControl', 'selfdriveState', 'parkedDashcamState'):
      sm.logMonoTime[service] = self.now
    self.assertFalse(self.gate.update(sm, self.params, self.now, self.now + self.boot_offset))
    self.now += 1
    for service in ('carState', 'carControl', 'selfdriveState', 'parkedDashcamState'):
      sm.logMonoTime[service] = self.now
    sm.logMonoTime['pandaStates'] = self.now + self.boot_offset
    self.assertFalse(self.gate.update(sm, self.params, self.now, self.now + self.boot_offset))
    self.assertEqual(self.gate._qualification_started_ns, TICK_NS + 1)

  def test_rapid_repark_requires_pause_ack_after_new_qualification(self):
    self.enter()
    prior_pause_stamp = self.messages.logMonoTime['parkedDashcamState']
    self.messages['carState'].gearShifter = 'drive'
    self.assertFalse(self.tick(model_running=False))

    self.messages['carState'].gearShifter = 'park'
    self.assertFalse(self.tick(model_running=False))  # Prior ack remains fresh but predates this episode.
    self.assertLessEqual(self.messages.logMonoTime['parkedDashcamState'], self.gate._qualification_started_ns)
    target = self.now + dashcam.PARK_STANDBY_DELAY_NS
    while self.now < target:
      self.assertFalse(self.tick(model_running=False))
    self.assertTrue(self.messages['selfdriveState'].parkedDashcamRequested)

    self.assertTrue(self.tick(model_running=True))  # New post-boundary pause publication qualifies.
    self.assertGreater(self.messages.logMonoTime['parkedDashcamState'], self.gate._qualification_started_ns)
    self.assertGreater(self.messages.logMonoTime['parkedDashcamState'], prior_pause_stamp)

  def test_deep_park_remains_live_and_drive_waits_for_cold_dependencies(self):
    self.enter()
    for _ in range(5):
      self.assertTrue(self.tick(model_running=False))
      self.assertIn('initializing', self.events.names)
      self.assertTrue(self.selfdrived._parked_camera_stop_expected(self.messages['carState']))
      self.assertEqual(self.messages.logMonoTime['carControl'], self.now)
      self.assertEqual(self.messages.logMonoTime['selfdriveState'], self.now)

    self.messages['carState'].gearShifter = 'drive'
    self.assertFalse(self.tick(model_running=False))
    wake = self.now
    self.assertEqual(self.selfdrived.parked_dashcam.last_resume, wake)
    self.assertFalse(self.selfdrived._parked_camera_stop_expected(self.messages['carState']))
    self.assertIn('initializing', self.events.names)

    sm = self.messages
    sm['modelV2'].timestampEof = wake + TICK_NS
    sm.logMonoTime['modelV2'] = wake + TICK_NS
    sm['longitudinalPlan'].modelMonoTime = wake + TICK_NS
    sm.logMonoTime['longitudinalPlan'] = wake + TICK_NS
    sm['driverMonitoringState'].cameraFrameMonoTime = wake + TICK_NS
    sm.logMonoTime['driverMonitoringState'] = wake + TICK_NS
    self.assertFalse(self.tick())
    self.assertIn('initializing', self.events.names)  # Missing fresh pose from the restarted locationd.

    sm.logMonoTime['livePose'] = wake + 2 * TICK_NS
    sm['livePose'].posenetOK = False
    self.assertFalse(self.tick())
    self.assertIn('initializing', self.events.names)

    sm['livePose'].posenetOK = True

    for failure in ('uninitialized', 'pre-wake', 'future', 'stale', 'pre-wake-DM'):
      with self.subTest(failure=failure):
        target = self.now + TICK_NS
        sm['livePose'].timestamp = {
          'uninitialized': 0, 'pre-wake': wake, 'future': target + 1,
          'stale': target - dashcam.FRESH_NS, 'pre-wake-DM': target,
        }[failure]
        self.publish_recovered_outputs(target, dm_time=wake if failure == 'pre-wake-DM' else target)
        self.assertFalse(self.tick())
        self.assertIn('initializing', self.events.names)

    target = self.now + TICK_NS
    self.publish_recovered_outputs(target, dm_time=target)
    sm['livePose'].timestamp = target
    self.assertFalse(self.tick())
    self.assertEqual(self.events.names, ['existing_alert'])
    self.assertFalse(self.messages['selfdriveState'].parkedDashcamBlocking)

  def publish_recovered_outputs(self, time_ns, *, dm_time):
    sm = self.messages
    for service in ('modelV2', 'longitudinalPlan', 'livePose', 'driverMonitoringState'):
      sm.logMonoTime[service] = time_ns
    sm['modelV2'].timestampEof = sm['longitudinalPlan'].modelMonoTime = time_ns
    sm['driverMonitoringState'].cameraFrameMonoTime = dm_time

  def test_lost_can_freshness_wakes_and_does_not_retain_stale_pause_lease(self):
    self.enter()
    for _ in range(2):
      self.assertTrue(self.tick(model_running=False, live_can=False))
    self.assertFalse(self.tick(model_running=False, live_can=False))
    self.assertFalse(self.tick(model_running=False))

  def test_critical_alert_wakes_in_same_observation(self):
    self.enter()
    self.assertTrue(dashcam.telemetry_only_requested(self.messages, self.now))
    self.messages['selfdriveState'].alertStatus = 'critical'
    self.assertFalse(dashcam.telemetry_only_requested(self.messages, self.now))
    self.assertFalse(self.tick(model_running=False))
    self.assertFalse(self.gate.active)

  def test_ignition_off_wakes_while_hardware_state_still_reports_started(self):
    self.enter()
    panda = self.messages['pandaStates'][0]
    panda.ignitionCan = False
    self.assertFalse(self.tick(model_running=False))
    self.assertTrue(self.messages['deviceState'].started)
    panda.ignitionLine = True
    self.assertFalse(self.tick())  # A new continuous Park interval is required.

  def test_lost_panda_heartbeat_stream_revokes_while_can_still_updates(self):
    self.enter()
    for _ in range(2):
      self.assertTrue(self.tick(model_running=False, live_panda=False))
    self.assertFalse(self.tick(model_running=False, live_panda=False))

  def test_repeated_faults_restart_standby_dwell_without_reentry_flapping(self):
    self.enter()
    activations = [self.now]

    # First lose cross-tick continuity inside update while all consumer
    # freshness checks still pass, then repeat hard panda faults after 3.9 s
    # clean runs. No recovery interval reaches the ten-minute threshold.
    self.assertFalse(self.tick(continuity_fault=True))
    for _ in range(39):
      self.assertFalse(self.tick())

    panda = self.messages['pandaStates'][0]
    for _ in range(2):
      panda.heartbeatLost = True
      self.assertFalse(self.tick())
      panda.heartbeatLost = False
      for _ in range(39):
        self.assertFalse(self.tick())

    self.assertFalse(self.tick())
    recovery_start = self.gate._qualification_started_ns
    was_active = False
    for _ in range(dashcam.PARK_STANDBY_DELAY_NS // TICK_NS):
      active = self.tick()
      if active and not was_active:
        activations.append(self.now)
      was_active = active
    self.assertEqual(activations, [TICK_NS + dashcam.PARK_STANDBY_DELAY_NS, recovery_start + dashcam.PARK_STANDBY_DELAY_NS])

  def test_drive_to_park_starts_a_fresh_episode_without_fault_backoff(self):
    self.enter()
    panda = self.messages['pandaStates'][0]
    panda.heartbeatLost = True
    self.assertFalse(self.tick())
    panda.heartbeatLost = False

    self.messages['carState'].gearShifter = 'drive'
    self.assertFalse(self.tick())
    self.assertFalse(self.gate._park_reentry)
    self.messages['carState'].gearShifter = 'park'
    self.enter()

  def test_deep_park_wake_epoch_bounce_keeps_recovery_latch(self):
    self.enter()
    self.assertFalse(self.tick(device_stage='deep_offroad'))
    self.assertTrue(self.gate._park_reentry)

    # hardwared assigns a new startedMonoTime epoch on deep-stage wake.
    self.assertFalse(self.tick(device_stage='wake_start'))
    self.assertEqual(self.messages['deviceState'].startedMonoTime, self.now)
    panda = self.messages['pandaStates'][0]
    for _ in range(2):
      panda.heartbeatLost = True
      self.assertFalse(self.tick())
      panda.heartbeatLost = False
      for _ in range(39):
        self.assertFalse(self.tick())

    self.assertFalse(self.tick())
    recovery_start = self.gate._qualification_started_ns
    was_active = False
    activations = []
    for _ in range(dashcam.PARK_STANDBY_DELAY_NS // TICK_NS):
      active = self.tick()
      if active and not was_active:
        activations.append(self.now)
      was_active = active
    self.assertEqual(activations, [recovery_start + dashcam.PARK_STANDBY_DELAY_NS])
    self.assertTrue(self.tick())

  def test_unknown_or_stale_gear_does_not_clear_reentry_latch(self):
    self.enter()
    panda = self.messages['pandaStates'][0]
    panda.heartbeatLost = True
    self.assertFalse(self.tick())
    panda.heartbeatLost = False
    self.assertTrue(self.gate._park_reentry)

    self.messages['carState'].gearShifter = 'unknown'
    self.assertFalse(self.tick())
    self.assertTrue(self.gate._park_reentry)
    self.messages['carState'].gearShifter = 'park'
    self.messages.valid['carState'] = False
    self.assertFalse(self.tick())
    self.assertTrue(self.gate._park_reentry)

  def test_native_clock_offset_and_suspend_gap(self):
    self.boot_offset = 30_000_000_000
    self.enter()
    self.assertTrue(self.tick(model_running=False))
    self.boot_offset += 2_000_000_000  # No contiguous supervision across sleep.
    self.assertFalse(self.tick(model_running=False))
    self.assertFalse(self.messages['selfdriveState'].parkedDashcamRequested)
    self.enter()

  def test_panda_control_permission_revokes_deep_park(self):
    self.enter()
    self.messages['pandaStates'][0].controlsAllowed = True
    self.assertFalse(self.tick(model_running=False))

  def test_panda_fault_prevents_entry_and_revokes_active_standby(self):
    self.enter()
    panda = self.messages['pandaStates'][0]
    panda.heartbeatLost = True
    self.assertFalse(self.tick(model_running=False))
    for _ in range(3):
      self.assertFalse(self.tick())

  def test_vehicle_motion_wakes_even_with_gear_still_in_park(self):
    self.enter()
    self.messages['carState'].vEgoRaw = 0.02
    self.assertFalse(self.tick(model_running=False))

  def test_disabling_standby_wakes_without_disabling_parked_dashcam(self):
    self.enter()
    self.settings[dashcam.TELEMETRY_ONLY_PARAM] = False
    self.selfdrived.parked_telemetry_only_enabled = False
    self.assertFalse(self.tick(model_running=False))
    self.assertTrue(self.messages['selfdriveState'].parkedDashcamRequested)

  def test_other_fingerprint_never_reaches_deep_standby(self):
    self.messages['carParams'].carFingerprint = 'KIA_EV9'
    for _ in range(3):
      self.assertFalse(self.tick())

  def test_process_set_stops_cold_dependencies_and_keeps_park_safety_sources(self):
    cold_processes = {'camerad', 'encoderd', 'loggerd', 'modeld', 'locationd', 'plannerd', 'dmonitoringmodeld',
                      'feedbackd', 'navd', 'mapsd', 'carrot_man', 'carrot_navi', 'cweb_push'}
    park_sources = {'card', 'controlsd', 'selfdrived', 'pandad', 'hardwared', 'ui', 'soundd', 'beep', 'jetlinkd',
                    'sensord', 'dmonitoringd', 'carrot_server', 'manage_athenad'}
    self.assertLessEqual(cold_processes, PARK_TELEMETRY_STOP)
    self.assertFalse(park_sources & PARK_TELEMETRY_STOP)

class TestParkTelemetrySupervisor(unittest.TestCase):
  def test_parked_offroad_display_wakes_on_touch_alert_and_gear_exit(self):
    source = Path(__file__).resolve().parents[3] / 'selfdrive/ui/ui_state.py'
    node = next(n for n in ast.walk(ast.parse(source.read_text(encoding='utf-8')))
                if isinstance(n, ast.FunctionDef) and n.name == '_parked_dashcam_screen_due')
    state = SimpleNamespace(park_offroad=True, sm=Messages(), pv5_comma_brightness=False)
    device = state.sm['deviceState']
    device.pv5ParkOffroad = True
    namespace = {'ui_state': state, 'time': SimpleNamespace(monotonic=lambda: 20.)}
    exec(compile(ast.Module(body=[node], type_ignores=[]), str(source), 'exec'), namespace)
    screen = SimpleNamespace(_interaction_time=15., _parked_screen_timeout=dashcam.ParkedScreenTimeout())
    due = MethodType(namespace[node.name], screen)
    self.assertTrue(due(touched=False, critical_alert_visible=False))
    self.assertFalse(due(touched=True, critical_alert_visible=False))
    self.assertFalse(due(touched=False, critical_alert_visible=True))
    screen._interaction_time = 25.
    self.assertFalse(due(touched=False, critical_alert_visible=False))
    screen._interaction_time = 15.
    device.pv5ParkOffroad = False
    self.assertFalse(due(touched=False, critical_alert_visible=False))

  def test_offroad_marker_expires_and_wake_pending_cannot_authorize_hud(self):
    sm = Messages()
    device = sm['deviceState']
    device.started = False
    sm.logMonoTime['deviceState'] = 10
    self.assertFalse(dashcam.offroad_park_requested(sm, 11))  # Older deviceState.
    device.pv5ParkOffroad = True
    self.assertTrue(dashcam.offroad_park_requested(sm, 11))
    self.assertFalse(dashcam.offroad_park_requested(sm, 9))
    self.assertFalse(dashcam.offroad_park_requested(sm, 10 + dashcam.OFFROAD_PARK_LEASE_NS))
    sm.valid['deviceState'] = False
    self.assertFalse(dashcam.offroad_park_requested(sm, 11))
    sm.valid['deviceState'] = True
    device.pv5ParkOffroad, device.pv5ParkWakePending = False, True
    self.assertFalse(dashcam.offroad_park_requested(sm, 11))
    self.assertTrue(dashcam.offroad_park_requested(sm, 11, include_wake=True))
    device.started = True
    self.assertFalse(dashcam.offroad_park_requested(sm, 11, include_wake=True))

  def test_offroad_retains_only_existing_monitor_until_ordinary_offroad(self):
    ns = load_process()
    dm = ns['PythonProcess']('dmonitoringd', 'unused', lambda *_: False)
    dm.proc = SimpleNamespace(exitcode=None, pid=41)
    signals = []
    dm.signal = signals.append
    ensure = ns['ensure_running']
    self.assertEqual(ensure([dm], False, retain_running=('dmonitoringd',)), [dm])
    self.assertEqual(signals, [])
    self.assertEqual(ensure([dm], False), [])
    self.assertEqual(len(signals), 1)
    self.assertEqual(ensure([dm], False, retain_running=('dmonitoringd',)), [])
    dm.proc = None
    self.assertEqual(ensure([dm], False, retain_running=('dmonitoringd',)), [])

  def test_logger_starts_again_only_after_old_child_exits(self):
    for graceful in (True, False):
      with self.subTest(graceful=graceful):
        self.check_logger_wake(graceful)

  def check_logger_wake(self, graceful):
    now = 0.0
    namespace = load_process(clock=SimpleNamespace(monotonic=lambda: now))
    namespace['signal'] = SimpleNamespace(Signals=int, SIGINT=2, SIGKILL=9)
    old = SimpleNamespace(exitcode=None, pid=1)
    new = SimpleNamespace(exitcode=None, pid=2)
    starts, signals = [], []
    new.start = lambda: starts.append(new.pid)
    namespace['Process'] = lambda **kwargs: new

    logger = namespace['NativeProcess']('loggerd', '.', ['./loggerd'], lambda *_: True)
    logger.proc = old

    def send(sig):
      signals.append(sig)


    logger.signal = send
    ensure_running = namespace['ensure_running']
    self.assertEqual(ensure_running([logger], True, not_run=PARK_TELEMETRY_STOP), [])
    self.assertEqual(signals, [2])
    self.assertTrue(logger.shutting_down)

    now = 0.1  # A gear change requests a cold start before the prior logger exits.
    self.assertEqual(ensure_running([logger], True), [logger])
    self.assertIs(logger.proc, old)
    self.assertEqual(starts, [])

    if graceful:
      old.exitcode = 0  # Native logger writes END_OF_ROUTE when SIGINT exits gracefully.
      now = 0.2
    else:
      now = 4.99
      ensure_running([logger], True)
      self.assertEqual(signals, [2])
      self.assertIs(logger.proc, old)
      now = 5.0
      ensure_running([logger], True)
      self.assertEqual(signals, [2, 9])
      self.assertIs(logger.proc, old)
      self.assertEqual(starts, [])
      old.exitcode = -9
      now = 5.1
    ensure_running([logger], True)

    self.assertEqual(starts, [2])
    self.assertIs(logger.proc, new)
    self.assertFalse(logger.shutting_down)
    self.assertEqual(signals, [2] if graceful else [2, 9])
    self.assertEqual(namespace['reports'], [])


if __name__ == '__main__':
  unittest.main()
