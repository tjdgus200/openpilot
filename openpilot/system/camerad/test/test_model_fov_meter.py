"""PC-only native sampler/warp equivalence and bounds for the offline meter."""
import ctypes
from pathlib import Path
import subprocess

import numpy as np
import pytest

from openpilot.common.transformations.camera import DEVICE_CAMERAS
from openpilot.common.transformations.model import get_warp_matrix, wider_model_warp, wide_model_pitch

ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture(scope='module')
def native(tmp_path_factory):
  folder = tmp_path_factory.mktemp('fov-meter')
  wrapper = folder / 'wrapper.cc'
  wrapper.write_text('''
#include "system/camerad/cameras/model_fov_meter.h"
#include <thread>
extern "C" int mailbox_check() {
  ModelFovMailbox mailbox;
  std::atomic<bool> done{false};
  std::thread writer([&]() {
    for (uint64_t i = 1; i < 100000; ++i) {
      ModelFovSnapshot value;
      value.ready = i % 2; value.selection = i % 5;
      value.wide_model_down = i % 101;
      value.generation = i; value.valid_until = i + 1; value.sessions = {i * 7, i * 9}; value.mode = i % 4;
      value.status = static_cast<ModelFovStatus>(i % 22); value.assist_mode = (i / 4) % 4;
      value.rpy = {double(i), double(i * 2), double(i * 3)};
      value.lane_mode = i % 4;
      for (int lens=0;lens<2;++lens) { value.boxes[lens].valid = true; value.boxes[lens].valid_until = i+3;
        value.boxes[lens].center_x = float(i); }
      mailbox.publish(value);
    }
    done.store(true);
  });
  bool good = true;
  do {
    ModelFovSnapshot value;
    if (mailbox.read(value) && value.generation) {
      const auto i = value.generation;
      good &= value.ready == bool(i % 2) && value.selection == int(i % 5) && value.valid_until == i + 1 &&
              value.wide_model_down == int(i % 101) &&
              value.sessions[0] == i * 7 && value.sessions[1] == i * 9 && value.mode == int(i % 4) &&
              static_cast<int>(value.status) == int(i % 22) && value.assist_mode == int((i / 4) % 4) &&
              value.rpy[0] == i && value.rpy[1] == i * 2 && value.rpy[2] == i * 3 && value.lane_mode == int(i%4);
      if (value.lane_mode) for (const auto &lane:value.boxes) {
        good &= lane.valid && lane.valid_until == i+3;
        good &= lane.center_x == i;
      }
    }
  } while (!done.load());
  writer.join();
  ModelFovSnapshot last;
  return good && mailbox.read(last) && last.generation == 99999;
}
extern "C" int meter(int width, int height, bool wide, double roll, double pitch, double yaw,
                     int selection, int stride, const uint8_t *pixels, size_t size, int down, float *output) {
  ModelFovMeter meter;
  if (!meter.configure(width, height, wide, {roll, pitch, yaw}, selection, stride, {}, down)) return 0;
  for (int i = 0; i < 8; ++i) output[i] = meter.polygon[i];
  if (!pixels) return 1;
  if (!meter.measure(pixels, size)) return -1;
  output[8] = meter.grey; output[9] = meter.black_fraction; output[10] = meter.white_fraction;
  return 2;
}
extern "C" void stability(const uint64_t *times, const uint64_t *sessions, const uint8_t *valid,
                           size_t count, uint8_t *output) {
  ModelFovStability guard;
  for (size_t i = 0; i < count; ++i) {
    guard.set_session(sessions[i]);
    output[i] = guard.use_fov(valid[i], times[i]) | (guard.locked() << 1);
  }
}
extern "C" void assist(bool wide, int selection, const uint8_t *pixels, size_t bytes,
                      const uint64_t *times, const uint8_t *active, size_t count, float *output) {
  ModelFovMeter meter;
  meter.configure(1928, 1208, wide, {}, selection, 2048);
  for (size_t i = 0; i < count; ++i) {
    const bool valid = meter.measure(pixels, bytes, true);
    output[i * 2] = meter.grey;
    output[i * 2 + 1] = valid ? meter.assisted_grey(active[i], times[i]) : -1;
  }
}
''', encoding='utf-8')
  library = folder / 'meter.so'
  result = subprocess.run(['g++', '-std=c++17', '-O2', '-Wall', '-Wextra', '-Werror', '-fPIC', '-shared', '-pthread',
                  '-I', str(ROOT), str(wrapper), '-o', str(library)], capture_output=True)
  assert result.returncode == 0, result.stderr.decode()
  module = ctypes.CDLL(str(library))
  func = module.meter
  func.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_bool, ctypes.c_double, ctypes.c_double, ctypes.c_double,
                   ctypes.c_int, ctypes.c_int, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_int, ctypes.POINTER(ctypes.c_float)]
  func.restype = ctypes.c_int

  def call(wide=True, rpy=(0., 0., 0.), selection=0, image=None, size=None, dimensions=(1928, 1208), stride=0, down=0):
    output = (ctypes.c_float * 11)()
    status = func(*dimensions, wide, *rpy, selection, stride or (image.strides[0] if image is not None else 0),
                  image.ctypes.data if image is not None else None,
                  image.nbytes if size is None and image is not None else size or 0, down, output)
    return status, np.array(output)
  call.mailbox_check = module.mailbox_check
  module.stability.argtypes = [ctypes.c_void_p] * 3 + [ctypes.c_size_t, ctypes.c_void_p]
  module.stability.restype = None

  def stability(events):
    times = np.array([round(t * 1e9) for t, _, _ in events], dtype=np.uint64)
    sessions = np.array([s for _, s, _ in events], dtype=np.uint64)
    valid = np.array([v for _, _, v in events], dtype=np.uint8)
    output = np.zeros(len(events), dtype=np.uint8)
    module.stability(times.ctypes.data, sessions.ctypes.data, valid.ctypes.data, len(events), output.ctypes.data)
    return output
  call.stability = stability
  module.assist.argtypes = [ctypes.c_bool, ctypes.c_int, ctypes.c_void_p, ctypes.c_size_t,
                           ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_void_p]
  module.assist.restype = None

  def assist(image, wide=True, selection=0, times=None, active=None, size=None):
    times = np.array(times if times is not None else np.arange(1., 11., .05), dtype=float)
    stamps = np.rint(times * 1e9).astype(np.uint64)
    active = np.array(active if active is not None else np.ones(len(times)), dtype=np.uint8)
    output = np.zeros((len(times), 2), dtype=np.float32)
    module.assist(wide, selection, image.ctypes.data, image.nbytes if size is None else size,
                  stamps.ctypes.data, active.ctypes.data, len(times), output.ctypes.data)
    return output
  call.assist = assist
  return call


