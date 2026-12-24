from types import SimpleNamespace as NS
from unittest import TestCase
from unittest.mock import patch

from openpilot.selfdrive.modeld.jetlink import live_handoff as handoff


def controls(now=10.):
  messages = {
    'carState': NS(canValid=True, canTimeout=False, stockAeb=False, cruiseState=NS(enabled=False),
                   vEgo=15., vEgoRaw=15., standstill=False, steeringPressed=False),
    'selfdriveState': NS(state='disabled', enabled=False, active=False),
    'carControl': NS(enabled=False, latActive=False, longActive=False),
  }
  return VehicleStates(messages, now)


class VehicleStates:
  def __init__(self, messages, now):
    self.messages = messages
    self.recv_time = dict.fromkeys(messages, now)
    self.logMonoTime = dict.fromkeys(messages, round(now * 1e9))
    self.valid = dict.fromkeys(messages, True)
    self.alive = dict.fromkeys(messages, True)
    self.update = lambda _: None

  def __getitem__(self, name):
    return self.messages[name]


def request(stage='requested', target='n16', sha256='b' * 64):
  return dict(token='a' * 32, target=target, sha256=sha256, source_commit='c' * 40, state=stage)


def ready(sha256):
  return dict(state='ready', transport='usb', sha256=sha256,
              peer=dict(carrot_host='jetson', carrot_source_commit='c' * 40, loaded=sha256))


class TestHandoff(TestCase):
  def test_moving_under_manual_control_allows_switch(self):
    self.assertTrue(handoff.disengaged(controls(), 10.04))

  def test_engagement_can_cruise_and_invalid_speed_block_switch(self):
    for service, field, value in (
      ('selfdriveState', 'state', 'preEnabled'),
      ('selfdriveState', 'active', True),
      ('carControl', 'enabled', True),
      ('carControl', 'latActive', True),
      ('carControl', 'longActive', True),
      ('carState', 'canValid', False),
      ('carState', 'canTimeout', True),
      ('carState', 'stockAeb', True),
      ('carState', 'vEgoRaw', float('nan')),
      ('carState', 'cruiseState', NS(enabled=True)),
    ):
      sm = controls()
      setattr(sm[service], field, value)
      with self.subTest(service=service, field=field):
        self.assertFalse(handoff.disengaged(sm, 10.01))

  def test_stale_future_and_invalid_messages_block_switch(self):
    for stamp, value in (('recv_time', 9.7), ('logMonoTime', 9_700_000_000),
                         ('logMonoTime', 10_200_000_000), ('alive', False), ('valid', False)):
      sm = controls()
      getattr(sm, stamp)['carState'] = value
      with self.subTest(stamp=stamp, value=value):
        self.assertFalse(handoff.disengaged(sm, 10.01))

  def test_status_requires_exact_live_identity(self):
    req = request('ready')
    self.assertTrue(handoff.ready_for(ready(req['sha256']), req, req['sha256']))
    self.assertFalse(handoff.ready_for(ready('d' * 64), req, req['sha256']))
    for name, value in (('carrot_host', 'mac'), ('loaded', 'd' * 64), ('carrot_source_commit', 'd' * 40)):
      status = ready(req['sha256'])
      status['peer'][name] = value
      self.assertFalse(handoff.ready_for(status, req, req['sha256']))
    self.assertFalse(handoff.ready_for(dict(ready(req['sha256']), transport='ios'), req, req['sha256']))

  def test_post_inference_sample_revokes_on_engagement(self):
    owner = handoff.LiveHandoff()
    owner.calibrated, owner.camera_eof, owner.sm = True, 10., controls()
    req = request()
    owner.sm.update = lambda _: setattr(owner.sm['carControl'], 'latActive', True)
    with patch.object(handoff.time, 'monotonic', return_value=10.02):
      self.assertFalse(owner.after_inference(req, ('requested',)))

  def test_missing_request_preserves_hold_but_cannot_prove_transition(self):
    owner = handoff.LiveHandoff()
    owner.calibrated, owner.camera_eof, owner.sm = True, 10., controls()
    owner.request = request()
    with patch.object(handoff.time, 'monotonic', return_value=10.02), patch.object(handoff.live, 'request', return_value=None):
      self.assertFalse(owner.after_inference(owner.request, ('requested',)))
      self.assertEqual(owner.request['state'], 'requested')

  def test_changed_target_with_same_token_cannot_pass_post_inference(self):
    owner = handoff.LiveHandoff()
    owner.calibrated, owner.camera_eof, owner.sm = True, 10., controls()
    initial = request()
    replacement = request(target='flip-flop', sha256='d' * 64)
    with patch.object(handoff.time, 'monotonic', return_value=10.02), patch.object(handoff.live, 'request', return_value=replacement):
      self.assertFalse(owner.after_inference(initial, ('requested',)))

