from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from openpilot.cereal import car as car_schema, log
from openpilot.selfdrive.controls.lib import desire_helper
from openpilot.selfdrive.controls.lib.desire_lib import boundary_lane
from openpilot.selfdrive.modeld.constants import ModelConstants


NOW_NS = 100_000_000_000
STATE = log.LaneChangeState
SIDES = ("left", "right")
MODES = (0, 1, 2)


def _line(y):
  return SimpleNamespace(y=[y] * len(ModelConstants.T_IDXS))


@pytest.fixture
def lane_change(monkeypatch):
  now = NOW_NS
  clock = SimpleNamespace(CLOCK_BOOTTIME=7, clock_gettime_ns=lambda _clock_id: now,
                          monotonic=lambda: now / 1e9, monotonic_ns=lambda: now)
  monkeypatch.setattr(desire_helper, "time", clock)
  monkeypatch.setattr(boundary_lane, "time", clock)
  monkeypatch.setattr(desire_helper, "Params", Mock())
  command_reader = Mock()
  command_reader.read.return_value = None
  monkeypatch.setattr(desire_helper, "CommandReader", lambda _scope: command_reader)

  def setup(mode=1, *, pv5_oem_lane_check=True, right_last_lane=False, warmup=24, saved=None):
    helper = desire_helper.DesireHelper(pv5_oem_lane_check=pv5_oem_lane_check)
    if mode is None:
      saved = {"LaneLineCheck": 1} if saved is None else saved
      for getter in (helper.params.get_int, helper.params.get_float, helper.params.get_bool):
        getter.side_effect = lambda key: saved.get(key, 0)
    else:
      monkeypatch.setattr(helper, "_update_params_periodic", lambda: None)
      helper.laneLineCheck = mode
      helper.params.get_int.side_effect = lambda key: {
        "LaneLineCheck": helper.laneLineCheck, "LaneChangeNeedTorque": helper.laneChangeNeedTorque,
        "LaneChangeBsd": helper.laneChangeBsd, "BlinkerLatchedTurn": 0,
      }[key]
      helper.params.get_float.side_effect = lambda _key: helper.laneChangeDelay * 10
      helper.params.get_bool.side_effect = lambda _key: helper.laneChangeLeverWait
    helper.laneChangeNeedTorque = 0
    helper.laneChangeBsd = 0
    helper.laneChangeDelay = 0.0
    car = SimpleNamespace(
      canValid=True, canTimeout=False, trailerConnected=False, vEgo=20.0, aEgo=0.0,
      gearShifter="drive", vehicleSensorsInvalid=False,
      pv5OemBlindspotValid=True, pv5OemBlindspotMonoTime=NOW_NS,
      pv5OemBlindspotLeft=False, pv5OemBlindspotRight=False,
      steeringAngleDeg=0.0, leftBlinker=False, rightBlinker=False, steeringPressed=False,
      steeringTorque=0.0, leftLaneLine=10, rightLaneLine=10, leftBlindspot=False, rightBlindspot=False,
      pv5LaneMarking=SimpleNamespace(
        monoTime=NOW_NS, leftType=0, rightType=0,
        cameraMonoTime=NOW_NS, leftCameraCode=8, rightCameraCode=8,
      ),
    )
    model = SimpleNamespace(
      laneLines=[_line(y) for y in (-5.4, -1.8, 1.8, 2.5 if right_last_lane else 5.4)],
      roadEdges=[_line(-8.0), _line(2.6 if right_last_lane else 8.0)],
      laneLineProbs=[0.99, 0.99, 0.99, 0.0 if right_last_lane else 0.99],
      orientationRate=SimpleNamespace(z=[0.0] * 16), meta=SimpleNamespace(desireState=[0.0] * 8),
    )
    radar = SimpleNamespace(leadLeft=SimpleNamespace(status=False), leadRight=SimpleNamespace(status=False),
                            leadsLeft=(), leadsRight=())
    nav = SimpleNamespace(atcType="", carrotCmdIndex=0, carrotCmd="", carrotArg="")

    model.roadEdgeStds = [0.1, 0.1]

    def step(count=1, lane_change_prob=0.5, *, review_inputs_valid=False, visual_kind=None, radar_block=None, bsd_age=0,
             vision=False, vision_inputs_valid=True, paint=(2, 2), confidence=0.95, sample_age_ms=50, mask=3, radar_list=()):
      nonlocal now
      for _ in range(count):
        visual = None
        if review_inputs_valid or vision:
          now += 50_000_000
          car.pv5LaneMarking.cameraMonoTime = now
          car.pv5OemBlindspotMonoTime = now - bsd_age * 1_000_000
          if visual_kind is not None:
            visual = (now - 10_000_000, 1 if car.leftBlinker else 2, visual_kind, 0.95)
        if radar_block is not None:
          setattr(radar, f"lead{radar_block.title()}", SimpleNamespace(status=True, dRel=3.0))
        radar.leadsLeft = radar_list
        color = ((now - sample_age_ms * 1_000_000, mask, *paint, confidence, confidence, 25.0) if paint else None)
        helper.update(car, model, True, lane_change_prob, nav, radar,
                      lane_review=visual, lane_review_inputs_valid=review_inputs_valid,
                      vision_lane_change=vision, vision_lane_result=color, vision_inputs_valid=vision_inputs_valid)

    step(warmup)
    return helper, car, model, nav, step

  return setup


