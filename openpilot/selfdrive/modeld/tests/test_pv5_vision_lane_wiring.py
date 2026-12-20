"""PC contract for Jetlink lane observations and the separate PV5 sensor gate."""
import ast
import json
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import Mock

import pytest

from openpilot.selfdrive.carrot.xiaoge.jetson_lane import JetsonLaneObservation, MAX_AGE_NS, lane_code, xiaoge_lane_sample
from openpilot.selfdrive.carrot.xiaoge.xiaoge_vision import apply_xiaoge_vision_result, parse_xiaoge_vision_payload


def test_modeld_calls_desire_with_separate_lane_observation_and_pv5_sensor_gate():
  path = Path(__file__).resolve().parents[1] / 'modeld.py'
  tree = ast.parse(path.read_text(encoding='utf-8'))
  calls = [n for n in ast.walk(tree) if isinstance(n, ast.Call)]
  desire = next(c for c in calls if ast.unparse(c.func) == 'DH.update')
  assert {k.arg for k in desire.keywords} == {'indicator_valid', 'indicator_curvature', 'pv5_lane_codes', 'pv5_sensors_valid', 'pv5_atc_valid', 'pv5_bsd_valid', 'pv5_completion_now_ns'}
  assert ast.unparse(next(k.value for k in desire.keywords if k.arg == 'pv5_lane_codes')) == 'pv5_lane_codes'
  sensor_gate = next(k.value for k in desire.keywords if k.arg == 'pv5_sensors_valid')
  if isinstance(sensor_gate, ast.Name):
    sensor_gate = next(n.value for n in ast.walk(tree) if isinstance(n, ast.Assign)
                       and any(ast.unparse(t) == sensor_gate.id for t in n.targets))
  assert {n.id for n in ast.walk(sensor_gate) if isinstance(n, ast.Name)} >= {
    'pv5_sensor_now', 'pv5_lane_change_sensors_valid',
  }
  sensor_clock = next(n.value for n in ast.walk(tree) if isinstance(n, ast.Assign)
                      and any(ast.unparse(t) == 'pv5_sensor_now' for t in n.targets))
  assert ast.unparse(sensor_clock) == 'boot_time_ns() if pv5_lane_source and indicator_valid else 0'
  assignments = [ast.unparse(n.value) for n in ast.walk(tree) if isinstance(n, ast.Assign)
                 and any(ast.unparse(t) == 'pv5_lane_codes' for t in n.targets)]
  assert set(assignments) == {'(-1, -1) if pv5_lane_source else None', 'lane_observer.lane_codes(decision_ns, lane_threshold)'}
  assert ast.unparse(desire.args[0]) == "sm['carState']"
  request = next(c for c in calls if ast.unparse(c.func) == 'lane_observer.request')
  assert ast.unparse(next(k.value for k in request.keywords if k.arg == 'camera_frame')) == 'meta_main.frame_id'
  assert any(ast.unparse(c.func) == 'lane_observer.publish' for c in calls)
  assert not any(isinstance(n, ast.Constant) and n.value in ('Pv5JetsonLaneReview', 'Pv5VisionLaneChange',
                 'Pv5JetsonLaneColorTest') for n in ast.walk(tree))


def route(frame, *, stamp, now, classes=(2, 3), confidence=(.91, .83), threshold=.25, source=None, valid=True):
  observer, client = source or (JetsonLaneObservation(), NS(lane_color_available=True))
  observer.request(client, now, frame, camera_frame=frame, enabled=valid)
  clock_offset = 1_000_000_000
  meta = NS(pv5LaneColorMonoTime=0, pv5LaneInferMs=0., pv5LaneColorLeft=0, pv5LaneColorRight=0,
            pv5LaneConfidenceLeft=0., pv5LaneConfidenceRight=0.)
  observer.publish(meta, now, (stamp, 3, *classes, *confidence, 6.25) if stamp is not None else None, threshold)
  sample = xiaoge_lane_sample(meta, now, now - clock_offset)
  return observer.lane_codes(now, threshold), meta, sample


@pytest.mark.parametrize(('left', 'right', 'expected'), [
  (2, 3, (10, 21)), (4, 1, (20, 11)), (5, 6, (11, 21)), (7, 2, (20, 10)), (0, 3, (-1, 21)),
  (8, 9, (-1, -1)), (10, 1, (-1, 11)), (0, 0, (-1, -1))])
def test_stock_codes_and_per_side_unknown(left, right, expected):
  now = 8_000_000_000
  assert route(1, stamp=now, now=now, classes=(left, right))[0] == expected


def test_threshold():
  now = 8_000_000_000
  assert route(1, stamp=now, now=now, threshold=.9)[0] == (10, -1)


