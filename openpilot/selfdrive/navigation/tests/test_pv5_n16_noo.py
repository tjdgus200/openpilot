from types import SimpleNamespace as NS
import unittest
from unittest.mock import Mock, patch

import numpy as np

from openpilot.selfdrive.modeld.jetlink.inputs import fill_inputs
from openpilot.selfdrive.navigation import map_client


class RouteMessages(dict):
  def __init__(self):
    super().__init__(
      navInstructionCarrot=NS(allManeuvers=[NS(type='turn', modifier='right', distance=100)]),
      navRoute=NS(carrotRouteId=123),
    )
    self.valid = {'navInstructionCarrot': True, 'navRoute': True}
    self.recv_time = {'navInstructionCarrot': 9.9}


def n16_model(identity):
  model = NS(views={'nav_map': None, 'navigation': None}, set_nav_metadata=Mock())
  n16 = map_client.model_spec('n16')
  if identity == 'jetson':
    model.spec = NS(sha256=n16['sha256'])
  elif identity == 'egpu':
    model.checkpoint = n16['checkpoint'] + '/12800'
  return model


class TestPv5N16Noo(unittest.TestCase):
  def setUp(self):
    self.now = 10.0
    clock = patch.object(map_client.time, 'monotonic', side_effect=lambda: self.now)
    clock.start()
    self.addCleanup(clock.stop)
    self.sm = RouteMessages()
    self.params = Mock()

  def map_input(self, *, pv5=True):
    client = map_client.MapInput(pv5=pv5, params=self.params)
    client.client = NS(is_connected=lambda: True, recv=Mock(return_value=None))
    client.image = np.ones((256, 256), np.uint8)
    client.image_time, client.image_time_ns, client.route_time = 9.95, 9_950_000_000, 123
    return client

  def test_off_then_on_then_off(self):
    for identity in ('jetson', 'egpu'):
      with self.subTest(identity=identity):
        self.now = 10.0
        self.params.reset_mock()
        self.params.get.return_value = False
        client, model = self.map_input(), n16_model(identity)

        self.assertEqual(client.update(model, self.sm, 0), {})
        self.assertIsNone(client.image)
        model.set_nav_metadata.assert_called_with(None)
        client.client.recv.assert_not_called()

        self.params.get.return_value = True
        self.now = 10.2
        self.assertEqual(client.update(model, self.sm, 0), {})
        self.params.get.assert_called_once_with(map_client.N16_NOO_PARAM, return_default=True)

        self.now = 10.25
        result = client.update(model, self.sm, 0)
        self.assertEqual(result['navigation'][10], 1)
        self.assertNotIn('nav_map', result)
        buf = NS(width=256, height=256, data=bytes([3]) * 65536)
        client.client.recv.return_value = buf
        client.client.timestamp_eof, client.client.timestamp_sof = 10_200_000_000, 123
        result = client.update(model, self.sm, 0)
        self.assertTrue(np.all(result['nav_map'] == 3))
        self.assertEqual(model.set_nav_metadata.call_args.args[0], (123, 10_200_000_000, 10_700_000_000))

        # The same packed views previously contained live route and command data.
        views = {'nav_map': np.zeros((1, 1, 256, 256), np.float32), 'navigation': np.zeros((1, 47), np.float32),
                 'desire': np.zeros(8), 'traffic_convention': np.zeros(2), 'action_t': np.zeros(2)}
        ordinary = {'desire_pulse': np.zeros(8), 'traffic_convention': np.zeros(2), 'action_t': np.zeros(2)}
        prev_desire = np.zeros(8)
        fill_inputs(views, ordinary | result, prev_desire)
        self.assertTrue(views['nav_map'].any() and views['navigation'].any())

        self.params.get.return_value = False
        self.now = 10.5
        disabled = client.update(model, self.sm, 0)
        self.assertEqual(disabled, {})
        fill_inputs(views, ordinary | disabled, prev_desire)
        self.assertFalse(views['nav_map'].any() or views['navigation'].any())
        self.assertIsNone(client.image)
        model.set_nav_metadata.assert_called_with(None)

  def test_non_pv5_and_non_n16_do_not_read_or_apply_switch(self):
    self.params.get.return_value = False
    for pv5, identity in ((False, 'jetson'), (True, 'other')):
      with self.subTest(pv5=pv5, identity=identity):
        client = self.map_input(pv5=pv5)
        result = client.update(n16_model(identity), self.sm, 0)
        self.assertEqual(result['navigation'][10], 1)
        self.assertIs(result['nav_map'], client.image)
    self.params.get.assert_not_called()

  def test_older_registry_preserves_default_enabled(self):
    self.params.get.side_effect = KeyError
    result = self.map_input().update(n16_model('jetson'), self.sm, 0)
    self.assertEqual(result['navigation'][10], 1)
    self.assertTrue(result['nav_map'].any())


