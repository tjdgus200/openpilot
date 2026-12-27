from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
import sys

import pytest


CLUSTER_DIR = Path(__file__).resolve().parents[1] / "cluster"
sys.path.insert(0, str(CLUSTER_DIR))

from cluster_live import (
  LIVE_SERVICES_BASE,
  OpenpilotLiveSource,
  deceleration_source_presentation,
  deceleration_source_display_label,
  live_route_parser,
  standby_state,
)
import cluster_live
from cluster_models import ClusterAlert
from cluster_models import RadarPoint


@pytest.mark.parametrize('gear,shown,condition,expected', [
  ('park', 'P', '', 'P'), ('reverse', 'R', '', 'R'), ('drive', 'D', '', None),
  ('neutral', 'N', '', None), ('reverse', 'P', '', None), ('park', 'P', 'moving', None),
  ('park', 'P', 'no_standstill', None), ('park', 'P', 'invalid_speed', None),
  ('reverse', 'R', 'not_car', None), ('reverse', 'R', 'other', None), ('reverse', 'R', 'offroad', None),
  ('reverse', 'R', 'stale', None), ('reverse', 'R', 'invalid_params', None),
  ('reverse', 'R', 'can_fault', None), ('reverse', 'R', 'timeout', None),
  ('drive', '1', '', None), ('drive', 'D', 'stale_device', None), ('park', 'D', '', None),
])
def test_pv5_hud_gear_requires_current_live_vehicle(gear, shown, condition, expected, monkeypatch):
  source = object.__new__(OpenpilotLiveSource)
  source._max_lateral_accel, source._energy_gauge_label = 3., 'battery'
  source._carrot_navi_media = None
  source._current_carrot_navi = lambda _: None
  source._live_cluster_alert = lambda *_: None
  source.sm = SimpleNamespace(steering_warning=0)
  messages = {
    'deviceState': SimpleNamespace(started=condition != 'offroad', startedMonoTime=100),
    'carParams': SimpleNamespace(carFingerprint='other' if condition == 'other' else 'KIA_PV5',
                                 notCar=condition == 'not_car'),
    'carState': SimpleNamespace(gearShifter=gear, standstill=condition != 'no_standstill',
                                canValid=condition != 'can_fault', canTimeout=condition == 'timeout',
                                vEgo={'moving': .1, 'invalid_speed': float('nan')}.get(condition, 0.)),
  }
  source._service_data = messages.get
  source._service_alive = lambda service: service in messages
  source._service_valid = lambda service: service in messages and condition != 'invalid_params'
  source._service_is_fresh = lambda service, *_: (
    service == 'carState' and condition != 'stale' or service == 'deviceState' and condition != 'stale_device')
  monkeypatch.setattr(cluster_live, 'driving_notice_events', lambda *_: ())
  monkeypatch.setattr(cluster_live, 'lead_brake_sample', lambda *_: None)
  state = replace(standby_state(), gear_text=shown, pv5_hud_gear='R')
  result = source._with_live_hud_state(state)
  assert result.pv5_hud_gear == expected
  pv5_onroad = condition not in ('not_car', 'other', 'offroad', 'invalid_params')
  assert result.trip_start_ns == (100 if pv5_onroad and condition != 'stale_device' else None)
  assert result.trip_driving == (pv5_onroad and gear in ('drive', 'reverse', 'neutral')
                                 and condition not in ('stale', 'can_fault', 'timeout'))


@pytest.mark.parametrize('onroad,fresh', ((True, True), (True, False), (False, True)))
def test_live_lane_probabilities_require_fresh_onroad_model(onroad, fresh, monkeypatch):
    source = object.__new__(OpenpilotLiveSource)
    source._max_lateral_accel = 3.0
    source._energy_gauge_label = 'battery'
    source._carrot_navi_media = None
    source._current_carrot_navi = lambda _now: None
    source.sm = SimpleNamespace(steering_warning=0)
    messages = {'deviceState': SimpleNamespace(started=onroad),
                'modelV2': SimpleNamespace(confidence='red', laneLineProbs=[1., .95, .82, 1.])}
    source._service_data = messages.get
    source._service_alive = lambda service: service == 'deviceState'
    source._service_is_fresh = lambda service, *_: service == 'modelV2' and fresh
    source._live_cluster_alert = lambda *_: None
    decorated = source._with_live_hud_state(replace(standby_state(), left_lane_probability=1., right_lane_probability=1.))
    assert decorated.left_lane_probability == (.95 if onroad and fresh else None)
    assert decorated.right_lane_probability == (.82 if onroad and fresh else None)