@pytest.mark.parametrize(('pv5', 'expected'), [(True, (10, 25)), (False, (15, 25))])
def test_separate_xiaoge_display_merger_preserves_missing_side_and_bsd(pv5, expected):
  now = 8_000_000_000
  codes, _, sample = route(1, stamp=now, now=now, threshold=.9)
  assert codes == (10, -1)
  stamp = sample['updatedMonoTimeNanos']
  decoded = parse_xiaoge_vision_payload(json.dumps({'version': 1, 'type': 'xiaogeVision',
    'lane': dict(sample, receivedMonoTimeNanos=stamp),
    'blindspot': {'left': False, 'right': False, 'valid': False, 'receivedMonoTimeNanos': 0}}).encode())
  cs = NS(leftLaneLine=15, rightLaneLine=25, leftBlindspot=False, rightBlindspot=True)
  apply_xiaoge_vision_result(cs, decoded, stamp, pv5=pv5)
  assert (cs.leftLaneLine, cs.rightLaneLine) == expected
  assert (cs.leftBlindspot, cs.rightBlindspot) == (False, True)
  assert not apply_xiaoge_vision_result(cs, decoded, stamp + MAX_AGE_NS + 1, pv5=pv5)


def test_sparse_per_side_capture_expiry_and_superseding_markings():
  observer = JetsonLaneObservation()
  source = observer, NS(lane_color_available=True)
  start = 7_000_000_000
  def tick(frame, ms, capture, **kwargs):
    return route(frame, now=start + ms * 1_000_000, stamp=None if capture is None else start + capture * 1_000_000,
                 source=source, **kwargs)[0]

  assert tick(1, 0, 0, classes=(2, 2)) == (10, 10)
  assert tick(2, 50, None) == (10, 10)
  assert tick(3, 100, 50, classes=(1, 0)) == (11, 10)
  assert tick(4, 150, 0, classes=(2, 2)) == (11, 10)
  assert tick(5, 200, 150, classes=(8, 4), confidence=(.9, .1)) == (-1, 10)
  assert tick(6, 250, None) == (-1, 10)
  assert observer.lane_codes(start + MAX_AGE_NS + 1, .25) == (-1, -1)
  assert tick(7, 300, 250, classes=(2, 4)) == (10, 20)
  assert observer.lane_codes(start + 300_000_000, .9) == (10, -1)


def test_sparse_worker_capture_clock_and_peer_replacement():
  observer = JetsonLaneObservation()
  first = NS(lane_color_available=True)
  second = NS(lane_color_available=True)
  start = 8_000_000_000
  for frame in range(7):
    now = start + frame * 50_000_000
    _, meta, sample = route(frame, stamp=start, now=now, source=(observer, first))
    if frame <= 5:
      assert sample['updatedMonoTimeNanos'] == start - 1_000_000_000
      assert meta.pv5LaneInferMs == 6.25
    else:
      assert sample is None
  assert route(7, stamp=start + 340_000_000, now=start + 350_000_000, source=(observer, second))[2] is None
  assert route(8, stamp=start + 350_000_000, now=start + 400_000_000, source=(observer, second))[0] == (10, 21)


@pytest.mark.parametrize('reason', ['off', 'no-capability', 'skipped', 'future', 'backwards', 'single-side'])
def test_source_faults_produce_no_sample(reason):
  observer = JetsonLaneObservation()
  peer = NS(lane_color_available=True)
  start = 9_000_000_000
  observer.request(peer, start, 1, camera_frame=100, enabled=True)
  observer.publish(NS(), start, (start, 3, 2, 3, .96, .94, 7.), .25)
  peer.lane_color_available = reason != 'no-capability'
  stamp = start + 1
  sof = start - 1 if reason == 'backwards' else start + 50_000_000
  observer.request(peer, sof, 3 if reason == 'skipped' else 2, camera_frame=101, enabled=reason != 'off')
  meta = Mock()
  meta.pv5LaneColorMonoTime = 0
  observer.publish(meta, sof + 1, (sof+2 if reason == 'future' else stamp, 1 if reason == 'single-side' else 3,
                                   2, 3, .96, .94, 7.), .25)
  assert meta.pv5LaneColorMonoTime == 0
  if reason in ('off', 'no-capability', 'skipped', 'backwards'):
    assert observer.lane_codes(sof + 1, .25) == (-1, -1)
  assert lane_code(True) == -1


@pytest.mark.parametrize(('old', 'new'), [(13, 13), (13, 0), (13, 15), (0xffffffff, 0)])
def test_camera_sequence_break_clears_old_result_on_continuous_model_loop(old, new):
  observer = JetsonLaneObservation()
  peer = NS(lane_color_available=True)
  start = 8_000_000_000
  now = start + 50_000_000
  observer.request(peer, start, 1, camera_frame=old, enabled=True)
  result = (start, 3, 2, 2, .95, .95, 7.)
  observer.publish(NS(), start, result, .25)
  assert observer.lane_codes(start, .25) == (10, 10)
  observer.request(peer, now, 2, camera_frame=new, enabled=True)
  observer.publish(NS(), now, result, .25)
  assert observer.lane_codes(now, .25) == (-1, -1)
  observer.publish(NS(), now, (now, *result[1:]), .25)
  assert observer.lane_codes(now, .25) == (10, 10)