@pytest.mark.parametrize("pv5_enabled", [True, False])
def test_saved_mode_one_is_loaded_on_first_pv5_model_frame(lane_change, pv5_enabled):
  helper, car, _, _, step = lane_change(None, pv5_oem_lane_check=pv5_enabled, warmup=1)
  assert helper.laneLineCheck == int(pv5_enabled)
  car.pv5LaneMarking.cameraMonoTime = 0
  step(24)
  car.leftBlinker = True
  step(12)
  assert helper.lane_change_state == (STATE.preLaneChange if pv5_enabled else STATE.laneChangeStarting)


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("side", SIDES)
@pytest.mark.parametrize("camera_code", [8, 0, 2, 4, 5, -1])
def test_every_pv5_mode_requires_raw_eight_on_the_target_side(lane_change, mode, side, camera_code):
  helper, car, _, _, step = lane_change(mode)
  # On a rejected sample the opposite side still has code 8 and legacy fields still show dashed.
  setattr(car.pv5LaneMarking, f"{side}CameraCode", camera_code)
  setattr(car, f"{side}Blinker", True)
  step(12)
  assert helper.lane_change_state == (STATE.laneChangeStarting if camera_code == 8 else STATE.preLaneChange)
  assert helper.lane_change_wait_reason == {
    8: "", 2: "oemLaneSolid",
  }.get(camera_code, "oemLaneUnknown")
  setattr(car, f"{side}Blinker", False)
  step()
  assert helper.lane_change_wait_reason == ""


@pytest.mark.parametrize("side", SIDES)
@pytest.mark.parametrize("stamp,allowed", [
  (NOW_NS, True),
  (NOW_NS - 250_000_000, True),
  (NOW_NS - 250_000_001, False),
  (NOW_NS + 1, False),
  (0, False),
  (None, False),
])
def test_target_code_requires_fresh_original_camera_timestamp(lane_change, side, stamp, allowed):
  helper, car, _, _, step = lane_change()
  if stamp is None:
    del car.pv5LaneMarking
  else:
    car.pv5LaneMarking.cameraMonoTime = stamp
  setattr(car, f"{side}Blinker", True)
  step(12)
  assert helper.lane_change_state == (STATE.laneChangeStarting if allowed else STATE.preLaneChange)
  assert helper.lane_change_wait_reason == ("" if allowed else "oemLaneStale")


