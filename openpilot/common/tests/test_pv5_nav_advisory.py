from types import SimpleNamespace as NS

import pytest

from openpilot.common.pv5_nav_advisory import (
  RoadEdgeEstimateStability, advisory_text, pv5_nav_advisory, pv5_turn_display_label,
)
from openpilot.selfdrive.carrot.pv5_stock_guidance import _ENTRY_RIGHT, _EXIT_RIGHT, _SLIGHT_LEFT, _TURNS


def car(**changes):
  values = dict(
    canValid=True, canTimeout=False, leftBlinker=False, rightBlinker=False,
    pv5VehicleMapLaneCountValid=True, pv5VehicleMapLaneCountCode=4,
    pv5VehicleMapLaneCountMonoTime=10_000_000_000,
    pv5VehicleTbtValid=True, pv5VehicleTbtTurnInfo=2, pv5VehicleTbtIcon=0,
    pv5VehicleTbtDistanceM=400., pv5VehicleTbtMonoTime=10_000_000_000,
  )
  values.update(changes)
  return NS(**values)


def model(**changes):
  line = lambda y: NS(x=tuple(float(i) for i in range(12)), y=(float(y),) * 12)
  values = dict(
    laneLineProbs=(.2, .9, .9, .2),
    laneLines=(line(-4.0), line(-1.5), line(1.5), line(4.0)),
    roadEdgeStds=(.2, .8), roadEdges=(line(-2.3), line(4.5)),
    meta=NS(distanceToRoadEdgeLeft=.9, distanceToRoadEdgeRight=3.5,
            laneChangeDirection='none', laneChangeState='off'),
  )
  values.update(changes)
  return NS(**values)


def sample(car_state=None, md=None, now=10_000_000_000, stamp=1_000_000_000, stability=None, is_real_pv5=True):
  return pv5_nav_advisory(car_state or car(), md or model(), now, is_real_pv5=is_real_pv5, car_fresh=True,
                          model_fresh=True, model_stamp_ns=stamp, edge_stability=stability)


@pytest.mark.parametrize('code, expected', [(1, '좌회전'), (2, '우회전'), (3, '좌측 분기'), (4, '우측 분기'),
                                            (6, '요금소'), (7, '유턴'), (8, '목적지'), (9, '직진')])
def test_turn_display_uses_pv5_stock_mapping(code, expected):
  assert pv5_turn_display_label(code, 0) == expected


def test_shared_turn_labels_match_authoritative_stock_decoder():
  for code, turn in _TURNS.items():
    assert pv5_turn_display_label(code, 0) == turn[2]
  assert pv5_turn_display_label(1, 0x47) == _SLIGHT_LEFT[2]
  assert pv5_turn_display_label(2, 0x11) == _EXIT_RIGHT[2]
  assert pv5_turn_display_label(2, 0xA1) == _ENTRY_RIGHT[2]


def test_turn_display_applies_stock_icon_exceptions():
  assert pv5_turn_display_label(1, 0x47) == '좌측 방향'
  assert pv5_turn_display_label(2, 0x11) == '우측 출구'
  assert pv5_turn_display_label(2, 0xA1) == '고속도로 진입'


def test_map_count_and_turn_are_independent_of_route_and_use_original_can_age():
  now = 20_000_000_000
  state = car(pv5VehicleMapLaneCountMonoTime=10_000_000_000,
              pv5VehicleTbtMonoTime=17_000_000_000, pv5VehicleTbtTurnInfo=2,
              pv5VehicleTbtIcon=0x11)
  result = sample(state, now=now)
  assert result.map_lane_count == 4
  assert result.turn_label == '우측 출구'
  assert result.turn_distance_m == 400
  assert advisory_text(result) == '지도상 4차로  ·  우측 출구 400 m'
  assert sample(state, now=20_000_000_001).map_lane_count is None
  assert sample(state, now=20_000_000_001).turn_label is None


@pytest.mark.parametrize('code', [0, 8, 10, 11, 12, 14, 15])
def test_unsupported_map_codes_are_not_presented_as_lane_counts(code):
  assert sample(car(pv5VehicleMapLaneCountCode=code)).map_lane_count is None


def test_other_car_and_invalid_can_do_not_show_raw_oem_fields():
  assert sample(car(), is_real_pv5=False).map_lane_count is None
  assert sample(car(canValid=False)).turn_label is None
  assert sample(car(canTimeout=True)).map_lane_count is None