def test_live_source_applies_traffic_projection_and_clears_front_layer_when_unknown(monkeypatch):
  source = object.__new__(OpenpilotLiveSource)
  source._max_lateral_accel = 3.0
  source._energy_gauge_label = "battery"
  source._carrot_navi_media = None
  source._current_carrot_navi = lambda _now: None
  source._live_cluster_alert = lambda *_args: None
  source._vehicle_navi_turn = lambda _now: None
  messages = {
    "deviceState": SimpleNamespace(started=True),
    "carParams": SimpleNamespace(carFingerprint="KIA_PV5", notCar=False),
    "carState": SimpleNamespace(canValid=True, canTimeout=False, gearShifter="drive", vEgo=0.0),
    "modelV2": SimpleNamespace(laneLineProbs=[1.0, .9, .9, 1.0]),
    "liveTracks": SimpleNamespace(),
  }
  source._service_data = messages.get
  source._service_alive = lambda service: service == "deviceState"
  source._service_valid = lambda service: service in messages
  source._service_is_fresh = lambda service, *_args: service in messages
  source._service_source_stamp = lambda service: {"modelV2": 100, "liveTracks": 110}.get(service, 0)
  source._service_receive_time = lambda _service: None
  source._service_updated = lambda _service: False
  source.sm = SimpleNamespace(steering_warning=0, source_monotonic_offset_ns=0)
  front = RadarPoint("T34", 24.0, 1.0, "liveTracks", front_track_id=34, radar_track_id=34)
  corner = RadarPoint("CR235_01", 20.0, -2.0, "cornerRadar", radar_track_id=235)
  input_state = replace(standby_state(), radar_points=(front, corner))
  calls = []
  monkeypatch.setattr(cluster_live, "driving_notice_events", lambda *_args: ())
  monkeypatch.setattr(cluster_live, "lead_brake_sample", lambda *_args: None)
  monkeypatch.setattr(cluster_live, "lane_line_probabilities", lambda *_args: (None, None))
  monkeypatch.setattr(cluster_live, "pv5_nav_advisory", lambda *_args, **_kwargs: None)
  monkeypatch.setattr(cluster_live.HudLaneTrafficCache, "project", lambda self, *args, **kwargs: (
    calls.append((args, kwargs)) or SimpleNamespace(status="unknown", tracks=())))

  result = source._with_live_hud_state(input_state)

  assert result.is_real_pv5
  assert result.radar_points == (corner,)
  assert calls and calls[0][1]["model_event_ns"] == 100
  assert calls[0][1]["tracks_event_ns"] == 110
  assert calls[0][1]["suppress_outside_road"] is True


@pytest.mark.parametrize(
  ("source", "expected"),
  (
    ("cam", "cam"),
    ("hda", "cam"),
    ("hda_section", "section"),
    ("hda_bump", "bump"),
    ("school", "school"),
    ("route", "route"),
    ("vturn", "vturn"),
    ("model", "model"),
    ("atc", "turn"),
    ("section", "section"),
    ("longsource:c", "longsour"),
    ("custom-source", "custom-s"),
    (None, "apply"),
  ),
)
def test_deceleration_source_display_label(source, expected) -> None:
  assert deceleration_source_display_label(source) == expected