def warp_points(wide, rpy, selection, points):
  camera = DEVICE_CAMERAS['tizi', 'ox03c10']
  warp = get_warp_matrix(np.array(rpy), (camera.ecam if wide else camera.fcam).intrinsics, wide)
  if wide and selection:
    warp = wider_model_warp(warp, (65, 70, 75, 80)[selection - 1])
  result = warp @ np.vstack((np.asarray(points).T, np.ones(len(points))))
  return (result[:2] / result[2]).T


@pytest.mark.parametrize('wide', [False, True])
@pytest.mark.parametrize('selection', range(5))
@pytest.mark.parametrize('rpy', [(0., 0., 0.), (.005, -.005, .005), (.02, -.03, .04), (-.03, .04, -.02)])
def test_native_footprint_matches_actual_model_warp(native, wide, selection, rpy):
  status, output = native(wide, rpy, selection)
  points = [(511 * (col + .5) / 64, 255 * (row + .5) / 36) for row in range(36) for col in range(64)]
  source = warp_points(wide, rpy, selection, points)
  valid = ((source >= 0) & (source < [1928, 1208])).all(axis=1).sum()
  if valid * 10 < 2304 * 9:
    assert status == 0
    return
  assert status == 1
  expected = warp_points(wide, rpy, selection, [(0, 0), (511, 0), (511, 255), (0, 255)])
  np.testing.assert_allclose(output[:8].reshape(4, 2), expected, atol=.001)


