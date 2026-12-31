"""PV5 mobile sessions. Exercise the real model selection and v3 wire path without a vehicle."""
from dataclasses import replace
import json
import struct
from types import SimpleNamespace

import numpy as np
import pytest

from openpilot.selfdrive.modeld.jetlink import compat, daemon, link, mac, selection
from openpilot.selfdrive.modeld.jetlink.contracts import JETSON_SPEC
from openpilot.selfdrive.modeld.jetlink.inputs import fill_inputs
from tools.jetlink.test_app_models import PEERS, queued_spec, stateful_spec
from tools.jetlink.test_v3 import MemoryStream, packet
from jetlink import protocol as V2, protocol_v3 as V3
from jetlink.client import JetlinkClient
from jetlink.transport.base import LinkError


@pytest.mark.parametrize(('mode', 'description'), PEERS)
@pytest.mark.parametrize('loaded', [None, link.SPEC.sha256])
def test_hello_pick_wins_over_preloaded_resident_engine(tmp_path, monkeypatch, loaded, mode, description):
  monkeypatch.setattr(daemon, 'host_attached', lambda: False)
  monkeypatch.setattr(daemon, 'TRANSPORT_MODE', mode)
  monkeypatch.setattr(daemon, 'SESSION_MODE', mode)
  # HELLO `loaded` is the resident engine (often the server's preload of the
  # last model); `pick` is the App's selection and must be requested instead.
  spec = queued_spec()
  calls = []
  def ensure(sha, nbytes, **kwargs):
    calls.append((sha, nbytes))
    return spec
  client = SimpleNamespace(pv5_app=True, t=object(), ensure_engine=ensure, state=lambda: {'loaded': loaded})
  peer = dict(description, loaded=loaded, pick={'sha256': spec.sha256, 'name': 'Springbock', 'by': 'here'})
  assert daemon.wait_for_selection(client, peer, lambda *a: None) is peer
  mac.prepare(client, peer, lambda: True, lambda: True, lambda *a: None, tmp_path, mode=mode)
  assert calls == [(spec.sha256, 0)]
  assert selection.approved_spec(tmp_path).sha256 == spec.sha256


@pytest.mark.parametrize('loaded', [None, link.SPEC.sha256])
def test_approved_pick_unloaded_after_hello_never_requests_setup_onroad(tmp_path, loaded):
  spec = queued_spec()
  selection.remember_spec(tmp_path, spec)
  peer = dict(PEERS[0][1], loaded=spec.sha256, pick={'sha256': spec.sha256})
  client = SimpleNamespace(pv5_app=True, t=object(), state=lambda: {'loaded': loaded},
                           ensure_engine=lambda *a, **kw: pytest.fail('must not switch a resident engine onroad'))
  with pytest.raises(mac.PreparationDeferred, match='ignition off'):
    mac.prepare(client, peer, lambda: False, lambda: True, lambda *a: None, tmp_path)
  assert selection.approved_spec(tmp_path).sha256 == spec.sha256


def test_hello_pick_never_approves_a_new_model_onroad(tmp_path):
  peer = dict(PEERS[0][1], loaded=link.SPEC.sha256, pick={'sha256': queued_spec().sha256})
  with pytest.raises(mac.PreparationDeferred, match='ignition off'):
    mac.prepare(SimpleNamespace(pv5_app=True), peer, lambda: False, lambda: True, lambda *a: None, tmp_path)
  assert not (tmp_path / 'selected.json').exists()


@pytest.mark.parametrize('picked', [None, {'sha256': queued_spec().sha256}])
def test_changed_app_pick_requires_reconnect(tmp_path, picked):
  peer = dict(PEERS[0][1], loaded=queued_spec().sha256, pick=picked)
  client = SimpleNamespace(pv5_app=True, t=object(), state=lambda: {'loaded': peer['loaded'], 'pick': {'sha256': stateful_spec().sha256}})
  with pytest.raises(selection.ModelChanged, match='selection changed'):
    mac.prepare(client, peer, lambda: True, lambda: True, lambda *a: None, tmp_path)
  assert not (tmp_path / 'selected.json').exists()


