import time
import unittest

import numpy as np

from openpilot.selfdrive.ui.onroad.path_geometry import sample_path, _RUST_SAMPLE_PATH

class GeometryRustTests(unittest.TestCase):
  def test_sample_path_matches_numpy_reference(self):
    line = np.array([[0, 1, 2], [10, 2, 3], [5, 5, 4], [30, 3, 5]], dtype=np.float32)
    distances = np.array([0., 5., 10., 15., 30., 40.], dtype=np.float32)
    indices = np.interp(distances, np.maximum.accumulate(line[:, 0]), np.arange(len(line), dtype=np.float32))
    expected = np.column_stack((distances, np.interp(indices, np.arange(len(line)), line[:, 1]),
                                np.interp(indices, np.arange(len(line)), line[:, 2])))
    actual = sample_path(line, distances)
    np.testing.assert_allclose(actual, expected, rtol=1e-6, atol=1e-6)

  @unittest.skipIf(_RUST_SAMPLE_PATH is None, "PV5 Rust fast path is not enabled")
  def test_real_rust_call_and_benchmark(self):
    line = np.column_stack((np.linspace(0, 160, 128), np.sin(np.linspace(0, 12, 128)),
                            np.cos(np.linspace(0, 12, 128)))).astype(np.float32)
    distances = np.linspace(0, 160, 256, dtype=np.float32)
    reference = sample_path
    from openpilot.selfdrive.ui.onroad import path_geometry
    rust_fn = path_geometry._RUST_SAMPLE_PATH
    path_geometry._RUST_SAMPLE_PATH = None
    expected = reference(line, distances)
    path_geometry._RUST_SAMPLE_PATH = rust_fn
    actual = reference(line, distances)
    np.testing.assert_allclose(actual, expected, rtol=2e-6, atol=2e-6)
    self.assertEqual(actual.dtype, np.float64)

    iterations = 1000
    start = time.perf_counter()
    for _ in range(iterations):
      reference(line, distances)
    rust_seconds = time.perf_counter() - start
    path_geometry._RUST_SAMPLE_PATH = None
    start = time.perf_counter()
    for _ in range(iterations):
      reference(line, distances)
    numpy_seconds = time.perf_counter() - start
    path_geometry._RUST_SAMPLE_PATH = rust_fn
    print(f"sample_path {iterations}x: Rust {rust_seconds:.4f}s; NumPy {numpy_seconds:.4f}s; speedup {numpy_seconds / rust_seconds:.2f}x")

  @unittest.skipIf(_RUST_SAMPLE_PATH is None, "PV5 Rust fast path is not enabled")
  def test_realistic_mixed_and_degenerate_path_inputs(self):
    from openpilot.selfdrive.ui.onroad import path_geometry
    line = np.zeros((257, 3), dtype=np.float32)
    line[:, 0] = np.linspace(0, 180, len(line), dtype=np.float32)
    line[51:56, 0] = line[50, 0]
    line[140, 0] = line[138, 0] - 2
    line[:, 1] = np.sin(np.linspace(0, 18, len(line), dtype=np.float32))
    line[:, 2] = np.cos(np.linspace(0, 18, len(line), dtype=np.float32))
    distances = np.linspace(0.0, 180.0, 512, dtype=np.float64) + np.arange(512) * 1e-11
    original = path_geometry._RUST_SAMPLE_PATH
    path_geometry._RUST_SAMPLE_PATH = None
    expected = sample_path(line, distances)
    path_geometry._RUST_SAMPLE_PATH = original
    actual = sample_path(line, distances)
    self.assertEqual(actual.dtype, np.float64)
    np.testing.assert_allclose(actual, expected, rtol=2e-7, atol=2e-7)

    flat = line.copy()
    flat[:, 0] = 7.0
    path_geometry._RUST_SAMPLE_PATH = None
    expected = sample_path(flat, distances)
    path_geometry._RUST_SAMPLE_PATH = original
    actual = sample_path(flat, distances)
    np.testing.assert_allclose(actual, expected, rtol=2e-7, atol=2e-7)

  @unittest.skipIf(_RUST_SAMPLE_PATH is None, "PV5 Rust fast path is not enabled")
  def test_malformed_shapes_fall_back_without_native_pointer_use(self):
    from openpilot.selfdrive.ui.onroad import path_geometry
    rust_fn = path_geometry._RUST_SAMPLE_PATH
    path_geometry._RUST_SAMPLE_PATH = lambda *args: self.fail("malformed shape reached Rust")
    with self.assertRaises((IndexError, ValueError)):
      sample_path(np.arange(128, dtype=np.float32), np.linspace(0, 1, 128))
    line = np.zeros((128, 3), dtype=np.float32)
    distances = np.zeros((64, 2), dtype=np.float64)
    path_geometry._RUST_SAMPLE_PATH = None
    expected = sample_path(line, distances)
    path_geometry._RUST_SAMPLE_PATH = lambda *args: self.fail("non-1D distances reached Rust")
    actual = sample_path(line, distances)
    np.testing.assert_array_equal(actual, expected)
    path_geometry._RUST_SAMPLE_PATH = rust_fn

if __name__ == "__main__":
  unittest.main()
