"""Exercise the real PV5 SSD sender/receiver using small local, hash-pinned fixtures."""
import hashlib
import json
import time
from types import SimpleNamespace as NS

import pytest

from openpilot.common import big_model_catalog as catalog, pv5_live_switch as live
from openpilot.selfdrive.modeld.jetlink import pv5_ssd as stage
from tools.jetlink import pv5_ssd_receiver as host, usb_release_client


class Wire:
  def __init__(self, receiver):
    self.t = self
    self.receiver = receiver
    self.seq = 0
    self.busy = False
    self.receipts = []
    self.alter = lambda reply: reply

  def _next_seq(self):
    self.seq += 1
    return self.seq

  def send(self, kind, seq, parts, timeout):
    assert (kind, seq) == (host.REQUEST, self.seq)
    packet = b''.join(parts)
    assert host.HEADER.size <= len(packet) <= host.HEADER.size + host.CHUNK
    self.reply = self.receiver.handle(packet, time.monotonic(), self.busy)
    self.receipts.append(self.reply)

  def _expect(self, kind, seq, timeout):
    assert (kind, seq) == (host.RESPONSE, self.seq)
    return NS(payload=json.dumps(self.alter(self.reply)).encode())


@pytest.fixture
def case(tmp_path, monkeypatch):
  monkeypatch.setattr(live, 'ROOT', tmp_path / 'ipc')
  monkeypatch.setattr(stage, 'SPOOL', tmp_path / 'spool')
  monkeypatch.setattr(catalog, 'last_vehicle_is_pv5', lambda: True)
  monkeypatch.setattr(catalog, 'preferences', lambda: {'selected': 'impala'})
  monkeypatch.setattr(live, 'host_id', lambda: 'n16')
  monkeypatch.setattr(live, 'local_override', lambda: False)
  monkeypatch.setattr(stage, 'CHUNK', 4)
  monkeypatch.setattr(stage, 'RESERVE', 0)
  data = {key: ('model.' + key).encode() for key in live.MODELS}
  models = {key: dict(size=len(raw), sha256=hashlib.sha256(raw).hexdigest(),
                      url='https://offline.invalid/' + key) for key, raw in data.items()}
  pins = {key: (f'{index:040x}', model['sha256']) for index, (key, model) in enumerate(models.items())}
  monkeypatch.setattr(live, 'pins', lambda: pins)
  monkeypatch.setattr(catalog, 'usb_release', lambda key: dict(source_commit=pins[key][0], model=models[key]))
  peer = dict(carrot_host='jetson', carrot_source_commit=pins['n16'][0], loaded=pins['n16'][1],
              carrot_internal_update_v1=True, pv5_ssd_v1=True)
  catalog.atomic_json(live.ROOT / live.STATUS, dict(state='ready', updated=time.monotonic(),
                      peer=peer, transport='usb', sha256=peer['loaded']))
  road = dict(IsOnroad=False, IsOffroad=True)
  params = NS(get_bool=road.__getitem__)
  disk = tmp_path / 'models'
  disk.mkdir()
  receiver = host.Receiver(disk, {m['sha256']: m['size'] for m in models.values()}, lambda: True)
  monkeypatch.setattr(receiver, '_space', lambda size: True)
  wire = Wire(receiver)
  sender = stage.Stager.connect(peer)
  downloads = []
  real_asset = usb_release_client.asset

  def download(item, spool, allowed):
    assert allowed()
    key = item['url'].rsplit('/', 1)[-1]
    downloads.append(key)
    (spool / item['sha256']).write_bytes(data[key])

  monkeypatch.setattr(usb_release_client, 'asset', download)
  try:
    yield NS(road=road, disk=disk, peer=peer, params=params, wire=wire, sender=sender, data=data,
             downloads=downloads, real_asset=real_asset, file=lambda k: disk / (pins[k][1][:16] + '.onnx'),
             tick=lambda: sender.idle(wire, params), fetch=lambda: stage.fetch_one(params))
  finally:
    receiver.close()


def test_bad_download_ticket_or_key_never_starts_a_download(case):
  case.tick()
  initial = live.read(stage.STATUS)
  for change in ({'key': []}, {'ticket': ['unexpected']}, {'ticket': 'x'}):
    catalog.atomic_json(live.ROOT / stage.STATUS, initial | change)
    case.fetch()
  assert case.downloads == []


@pytest.mark.parametrize('existing', ('missing', 'wrong_size', 'wrong_hash', 'valid'))
def test_low_spool_space_reuses_only_verified_final_file(case, monkeypatch, existing):
  case.tick()
  key = case.sender.key
  model = case.sender.models[key]
  model['url'] = 'https://example.invalid/model.onnx'
  path = stage.SPOOL / model['sha256']
  stage.SPOOL.mkdir()
  data = case.data[key]
  if existing != 'missing':
    original = {'wrong_size': data[:-1], 'wrong_hash': b'!' * len(data), 'valid': data}[existing]
    path.write_bytes(original)
  monkeypatch.setattr(stage, 'RESERVE', 4 << 30)
  monkeypatch.setattr(stage.shutil, 'disk_usage', lambda _: NS(free=stage.RESERVE))
  monkeypatch.setattr(usb_release_client, 'asset', case.real_asset)

  def unexpected_network(*args, **kwargs):
    pytest.fail('Low spool space must prevent downloading')

  monkeypatch.setattr(usb_release_client.urllib.request, 'urlopen', unexpected_network)

  case.fetch()

  expected = 'available' if existing == 'valid' else 'no_space'
  assert live.read(stage.DOWNLOAD)['state'] == expected
  assert case.downloads == [] and not path.with_suffix('.part').exists()
  if existing != 'missing':
    assert path.read_bytes() == original


