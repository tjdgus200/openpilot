"""Voice requests through the full production cruise helper, with no vehicle IO."""
import sys
import time

import pytest

from openpilot.selfdrive.car.tests.test_toyota_pcm_mode0 import full_helper, make_cs, SubMaster, step  # noqa: F401
from openpilot.selfdrive.carrot.assistant_speed import AssistantSpeed
from openpilot.selfdrive.carrot.bluetooth.model import atomic_json, read_json


@pytest.fixture(params=[False, True], ids=['direct', 'watched'])
def voice(full_helper, tmp_path, request):  # noqa: F811 - imported pytest fixture
  full_helper.assistant_speed = AssistantSpeed(tmp_path, watch_requests=request.param)
  full_helper._cruise_speed_min = 30
  full_helper._cruise_speed_max = 160
  return full_helper, tmp_path


def request(root, action, value=None):
  atomic_json(root / 'request.json', {'id': 'a' * 43, 'time': time.monotonic(), 'action': action, 'value': value})


@pytest.mark.skipif(not sys.platform.startswith('linux'), reason='Linux notification path')
@pytest.mark.parametrize('watched', [False, True])
def test_idle_reads_and_immediate_publication(tmp_path, monkeypatch, watched):
  root = tmp_path / 'lane' / 'speed'
  reader = AssistantSpeed(root, watch_requests=watched)
  reads = []

  def counted(path, default=None):
    if path == reader.request_path:
      reads.append(path)
    return read_json(path, default)

  def tick(allowed=True):
    return reader.read(allowed=allowed, current=83, minimum=30, maximum=160)

  monkeypatch.setattr('openpilot.selfdrive.carrot.assistant_speed.read_json', counted)
  for _ in range(1000):
    assert tick() is None
  assert len(reads) == (1 if watched else 1000)
  atomic_json(root / 'result.json', {})
  assert tick() is None
  assert len(reads) == (1 if watched else 1001)
  request(root, 'speed_set', 95)
  assert tick(allowed=False) is None
  assert read_json(root / 'result.json')['status'] == 'rejected'
  assert tick() is None
  atomic_json(reader.request_path, {'id': 'b' * 43, 'time': time.monotonic(), 'action': 'speed_set', 'value': 97})
  assert tick()['target'] == 97
  reader.finish(97)
  assert read_json(root / 'result.json')['status'] == 'applied'
  assert tick() is None
  atomic_json(root / 'cancel.json', {'id': 'c' * 43})
  atomic_json(reader.request_path, {'id': 'c' * 43, 'time': time.monotonic(), 'action': 'speed_up'})
  assert tick() is None
  assert read_json(root / 'result.json')['status'] == 'cancelled'
  root.parent.rename(tmp_path / 'old_lane')
  atomic_json(reader.request_path, {'id': 'd' * 43, 'time': time.monotonic(), 'action': 'speed_set', 'value': 99})
  assert tick()['target'] == 99
  if watched:
    assert reader.request_watch.fd == -1
  reader.finish(99)
  assert tick() is None


@pytest.mark.skipif(not sys.platform.startswith('linux'), reason='Linux notification path')
def test_speed_watcher_falls_back_for_a_symlinked_parent(tmp_path):
  (tmp_path / 'real').mkdir()
  (tmp_path / 'lane').symlink_to(tmp_path / 'real')
  root = tmp_path / 'lane' / 'speed'
  reader = AssistantSpeed(root, watch_requests=True)
  assert reader.request_watch.fd == -1
  assert reader.read(allowed=True, current=83, minimum=30, maximum=160) is None
  request(root, 'speed_set', 95)
  assert reader.read(allowed=True, current=83, minimum=30, maximum=160)['target'] == 95


def state(cs):
  sm = SubMaster(cs)
  sm.alive['carControl'] = sm.valid['carControl'] = True
  sm.recv_time['carControl'] = time.monotonic()
  return sm


@pytest.mark.parametrize(('action', 'value', 'expected'), [('speed_set', 100, 100), ('speed_down', 10, 73)])
def test_absolute_and_decrease_apply_once_without_engagement(voice, action, value, expected):
  helper, root = voice
  helper._lat_enabled = False
  cs = make_cs()
  request(root, action, value)
  sm = state(cs)
  assert step(helper, cs, sm) == expected
  assert not helper._lat_enabled
  assert read_json(root / 'result.json')['status'] == 'applied'
  assert step(helper, cs, sm) == expected  # The same file is never another press.


