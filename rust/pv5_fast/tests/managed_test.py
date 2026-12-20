"""Managed startup and JetLink handover, without changing any device setting."""
import hashlib
import json
import os
from types import SimpleNamespace as NS

import numpy as np
import pytest

from jetlink import pv5_fast as fast, protocol as P
from jetlink.client import JetlinkClient
from openpilot.cereal import car
from openpilot.common import pv5_fast as kernels, pv5_rust_status as status


NATIVE = kernels._library()


@pytest.fixture(autouse=True)
def isolate(monkeypatch, tmp_path):
  monkeypatch.setattr(status, 'BOOT_CHOICE', tmp_path / 'rust-boot')
  for name in ('PV5_RUST_MANAGED', 'PV5_RUST_LIB', 'PV5_RUST_FAST', 'PV5_RUST_AIO'):
    monkeypatch.delenv(name, raising=False)
  for name in ('_host', '_calls', '_last'):
    monkeypatch.setattr(fast, name, getattr(fast, name))
  yield
  kernels._library.cache_clear()


def test_packaged_arm_identity():
  data = kernels.PACKAGED.read_bytes()
  assert data[:6] == b'\x7fELF\x02\x01' and data[16:20] == b'\x03\x00\xb7\x00'
  assert hashlib.sha256(data).hexdigest() == kernels.SHA256


@pytest.mark.parametrize('on,car_id,not_car,valid,mode', [
  (False, 'KIA_PV5', False, True, 'off'), (True, 'KIA_PV5', False, True, '1'),
  (True, 'KIA_PV5', False, False, 'missing'), (True, 'KIA_PV5', True, True, 'invalid'),
  (True, 'OTHER', False, True, 'invalid'), (True, '', False, True, 'invalid')])
def test_startup(monkeypatch, on, car_id, not_car, valid, mode):
  raw = car.CarParams.new_message(carFingerprint=car_id, brand='hyundai', notCar=not_car).to_bytes() if car_id else b'bad'
  monkeypatch.setenv('PV5_RUST_LIB', '/ignored')
  monkeypatch.setenv('PV5_RUST_FAST', '1')
  monkeypatch.setenv('PV5_RUST_AIO', '1')
  monkeypatch.setattr(kernels, 'packaged', lambda: object() if valid else None)
  status.configure(NS(get_bool=lambda k: on, get=lambda k: raw))
  assert os.getenv('PV5_RUST_MANAGED') == mode and 'PV5_RUST_LIB' not in os.environ
  for key in ('PV5_RUST_FAST', 'PV5_RUST_AIO'):
    assert (os.getenv(key) == '1') == (mode == '1')


@pytest.mark.parametrize('initial', [False, True])
def test_reboot_only(monkeypatch, tmp_path, initial):
  from openpilot.common import params
  raw = car.CarParams.new_message(carFingerprint='KIA_PV5', brand='hyundai').to_bytes()
  requested = initial
  db = NS(get_bool=lambda k: requested, get=lambda k: raw)
  monkeypatch.setattr(params, 'Params', lambda: db)
  monkeypatch.setattr(kernels, 'packaged', lambda: object())
  monkeypatch.setattr(status, 'LINK_STATUS', tmp_path / 'link')
  monkeypatch.setattr(status, 'MODEL_STATUS', tmp_path / 'model')
  status.configure(db)
  for requested in (not initial, initial, not initial):
    status.configure(db)
    assert (os.getenv('PV5_RUST_FAST') == '1') == initial
    assert status.snapshot()['enabled'] == initial
    monkeypatch.delenv('PV5_RUST_MANAGED')
    snap = status.snapshot()
    assert not snap['mode_known'] and snap['latched'] == initial and snap['requested'] == requested
    assert snap['comma'] == snap['jetson'] == 'unknown'
  monkeypatch.setattr(status, 'BOOT_CHOICE', tmp_path / 'next-boot')
  status.configure(db)
  assert status.snapshot()['enabled'] == requested
  assert (os.getenv('PV5_RUST_FAST') == '1') == requested


def test_invalid_boot_choice_fails_closed():
  status.BOOT_CHOICE.write_bytes(b'11')
  status.configure(NS(get_bool=lambda k: True))
  assert os.getenv('PV5_RUST_MANAGED') == 'invalid' and 'PV5_RUST_FAST' not in os.environ


def test_boot_choice_rejects_links_and_shared_writers(tmp_path):
  target = tmp_path / 'spoof'
  target.write_bytes(b'1')
  status.BOOT_CHOICE.symlink_to(target)
  with pytest.raises(OSError):
    status.boot_choice(None)
  status.BOOT_CHOICE.unlink()
  status.BOOT_CHOICE.write_bytes(b'1')
  status.BOOT_CHOICE.chmod(0o666)
  with pytest.raises(ValueError):
    status.boot_choice(None)


