"""Offline common-host publisher, cache, integrity and v2 USB resume checks."""
import hashlib
import io
import json
from pathlib import Path
import tarfile

import pytest

from tools.jetlink import build_common_host as builder
from tools.jetlink import usb_release_client as sender
from tools.jetlink import usb_release as usb


@pytest.fixture
def release(tmp_path, monkeypatch):
  sources = {}
  for key in ('one', 'two'):
    directory = tmp_path / key
    directory.mkdir()
    sources[key] = directory / 'input.tar.gz'
    with tarfile.open(sources[key], 'w:gz') as tar:
      for name, data in [('SOURCE_COMMIT', key.encode()), ('common', b'hello'), ('model', key.encode())]:
        member = tarfile.TarInfo(name)
        member.size = len(data)
        tar.addfile(member, io.BytesIO(data))
  public = tmp_path / 'public'
  index, identities = builder.split(sources, public)
  base = 'https://github.com/tjdgus200/openpilot/releases/download/jetson-pv5-common-example/'
  items = {key: dict(meta, url=base + index) for key, meta in identities.items()}
  requests = []

  def fetch(url, **kwargs):
    assert url.startswith(base)
    requests.append(url[len(base):])
    response = io.BytesIO((public / requests[-1]).read_bytes())
    response.url = url
    return response

  monkeypatch.setattr(sender.urllib.request, 'urlopen', fetch)
  return public, items, requests, tmp_path / 'cache'


def test_shared_host(release):
  public, items, requests, cache = release
  for key in ('one', 'two', 'one'):
    item = items[key]
    parts = sender.host_parts(item, cache, lambda: True)
    expected = (public.parent / key / 'host.tar.gz').read_bytes()
    assert b''.join(sender.blocks(parts, 0)) == expected
    assert not (cache / item['sha256']).exists()
    assert builder.inventory(public.parent / key / 'host.tar.gz') == builder.inventory(public.parent / key / 'input.tar.gz')
  assert requests == [items['one']['url'].split('/')[-1], 'common.bin', 'one.bin', 'two.bin']


@pytest.mark.parametrize('position', ['start', 'prefix', 'boundary', 'suffix', 'end'])
def test_usb_resume(release, monkeypatch, position):
  public, items, _, cache = release
  item = items['two']
  expected = (public.parent / 'two/host.tar.gz').read_bytes()
  boundary = (public / 'common.bin').stat().st_size
  start = dict(start=0, prefix=boundary - 1, boundary=boundary, suffix=boundary + 1, end=len(expected))[position]
  manifest = dict(format=2, delivery='usb', integrity='sha256', profile='test', source_commit='a' * 40,
                  runtime=usb.RUNTIME, storage_format=1, bundle=item,
                  model=dict(url='https://offline.invalid/model', sha256='b' * 64, size=8))
  received = bytearray(expected[:start])

  def exchange(client, kind, payload, allowed, **kwargs):
    if kind == usb.BEGIN_RESUME:
      return dict(offsets=[start, 8])
    if kind == usb.CHUNK:
      index, offset = usb.HEADER.unpack_from(payload)
      assert (index, offset) == (0, len(received))
      received.extend(payload[usb.HEADER.size:])
      return dict(index=0, offset=len(received))
    assert kind == usb.FINISH and received == expected
    return dict(complete=True)

  monkeypatch.setattr(sender, 'exchange', exchange)
  sender.upload(None, manifest, cache, lambda: True, lambda *_: None, resume=True)
  assert received == expected


@pytest.mark.parametrize('file', ['index', 'common.bin', 'one.bin'])
def test_corruption(release, file):
  public, items, _, cache = release
  path = public / (items['one']['url'].split('/')[-1] if file == 'index' else file)
  path.write_bytes(b'x' * path.stat().st_size)
  with pytest.raises(sender.UpdateError, match='hash mismatch'):
    sender.host_parts(items['one'], cache, lambda: True)


@pytest.mark.parametrize('fault', ['unknown', 'swapped', 'size', 'name', 'format'])
def test_invalid_index(release, fault):
  public, items, requests, cache = release
  item = items['one']
  index = json.loads((public / item['url'].split('/')[-1]).read_bytes())
  tail = index['hosts'][item['sha256']]
  if fault == 'unknown':
    del index['hosts'][item['sha256']]
  elif fault == 'swapped':
    index['hosts'][item['sha256']] = index['hosts'][items['two']['sha256']]
    item['size'] = items['two']['size']
  elif fault == 'size':
    index['common']['size'] += 1
  elif fault == 'name':
    tail['name'] = '../escape'
  else:
    index['format'] = True
  data = json.dumps(index).encode()
  name = f'pv5-host-{len(data)}-{hashlib.sha256(data).hexdigest()}.json'
  (public / name).write_bytes(data)
  item['url'] = item['url'].rsplit('/', 1)[0] + '/' + name
  with pytest.raises(sender.UpdateError):
    sender.host_parts(item, cache, lambda: True)
  if fault != 'swapped':
    assert requests == [name]


