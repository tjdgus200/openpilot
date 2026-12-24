import hashlib
import os
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).parent))
import pv5_ssd_receiver as ssd


def model(data):
  return hashlib.sha256(data).hexdigest()


def request(sha, offset=0, data=b''):
  return ssd.HEADER.pack(bytes.fromhex(sha), offset) + data


@pytest.fixture
def stage(tmp_path, monkeypatch):
  if not hasattr(os, 'O_DIRECTORY'):
    pytest.skip('Jetson receiver requires POSIX directory descriptors')
  data = b'a model fixture'
  sha = model(data)
  permission = [True]
  receiver = ssd.Receiver(tmp_path, {sha: len(data)}, lambda: permission[0], clock=lambda: 10.)
  monkeypatch.setattr(receiver, '_space', lambda need: True)
  try:
    yield SimpleNamespace(data=data, sha=sha, receiver=receiver, permission=permission,
                          final=tmp_path / (sha[:16] + '.onnx'), temp=tmp_path / ssd.TEMP)
  finally:
    receiver.close()


def send(stage, offset=0, data=b'', received=10., busy=False):
  return stage.receiver.handle(request(stage.sha, offset, data), received, busy)


def test_stage_atomically_without_engine_or_boot_metadata(stage):
  marker = stage.final.parent / 'last-loaded.json'
  marker.write_bytes(b'current')
  assert send(stage) == ssd.result(stage.sha, 'send')
  assert send(stage, data=stage.data[:4]) == ssd.result(stage.sha, 'send', 4)
  assert stage.temp.read_bytes() == stage.data[:4]
  assert not stage.final.exists()
  assert send(stage, 4, stage.data[4:]) == ssd.result(stage.sha, 'ready', len(stage.data))
  assert stage.final.read_bytes() == stage.data
  assert marker.read_bytes() == b'current'
  assert not stage.temp.exists()
  assert send(stage)['state'] == 'ready'


def test_incremental_existing_file_and_repair(stage, monkeypatch):
  monkeypatch.setattr(ssd, 'CHECK_BYTES', 4)
  stage.final.write_bytes(stage.data)
  offsets = list(range(4, len(stage.data), 4))
  for offset in offsets:
    assert send(stage) == ssd.result(stage.sha, 'checking', offset)
  assert send(stage)['state'] == 'ready'
  stage.final.write_bytes(b'z' * len(stage.data))
  for offset in offsets:
    assert send(stage) == ssd.result(stage.sha, 'checking', offset)
  assert send(stage)['state'] == 'send'
  assert send(stage, data=stage.data)['state'] == 'ready'
  assert stage.final.read_bytes() == stage.data


def test_request_bounds_offset_busy_and_staleness(stage):
  stage.permission[0] = False
  assert send(stage)['state'] == 'busy'
  stage.permission[0] = True
  assert send(stage, busy=True)['state'] == 'busy'
  assert not stage.temp.exists()
  assert send(stage, received=9.)['state'] == 'error'
  assert send(stage, received=11.)['state'] == 'error'
  assert send(stage, offset=3)['state'] == 'error'
  assert send(stage, data=stage.data)['state'] == 'error'
  assert send(stage, data=b'x' * (ssd.CHUNK + 1))['state'] == 'error'
  assert stage.receiver.handle(request('00' * 32), 10., False)['state'] == 'error'
  assert send(stage)['state'] == 'send'
  assert send(stage, 1, b'x')['state'] == 'error'
  assert send(stage, data=stage.data + b'x')['state'] == 'error'
  assert stage.temp.stat().st_size == 0


def test_bad_hash_and_space_never_publish(stage, monkeypatch):
  monkeypatch.setattr(stage.receiver, '_space', lambda need: False)
  assert send(stage)['state'] == 'space'
  assert not stage.temp.exists()
  monkeypatch.setattr(stage.receiver, '_space', lambda need: True)
  assert send(stage)['state'] == 'send'
  assert send(stage, data=b'x' * len(stage.data))['state'] == 'error'
  assert not stage.final.exists() and not stage.temp.exists()
  assert send(stage)['state'] == 'send'
  monkeypatch.setattr(stage.receiver, '_space', lambda need: False)
  assert send(stage, data=stage.data)['state'] == 'space'
  assert not stage.final.exists() and not stage.temp.exists()


@pytest.mark.parametrize('field', ['final', 'temp'])
def test_symlinks_rejected(stage, field):
  other = stage.final.parent / 'outside'
  other.write_bytes(b'untouched')
  getattr(stage, field).symlink_to(other)
  assert send(stage)['state'] == 'error'
  assert other.read_bytes() == b'untouched'
  assert getattr(stage, field).is_symlink()


def test_reconnect_discards_incomplete_stage(stage):
  assert send(stage)['state'] == 'send'
  assert send(stage, data=stage.data[:3])['offset'] == 3
  stage.receiver.close()
  assert not stage.temp.exists() and not stage.final.exists()
  replacement = ssd.Receiver(stage.final.parent, {stage.sha: len(stage.data)}, lambda: True, clock=lambda: 10.)
  try:
    replacement._space = lambda need: True
    assert replacement.handle(request(stage.sha), 10., False) == ssd.result(stage.sha, 'send')
  finally:
    replacement.close()