def test_status_only_fresh_successes(monkeypatch, tmp_path):
  from openpilot.common import params
  monkeypatch.setattr(params, 'Params', lambda: NS(get_bool=lambda k: False))
  monkeypatch.setattr(status, 'LINK_STATUS', tmp_path / 'link')
  monkeypatch.setattr(status, 'MODEL_STATUS', tmp_path / 'model')
  monkeypatch.setattr(status, 'time', NS(monotonic=lambda: 100.))
  def row(calls):
    return dict(state='active', age=.1, calls=calls)
  data = dict(updated=99., state='ready', rust_boot='1', peer={'carrot_host': 'jetson'}, rust=row(34),
              telemetry_updated=98., telemetry={'pv5_rust': row(18)})
  status.LINK_STATUS.write_text(json.dumps(data))
  status.MODEL_STATUS.write_text(json.dumps(dict(updated=99., rust=row(10))))
  snap = status.snapshot()
  assert snap['enabled'] and not snap['requested'] and snap['latched']
  assert (snap['comma'], snap['comma_calls'], snap['jetson'], snap['jetson_calls']) == ('active', 44, 'active', 18)
  data['telemetry_updated'] = 90.
  status.LINK_STATUS.write_text(json.dumps(data))
  assert status.snapshot()['jetson'] == 'stale'
  data['telemetry_updated'] = 99.
  data['telemetry']['pv5_rust']['calls'] = True
  status.LINK_STATUS.write_text(json.dumps(data))
  assert status.snapshot()['jetson'] == 'invalid'
  data['state'] = 'retrying'
  status.LINK_STATUS.write_text(json.dumps(data))
  assert status.snapshot()['jetson'] == 'unknown'
  status.LINK_STATUS.write_text('{')
  status.MODEL_STATUS.write_text('x'*65537)
  assert status.snapshot()['comma'] == 'unknown'


def test_real_hello_and_jetson_session_handover(monkeypatch):
  import park_update
  from tools.jetlink.server import CarrotSession, DisplayTelemetry, Session
  from jetlink import request_chunks, deferred_map
  from jetlink.transport.base import Message
  lib = NATIVE
  assert lib is not None, 'Run the managed suite with the native PC library enabled'
  monkeypatch.setattr(kernels, 'packaged', lambda: lib)
  monkeypatch.setattr(park_update, 'usb_connection', lambda t: True)
  monkeypatch.setattr(Session, 'handle', lambda *args: None)
  telemetry = DisplayTelemetry(NS(read=lambda: {}))
  receiver = object.__new__(CarrotSession)
  receiver.hud_inference_timing = True
  receiver.t = NS(protocol_version=2)
  receiver.telemetry = telemetry
  receiver.request_chunks = request_chunks.Receiver()
  receiver.deferred_maps = deferred_map.Receiver()
  def transmit(kind, seq, obj):
    assert kind == P.Msg.HELLO_REQ
    receiver.handle(Message(kind, seq, 0, memoryview(json.dumps(obj).encode())))
  client = JetlinkClient(NS(protocol_version=2, send_json=transmit))
  client._expect = lambda *args: NS(payload=b'{"protocol":2}')
  for on in (False, True, False, True):
    client.pv5_rust = on
    client.hello()
    assert telemetry.read()['pv5_rust']['state'] == ('ready' if on else 'off')
    src = np.arange(256, dtype=np.uint8)
    dst = np.empty(256, dtype=np.float16)
    assert fast.image(src, dst) is on
    assert telemetry.read()['pv5_rust']['calls'] == int(on)
    if on:
      np.testing.assert_array_equal(src, dst)
      assert telemetry.read()['pv5_rust']['state'] == 'active'
  monkeypatch.setattr(kernels, 'packaged', lambda: None)
  client.hello()
  assert fast.activity()['state'] == 'missing' and not fast.image(src, dst)
  for abi in (True, '3', 3.0, 2, None):
    fast.host_session(abi)
    assert fast.activity()['state'] == 'off'


def test_cached_jetson_queue_switches_after_warmup(monkeypatch):
  from jetlink import input_cast, queues
  from jetlink.spec import ModelSpec
  from openpilot.common.big_model_catalog import model_spec
  spec = ModelSpec.from_dict(model_spec('n16'))
  data = {n: np.zeros(shape, np.float16 if n == 'new_img' else np.float32) for n, shape in spec.input_shapes.items()}
  src = np.arange(spec.warped_nbytes, dtype=np.uint8).reshape(spec.warped_shape)
  fallback = []
  def legacy(source, dest):
    fallback.append(True)
    dest[:] = source
  monkeypatch.setattr(kernels, 'packaged', lambda: NATIVE)
  monkeypatch.setattr(fast, '_image', None)
  monkeypatch.setattr(input_cast, 'native_u8_to_f16', lambda: legacy)
  fast.host_session(None)
  q = queues.make_queues(spec, data, native_image=True)
  for abi in (None, 3, None, 3):
    fast.host_session(abi)
    before = len(fallback)
    data['new_img'].fill(-1)
    q._copy_image(src, data)
    assert len(fallback) == before + int(abi is None)
    assert fast.activity()['calls'] == int(abi == 3)
    np.testing.assert_array_equal(data['new_img'], src)
  # A graph-installed converter must still own image staging.
  q.input_cast = legacy
  q._copy_image(src, data)
  assert len(fallback) == 3 and fast.activity()['calls'] == 1