def test_previous_message_with_only_display_markings_has_no_camera_evidence(lane_change):
  helper, car, _, _, step = lane_change()
  recorded_state = car_schema.CarState.new_message()
  marking = recorded_state.pv5LaneMarking
  marking.monoTime = NOW_NS
  marking.leftType = 0
  marking.rightType = 0
  with car_schema.CarState.from_bytes(recorded_state.to_bytes()) as decoded:
    assert decoded.pv5LaneMarking.cameraMonoTime == 0
    assert decoded.pv5LaneMarking.leftCameraCode == -1
    assert decoded.pv5LaneMarking.rightCameraCode == -1
    car.pv5LaneMarking = decoded.pv5LaneMarking
    car.leftBlinker = True
    step(12)
    assert helper.lane_change_state == STATE.preLaneChange
    assert helper.lane_change_wait_reason == "oemLaneStale"


@pytest.mark.parametrize("side", SIDES)
@pytest.mark.parametrize("field,value", [("canValid", False), ("canTimeout", True)])
@pytest.mark.parametrize("nav_confirmation", [False, True])
def test_invalid_can_blocks_fresh_code_eight(lane_change, side, field, value, nav_confirmation):
  helper, car, _, nav, step = lane_change()
  if nav_confirmation:
    nav.atcType = f"fork {side}"
  setattr(car, field, value)
  setattr(car, f"{side}Blinker", True)
  step(12)
  assert helper.lane_change_state != STATE.laneChangeStarting


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("side", SIDES)
@pytest.mark.parametrize("camera_code", [8, 0, 2, 4])
def test_matching_navigation_and_driver_blinker_require_camera_evidence(lane_change, mode, side, camera_code):
  helper, car, _, nav, step = lane_change(mode)
  setattr(car.pv5LaneMarking, f"{side}CameraCode", camera_code)
  setattr(car, f"{side}LaneLine", 11)
  setattr(car, f"{side}Blinker", True)
  nav.atcType = f"fork {side}"
  step(12)
  assert helper.lane_change_state == (STATE.laneChangeStarting if camera_code == 8 else STATE.preLaneChange)


@pytest.mark.parametrize("side", SIDES)
def test_bluetooth_request_cannot_substitute_for_camera_evidence(lane_change, side):
  helper, car, _, nav, step = lane_change()
  setattr(car.pv5LaneMarking, f"{side}CameraCode", 2)
  setattr(car, f"{side}Blinker", True)
  opposite = "right" if side == "left" else "left"
  nav.atcType = f"fork {opposite}"
  helper.bluetooth_commands.read.return_value = f"lane{side.title()}"
  step(12)
  assert helper.lane_change_state == STATE.preLaneChange


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("camera_code", [8, 0, 2, 4, -1])
def test_nav_only_appearing_right_lane_requires_camera_evidence(lane_change, mode, camera_code):
  helper, car, model, nav, step = lane_change(mode, right_last_lane=True)
  car.pv5LaneMarking.rightCameraCode = camera_code
  nav.atcType = "fork right"
  step(3)
  assert helper.lane_change_state == STATE.preLaneChange
  assert helper.auto_lane_change_enable

  model.laneLines[3] = _line(5.4)
  model.roadEdges[1] = _line(5.2)
  model.laneLineProbs[3] = 0.99
  step(24)
  assert helper.right.lane_available and helper.right.edge_available
  assert helper.lane_change_state == (STATE.laneChangeStarting if camera_code == 8 else STATE.preLaneChange)


@pytest.mark.parametrize("side", SIDES)
@pytest.mark.parametrize("camera_code", [8, 2])
def test_torque_triggered_mode_two_assist_requires_camera_evidence(lane_change, side, camera_code):
  helper, car, _, _, step = lane_change(2)
  helper.laneChangeNeedTorque = 1
  setattr(car.pv5LaneMarking, f"{side}CameraCode", camera_code)
  setattr(car, f"{side}LaneLine", 11)
  setattr(car, f"{side}Blinker", True)
  step(3)
  assert helper.lane_change_state == STATE.preLaneChange
  car.steeringPressed = True
  car.steeringTorque = 1.0 if side == "left" else -1.0
  step(3)
  assert helper.lane_change_state == (STATE.laneChangeStarting if camera_code == 8 else STATE.preLaneChange)


