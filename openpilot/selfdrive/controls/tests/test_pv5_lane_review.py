from types import SimpleNamespace

import pytest

from openpilot.selfdrive.controls.lib.desire_lib.pv5_lane_review import Pv5LaneColorObservation, Pv5LaneReview


@pytest.mark.parametrize("enabled,test", [(False, False), (True, False), (False, True), (True, True)])
@pytest.mark.parametrize("signal", [0, 1, 2, 3])
def test_color_observer_triggers_on_single_blinker_or_bilateral_test_without_oem_loss(enabled, test, signal):
  color = Pv5LaneColorObservation()
  cs = SimpleNamespace(canValid=True, canTimeout=False, leftBlinker=bool(signal & 1), rightBlinker=bool(signal & 2))
  side = 3 if test else signal if enabled and signal in (1, 2) else 0
  sof = 10_000_000_000
  assert color.request(cs, sof, valid=True, enabled=enabled, test=test) == ((side, sof) if side else None)
  assert color.request(cs, sof + 1, valid=False, enabled=enabled, test=test) is None
  for cs.canValid, cs.canTimeout in ((False, False), (True, True)):
    assert color.request(cs, sof + 2, valid=True, enabled=enabled, test=test) is None


def test_color_cache_uses_original_time_and_clears_on_test_signal_fault_and_reversal():
  color = Pv5LaneColorObservation()
  cs = SimpleNamespace(canValid=True, canTimeout=False, leftBlinker=True, rightBlinker=False)
  sof = 10_000_000_000
  color.request(cs, sof, valid=True, enabled=False, test=True)
  result = (sof, 3, 2, 4, .91, .88, 13.75)
  meta = SimpleNamespace()
  assert color.publish(meta, sof + 100_000_000, result, review_side=1) == (sof, 1, 3, .91)
  assert (meta.pv5LaneColorLeft, meta.pv5LaneColorRight, meta.pv5LaneInferMs, meta.pv5LaneColorTest,
          meta.pv5LaneColorMonoTime) == (2, 4, 13.75, True, sof)
  color.request(cs, sof + 200_000_000, valid=True, enabled=False, test=True)
  assert color.publish(meta, sof + 250_000_000, None, review_side=2) == (sof, 2, 5, .88)
  fresh_meta = SimpleNamespace()
  assert color.publish(fresh_meta, sof + 250_000_001, None) is None
  assert vars(fresh_meta) == {}
  later = sof + 300_000_000
  color.request(cs, later, valid=True, enabled=True, test=False)
  assert color.publish(fresh_meta, later, (later, 3, 4, 2, .9, .9, 12)) is None
  assert vars(fresh_meta) == {}
  color.publish(fresh_meta, later, (later, 1, 4, 2, .9, .9, 12))
  assert (fresh_meta.pv5LaneColorLeft, fresh_meta.pv5LaneColorRight, fresh_meta.pv5LaneColorTest) == (4, 0, False)
  cs.leftBlinker, cs.rightBlinker = False, True
  color.request(cs, later + 1, valid=True, enabled=True, test=False)
  assert color.result is None
  color.publish(SimpleNamespace(), later + 2, (later, 2, 1, 2, .9, .9, 12))
  assert color.result is None
  color.publish(SimpleNamespace(), later + 2, (later + 1, 2, 1, 2, .9, .9, 12))
  assert color.result is not None
  color.request(cs, later + 3, valid=False, enabled=True, test=False)
  assert color.result is None


@pytest.mark.parametrize("left,right,conf,ms,age", [
  (11, 2, .9, 4, 0), (1, -1, .9, 4, 0), (1, 2, float('nan'), 4, 0),
  (1, 2, .9, float('nan'), 0), (1, 2, .9, float('inf'), 0), (1, 2, .9, -1, 0),
  (1, 2, .9, 0, 0), (1, 2, .9, 301, 0),
  (1, 2, .9, 25, -1), (1, 2, .9, 25, 250_000_001),
])
def test_invalid_color_reply_does_not_publish(left, right, conf, ms, age):
  color = Pv5LaneColorObservation()
  cs = SimpleNamespace(canValid=True, canTimeout=False, leftBlinker=False, rightBlinker=False)
  sof = 10_000_000_000
  color.request(cs, sof, valid=True, enabled=False, test=True)
  meta = SimpleNamespace()
  color.publish(meta, sof + age, (sof, 3, left, right, conf, .9, ms))
  assert vars(meta) == {}