def test_pinned_models_match_nine_distinct_local_specs(monkeypatch):
  from openpilot.common import big_model_catalog, pv5_live_switch
  monkeypatch.setattr(big_model_catalog, 'USB_PIN', Path('unavailable-host-pin'))
  models = ssd.pinned_models()
  assert len(models) == 9
  assert set(ssd.MODEL_PINS) == set(pv5_live_switch.MODELS)
  for key, (sha, size) in ssd.MODEL_PINS.items():
    spec = big_model_catalog.model_spec(key)
    assert big_model_catalog.catalog()[key].get('retired') is not True
    assert (sha, size) == (spec['sha256'], spec['nbytes'])
    assert models[sha] == size


def test_standalone_host_pins_do_not_require_comma_modules(monkeypatch):
  monkeypatch.setitem(sys.modules, 'openpilot.common', None)
  assert len(ssd.pinned_models()) == 9
  duplicate = ssd.MODEL_PINS['n16']
  monkeypatch.setitem(ssd.MODEL_PINS, 'impala', duplicate)
  with pytest.raises(ValueError):
    ssd.pinned_models()


def test_fresh_conflicting_hud_is_vetoed(monkeypatch):
  current = [None]
  state = SimpleNamespace(started=True)
  record = dict(sent=5., received={'deviceState': 5.}, events={'deviceState': ''},
                valid={'deviceState': True}, alive={'deviceState': True})
  from contextlib import nullcontext
  event = SimpleNamespace(which=lambda: 'deviceState', deviceState=state)
  monkeypatch.setitem(sys.modules, 'hud_protocol', SimpleNamespace(
    read_snapshot=lambda: current[0], snapshot_event_bytes=lambda *_: b''))
  monkeypatch.setitem(sys.modules, 'openpilot.cereal', SimpleNamespace(
    log=SimpleNamespace(Event=SimpleNamespace(from_bytes=lambda _: nullcontext(event)))))
  monkeypatch.setattr(ssd.time, 'monotonic', lambda: 10.)
  assert ssd.offroad_not_contradicted()
  current[0] = (10., record)
  assert not ssd.offroad_not_contradicted()
  state.started = False
  assert ssd.offroad_not_contradicted()
  state.started = True
  current[0] = (9., record)
  assert ssd.offroad_not_contradicted()


def test_nvme_cache_requires_real_writable_directory(tmp_path):
  if not hasattr(os, 'major'):
    pytest.skip('NVMe backing device detection uses Linux sysfs device numbers')
  cache = tmp_path / 'cache'
  cache.mkdir()
  sys_root = tmp_path / 'block'
  sys_root.mkdir()
  block = tmp_path / 'nvme0n1p17'
  block.mkdir()
  device = cache.stat().st_dev
  link = sys_root / f'{os.major(device)}:{os.minor(device)}'
  link.symlink_to(block, target_is_directory=True)
  assert ssd.nvme_cache(cache, sys_root)
  alias = tmp_path / 'alias'
  alias.symlink_to(cache, target_is_directory=True)
  assert not ssd.nvme_cache(alias, sys_root)
  link.unlink()
  assert not ssd.nvme_cache(cache, sys_root)
  sd = tmp_path / 'mmcblk0p17'
  sd.mkdir()
  link.symlink_to(sd, target_is_directory=True)
  assert not ssd.nvme_cache(cache, sys_root)


def test_actual_session_handles_staging_only_without_recent_inference_or_busy_engine(stage):
  from tools.jetlink import server
  import threading
  session = server.CarrotSession.__new__(server.CarrotSession)
  session.last_seq = 0
  session.ssd_receiver = stage.receiver
  session.host = SimpleNamespace(lock=threading.Lock(), job=None, ssd_last_inference=server.time.monotonic())
  replies = []
  session._send_json = lambda kind, seq, result: replies.append((kind, seq, result['state']))
  def send_message(seq):
    session.handle(SimpleNamespace(msg_type=ssd.REQUEST, seq=seq, received_ns=10_000_000_000,
                                   payload=request(stage.sha)))
  send_message(1)
  session.host.ssd_last_inference = -1.
  session.host.job = SimpleNamespace(state='building')
  send_message(2)
  session.host.job = None
  send_message(3)
  send_message(3)
  assert replies == [(ssd.RESPONSE, 1, 'busy'), (ssd.RESPONSE, 2, 'busy'), (ssd.RESPONSE, 3, 'send')]


def test_host_uses_local_installed_model_pin(stage, monkeypatch):
  from tools.jetlink import server
  from openpilot.common import jetson_model
  session = server.CarrotSession.__new__(server.CarrotSession)
  session.host = SimpleNamespace(cache=SimpleNamespace(models=stage.final.parent))
  session.ssd_receiver = None
  monkeypatch.setattr(server.pv5_ssd_receiver, 'nvme_cache', lambda path: True)
  monkeypatch.setattr(jetson_model, 'read_spec', lambda _: dict(sha256='0' * 64, nbytes=1))
  session._enable_ssd_receiver()
  assert session.ssd_receiver is None
  sha, length = next(iter(ssd.pinned_models().items()))
  monkeypatch.setattr(jetson_model, 'read_spec', lambda _: dict(sha256=sha, nbytes=length))
  session._enable_ssd_receiver()
  assert session.ssd_receiver is not None
  session._close_ssd_receiver()


def test_tampered_partial_is_discarded(stage):
  assert send(stage)['state'] == 'send'
  assert send(stage, data=stage.data[:3])['offset'] == 3
  stage.temp.write_bytes(b'bad')
  assert send(stage, 3, stage.data[3:])['state'] == 'error'
  assert not stage.temp.exists() and not stage.final.exists()
