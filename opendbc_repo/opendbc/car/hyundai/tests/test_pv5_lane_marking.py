from opendbc.car import structs


TICK = 1_000_000_000


def test_retired_pv5_lane_marking_remains_readable_in_old_logs():
  state = structs.CarState()
  assert state.pv5LaneMarking.monoTime == 0
  assert state.pv5LaneMarking.leftType == state.pv5LaneMarking.rightType == -1
  assert state.pv5LaneMarking.cameraMonoTime == 0
  assert state.pv5LaneMarking.leftCameraCode == state.pv5LaneMarking.rightCameraCode == -1
  state.pv5LaneMarking.monoTime = TICK
  state.pv5LaneMarking.leftType = 0
  state.pv5LaneMarking.rightType = 5
  with structs.CarState.from_bytes(state.to_bytes()) as decoded:
    assert (decoded.pv5LaneMarking.monoTime, decoded.pv5LaneMarking.leftType,
            decoded.pv5LaneMarking.rightType) == (TICK, 0, 5)
