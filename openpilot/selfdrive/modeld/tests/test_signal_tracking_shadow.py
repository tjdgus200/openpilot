from types import SimpleNamespace

import numpy as np
import pytest

from openpilot.selfdrive.modeld.signal_tracking_shadow import (
  comparison_requested, copy_c3_display_rgb, copy_nv12_rgb, new_trackers, next_delay, publish_control_observation, result_fields, tracking_requested,
)


def test_tracking_is_explicit_opt_in(tmp_path):
  assert not tracking_requested(tmp_path)
  (tmp_path / 'tracking_enabled').write_text('1')
  assert tracking_requested(tmp_path)
  (tmp_path / 'tracking_enabled').write_text('0')
  assert not tracking_requested(tmp_path)


def test_comparison_requires_its_own_explicit_opt_in(tmp_path):
  (tmp_path / 'tracking_enabled').write_text('1')
  assert not comparison_requested(tmp_path)
  (tmp_path / 'daytime_comparison_enabled').write_text('1')
  assert comparison_requested(tmp_path)
  (tmp_path / 'daytime_comparison_enabled').write_text('0')
  assert not comparison_requested(tmp_path)


def test_comparison_has_independent_trackers_and_reset_history():
  calls = []
  def factory(**kwargs):
    item = dict(kwargs)
    calls.append(item)
    return item
  legacy, trial = new_trackers(factory, True)
  assert legacy == {} and trial == {'daytime_cores': True}
  assert legacy is not trial
  replacement, replacement_trial = new_trackers(factory, True)
  assert replacement is not legacy and replacement_trial is not trial
  assert new_trackers(factory, False)[1] is None


def test_production_uses_only_one_validated_tracker_even_with_comparison_flag():
  calls = []
  def factory(**kwargs):
    calls.append(kwargs)
    return object()
  main, extra = new_trackers(factory, True, False, single=True)
  assert main is not None and extra is None
  assert calls == [{'daytime_cores': True, 'robust_tracking': True, 'verified_lamps': True}]


@pytest.mark.parametrize('prediction', ['red', 'green', 'unknown'])
def test_comparison_never_writes_control_transport(prediction):
  calls = []
  result = dict(state=prediction, tracks=[])
  publish_control_observation(result, 4, 2., 'test', comparison=True, publisher=lambda *a: calls.append(a))
  assert calls == []
  publish_control_observation(result, 4, 2., 'test', comparison=False, publisher=lambda *a: calls.append(a))
  assert calls == [(result, 4, 2., 'test')]


@pytest.mark.parametrize('age', [-1, 201, float('nan')])
def test_stale_output_cannot_be_green(age):
  result = result_fields({'state': 'green', 'reason': 'agreeing_visible_tracks'}, age)
  assert result['prediction'] == 'unknown' and not result['fresh'] and not result['control_permission']


@pytest.mark.parametrize('wall,cpu', [(.01, .01), (.08, .04), (.3, .2)])
def test_cpu_and_rate_budget(wall, cpu):
  delay = next_delay(wall, cpu)
  assert wall + delay >= .05
  assert cpu / (wall + delay) <= .5


def test_preemption_counts_towards_cpu_rest_without_catchup():
  assert next_delay(.08, .03) == 0
  assert next_delay(.04, .03) == pytest.approx(.02)
  assert next_delay(.01, .01) == pytest.approx(.04)
  assert next_delay(.5, .1) == 0