class TestPv5KrV8Navigation(unittest.TestCase):
  def setUp(self):
    self.now = 10.
    clock = patch.object(map_client.time, 'monotonic', side_effect=lambda: self.now)
    clock.start()
    self.addCleanup(clock.stop)
    self.sm = RouteMessages()
    self.params = Mock()
    self.params.get.return_value = True
    self.v8_sha = 'b' * 64
    self.specs = {
      'n16': {'sha256': 'a' * 64, 'checkpoint': 'shared/checkpoint'},
      'n16-kr-v8': {'sha256': self.v8_sha, 'checkpoint': 'shared/checkpoint'},
    }

  def make_client(self, *, pv5=True):
    client = map_client.MapInput(pv5=pv5, params=self.params)
    client.client = NS(is_connected=lambda: True, recv=Mock(return_value=None))
    client.image = np.ones((256, 256), np.uint8)
    client.image_time, client.image_time_ns, client.route_time = 9.95, 9_950_000_000, 123
    return client

  def make_model(self, sha):
    return NS(views={'nav_map': None, 'navigation': None}, spec=NS(sha256=sha), set_nav_metadata=Mock())

  def patches(self, *, effective='n16-kr-v8'):
    return (patch.object(map_client, 'model_spec', side_effect=lambda key: self.specs[key]),
            patch('openpilot.common.big_model_catalog.effective_id', return_value=effective))

  def test_selected_kr_v8_zeros_commands_and_retains_map_input(self):
    model_spec_patch, effective_patch = self.patches()
    with model_spec_patch, effective_patch as effective_mock:
      client = self.make_client()
      model = self.make_model(self.v8_sha)
      result = client.update(model, self.sm, 0.)
      client.update(model, self.sm, 0.)
    effective_mock.assert_called_once_with()
    self.assertEqual(result['navigation'].shape, (47,))
    self.assertFalse(result['navigation'].any())
    self.assertIs(result['nav_map'], client.image)
    self.params.get.assert_called_once_with(map_client.N16_NOO_PARAM, return_default=True)

  def test_selected_kr_v8_sha_mismatch_fails_closed(self):
    model_spec_patch, effective_patch = self.patches()
    with model_spec_patch, effective_patch:
      client = self.make_client()
      model = self.make_model('c' * 64)
      model.checkpoint = 'shared/checkpoint/12800'
      result = client.update(model, self.sm, 0.)
    self.assertEqual(result, {})
    self.assertIsNone(client.image)

  def test_n16_noo_killswitch_disables_kr_v8_map_and_commands(self):
    self.params.get.return_value = False
    model_spec_patch, effective_patch = self.patches()
    with model_spec_patch, effective_patch:
      client = self.make_client()
      model = self.make_model(self.v8_sha)
      result = client.update(model, self.sm, 0.)
    self.assertEqual(result, {})
    self.assertIsNone(client.image)
    model.set_nav_metadata.assert_called_with(None)

  def test_stock_path_does_not_apply_kr_v8_command_zeroing(self):
    model_spec_patch, effective_patch = self.patches()
    with model_spec_patch, effective_patch:
      client = self.make_client(pv5=False)
      model = self.make_model(self.v8_sha)
      result = client.update(model, self.sm, 0.)
    self.assertTrue(result['navigation'].any())
    self.assertIs(result['nav_map'], client.image)
