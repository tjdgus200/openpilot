"""Offline USB owner tests with genuine PV5 catalog specs and boot-local IPC."""
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import sys
import unittest
from unittest.mock import Mock, patch

import numpy as np

from openpilot.common import big_model_catalog as catalog, pv5_live_switch as live
from openpilot.selfdrive.modeld.jetlink import live_engine as engine
from jetlink.spec import ModelSpec


def spec(key):
  return ModelSpec.from_dict(catalog.model_spec(key))


class EngineTests(unittest.TestCase):
  def setUp(self):
    root = Path(self.enterContext(TemporaryDirectory()))
    self.enterContext(patch.object(live, 'ROOT', root))
    self.enterContext(patch.object(catalog, 'storage', return_value=root / 'models'))
    self.enterContext(patch.object(live, 'Path', return_value=SimpleNamespace(is_file=lambda: True)))
    self.enterContext(patch.object(catalog, 'effective_id', return_value='n16'))
    self.enterContext(patch.object(catalog, 'last_vehicle_is_pv5', return_value=True))
    self.enterContext(patch.object(live, 'time', SimpleNamespace(monotonic=lambda: 10.)))
    self.peer = dict(carrot_source_commit=live.pins()['n16'][0], carrot_host='jetson',
                     carrot_internal_update_v1=True, loaded=spec('n16').sha256)
    self.usb = Mock(spec=['ensure_engine', 'state', 'infer', 'spec', 'project_output', 'map_sender'])
    self.usb.spec = spec('n16')
    self.attached = Mock(return_value=True)
    self.publish = Mock()
    self.pick('flip-flop')

  def pick(self, key):
    self.target = spec(key)
    catalog.atomic_json(live.ROOT / live.STATUS, dict(state='ready', transport='usb', updated=10.,
                                                       sha256=self.usb.spec.sha256, peer=self.peer))
    self.item = live.selection(key)
    catalog.atomic_json(live.ROOT / live.REQUEST, self.item)
    self.usb.ensure_engine.side_effect = self.load
    self.usb.infer.side_effect = self.infer
    self.usb.state.return_value = dict(loaded=self.target.sha256, engine_state='ready')

  def load(self, sha, size, *, frame_skip, build_timeout, should_stop):
    self.assertEqual((sha, size, frame_skip), (self.target.sha256, self.target.nbytes, self.target.frame_skip))
    self.assertFalse(should_stop())
    self.assertEqual(live.request()['state'], 'loading')
    self.usb.spec = self.target
    return self.target

  def infer(self, images, context, frame, *, reset):
    self.assertFalse(self.usb.project_output)
    self.assertIsNone(self.usb.map_sender)
    self.assertTrue(reset)
    self.assertEqual(images.shape, self.target.warped_shape)
    self.assertEqual(context.size, self.target.wire_packed_nelem)
    return np.zeros(self.target.wire_output_nelem, np.float32)

  def switch(self):
    return engine.switch(self.usb, self.peer, self.attached, self.publish)

  def test_all_paired_graphs_roundtrip_with_resident_reconnect(self):
    for key in (*live.MODELS[1:], 'n16'):
      with self.subTest(key=key):
        if key != 'flip-flop':
          self.pick(key)
        self.assertTrue(live.ack(self.item, 'internal'))
        self.assertEqual(self.switch(), self.target)
        self.assertEqual(self.usb.infer.call_count, 10)
        self.assertEqual([call.args[2] for call in self.usb.infer.call_args_list], list(range(10)))
        self.usb.infer.reset_mock()
        self.assertEqual(live.request()['state'], 'ready')
        self.peer.update(loaded=self.target.sha256)
        self.assertEqual(engine.resume_spec(self.peer, spec('n16')), self.target)
        live.ack(self.item, 'active')
        self.assertIsNone(self.switch())
    self.assertEqual(self.usb.ensure_engine.call_count, len(live.MODELS))

  def test_no_engine_request_without_internal_ownership(self):
    for state in ('waiting_control', 'internal'):
      live.ack(self.item, state)
      if state == 'internal':
        self.attached.return_value = False
      self.assertIsNone(self.switch())
    self.attached.return_value = True
    self.peer['carrot_source_commit'] = 'd' * 40
    self.assertIsNone(self.switch())
    self.usb.ensure_engine.assert_not_called()

  def assert_failed(self, reason):
    live.ack(self.item, 'internal')
    with self.assertRaises(engine.RuntimeHandoff):
      self.switch()
    self.assertEqual(live.request()['state'], 'failed')
    self.assertEqual(live.request()['reason'], reason)
    self.assertIsNone(self.switch())

  def test_missing_on_ssd_never_uploads_or_rejoins(self):
    self.usb.ensure_engine.side_effect = engine.EngineMissing('absent')
    self.assert_failed('not_cached')
    self.assertNotIn('onnx_path', self.usb.ensure_engine.call_args.kwargs)
    self.usb.infer.assert_not_called()

  def test_same_digest_wrong_contract(self):
    self.usb.ensure_engine.side_effect = lambda *a, **kw: replace(self.target, nbytes=3)
    self.assert_failed('validation')
    self.usb.infer.assert_not_called()

  def test_failed_warmup(self):
    self.usb.infer.side_effect = lambda *a, **kw: np.full(self.target.wire_output_nelem, np.nan)
    self.assert_failed('validation')
    self.usb.state.assert_not_called()

  def test_mismatched_final_telemetry(self):
    self.usb.state.return_value = dict(loaded=self.peer['loaded'], engine_state='ready')
    self.assert_failed('validation')

  def test_device_disconnect(self):
    self.usb.infer.side_effect = ConnectionError()
    self.assert_failed('disconnected')

  def test_interrupted_engine_is_not_autoactivated(self):
    live.record(live.ENGINE, self.item, 'loading')
    self.assertEqual(engine.resume_spec(self.peer, spec('n16')), spec('n16'))
    self.assertEqual(live.request()['reason'], 'disconnected')

  @unittest.skipUnless(sys.platform.startswith('linux'), 'Linux Jetlink daemon')
  def test_usb_owner_replaces_local_handshake_only_after_validated_warmup(self):
    import json
    from openpilot.selfdrive.modeld.jetlink import daemon, park_update
    from tools.jetlink import model_library

    self.enterContext(patch.dict(sys.modules, {
      'openpilot.common.params': SimpleNamespace(Params=SimpleNamespace),
      'openpilot.common.swaglog': SimpleNamespace(cloudlog=SimpleNamespace(event=object())),
    }))
    self.enterContext(patch.object(park_update, 'Watcher', return_value=SimpleNamespace(tick=lambda _: None)))
    self.enterContext(patch.object(model_library, 'Client'))
    self.enterContext(patch.object(daemon, 'Path', return_value=SimpleNamespace(is_file=lambda: True)))
    self.enterContext(patch.object(daemon, 'session_mode', return_value='usb'))
    self.enterContext(patch.object(daemon, 'jetson_nav_preview', return_value=None))
    self.enterContext(patch.object(daemon, 'update_affinity'))
    publish = self.enterContext(patch.object(daemon, 'publish'))
    hello = []
    self.enterContext(patch.object(daemon, 'host_attached', side_effect=lambda: not hello))
    self.enterContext(patch.object(daemon, 'send', side_effect=lambda conn, data: hello.append(json.loads(data))))
    self.usb.output_projection_available = False
    self.usb.last_state = {}
    self.assertTrue(live.ack(self.item, 'internal'))

    class Connection:
      def __enter__(inner):
        return inner

      def __exit__(inner, *args):
        pass

      def settimeout(inner, value):
        self.assertEqual(self.usb.infer.call_count, 10)
        self.assertEqual(live.request()['state'], 'ready')

    daemon._serve_local(SimpleNamespace(accept=lambda: (Connection(), None)), self.usb, self.peer, None, None)
    self.assertEqual([call.args[0] for call in publish.call_args_list], ['loading', 'ready'])
    self.assertEqual(publish.call_args.kwargs['spec'], self.target)
    self.assertTrue(hello[0]['pv5_live_only'])
    self.assertEqual(hello[0]['peer']['loaded'], self.target.sha256)
    self.assertEqual(ModelSpec.from_dict(hello[0]['spec']), self.target)
    self.assertNotEqual(self.peer['loaded'], self.target.sha256)

  def test_pending_load_cannot_be_silently_replaced(self):
    live.record(live.ENGINE, self.item, 'loading')
    for key in ('springbock', 'ctv3m'):
      with self.assertRaises(ValueError):
        live.selection(key)
    self.assertEqual(live.request()['token'], self.item['token'])