def test_modelv2_roundtrip_for_empty_and_fresh_color_results():
  from openpilot.cereal import log
  color = Pv5LaneColorObservation()
  cs = SimpleNamespace(canValid=True, canTimeout=False, leftBlinker=False, rightBlinker=False)
  sof = 10_000_000_000
  color.request(cs, sof, valid=True, enabled=False, test=True)
  for result, expected in [
    (None, (0, 0, 0., False, 0)),
    ((sof, 3, 7, 1, .90, .85, 3.25), (7, 1, 3.25, True, sof)),
  ]:
    model = log.ModelDataV2.new_message()
    color.publish(model.meta, sof + 1, result)
    with log.ModelDataV2.from_bytes(model.to_bytes()) as decoded:
      meta = decoded.meta
      assert (meta.pv5LaneColorLeft, meta.pv5LaneColorRight, meta.pv5LaneInferMs, meta.pv5LaneColorTest,
              meta.pv5LaneColorMonoTime) == expected


class ReviewTimeline:
  def __init__(self, side):
    self.observer = Pv5LaneReview()
    self.side = side
    self.now = 10_000_000_000
    self.boot_offset = 1_000_000_000
    self.marking = SimpleNamespace(cameraMonoTime=0, leftCameraCode=0, rightCameraCode=0)
    self.carstate = SimpleNamespace(canValid=True, canTimeout=False, leftBlinker=False,
                                    rightBlinker=False, pv5LaneMarking=self.marking)

  def sample(self, code, *, signal=True, elapsed=50, oem_age=0,
             target_clear=True, valid=True, kind=None, confidence=0.95, sof=None, result_side=None):
    self.now += elapsed * 1_000_000
    boot_ns = self.now + self.boot_offset
    self.marking.cameraMonoTime = boot_ns - oem_age * 1_000_000
    field = "leftCameraCode" if self.side == 1 else "rightCameraCode"
    setattr(self.marking, field, code)
    direction = self.side if signal else 0
    self.carstate.leftBlinker = direction == 1
    self.carstate.rightBlinker = direction == 2
    visual = None if kind is None else (
      self.now - 10_000_000 if sof is None else sof,
      self.side if result_side is None else result_side, kind, confidence,
    )
    self.observer.update(self.carstate, now_ns=self.now, boot_ns=boot_ns, inputs_valid=valid,
                         driver_direction=direction, target_clear=target_clear, visual=visual)
    return self.observer.request_direction, self.observer.decision


@pytest.mark.parametrize("marking", range(1, 11))
def test_color_results_log_exact_class_and_only_single_white_dash_corroborates(marking):
  timeline = ReviewTimeline(2)
  timeline.sample(8, signal=False)
  timeline.sample(1)
  kind = marking + 1
  timeline.sample(1, kind=kind)
  assert timeline.observer.marking_class == marking
  request, decision = timeline.sample(1, kind=kind)
  if marking == 2:
    assert (request, decision) == (2, "visualDashed")
  else:
    assert request == 0
    assert decision == ("visualSolid" if marking in (1, 3, 5, 6, 8) else "visualOtherMarking")
  timeline.sample(1, elapsed=220)
  timeline.sample(1, elapsed=100)
  assert timeline.observer.marking_class == 0


@pytest.mark.parametrize("side", [1, 2])
@pytest.mark.parametrize("invisible", [0, 1])
def test_camera_loss_requests_only_the_driver_side_then_requires_two_distinct_visual_observations(side, invisible):
  timeline = ReviewTimeline(side)
  assert timeline.sample(8, signal=False) == (0, "idle")
  assert timeline.sample(8) == (0, "waitingForOemLoss")
  assert timeline.sample(invisible) == (side, "waitingForVisual")
  assert timeline.sample(invisible, kind=0) == (side, "waitingForVisual")
  first = timeline.now - 10_000_000
  assert timeline.sample(invisible, kind=0, sof=first) == (side, "waitingForVisual")
  assert timeline.sample(invisible, kind=0) == (side, "visualDashed")
  assert timeline.sample(8) == (0, "waitingForOemLoss")


@pytest.mark.parametrize("pre_edge", [-1, 0, 1, 2, 4, 5])
def test_only_original_dash_before_signal_can_arm_review(pre_edge):
  timeline = ReviewTimeline(1)
  assert timeline.sample(pre_edge, signal=False) == (0, "idle")
  assert timeline.sample(8) == (0, "idle")
  assert timeline.sample(0) == (0, "idle")


