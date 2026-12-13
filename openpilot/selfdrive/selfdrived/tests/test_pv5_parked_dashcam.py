from types import SimpleNamespace as NS

import pytest

from openpilot.common import pv5_charge_display as charge_display
from openpilot.common import pv5_parked_dashcam as park

TICK = 100_000_000


def state(**kwargs):
  opts = dict(gearShifter='park', standstill=True, canValid=True, canTimeout=False, vEgoRaw=0., vEgo=0.,
              gasPressed=False, stockAeb=False, cruiseState=NS(enabled=False), wheelSpeeds=NS(fl=0., fr=0., rl=0., rr=0.))
  return NS(**(opts | kwargs))


def control(**kwargs):
  return NS(**(dict(enabled=False, latActive=False, longActive=False) | kwargs))


def enter(gate, start=TICK):
  for now in range(start, start + park.PARK_ENTRY_DELAY_NS, TICK):
    assert not gate.update(True, now)
    assert gate.block_engagement(True, now, now, True)
  since = start + park.PARK_ENTRY_DELAY_NS
  assert not gate.update(True, since - 1)
  assert gate.update(True, since)
  return since


def test_entry_restarts_on_any_interruption_and_exit_needs_new_camera_and_plan():
  gate = park.ParkedDashcamRequest()
  for now in range(TICK, 8*TICK, TICK):
    assert not gate.update(True, now)
  assert not gate.update(False, 8*TICK)
  assert not gate.block_engagement(True, 8*TICK, 8*TICK, True)
  assert gate.last_resume == 0
  since = enter(gate, 9*TICK)
  assert gate.block_engagement(True, since, since, True)
  release = since + TICK
  assert not gate.update(False, release)
  assert gate.block_engagement(True, since, release+1, True)
  assert gate.block_engagement(True, release+1, release, True)
  assert gate.block_engagement(True, release+1, release+1, False)
  assert gate.block_engagement(False, release+1, release+1, True)
  assert not gate.block_engagement(True, release+1, release+1, True)
  enter(gate, release + TICK)


def test_standby_requires_ten_minutes_after_switching_from_ordinary_park_pause():
  gate = park.ParkedDashcamRequest()
  switched = enter(gate) + TICK
  for now in range(switched, switched + park.PARK_STANDBY_DELAY_NS, TICK):
    assert not gate.update(True, now, standby=True, stationary=True)
    assert gate.block_engagement(True, now, now, True)
  assert gate.last_resume == switched
  boundary = switched + park.PARK_STANDBY_DELAY_NS
  assert not gate.update(True, boundary - 1, standby=True, stationary=True)
  assert gate.update(True, boundary, standby=True, stationary=True)
  assert gate.update(True, boundary + TICK)  # Returning to ordinary Park preserves its policy.


@pytest.mark.parametrize('fault', ['motion', 'gas', 'clock_gap', 'clock_reversed', 'suspend'])
def test_standby_restarts_continuous_stationary_dwell(fault):
  gate = park.ParkedDashcamRequest()
  for now in range(TICK, TICK + park.PARK_STANDBY_DELAY_NS, TICK):
    assert not gate.update(True, now, standby=True, stationary=True, boot_ns=now)
  fault_time = now + {'clock_gap': park.FRESH_NS, 'clock_reversed': -1}.get(fault, TICK)
  boot_offset = 2_000_000_000 if fault == 'suspend' else 0
  assert not gate.update(fault != 'gas', fault_time, standby=True, stationary=fault != 'motion', parked_gas=fault == 'gas',
                         boot_ns=fault_time + boot_offset)
  restored = fault_time + TICK
  for now in range(restored, restored + park.PARK_STANDBY_DELAY_NS, TICK):
    assert not gate.update(True, now, standby=True, stationary=True, boot_ns=now + boot_offset)
  boundary = restored + park.PARK_STANDBY_DELAY_NS
  assert gate.update(True, boundary, standby=True, stationary=True, boot_ns=boundary + boot_offset)


def test_registration_publication_deadline_expires_without_settings_poll(monkeypatch):
  if not hasattr(park.time, 'CLOCK_BOOTTIME'):
    pytest.skip('CLOCK_BOOTTIME is unavailable')
  gate = park.ParkedDashcamRequest()
  enter(gate)
  state_msg = NS()
  clock_calls = []
  monkeypatch.setattr(park.time, 'clock_gettime_ns', lambda clock: clock_calls.append(clock) or 1_000)

  gate.publish_state(state_msg, 0)
  assert state_msg.parkedDashcamRequested
  assert not clock_calls  # Normal/null deadline path performs no clock work.
  gate.requested = False
  gate.publish_state(state_msg, 0)
  assert not state_msg.parkedDashcamRequested
  assert not clock_calls
  gate.requested = True

  deadline = 2_000
  gate.publish_state(state_msg, deadline)
  assert not state_msg.parkedDashcamRequested
  monkeypatch.setattr(park.time, 'clock_gettime_ns', lambda clock: 2_000)
  gate.publish_state(state_msg, deadline)  # No settings-thread refresh occurred.
  assert state_msg.parkedDashcamRequested
  assert state_msg.parkedDashcamBlocking
  assert len(clock_calls) == 1