@pytest.mark.parametrize(
  ("desired_source", "expected_label", "expected_mode"),
  (
    ("cam", "cam", 4),
    ("hda", "cam", 3),
    ("hda_section", "section", 3),
    ("hda_bump", "bump", 3),
    ("school", "school", 3),
    ("route", "route", 4),
    ("model", "model", 2),
  ),
)
def test_live_deceleration_override_presents_navigation_origin(desired_source, expected_label, expected_mode) -> None:
  source = object.__new__(OpenpilotLiveSource)
  source._max_lateral_accel = 3.0
  source._energy_gauge_label = "fuel"
  source._carrot_navi_media = None
  source._current_carrot_navi = lambda _now: None
  carrot_man = SimpleNamespace(activeCarrot=3, desiredSpeed=55.0, desiredSource=desired_source)
  source._service_data = lambda service: carrot_man if service == "carrotMan" else None
  source._service_alive = lambda _service: False
  state = replace(standby_state(), cruise_kph=100, cruise_display_state="engaged")

  decorated = source._with_live_hud_state(state)

  assert decorated.cruise_override_kph == 55.0
  assert decorated.cruise_override_label == expected_label
  assert decorated.cruise_override_color_mode == expected_mode


@pytest.mark.parametrize(("reason", "turn", "label", "mode"), (
  ("atc", 1, "turn", 4), ("atc", 2, "turn", 4), ("atc", 3, "fork", 4), ("hda_atc", 4, "fork", 3),
  ("hda_atc", 7, "uturn", 3), ("atc", 8, "atc", 4), ("atc2", 7, "atc2", 4),
  ("vturn", 1, "vturn", 2), ("model", 3, "model", 2), ("route", 4, "route", 4),
  ("hda_curve", 7, "curve", 3), ("hda_ramp", 1, "ramp", 3), ("turn:v", 3, "turn", 3),
))
def test_usb_hud_shows_only_fresh_winning_maneuver(monkeypatch, reason, turn, label, mode):
  source = object.__new__(OpenpilotLiveSource)
  source._max_lateral_accel = 3.0
  source._energy_gauge_label = "fuel"
  source._carrot_navi_media = None
  source._current_carrot_navi = lambda _now: None
  cm = SimpleNamespace(desiredSource=reason, desiredSpeed=42, xTurnInfo=turn, atcType="none")
  source._service_data = lambda service: cm if service == "carrotMan" else None
  source.sm = SimpleNamespace(recv_time={"carrotMan": 10.0})
  state = replace(standby_state(), cruise_kph=80, cruise_display_state="engaged")
  monkeypatch.setattr(cluster_live.time, "monotonic", lambda: 10.999)
  hud = source._with_live_hud_state(state)
  assert (hud.cruise_override_label, hud.cruise_override_color_mode, hud.cruise_override_kph) == (label, mode, 42)
  monkeypatch.setattr(cluster_live.time, "monotonic", lambda: 11.0)
  hud = source._with_live_hud_state(state)
  assert hud.cruise_override_label is None and hud.cruise_override_kph is None
  cm.desiredSource = "cam"
  assert source._with_live_hud_state(state).cruise_override_label == "cam"


@pytest.mark.parametrize("source_stamp, carrot_fresh, expected_road, expected_camera", [
  (14_900_000_000, True, 80, 50),
  (12_000_000_000, True, None, 50),
  (15_000_000_001, True, None, 50),
  (14_900_000_000, False, None, None),
])
def test_posted_and_camera_targets_use_fresh_source_fields(monkeypatch, source_stamp, carrot_fresh, expected_road, expected_camera):
  source = object.__new__(OpenpilotLiveSource)
  source._max_lateral_accel = 3.0
  source._energy_gauge_label = "fuel"
  source._carrot_navi_media = None
  source._current_carrot_navi = lambda _now: None
  source.sm = SimpleNamespace(source_monotonic_offset_ns=5_000_000_000)
  carrot_man = SimpleNamespace(activeCarrot=3, desiredSpeed=62.0, desiredSource="cam", decelCameraTargetKph=50,
                               postedSpeedLimitKph=80, postedSpeedLimitMonoTime=source_stamp)
  source._service_data = lambda service: carrot_man if service == "carrotMan" else None
  source._service_is_fresh = lambda service, *_: carrot_fresh and service == "carrotMan"
  source._service_alive = lambda _service: False
  monkeypatch.setattr(cluster_live.time, "monotonic", lambda: 10.0)
  state = replace(standby_state(), cruise_kph=100, cruise_display_state="engaged", speed_limit_kph=40, speed_limit_source="v")

  decorated = source._with_live_hud_state(state)

  assert decorated.posted_speed_limit_kph == expected_road
  assert decorated.camera_target_kph == expected_camera
  assert decorated.cruise_override_kph == 62.0
  assert decorated.speed_limit_kph == 40