def test_edge_hint_requires_distinct_recent_frames_one_side_and_stability():
  stability = RoadEdgeEstimateStability()
  base = 30_000_000_000
  state = car(pv5VehicleTbtValid=False)
  result = None
  for index in range(5):
    result = sample(state, now=base + index * 125_000_000,
                    stamp=base + index * 125_000_000, stability=stability)
  assert result.road_edge_side == 'left'
  assert '왼쪽 도로 경계 추정' in advisory_text(result)
  assert '오른쪽 도로 경계' not in advisory_text(result)
  assert '0.9' not in advisory_text(result)


def test_repeated_ui_ticks_do_not_count_as_new_model_frames():
  stability = RoadEdgeEstimateStability()
  state = car(pv5VehicleTbtValid=False)
  base = 40_000_000_000
  for index in range(20):
    result = sample(state, now=base + index * 50_000_000, stamp=base, stability=stability)
  assert result.road_edge_side is None


def test_edge_hint_suppresses_signals_maneuvers_weak_models_and_both_edges():
  stability = RoadEdgeEstimateStability()
  base = 50_000_000_000
  signaled = car(leftBlinker=True, pv5VehicleTbtValid=False)
  result = sample(signaled, now=base, stamp=base, stability=stability)
  assert result.road_edge_side is None
  turning = car(pv5VehicleTbtValid=True, pv5VehicleTbtMonoTime=base, pv5VehicleTbtTurnInfo=1,
                pv5VehicleTbtIcon=0, pv5VehicleTbtDistanceM=250)
  result = sample(turning, now=base, stamp=base, stability=stability)
  assert result.road_edge_side is None
  weak = model(laneLineProbs=(.2, .69, .9, .2))
  result = sample(car(pv5VehicleTbtValid=False), md=weak, now=base, stamp=base, stability=stability)
  assert result.road_edge_side is None
  both_edges = model(roadEdgeStds=(.2, .2), roadEdges=(NS(x=(0.,)*12, y=(-2.3,)*12), NS(x=(0.,)*12, y=(2.3,)*12)), meta=NS(distanceToRoadEdgeLeft=.9, distanceToRoadEdgeRight=.9,
                                                    laneChangeDirection='none', laneChangeState='off'))
  result = sample(car(pv5VehicleTbtValid=False), md=both_edges, now=base, stamp=base, stability=stability)
  assert result.road_edge_side is None
  adjacent = model(laneLineProbs=(.7, .9, .9, .2))
  result = sample(car(pv5VehicleTbtValid=False), md=adjacent, now=base + 125_000_000,
                  stamp=base + 125_000_000, stability=stability)
  assert result.road_edge_side is None
  outside = model(roadEdges=(NS(x=(0.,)*12, y=(-3.2,)*12), NS(x=(0.,)*12, y=(4.5,)*12)))
  result = sample(car(pv5VehicleTbtValid=False), md=outside, now=base + 250_000_000,
                  stamp=base + 250_000_000, stability=stability)
  assert result.road_edge_side is None


def test_stale_model_resets_edge_stability():
  stability = RoadEdgeEstimateStability()
  base = 60_000_000_000
  state = car(pv5VehicleTbtValid=False)
  for index in range(5):
    result = sample(state, now=base + index * 125_000_000,
                    stamp=base + index * 125_000_000, stability=stability)
  assert result.road_edge_side == 'left'
  stale_now = base + 900_000_000
  pv5_nav_advisory(state, model(), stale_now, is_real_pv5=True, car_fresh=True,
                   model_fresh=False, model_stamp_ns=base + 500_000_000, edge_stability=stability)
  fresh = sample(state, now=stale_now + 10_000_000, stamp=stale_now + 10_000_000, stability=stability)
  assert fresh.road_edge_side is None


def test_missing_confidence_arrays_hide_edge_without_raising():
  md = NS(laneLines=(), roadEdges=(), meta=NS(distanceToRoadEdgeLeft=.5, distanceToRoadEdgeRight=.5,
                                                laneChangeDirection='none', laneChangeState='off'))
  result = sample(car(pv5VehicleTbtValid=False), md=md, stability=RoadEdgeEstimateStability())
  assert result.left_lane_probability is None and result.right_lane_probability is None


def tracking_model(lane, total):
  def line(y):
    return NS(x=tuple(float(i) for i in range(12)), y=(y,) * 12)

  return model(
    laneLineProbs=(.9 if lane > 1 else .1, .95, .95, .9 if lane < total else .1),
    laneLineStds=(.12,) * 4,
    laneLines=tuple(line(y) for y in (-5.25, -1.75, 1.75, 5.25)),
    roadEdges=(line(-2.25 - (lane - 1) * 3.5), line(2.25 + (total - lane) * 3.5)),
    roadEdgeStds=(.2, .2),
  )