def test_scheduler_stall_cannot_count_as_park_evidence():
  gate = park.ParkedDashcamRequest()
  assert not gate.update(True, TICK)
  assert not gate.update(True, TICK + park.PARK_ENTRY_DELAY_NS)
  since = enter(gate, TICK + park.PARK_ENTRY_DELAY_NS + TICK)
  assert not gate.update(True, since + park.FRESH_NS)
  assert gate.block_engagement(True, since, since, True)
  gate = park.ParkedDashcamRequest(start_after=since)
  assert gate.block_engagement(True, since, since, True)
  assert not gate.block_engagement(True, since+1, since+1, True)


def test_repeated_parked_gas_keeps_model_awake_and_does_not_delay_drive():
  gate = park.ParkedDashcamRequest()
  since = enter(gate)
  for tick in range(1, 21):
    gas = tick % 2 == 1
    assert not gate.update(not gas, since + tick*TICK, parked_gas=gas)
  assert gate.resume_after == since + TICK
  assert gate.block_engagement(True, since, since, True)
  for tick in range(21, 39):
    assert not gate.update(True, since + tick*TICK)
  drive = since + 39*TICK
  assert not gate.update(False, drive)  # Drive at the re-arm deadline
  assert not gate.block_engagement(True, drive, drive, True)
  enter(gate, drive + TICK)


def test_pedal_on_entry_deadline_restarts_summary_but_after_entry_uses_short_rearm():
  gate = park.ParkedDashcamRequest()
  deadline = TICK + park.PARK_ENTRY_DELAY_NS
  for now in range(TICK, deadline, TICK):
    assert not gate.update(True, now)
  assert not gate.update(False, deadline, parked_gas=True)
  released = deadline + TICK
  for now in range(released, released + park.PARK_ENTRY_DELAY_NS, TICK):
    assert not gate.update(True, now)
  assert gate.update(True, released + park.PARK_ENTRY_DELAY_NS)
  pressed = released + park.PARK_ENTRY_DELAY_NS + TICK
  assert not gate.update(False, pressed, parked_gas=True)
  for now in range(pressed + TICK, pressed + park.PEDAL_REARM_NS, TICK):
    assert not gate.update(True, now)
  assert gate.update(True, pressed + park.PEDAL_REARM_NS)


@pytest.mark.parametrize('kwargs', [
  dict(gearShifter='drive'), dict(gearShifter='reverse'), dict(gearShifter='neutral'), dict(gearShifter='unknown'),
  dict(canValid=False), dict(canTimeout=True),
  dict(gasPressed=True), dict(stockAeb=True), dict(cruiseState=NS(enabled=True)),
])
def test_park_must_be_proved_even_with_valid_gear(kwargs):
  assert park.parked(state(), control())
  assert not park.parked(state(**kwargs), control())


@pytest.mark.parametrize('field', ['enabled','latActive','longActive'])
def test_active_control_prevents_entire_transition(field):
  assert not park.parked(state(), control(**{field: True}))


def test_only_opted_in_real_pv5_and_fresh_data(monkeypatch):
  for k in ('PV5_PARKED_DASHCAM_TRIAL','REPLAY','SIMULATION','OPENPILOT_PREFIX','ZMQ'):
    monkeypatch.delenv(k, raising=False)
  monkeypatch.setattr(park.os.path,'isfile',lambda path: path=='/AGNOS')
  cp = NS(carFingerprint='KIA_PV5', notCar=False, passive=False)
  assert park.supported_for(cp)
  saved = {}
  params = NS(get=saved.get)
  assert not park.setting_enabled(params)
  monkeypatch.setenv('PV5_PARKED_DASHCAM_TRIAL','1')
  assert park.setting_enabled(params)
  saved[park.PARAM] = False
  assert not park.setting_enabled(params)
  saved[park.PARAM] = True
  assert park.setting_enabled(params)
  assert not park.supported_for(cp, replay=True)
  assert not park.supported_for(NS(carFingerprint='OTHER',notCar=False,passive=False))
  assert not park.supported_for(NS(carFingerprint='KIA_PV5',notCar=False,passive=True))
  monkeypatch.setenv('SIMULATION','')
  assert not park.supported_for(cp)
  assert park.fresh(True,TICK,TICK+park.FRESH_NS-1)
  assert not park.fresh(True,TICK,TICK+park.FRESH_NS)
  assert not park.fresh(True,TICK+1,TICK)
  assert not park.fresh(False,TICK,TICK)


def test_model_pause_needs_fresh_vehicle_state_and_revokes_on_drive_or_stale_request():
  from collections import UserDict

  sm = UserDict(carState=state(), carControl=control(),
                selfdriveState=NS(parkedDashcamRequested=True, enabled=False, active=False, state='disabled'))
  sm.valid = dict.fromkeys(sm, True)
  sm.logMonoTime = dict.fromkeys(sm, TICK)
  assert park.recording_requested(sm, TICK)
  assert not park.recording_requested(sm, TICK+park.FRESH_NS)
  sm['carState'].gearShifter = 'drive'
  assert not park.recording_requested(sm, TICK)
  sm['carState'].gearShifter = 'park'
  sm['selfdriveState'].parkedDashcamRequested = False
  assert not park.recording_requested(sm, TICK)