@pytest.mark.parametrize("condition, expected", [
  ("active", 30.0),
  ("fresh_vehicle_speed_wins", 50.0),
  ("inactive", None),
  ("paused", None),
  ("off", None),
  ("carState", None),
  ("carControl", None),
  ("longitudinalPlan", None),
  ("carrotMan", 30.0),
  ("absent_raw_navigation", 30.0),
  ("mismatch", 42.0),
  ("driver_set_speed_wins", None),
  ("above_set", None),
  ("uninitialized_target", None),
  ("invalid_target", None),
  ("other_car", None),
  ("not_car", None),
])
def test_pv5_battery_target_requires_current_planner_application(monkeypatch, condition, expected):
  source = object.__new__(OpenpilotLiveSource)
  source._max_lateral_accel, source._energy_gauge_label = 3., "battery"
  source._carrot_navi_media = None
  source._current_carrot_navi = lambda _: None
  source._live_cluster_alert = lambda *_: None
  source.sm = SimpleNamespace(steering_warning=0)
  desired_speed = 50 if condition == "fresh_vehicle_speed_wins" else 30
  desired_source = "hda" if condition == "fresh_vehicle_speed_wins" else "route"
  plan_target = {
    "mismatch": 42.,
    "driver_set_speed_wins": 80.,
    "above_set": 90.,
    "uninitialized_target": 0.,
    "invalid_target": float("nan"),
  }.get(condition, desired_speed)
  messages = {
    "deviceState": SimpleNamespace(started=True),
    "carParams": SimpleNamespace(carFingerprint="other" if condition == "other_car" else "KIA_PV5",
                                 notCar=condition == "not_car"),
    "carState": SimpleNamespace(),
    "carControl": SimpleNamespace(longActive=condition != "inactive"),
    "carrotMan": SimpleNamespace(desiredSpeed=desired_speed, desiredSource=desired_source,
                                 vehicleNaviSpeed=50, decelCameraTargetKph=20),
    "longitudinalPlan": SimpleNamespace(cruiseTarget=plan_target, aTarget=0.),
  }
  if condition == "absent_raw_navigation":
    del messages["carrotMan"]
  source._service_data = messages.get
  source._service_alive = source._service_valid = messages.__contains__
  source._service_is_fresh = lambda service, *_: service in messages and service != condition
  monkeypatch.setattr(cluster_live, "driving_notice_events", lambda *_: ())
  monkeypatch.setattr(cluster_live, "lead_brake_sample", lambda *_: None)
  state = replace(standby_state(), cruise_kph=80,
                  cruise_display_state=condition if condition in ("paused", "off") else "engaged",
                  pv5_cruise_target_kph=70.)

  result = source._with_live_hud_state(state)

  assert result.pv5_cruise_target_kph == expected


def test_live_hud_reads_active_egpu_param(monkeypatch) -> None:
  source = object.__new__(OpenpilotLiveSource)
  source._max_lateral_accel = 3.0
  source._energy_gauge_label = "fuel"
  source._carrot_navi_media = None
  source._current_carrot_navi = lambda _now: None
  source.params = SimpleNamespace(get_bool=lambda key: key == "UsbGpuActive")
  source._service_data = lambda _service: None
  source._service_alive = lambda _service: False
  monkeypatch.setattr(cluster_live.time, "monotonic", lambda: 100.0)

  decorated = source._with_live_hud_state(standby_state())

  assert decorated.egpu_active


def test_vehicle_navigation_deceleration_presents_actual_reason() -> None:
  assert deceleration_source_presentation("hda") == ("cam", 3)
  assert deceleration_source_presentation("hda_section") == ("section", 3)
  assert deceleration_source_presentation("hda_bump") == ("bump", 3)
  assert deceleration_source_presentation("school") == ("school", 3)


