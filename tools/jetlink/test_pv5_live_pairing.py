"""Exercise live selection using the nine production PV5 USB model pins."""
import sys
import tempfile
import unittest
from dataclasses import replace
from itertools import permutations
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'third_party/jetlink'))

from jetlink.spec import ModelSpec
from openpilot.common import big_model_catalog as catalog
from openpilot.common import pv5_live_switch as live


MODELS = ('n16', 'flip-flop', 'ctv3m', 'light-speed', 'light-speed-2',
          'fairy-tale-v1-1', 'n16-kr-v8', 'springbok', 'impala')
BOOT_FAMILY = 'pv5-host-2064-c71f1eaafe23c4c12441d0bd5ee05c768d97e9829504a272f2aac59b93962b4e.json'
LEAD_FAMILY = 'pv5-host-2064-8fb3646a8eac36cd29dded97cc599662d55c67908e7ab90a551195d2092377b8.json'
RESUME_FAMILY = 'pv5-host-2064-e92ccc52d991d05d6ccf04d273c92b823d9b0923ca8624ec90bef0c63c8a8f62.json'
GAUGES_FAMILY = 'pv5-host-2064-353859f9275dcea5e8f6750aa2b7780fb8c46b67fdfe3bdda58a6eb26c9c7901.json'
WIDE_FAMILY = 'pv5-host-2064-b486e1d6b61b06e6c88b5a972bd3c6ab7d8177ee4adc4fff39548b5d17f17c16.json'
HQ_FAMILY = 'pv5-host-2064-e47a2281377ba45fad6e635e6128ff1553be9e842def50a34bc1ac709dd2f991.json'
AR_FAMILY = 'pv5-host-2064-92707d623ccc854c2a0b5cd3b231809e59b97ea75a08827b5847df88db9b485e.json'
CARROT_FAMILY = 'pv5-host-2064-ec065abaed8adff0761024afe783d188add1194e33da60e5357db4941da6eb1d.json'
PARK_FAMILY = 'pv5-host-2064-18b14cec1bf7d843a9229c94ab8b647245ca7837acfb7fbf8af8424294c3ea91.json'
SSD_FAMILY = 'pv5-host-2064-6d7c997b7f61de41694782d3a799ba1f8c5d0af4c8d185f8cedc4fd407db4657.json'
B13_FAMILY = 'pv5-host-2064-e1261696ea8e592d419bb406cdd61bf519ba80059bac23af77041088ac68461f.json'
HVAC_FAMILY = 'pv5-host-1855-5741b23880a0b5a0f4cc9602d84984cf9d236394a57fbb25711412b3073cceed.json'
IMPALA_INDEX = 'pv5-host-366-0617099772f0a11426b4f4f19f22dc7e7ab2aa1895c347d248c0bc6ec510e59a.json'
PRE_HVAC_FAMILY = 'pv5-host-1855-d9dfbcf31466dfd1f3d196360b551027500b5d1aebb8e4b3044ad59974a0aff0.json'
PRE_HVAC_N16_SOURCE = '5ebc6cc6dbdec85b21e5942f3360ebee2be92d37'