@pytest.mark.parametrize("side", SIDES)
def test_reacquired_dashed_marking_does_not_skip_driver_delay(lane_change, side):
  helper, car, _, _, step = lane_change()
  helper.laneChangeDelay = 1.0
  setattr(car, f"{side}Blinker", True)
  step(3)
  assert helper.lane_change_state == STATE.preLaneChange
  assert helper.lane_change_delay > 0.0

  car.pv5LaneMarking.cameraMonoTime = NOW_NS - 250_000_001
  step(2)
  car.pv5LaneMarking.cameraMonoTime = NOW_NS
  step(2)
  assert helper.lane_change_delay > 0.0
  assert helper.lane_change_state == STATE.preLaneChange

  step(20)
  assert helper.lane_change_delay == 0.0
  assert helper.lane_change_state == STATE.laneChangeStarting


@pytest.mark.parametrize("side", SIDES)
def test_marking_loss_blocks_next_start_without_cancelling_in_progress(lane_change, side):
  helper, car, _, _, step = lane_change()
  setattr(car, f"{side}Blinker", True)
  step(3)
  assert helper.lane_change_state == STATE.laneChangeStarting
  direction = helper.lane_change_direction

  setattr(car.pv5LaneMarking, f"{side}CameraCode", 4)
  step(3)
  assert helper.lane_change_state == STATE.laneChangeStarting
  assert helper.lane_change_direction == direction

  step(12, lane_change_prob=0.0)
  assert helper.lane_change_state == STATE.laneChangeFinishing
  step(24, lane_change_prob=0.0)
  assert helper.lane_change_state == STATE.preLaneChange

  car.steeringPressed = True
  car.steeringTorque = 1.0 if side == "left" else -1.0
  step(3)
  assert helper.lane_change_state == STATE.preLaneChange
  setattr(car.pv5LaneMarking, f"{side}CameraCode", 8)
  step(3)
  assert helper.lane_change_state == STATE.laneChangeStarting


@pytest.mark.parametrize("mode,legacy_line,camera_code,torque,allowed", [
  (0, 11, -1, False, True),
  (0, 21, 8, False, False),
  (1, 10, -1, False, True),
  (1, 11, 8, False, False),
  (2, 11, 8, False, False),
  (2, 11, -1, True, True),
])
def test_other_vehicles_keep_legacy_behavior(lane_change, mode, legacy_line, camera_code, torque, allowed):
  helper, car, _, _, step = lane_change(mode, pv5_oem_lane_check=False)
  car.pv5LaneMarking.leftCameraCode = camera_code
  car.leftLaneLine = legacy_line
  car.leftBlinker = True
  car.steeringPressed = torque
  car.steeringTorque = 1.0 if torque else 0.0
  step(12)
  assert helper.lane_change_state == (STATE.laneChangeStarting if allowed else STATE.preLaneChange)


@pytest.mark.parametrize("side", SIDES)
@pytest.mark.parametrize("kind", [0, 3])  # legacy dashed or fresh single white dashed
def test_visual_dashed_never_substitutes_for_live_oem_gate(lane_change, side, kind):
  helper, car, _, _, step = lane_change()
  step(review_inputs_valid=True)
  setattr(car, f"{side}Blinker", True)
  setattr(car.pv5LaneMarking, f"{side}CameraCode", 0)
  step(review_inputs_valid=True)
  assert helper.pv5_lane_review.request_direction == (1 if side == "left" else 2)
  step(2, review_inputs_valid=True, visual_kind=kind)
  assert helper.pv5_lane_review.decision == "visualDashed"
  assert helper.lane_change_state == STATE.preLaneChange
  assert helper.desire == log.Desire.none

  setattr(car.pv5LaneMarking, f"{side}CameraCode", 8)
  step(2, review_inputs_valid=True)
  assert helper.lane_change_state == STATE.laneChangeStarting
  assert helper.pv5_lane_review.request_direction == 0