def test_vehicle_navigation_availability_does_not_force_speed_with_cruise_off() -> None:
  source = object.__new__(OpenpilotLiveSource)
  source._max_lateral_accel = 3.0
  source._energy_gauge_label = "fuel"
  source._carrot_navi_media = None
  source._current_carrot_navi = lambda _now: None
  carrot_man = SimpleNamespace(
    activeCarrot=0,
    desiredSpeed=250.0,
    desiredSource="none",
    vehicleNaviActive=True,
    vehicleNaviSpeed=105,
    vehicleNaviAvailable=True,
  )
  source._service_data = lambda service: carrot_man if service == "carrotMan" else None
  source._service_alive = lambda _service: False
  source._service_valid = lambda _service: False

  decorated = source._with_live_hud_state(standby_state())

  assert decorated.cruise_display_state == "off"
  assert decorated.cruise_override_kph is None
  assert decorated.cruise_override_label is None
  assert decorated.cruise_override_color_mode == 0
  assert decorated.vehicle_navi_available


def test_external_navigation_deceleration_presents_actual_reason() -> None:
  assert deceleration_source_presentation("cam") == ("cam", 4)
  assert deceleration_source_presentation("bump") == ("bump", 4)
  assert deceleration_source_presentation("route") == ("route", 4)


@pytest.mark.parametrize(
  ("active_carrot", "desired_source", "legacy_remote", "carrot_navi_connected", "expected"),
  (
    (5, "hda_bump", "", False, False),
    (6, "school", "", False, False),
    (3, "cam", "", False, False),
    (0, "none", "192.168.0.2", False, True),
    (5, "hda_bump", "192.168.0.2", False, True),
    (0, "none", "", True, True),
  ),
)
def test_external_navigation_connection_does_not_follow_speed_control_state(
  active_carrot, desired_source, legacy_remote, carrot_navi_connected, expected,
) -> None:
  source = object.__new__(OpenpilotLiveSource)
  source._max_lateral_accel = 3.0
  source._energy_gauge_label = "fuel"
  source._carrot_navi_media = None
  source._current_carrot_navi = lambda _now: None
  carrot_man = SimpleNamespace(
    activeCarrot=active_carrot,
    desiredSpeed=55.0,
    desiredSource=desired_source,
    remote=legacy_remote,
  )
  carrot_navi = SimpleNamespace(connected=carrot_navi_connected)
  source._service_data = lambda service: carrot_man if service == "carrotMan" else carrot_navi if service == "carrotNavi" else None
  source._service_alive = lambda service: carrot_navi_connected if service == "carrotNavi" else False
  source._service_valid = lambda service: carrot_navi_connected if service == "carrotNavi" else False

  decorated = source._with_live_hud_state(replace(standby_state(), cruise_kph=100, cruise_display_state="engaged"))

  assert decorated.external_nav_active is expected


@pytest.mark.parametrize(
  ("alive", "valid", "expected"),
  ((True, True, 2), (True, False, None), (False, True, None), (False, False, None)),
)
def test_live_driving_mode_requires_alive_valid_longitudinal_plan(alive, valid, expected) -> None:
  source = object.__new__(OpenpilotLiveSource)
  source._max_lateral_accel = 3.0
  source._energy_gauge_label = "fuel"
  source._carrot_navi_media = None
  source._current_carrot_navi = lambda _now: None
  source._service_data = lambda _service: None
  source._service_alive = lambda service: alive if service == "longitudinalPlan" else False
  source._service_valid = lambda service: valid if service == "longitudinalPlan" else True

  decorated = source._with_live_hud_state(replace(standby_state(), driving_mode=2))

  assert decorated.driving_mode == expected


