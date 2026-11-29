import pytest

from openpilot.selfdrive.controls.tests.test_pv5_oem_lane_change import STATE, lane_change  # noqa: F401


@pytest.mark.parametrize("start_vision", [False, True])
@pytest.mark.parametrize("side", ["left", "right"])
def test_policy_change_requires_new_request(lane_change, start_vision, side):  # noqa: F811
  helper, car, _, _, step = lane_change(0)
  lamp = f"{side}Blinker"
  camera = f"{side}CameraCode"
  helper.laneChangeDelay = 1.0
  setattr(car.pv5LaneMarking, camera, 0)
  setattr(car, lamp, True)
  step(3, vision=start_vision, paint=None)
  assert helper.lane_change_state == STATE.preLaneChange

  # Both policies now see a clear dashed boundary. Switching cannot use the
  # previous request, even after the delay expires or the stalk is pressed again.
  setattr(car.pv5LaneMarking, camera, 8)
  step(30, vision=not start_vision, review_inputs_valid=True)
  assert helper.lane_change_state == STATE.off
  setattr(car, lamp, False)
  car.blinkerLever = 2
  step(vision=not start_vision, review_inputs_valid=True)
  setattr(car, lamp, True)
  step(2, vision=not start_vision, review_inputs_valid=True)
  assert helper.lane_change_state == STATE.off

  setattr(car, lamp, False)
  car.blinkerLever = 0
  step(vision=not start_vision, review_inputs_valid=True)
  setattr(car, lamp, True)
  step(3, vision=not start_vision, review_inputs_valid=True)
  assert helper.lane_change_state == STATE.preLaneChange
  step(24, vision=not start_vision, review_inputs_valid=True)
  assert helper.lane_change_state == STATE.laneChangeStarting


@pytest.mark.parametrize("start_vision", [False, True])
def test_policy_switch_keeps_committed_change_but_discards_queued_request(lane_change, start_vision):  # noqa: F811
  helper, car, _, _, step = lane_change(0)
  car.leftBlinker = True
  step(8, vision=start_vision, review_inputs_valid=True)
  assert helper.lane_change_state == STATE.laneChangeStarting
  helper.queued_lane_change = 1
  step(vision=not start_vision, review_inputs_valid=True)
  assert helper.lane_change_state == STATE.laneChangeStarting
  assert helper.queued_lane_change == 0
  step(50, lane_change_prob=0.0, vision=not start_vision, review_inputs_valid=True)
  assert helper.lane_change_state == STATE.off