@pytest.mark.parametrize("side", SIDES)
@pytest.mark.parametrize("blocker", ["bsd", "rawBsd", "staleBsd", "radar", "opposingTorque"])
def test_obstacle_and_driver_cancel_clear_shadow_request(lane_change, side, blocker):
  helper, car, _, _, step = lane_change()
  step(review_inputs_valid=True)
  setattr(car, f"{side}Blinker", True)
  setattr(car.pv5LaneMarking, f"{side}CameraCode", 0)
  step(review_inputs_valid=True)
  assert helper.pv5_lane_review.request_direction
  if blocker == "bsd":
    setattr(car, f"{side}Blindspot", True)
  elif blocker == "rawBsd":
    setattr(car, f"pv5OemBlindspot{side.title()}", True)
  elif blocker == "opposingTorque":
    car.steeringPressed = True
    car.steeringTorque = -1.0 if side == "left" else 1.0
  step(review_inputs_valid=True, visual_kind=0, radar_block=side if blocker == "radar" else None,
       bsd_age=151 if blocker == "staleBsd" else 0)
  assert helper.pv5_lane_review.request_direction == 0
  assert helper.pv5_lane_review.decision == "idle"
  assert helper.lane_change_state != STATE.laneChangeStarting


@pytest.mark.parametrize("is_pv5", [True, False])
def test_no_review_reads_on_non_jetson_or_non_pv5(lane_change, is_pv5):
  helper, car, _, _, step = lane_change(pv5_oem_lane_check=is_pv5)
  del car.pv5OemBlindspotMonoTime
  if not is_pv5:
    step(review_inputs_valid=True)
  else:
    step()
  assert not helper._pv5_lane_review_inputs_valid


def test_capability_loss_discards_off_blinker_snapshot(lane_change):
  helper, car, _, _, step = lane_change()
  step(review_inputs_valid=True)
  step()
  car.leftBlinker = True
  car.pv5LaneMarking.leftCameraCode = 0
  step(review_inputs_valid=True)
  assert helper.pv5_lane_review.request_direction == 0
  assert helper.pv5_lane_review.decision == "idle"


@pytest.mark.parametrize("side", SIDES)
@pytest.mark.parametrize("mode,kind,torque,allowed", [
  (0, 1, False, True), (0, 2, False, True), (1, 1, True, False), (1, 2, False, True),
  (2, 1, False, False), (2, 1, True, True), (2, 2, False, True),
  *((0, kind, True, False) for kind in (0, 3, 4, 5, 6, 7, 8, 9, 10)),
])
def test_vision_lane_independent_of_oem_and_respects_carrot_policy(lane_change, side, mode, kind, torque, allowed):
  helper, car, _, _, step = lane_change(mode)
  setattr(car.pv5LaneMarking, f"{side}CameraCode", 0)
  setattr(car.pv5LaneMarking, f"{side}Type", -1)
  setattr(car, f"{side}LaneLine", -1)
  setattr(car, f"{side}Blinker", True)
  car.steeringPressed = torque
  car.steeringTorque = 1.0 if side == "left" else -1.0
  paint = (kind, 3) if side == "left" else (3, kind)
  step(12, vision=True, paint=paint)
  assert helper.lane_change_state == (STATE.laneChangeStarting if allowed else STATE.preLaneChange)