def test_usb_carrot_status_uses_live_controls_even_without_plan():
  from openpilot.selfdrive.car.parallax_auto import OFF, READY, REQUESTS

  class SM(dict):
    pass

  source = object.__new__(OpenpilotLiveSource)
  source._max_lateral_accel = 3.0
  source._energy_gauge_label = "fuel"
  source._carrot_navi_media = None
  source._current_carrot_navi = lambda _now: None
  cs = SimpleNamespace(parallaxAutoState=READY, carrotCruise=0, softHoldActive=False, brakeHoldActive=False)
  actuators = SimpleNamespace(parallaxActive=True)
  sm = source.sm = SM(carState=cs, carControl=SimpleNamespace(actuators=actuators))
  sm.valid = dict.fromkeys(sm, True)
  sm.alive = sm.valid.copy()

  def color():
    return source._with_live_hud_state(standby_state()).carrot_cruise_color

  gray, green = (180, 180, 180, 230), (0, 255, 0, 230)
  assert color() == gray
  for section in REQUESTS:
    cs.parallaxAutoState = section
    assert color() == green
    actuators.parallaxActive = False
    assert color() == gray
    actuators.parallaxActive = True
    for flags in (sm.alive, sm.valid):
      flags["carControl"] = False
      assert color() == gray
      flags["carControl"] = True
      flags["carState"] = False
      assert color() is None
      flags["carState"] = True
  cs.carrotCruise = 1
  cs.parallaxAutoState = OFF
  assert color() is None
  cs.parallaxAutoState = 0
  assert color() == green
  cs.softHoldActive = True
  assert color() is None


def test_carrot_plus_requires_live_lateral_acceptance(monkeypatch):
  from openpilot.selfdrive.car.parallax_auto import CROSSING, CURVE, READY, SECTION
  from openpilot.selfdrive.carrot.cruise_display import carrot_cruise_color, carrot_cruise_label

  class SM(dict):
    pass

  source = object.__new__(OpenpilotLiveSource)
  source._max_lateral_accel = 3.0
  source._energy_gauge_label = "battery"
  source._carrot_navi_media = None
  source._current_carrot_navi = lambda _now: None
  source._live_cluster_alert = lambda *_: None
  cs = SimpleNamespace(parallaxAutoState=SECTION)
  control = SimpleNamespace(latActive=True, actuators=SimpleNamespace(parallaxActive=True))
  controls_state = SimpleNamespace(parallaxSteeringActive=True)
  cp = SimpleNamespace(carFingerprint="KIA_PV5", notCar=False)
  sm = source.sm = SM(carState=cs, carControl=control, controlsState=controls_state,
                      carParams=cp, deviceState=SimpleNamespace(started=True))
  sm.valid, sm.alive = dict.fromkeys(sm, True), dict.fromkeys(sm, True)
  sm.recv_time = dict.fromkeys(sm, 10.0)
  sm.logMonoTime = dict.fromkeys(sm, 10_000_000_000)
  sm.steering_warning = 0
  monkeypatch.setattr(cluster_live.time, "monotonic", lambda: 10.1)
  monkeypatch.setattr(cluster_live, "driving_notice_events", lambda *_: ())
  monkeypatch.setattr(cluster_live, "lead_brake_sample", lambda *_: None)

  def label():
    return source._with_live_hud_state(standby_state()).carrot_cruise_label

  assert carrot_cruise_label(SimpleNamespace()) == "Carrot"
  assert carrot_cruise_color(SimpleNamespace()) is None
  assert label() == "Carrot+"
  cs.parallaxAutoState = CROSSING
  assert label() == "Carrot+"
  for section in (READY, CURVE):
    cs.parallaxAutoState = section
    assert label() == "Carrot"
  cs.parallaxAutoState = SECTION
  for message, field in ((cs, "parallaxAutoState"), (control, "actuators"), (control, "latActive"),
                         (control.actuators, "parallaxActive"), (controls_state, "parallaxSteeringActive")):
    value = getattr(message, field)
    delattr(message, field)
    assert label() == "Carrot"
    setattr(message, field, value)
  for service in ("carState", "carControl", "controlsState"):
    for flags in (sm.valid, sm.alive):
      flags[service] = False
      assert label() == "Carrot"
      flags[service] = True
    sm.recv_time[service] = 9.0
    assert label() == "Carrot"
    sm.recv_time[service] = 10.0
    message = sm.pop(service)
    assert label() == "Carrot"
    sm[service] = message
  cp.notCar = True
  assert label() == "Carrot"
  cp.notCar = False
  cp.carFingerprint = "other"
  assert label() == "Carrot"


