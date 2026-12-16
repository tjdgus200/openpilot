import base64
import pickle
import unittest

import numpy as np

from openpilot.selfdrive.modeld.generic_model_runtime import host_input_layout, model_metadata
from openpilot.selfdrive.modeld.cheddar_runtime import CHECKPOINT, MODEL_SHA256


class CrumblyRuntimeContractTest(unittest.TestCase):
  def test_checkpoint_and_model_identity(self):
    self.assertEqual(MODEL_SHA256, '962396e7909556af6a9c7bfb7ad6db01a8d2c8da0760379eb71efda004cb3548')
    self.assertEqual(CHECKPOINT, '22843c35-4236-4971-bc3b-934fb0cddfc2/40960/b387361f-2abe-4fd3-b341-2f920dcd4aea/1')

  def test_state_aliases_match_crumbly_export(self):
    specs = {
      'new_img': ((2, 6, 128, 256), np.uint8, 'QCOM'),
      'desire': ((8,), np.float32, 'QCOM'),
      'traffic_convention': ((1, 2), np.float32, 'QCOM'),
      'action_t': ((1, 2), np.float32, 'QCOM'),
      'state_img_q': ((2, 5, 6, 128, 256), np.uint8, 'QCOM'),
      'state_desire_q': ((132, 1, 8), np.float32, 'QCOM'),
      'state_feat_q': ((128, 1, 512), np.float32, 'QCOM'),
    }
    outputs = {
      'outputs': ((1, 2580), np.float32, 'QCOM'),
      'next_state_img_q': specs['state_img_q'],
      'next_state_desire_q': specs['state_desire_q'],
      'next_state_feat_q': specs['state_feat_q'],
    }
    slices = {'lane_lines': slice(0, 2)}
    metadata = {'metadata': {'model_checkpoint': CHECKPOINT,
                             'output_slices': base64.b64encode(pickle.dumps(slices)).decode()}}
    checkpoint, parsed_slices, pairs, count = model_metadata(
      {'metadata': metadata, 'input_specs': specs, 'output_specs': outputs}, device='QCOM')
    self.assertEqual(checkpoint, CHECKPOINT)
    self.assertEqual(parsed_slices, slices)
    self.assertEqual(pairs, {'state_img_q': 'next_state_img_q',
                             'state_desire_q': 'next_state_desire_q',
                             'state_feat_q': 'next_state_feat_q'})
    self.assertEqual(count, 2580)

  def test_packed_frame_views_and_state_exclusion(self):
    specs = {
      'new_img': ((2, 6, 128, 256), np.uint8, 'QCOM'),
      'desire': ((8,), np.float32, 'QCOM'),
      'traffic_convention': ((1, 2), np.float32, 'QCOM'),
      'action_t': ((1, 2), np.float32, 'QCOM'),
      'state_img_q': ((2, 5, 6, 128, 256), np.uint8, 'QCOM'),
    }
    packed, views, frames_offset = host_input_layout(specs, 4096, {'state_img_q': 'next_state_img_q'})
    self.assertEqual(views['desire'].shape, (8,))
    self.assertEqual(views['traffic_convention'].dtype, np.float32)
    self.assertNotIn('state_img_q', views)
    self.assertEqual(views['img'].shape, (4096,))
    self.assertEqual(views['big_img'].shape, (4096,))
    self.assertEqual(frames_offset + 8192, packed.nbytes)


if __name__ == '__main__':
  unittest.main()