class TestPublication(TestCase):
  def setUp(self):
    import sys
    import numpy as np
    from openpilot.selfdrive.modeld.jetlink import model

    self.model_module = model
    self.output = {'plan': np.ones((1, 33, 15), np.float32)}
    self.old = 'd' * 64
    self.req = request()
    self.actions = []
    self.owner = handoff.LiveHandoff()
    self.owner.request, self.owner.sm = self.req, controls()
    self.owner.calibrated, self.owner.camera_eof = True, 10.
    self.model = object.__new__(model.JoiningModel)
    self.model.live_handoff = self.owner
    self.model.warp = NS()
    self.model.preparation = self.model.connection = None
    self.model.small = NS(run=lambda *args: self.output, reset=lambda: self.actions.append('small_reset'))
    self.model.small_runs = 3
    self.model.active = self.model.ready = True
    self.model.join_allowed = False
    self.model.next_status = self.model.next_join = 0.
    self.model.spec = NS(sha256=self.old)
    self.model.client = NS(close=lambda: self.actions.append('closed'))
    self.inputs = {'desire_pulse': np.zeros(8)}
    self.enterContext(patch.object(handoff.time, 'monotonic', return_value=10.02))
    self.enterContext(patch.object(model, 'state', side_effect=lambda: ready(self.old)))
    self.enterContext(patch.object(handoff.live, 'request', side_effect=lambda: self.req))
    self.enterContext(patch.object(handoff.live, 'ack', side_effect=self.record_ack))
    cloudlog = NS(exception=lambda *args: None, warning=lambda *args: None)
    self.enterContext(patch.dict(sys.modules, {'openpilot.common.swaglog': NS(cloudlog=cloudlog)}))

  def record_ack(self, request, stage):
    self.actions.append(stage)
    return True

  def run_frame(self):
    return self.model.run({}, {}, self.inputs, False)

  def test_switch_notice_requires_a_valid_external_to_internal_publication(self):
    self.run_frame()
    self.assertIsNone(getattr(self.model, 'model_switch_internal_at', None))
    self.model.live_output_published(False)
    self.assertTrue(self.model.active)
    self.assertIsNone(getattr(self.model, 'model_switch_internal_at', None))
    self.run_frame()
    self.model.live_output_published(True)
    self.assertEqual(self.model.model_switch_internal_at, 10.02)
    with patch.object(handoff.time, 'monotonic', return_value=10.09):
      self.owner.publication = (self.req, 'internal')
      self.model.live_output_published(True)
      self.assertEqual(self.model.model_switch_internal_at, 10.02)

  def test_close_and_internal_ack_wait_for_publication(self):
    self.assertIs(self.run_frame(), self.output)
    self.assertTrue(self.model.active)
    self.assertEqual(self.actions, ['small_reset'])
    self.model.live_output_published(True)
    self.assertIsNone(self.model.client)
    self.assertFalse(self.model.active)
    self.assertEqual(self.actions, ['small_reset', 'closed', 'internal'])

  def test_invalid_publication_does_not_retire_old_client(self):
    self.assertIs(self.run_frame(), self.output)
    self.model.live_output_published(False)
    self.assertTrue(self.model.active)
    self.assertEqual(self.actions, ['small_reset'])

  def test_reengagement_cancels_pending_candidate_without_changing_legacy_join(self):
    self.req = self.owner.request = request('ready')
    self.model.active, self.model.client = False, None
    self.model.connection = NS(close=lambda: self.actions.append('cancelled'))
    self.owner.sm['carControl'].enabled = True
    with patch.object(self.model_module, 'state', return_value=ready(self.req['sha256'])):
      self.assertIs(self.run_frame(), self.output)
    self.assertEqual(self.actions, ['cancelled'])
    self.assertIsNone(self.model.connection)
    self.assertFalse(self.model.join_allowed)

  def test_first_target_publication_acks_active(self):
    self.req = self.owner.request = request('ready')
    self.model.active = False
    self.owner.publication = (self.req, 'external')
    self.model.live_output_published(False)
    self.assertFalse(self.model.active)
    self.assertEqual(self.actions, [])
    self.owner.publication = (self.req, 'external')
    self.model.live_output_published(True)
    self.assertTrue(self.model.active)
    self.assertEqual(self.actions, ['active'])

  def candidate(self, spec, stage='ready'):
    from concurrent.futures import Future
    from openpilot.selfdrive.modeld.jetlink.model import SPEC
    import numpy as np

    self.req = self.owner.request = request(stage, sha256=spec.sha256)
    self.model.active, self.model.client = False, None
    self.model.spec = SPEC
    self.model.prev_desire = np.zeros(8, np.float32)
    self.model.frame = self.model.source_sof = 0
    self.model.last_slow_log = 0.
    self.model.warp = lambda *args, prepare=None, output_buffer=None: prepare()
    self.model.parser = None
    future = Future()
    self.model.connection = NS(future=future, close=lambda: self.actions.append('cancelled'))
    client = NS(spec=spec, image_buffer=lambda: None, close=lambda: self.actions.append('closed'))
    future.set_result(client)
    self.enterContext(patch.object(self.model_module, 'state', return_value=ready(spec.sha256)))
    self.enterContext(patch.object(self.model_module, 'fill_inputs'))
    return client

  def test_retargeted_usb_profile_cannot_join_on_ordinary_boot_permission(self):
    from jetlink.spec import ModelSpec
    from openpilot.common.big_model_catalog import model_spec

    client = self.candidate(ModelSpec.from_dict(model_spec('springbok')))
    client.pv5_live_only = True
    self.model.live_handoff = None
    self.model.join_allowed = True
    self.assertIs(self.run_frame(), self.output)
    self.assertEqual(self.actions, ['closed'])
    self.assertIsNone(self.model.client)
    self.assertIn('requires a live handoff', self.model.error)

  def test_handshake_rejects_wrong_contract_with_right_sha(self):
    from dataclasses import replace
    from jetlink.spec import ModelSpec
    from openpilot.common.big_model_catalog import model_spec

    spec = ModelSpec.from_dict(model_spec('n16'))
    wrong = replace(spec, nbytes=spec.nbytes + 1)
    self.candidate(wrong)
    self.assertIs(self.run_frame(), self.output)
    self.assertEqual(self.actions, ['closed', 'failed'])
    self.assertIsNone(self.model.client)

  def assert_candidate_reconnects(self, connection, prediction):
    self.assertIsNone(self.model.client)
    self.assertIsNone(self.owner.failed)
    self.assertIsNone(self.owner.publication)
    self.assertFalse(self.model.active)
    self.assertAlmostEqual(self.model.next_join, 15.02)
    with patch.object(self.model_module, 'ClientConnection', return_value=connection) as connect:
      self.assertIs(self.run_frame(), self.output)
      connect.assert_not_called()
      with patch.object(handoff.time, 'monotonic', return_value=15.03):
        self.owner.sm = controls(now=15.01)
        self.owner.camera_eof = 15.01
        self.assertIs(self.run_frame(), self.output)  # Install contract before first Jetson frame.
        self.assertIs(self.run_frame(), prediction)
        self.assertFalse(self.model.active)
        self.assertTrue(self.model.live_output_admissible(True))
        self.model.live_output_published(True)
      connect.assert_called_once_with()
    self.assertTrue(self.model.active)
    self.assertEqual(self.actions[-1], 'active')

  def test_ready_candidate_reconnects_after_ipc_handshake_timeout(self):
    from concurrent.futures import Future
    import numpy as np
    from jetlink.spec import ModelSpec
    from openpilot.common.big_model_catalog import model_spec

    spec = ModelSpec.from_dict(model_spec('n16'))
    client = self.candidate(spec)
    connection = self.model.connection
    client.infer = lambda *args, **kwargs: np.zeros(spec.output_nelem, np.float32)
    prediction = {'plan': np.zeros((1, 33, 15))}
    self.enterContext(patch.object(self.model_module, 'parse_outputs', return_value=prediction))
    failed = Future()
    failed.set_exception(TimeoutError('IPC HELLO timeout'))
    self.model.connection = NS(future=failed)

    self.assertIs(self.run_frame(), self.output)
    self.assertEqual(self.actions, [])
    self.assert_candidate_reconnects(connection, prediction)

  def test_ready_candidate_reconnects_after_ipc_inference_disconnect(self):
    from concurrent.futures import Future
    import numpy as np
    from jetlink.spec import ModelSpec
    from openpilot.common.big_model_catalog import model_spec

    spec = ModelSpec.from_dict(model_spec('n16'))
    client = self.candidate(spec)
    prediction = {'plan': np.zeros((1, 33, 15))}
    self.enterContext(patch.object(self.model_module, 'parse_outputs', return_value=prediction))

    def disconnected(*args, **kwargs):
      raise ConnectionError('IPC disconnected')

    client.infer = disconnected
    self.assertIs(self.run_frame(), self.output)
    self.assertIs(self.run_frame(), self.output)
    self.assertEqual(self.actions, ['closed'])
    connected = Future()
    connected.set_result(NS(spec=spec, image_buffer=lambda: None, close=client.close,
                            infer=lambda *args, **kwargs: np.zeros(spec.output_nelem, np.float32)))
    self.assert_candidate_reconnects(NS(future=connected), prediction)

  def test_ready_candidate_does_not_retry_invalid_inference_reply(self):
    from jetlink.spec import ModelSpec
    from openpilot.common.big_model_catalog import model_spec

    client = self.candidate(ModelSpec.from_dict(model_spec('n16')))

    def invalid(*args, **kwargs):
      raise ValueError('nonfinite inference reply')

    client.infer = invalid
    self.assertIs(self.run_frame(), self.output)
    self.assertIs(self.run_frame(), self.output)
    self.assertEqual(self.actions, ['failed', 'closed'])
    self.assertEqual(self.owner.failed, self.req['token'])

  def test_target_output_is_rejected_if_control_engages_during_inference(self):
    from jetlink.spec import ModelSpec
    from openpilot.common.big_model_catalog import model_spec
    import numpy as np

    spec = ModelSpec.from_dict(model_spec('n16'))
    client = self.candidate(spec)
    self.enterContext(patch.object(self.model_module, 'parse_outputs', return_value={'plan': np.zeros((1, 33, 15))}))

    def infer(*args, **kwargs):
      self.owner.sm['carControl'].longActive = True
      return np.zeros(spec.output_nelem, np.float32)

    client.infer = infer
    self.assertIs(self.run_frame(), self.output)  # Install spec, then rebuild target inputs.
    self.assertIs(self.run_frame(), self.output)
    self.assertEqual(self.actions, ['closed'])
    self.assertFalse(self.model.active)
    self.assertIsNone(self.owner.publication)

  def test_target_waits_until_its_own_first_valid_publication(self):
    from jetlink.spec import ModelSpec
    from openpilot.common.big_model_catalog import model_spec
    import numpy as np

    spec = ModelSpec.from_dict(model_spec('n16'))
    client = self.candidate(spec)
    prediction = {'plan': np.zeros((1, 33, 15))}
    self.enterContext(patch.object(self.model_module, 'parse_outputs', return_value=prediction))
    client.infer = lambda *args, **kwargs: np.zeros(spec.output_nelem, np.float32)
    self.assertIs(self.run_frame(), self.output)
    self.assertIs(self.run_frame(), prediction)
    self.assertFalse(self.model.active)
    self.assertEqual(self.actions, [])
    self.model.live_output_published(True)
    self.assertTrue(self.model.active)
    self.assertEqual(self.actions, ['active'])

  def test_control_engagement_before_bus_send_preserves_previous_backend(self):
    self.assertIs(self.run_frame(), self.output)
    self.owner.sm['carControl'].latActive = True
    self.assertFalse(self.model.live_output_admissible(True))
    self.assertTrue(self.model.active)
    self.assertIsNotNone(self.model.client)
    self.assertEqual(self.actions, ['small_reset'])

  def test_unpublishable_target_candidate_closes_without_active_ack(self):
    self.req = self.owner.request = request('ready')
    self.model.active = False
    self.owner.publication = (self.req, 'external')
    self.assertFalse(self.model.live_output_admissible(False))
    self.assertFalse(self.model.active)
    self.assertIsNone(self.model.client)
    self.assertEqual(self.actions, ['closed'])

  def test_engagement_revokes_held_internal_proof_before_throttle(self):
    self.assertIs(self.run_frame(), self.output)
    self.model.live_output_published(True)
    self.owner.sm['selfdriveState'].enabled = True
    self.assertIs(self.run_frame(), self.output)
    self.assertEqual(self.actions[-2:], ['internal', 'waiting_control'])
    self.assertFalse(self.model.active)


  def active_reconnect(self):
    import numpy as np
    from jetlink.spec import ModelSpec
    from openpilot.common.big_model_catalog import model_spec

    spec = ModelSpec.from_dict(model_spec('n16'))
    client = self.candidate(spec, 'active')
    self.model.join_allowed = True
    self.owner.sm['carState'].steeringPressed = True
    prediction = {'plan': np.zeros((1, 33, 15))}
    self.enterContext(patch.object(self.model_module, 'parse_outputs', return_value=prediction))
    client.infer = lambda *args, **kwargs: np.zeros(spec.output_nelem, np.float32)
    return client, prediction

  def test_active_reconnect_requires_legacy_gate_and_current_disengagement(self):
    for legacy_allowed, engaged in ((False, False), (True, True)):
      with self.subTest(legacy_allowed=legacy_allowed, engaged=engaged):
        self.active_reconnect()
        self.model.join_allowed = legacy_allowed
        self.owner.sm['carControl'].longActive = engaged
        self.assertIs(self.run_frame(), self.output)
        self.assertFalse(self.model.active)
        self.assertIsNone(self.model.client)

  def test_active_reconnect_rechecks_controls_after_candidate_output(self):
    client, _ = self.active_reconnect()
    infer = client.infer

    def engage_during_inference(*args, **kwargs):
      self.owner.sm['carControl'].longActive = True
      return infer(*args, **kwargs)

    client.infer = engage_during_inference
    self.assertIs(self.run_frame(), self.output)
    self.assertIs(self.run_frame(), self.output)
    self.assertFalse(self.model.active)
    self.assertIsNone(self.model.client)
    self.assertIsNone(self.owner.publication)

  def test_active_reconnect_waits_for_candidate_publication_and_releases_subscriber(self):
    _, prediction = self.active_reconnect()
    self.assertIs(self.run_frame(), self.output)
    self.assertIs(self.run_frame(), prediction)
    self.assertFalse(self.model.active)
    self.assertTrue(self.model.live_output_admissible(True))
    self.model.live_output_published(True)
    self.assertTrue(self.model.active)
    self.assertIsNone(self.owner.sm)

  def test_active_reconnect_rechecks_legacy_gate_before_publication(self):
    _, prediction = self.active_reconnect()
    self.assertIs(self.run_frame(), self.output)
    self.assertIs(self.run_frame(), prediction)
    self.owner.sm['carState'].steeringPressed = False
    self.assertFalse(self.model.live_output_admissible(True))
    self.assertFalse(self.model.active)
    self.assertIsNone(self.model.client)

  def test_established_external_client_does_not_poll_transition_subscriber(self):
    client, prediction = self.active_reconnect()
    self.model.client, self.model.spec = client, client.spec
    self.model.connection, self.model.active = None, True
    self.owner.sm = None
    self.model.prev_desire[:] = 0
    self.model.packed = self.output['plan'].reshape(-1)
    self.model.views = {}
    self.model.reset = True
    self.assertIs(self.run_frame(), prediction)
    self.assertTrue(self.model.active)
    self.assertIsNone(self.owner.sm)