@pytest.mark.parametrize("jetlink_wrapper", [False, True])
def test_model_loop_pauses_without_a_ready_backend_and_resets_before_resuming(jetlink_wrapper):
  import ast
  from collections import UserDict
  from pathlib import Path
  from openpilot.cereal import log

  source = Path(__file__).resolve().parents[2] / 'modeld' / 'modeld.py'
  tree = ast.parse(source.read_text(encoding='utf-8'))
  main = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == 'main')
  attach = next(i for i, node in enumerate(main.body)
                if isinstance(node, ast.Assign) and ast.unparse(node.targets[0]) == 'reset_parked_history')
  def assignment_to(node, names):
    return isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name) and node.targets[0].id in names

  publisher_init = next(i for i, node in enumerate(main.body) if assignment_to(node, {'parked_pm'}))
  setup = main.body[attach:publisher_init+1] + [node for node in main.body if assignment_to(node, {'parked_paused', 'parked_status_at', 'parked_resume_capture_ns'})]
  pause = next(n for n in ast.walk(main) if isinstance(n, ast.If) and ast.unparse(n.test) == 'parked_pm is not None')
  loop = ast.parse('for frame in frames:\n  update(frame)\n  inferred.append(frame)\n').body[0]
  loop.body.insert(1, pause)
  tag = next(n for n in ast.walk(main) if isinstance(n, ast.If) and ast.unparse(n.test) == 'parked_resume_capture_ns')
  loop.body.append(tag)
  loop.body.append(ast.parse('poses.append(posenet_send.to_bytes())').body[0])
  program = compile(ast.fix_missing_locations(ast.Module(body=[*setup, loop], type_ignores=[])), str(source), 'exec')

  sm = UserDict(carState=state(), carControl=control(),
                selfdriveState=NS(parkedDashcamRequested=True, enabled=False, active=False, state='disabled'))
  sm.valid = dict.fromkeys(sm, True)
  sm.logMonoTime = dict.fromkeys(sm, TICK)
  camera = NS(frame_id=0, timestamp_sof=0)
  resets, sent, inferred, poses = [], [], [], []
  pose_msg = log.Event.new_message(valid=True)
  pose_msg.init('cameraOdometry')
  clock = [TICK]

  def update(frame):
    camera.frame_id = frame
    clock[0] = frame * TICK
    camera.timestamp_sof = clock[0] - 10_000_000
    sm.logMonoTime = dict.fromkeys(sm, clock[0])
    if frame == 3:
      sm['carState'].gearShifter = 'drive'

  reset_name = 'reset_parked_history' if jetlink_wrapper else 'reset'
  model = NS(**{reset_name: lambda: resets.append(camera.frame_id)})
  park_api = NS(supported_for=lambda *args: True, recording_requested=park.recording_requested)
  messaging = NS(new_message=lambda *args, **kw: NS(parkedDashcamState=NS(inferencePaused=False)))
  publisher = NS(send=lambda _, msg: sent.append(msg.parkedDashcamState.inferencePaused))
  exec(program, dict(USBGPU=False, SIMULATION=False, demo=False, CP=object(), pv5_parked_dashcam=park_api,
                     model=model, PubMaster=lambda _: publisher, frames=(1, 2, 3, 4), update=update, inferred=inferred,
                     posenet_send=pose_msg, poses=poses,
                     sm=sm, time=NS(monotonic_ns=lambda: clock[0]), messaging=messaging, meta_main=camera,
                     log=NS(ModelDataV2=NS(Action=object)), PublishState=object, frame_dropped_filter=NS(x=1.)))
  assert sent == [True, True, False]
  assert inferred == [3, 4] and resets == [3]
  for raw in poses:
    with log.Event.from_bytes(raw) as msg:
      assert msg.cameraOdometry.parkedDashcamResumeMonoTime == 3*TICK - 10_000_000


def test_parked_state_round_trip_uses_dedicated_service():
  from openpilot.cereal import log
  from openpilot.cereal.services import SERVICE_LIST

  request = log.Event.new_message(valid=True)
  request.init('selfdriveState')
  assert not request.selfdriveState.parkedDashcamRequested
  assert not request.selfdriveState.parkedDashcamBlocking
  request.selfdriveState.parkedDashcamRequested = True
  request.selfdriveState.parkedDashcamBlocking = True
  with log.Event.from_bytes(request.to_bytes()) as parsed:
    assert parsed.selfdriveState.parkedDashcamRequested
    assert parsed.selfdriveState.parkedDashcamBlocking
  report = log.Event.new_message(valid=True)
  report.init('parkedDashcamState')
  report.parkedDashcamState.inferencePaused = True
  with log.Event.from_bytes(report.to_bytes()) as parsed:
    assert parsed.valid and parsed.parkedDashcamState.inferencePaused
  assert SERVICE_LIST['parkedDashcamState'].frequency == 10


