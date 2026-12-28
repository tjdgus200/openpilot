"""Offline changes during a real PV5 picker and a simulated USB gate."""
from contextlib import nullcontext
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch

from openpilot.common import big_model_catalog as catalog, pv5_live_switch as live
from openpilot.selfdrive.modeld.jetlink import startup


class QueuedSelection(unittest.TestCase):
  def setUp(self):
    root = Path(self.enterContext(tempfile.TemporaryDirectory()))
    marker = root / 'TICI'
    marker.touch()
    for module in (catalog, live):
      self.enterContext(patch.object(module, 'Path', lambda p: marker if p == '/TICI' else Path(p)))
    self.enterContext(patch.object(catalog, 'storage', lambda: root / 'models'))
    self.enterContext(patch.object(catalog, 'boot_id', lambda: 'test-boot'))
    self.enterContext(patch.object(catalog, 'last_vehicle_is_pv5', lambda: True))
    self.enterContext(patch.object(live, 'ROOT', root / 'ipc'))
    self.now = 100.
    self.enterContext(patch.object(live, 'time', NS(monotonic=lambda: self.now)))
    catalog.atomic_json(catalog.storage() / 'selection.json', dict(selected='impala'))
    self.assertEqual(catalog.freeze_boot(), 'impala')
    self.impala = catalog.usb_release('impala')
    self.spring = catalog.usb_release('springbok')

  def ready(self, host='impala', loaded=None, **changes):
    source, digest = live.pins()[host]
    digest = live.pins()[loaded][1] if loaded else digest
    peer = dict(carrot_host='jetson', carrot_internal_update_v1=True, carrot_source_commit=source, loaded=digest)
    status = dict(updated=self.now, state='ready', transport='usb', sha256=digest, peer=peer)
    catalog.atomic_json(live.ROOT / live.STATUS, status | changes)
    return peer

  def status(self):
    result = dict(selected=catalog.preferences()['selected'], effective=catalog.effective_id(), reboot_required=True)
    live.describe(result)
    return result

  def test_save_during_rollback_then_reconnect(self):
    self.ready(state='updating')
    catalog.select('springbok')
    self.assertTrue(self.status().get('switch_pending'))
    self.assertFalse(self.status()['reboot_required'])
    self.assertIsNone(live.request())
    for changes in ({'updated': self.now - 4}, {'transport': 'tcp'}, {'state': 'loading'}):
      self.ready(**changes)
      live.reconcile()
      self.assertIsNone(live.request())
    self.ready()
    live.reconcile()
    item = live.request()
    self.assertEqual(item['target'], 'springbok')
    live.reconcile()
    self.assertEqual(live.request()['token'], item['token'])
    self.assertFalse(self.status().get('switch_pending'))
    self.assertTrue(self.status()['live_switch']['deferred'])
    self.assertEqual(catalog.effective_id(), 'impala')

  def test_loading_is_not_interrupted_last_choice_wins(self):
    self.ready()
    catalog.select('n16')
    old = live.request()
    live.record(live.ENGINE, old, 'loading')
    self.ready(state='loading')
    for key in ('ctv3m', 'springbok'):
      catalog.select(key)
      self.assertEqual(catalog.preferences()['selected'], key)
      self.assertEqual(live.request()['token'], old['token'])
      self.assertTrue(self.status().get('switch_pending'))
    self.ready(loaded='n16')
    live.reconcile()
    self.assertEqual(live.request()['token'], old['token'])
    live.record(live.ENGINE, old, 'ready')
    live.reconcile()
    self.assertEqual(live.request()['target'], 'springbok')
    self.assertFalse(live.ack(old, 'active'))

  def test_disconnect_retries_after_fresh_hello_only_and_not_permanent_failures(self):
    self.ready()
    catalog.select('springbok')
    old = live.request()
    live.record(live.ENGINE, old, 'failed', 'disconnected')
    live.reconcile()
    self.assertEqual(live.request()['token'], old['token'])
    self.now += 2.
    self.ready()
    live.reconcile()
    new = live.request()
    self.assertNotEqual(new['token'], old['token'])
    for reason in ('not_cached', 'validation', 'internal_failed', 'load_failed'):
      live.record(live.ENGINE, new, 'failed', reason)
      self.now += 10.
      self.ready()
      live.reconcile()
      self.assertEqual(live.request()['token'], new['token'])
    catalog.select('springbok')
    self.assertNotEqual(live.request()['token'], new['token'])

  def test_ssd_cache_miss_rearms_only_on_matching_negotiated_completion(self):
    peer = self.ready()
    catalog.select('springbok')
    miss = live.request()
    live.record(live.ENGINE, miss, 'failed', 'not_cached')
    live.reconcile(cached='springbok')
    self.assertEqual(live.request()['token'], miss['token'])
    self.assertTrue(self.status()['reboot_required'])
    peer['pv5_ssd_v1'] = True
    self.ready(peer=peer)
    self.assertFalse(self.status()['reboot_required'])
    self.assertEqual(self.status()['live_switch']['state'], 'waiting_ssd')
    live.reconcile(cached='impala')
    self.assertEqual(live.request()['token'], miss['token'])
    live.reconcile(cached='springbok')
    retry = live.request()
    self.assertNotEqual(retry['token'], miss['token'])
    self.assertTrue(retry['deferred'])
    self.assertEqual(retry['target'], 'springbok')
    live.record(live.ENGINE, retry, 'failed', 'validation')
    live.reconcile(cached='springbok')
    self.assertEqual(live.request()['token'], retry['token'])

  def test_rollback_selects_new_release_at_next_idle_gate(self):
    from tools.jetlink import usb_release_client as usb, pv5_color_source
    from openpilot.common import jetlink_maintenance as maintenance
    sent, uploads = [], []
    state = ['checking']
    def status():
      return {'carrot_update': {'state': state[0], 'failure_reason': 'rollback', 'failure_stage': 'installing'}}
    def send(_, seq, body):
      if body.get('pause'):
        return
      sent.append(body.get('manifest', body))
      if len(sent) == 1:
        catalog.select('springbok')
        state[0] = 'installing'
      elif len(sent) == 2:
        state[0] = 'failed'
      else:
        state[0] = 'ready'
    client = NS(t=NS(send_json=send), _next_seq=lambda: 1, state=status)
    peer = dict(carrot_host='jetson', carrot_boot_update_v1=True, carrot_internal_update_v1=True,
                carrot_usb_sha256_v1=True, carrot_usb_sha256_check_v1=True, engine_state='none', loaded=None,
                usb_source_commit=self.spring['source_commit'])
    self.enterContext(patch.dict(sys.modules, {'openpilot.common.params': NS(Params=lambda: NS(get_bool=lambda k: k == 'IsOffroad'))}))
    self.enterContext(patch.object(maintenance, 'lease', lambda: NS(allowed=lambda: False)))
    self.enterContext(patch.object(startup, 'selected_release', return_value=self.impala))
    self.enterContext(patch.object(startup, 'bulk_scheduling', nullcontext))
    self.enterContext(patch.object(usb, 'available', return_value=True))
    self.enterContext(patch.object(usb, 'upload', lambda c, m, *args, **kwargs: uploads.append(m)))
    for _ in range(2):
      with self.assertRaises(startup.RuntimeHandoff):
        startup.wait_for_boot_update(client, peer, None, lambda: True, lambda *a, **k: None, sleep=lambda dt: None)
      if state[0] == 'ready':
        break
    self.assertEqual(sent, [self.impala, self.impala, self.spring])
    self.assertEqual(uploads, [self.impala, pv5_color_source.source_manifest(self.impala)])
    self.assertEqual(catalog.effective_id(), 'impala')

  def test_confirmed_return_binds_host_without_rewriting_mobile_boot(self):
    from openpilot.selfdrive.modeld.jetlink import live_engine, park_update, pv5_profile
    from jetlink.spec import ModelSpec
    self.ready(state='updating')
    catalog.select('springbok')
    peer = self.ready('springbok')
    peer[park_update.CAPABILITY] = True
    impala = ModelSpec.from_dict(catalog.model_spec('impala'))
    spring = ModelSpec.from_dict(catalog.model_spec('springbok'))
    with patch('openpilot.common.jetson_model.selected_release', return_value=self.impala):
      park_update.wait_for_running_update(NS(), peer, NS(), lambda: False, None)
      self.assertEqual(live.host_id(), 'springbok')
      self.assertEqual(live_engine.resume_spec(peer, impala), spring)
      self.assertIsNone(park_update.Watcher(peer, NS()).changed_manifest(impala))
    self.assertEqual(catalog.freeze_boot(), 'impala')
    live.reconcile()
    req = live.request()
    self.assertEqual(req['target'], 'springbok')
    self.assertTrue(live_engine.paired(peer, req))
    self.assertFalse(live_engine.paired(peer | dict(carrot_source_commit=self.impala['source_commit']), req))
    self.assertEqual(self.status()['live_switch']['state'], 'requested')
    self.assertTrue(live.record(live.ENGINE, req, 'ready'))
    self.assertTrue(live.ack(req, 'active'))
    catalog.atomic_json(live.ROOT / 'carrot-jetlink-model.json', dict(active=True, updated=self.now, sha256=spring.sha256))
    self.assertEqual(self.status()['effective'], 'springbok')
    self.assertFalse(pv5_profile.bind(self.ready('impala')))
    self.assertEqual(live.host_id(), 'impala')

  def test_rejected_identity_and_unsupported_models_stay_boot_only(self):
    from openpilot.selfdrive.modeld.jetlink import pv5_profile
    peer = self.ready('springbok')
    self.assertFalse(pv5_profile.bind(peer))
    catalog.select('springbock')
    self.assertIsNone(pv5_profile.gate_target(self.impala))
    self.assertFalse(self.status().get('switch_pending'))
    self.assertFalse(pv5_profile.bind(peer))
    catalog.select('springbok')
    for change in ({'carrot_host': 'mac'}, {'carrot_source_commit': 'a' * 40}, {'carrot_internal_update_v1': False}):
      self.assertFalse(pv5_profile.bind(peer | change))
    with patch.object(catalog, 'last_vehicle_is_pv5', return_value=False):
      self.assertFalse(pv5_profile.bind(peer))
      self.assertIsNone(pv5_profile.gate_target(self.impala))
    self.assertIsNone(pv5_profile.gate_target(self.spring))
    self.assertEqual(live.host_id(), 'impala')

  def test_superseded_install_does_not_discard_last_pick(self):
    from openpilot.selfdrive.modeld.jetlink import pv5_profile
    catalog.select('springbok')
    pv5_profile.remember('springbok')
    catalog.select('ctv3m')
    peer = self.ready('springbok')
    self.assertTrue(pv5_profile.bind(peer))
    live.reconcile()
    self.assertEqual(live.request()['target'], 'ctv3m')
    self.assertEqual(live.request()['source_commit'], self.spring['source_commit'])
    with patch.object(catalog, 'boot_id', return_value='different-boot'):
      self.assertFalse(pv5_profile.bind(peer))

  def test_deferred_switch_requires_fresh_park_and_disabled_controls(self):
    from openpilot.selfdrive.modeld.jetlink import live_handoff
    from test_live_handoff import controls
    catalog.select('springbok')
    self.ready()
    live.reconcile()
    owner = live_handoff.LiveHandoff()
    owner.request = live.request()
    owner.calibrated, owner.camera_eof, owner.sm = True, 10., controls()
    with patch.object(live_handoff.time, 'monotonic', return_value=10.02):
      self.assertFalse(owner.can_switch())
      car = owner.sm['carState']
      car.gearShifter, car.vEgo, car.vEgoRaw, car.standstill = 'park', 0., 0., True
      self.assertTrue(owner.can_switch())
      for field, bad in (('gearShifter', 'drive'), ('standstill', False), ('vEgo', .2), ('vEgoRaw', .1), ('canValid', False)):
        with patch.object(car, field, bad):
          self.assertFalse(owner.can_switch())
      owner.sm['carControl'].latActive = True
      self.assertFalse(owner.can_switch())

  def test_previous_profile_is_update_only_and_never_grants_live_access(self):
    from openpilot.selfdrive.modeld.jetlink import park_update, pv5_profile
    from openpilot.selfdrive.modeld.jetlink import contracts
    from jetlink.spec import ModelSpec
    self.ready(state='updating')
    catalog.select('springbok')
    self.enterContext(patch('openpilot.common.jetson_model.selected_release', return_value=self.impala))
    self.enterContext(patch.object(contracts, 'JETSON_SPEC', ModelSpec.from_dict(catalog.model_spec('impala'))))
    for source in ('45fe5fedf3a85891d022f7dda53108bf69e6209e', 'c6d7dde63826c26b52294617ecf7dfc37d531cff',
                   'f1831d759806c742a16d257c954fa4bce3b1fa0a',
                   'ce248dbfcbde419a7e38a7971baee417811fde1a',
                   'cbb25d48f65f62f1d5053e04281194ffd744b171',
                   '5e4bdb7149aa83270006e5a1c863468ada486c79',
                   '3304dedc7ed78f681ecf92628eca06b5fae227e4',
                   'a02bd6ada5475a275311ec18f733a3fcb601aab6',
                   '261e76f713000e9347d9fadf80659c657eff5714',
                   '5e0c34034232d1af4face8ecbb583952e12b1c2b',
                   '13dcfd7a3755920f5466eb9024807d9351d33212'):
      with self.subTest(source=source):
        peer = dict(carrot_host='jetson', carrot_park_update_v1=True, carrot_internal_update_v1=True,
                    carrot_source_commit=source)
        self.assertFalse(pv5_profile.bind(peer))
        self.assertTrue(park_update.requires_jetson_reboot(peer, self.impala))
        self.assertFalse(park_update.requires_jetson_reboot(peer, self.spring))
        sent = []
        client = NS(t=NS(send_json=lambda k, n, payload: sent.append(payload)), _next_seq=lambda: 1,
                    _expect=lambda *args: NS(payload=b'{"accepted":true}'), state=lambda: None)
        for allow in (False, True):
          with patch.object(park_update.ParkPermission, 'allowed', return_value=allow):
            attached = [True]
            with self.assertRaises(ConnectionError):
              park_update.wait_for_running_update(client, peer, NS(), lambda: attached[0], lambda *a, **k: None,
                                                 sleep=lambda _: attached.__setitem__(0, False))
          self.assertEqual(sent, [{'manifest': self.spring, 'parked': True}] if allow else [])
        self.assertEqual(live.host_id(), 'impala')

  def test_boot_barrier_is_not_reported_as_automatic_activation(self):
    self.ready(state='updating', host_update={'state': 'waiting_comma_reboot'})
    catalog.select('springbok')
    self.assertFalse(self.status().get('switch_pending'))
    self.assertTrue(self.status()['reboot_required'])
    self.assertIsNone(live.request())

  def test_busy_reconnect_waits_then_rechecks_choice_without_using_wrong_lease(self):
    from tools.jetlink import usb_release_client as usb
    from openpilot.common import jetlink_maintenance as maintenance
    catalog.select('springbok')
    phase = iter(['installing', 'verifying', 'failed', 'ready'])
    trace = []
    def status():
      state = next(phase)
      trace.append(state)
      return {'carrot_update': {'state': state}}
    peer = dict(carrot_host='jetson', carrot_boot_update_v1=True, carrot_internal_update_v1=True,
                carrot_usb_sha256_v1=True, carrot_usb_sha256_check_v1=True, engine_state='none', loaded=None,
                usb_source_commit=self.spring['source_commit'])
    client = NS(t=NS(send_json=lambda k, n, body: trace.append(body)), _next_seq=lambda: 1, state=status)
    self.enterContext(patch.dict(sys.modules, {'openpilot.common.params': NS(Params=lambda: NS(get_bool=lambda k: k == 'IsOffroad'))}))
    self.enterContext(patch.object(maintenance, 'lease', side_effect=AssertionError('mismatched lease')))
    self.enterContext(patch.object(startup, 'selected_release', return_value=self.impala))
    self.enterContext(patch.object(usb, 'available', side_effect=lambda *args: trace.append('check') or True))
    with self.assertRaises(startup.RuntimeHandoff):
      startup.wait_for_boot_update(client, peer, None, lambda: True, lambda *a, **k: None, sleep=lambda _: None)
    self.assertEqual(trace, ['installing', 'verifying', 'failed', 'check', self.spring, 'ready'])

  def test_motion_blocks_retargeted_install_even_with_native_lease(self):
    from tools.jetlink import usb_release_client as usb
    from openpilot.common import jetlink_maintenance as maintenance
    catalog.select('springbok')
    peer = dict(carrot_host='jetson', carrot_boot_update_v1=True, carrot_internal_update_v1=True,
                carrot_usb_sha256_v1=True, engine_state='none', loaded=None, usb_source_commit=self.impala['source_commit'])
    sent = []
    client = NS(t=NS(send_json=lambda k, n, body: sent.append(body)), _next_seq=lambda: 1,
                state=lambda: {'carrot_update': {'state': 'checking'}})
    self.enterContext(patch.dict(sys.modules, {'openpilot.common.params': NS(Params=lambda: NS(get_bool=lambda k: k == 'IsOnroad'))}))
    self.enterContext(patch.object(maintenance, 'lease', lambda: NS(allowed=lambda: True)))
    self.enterContext(patch.object(startup, 'selected_release', return_value=self.impala))
    self.enterContext(patch.object(startup, 'bulk_scheduling', nullcontext))
    upload = self.enterContext(patch.object(usb, 'upload'))
    self.enterContext(patch('openpilot.selfdrive.modeld.jetlink.park_update.ParkPermission.allowed', return_value=False))
    connected = [True]
    with self.assertRaises(ConnectionError):
      startup.wait_for_boot_update(client, peer, None, lambda: connected[0], lambda *a, **k: None,
                                  sleep=lambda _: connected.__setitem__(0, False))
    upload.assert_not_called()
    self.assertTrue(all(body == {'pause': True} for body in sent))

  def test_disconnected_reselection_of_failed_target_allows_exactly_one_retry(self):
    self.ready()
    catalog.select('springbok')
    old = live.request()
    live.record(live.ENGINE, old, 'failed', 'load_failed')
    self.ready(state='retrying')
    catalog.select('ctv3m')
    catalog.select('springbok')
    self.assertTrue(self.status().get('switch_pending'))
    self.now += 1.
    self.ready()
    live.reconcile()
    new = live.request()
    self.assertNotEqual(new['token'], old['token'])
    self.assertTrue(new['deferred'])
    live.record(live.ENGINE, new, 'failed', 'validation')
    live.reconcile()
    self.assertEqual(live.request()['token'], new['token'])

  def test_non_usb_and_local_override_do_not_promise_a_queued_usb_switch(self):
    from openpilot.selfdrive.modeld.jetlink import pv5_profile
    self.ready(transport='ios')
    catalog.select('springbok')
    self.assertFalse(self.status().get('switch_pending'))
    peer = self.ready('springbok')
    with patch.object(catalog, 'USB_PIN', catalog.storage() / 'usb_host_sha256_release.json'):
      catalog.USB_PIN.touch()
      catalog.USB_PIN.with_name('local_host_release.json').touch()
      self.assertFalse(pv5_profile.bind(peer))

  def test_scarab_failure_code_is_bounded_and_scoped_to_failed_boot(self):
    from openpilot.selfdrive.modeld import model_library as library
    catalog.select_internal('scarab')
    with patch.object(catalog, 'boot_id', return_value='failed-boot'):
      catalog.freeze_boot()
      catalog.internal_failed('worker')
      catalog.internal_failed('untrusted detail')
      result = library.status()
      self.assertEqual(result['internal_effective'], 'cd210')
      self.assertEqual(result['internal_selected'], 'scarab')
      self.assertEqual(result['internal_failed_model'], 'scarab')
      self.assertEqual(result['internal_failure_reason'], 'worker')
      path = catalog.storage() / 'boot-selection.json'
      catalog.atomic_json(path, {**catalog.read_json(path), 'internal_failure_reason': 'raw error text'})
      self.assertEqual(library.status()['internal_failure_reason'], 'unknown')
    catalog.freeze_boot()
    self.assertNotIn('internal_failure_reason', library.status())

  def test_running_evidence_distinguishes_saved_choice_and_live_backend(self):
    self.ready(state='updating')
    catalog.select('springbok')
    def publish(**fields):
      catalog.atomic_json(live.ROOT / 'carrot-jetlink-model.json', dict(updated=self.now, **fields))
    publish(active=False, internal_model='cd210')
    self.assertEqual(self.status()['running_model'], dict(backend='internal', active='cd210'))
    publish(active=False)
    self.assertNotIn('running_model', self.status())
    publish(active=True, sha256=live.pins()['impala'][1])
    self.assertNotIn('running_model', self.status())
    self.ready()
    self.assertEqual(self.status()['running_model'], dict(backend='jetson', active='impala'))
    self.ready(loaded='springbok')
    self.assertNotIn('running_model', self.status())
    self.now += 4.
    self.ready()
    self.assertNotIn('running_model', self.status())

  def test_receiver_rollback_releases_existing_profile_but_not_paired_boot_barrier(self):
    import boot_update as boot
    from tools.jetlink import usb_release_client as usb
    root = catalog.storage()
    (root / 'current').mkdir()
    (root / 'current/SOURCE_COMMIT').write_text(self.spring['source_commit'])
    (root / 'updates').mkdir()
    marker = root / 'updates/wait-comma-boot.json'
    self.enterContext(patch.object(boot.update, 'ROOT', root))
    self.enterContext(patch.object(boot.update, 'PROTECTED_MARKER', root / 'no-marker'))
    self.enterContext(patch.object(boot.update, 'selected_commit', lambda manifest: manifest['source_commit']))
    self.enterContext(patch.object(boot, 'READY', root / 'ready'))
    self.enterContext(patch.object(boot, 'BOOT_ID', root / 'boot'))
    boot.BOOT_ID.write_text('test-boot')
    self.enterContext(patch.dict(sys.modules, {'openpilot.common.params': NS(Params=lambda: NS(get_bool=lambda k: k == 'IsOffroad'))}))
    self.enterContext(patch.object(startup, 'selected_release', return_value=self.impala))
    self.enterContext(patch.object(usb, 'available', return_value=True))
    peer = dict(carrot_host='jetson', carrot_boot_update_v1=True, carrot_internal_update_v1=True,
                carrot_usb_sha256_v1=True, carrot_usb_sha256_check_v1=True, engine_state='none', loaded=None,
                usb_source_commit=self.spring['source_commit'])
    catalog.select('springbok')
    for blocked in (False, True):
      gate = boot.Gate(require_permission=True)
      gate.select(self.impala)
      gate.report('failed', failure_stage='installing', failure={'failure_reason': 'rollback'})
      gate.next_try = float('inf')
      if blocked:
        marker.write_text('{}')
      def send(_, seq, body):
        self.assertEqual(body, self.spring)
        gate.select(body)
        gate.tick()
      client = NS(t=NS(send_json=send), _next_seq=lambda: 1, state=lambda: dict(carrot_update=gate.telemetry()))
      attached = [True]
      with self.assertRaises(ConnectionError if blocked else startup.RuntimeHandoff):
        startup.wait_for_boot_update(client, peer, None, lambda: attached[0], lambda *a, **k: None,
                                     sleep=lambda _: attached.__setitem__(0, False))
      self.assertEqual(gate.done, not blocked)
      self.assertEqual(gate.next_try, 0.)
      self.assertEqual(gate.state, 'waiting_comma_reboot' if blocked else 'ready')
      self.assertEqual(marker.exists(), blocked)
