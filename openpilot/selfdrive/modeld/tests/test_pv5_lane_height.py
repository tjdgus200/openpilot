import unittest

import numpy as np

from openpilot.selfdrive.modeld.pv5_lane_height import scale_lane_geometry


class LaneHeightTest(unittest.TestCase):
  def setUp(self):
    self.x = np.linspace(0., 32., 33)
    self.lanes = np.zeros((4, 33, 2), dtype=np.float32)
    self.edges = np.zeros((2, 33, 2), dtype=np.float32)
    for i in range(4):
      self.lanes[i, :, 0] = i - 1.5 + .01 * self.x
      self.lanes[i, :, 1] = 1.2 + .002 * self.x
    self.edges[:, :, 0] = np.array([-4., 4.])[:, None]
    self.edges[:, :, 1] = 1.4
    self.lanes[1, 0, 1] = 1.2
    self.lanes[2, 0, 1] = 1.2

  def test_reprojects_and_preserves_inputs(self):
    lanes0, edges0 = self.lanes.copy(), self.edges.copy()
    got_l, got_e, valid = scale_lane_geometry(self.lanes, self.edges, self.x)
    self.assertTrue(valid)
    k = 1.4
    q = np.clip(self.x / k, self.x[0], self.x[-1])
    np.testing.assert_allclose(got_l[0, :, 0], k * np.interp(q, self.x, lanes0[0, :, 0]))
    np.testing.assert_allclose(got_e[1, :, 1], k * np.interp(q, self.x, edges0[1, :, 1]))
    np.testing.assert_array_equal(self.lanes, lanes0)
    np.testing.assert_array_equal(self.edges, edges0)
    self.assertIsNot(got_l, self.lanes)

  def test_invalid_geometry_returns_original(self):
    for z in (.89, 2.21, float('nan')):
      lanes = self.lanes.copy()
      lanes[1, 0, 1] = z
      out = scale_lane_geometry(lanes, self.edges, self.x)
      self.assertIs(out[0], lanes)
      self.assertIs(out[1], self.edges)
      self.assertFalse(out[2])

  def test_bad_shapes_and_nonfinite_values_fallback(self):
    sliced = self.lanes[:, :-1]
    self.assertIs(scale_lane_geometry(sliced, self.edges, self.x)[0], sliced)
    edges = self.edges.copy()
    edges[0, 2, 0] = np.inf
    self.assertIs(scale_lane_geometry(self.lanes, edges, self.x)[1], edges)
    bad_x = self.x.copy()
    bad_x[3] = bad_x[2]
    self.assertIs(scale_lane_geometry(self.lanes, self.edges, bad_x)[0], self.lanes)
    nonzero_x = self.x + 1
    self.assertIs(scale_lane_geometry(self.lanes, self.edges, nonzero_x)[0], self.lanes)
    complex_lanes = self.lanes.astype(np.complex64)
    self.assertIs(scale_lane_geometry(complex_lanes, self.edges, self.x)[0], complex_lanes)

  def test_scale_clamps(self):
    low = self.lanes.copy()
    low[1, 0, 1] = low[2, 0, 1] = 2.0
    got, _, valid = scale_lane_geometry(low, self.edges, self.x)
    self.assertTrue(valid)
    self.assertIs(got, low)
    high = self.lanes.copy()
    high[1, 0, 1] = high[2, 0, 1] = 1.0
    got, _, valid = scale_lane_geometry(high, self.edges, self.x)
    np.testing.assert_allclose(got[0, 10, 1], 1.5 * np.interp(self.x[10] / 1.5, self.x, high[0, :, 1]))


if __name__ == '__main__':
  unittest.main()