class LivePairingTest(unittest.TestCase):
  def setUp(self):
    self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
    self.storage = self.root / 'models'
    self.ipc = self.root / 'ipc'
    self.marker = self.root / 'TICI'
    self.marker.touch()
    self.now = 100.
    self.boot = 'fixture-boot'
    self.pv5 = True
    self.enterContext(patch.object(catalog, 'Path', self.platform_path))
    self.enterContext(patch.object(live, 'Path', self.platform_path))
    self.enterContext(patch.object(catalog, 'storage', lambda: self.storage))
    self.enterContext(patch.object(catalog, 'boot_id', lambda: self.boot))
    self.enterContext(patch.object(catalog, 'last_vehicle_is_pv5', lambda: self.pv5))
    self.enterContext(patch.object(live, 'ROOT', self.ipc))
    self.enterContext(patch.object(live, 'time', SimpleNamespace(monotonic=lambda: self.now)))
    live.pins.cache_clear()
    self.addCleanup(live.pins.cache_clear)

  def platform_path(self, path):
    return self.marker if path == '/TICI' else Path(path)

  def write(self, name, **value):
    catalog.atomic_json(self.ipc / name, value)

  def ready(self, host, model=None, **status_changes):
    value = catalog.usb_release(host)
    sha = catalog.model_spec(model or host)['sha256']
    status = dict(state='ready', transport='usb', sha256=sha, updated=self.now,
                  peer=dict(carrot_host='jetson', carrot_source_commit=value['source_commit'],
                            carrot_internal_update_v1=True, loaded=sha))
    self.write(live.STATUS, **(status | status_changes))
    return status

  def select(self, target):
    request = live.selection(target)
    self.assertIsInstance(request, dict)
    self.write(live.REQUEST, **request)  # Persistence is owned by the catalog picker.
    self.assertEqual(live.request(), dict(request, state='requested', reason=''))
    return request

  def describe(self, target):
    value = dict(selected=target, effective=catalog.effective_id(), reboot_required=True)
    live.describe(value)
    return value

  def test_all_production_pairs_can_activate_and_match_full_spec(self):
    self.assertEqual(live.FAMILY, BOOT_FAMILY)
    self.assertEqual(set(live.pins()), set(MODELS))
    self.assertEqual(len({source for source, _ in live.pins().values()}), len(MODELS))
    self.assertEqual(len({sha for _, sha in live.pins().values()}), len(MODELS))
    for host, target in permutations(MODELS, 2):
      with self.subTest(host=host, target=target):
        self.boot = f'fixture-{host}-{target}'
        for name in (live.STATUS, live.REQUEST, live.PROOF, live.ENGINE, 'carrot-jetlink-model.json'):
          (self.ipc / name).unlink(missing_ok=True)
        catalog.atomic_json(self.storage / 'selection.json', {'selected': host})
        self.assertEqual(catalog.freeze_boot(), host)
        status = self.ready(host)
        self.assertIsNone(live.selection(host))
        request = self.select(target)
        expected = ModelSpec.from_dict(catalog.model_spec(target))
        release = catalog.usb_release(target)
        self.assertEqual(release['bundle']['url'].rsplit('/', 1)[-1], BOOT_FAMILY)
        self.assertEqual(live.pins()[target], (release['source_commit'], expected.sha256))
        self.assertEqual((request['sha256'], expected.nbytes), (release['model']['sha256'], release['model']['size']))
        self.assertEqual(request['source_commit'], status['peer']['carrot_source_commit'])
        self.assertTrue(live.matches(request, expected))
        self.assertFalse(live.matches(request, replace(expected, frame_skip=expected.frame_skip + 1)))
        self.assertFalse(live.matches(request, ModelSpec.from_dict(catalog.model_spec(host))))
        self.assertIsNone(live.selection(target))
        self.assertTrue(live.ack(request, 'waiting_control'))
        self.assertEqual(self.describe(target)['live_switch']['state'], 'waiting_control')
        self.assertTrue(live.ack(request, 'internal'))
        self.assertTrue(live.owns_internal(request))
        self.write('carrot-jetlink-model.json', updated=self.now, active=False)
        self.assertEqual(self.describe(target)['live_switch']['backend'], 'internal')
        self.assertTrue(live.record(live.ENGINE, request, 'loading'))
        self.assertEqual(live.request()['state'], 'loading')
        self.assertTrue(live.record(live.ENGINE, request, 'ready'))
        self.assertEqual(self.describe(target)['effective'], host)
        self.ready(host, target)
        self.write('carrot-jetlink-model.json', updated=self.now, active=True, sha256=request['sha256'])
        self.assertTrue(live.ack(request, 'active'))
        description = self.describe(target)
        self.assertEqual(description['live_switch'], dict(state='active', reason='', target=target,
                                                         backend='jetson', active=target))
        self.assertEqual(description['effective'], target)
        self.assertFalse(description['reboot_required'])
        self.assertEqual(catalog.effective_id(), host)
        self.assertEqual(catalog.freeze_boot(), host)
        self.assertEqual(live.selection(host)['source_commit'], request['source_commit'])

  def test_refuses_bad_usb_status_source_vehicle_and_desktop(self):
    good = self.ready('n16')
    peer = good['peer']
    for changes in ({'state': 'loading'}, {'updated': self.now - 3.}, {'updated': self.now + 1.},
                    {'transport': 'tcp'}, {'peer': None}, {'peer': peer | {'carrot_host': 'mac'}},
                    {'peer': peer | {'loaded': 'f' * 64}},
                    {'peer': peer | {'carrot_source_commit': catalog.usb_release('flip-flop')['source_commit']}},
                    {'peer': peer | {'carrot_source_commit': PRE_HVAC_N16_SOURCE}},
                    {'peer': peer | {'carrot_source_commit': 'f' * 40}},
                    {'peer': peer | {'carrot_internal_update_v1': False}},
                    {'sha256': 'f' * 64, 'peer': peer | {'loaded': 'f' * 64}}):
      with self.subTest(changes=changes):
        self.write(live.STATUS, **(good | changes))
        self.assertIsNone(live.selection('flip-flop'))
    self.write(live.STATUS, **good)
    self.pv5 = False
    self.assertIsNone(live.selection('flip-flop'))
    self.assertNotIn('live_switch_models', self.describe('flip-flop'))
    self.pv5 = True
    self.marker.unlink()
    self.assertIsNone(live.selection('flip-flop'))
    self.assertNotIn('live_switch_models', self.describe('flip-flop'))

  def test_rejects_previous_gauges_index_for_every_model(self):
    real_release = catalog.usb_release

    def previous_release(key):
      value = real_release(key)
      prefix = value['bundle']['url'].rsplit('/', 1)[0]
      return value | {'bundle': value['bundle'] | {'url': f'{prefix}/{GAUGES_FAMILY}'}}

    with patch.object(catalog, 'usb_release', previous_release):
      live.pins.cache_clear()
      self.assertEqual(live.pins(), {})

  def test_rejects_previous_resume_index_for_every_model(self):
    real_release = catalog.usb_release

    def previous_release(key):
      value = real_release(key)
      prefix = value['bundle']['url'].rsplit('/', 1)[0]
      return value | {'bundle': value['bundle'] | {'url': f'{prefix}/{RESUME_FAMILY}'}}

    with patch.object(catalog, 'usb_release', previous_release):
      live.pins.cache_clear()
      self.assertEqual(live.pins(), {})

  def test_rejects_previous_lead_index_for_every_model(self):
    real_release = catalog.usb_release

    def previous_release(key):
      value = real_release(key)
      prefix = value['bundle']['url'].rsplit('/', 1)[0]
      return value | {'bundle': value['bundle'] | {'url': f'{prefix}/{LEAD_FAMILY}'}}

    with patch.object(catalog, 'usb_release', previous_release):
      live.pins.cache_clear()
      self.assertEqual(live.pins(), {})

  def test_rejects_previous_wide_index_for_every_model(self):
    real_release = catalog.usb_release

    def previous_release(key):
      value = real_release(key)
      prefix = value['bundle']['url'].rsplit('/', 1)[0]
      return value | {'bundle': value['bundle'] | {'url': f'{prefix}/{WIDE_FAMILY}'}}

    with patch.object(catalog, 'usb_release', previous_release):
      live.pins.cache_clear()
      self.assertEqual(live.pins(), {})

  def test_rejects_previous_hq_index_for_every_model(self):
    real_release = catalog.usb_release

    def previous_release(key):
      value = real_release(key)
      prefix = value['bundle']['url'].rsplit('/', 1)[0]
      return value | {'bundle': value['bundle'] | {'url': f'{prefix}/{HQ_FAMILY}'}}

    with patch.object(catalog, 'usb_release', previous_release):
      live.pins.cache_clear()
      self.assertEqual(live.pins(), {})

  def test_rejects_previous_ar_index_for_every_model(self):
    real_release = catalog.usb_release

    def previous_release(key):
      value = real_release(key)
      prefix = value['bundle']['url'].rsplit('/', 1)[0]
      return value | {'bundle': value['bundle'] | {'url': f'{prefix}/{AR_FAMILY}'}}

    with patch.object(catalog, 'usb_release', previous_release):
      live.pins.cache_clear()
      self.assertEqual(live.pins(), {})

  def test_rejects_previous_carrot_index_for_every_model(self):
    real_release = catalog.usb_release

    def previous_release(key):
      value = real_release(key)
      prefix = value['bundle']['url'].rsplit('/', 1)[0]
      return value | {'bundle': value['bundle'] | {'url': f'{prefix}/{CARROT_FAMILY}'}}

    with patch.object(catalog, 'usb_release', previous_release):
      live.pins.cache_clear()
      self.assertEqual(live.pins(), {})

  def test_rejects_previous_park_index_for_every_model(self):
    real_release = catalog.usb_release

    def previous_release(key):
      value = real_release(key)
      prefix = value['bundle']['url'].rsplit('/', 1)[0]
      return value | {'bundle': value['bundle'] | {'url': f'{prefix}/{PARK_FAMILY}'}}

    with patch.object(catalog, 'usb_release', previous_release):
      live.pins.cache_clear()
      self.assertEqual(live.pins(), {})

  def test_rejects_previous_ssd_index_for_every_model(self):
    real_release = catalog.usb_release

    def previous_release(key):
      value = real_release(key)
      prefix = value['bundle']['url'].rsplit('/', 1)[0]
      return value | {'bundle': value['bundle'] | {'url': f'{prefix}/{SSD_FAMILY}'}}

    with patch.object(catalog, 'usb_release', previous_release):
      live.pins.cache_clear()
      self.assertEqual(live.pins(), {})

  def test_rejects_previous_b13_index_for_every_model(self):
    real_release = catalog.usb_release

    def previous_release(key):
      value = real_release(key)
      prefix = value['bundle']['url'].rsplit('/', 1)[0]
      return value | {'bundle': value['bundle'] | {'url': f'{prefix}/{B13_FAMILY}'}}

    with patch.object(catalog, 'usb_release', previous_release):
      live.pins.cache_clear()
      self.assertEqual(live.pins(), {})

  def test_rejects_previous_hvac_and_impala_indexes(self):
    self.ready('n16')
    real_release = catalog.usb_release

    def previous_release(key):
      value = real_release(key)
      if key not in ('springbok', 'impala'):
        return value
      index = IMPALA_INDEX if key == 'impala' else HVAC_FAMILY
      prefix = value['bundle']['url'].rsplit('/', 1)[0]
      return value | {'bundle': value['bundle'] | {'url': f'{prefix}/{index}'}}

    with patch.object(catalog, 'usb_release', previous_release):
      live.pins.cache_clear()
      self.assertEqual(set(live.pins()), set(MODELS) - {'springbok', 'impala'})
      self.assertIsNone(live.selection('impala'))
      self.assertIsNone(live.selection('springbok'))

  def test_rejects_different_common_index_and_non_pv5_profile(self):
    self.ready('n16')
    real_usb_release = catalog.usb_release

    def changed_release(key):
      value = real_usb_release(key)
      if key == 'flip-flop':
        prefix = value['bundle']['url'].rsplit('/', 1)[0]
        return value | {'bundle': value['bundle'] | {'url': f'{prefix}/{PRE_HVAC_FAMILY}'}}
      if key == 'ctv3m':
        return value | {'profile': 'official-ctv3m'}
      return value

    with patch.object(catalog, 'usb_release', changed_release):
      live.pins.cache_clear()
      self.assertEqual(set(live.pins()), set(MODELS) - {'flip-flop', 'ctv3m'})
      self.assertIsNone(live.selection('flip-flop'))
      self.assertIsNone(live.selection('ctv3m'))
      self.assertIsNone(live.selection('springbock-noo-v8'))
      self.assertEqual(set(self.describe('light-speed')['live_switch_models']), set(live.pins()))

  def test_consistent_unreviewed_common_index_does_not_admit_any_model(self):
    self.ready('n16')
    real_usb_release = catalog.usb_release
    future_index = f'pv5-host-1855-{"a" * 64}.json'

    def future_release(key):
      value = real_usb_release(key)
      prefix = value['bundle']['url'].rsplit('/', 1)[0]
      return value | {'bundle': value['bundle'] | {'url': f'{prefix}/{future_index}'}}

    with patch.object(catalog, 'usb_release', future_release):
      live.pins.cache_clear()
      self.assertEqual(live.pins(), {})
      self.assertIsNone(live.selection('flip-flop'))
      self.assertNotIn('live_switch_models', self.describe('flip-flop'))

  def test_expired_proof_stale_token_invalid_request_and_failure(self):
    self.ready('n16')
    first = self.select('flip-flop')
    self.assertTrue(live.ack(first, 'internal'))
    self.now += .25
    self.assertFalse(live.owns_internal(first))
    self.now += .25
    self.assertEqual(self.describe('flip-flop')['live_switch']['state'], 'requested')
    self.assertTrue(live.ack(first, 'failed'))
    self.assertEqual(self.describe('flip-flop')['live_switch']['reason'], 'internal_failed')
    second = self.select('ctv3m')
    self.assertFalse(live.ack(first, 'active'))
    self.assertFalse(live.record(live.ENGINE, first, 'ready'))
    self.assertFalse(live.ack(second, 'unrecognized'))
    self.assertTrue(live.record(live.ENGINE, second, 'failed', 'not_cached'))
    description = self.describe('ctv3m')
    self.assertEqual(description['live_switch'], dict(state='failed', reason='not_cached', target='ctv3m'))
    self.assertTrue(description['reboot_required'])
    self.assertEqual(description['effective'], 'n16')
    for changes in ({'sha256': first['sha256']}, {'token': 'bad'}, {'source_commit': 'f' * 40}):
      with self.subTest(changes=changes):
        self.write(live.REQUEST, **(second | changes))
        self.assertIsNone(live.request())

  def test_active_model_requires_fresh_matching_runtime_and_peer(self):
    self.ready('n16')
    request = self.select('flip-flop')
    self.assertTrue(live.record(live.ENGINE, request, 'ready'))
    self.assertTrue(live.ack(request, 'active'))
    self.ready('n16', 'flip-flop')
    self.write('carrot-jetlink-model.json', updated=self.now - 3., active=True, sha256=request['sha256'])
    stale_runtime = self.describe('flip-flop')
    self.assertEqual(stale_runtime['effective'], 'n16')
    self.assertEqual(stale_runtime['live_switch']['state'], 'ready')
    self.now += 3.
    self.write('carrot-jetlink-model.json', updated=self.now, active=True, sha256=request['sha256'])
    stale_peer = self.describe('flip-flop')
    self.assertEqual(stale_peer['effective'], 'n16')
    self.assertEqual(stale_peer['live_switch']['reason'], 'disconnected')
    self.assertNotIn('live_switch_models', stale_peer)

  def test_saved_pick_freezes_original_boot_identity_until_next_boot(self):
    self.assertEqual(catalog.freeze_boot(), 'n16')
    initial = self.ready('n16')
    catalog.select('n16-kr-v8')
    self.assertEqual(catalog.preferences()['selected'], 'n16-kr-v8')
    request = live.request()
    self.assertEqual(request['target'], 'n16-kr-v8')
    self.assertEqual(request['source_commit'], initial['peer']['carrot_source_commit'])
    self.assertEqual(catalog.freeze_boot(), 'n16')
    self.assertEqual(catalog.effective_id(), 'n16')
    self.boot = 'next-boot'
    self.assertEqual(catalog.freeze_boot(), 'n16-kr-v8')
    self.assertEqual(catalog.effective_id(), 'n16-kr-v8')
    self.assertIsNone(live.selection('ctv3m'))  # No matching peer for the newly frozen host.


if __name__ == '__main__':
  unittest.main()
