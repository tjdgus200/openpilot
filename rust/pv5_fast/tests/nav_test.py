import os
import random
import time
import unittest

from openpilot.selfdrive.carrot import route_points


def _python_limit(points, maximum):
  if maximum <= 0:
    return []
  count = len(points)
  if count <= maximum:
    return list(points)
  result = []
  last = count - 1
  previous = -1
  for i in range(maximum):
    index = round(i * last / max(1, maximum - 1))
    if index == previous:
      continue
    result.append(points[index])
    previous = index
  return result


class NavigationFastTests(unittest.TestCase):
  @classmethod
  def setUpClass(cls):
    if os.environ.get("PV5_RUST_FAST") != "1":
      raise unittest.SkipTest("set PV5_RUST_FAST=1 and PV5_RUST_LIB to exercise native path")
    if route_points._PV5_NAV_LIMIT_INDICES is None:
      raise unittest.SkipTest("native navigation ABI is absent or incompatible")

  def test_native_index_selection_matches_python_rounding(self):
    rng = random.Random(7114)
    cases = [(n, k) for n in range(0, 80) for k in range(1, 25)]
    cases.extend((rng.randrange(1, 5000), rng.randrange(1, 1024)) for _ in range(400))
    for count, maximum in cases:
      points = [(i, -i) for i in range(count)]
      self.assertEqual(route_points.limit_route_points(points, maximum), _python_limit(points, maximum), (count, maximum))

  def test_zero_and_identity_bounds(self):
    points = [(0, object()), (1, object())]
    self.assertEqual(route_points.limit_route_points(points, 0), [])
    self.assertEqual(route_points.limit_route_points(points, -1), [])
    self.assertEqual(route_points.limit_route_points(points, 2), points)
    self.assertEqual(route_points.limit_route_points(points, 9), points)

  def test_python_fallback_keeps_same_selection(self):
    points = [(float(i), float(-i)) for i in range(1001)]
    native = route_points._PV5_NAV_LIMIT_INDICES
    try:
      route_points._PV5_NAV_LIMIT_INDICES = None
      self.assertEqual(route_points.limit_route_points(points, 127), _python_limit(points, 127))
    finally:
      route_points._PV5_NAV_LIMIT_INDICES = native

  def test_invalid_native_buffer_is_rejected(self):
    import ctypes
    fn = route_points._PV5_NAV_LIMIT_INDICES
    self.assertEqual(fn(10, 4, None, 4), -1)

  def test_route_pack_benchmark(self):
    points = [(float(i), float(-i)) for i in range(20000)]
    iterations = 100
    start = time.perf_counter()
    for _ in range(iterations):
      expected = _python_limit(points, 4096)
    python_seconds = time.perf_counter() - start
    start = time.perf_counter()
    for _ in range(iterations):
      actual = route_points.limit_route_points(points, 4096)
    native_seconds = time.perf_counter() - start
    self.assertEqual(actual, expected)
    print(f"nav packing benchmark: Python={python_seconds:.6f}s native-integrated={native_seconds:.6f}s "
          f"speedup={python_seconds / native_seconds:.2f}x points=20000 cap=4096 runs={iterations}")


if __name__ == "__main__":
  unittest.main()