def test_two_plane_matches_packed_conversion_with_random_padding():
  import cv2
  rng = np.random.default_rng(16)
  w, h, stride = 1344, 760, 1408
  offset = stride*h+128
  raw = rng.integers(0, 256, offset+stride*h//2, dtype=np.uint8)
  packed = np.concatenate((raw[:stride*h].reshape(h, stride)[:, :w],
                           raw[offset:].reshape(h//2, stride)[:, :w]), axis=0)
  expected = cv2.cvtColor(packed, cv2.COLOR_YUV2RGB_NV12)
  frame = SimpleNamespace(width=w, height=h, stride=stride, uv_offset=offset, data=raw)
  result = copy_nv12_rgb(frame)
  np.testing.assert_array_equal(result, expected)
  raw[:] = 0
  np.testing.assert_array_equal(result, expected)


def test_nv12_padding_and_no_input_mutation():
  width, height, stride = 1344, 760, 1408
  offset = stride * height + 128
  raw = np.full(offset + stride * height // 2, 99, np.uint8)
  y = raw[:stride * height].reshape(height, stride)
  uv = raw[offset:].reshape(height // 2, stride)
  y[:, :width] = 16
  y[:, width // 2:width] = 235
  uv[:, :width] = 128
  before = raw.copy()
  frame = SimpleNamespace(width=width, height=height, stride=stride, uv_offset=offset, data=raw)
  rgb = copy_nv12_rgb(frame)
  assert rgb.shape == (height, width, 3)
  assert (rgb[:, :width // 2] == 0).all() and (rgb[:, width // 2:] == 255).all()
  np.testing.assert_array_equal(raw, before)
  frame.data = raw[:-1]
  with pytest.raises(ValueError, match='truncated'):
    copy_nv12_rgb(frame)
  frame.width = 1008
  with pytest.raises(ValueError, match='geometry'):
    copy_nv12_rgb(frame)


def c3_frame():
  w, h, stride = 1928, 1208, 2048
  offset = stride * 1216
  raw = np.full(offset + stride*h//2, 255, np.uint8)
  raw[:stride*h].reshape(h, stride)[:, :w] = 16
  raw[offset:].reshape(h//2, stride)[:, :w] = 128
  return SimpleNamespace(width=w, height=h, stride=stride, uv_offset=offset, data=raw)


def test_c3_padded_nv12_maps_road_rays_to_reference_camera():
  frame = c3_frame()
  y = frame.data[:frame.stride*frame.height].reshape(frame.height, frame.stride)
  uv = frame.data[frame.uv_offset:].reshape(-1, frame.stride)
  # Red square at a known ray, with poison bytes in all padding.
  y[380:420, 1208:1248] = 82
  uv[190:210, 1208:1248:2] = 90
  uv[190:210, 1209:1248:2] = 240
  before = frame.data.copy()
  with pytest.raises(ValueError, match='geometry'):
    copy_nv12_rgb(frame)
  rgb = copy_c3_display_rgb(frame)
  assert rgb.shape == (520, 832, 3)
  ys, xs = np.where(rgb[:, :, 0] > 180)
  assert xs.mean() == pytest.approx(416 + (1228-964)*1141.5/2648, abs=1)
  assert ys.mean() == pytest.approx(260 + (400-604)*1141.5/2648, abs=1)
  assert rgb[172, 530, 1:].max() < 6
  assert not rgb[:150].any() and not rgb[:, 550:].any()
  np.testing.assert_array_equal(frame.data, before)
  frame.data[:] = 0
  assert rgb[172, 530, 0] > 240


@pytest.mark.parametrize('field,value', [('width', 1920), ('stride', 1927), ('stride', 2047), ('uv_offset', 1024)])
def test_invalid_c3_geometry_rejected(field, value):
  frame = c3_frame()
  setattr(frame, field, value)
  with pytest.raises(ValueError, match='geometry'):
    copy_c3_display_rgb(frame)


def test_c3_lamp_colors_survive_nv12_and_tracking():
  import cv2
  from tools.signal_analysis.signal_tracker import SignalTracker
  tracker = SignalTracker(daytime_cores=True, robust_tracking=True, verified_lamps=True)
  for i, (state, x, luma, chroma) in enumerate([('red', 870, 82, (90, 240)), ('green', 930, 145, (54, 34))]):
    frame = c3_frame()
    y = frame.data[:frame.stride*frame.height].reshape(frame.height, frame.stride)
    uv = frame.data[frame.uv_offset:].reshape(frame.height//2, -1, 2)
    y[:, :frame.width] = 119
    y[278:316, 840:966] = 30
    y[278:668, 953:1700] = 30
    cv2.circle(y, (x, 296), 12, luma, -1)
    cv2.circle(uv, (x//2, 148), 6, chroma, -1)
    rgb = copy_c3_display_rgb(frame)
    for j in range(8):
      result = tracker.process(rgb, 1 + i*.8 + j*.1)
    assert result['state'] == state
    assert result['tracks'][0]['evidence']['raw'] == state


def test_truncated_c3_frame_rejected():
  frame = c3_frame()
  frame.data = frame.data[:-1]
  with pytest.raises(ValueError, match='truncated'):
    copy_c3_display_rgb(frame)


@pytest.mark.parametrize('device,brand,fingerprint,not_car,passive,encoded,allowed', [
  ('tici', 'hyundai', 'KIA_PV5', False, False, b'valid', True),
  ('tizi', 'hyundai', 'KIA_PV5', False, False, b'valid', True),
  ('mici', 'hyundai', 'KIA_PV5', False, False, b'valid', False),
  ('tici', 'hyundai', 'KIA_EV6', False, False, b'valid', False),
  ('tici', 'mock', 'KIA_PV5', False, False, b'valid', False),
  ('tici', 'hyundai', 'KIA_PV5', True, False, b'valid', False),
  ('tici', 'hyundai', 'KIA_PV5', False, True, b'valid', False),
  ('tici', 'hyundai', 'KIA_PV5', False, False, None, False),
  ('tici', 'hyundai', 'KIA_PV5', False, False, b'invalid', False),
])
def test_c3_display_vehicle_admission(monkeypatch, device, brand, fingerprint, not_car, passive, encoded, allowed):
  import sys
  from openpilot import cereal
  from openpilot.selfdrive.modeld.signal_tracking_shadow import _c3_display_allowed

  cp = SimpleNamespace(brand=brand, carFingerprint=fingerprint, notCar=not_car, passive=passive)

  def decode(data, _schema):
    if data == b'invalid':
      raise ValueError('invalid serialized CarParams')
    return cp

  monkeypatch.setattr(cereal, 'car', SimpleNamespace(CarParams=object()), raising=False)
  monkeypatch.setattr(cereal, 'messaging', SimpleNamespace(log_from_bytes=decode), raising=False)
  monkeypatch.setitem(sys.modules, 'openpilot.common.params',
                      SimpleNamespace(Params=lambda: SimpleNamespace(get=lambda key: encoded if key == 'CarParams' else None)))
  monkeypatch.setitem(sys.modules, 'openpilot.system.hardware',
                      SimpleNamespace(HARDWARE=SimpleNamespace(get_device_type=lambda: device)))
  assert _c3_display_allowed() is allowed


def test_existing_worker_dispatches_only_with_opt_in(monkeypatch, tmp_path):
  from openpilot.selfdrive.modeld import signal_color_shadow, signal_tracking_shadow
  calls = []
  (tmp_path / 'tracking_enabled').write_text('1')
  monkeypatch.setattr(signal_tracking_shadow, 'run', lambda directory, duration: calls.append((directory, duration)))
  signal_color_shadow.run(tmp_path, 2)
  assert calls == [(tmp_path, 2)]


@pytest.mark.parametrize('camera_size,c3_allowed', [((1344, 760), False), ((1928, 1208), True), ((1928, 1208), False)])
@pytest.mark.parametrize('single', [False, True])
@pytest.mark.parametrize('start_enabled', [False, True])
@pytest.mark.parametrize('comparison,revalidated,override', [
  (True,False,None),(True,True,None),(False,False,None),(False,True,None),(False,False,True),(False,True,True),
])
def test_worker_modes_select_engines_and_bound_transport(monkeypatch, tmp_path, comparison, revalidated, override, start_enabled, single,
                                                        camera_size, c3_allowed):
  check_worker(monkeypatch, tmp_path, comparison, revalidated, override, start_enabled, single, camera_size, c3_allowed)


def test_camera_size_change_resets_session_and_rejects_stale_or_reused_frames(monkeypatch, tmp_path):
  check_worker(monkeypatch, tmp_path, False, False, None, True, False, (1344, 760), True, timeline=True)


def test_late_c3_result_is_not_published_and_resets_tracker(monkeypatch, tmp_path):
  check_worker(monkeypatch, tmp_path, False, False, None, False, False, (1928, 1208), True, late_result=True)


def check_worker(monkeypatch, tmp_path, comparison, revalidated, override, start_enabled, single, camera_size, c3_allowed,
                 *, timeline=False, late_result=False):
  import sys
  from openpilot.selfdrive.modeld import signal_tracking_shadow as worker
  from openpilot.selfdrive.carrot import signal_assist_runtime
  from openpilot.selfdrive.carrot import signal_display
  from tools.signal_analysis import signal_tracker
  from openpilot.selfdrive.carrot import signal_mode
  if single:
    monkeypatch.setattr(worker, 'DIRECTORY', tmp_path)
    monkeypatch.setattr(signal_mode, 'signal_mode', lambda: 2)

  for name in ['enabled', 'tracking_enabled']:
    (tmp_path / name).write_text('1')
  (tmp_path / 'daytime_comparison_enabled').write_text(str(int(comparison)))
  (tmp_path / 'revalidated_enabled').write_text(str(int(revalidated)))
  (tmp_path / 'display_enabled').write_text('1')
  (tmp_path / 'start_guard_enabled').write_text(str(int(start_enabled)))
  from openpilot.selfdrive.carrot import signal_start_guard, signal_stop_prepare_runtime
  from openpilot.selfdrive.carrot.lead_brake_lights import BrakeRuntime
  native = camera_size == (1344, 760)
  starts, prepares, brakes = [], [], []
  monkeypatch.setattr(signal_start_guard, 'publish_start_observation', lambda *a: starts.append(a))
  monkeypatch.setattr(signal_stop_prepare_runtime, 'publish_prepare_observation', lambda *a: prepares.append(a))
  monkeypatch.setattr(BrakeRuntime, 'update', lambda *a: brakes.append(a))
  rgb = object()
  calls, events, published = [], [], []
  displays = []
  native_size = (1344, 760)
  c3_size = (1928, 1208)
  samples = [(7, camera_size, 0)] if not timeline else [
    (7, native_size, 0), (7, c3_size, 0), (7, c3_size, 0), (8, c3_size, 10**9),
    (9, c3_size, 0), (10, c3_size, 0), (10, native_size, 0),
  ]
  if late_result:
    samples = [(7, c3_size, 0), (8, c3_size, 0), (9, c3_size, 0)]
  samples = iter(samples)
  base_ns = worker.time.monotonic_ns
  elapsed_ns = 0
  frame_id = None
  tracker_ids = []
  sleeps = []
  if late_result:
    monkeypatch.setattr(worker.time, 'monotonic_ns', lambda: base_ns() + elapsed_ns)
  class Tracker:
    def __init__(self, **kwargs):
      self.trial = kwargs.get('daytime_cores', False)
      self.robust = kwargs.get('robust_tracking', False)
    def process(self, image, timestamp):
      assert image is rgb
      nonlocal elapsed_ns
      calls.append((self.trial, timestamp, self.robust))
      tracker_ids.append(self)
      if late_result and frame_id == 8:
        elapsed_ns += (worker.MAX_RESULT_AGE_MS + 1) * 10**6
      return dict(state='green' if self.trial else 'red', reason='test', tracks=[])
  class Camera:
    frame_id = 7
    def __init__(self, *args):
      pass
    def is_connected(self):
      return True
    def recv(self, **kwargs):
      nonlocal frame_id
      sample = next(samples, None)
      if sample is None:
        (tmp_path / 'tracking_enabled').write_text('0')
        return None
      self.frame_id, size, age_ns = sample
      frame_id = self.frame_id
      self.timestamp_eof = worker.time.monotonic_ns() - age_ns
      return SimpleNamespace(frame_id=self.frame_id, width=size[0], height=size[1])
  monkeypatch.setitem(sys.modules, 'fcntl', SimpleNamespace(LOCK_EX=1, LOCK_NB=2, flock=lambda *a: None))
  monkeypatch.setitem(sys.modules, 'msgq.visionipc', SimpleNamespace(
    VisionIpcClient=Camera, VisionStreamType=SimpleNamespace(VISION_STREAM_ROAD=0)))
  monkeypatch.setitem(sys.modules, 'openpilot.common.swaglog', SimpleNamespace(cloudlog=SimpleNamespace(
    event=lambda name, **record: events.append((name, record)), exception=lambda *a: pytest.fail('publish failed'))))
  monkeypatch.setattr(worker, 'configure_worker_scheduling', lambda: None)
  def copy_native(frame):
    assert (frame.width, frame.height) == native_size
    return rgb

  def copy_c3(frame):
    assert (frame.width, frame.height) == c3_size and c3_allowed
    if timeline and frame.frame_id == 9:
      frame.frame_id += 1
    return rgb

  monkeypatch.setattr(worker, 'copy_nv12_rgb', copy_native)
  monkeypatch.setattr(worker, 'copy_c3_display_rgb', copy_c3)
  monkeypatch.setattr(worker, '_c3_display_allowed', lambda: c3_allowed)
  monkeypatch.setattr(worker.time, 'sleep', sleeps.append)
  monkeypatch.setattr(signal_tracker, 'SignalTracker', Tracker)
  monkeypatch.setattr(signal_assist_runtime, 'publish_observation', lambda *a: published.append(a))
  monkeypatch.setattr(signal_display, 'publish_display', lambda record: displays.append(record))
  worker.run(tmp_path, comparison_override=override)
  detailed = [(name, record) for name, record in events
              if name in ('signalTrackingShadow', 'signalTrackingDaytimeShadow')]
  assert all('source_size' not in record for _, record in detailed)
  if late_result:
    assert [record['frame_id'] for record in displays] == [7, 9]
    assert len(tracker_ids) == len(sleeps) == 3
    assert tracker_ids[0] is tracker_ids[1] and tracker_ids[1] is not tracker_ids[2]
    assert displays[0]['session'] != displays[1]['session']
    assert not detailed and not published and not starts and not prepares and not brakes
    return
  if timeline:
    assert len(calls) == 4
    assert [record['frame_id'] for record in displays] == [7, 7, 10, 10]
    assert [record.get('source_size', native_size) for record in displays] == [native_size, c3_size, c3_size, native_size]
    assert len({record['session'] for record in displays}) == len(displays)
    assert [record['reason'] for name, record in events if name == 'signalTrackingShadowSkipped'] == [
      'stale_input', 'buffer_reused_during_copy',
    ]
    assert len(published) == len(starts) == len(prepares) == len(brakes) == 2
    return
  if not native and not c3_allowed:
    assert not calls and not displays
    assert not published and not starts and not prepares and not brakes
    return
  comparison = comparison if override is None else override
  if single:
    comparison, revalidated = True, True
  assert [c[0] for c in calls] == ([True] if single else [False, True] if comparison else [revalidated])
  assert [c[2] for c in calls] == ([True] if single else [False, revalidated] if comparison else [revalidated])
  assert len(published) == int(native and not comparison)
  assert len(starts) == len(prepares) == len(brakes) == int(native)
  assert len(displays) == 1
  assert displays[0].get('source_size', native_size) == camera_size
  assert (displays[0]['reference_width'], displays[0]['reference_height']) == ((1344, 760) if native else (832, 520))
  assert displays[0]['prediction'] == ('green' if comparison or revalidated else 'red')
  records = {name: record for name, record in events}
  if native:
    assert records['signalTrackingShadow']['prediction'] == ('green' if single or revalidated and not comparison else 'red')
  else:
    assert not detailed
  if comparison and not single:
    assert calls[0][1] == calls[1][1]
    if native:
      assert records['signalTrackingDaytimeShadow']['prediction'] == 'green'
  assert all(not r['control_permission'] for r in records.values())
  assert displays[0]['assist_transport'] == (native and not comparison)
  assert all(r['revalidated'] == revalidated for r in records.values())
  assert displays[0]['start_guard_transport'] == (native and start_enabled)
  assert (tmp_path / 'daytime_comparison_latest.json').exists() == (native and comparison and not single)