def test_v3_hello_pick_controls_actual_engine_request(tmp_path):
  spec = replace(JETSON_SPEC, sha256='a' * 64)
  peer = {'protocol': 3, 'backend': 'ort', 'device': 'coreml-Apple M2',
          'loaded': link.SPEC.sha256, 'pick': {'sha256': spec.sha256}}
  incoming = packet(3, V3.Msg.HELLO_RESP, 1, json.dumps(peer).encode())
  incoming += packet(3, V3.Msg.STATE_RESP, 2, json.dumps({'loaded': peer['loaded']}).encode())
  incoming += packet(3, V3.Msg.ENGINE_RESP, 3, json.dumps({'state': 'ready', 'spec': spec.to_dict()}).encode())
  stream = MemoryStream(3, incoming)
  client = JetlinkClient(stream)
  stream.protocol_version = 3
  client.pv5_app = True
  hello = client.hello()
  stream.out.clear()
  mac.prepare(client, hello, lambda: True, lambda: True, lambda *a: None, cache=tmp_path)
  request = {'sha256': spec.sha256, 'nbytes': 0, 'frame_skip': spec.frame_skip}
  assert stream.out == packet(3, V3.Msg.STATE_REQ, 2, b'{}') + packet(3, V3.Msg.ENGINE_REQ, 3, json.dumps(request).encode())
  assert client.spec.sha256 == spec.sha256


@pytest.mark.parametrize('client_type', [JetlinkClient, compat.V3Client])
@pytest.mark.parametrize('gadget', [False, True])
def test_v3_app_navigation_frames_and_map_lifetime(client_type, gadget, tmp_path):
  # A valid App choice, distinct from both pinned models. Use real approval and
  # engine selection, then compare the complete wire bytes with a separate encoder.
  spec = replace(JETSON_SPEC, sha256='a' * 64)
  peer = {'protocol': 3, 'backend': 'ort', 'device': 'coreml-Apple M2', 'loaded': spec.sha256}
  incoming = packet(3, V3.Msg.STATE_RESP, 1, json.dumps(peer).encode())
  incoming += packet(3, V3.Msg.ENGINE_RESP, 2, json.dumps({'state': 'ready', 'spec': spec.to_dict()}).encode())
  stream = MemoryStream(3, incoming, gadget=gadget)
  stream.protocol_version = 3
  if client_type is JetlinkClient:
    stream.wire_protocol = V2  # jetlinkd selects v3 on the multi-version transport
  client = client_type(stream, deadline=2)
  client.pv5_app = True
  mac.prepare(client, peer, lambda: True, lambda: True, lambda *a: None, cache=tmp_path)
  images = np.arange(spec.warped_nbytes, dtype=np.uint8)
  packed = np.zeros(spec.packed_nelem, np.float32)
  arrays = np.split(packed, np.cumsum(spec.packed_sizes[:-1]))
  views = {key: a.reshape(shape) for (key, shape), a in zip(spec.packed_shapes.items(), arrays, strict=True)}
  pixels = np.arange(65536, dtype=np.uint8).reshape(256, 256)
  inputs = {'desire_pulse': np.eye(8, dtype=np.float32)[2], 'traffic_convention': np.array([1, 0], np.float32),
            'action_t': np.array([.25, .5], np.float32), 'nav_map': pixels, 'navigation': np.arange(47, dtype=np.float32)}
  last_desire = np.zeros(8, np.float32)
  for frame, send_map in enumerate([True, False, True, True, True, False, True]):
    stream.out.clear()
    if frame == 1:
      inputs['navigation'][0] = 123
    if frame == 2:
      pixels[0, 0] = 255
    if frame == 4:
      del inputs['nav_map'], inputs['navigation']
    fill_inputs(views, inputs, last_desire)
    original = packed.copy()
    reset = frame in (3, 6)
    seq = client.infer_begin(images, packed, frame, reset=reset, want_state=True)
    flags = 6 | int(reset) | (8 if send_map else 0)
    scalars = packed[:12].tobytes() + packed[-47:].tobytes()
    assert len(scalars) == 236
    payload = struct.pack('<II', frame, flags) + images.tobytes() + scalars
    if send_map:
      payload += pixels.tobytes() if frame < 4 else bytes(65536)
    assert len(stream.out) == len(packet(3, 8, seq, payload, gadget))
    assert stream.out == packet(3, 8, seq, payload, gadget)
    np.testing.assert_array_equal(packed, original)
    stream.incoming.extend(packet(3, 9, seq, struct.pack('<IIIII', frame, 0, 1, 2, 3) + bytes(spec.output_nbytes) + b'{}'))
    assert client.infer_end(seq).shape == (spec.output_nelem,)