def test_link_error_must_reopen_transport_instead_of_using_partial_packet(case, monkeypatch):
  from jetlink.transport.base import LinkTimeout

  def timeout(*args, **kwargs):
    raise LinkTimeout('interrupted transaction')

  monkeypatch.setattr(case.wire, '_expect', timeout)
  with pytest.raises(LinkTimeout):
    case.tick()
  assert not case.sender.ready


def test_real_profiles_and_wire_agree():
  assert len(live.pins()) == len(host.pinned_models()) == 9
  assert host.pinned_models() == {catalog.usb_release(k)['model']['sha256']: catalog.usb_release(k)['model']['size']
                                  for k in live.MODELS}
  assert (stage.HEADER.format, stage.CHUNK, stage.CAPABILITY) == (host.HEADER.format, host.CHUNK, host.CAPABILITY)


def test_existing_current_model_reused_all_others_seeded_without_engine_request(case):
  case.file('n16').write_bytes(case.data['n16'])
  for _ in range(90):
    case.tick()
    case.fetch()
    if len(case.sender.ready) == len(live.MODELS):
      break
  assert case.downloads[0] == 'impala'
  assert len(case.downloads) == 8 and 'n16' not in case.downloads
  assert all(case.file(key).read_bytes() == data for key, data in case.data.items())
  result = {}
  stage.describe(result)
  assert result['jetson_ssd'] == dict(ready=9, total=9, state='ready')
  assert not list(stage.SPOOL.iterdir())
  before = case.wire.seq
  case.tick()
  assert case.wire.seq == before


def test_pause_during_upload_and_resume_only_when_offroad(case):
  case.tick()
  case.fetch()
  case.tick()
  assert case.wire.reply['offset'] == 4
  case.road['IsOnroad'] = True
  case.tick()
  case.fetch()
  assert case.wire.seq == 2 and not case.file('impala').exists()
  assert not stage._session()
  case.road['IsOnroad'] = False
  case.tick()
  assert case.wire.reply['offset'] == 4
  case.fetch()
  for _ in range(2):
    case.tick()
  assert case.file('impala').read_bytes() == case.data['impala']


@pytest.mark.parametrize('change', [dict(pv5_ssd_v1=False), dict(carrot_host='mac'), dict(carrot_source_commit='untrusted'),
                                    dict(carrot_internal_update_v1=False)])
def test_legacy_or_unknown_host_does_nothing(case, change):
  assert stage.Stager.connect(case.peer | change) is None


def test_outdated_permission_and_wrong_car_never_download(case, monkeypatch):
  case.tick()
  monkeypatch.setattr(catalog, 'last_vehicle_is_pv5', lambda: False)
  assert stage.Stager.connect(case.peer) is None
  case.fetch()
  monkeypatch.setattr(catalog, 'last_vehicle_is_pv5', lambda: True)
  catalog.atomic_json(live.ROOT / live.STATUS, live.read(live.STATUS) | {'updated': time.monotonic() - 4.})
  case.fetch()
  assert not case.downloads and not stage._session()


def test_busy_and_changed_ack_do_not_mark_ready(case):
  case.wire.busy = True
  case.tick()
  assert case.sender.phase == 'busy'
  case.wire.busy = False
  case.sender.retry = 0.
  case.wire.alter = lambda reply: reply | dict(sha256='0' * 64, state='ready')
  case.tick()
  assert case.sender.phase == 'error' and not case.sender.ready and not case.downloads


def test_not_cached_rearm_only_on_matching_verified_receiver_ack(case, monkeypatch):
  calls = []
  monkeypatch.setattr(live, 'request', lambda: dict(target='impala', reason='not_cached'))
  monkeypatch.setattr(live, 'reconcile', lambda *, cached: calls.append(cached))
  case.tick()
  case.fetch()
  case.tick()
  case.tick()
  assert not calls
  case.tick()
  assert calls == ['impala'] and case.file('impala').read_bytes() == case.data['impala']


def test_offroad_loss_during_download_never_publishes_asset(case, monkeypatch):
  def interrupted(item, spool, allowed):
    case.road['IsOffroad'] = False
    usb_release_client.require_permission(allowed)

  case.tick()
  monkeypatch.setattr(usb_release_client, 'asset', interrupted)
  case.fetch()
  case.tick()
  assert case.wire.seq == 1 and not case.sender.ready and not case.file('impala').exists()