@pytest.mark.parametrize("turn_off_in_park", [False, True])
@pytest.mark.parametrize("cold_start", [False, True])
@pytest.mark.parametrize("telemetry_only", [False, True])
@pytest.mark.parametrize("rolling", [False, True])
def test_selfdrived_enters_park_before_models_are_ready_and_requires_fresh_plan_on_exit(turn_off_in_park, cold_start, telemetry_only, rolling):
  import ast
  from collections import UserDict
  from pathlib import Path

  source = Path(__file__).resolve().parents[1] / 'selfdrived.py'
  tree = ast.parse(source.read_text())
  method = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == 'update_parked_dashcam')
  clock = [TICK]
  event = NS(dashcamMode='dashcam', selfdriveInitializing='initializing', pv5SteeringZeroChecking='steering_zero')
  ns = dict(time=NS(monotonic_ns=lambda: clock[0]), pv5_parked_dashcam=park, EventName=event, State=NS(disabled='disabled'))
  exec(compile(ast.Module(body=[method], type_ignores=[]), str(source), 'exec'), ns)
  process = UserDict(carControl=control(), controlsState=NS(pv5SteeringZeroWaiting=False),
                     deviceState=NS(started=True), parkedDashcamState=NS(inferencePaused=False),
                     modelV2=NS(timestampEof=0), longitudinalPlan=NS(modelMonoTime=0),
                     livePose=NS(inputsOK=True, sensorsOK=True, posenetOK=True, timestamp=0),
                     driverMonitoringState=NS(dm2Disabled=False, cameraUnavailable=False, cameraFrameMonoTime=0))
  process.all_checks = lambda services: True
  process.valid = dict.fromkeys(process, True)
  process.logMonoTime = dict.fromkeys(process, 0)
  events = NS(names=['existing_alert'])
  events.add = events.names.append
  st = NS(sm=process, events=events, initialized=not cold_start, model_startup_complete=not cold_start, enabled=False, active=False,
          state_machine=NS(state='disabled'), parked_dashcam=park.ParkedDashcamRequest(),
          parked_dashcam_enabled=False, car_state_valid=True, car_state_mono_time=0,
          parked_telemetry_only_enabled=telemetry_only,
          params=NS(get_bool=lambda key: telemetry_only and key == park.TELEMETRY_ONLY_PARAM))
  cs = state(standstill=not rolling, vEgo=.04 if rolling else 0., vEgoRaw=.03 if rolling else 0.)

  def tick(now):
    events.names[:] = ['existing_alert']
    clock[0] = st.car_state_mono_time = now
    process.logMonoTime['carControl'] = now
    ns['update_parked_dashcam'](st, cs)
    assert 'existing_alert' in events.names

  tick(TICK)
  assert not st.parked_dashcam.requested
  assert events.names == ['existing_alert']

  st.parked_dashcam_enabled = True
  if telemetry_only and rolling:
    for now in range(2*TICK, 2*TICK + park.PARK_STANDBY_DELAY_NS + TICK, TICK):
      tick(now)
      assert not st.parked_dashcam.requested
      assert 'initializing' in events.names
    return
  entry = 2*TICK + (park.PARK_STANDBY_DELAY_NS if telemetry_only else park.PARK_ENTRY_DELAY_NS)
  for now in range(2*TICK, entry, TICK):
    tick(now)
    assert not st.parked_dashcam.requested
    assert 'dashcam' not in events.names
  tick(entry)
  assert st.parked_dashcam.requested
  assert events.names == ['existing_alert','initializing']
  ack = entry + TICK
  process['parkedDashcamState'].inferencePaused = True
  process.logMonoTime['parkedDashcamState'] = ack
  tick(ack)
  assert events.names == ['existing_alert','dashcam','initializing']

  if turn_off_in_park:
    st.parked_dashcam_enabled = False
  else:
    cs.gearShifter = 'drive'
  resume = ack + TICK
  tick(resume)
  assert not st.parked_dashcam.requested
  assert events.names == ['existing_alert','initializing']
  fresh_model = resume + TICK
  for key in ('modelV2','longitudinalPlan','livePose'):
    process.logMonoTime[key] = fresh_model
  process['modelV2'].timestampEof = fresh_model-1
  process['longitudinalPlan'].modelMonoTime = ack
  tick(fresh_model)
  assert events.names == ['existing_alert','initializing']
  process['longitudinalPlan'].modelMonoTime = fresh_model
  tick(fresh_model+TICK)
  assert events.names == ['existing_alert','initializing']
  process.logMonoTime['driverMonitoringState'] = fresh_model+TICK
  process['driverMonitoringState'].cameraFrameMonoTime = fresh_model
  tick(fresh_model+2*TICK)
  assert events.names == ['existing_alert','initializing']
  process['livePose'].timestamp = fresh_model
  tick(fresh_model+2*TICK+1)
  assert events.names == ['existing_alert']
  assert st.parked_dashcam.last_resume == resume
  steering_wait = fresh_model+3*TICK
  process['controlsState'].pv5SteeringZeroWaiting = True
  process.logMonoTime['controlsState'] = steering_wait
  tick(steering_wait)
  assert events.names == ['existing_alert', 'steering_zero']
  tick(steering_wait+3*TICK)
  assert events.names == ['existing_alert']  # stale waiting status expires
  if turn_off_in_park:
    start = steering_wait+4*TICK
    for now in range(start, start + park.PARK_ENTRY_DELAY_NS + TICK, TICK):
      tick(now)
    assert not st.parked_dashcam.requested


