"""Exercise modeld's production request, publication and DesireHelper arguments with PC sensor fixtures."""
import ast
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import Mock

import pytest

from openpilot.selfdrive.controls.lib.desire_lib.pv5_lane_review import Pv5LaneColorObservation


@pytest.fixture
def lane_frame():
  path = Path(__file__).resolve().parents[1] / 'modeld.py'
  main = next(n for n in ast.parse(path.read_text(encoding='utf-8')).body if isinstance(n, ast.FunctionDef) and n.name == 'main')
  loop = next(n for n in ast.walk(main) if isinstance(n, ast.While) and any(ast.unparse(stmt).startswith('inference_started =') for stmt in n.body))
  publish = next(n for n in loop.body if isinstance(n, ast.If) and ast.unparse(n.test) == 'model_output is not None')

  def statements(body, first, last):
    start = next(i for i, n in enumerate(body) if ast.unparse(n).startswith(first))
    stop = next(i for i, n in enumerate(body) if i > start and ast.unparse(n).startswith(last))
    return compile(ast.Module(body=body[start:stop], type_ignores=[]), str(path), 'exec')

  request = statements(loop.body, 'lane_inputs_valid =', 'mt1 =')
  decide = statements(publish.body, 'review =', 'if lane_review_enabled')
  cs = NS(canValid=True, canTimeout=False, leftBlinker=False, rightBlinker=False, pv5OemBlindspotValid=True)
  sm = type('Messages', (dict,), {})(carState=cs, carControl=NS(latActive=True, actuators=NS(curvature=0)),
      radarState=NS(radarErrors=NS(canError=False, radarFault=False, wrongConfig=False, radarUnavailableTemporary=False)),
      liveCalibration=NS(calStatus=1), carrotMan=NS())
  sm.valid, sm.alive = dict.fromkeys(sm, True), dict.fromkeys(sm, True)
  client = type('Client', (), {'lane_color_available': True, 'lane_review_available': True})
  model = NS(client=client(), active=True, lane_review_request=None)
  meta = NS()
  helper = NS(pv5_lane_review=NS(request_direction=0), update=Mock())
  env = dict(model=model, DH=helper, sm=sm, log=NS(LiveCalibrationData=NS(Status=NS(calibrated=1))),
             lane_change_prob=0., modelv2_send=NS(modelV2=NS(meta=meta), valid=True),
             live_calib_seen=True, prepare_only=False, lane_review_supported=True, lane_review_enabled=False,
             lane_color_test=False, lane_color=Pv5LaneColorObservation(), vision_lane_session=None, vision_lane_valid_from=0,
             indicator_valid=True, vision_lane_change_enabled=True)

  def run(frame, *, sample=True, age=None, wide_age_ns=0, replace_client=False, active=True, color_capable=True, **flags):
    sof = 10_000_000_000 + frame * 50_000_000
    now = sof * 1e-9 + .02
    sm.recv_time = {k: now - (age or {}).get(k, 0) for k in sm}
    if replace_client:
      model.client = client()
    model.active = active
    model.client.lane_color_available = color_capable
    env.update(frame=frame, boot_time_ns=lambda: sof + 20_000_000, meta_main=NS(timestamp_sof=sof),
               meta_extra=NS(timestamp_sof=sof - wide_age_ns), indicator_now=now, inference_started=now, **flags)
    exec(request, env)
    side = model.lane_review_request[0] if model.lane_review_request else 0
    env['model_output'] = {'_pv5_color_review': (sof, side, 2, 4, .95, .97, 10.)} if sample and side else {}
    exec(decide, env)
    args = helper.update.call_args.kwargs
    return side, args['vision_inputs_valid'], args['vision_lane_result']

  return run


def test_bilateral_and_test_switch_are_independent(lane_frame):
  assert lane_frame(1, vision_lane_change_enabled=False) == (0, False, None)
  assert lane_frame(2, lane_color_test=True) == (3, False, None)
  assert lane_frame(3, vision_lane_change_enabled=True, lane_color_test=False) == (3, False, None)
  side, valid, result = lane_frame(4)
  assert (side, valid, result[1:]) == (3, True, (3, 2, 4, .95, .97, 10.))
  assert lane_frame(5, vision_lane_change_enabled=False) == (0, False, None)
  assert lane_frame(6, vision_lane_change_enabled=True, lane_review_supported=False) == (0, False, None)


def test_auxiliary_expiry_does_not_reset_healthy_session(lane_frame):
  lane_frame(1)
  _, valid, sample = lane_frame(2)
  assert valid
  for frame in range(3, 7):
    assert lane_frame(frame, sample=False) == (3, True, sample)
  assert lane_frame(7, sample=False) == (3, True, None)
  _, valid, resumed = lane_frame(8)
  assert valid and resumed[0] > sample[0]


@pytest.mark.parametrize('flags', [{'color_capable': False}, {'active': False}, {'lane_review_supported': False}])
def test_unavailable_peer_never_supplies_lane_change_evidence(lane_frame, flags):
  for frame in range(1, 4):
    assert lane_frame(frame, **flags)[1:] == (False, None)


@pytest.mark.parametrize('fault', ['radarState', 'carState', 'carControl', 'wide_camera', 'reconnect', 'skipped_loop'])
def test_hard_faults_reset_vision_history(lane_frame, fault):
  lane_frame(1)
  assert lane_frame(2)[1] is True
  frame = 4 if fault == 'skipped_loop' else 3
  age = {fault: .26} if fault in ('radarState', 'carState', 'carControl') else {}
  assert lane_frame(frame, sample=False, age=age, wide_age_ns=300_000_000 if fault == 'wide_camera' else 0,
                    replace_client=fault == 'reconnect')[1:] == (False, None)
  # Old cached SOF must never enter a newly rearmed admission session.
  assert lane_frame(frame + 1, sample=False)[2] is None
  assert lane_frame(frame + 2, sample=False)[1:] == (True, None)