def test_live_cluster_avoids_unused_gps_subscriptions_after_trace_removal() -> None:
  assert "livePose" in LIVE_SERVICES_BASE
  assert "gpsLocationExternal" not in LIVE_SERVICES_BASE
  assert "gpsLocation" not in LIVE_SERVICES_BASE


def test_live_cluster_uses_authoritative_recorded_cutin_without_recomputation() -> None:
  parser = live_route_parser()

  def fail_if_called(*_args) -> None:
    raise AssertionError("live cluster must not recompute CUT-IN from liveTracks")

  parser._update_offline_cutin = fail_if_called
  parser._update_live_tracks(SimpleNamespace(points=()), 1.0)

  assert not parser.recompute_cutins


def test_live_onroad_state_is_unknown_until_device_state_is_alive() -> None:
  source = object.__new__(OpenpilotLiveSource)
  device_state = SimpleNamespace(started=False)
  source._service_alive = lambda _service: False
  source._service_data = lambda _service: device_state
  assert source.onroad_state() is None

  source._service_alive = lambda service: service == "deviceState"
  assert source.onroad_state() is False
  device_state.started = True
  assert source.onroad_state() is True


def test_cached_calibration_is_loaded_for_installation_angle() -> None:
  calibration = SimpleNamespace(rpyCalib=(0.0, 0.02, -0.01))
  event = SimpleNamespace(valid=True, liveCalibration=calibration)
  calls = []
  source = object.__new__(OpenpilotLiveSource)
  source.params = SimpleNamespace(get=lambda key: b"calibration" if key == "CalibrationParams" else None)
  source.log = SimpleNamespace(Event=object())
  source.messaging = SimpleNamespace(log_from_bytes=lambda payload, schema: event)
  source.parser = SimpleNamespace(
    _update_live_calibration=lambda value, valid: calls.append((value, valid)),
  )

  source._load_cached_calibration()

  assert calls == [(calibration, True)]


def test_live_alert_reports_selfdrive_timeout_like_device_ui(monkeypatch) -> None:
  source = object.__new__(OpenpilotLiveSource)
  source._alert_onroad = True
  source._alert_onroad_started_t = 80.0
  source._selfdrive_seen_onroad = True
  source.sm = SimpleNamespace(recv_time={"selfdriveState": 94.0})
  source._service_updated = lambda _service: False
  source._service_data = lambda _service: SimpleNamespace(enabled=True)
  monkeypatch.setattr(cluster_live.time, "monotonic", lambda: 100.0)

  alert = source._live_cluster_alert(None, True)

  assert alert == ClusterAlert(
    "TAKE CONTROL IMMEDIATELY",
    "System Unresponsive",
    size=3,
    status=2,
    alert_type="clusterSelfdriveTimeout",
  )


def test_live_alert_reports_startup_wait_after_five_seconds(monkeypatch) -> None:
  source = object.__new__(OpenpilotLiveSource)
  source._alert_onroad = True
  source._alert_onroad_started_t = 90.0
  source._selfdrive_seen_onroad = False
  source.sm = SimpleNamespace(recv_time={})
  source._service_updated = lambda _service: False
  monkeypatch.setattr(cluster_live.time, "monotonic", lambda: 100.0)

  alert = source._live_cluster_alert(None, True)

  assert alert == ClusterAlert(
    "openpilot Unavailable",
    "Waiting to start",
    size=2,
    status=0,
    alert_type="clusterSelfdriveStartup",
  )