@pytest.mark.parametrize('bad', [-1., 256., .5, np.inf, np.nan])
def test_v3_map_rejects_invalid_pixels_before_send(bad):
  stream = MemoryStream(3)
  stream.protocol_version = 3
  client = JetlinkClient(stream)
  client.pv5_app = True
  client.spec = JETSON_SPEC
  packed = np.zeros(JETSON_SPEC.packed_nelem, np.float32)
  packed[12] = bad
  with pytest.raises(LinkError):
    client.infer_begin(np.zeros(JETSON_SPEC.warped_shape, np.uint8), packed)
  assert not stream.out


def test_v3_warmup_and_engine_reload_send_blank_map_without_telemetry():
  stream = MemoryStream(3)
  stream.protocol_version = 3
  client = JetlinkClient(stream)
  client.pv5_app = True
  spec = JETSON_SPEC
  images = np.zeros(spec.warped_shape, np.uint8)
  packed = np.zeros(spec.packed_nelem, np.float32)
  for frame, reset in enumerate((True, False)):
    seq = 1 + 2 * frame
    ready = json.dumps({'state': 'ready', 'spec': spec.to_dict()}).encode()
    stream.incoming.extend(packet(3, 4, seq, ready))
    client.ensure_engine(spec.sha256, spec.nbytes, frame_skip=spec.frame_skip)
    stream.out.clear()
    stream.incoming.extend(packet(3, 9, seq + 1, struct.pack('<IIIII', frame, 0, 1, 2, 3) + bytes(spec.output_nbytes)))
    client.infer(images, packed, frame, reset=reset)
    assert struct.unpack_from('<II', stream.out, 32) == (frame, 12 | int(reset))
    assert client.last_request_bytes == 8 + spec.warped_nbytes + 236 + 65536


@pytest.mark.parametrize('change', [{'nav_map': (1, 1, 128, 512)}, {'navigation': (47, 1)}])
def test_v3_map_rejects_wrong_shape_even_when_byte_count_matches(change):
  stream = MemoryStream(3)
  stream.protocol_version = 3
  client = JetlinkClient(stream)
  client.pv5_app = True
  spec = replace(JETSON_SPEC, input_shapes={**JETSON_SPEC.input_shapes, **change})
  client.spec = spec
  with pytest.raises(LinkError, match='navigation layout'):
    client.infer_begin(np.zeros(spec.warped_shape, np.uint8), np.zeros(spec.packed_nelem, np.float32))
  assert not stream.out


@pytest.mark.parametrize('pick', [None, 'bad', {'sha256': 42}, {'sha256': 'z' * 64}])
def test_invalid_pick_does_not_bypass_resident_wait(monkeypatch, pick):
  monkeypatch.setattr(daemon, 'TRANSPORT_MODE', 'usb')
  monkeypatch.setattr(daemon, 'SESSION_MODE', 'usb')
  monkeypatch.setattr(daemon, 'host_attached', lambda: False)
  with pytest.raises(mac.PreparationDeferred, match='disconnected'):
    daemon.wait_for_selection(SimpleNamespace(pv5_app=True), dict(PEERS[0][1], loaded=None, pick=pick), lambda *a: None)