@pytest.mark.parametrize("problem", [
  "noPaint", "old", "future", "partial", "lowConfidence", "staleSensor", "noBsd", "oldBsd", "rawBsd",
  "heldBsd", "radar", "sideList", "gear", "vehicleSensors", "lostOuter", "edgeOnly", "wrongSide", "uncertainEdge",
  "needTorque", "opposingTorque", "navOnly", "noDriver", "trailer", "slow",
])
def test_vision_lane_never_uses_oem_torque_or_nav_as_fallback(lane_change, problem):
  helper, car, model, nav, step = lane_change(0)
  car.leftBlinker = problem != "navOnly"
  nav.atcType = "fork left"
  car.steeringPressed = problem != "needTorque"
  car.steeringTorque = -1.0 if problem == "opposingTorque" else 1.0
  options = {}
  if problem == "noPaint":
    options['paint'] = None
  elif problem in ("old", "future"):
    options['sample_age_ms'] = 251 if problem == "old" else -1
  elif problem == "partial":
    options['mask'] = 1
  elif problem == "lowConfidence":
    options['confidence'] = 0.849
  elif problem == "staleSensor":
    options['vision_inputs_valid'] = False
  elif problem == "noBsd":
    car.pv5OemBlindspotValid = False
  elif problem == "oldBsd":
    options['bsd_age'] = 151
  elif problem == "rawBsd":
    car.pv5OemBlindspotLeft = True
  elif problem == "heldBsd":
    helper.laneChangeBsd = -1
    car.leftBlindspot = True
    step(1, vision=True)
    car.leftBlindspot = False
  elif problem == "radar":
    options['radar_block'] = "left"
  elif problem == "sideList":
    options['radar_list'] = [SimpleNamespace(status=True, radarTrackId=4, dRel=2.0, vLead=20.0, vRel=0.0)]
  elif problem == "gear":
    car.gearShifter = "neutral"
  elif problem == "vehicleSensors":
    car.vehicleSensorsInvalid = True
  elif problem == "lostOuter":
    model.laneLineProbs[0] = 0.0
  elif problem == "edgeOnly":
    model.laneLines[0] = _line(-2.6)
  elif problem == "wrongSide":
    model.laneLines[0] = _line(1.8)
  elif problem == "uncertainEdge":
    model.roadEdgeStds[0] = float("nan")
  elif problem == "needTorque":
    helper.laneChangeNeedTorque = 1
  elif problem == "noDriver":
    helper.laneChangeNeedTorque = -1
  elif problem == "trailer":
    car.trailerConnected = True
  elif problem == "slow":
    car.vEgo = 1.0
  step(12, vision=True, **options)
  assert helper.lane_change_state != STATE.laneChangeStarting
  reasons = {"noPaint": "visionLaneStale", "old": "visionLaneStale", "future": "visionLaneStale",
             "partial": "visionLaneStale", "lowConfidence": "laneMarkingUnknown", "rawBsd": "blindspot",
             "heldBsd": "blindspotHold", "sideList": "adjacentVehicle", "lostOuter": "adjacentLaneUnavailable",
             "edgeOnly": "adjacentLaneWidth", "noBsd": "laneSensorsUnavailable", "staleSensor": "laneSensorsUnavailable",
             "uncertainEdge": "adjacentLaneUnavailable", "needTorque": "laneTorque",
             "opposingTorque": "", "noDriver": "", "navOnly": "", "trailer": "", "slow": ""}
  if problem in reasons:
    assert helper.lane_change_wait_reason == reasons[problem]


@pytest.mark.parametrize("vision", [False, True])
def test_display_waits_through_configured_delay_then_torque(lane_change, vision):
  helper, car, _, _, step = lane_change()
  helper.laneChangeNeedTorque = 1
  helper.laneChangeDelay = 1.0
  step(6, vision=vision)
  car.leftBlinker = True
  step(3, vision=vision)
  assert helper.lane_change_state == STATE.preLaneChange
  assert helper.lane_change_wait_reason == "laneDelay"
  step(21, vision=vision)
  assert helper.lane_change_state == STATE.preLaneChange
  assert helper.lane_change_wait_reason == "laneTorque"
  car.steeringPressed = True
  car.steeringTorque = 1.0
  step(vision=vision)
  assert helper.lane_change_state == STATE.laneChangeStarting
  assert helper.lane_change_wait_reason == ""


def test_display_distinguishes_confirmed_vision_solid_from_unknown(lane_change):
  helper, car, _, _, step = lane_change()
  step(2, vision=True)
  car.rightBlinker = True
  step(3, vision=True, paint=(2, 1))
  assert helper.lane_change_wait_reason == "laneSolid"
  step(vision=True, paint=(2, 1), sample_age_ms=251)
  assert helper.lane_change_wait_reason == "visionLaneStale"
  car.rightBlinker = False
  step(vision=True)
  assert helper.lane_change_wait_reason == ""