@pytest.mark.parametrize("code,kwargs", [
  (2, {}), (4, {}), (5, {}), (-1, {}), (0, {"oem_age": 251}),
  (0, {"oem_age": -1}), (0, {"oem_age": 50}), (0, {"target_clear": False}),
  (0, {"valid": False}), (0, {"elapsed": 251}),
])
def test_stale_missing_contradictory_or_ineligible_edge_retires_episode(code, kwargs):
  timeline = ReviewTimeline(1)
  timeline.sample(8, signal=False)
  assert timeline.sample(code, **kwargs) == (0, "idle")
  assert timeline.sample(0, kind=0) == (0, "idle")


@pytest.mark.parametrize("lane_type,display_code", [(1, -1), (4, -1), (-1, 11), (0, 20), (5, 35)])
def test_fresh_other_oem_evidence_blocks_loss_even_when_camera_packet_is_hidden(lane_type, display_code):
  timeline = ReviewTimeline(2)
  timeline.sample(8, signal=False)
  timeline.marking.rightType = lane_type
  timeline.marking.rightDisplayCode = display_code
  timeline.marking.monoTime = timeline.now + timeline.boot_offset
  timeline.marking.displayMonoTime = timeline.now
  assert timeline.sample(1) == (0, "idle")


def test_visual_unknown_age_wrong_side_and_low_confidence_cannot_complete_dash():
  timeline = ReviewTimeline(1)
  timeline.sample(8, signal=False)
  timeline.sample(1)
  assert timeline.sample(1, kind=0) == (1, "waitingForVisual")
  assert timeline.sample(1, kind=-1) == (1, "visualUnknown")
  assert timeline.sample(1, kind=0, result_side=2) == (1, "visualUnknown")
  assert timeline.sample(1, kind=0, confidence=0.84) == (1, "visualUnknown")
  assert timeline.sample(1, kind=0) == (1, "waitingForVisual")
  assert timeline.sample(1, kind=0, sof=timeline.now - 210_000_000) == (1, "waitingForVisual")
  assert timeline.sample(1, kind=0) == (1, "visualDashed")
  for _ in range(5):
    timeline.sample(1)
  assert timeline.sample(1) == (1, "waitingForVisual")


def test_visual_solid_retires_review_until_blinker_dark_and_a_new_oem_dash():
  timeline = ReviewTimeline(1)
  timeline.sample(8, signal=False)
  timeline.sample(0)
  assert timeline.sample(0, kind=1) == (0, "visualSolid")
  assert timeline.sample(0, kind=0) == (0, "visualSolid")
  assert timeline.sample(0, signal=False) == (0, "idle")
  assert timeline.sample(0) == (0, "idle")
  timeline.sample(8, signal=False)
  assert timeline.sample(0) == (1, "waitingForVisual")


def test_rapid_direction_change_and_input_invalidation_drop_the_pre_edge_snapshot():
  timeline = ReviewTimeline(1)
  timeline.sample(8, signal=False)
  timeline.sample(0)
  timeline.side = 2
  assert timeline.sample(0, kind=0) == (0, "idle")
  timeline.sample(8, signal=False)
  timeline.sample(8, signal=False, valid=False)
  assert timeline.sample(0) == (0, "idle")


def test_same_signal_episode_expires_even_with_current_valid_oem_absence():
  timeline = ReviewTimeline(1)
  timeline.sample(8, signal=False)
  timeline.sample(1)
  for _ in range(5):
    assert timeline.sample(1, elapsed=200) == (1, "waitingForVisual")
  assert timeline.sample(1) == (0, "idle")


@pytest.mark.parametrize("interval,expected", [(250, "visualDashed"), (350, "visualDashed"), (450, "waitingForVisual")])
def test_jetson_sampling_cadence_and_reply_latency_are_distinct_from_result_age(interval, expected):
  timeline = ReviewTimeline(1)
  timeline.sample(8, signal=False)
  timeline.sample(1)
  first_sof = timeline.now + 50_000_000
  assert timeline.sample(1, elapsed=150, kind=0, sof=first_sof) == (1, "waitingForVisual")
  assert timeline.sample(1, elapsed=200) == (1, "waitingForVisual")
  second_sof = first_sof + interval * 1_000_000
  assert timeline.sample(1, elapsed=interval - 200, kind=0, sof=second_sof) == (1, expected)
  timeline.sample(1, elapsed=100)
  assert timeline.sample(1, elapsed=51) == (1, "waitingForVisual")