@pytest.mark.parametrize('selection', range(5))
def test_histogram_uses_only_cached_model_samples(native, selection):
  image = np.random.default_rng(23).integers(0, 256, size=(1208, 1928), dtype=np.uint8)
  rpy = (.02, -.03, .04)
  points = [(511 * (col + .5) / 64, 255 * (row + .5) / 36) for row in range(36) for col in range(64)]
  source = warp_points(True, rpy, selection, points).astype(int)
  values = image[source[:, 1], source[:, 0]]
  status, output = native(True, rpy, selection, image)
  assert status == 2
  # Match the existing descending histogram's upper median for an even count.
  assert output[8] == np.sort(values)[len(values) // 2] / 256
  np.testing.assert_allclose(output[9:], [(values <= 5).mean(), (values >= 250).mean()], atol=1e-7)
  outside = np.full_like(image, 255)
  outside[source[:, 1], source[:, 0]] = values
  np.testing.assert_equal(native(True, rpy, selection, outside)[1][8:], output[8:])


@pytest.mark.parametrize('kwargs', [{'dimensions': (1344, 760)}, {'selection': 5}, {'selection': -1},
                                    {'rpy': (np.nan, 0., 0.)}, {'wide': False, 'rpy': (0., -.1, 0.)}, {'rpy': (1., 0., 0.)}])
def test_invalid_or_mostly_clipped_geometry_falls_back(native, kwargs):
  assert native(**kwargs)[0] == 0


def test_short_buffer_and_black_frame_fall_back(native):
  image = np.zeros((1208, 1928), dtype=np.uint8)
  assert native(image=image, size=8)[0] == -1
  assert native(image=image)[0] == -1
  image.fill(255)
  assert native(image=image)[0] == 2


def test_real_nv12_row_padding_is_not_sampled_as_image(native):
  logical = np.random.default_rng(7).integers(10, 240, size=(1208, 1928), dtype=np.uint8)
  padded = np.full((1208, 2048), 255, dtype=np.uint8)
  padded[:, :1928] = logical
  status, output = native(image=padded)
  assert status == 2
  np.testing.assert_equal(output[8:], native(image=logical)[1][8:])
  assert native(image=padded, size=1928 * 1208)[0] == -1
  assert native(stride=1)[0] == 0


def assisted_scene(wide, selection, kind):
  """Synthetic luminance at independently projected model samples, padded NV12 Y."""
  row, col = np.indices((36, 64))
  u, v = 511 * (col + .5) / 64, 255 * (row + .5) / 36
  values = np.full((36, 64), 100, dtype=np.uint8)
  if kind == 'dark_road':
    values[row < 19] = 180
    values[row >= 19] = 30
  elif kind == 'black_sky':
    values[row < 12] = 0
  elif kind == 'road_shadow':
    values[(row >= 24) & (col < 22)] = 0
  elif kind == 'glare':
    values[(row < 12) & (col >= 22) & (col < 43)] = 255
    values[(row >= 24) & (col < 22)] = 0
  elif kind == 'white':
    values.fill(255)
  elif kind == 'black':
    values.fill(0)
  source = warp_points(wide, (0., 0., 0.), selection, np.column_stack((u.ravel(), v.ravel()))).astype(int)
  assert ((source >= 0) & (source < [1928, 1208])).all()
  assert len(np.unique(source, axis=0)) == 2304
  image = np.full((1208, 2048), 233, dtype=np.uint8)
  image[source[:, 1], source[:, 0]] = values.ravel()
  return image


@pytest.mark.parametrize('wide', [False, True])
@pytest.mark.parametrize('selection', range(5))
@pytest.mark.parametrize('kind,expected_bias', [
  ('uniform', 0.), ('dark_road', .25), ('black_sky', 0.),
  ('road_shadow', .125), ('glare', -.125), ('white', None),
])
def test_assist_scene_response_is_bounded_smooth_and_directional(native, wide, selection, kind, expected_bias):
  image = assisted_scene(wide, selection, kind)
  output = native.assist(image, wide, selection)
  assert np.isfinite(output).all() and ((output > 0) & (output <= 1)).all()
  # Uniform metering remains unchanged; corrected grey is only the AE input.
  baseline = native(wide, selection=selection, image=image)[1][8]
  np.testing.assert_array_equal(output[:, 0], np.full(len(output), baseline))
  assert output[0, 1] == baseline  # No entry step.
  bias = np.log2(output[:, 0] / output[:, 1])
  assert np.max(np.abs(bias)) <= .375001
  assert np.max(np.abs(np.diff(bias))) <= .020001  # 0.4 EV/s at 20 Hz.
  if expected_bias is not None:
    assert bias[-1] == pytest.approx(expected_bias, abs=.001)
  else:
    assert output[-1, 1] == 1.  # White frame never produces invalid grey > 1.


def test_assist_resets_on_disable_gap_and_backward_clock(native):
  image = assisted_scene(True, 4, 'dark_road')
  times = [1., 1.05, 1.10, 1.15, 1.20, 2., 2.05, 1.9, 1.95]
  active = [1, 1, 0, 1, 1, 1, 1, 1, 1]
  output = native.assist(image, selection=4, times=times, active=active)
  for i in [0, 2, 3, 5, 7]:
    assert output[i, 1] == output[i, 0]
  for i in [1, 4, 6, 8]:
    assert output[i, 1] < output[i, 0]


def test_assisted_invalid_buffers_and_black_frames_are_rejected(native):
  image = assisted_scene(True, 0, 'black')
  assert (native.assist(image)[:, 1] == -1).all()
  image.fill(100)
  assert (native.assist(image, size=1928 * 1208)[:, 1] == -1).all()


def test_latest_snapshot_cannot_mix_calibration_or_fov_generations(native):
  assert native.mailbox_check() == 1


def frames(start, stop, valid=True, session=1):
  # Match capture cadence; use wall time rather than an arbitrary frame count.
  return [(float(t), session, valid) for t in np.arange(start, stop + .001, .05)]


@pytest.mark.parametrize('start', [0., 100., 86400.])
def test_fov_entry_and_recovery_require_two_seconds_of_valid_frames(native, start):
  events = frames(start, start + 2.) + [(start + 2.05, 1, False)] + frames(start + 2.1, start + 4.1)
  output = native.stability(events)
  assert not output[:40].any()
  assert output[40] == 1
  assert output[41] == 0  # Not a grace period for a corrupt buffer or expired context.
  assert not output[42:82].any()
  assert output[82] == 1


@pytest.mark.parametrize('gap', [.05, .1, .2, .25])
def test_valid_camera_cadences_use_elapsed_time_not_frame_count(native, gap):
  events = [(float(t), 1, True) for t in np.arange(0., 2.001, gap)]
  output = native.stability(events)
  assert not output[:-1].any() and output[-1] == 1


@pytest.mark.parametrize('invalid_at', [.05, 1., 1.95])
def test_failure_while_warming_restarts_dwell_without_counting_a_switch(native, invalid_at):
  events = frames(0., invalid_at - .05) + [(invalid_at, 1, False)] + frames(invalid_at + .05, invalid_at + 2.05)
  output = native.stability(events)
  assert not output[:-1].any() and output[-1] == 1


def test_missing_capture_observations_cannot_instantly_complete_warmup(native):
  events = frames(0., 1.) + frames(3., 5.)
  output = native.stability(events)
  assert not output[:-1].any() and output[-1] == 1


def test_three_actual_fallbacks_in_thirty_seconds_latch_stock_until_observed_option_edge(native):
  events = []
  for start in [0., 3., 6.]:
    events += frames(start, start + 2.) + [(start + 2.05, 1, False)]
  events += frames(8.1, 70.)  # Neither elapsed time nor good input silently rearms it.
  output = native.stability(events)
  assert np.count_nonzero(output == 1) == 3
  assert (output[125:] == 2).all()
  events += [(70.05, 2, False)] + frames(70.1, 72.1, session=3)
  output = native.stability(events)
  assert not output[-41:-1].any() and output[-1] == 1


def test_continuous_invalid_frames_count_only_one_actual_fallback(native):
  events = frames(0., 2.) + frames(2.05, 20., False) + frames(20.05, 22.05)
  output = native.stability(events)
  assert output[40] == 1 and output[-1] == 1
  assert not (output & 2).any()


def test_three_sparse_fallbacks_outside_rolling_window_do_not_latch(native):
  events = []
  for start in [0., 20., 40., 60.]:
    events += frames(start, start + 2.) + [(start + 2.05, 1, False)]
  output = native.stability(events)
  assert np.count_nonzero(output == 1) == 4
  assert not (output & 2).any()


@pytest.mark.parametrize('last_start,locked', [(30., True), (30.05, False)])
def test_failure_window_boundary_is_rolling_and_inclusive(native, last_start, locked):
  events = []
  for start in [0., 15., last_start]:
    events += frames(start, start + 2.) + [(start + 2.05, 1, False)]
  assert native.stability(events)[-1] == (2 if locked else 0)


def test_option_change_stops_immediately_and_requires_new_entry_dwell(native):
  events = frames(0., 2.) + [(2.05, 2, False)] + frames(2.1, 4.1, session=3)
  output = native.stability(events)
  assert output[40] == 1 and not output[41:-1].any() and output[-1] == 1


def test_backward_clock_fails_closed_until_new_option_session(native):
  events = frames(10., 12.) + [(11., 1, True)] + frames(12.05, 15.)
  output = native.stability(events)
  assert output[40] == 1 and (output[41:] == 2).all()


def test_long_valid_episode_does_not_expire_or_add_a_new_switch(native):
  output = native.stability(frames(0., 120.))
  assert not output[:40].any() and (output[40:] == 1).all()


@pytest.mark.parametrize('wide', [False, True])
@pytest.mark.parametrize('selection', range(5))
@pytest.mark.parametrize('down', [0, 1, 10, 30, 50, 100])
def test_actual_down_native_meter_matches_model_warp_and_road_is_unchanged(native, wide, selection, down):
  rpy = np.array([.005, -.005, .005], dtype=float)
  lens = DEVICE_CAMERAS['tizi', 'ox03c10'].ecam if wide else DEVICE_CAMERAS['tizi', 'ox03c10'].fcam
  adjusted = wide_model_pitch(rpy, down) if wide else rpy
  warp = get_warp_matrix(adjusted, lens.intrinsics, wide)
  if wide and selection:
    warp = wider_model_warp(warp, (65, 70, 75, 80)[selection - 1])
  rays = warp @ np.array([[0, 511, 511, 0], [0, 0, 255, 255], [1, 1, 1, 1]])
  expected = (rays[:2] / rays[2]).T.reshape(-1)
  status, values = native(wide=wide, rpy=rpy, selection=selection, down=down)
  assert status == 1
  np.testing.assert_allclose(values[:8], expected, atol=.0003)
  if not wide:
    np.testing.assert_array_equal(values, native(wide=False, rpy=rpy, selection=selection, down=0)[1])


@pytest.mark.parametrize('down', [-1, 101, 999])
def test_native_meter_rejects_bad_actual_down(native, down):
  assert native(down=down)[0] == 0


@pytest.mark.parametrize('selection', range(5))
def test_ten_degree_clipping_keeps_existing_meter_fallback(native, selection):
  # Deliberately steep assumed calibration. Increasing the UI range must not
  # weaken the existing 90%-inside-image requirement or sample out of bounds.
  rpy = (0., -.5, 0.)
  camera = DEVICE_CAMERAS['tizi', 'ox03c10'].ecam
  adjusted = wide_model_pitch(np.array(rpy), 100)
  warp = get_warp_matrix(adjusted, camera.intrinsics, True)
  if selection:
    warp = wider_model_warp(warp, (65, 70, 75, 80)[selection - 1])
  points = [(511 * (col + .5) / 64, 255 * (row + .5) / 36) for row in range(36) for col in range(64)]
  rays = warp @ np.vstack((np.array(points).T, np.ones(len(points))))
  pixels = (rays[:2] / rays[2]).T
  valid = ((pixels >= 0) & (pixels < [1928, 1208])).all(axis=1).sum()
  assert valid * 10 < 2304 * 9
  assert native(wide=True, rpy=rpy, selection=selection, down=100)[0] == 0
