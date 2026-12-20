"""PC fixtures for the colour review's packed road input and two-head decoding."""
import unittest
from unittest.mock import Mock

import numpy as np

from pv5_color_lane import LANE_IDS, UNKNOWN, classify_boundaries, classify_color, project_boundary, road_rgb, select_marking


def ego_line(side):
  return np.tile((-1.8 if side == 1 else 1.8, 1.4), (33, 1))


def outputs_for(side, target, kind=2):
  seg = np.full((1, 9, 480, 640), -5., np.float32)
  seg[:, 0] = 4.
  x, y, _ = target
  seg[0, side, y[:, None], x[:, None] + np.arange(-2, 3)] = 12.
  cls = np.zeros((1, 8, 11), np.float32)
  cls[0, LANE_IDS.index(side), kind] = 12.
  return {'seg_output': seg, 'cls_output': cls}


class ColorLaneTest(unittest.TestCase):
  def test_two_corridors_share_one_engine_invocation_and_keep_independent_results(self):
    packed = bytes(6 * 128 * 256)
    boundaries = [(side, ego_line(side), .9) for side in (1, 2)]
    left, right = [outputs_for(side, project_boundary(*row), kind) for side, row, kind in zip((1, 2), boundaries, (2, 7))]
    left['seg_output'][:, 2] = right['seg_output'][:, 2]
    left['cls_output'][0, LANE_IDS.index(2)] = right['cls_output'][0, LANE_IDS.index(2)]
    predict = Mock(return_value=left)
    result = classify_boundaries(packed, boundaries, predict)
    self.assertEqual((result[1][0], result[2][0]), (2, 7))
    self.assertGreater(min(result[1][1], result[2][1]), .99)
    predict.assert_called_once()
    predict.reset_mock()
    result = classify_boundaries(packed, [boundaries[0], (2, ego_line(2), .1)], predict)
    self.assertEqual(list(result), [1])
    predict.assert_called_once()

  def test_exact_road_plane_parity_color_and_length(self):
    planes = np.full((6, 128, 256), 128, np.uint8)
    planes[:4] = np.array([16, 81, 145, 235])[:, None, None]
    image = road_rgb(planes)
    np.testing.assert_array_equal(image[:2, :2, 1], [[0, 150], [76, 255]])
    np.testing.assert_array_equal(image, road_rgb(planes.tobytes()))
    # Limited-range BT.601 red and blue both have non-neutral chroma.
    for y, u, v, rgb in ((81, 90, 240, [255, 0, 0]), (41, 240, 110, [0, 0, 255])):
      planes[:4], planes[4], planes[5] = y, u, v
      np.testing.assert_allclose(road_rgb(planes)[0, 0], rgb, atol=1)
    for bad in (planes[:4], planes.astype(np.int16), planes.tobytes()[:-1], b''):
      self.assertIsNone(road_rgb(bad))

  def test_full_width_and_normalization(self):
    planes = np.empty((6, 128, 256), np.uint8)
    planes[:4, :, :128], planes[4, :, :128], planes[5, :, :128] = 81, 90, 240
    planes[:4, :, 128:], planes[4, :, 128:], planes[5, :, 128:] = 41, 240, 110
    for side in (1, 2):
      line = ego_line(side)
      target = project_boundary(side, line, .99)
      x, y, near = target
      if side == 1:
        self.assertLess(x.max(), 320)
      else:
        self.assertGreater(x.min(), 320)
      # 8 m near point in the MED camera maps to the same place after full-image resize.
      self.assertEqual(x[0], round((256 + 910 * line[0, 0] / 8 + .5) * 640 / 512 - .5))
      self.assertEqual(y[0], round((47.6 + 910 * 1.4 / 8 + .5) * 480 / 256 - .5))
      self.assertTrue(near[0])

      def forward(blob):
        self.assertEqual(blob.shape, (1, 3, 480, 640))
        self.assertEqual(blob.dtype, np.float32)
        self.assertTrue(blob.flags.c_contiguous)
        np.testing.assert_allclose(blob[0, :, 479, 0], (1., 0., 0.), atol=1 / 255)
        np.testing.assert_allclose(blob[0, :, 0, 639], (0., 0., 1.), atol=1 / 255)
        return outputs_for(side, target)

      kind, probability = classify_color(planes, side, line, .99, forward)
      self.assertEqual(kind, 2)
      self.assertGreater(probability, .99)

  def test_all_type_ids_correct_row_and_class_softmax(self):
    for side in (1, 2):
      target = project_boundary(side, ego_line(side), .99)
      out = outputs_for(side, target)
      # Stronger responses in the other seven lane rows must not affect this row.
      out['cls_output'][:] = -30.
      out['cls_output'][0, :, 5] = 300.
      for kind in range(1, 11):
        row = out['cls_output'][0, LANE_IDS.index(side)]
        row[:] = 799.
        row[kind] = 803.
        detected, probability = select_marking(out, side, target)
        self.assertEqual(detected, kind)
        self.assertAlmostEqual(probability, 1 / (1 + 10 * np.exp(-4.)), places=5)

  def test_uncertain_mislocalized_and_missing_evidence(self):
    side = 1
    target = project_boundary(side, ego_line(side), .99)
    x, y, near = target
    for case in ('no_mark', 'ambiguous_type', 'wrong_row', 'other_lane', 'far_only', 'mixed', 'broad', 'nan_type', 'nan_mask', 'wrong_shape'):
      with self.subTest(case=case):
        out = outputs_for(side, target)
        seg, cls = out['seg_output'], out['cls_output']
        if case == 'no_mark':
          cls[0, 3, 0] = 20.
        elif case == 'ambiguous_type':
          cls[0, 3, 4] = 12.
        elif case == 'wrong_row':
          cls[0, 0] = cls[0, 3]
          cls[0, 3] = 0.
        elif case == 'other_lane':
          seg[:, 5] = seg[:, 1]
          seg[:, 1] = -5.
        elif case == 'far_only':
          seg[0, 1, y[near], :] = -5.
        elif case == 'mixed':
          seg[0, 3, y[0], x[0] + 3] = 18.
        elif case == 'broad':
          seg[0, 1, y[0], x[0] - 16:x[0] + 17] = 12.
        elif case == 'nan_type':
          cls[0, 3, 2] = np.nan
        elif case == 'nan_mask':
          seg[0, 1, y[0], x[0]] = np.nan
        else:
          out['seg_output'] = seg[0]
        self.assertEqual(select_marking(out, side, target), UNKNOWN)

  def test_invalid_geometry_never_invokes_model(self):
    for side, line, probability in ((0, ego_line(1), .9), (1, ego_line(2), .9), (1, ego_line(1), np.nan),
                                    (2, ego_line(2), .49), (2, ego_line(2) * 100, .9), (2, np.full((33, 2), np.nan), .9)):
      self.assertEqual(classify_color(b'', side, line, probability, self.fail), UNKNOWN)
    self.assertEqual(classify_color(b'', 1, ego_line(1), .9, self.fail), UNKNOWN)


if __name__ == '__main__':
  unittest.main()