def test_monitoring_never_pauses_in_drive_or_on_stale_road_confirmation():
  from collections import UserDict

  sm = UserDict(carState=state(), carControl=control(),
                selfdriveState=NS(parkedDashcamRequested=True, enabled=False, active=False, state='disabled'),
                parkedDashcamState=NS(inferencePaused=True))
  sm.valid = dict.fromkeys(sm, True)
  sm.logMonoTime = dict.fromkeys(sm, 2*TICK)
  assert park.monitoring_pause_allowed(sm, 2*TICK)
  sm.logMonoTime['parkedDashcamState'] = 2*TICK-park.FRESH_NS
  assert not park.monitoring_pause_allowed(sm, 2*TICK)
  sm.logMonoTime['parkedDashcamState'] = 2*TICK
  sm['carState'].gearShifter = 'drive'
  assert not park.monitoring_pause_allowed(sm, 2*TICK)


def test_camera_loss_is_expected_only_with_live_park_and_manager_approval():
  import ast
  from collections import UserDict
  from pathlib import Path

  path = Path(__file__).resolve().parents[1] / 'selfdrived.py'
  tree = ast.parse(path.read_text())
  method = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == '_parked_camera_stop_expected')
  now = 30*TICK
  ns = dict(time=NS(monotonic_ns=lambda: now), pv5_parked_dashcam=park, State=NS(disabled='disabled'))
  exec(compile(ast.Module(body=[method], type_ignores=[]), str(path), 'exec'), ns)
  camera_stop_expected = ns[method.name]

  sm = UserDict(carControl=control(), managerState=NS(pv5ParkTelemetryOnly=True, processes=[]),
                deviceState=NS(started=False, pv5ParkOffroad=False, pv5ParkWakePending=False))
  sm.valid = dict.fromkeys(sm, True)
  sm.logMonoTime = dict.fromkeys(sm, now)
  ss = NS(sm=sm, enabled=False, active=False, state_machine=NS(state='disabled'),
          parked_dashcam=NS(requested=True), parked_dashcam_enabled=True, parked_telemetry_only_enabled=True,
          car_state_valid=True, car_state_mono_time=now)
  assert camera_stop_expected(ss, state())
  assert not camera_stop_expected(ss, state(gearShifter='drive'))
  assert not camera_stop_expected(ss, state(vEgoRaw=0.01))
  sm['carControl'].latActive = True
  assert not camera_stop_expected(ss, state())
  sm['carControl'].latActive = False
  sm.logMonoTime['managerState'] -= park.MANAGER_LEASE_NS
  assert not camera_stop_expected(ss, state())
  sm.logMonoTime['managerState'] = now
  sm['managerState'].pv5ParkTelemetryOnly = False
  assert not camera_stop_expected(ss, state())


def test_camera_loss_expected_during_confirmed_deep_park_camera_reap_only():
  import ast
  from collections import UserDict
  from pathlib import Path

  path = Path(__file__).resolve().parents[1] / 'selfdrived.py'
  tree = ast.parse(path.read_text())
  method = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == '_parked_camera_stop_expected')
  now = 30*TICK
  ns = dict(time=NS(monotonic_ns=lambda: now), pv5_parked_dashcam=park, State=NS(disabled='disabled'))
  exec(compile(ast.Module(body=[method], type_ignores=[]), str(path), 'exec'), ns)
  expected = ns[method.name]

  proc = lambda name, running, desired, exit_code=0: NS(name=name, running=running, shouldBeRunning=desired, exitCode=exit_code)
  sm = UserDict(carControl=control(), managerState=NS(pv5ParkTelemetryOnly=False, processes=[
                  proc('selfdrived', True, False), proc('camerad', False, False)]),
                deviceState=NS(started=False, pv5ParkOffroad=True, pv5ParkWakePending=False))
  sm.valid = dict.fromkeys(sm, True)
  sm.logMonoTime = dict.fromkeys(sm, now)
  ss = NS(sm=sm, enabled=False, active=False, state_machine=NS(state='disabled'),
          parked_dashcam=NS(requested=False), parked_dashcam_enabled=True, parked_telemetry_only_enabled=True,
          car_state_valid=True, car_state_mono_time=now)
  assert expected(ss, state())  # camera has cleanly exited after manager stop request

  sm['managerState'].processes = [proc('selfdrived', True, False)]
  assert not expected(ss, state())  # missing camerad state is unknown, not a clean stop
  sm['managerState'].processes = [proc('camerad', False, False)]
  assert not expected(ss, state())  # selfdrived must positively attest the outgoing session
  sm['managerState'].processes = [proc('selfdrived', True, False), proc('camerad', False, False)]
  sm.logMonoTime['managerState'] = now - park.MANAGER_LEASE_NS
  assert not expected(ss, state())
  sm.logMonoTime['managerState'] = now

  for device_change in (dict(started=True), dict(pv5ParkOffroad=False), dict(pv5ParkWakePending=True)):
    sm['deviceState'] = NS(**(dict(started=False, pv5ParkOffroad=True, pv5ParkWakePending=False) | device_change))
    assert not expected(ss, state())
  sm['deviceState'] = NS(started=False, pv5ParkOffroad=True, pv5ParkWakePending=False)
  sm.valid['deviceState'] = False
  assert not expected(ss, state())
  sm.valid['deviceState'] = True
  sm.logMonoTime['deviceState'] = now - park.OFFROAD_PARK_LEASE_NS
  assert not expected(ss, state())
  sm.logMonoTime['deviceState'] = now
  ss.parked_telemetry_only_enabled = False
  assert not expected(ss, state())
  ss.parked_telemetry_only_enabled = True

  sm['managerState'].processes = [proc('selfdrived', True, True), proc('camerad', False, False)]
  assert not expected(ss, state())
  sm['managerState'].processes = [proc('selfdrived', True, False), proc('camerad', False, True)]
  assert not expected(ss, state())
  sm['managerState'].processes = [proc('selfdrived', True, False), proc('camerad', False, False, 1)]
  assert not expected(ss, state())
  sm['managerState'].processes = [proc('selfdrived', True, False), proc('camerad', False, False)]
  sm['managerState'].pv5ParkTelemetryOnly = True
  assert not expected(ss, state())
  sm['managerState'].pv5ParkTelemetryOnly = False

  assert not expected(ss, state(gearShifter='drive'))
  assert not expected(ss, state(vEgoRaw=.01))
  sm['carControl'].longActive = True
  assert not expected(ss, state())