@pytest.mark.parametrize('action,value,limit,target', [
  ('gap_set', 1, 3, 1), ('gap_set', 2, 3, 2), ('gap_set', 3, 3, 3),
  ('gap_set', 4, 4, 4), ('gap_max', None, 4, 4), ('gap_min', None, 4, 1),
])
def test_gap_command_through_cruise_helper_preserves_speed_and_lateral(voice, action, value, limit, target):
  helper, root = voice
  helper.params.values.update(LongitudinalPersonality=1, LongitudinalPersonalityMax=limit, CruiseGapLevels=0)
  helper._lat_enabled = False
  cs = make_cs()
  request(root, action, value)
  assert step(helper, cs, state(cs)) == 83
  assert helper.params.get_int('LongitudinalPersonality') == target - 1
  result = read_json(root / 'result.json')
  assert result['status'] in ('applied', 'unchanged')
  assert result['current'] == target and result['unit'] == 'gap_level'
  assert not helper._lat_enabled
  assert step(helper, cs, state(cs)) == 83


def test_gap_max_uses_reduced_button_cycle_and_out_of_range_is_rejected(voice):
  helper, root = voice
  helper.params.values.update(LongitudinalPersonality=0, LongitudinalPersonalityMax=4, CruiseGapLevels=2)
  cs = make_cs()
  request(root, 'gap_max')
  assert step(helper, cs, state(cs)) == 83
  assert helper.params.get_int('LongitudinalPersonality') == 1
  atomic_json(root / 'request.json', {'id': 'b' * 43, 'time': time.monotonic(), 'action': 'gap_set', 'value': 3})
  assert step(helper, cs, state(cs)) == 83
  assert read_json(root / 'result.json')['reason'] == 'gap_out_of_range'
  assert helper.params.get_int('LongitudinalPersonality') == 1


def test_speed_up_uses_remote_res_behavior_without_lateral_enable(voice, monkeypatch):
  helper, root = voice
  cs = make_cs()
  helper._lat_enabled = False
  request(root, 'speed_up')
  actual = step(helper, cs, state(cs))
  assert not helper._lat_enabled
  result = read_json(root / 'result.json')
  helper.v_cruise_kph = helper.v_cruise_cluster_kph = 83
  # The port uses the real CommandReader; assigning an action attribute
  # would leave the comparison frame with no RES input at all.
  monkeypatch.setattr(helper.bluetooth_commands, 'read', lambda *, allowed: 'accelCruise' if allowed else None)
  remote = step(helper, cs, state(cs))
  assert actual == remote and actual > 83
  assert result['current'] == actual and result['status'] == 'applied'


@pytest.mark.parametrize('condition', ['stale', 'disabled', 'long_inactive', 'brake', 'gas', 'park', 'can_invalid', 'stock_long', 'pcm_follow'])
@pytest.mark.parametrize('action,value', [('speed_set', 100), ('gap_set', 1), ('gap_max', None)])
def test_unsafe_or_unavailable_state_rejects_and_never_runs_later(voice, condition, action, value):
  helper, root = voice
  cs = make_cs()
  sm = state(cs)
  if condition == 'stale':
    sm.recv_time['carControl'] -= 1
  elif condition == 'disabled':
    sm['carControl'].enabled = False
  elif condition == 'long_inactive':
    sm['carControl'].longActive = False
  elif condition == 'brake':
    cs.brakePressed = True
  elif condition == 'gas':
    cs.gasPressed = True
  elif condition == 'park':
    cs.gearShifter = 'park'
  elif condition == 'can_invalid':
    cs.canValid = False
  elif condition == 'stock_long':
    helper.CP.openpilotLongitudinalControl = False
  elif condition == 'pcm_follow':
    helper.params.values['SpeedFromPCM'] = 1
  gap_before = helper.params.get_int('LongitudinalPersonality')
  request(root, action, value)
  step(helper, cs, sm)
  assert read_json(root / 'result.json')['status'] == 'rejected'
  cs = make_cs()
  helper.CP.openpilotLongitudinalControl = True
  helper.speed_from_pcm = 0
  helper.params.values['SpeedFromPCM'] = 0
  step(helper, cs, state(cs))
  assert helper.v_cruise_kph != 100
  assert helper.params.get_int('LongitudinalPersonality') == gap_before