def test_vision_preserves_configured_delay_after_confirmation(lane_change):
  helper, car, _, nav, step = lane_change(0)
  helper.laneChangeDelay = 1.0
  car.leftBlinker = True
  nav.atcType = "fork left"
  step(12, vision=True)
  assert helper.lane_change_state == STATE.preLaneChange
  step(12, vision=True)
  assert helper.lane_change_state == STATE.laneChangeStarting


def test_vision_loads_saved_mode_two_before_the_first_periodic_poll(lane_change):
  helper, car, _, _, step = lane_change(None, saved={"LaneLineCheck": 2})
  assert helper.laneLineCheck == 0 and helper.frame < 100
  car.leftBlinker = True
  step(10, vision=True, paint=(1, 2))
  assert helper.laneLineCheck == 2 and helper.lane_change_state == STATE.preLaneChange
  car.steeringPressed = True
  car.steeringTorque = 1.0
  step(2, vision=True, paint=(1, 2))
  assert helper.lane_change_state == STATE.laneChangeStarting


def test_vision_reactivation_refreshes_torque_and_delay_for_a_fresh_request(lane_change):
  saved = {"LaneLineCheck": 0}
  helper, car, _, _, step = lane_change(None, saved=saved)
  step(2, vision=True)
  step(2, vision=False)

  saved.update(LaneChangeNeedTorque=1, LaneChangeDelay=10)
  step(1, vision=True)
  car.leftBlinker = True
  step(3, vision=True)
  assert helper.laneChangeNeedTorque == 1 and helper.lane_change_delay > 0
  car.steeringPressed = True
  car.steeringTorque = 1.0
  step(10, vision=True)
  assert helper.lane_change_state == STATE.preLaneChange
  car.steeringPressed = False
  step(10, vision=True)
  assert helper.lane_change_state == STATE.preLaneChange and helper.lane_change_delay == 0
  car.steeringPressed = True
  step(1, vision=True)
  assert helper.frame < 100 and helper.lane_change_state == STATE.laneChangeStarting


def test_vision_disable_restores_the_settings_seen_by_the_oem_path(lane_change):
  helper, _, _, _, step = lane_change(None, saved={"LaneLineCheck": 2, "LaneChangeNeedTorque": 1, "LaneChangeDelay": 10})
  step(1, vision=True)
  assert (helper.laneLineCheck, helper.laneChangeNeedTorque, helper.laneChangeDelay) == (2, 1, 1.0)
  step(1, vision=False)
  assert (helper.laneLineCheck, helper.laneChangeNeedTorque, helper.laneChangeDelay) == (0, 0, 0.0)


def test_vision_real_cadence_expiry_skip_and_session_reset(lane_change):
  helper, car, _, _, step = lane_change()
  # 20 Hz consumer, 4 Hz sampler, 100 ms response time. No driver request yet.
  for age in (100, 150, 200, 250):
    step(vision=True, sample_age_ms=age)
    assert not helper.lane_change_available_left
  step(vision=True, paint=None)
  step(vision=True, sample_age_ms=100)
  assert helper.lane_change_available_left
  for age in (150, 200, 250):
    step(vision=True, sample_age_ms=age)
    assert helper.lane_change_available_left
  # A missed producer sample creates a 500 ms SOF gap.
  step(6, vision=True, paint=None)
  assert not helper.lane_change_available_left
  step(vision=True, sample_age_ms=100)
  assert not helper.lane_change_available_left
  step(vision=True, vision_inputs_valid=False)
  step(vision=True)
  assert not helper.lane_change_available_left
  car.leftBlinker = True
  step(2, vision=True)
  assert helper.lane_change_state == STATE.laneChangeStarting


def test_other_vehicle_ignores_pv5_vision_option(lane_change):
  helper, car, _, _, step = lane_change(pv5_oem_lane_check=False)
  car.leftBlinker = True
  step(8, vision=True, paint=None)
  assert helper.lane_change_state == STATE.laneChangeStarting