def test_park_ignores_sustained_motion_signals_on_entry_and_hold():
  request = park.ParkedDashcamRequest()
  car = state(standstill=False, vEgoRaw=.04, vEgo=.12, wheelSpeeds=NS(fl=.03, fr=.05, rl=.04, rr=.04))
  entry = TICK + park.PARK_ENTRY_DELAY_NS
  for now in range(TICK, entry + 2*TICK, TICK):
    assert request.update(park.parked(car, control()), now) == (now >= entry)
  car.gearShifter = 'drive'
  assert not request.update(park.parked(car, control()), entry + 2*TICK)


def test_steering_wait_notice_reaches_korean_c3x_alert_and_yields_to_critical(monkeypatch):
  import ast
  from collections import UserDict
  from pathlib import Path

  from openpilot.cereal import log, messaging
  from openpilot.selfdrive.selfdrived import events
  from openpilot.selfdrive.selfdrived.alertmanager import AlertManager
  from openpilot.system.ui.lib.multilang import Multilang

  translator = Multilang()
  translator._language = 'ko'
  translator.setup()
  monkeypatch.setattr(events, 'tr', translator.tr)
  source = Path(__file__).resolve().parents[2]
  kinds = log.OnroadEvent.EventName
  current = events.Events()
  current.add(kinds.pv5SteeringZeroChecking)
  assert set(events.EVENTS[kinds.pv5SteeringZeroChecking]) == {events.ET.PERMANENT}
  manager = AlertManager()
  manager.add_many(1, current.create_alerts([events.ET.PERMANENT]))
  manager.process_alerts(1, set())
  holder = {}
  sm = UserDict()
  sm.frame = 1
  state = NS(sm=sm, AM=manager, events=current, events_prev=[], enabled=False, active=False,
             state_machine=NS(state='disabled'), parked_dashcam=park.ParkedDashcamRequest(start_after=1),
             parked_registration_deadline=0,
             experimental_mode=False, personality=1, distance_traveled=0., atc_turn_start=0, atc_turn_direction=0,
             oem_ldw_episode=0, oem_ldw_bsd_until=0, oem_ldw_side=0, model_ldw_overlap=False, lane_change_chime=None,
             pm=NS(send=lambda k, msg: holder.update({k:msg.to_bytes()})))

  def method(path, name, namespace):
    tree = ast.parse((source / path).read_text(encoding='utf8'))
    node = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == name)
    exec(compile(ast.Module([node], type_ignores=[]), path, 'exec'), namespace)
    return namespace[name]

  from openpilot.common import pv5_lane_departure_alert as ldw
  from openpilot.common.hud_lane_change_complete import is_lane_change_complete_alert
  from openpilot.selfdrive.selfdrived.pv5_lane_change_alert import LANE_CHANGE_EVENTS
  ldw_names = dict(OEM_LDW_BSD_CRITICAL_ALERT=ldw.OEM_LDW_BSD_CRITICAL_ALERT,
                   MODEL_LDW_ALERT=ldw.MODEL_LDW_ALERT, OEM_LDW_ALERT=ldw.OEM_LDW_ALERT)
  apply_ldw = method('selfdrived/selfdrived.py', 'apply_oem_ldw_alert', ldw_names.copy())
  state.apply_oem_ldw_alert = lambda ss: apply_ldw(state, ss)
  publish = method('selfdrived/selfdrived.py', 'publish_selfdriveState',
                   dict(messaging=messaging, ET=events.ET, DT_CTRL=0.01, LANE_CHANGE_EVENTS=LANE_CHANGE_EVENTS))
  get_alert = method('ui/onroad/alert_renderer.py', 'get_alert',
                   dict(messaging=messaging, Alert=NS, ui_state=NS(started_frame=1),
                        is_lane_change_complete_alert=is_lane_change_complete_alert, **ldw_names))
  sm.updated = {'selfdriveState': True}
  sm.recv_frame = {'selfdriveState': 1}
  publish(state, None)
  with log.Event.from_bytes(holder['selfdriveState']) as msg:
    sm['selfdriveState'] = msg.selfdriveState
    result = get_alert(None, sm)
    assert result.text1 == '조향 영점 확인 중'
    assert result.size == events.AlertSize.small and result.status == events.AlertStatus.normal
    assert msg.selfdriveState.alertSound == events.AudibleAlert.none
    assert msg.selfdriveState.engageable and msg.selfdriveState.pv5ParkedResumeMonoTime == 1
  current.add(kinds.impactDashcamReboot)
  manager.add_many(2, current.create_alerts([events.ET.IMMEDIATE_DISABLE, events.ET.PERMANENT]))
  manager.process_alerts(2, set())
  assert manager.current_alert.alert_status == events.AlertStatus.critical