def tracking_sample(history, tick, lane=2, total=4, *, md=None, stamp=None, **changes):
  now = 10_000_000_000 + tick * 125_000_000
  fields = dict(gearShifter="drive", vEgo=16., pv5VehicleTbtValid=False,
                pv5VehicleMapLaneCountCode=total, pv5VehicleMapLaneCountMonoTime=now,
                pv5CameraLineCountCandidate=3 if lane in (1, total) else 4, pv5CameraLineCountMonoTime=now)
  fields.update(changes)
  return sample(car(**fields), md or tracking_model(lane, total), now, now if stamp is None else stamp, history)


@pytest.mark.parametrize("lane,total", [(1, 2), (2, 2), (2, 3), (2, 4), (3, 4), (4, 4), (6, 7)])
def test_lane_tracking_needs_stable_independent_evidence(lane, total):
  history = RoadEdgeEstimateStability()
  for tick in range(6):
    assert tracking_sample(history, tick, lane, total).estimated_lane is None
  confirmed = tracking_sample(history, 6, lane, total)
  assert confirmed.estimated_lane == lane
  assert advisory_text(confirmed) == f"현재 {lane}차로 추정 · 전체 {total}차로"


def test_long_advisory_prioritizes_the_turn_and_distance():
  history = RoadEdgeEstimateStability()
  for tick in range(7):
    result = tracking_sample(history, tick, pv5VehicleTbtValid=True, pv5VehicleTbtIcon=0x11, pv5VehicleTbtDistanceM=400.,
                             pv5VehicleTbtMonoTime=10_000_000_000 + tick * 125_000_000)
  assert advisory_text(result) == "우측 출구 400 m  ·  현재 2차로 추정 · 전체 4차로"


@pytest.mark.parametrize("changes", [
  dict(pv5CameraLineCountCandidate=3), dict(pv5CameraLineCountCandidate=6),
  dict(pv5CameraLineCountMonoTime=0), dict(pv5CameraLineCountMonoTime=10_724_999_999),
  dict(pv5CameraLineCountMonoTime=10_875_000_001), dict(pv5VehicleMapLaneCountMonoTime=9_874_999_999),
  dict(pv5VehicleMapLaneCountCode=3), dict(leftBlinker=True), dict(rightBlinker=True),
  dict(canValid=False), dict(canTimeout=True), dict(gearShifter="reverse"), dict(vEgo=7.99),
  dict(pv5VehicleTbtValid=True, pv5VehicleTbtDistanceM=70., pv5VehicleTbtMonoTime=10_875_000_000),
])
def test_lane_tracking_resets_on_mismatch_or_loss(changes):
  history = RoadEdgeEstimateStability()
  for tick in range(7):
    result = tracking_sample(history, tick)
  assert result.estimated_lane == 2
  assert tracking_sample(history, 7, **changes).estimated_lane is None
  assert tracking_sample(history, 8).estimated_lane is None


def test_lane_tracking_reacquires_after_change_and_rejects_repeated_model():
  history = RoadEdgeEstimateStability()
  for tick in range(9):
    assert tracking_sample(history, tick, stamp=10_000_000_000).estimated_lane is None
  for tick in range(9, 16):
    result = tracking_sample(history, tick)
  assert result.estimated_lane == 2
  moving = tracking_model(2, 4)
  moving.meta.laneChangeState = 'laneChangeStarting'
  assert tracking_sample(history, 16, md=moving).estimated_lane is None
  for tick in range(17, 23):
    assert tracking_sample(history, tick, lane=3).estimated_lane is None
  assert tracking_sample(history, 23, lane=3).estimated_lane == 3
  assert tracking_sample(history, 24, lane=3, stamp=1).estimated_lane is None


def test_two_lane_map_without_reliable_opposite_edge_is_ambiguous():
  history = RoadEdgeEstimateStability()
  md = tracking_model(2, 2)
  md.roadEdgeStds = (.66, .25)
  for tick in range(12):
    assert tracking_sample(history, tick, 2, 2, md=md).estimated_lane is None


@pytest.mark.parametrize("bad", [dict(laneLineStds=()), dict(roadEdgeStds=(.2, float('nan'))),
                                dict(roadEdges=()), dict(laneLines=()), dict(laneLineProbs=(.9, .2, .9, .8))])
def test_incomplete_or_weak_tracking_inputs_keep_map_only(bad):
  history = RoadEdgeEstimateStability()
  md = tracking_model(2, 4)
  for name, value in bad.items():
    setattr(md, name, value)
  for tick in range(9):
    result = tracking_sample(history, tick, md=md)
    assert advisory_text(result) == "지도상 4차로"
  assert result.road_edge_side is None