def test_non_pv5_app_keeps_preload_and_prior_wire(tmp_path):
  peer = dict(PEERS[0][1], loaded=link.SPEC.sha256, pick={'sha256': queued_spec().sha256})
  calls = []
  def ensure(sha, *a, **kw):
    calls.append(sha)
    return link.SPEC
  client = SimpleNamespace(t=object(), ensure_engine=ensure, state=lambda: peer)
  mac.prepare(client, peer, lambda: False, lambda: True, lambda *a: None, tmp_path)
  assert calls == [peer['loaded']]
  stream = MemoryStream(3)
  stream.protocol_version = 3
  client = JetlinkClient(stream)
  client.spec = JETSON_SPEC
  context = np.arange(JETSON_SPEC.packed_nelem, dtype=np.float32)
  client.infer_begin(np.zeros(JETSON_SPEC.warped_shape, np.uint8), context, frame_id=42)
  assert struct.unpack_from('<II', stream.out, 32) == (42, 4)
  assert client.last_request_bytes == 8 + JETSON_SPEC.warped_nbytes + context.nbytes


@pytest.mark.parametrize('real,protocol,expected', [(True, 3, True), (False, 3, False), (True, 2, False)])
def test_app_scope_checks_live_vehicle_first(monkeypatch, real, protocol, expected):
  from openpilot.selfdrive.navigation import local_tiles
  monkeypatch.setattr(local_tiles, 'is_pv5', lambda raw: raw == b'pv5')
  peer = dict(PEERS[0][1], protocol=protocol)
  params = SimpleNamespace(get=lambda key: b'other' if not real and key == 'CarParams' else b'pv5')
  assert daemon.pv5_app_session(peer, 'usb', params) is expected
  assert not daemon.pv5_app_session(dict(peer, carrot_host='jetson'), 'usb', params)
  assert not daemon.pv5_app_session(peer, 'usb', SimpleNamespace(get=lambda key: None))
  assert not daemon.pv5_app_session(peer, 'usb', SimpleNamespace())


def test_state_pick_arrives_while_waiting_for_preload(monkeypatch):
  monkeypatch.setattr(daemon, 'TRANSPORT_MODE', 'usb')
  monkeypatch.setattr(daemon, 'SESSION_MODE', 'usb')
  monkeypatch.setattr(daemon, 'host_attached', lambda: True)
  monkeypatch.setattr(daemon.time, 'sleep', lambda _: None)
  peer = dict(PEERS[0][1], loaded=None)
  current = {'loaded': link.SPEC.sha256, 'pick': {'sha256': queued_spec().sha256}}
  client = SimpleNamespace(pv5_app=True, state=lambda: current)
  result = daemon.wait_for_selection(client, peer, lambda *a: None)
  assert result['pick'] == current['pick']


def test_new_pick_while_idle_invalidates_even_a_matching_resident_engine():
  client = SimpleNamespace(pv5_app=True, spec=link.SPEC)
  stale = {'loaded': link.SPEC.sha256, 'pick': {'sha256': queued_spec().sha256}}
  with pytest.raises(selection.ModelChanged, match='selection changed'):
    selection.check_loaded(client, stale)
  client.pv5_app = False
  selection.check_loaded(client, stale)


def test_approved_but_unloaded_pick_cannot_finish_setup_after_ignition(tmp_path):
  spec = queued_spec()
  selection.remember_spec(tmp_path, spec)
  peer = dict(PEERS[0][1], loaded=None, pick={'sha256': spec.sha256})
  offroad = True
  def ensure(*a, **kw):
    nonlocal offroad
    offroad = False
    return spec
  client = SimpleNamespace(pv5_app=True, t=object(), state=lambda: peer, ensure_engine=ensure)
  with pytest.raises(mac.PreparationDeferred, match='ignition off'):
    mac.prepare(client, peer, lambda: offroad, lambda: True, lambda *a: None, tmp_path)
  assert selection.approved_spec(tmp_path).to_dict() == spec.to_dict()


def test_invalid_navigation_instruction_never_updates_the_map_cache():
  stream = MemoryStream(3)
  stream.protocol_version = 3
  client = JetlinkClient(stream)
  client.pv5_app = True
  client.spec = JETSON_SPEC
  packed = np.zeros(JETSON_SPEC.packed_nelem, np.float32)
  packed[-1] = np.nan
  with pytest.raises(LinkError):
    client.infer_begin(np.zeros(JETSON_SPEC.warped_shape, np.uint8), packed)
  assert not stream.out and client._v3_map is None