def test_comma_summary_and_brightness_track_acknowledged_park_and_restore_in_drive(monkeypatch):
  import ast
  from collections import UserDict
  from pathlib import Path

  from openpilot.common.filter_simple import FirstOrderFilter
  from openpilot.selfdrive.ui.onroad.pv5_driving_view import DrivingView, Pv5DrivingLayout

  source = Path(__file__).parents[2] / 'ui' / 'ui_state.py'
  tree = ast.parse(source.read_text(encoding='utf-8'))
  ui_class = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == 'UIState')
  update = next(n for n in ui_class.body if isinstance(n, ast.FunctionDef) and n.name == 'update')
  method = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == '_update_brightness')
  sm = UserDict(carState=state(), carControl=control(), parkedDashcamState=NS(inferencePaused=False),
                selfdriveState=NS(parkedDashcamRequested=False, enabled=False, active=False, state='disabled',
                                  alertStatus='normal', distanceTraveled=12.))
  sm.valid = sm.alive = sm.seen = dict.fromkeys(sm, True)
  sm.logMonoTime = dict.fromkeys(sm, TICK)
  sm.recv_time = dict.fromkeys(sm, .1)
  sm.recv_frame = dict.fromkeys(sm, 1)
  ui = NS(parked_dashcam_brightness=31, started=True, started_frame=1, started_time=.1, light_sensor=-1, sm=sm,
          CP=NS(brand='hyundai', carFingerprint='KIA_PV5', notCar=False, passive=False), parked_dashcam_active=False,
          pv5_comma_brightness=True, show_brightness_ratio=0.,
          params=NS(get=lambda key: DrivingView.MAP))
  sm.update = lambda timeout: None
  ui.prime_state = NS(start=lambda: None)
  ui._update_state = lambda: None
  ui._update_status = lambda: None
  ui._update_pv5_jetlink_status = lambda now: None
  monkeypatch.setattr(charge_display, 'charge_hardware_supported', lambda: True)
  ui._param_update_time = 0.
  ui.update_params = lambda: None
  sent = []
  recording_inhibits = []
  hardware = NS(set_screen_brightness=sent.append)
  thread = lambda *, target, args: NS(start=lambda: target(*args), is_alive=lambda: False)
  log = NS(SelfdriveState=NS(AlertStatus=NS(critical='critical')))
  clock = [TICK]
  env = dict(ui_state=ui, time=NS(monotonic_ns=lambda: clock[0], monotonic=lambda: clock[0] * 1e-9),
             pv5_parked_dashcam=park, log=log, device=NS(update=lambda: None),
             gui_app=NS(set_recording_inhibited=recording_inhibits.append),
             can_charge_active=charge_display.can_charge_active, charge_display_parked=charge_display.charge_display_parked,
             charge_source_now_ns=lambda: clock[0],
             HARDWARE=hardware, threading=NS(Thread=thread))
  exec(compile(ast.Module(body=[update, method], type_ignores=[]), str(source), 'exec'), env)
  device = NS(_offroad_brightness=50, _awake=True, _last_brightness=50, _brightness_thread=None,
              _brightness_filter=FirstOrderFilter(50, 2., .05), _parked_brightness_active=False)
  gate = park.ParkedDashcamRequest()
  layout = Pv5DrivingLayout(ui.params)

  def tick(now, ack_stamp, *, critical_visible=False):
    clock[0] = now
    for key in ('carState', 'carControl', 'selfdriveState'):
      sm.logMonoTime[key] = now
      sm.recv_time[key] = now * 1e-9
    sm.logMonoTime['parkedDashcamState'] = ack_stamp
    sm['selfdriveState'].parkedDashcamRequested = gate.update(park.parked(sm['carState'], sm['carControl']), now)
    sm['selfdriveState'].parkedDashcamBlocking = gate.blocking
    env['update'](ui, update_device=False)
    env['_update_brightness'](device, pv5_critical_alert_visible=critical_visible)
    return layout.update(ui, now * 1e-9)

  entry = TICK + park.PARK_ENTRY_DELAY_NS
  for now in range(TICK, entry + TICK, TICK):
    assert tick(now, now) == DrivingView.SUMMARY
    assert sent == []
  sm['parkedDashcamState'].inferencePaused = True
  ack = entry + TICK
  assert tick(ack, ack) == DrivingView.PARKED
  assert sent == [31]
  sm['selfdriveState'].alertStatus = 'critical'
  assert tick(ack + TICK, ack + TICK, critical_visible=True) == DrivingView.PARKED
  assert sent == [31, 100]
  sm['selfdriveState'].alertStatus = 'normal'
  ui.parked_dashcam_brightness = 1
  assert tick(ack + 2*TICK, ack + 2*TICK) == DrivingView.PARKED
  assert sent[-1] == 1
  now = ack + 3*TICK
  assert tick(now, now - park.FRESH_NS) == DrivingView.SUMMARY
  assert sent[-1] == 50
  assert tick(now + TICK, now + TICK) == DrivingView.PARKED
  ui.CP.carFingerprint = 'OTHER'
  ui.pv5_comma_brightness = False
  assert tick(now + 2*TICK, now + 2*TICK) == DrivingView.SUMMARY
  assert sent[-1] == 50
  assert not ui.parked_dashcam_active
  ui.CP.carFingerprint = 'KIA_PV5'
  ui.pv5_comma_brightness = True
  assert tick(now + 3*TICK, now + 3*TICK) == DrivingView.PARKED
  sm['carState'] = state(gearShifter='drive', standstill=False, vEgoRaw=1., vEgo=1.)
  assert tick(now + 4*TICK, now + 4*TICK) == DrivingView.MAP
  assert sent[-1] == 50

  # Charging selects the display even without an inference request or acknowledgment.
  sm['carState'] = state(pv5ChargeInputMonoTime=now + 5*TICK)
  sm['parkedDashcamState'].inferencePaused = False
  assert tick(now + 5*TICK, now + 5*TICK) == DrivingView.PARKED
  assert not sm['selfdriveState'].parkedDashcamRequested
  assert ui.charge_dashcam_active and not ui.parked_dashcam_active
  assert sent[-1] == 1
  assert tick(now + 10*TICK, now + 10*TICK) == DrivingView.SUMMARY
  assert sent[-1] == 50

  # Charge takes over a configured info bar until CAN charge input expires.
  detected = now + 14*TICK
  layout._selection.store_pending(DrivingView.INFO_BAR, detected / 1e9)
  sm['carState'].pv5ChargeInputMonoTime = detected
  assert tick(detected, detected) == DrivingView.PARKED
  assert layout.selector_pinned and not layout.info_bar_only
  assert tick(detected + TICK, detected + TICK, critical_visible=True) == DrivingView.PARKED
  assert sent[-1] == 100
  expired = detected + charge_display.CAN_POWER_TTL_NS
  assert tick(expired, expired) == DrivingView.INFO_BAR
  assert layout.info_bar_only and not layout.selector_pinned
  assert sent[-1] == 50

  # The recording lease also applies on other panel families while the
  # C3-specific parked brightness policy remains disabled.
  ui.pv5_comma_brightness = False
  sm['selfdriveState'].parkedDashcamRequested = True
  sm['selfdriveState'].parkedDashcamBlocking = True
  sm['managerState'] = NS(pv5ParkTelemetryOnly=True)
  sm.valid['managerState'] = True
  sm.logMonoTime['managerState'] = clock[0]
  env['update'](ui, update_device=False)
  assert ui.park_telemetry_only and recording_inhibits[-1]
  ui.CP.carFingerprint = 'OTHER'
  env['update'](ui, update_device=False)
  assert not ui.park_telemetry_only and not recording_inhibits[-1]