def test_permission_lost_and_recovered(release):
  _, items, requests, cache = release
  item = items['one']
  with pytest.raises(sender.PermissionLost):
    sender.host_parts(item, cache, lambda: 'common.bin' not in requests)
  assert 'one.bin' not in requests
  assert len(sender.host_parts(item, cache, lambda: True)) == 2
  with pytest.raises(sender.PermissionLost):
    sender.host_parts(item, cache, lambda: False)


def test_cache_is_shared_across_release_indexes(release, monkeypatch):
  public, items, requests, cache = release
  first = items['one']
  second = dict(items['two'])
  first_parts = sender.host_parts(first, cache, lambda: True)
  # Another release may use the identical compressed prefix with an independent index.
  data = json.loads((public / Path(first['url']).name).read_bytes())
  data['hosts'].pop(first['sha256'])
  index = json.dumps(data).encode()
  second['url'] = ('https://github.com/tjdgus200/openpilot/releases/download/jetson-pv5-common-other/'
                   f'pv5-host-{len(index)}-{hashlib.sha256(index).hexdigest()}.json')

  def fetch(url, **kwargs):
    name = Path(url).name
    assert name in (Path(second['url']).name, 'two.bin')
    requests.append(name)
    reply = io.BytesIO(index if url == second['url'] else (public / name).read_bytes())
    reply.url = url
    return reply

  monkeypatch.setattr(sender.urllib.request, 'urlopen', fetch)
  parts = sender.host_parts(second, cache, lambda: True)
  assert parts[0] == first_parts[0]
  assert requests.count('common.bin') == 1
  assert b''.join(sender.blocks(parts, 0)) == (public.parent / 'two/host.tar.gz').read_bytes()


def test_checked_in_pins():
  root = Path(__file__).resolve().parents[2] / 'openpilot/selfdrive/modeld'
  directory = root / 'model_catalog'
  profiles = [usb.validate(json.loads(path.read_bytes())) for path in sorted(directory.glob('pv5-usb-*.json'))]
  assert len(profiles) == 9
  assert len({p['source_commit'] for p in profiles}) == len({p['bundle']['sha256'] for p in profiles}) == len(profiles)
  impala = usb.validate(json.loads((directory / 'pv5-usb-impala.json').read_bytes()))
  urls = {p['bundle']['url'] for p in profiles if p != impala}
  assert len(urls) == 1 and sender.HOST_INDEX.fullmatch(next(iter(urls)))
  assert sender.HOST_INDEX.fullmatch(impala['bundle']['url'])
  assert json.loads((root / 'jetlink/usb_host_sha256_release.json').read_bytes()) == json.loads((directory / 'pv5-usb-n16.json').read_bytes())



def test_native_reader_error_never_replays(tmp_path):
  part = tmp_path / 'example.bin'
  part.write_bytes(b'x')
  with pytest.raises(sender.UpdateError):
    list(sender.transfer_packets([part], 0, 0, lambda *args: -1))


def test_display_snapshot_requires_fresh_native_publisher(monkeypatch):
  import sys
  from types import SimpleNamespace
  from tools.jetlink import hud

  calls = []
  monkeypatch.setitem(sys.modules, 'cluster_renderer', SimpleNamespace(set_pv5_display_rust=calls.append))
  monkeypatch.setattr(hud.time, 'monotonic', lambda: 9.)
  for snapshot in [None, (9., {}), (9., {'pv5_display_rust': 1}), (9., {'pv5_display_rust': True}),
                   (8.69, {'pv5_display_rust': True}), (10., {'pv5_display_rust': True}), None]:
    hud.select_display_kernels(snapshot)
  assert calls == [False, False, False, True, False, False, False]


@pytest.mark.parametrize('bad_mode', [None, 0o700])
def test_split_rejects_pv5_runtime_inaccessible_to_probe(tmp_path, bad_mode):
  sources = {}
  for key in ('one', 'two'):
    host = tmp_path / key / 'input.tar.gz'
    host.parent.mkdir()
    sources[key] = host
    with tarfile.open(host, 'w:gz') as tar:
      for name in ('tools', 'tools/pv5_radar_labels', 'tools/pv5_radar_labels/runtime', 'tools/pv5_radar_labels/runtime/notices'):
        if name.endswith('/notices') and bad_mode is None:
          continue
        item = tarfile.TarInfo(name)
        item.type = tarfile.DIRTYPE
        item.mode = bad_mode if name.endswith('/notices') else 0o755
        tar.addfile(item)
      for name, data in [('SOURCE_COMMIT', key.encode()), ('tools/pv5_radar_labels/runtime/notices/provenance.json', b'{}')]:
        item = tarfile.TarInfo(name)
        item.size = len(data)
        tar.addfile(item, io.BytesIO(data))
  with pytest.raises(ValueError, match='directory'):
    builder.split(sources, tmp_path / 'parts')
  assert not (tmp_path / 'parts').exists()