def test_live_lane_sensor_wait_alert_respects_freshness_and_existing_alert_priority(monkeypatch) -> None:
  source = object.__new__(OpenpilotLiveSource)
  source.sm = SimpleNamespace(recv_time={"selfdriveState": 100., "modelV2": 100.})
  source._service_updated = lambda service: service == "selfdriveState"
  source._service_alive = source._service_valid = lambda service: service in source.sm.recv_time
  meta = SimpleNamespace(laneChangeState="preLaneChange", laneChangeDirection="left",
                         laneChangeWaitReason="laneSensorsUnavailable")
  source._service_data = {"modelV2": SimpleNamespace(meta=meta)}.get
  monkeypatch.setattr(cluster_live.time, "monotonic", lambda: 100.)

  assert source._live_cluster_alert(None, True) == ClusterAlert(
    "왼쪽 차선 변경 대기",
    "사각지대·전방 레이더 수신 확인 중",
    size=3,
    status=0,
    alert_type="clusterLaneChangeWait",
  )
  critical = ClusterAlert("TAKE CONTROL IMMEDIATELY", "", size=3, status=2)
  assert source._live_cluster_alert(critical, True) is critical
  source.sm.recv_time["modelV2"] = 99.49
  assert source._live_cluster_alert(None, True) is None


@pytest.mark.parametrize('receive_age,stamp_age,onroad,real_pv5,active,warning,visible', [
  (.1, .3, True, True, True, 0, True),
  (.5, 1.5, True, True, True, 0, True),
  (.6, .3, True, True, True, 0, False),
  (.1, 1.51, True, True, True, 0, False),
  (.1, -.01, True, True, True, 0, False),
  (.1, .3, False, True, True, 0, False),
  (.1, .3, True, False, True, 0, False),
  (.1, .3, True, True, False, 0, False),
  (.1, .3, True, True, True, 2, False),
])
def test_live_lane_change_complete_requires_valid_recent_pv5_alert(
    monkeypatch, receive_age, stamp_age, onroad, real_pv5, active, warning, visible):
  from openpilot.common.hud_lane_change_complete import LANE_CHANGE_COMPLETE_ALERT

  source = object.__new__(OpenpilotLiveSource)
  source.sm = SimpleNamespace(recv_time={'selfdriveState': 100. - receive_age}, source_monotonic_offset_ns=21_000_000_000)
  source._service_updated = lambda service: service == 'selfdriveState'
  source._service_alive = source._service_valid = lambda service: service in source.sm.recv_time
  source._service_data = lambda _: SimpleNamespace(active=active, pv5LaneChangeCompleteMonoTime=round((121. - stamp_age) * 1e9))
  monkeypatch.setattr(cluster_live.time, 'monotonic', lambda: 100.)
  done = ClusterAlert('자동 차선변경 완료', '추가 차선변경 없음', size=1, status=0, alert_type=LANE_CHANGE_COMPLETE_ALERT)
  assert source._live_cluster_alert(done, onroad, real_pv5, warning) is (done if visible else None)


@pytest.mark.parametrize('age,lat,long,visible', [(.1, True, False, True), (.3, True, False, False),
                                                 (.1, False, False, False), (.1, True, True, False)])
def test_lateral_only_completion_uses_local_control_clock(monkeypatch, age, lat, long, visible):
  from openpilot.common.hud_lane_change_complete import LANE_CHANGE_COMPLETE_ALERT

  class Messages(dict):
    source_monotonic_offset_ns = 21_000_000_000
    recv_time = {'selfdriveState': 99.95, 'carControl': 100. - age}
    logMonoTime = {'carControl': round((100. - age) * 1e9)}
    valid = alive = updated = dict.fromkeys(recv_time, True)

  source = object.__new__(OpenpilotLiveSource)
  source.sm = Messages(selfdriveState=SimpleNamespace(active=False, enabled=False, state='disabled',
                                                      pv5LaneChangeCompleteMonoTime=120_900_000_000),
                       carControl=SimpleNamespace(latActive=lat, longActive=long, enabled=False))
  monkeypatch.setattr(cluster_live.time, 'monotonic', lambda: 100.)
  done = ClusterAlert('자동 차선변경 완료', '추가 차선변경 없음', size=1, status=0, alert_type=LANE_CHANGE_COMPLETE_ALERT)
  assert source._live_cluster_alert(done, True, True, 0) is (done if visible else None)
  assert source._live_cluster_alert(done, True, True, 3) is None