def test_parked_view_releases_active_trip_summary_resources():
  import ast
  from pathlib import Path

  from openpilot.selfdrive.ui.onroad.pv5_driving_view import DrivingView

  source = Path(__file__).parents[2] / 'ui' / 'onroad' / 'augmented_road_view.py'
  tree = ast.parse(source.read_text(encoding='utf8'))
  methods = [n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name in ('_sync_view_resources', '_release_dual_camera')]
  env = dict(DrivingView=DrivingView, ROAD_CAM='road')
  exec(compile(ast.Module(body=methods, type_ignores=[]), str(source), 'exec'), env)

  released = []
  view = NS(_pv5_road=NS(close=lambda: released.append('road')), _pv5_nav=None, _map_retry_after=1.,
            model_renderer=NS(_overlay=NS(release_during_frame=lambda: released.append('model'))),
            _overlay_state=NS(key=1), _active_pv5_session=True, _camera_visible=True,
            release_camera=lambda: released.append('camera'), _dual_camera_active=True, _dual_camera_retry_after={1: 3.},
            _pv5_wide_camera=NS(release_camera=lambda: released.append('wide')))
  view._release_dual_camera = lambda: env['_release_dual_camera'](view)
  env['_sync_view_resources'](view, DrivingView.PARKED, False, False, 2.)
  assert view._pv5_road is None
  assert view.model_renderer is None
  assert not view._camera_visible
  assert view._pv5_wide_camera is None and not view._dual_camera_retry_after and not view._dual_camera_active
  assert released == ['road', 'model', 'wide', 'camera']


def test_park_read_only_reports_speed_separately_from_dashcam_admission():
  from tools.pv5_remote.diagnose import park_diagnostic_status

  cp = NS(carFingerprint='KIA_PV5', notCar=False)
  observed = state(vEgoRaw=.03, vEgo=.04)
  assert park_diagnostic_status(cp, observed, True, TICK, TICK) == {
    'mode': 'park_read_only', 'standstill': True, 'raw_speed_zero': False, 'filtered_speed_zero': False}
  assert park.parked(observed, control())
  assert park_diagnostic_status(cp, state(gearShifter='drive'), True, TICK, TICK)['reason'] == 'park_required'
  assert park_diagnostic_status(cp, observed, True, TICK, TICK+park.FRESH_NS)['reason'] == 'invalid_vehicle_state'
