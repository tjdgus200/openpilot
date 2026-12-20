"""KR v8 negotiated USB and local IPC, without hardware or downloaded models."""
from dataclasses import replace
import json
from pathlib import Path
from types import SimpleNamespace as NS

import numpy as np
import pytest

from jetlink import output_projection as C, deferred_map as D, packed_codec as M, protocol as P, request_chunks
from jetlink.queues import make_queues
from jetlink.spec import ModelSpec
from jetlink.transport.base import LinkError
from openpilot.selfdrive.modeld.jetlink import link
from openpilot.selfdrive.modeld.jetlink.contracts import parse_outputs
from openpilot.selfdrive.modeld.parse_model_outputs import Parser
from test_output_projection import pair
from test_nav_rl import SPEC as N16
from tools.jetlink.server import CarrotSession

SPEC = ModelSpec.from_dict(json.loads((Path(__file__).resolve().parents[2] /
  'openpilot/selfdrive/modeld/model_catalog/n16-kr-v8.json').read_text(encoding='utf-8')))


def kr_pair(*, direct=True, spec=SPEC):
  client, session, loaded, outputs = pair()
  session.__class__ = CarrotSession
  session.deferred_maps = D.Receiver()
  session.request_chunks = request_chunks.Receiver()
  session.usb_display = session.hud_wifi_supported = False
  session.telemetry.health = None
  session.host.loaded_sha = lambda: spec.sha256
  loaded.spec = spec
  loaded.queues = make_queues(spec, loaded.host_inputs, direct_map=direct, native_image=direct)
  client.t.handler = lambda msg: session.handle(msg) if msg.msg_type == P.Msg.HELLO_REQ else session._infer(loaded, msg)
  result = client.hello()
  client.spec = spec
  assert C.matches(result[C.KR_CAPABILITY], kr=True) and D.matches(result[D.KR_CAPABILITY], kr=True)
  assert client.select_n16_exact_map(True) == C.eligible(spec)
  assert client.deferred_map_available and client.output_projection_available
  client.project_output = True
  return client, session, loaded, outputs


@pytest.mark.parametrize('direct', [False, True])
def test_full_compact_equivalence_and_current_frame_map(direct):
  client, session, loaded, outputs = kr_pair(direct=direct)
  rng = np.random.default_rng(17)
  now = [10_000_000_000]
  client.map_sender = D.Sender(SPEC, clock=lambda: now[0])
  session.deferred_maps = D.Receiver(clock=lambda: now[0])
  for i, value in enumerate([11, 11, 22, 22, 0, 33, 33]):
    image = np.full(SPEC.warped_shape, i, np.uint8)
    packed = np.zeros(SPEC.packed_nelem, np.float32)
    off = M._layout(SPEC) // 4
    packed[off:off+65536] = value
    packed[0] = i
    if i in (0, 5):
      stamp = now[0]
    meta = (77, stamp, stamp + 500_000_000) if value else (0, 0, 0)
    outputs['outputs'][:] = rng.normal(0, .2, outputs['outputs'].shape)
    for name, target in SPEC.state_pairs.items():
      outputs[target].fill(i + 1)
    seq = client.infer_begin(image, packed, i, nav_metadata=meta, want_state=True)
    assert client.flush_map() == 0
    result = client.infer_end(seq)
    assert client.last_map_used == (i in (1, 3, 6))
    assert np.all(loaded.host_inputs['nav_map'] == value)
    assert loaded.host_inputs['desire'].flat[0] == i
    assert np.array_equal(loaded.host_inputs['new_img'], image)
    for name, target in SPEC.state_pairs.items():
      assert np.array_equal(loaded.host_inputs[name], outputs[target])
    full = parse_outputs(Parser(), SPEC, outputs['outputs'].ravel().copy())
    compact = parse_outputs(Parser(), SPEC, result, kr_projected=True)
    assert set(compact) == set(full) - C.OMITTED
    assert all(compact[k].tobytes() == full[k].tobytes() for k in compact)
    now[0] += 50_000_000


@pytest.mark.parametrize('fault', ['output', 'state', 'no_hello'])
def test_server_still_checks_complete_output_and_identity(fault):
  client, session, loaded, outputs = kr_pair()
  if fault == 'output':
    outputs['outputs'].flat[-1] = np.nan
  elif fault == 'state':
    outputs[next(iter(SPEC.state_pairs.values()))].flat[-1] = np.inf
  else:
    session._kr_projection = False
  with pytest.raises(LinkError):
    client.infer(np.zeros(SPEC.warped_shape, np.uint8), np.zeros(SPEC.packed_nelem, np.float32))
  assert all(not np.any(v) for v in loaded.queues.state.values())


def test_old_peer_rehello_and_wrong_contract():
  client, session, loaded, _ = kr_pair()
  assert not C.kr_eligible(replace(SPEC, frame_skip=2))
  assert not C.kr_eligible(replace(SPEC, output_slices={**SPEC.output_slices, 'plan': slice(0, 2)}))
  assert not C.matches(C.descriptor(), kr=True)
  assert not D.matches(D.descriptor(), kr=True)
  assert not D.matches(dict(D.descriptor(kr=True), version=True), kr=True)
  # Old host advertises only N16, even with the new client.
  client.t.handler = lambda msg: client.t.send(P.Msg.HELLO_RESP, msg.seq, (json.dumps({
    'protocol': 2, 'stateful_v2': True, M.CAPABILITY: True, C.CAPABILITY: C.descriptor(),
    D.CAPABILITY: D.descriptor()}).encode(),))
  client.hello()
  client.spec = SPEC
  assert not client.output_projection_available and not client.deferred_map_available
  assert not client.project_output
  client.t.handler = lambda msg: session._infer(loaded, msg)
  assert client.infer(np.zeros(SPEC.warped_shape, np.uint8), np.zeros(SPEC.packed_nelem, np.float32)).size == C.FULL_COUNT


def test_kr_map_must_be_negotiated_even_if_n16_was_confirmed():
  client, session, _, _ = kr_pair()
  session.kr_map_negotiated = False
  assert session.deferred_negotiated
  now = 10_000_000_000
  client.map_sender = D.Sender(SPEC, clock=lambda: now)
  seq = client.infer_begin(np.zeros(SPEC.warped_shape, np.uint8), np.zeros(SPEC.packed_nelem, np.float32),
                           1, nav_metadata=(7, now, now + 500_000_000))
  with pytest.raises(LinkError, match='BAD_SHAPE'):
    client.infer_end(seq)
  assert session.deferred_maps.cached is None


@pytest.mark.parametrize('case', ['expired', 'route', 'reset', 'gap', 'invalid', 'cancel', 'corrupt', 'no_seed', 'wrap'])
@pytest.mark.parametrize('spec', [SPEC, N16], ids=['kr', 'base'])
def test_exact_cache_guards(case, spec):
  start = 10_000_000_000
  now = [start]
  tx, rx = D.Sender(spec, exact=spec is N16, clock=lambda: now[0]), D.Receiver(clock=lambda: now[0])
  data = np.ones(spec.packed_nelem, np.float32)
  meta = (99, start, start + 500_000_000)
  seed, flags = tx.prepare(data, 0xffffffff, False, meta)
  assert flags == M.FLAG | D.FLAG
  if case == 'corrupt':
    broken = bytearray(seed)
    broken[D.UPDATE.size + M._layout(spec)] ^= 1
    with pytest.raises(ValueError):
      rx.expand(broken, spec, exact=spec is N16)
    return
  rx.expand(seed, spec, exact=spec is N16)
  if case == 'route': meta = (100, *meta[1:])
  if case == 'cancel': meta = (0, 0, 0)
  if case == 'expired': now[0] += 501_000_000
  if case == 'invalid': data[M._layout(spec)//4] = -.0
  packet, flags = tx.prepare(data, int(case == 'gap'), case == 'reset', meta)
  assert tx.used == (case in ('no_seed', 'wrap'))
  if case == 'no_seed':
    rx.clear()
    with pytest.raises(ValueError):
      rx.expand(packet, spec, exact=spec is N16)
    return
  if flags & D.FLAG:
    packet = rx.expand(packet, spec, exact=spec is N16)
  if flags & M.FLAG:
    packet = M.decode(packet, spec)
  assert bytes(packet) == data.tobytes()


@pytest.mark.parametrize('kr,raw,enabled', [(False, False, True), (True, False, True), (True, True, True), (True, False, False)])
def test_ipc_model_specific_selection(monkeypatch, kr, raw, enabled):
  hello = {'spec': SPEC.to_dict(), C.IPC_CAPABILITY: C.descriptor(kr=kr), D.IPC_CAPABILITY: D.descriptor(kr=kr)}
  monkeypatch.setenv('JETLINK_COMPACT_REPLY', str(int(enabled)))
  monkeypatch.setenv('JETLINK_DEFER_NAV', str(int(enabled)))
  monkeypatch.setenv('SEND_RAW_PRED', '1' if raw else '')
  monkeypatch.setattr(link.socket, 'AF_UNIX', 1, raising=False)
  monkeypatch.setattr(link.socket, 'socket', lambda *a: NS(connect=lambda *a: None, settimeout=lambda *a: None, close=lambda: None))
  monkeypatch.setattr(link, 'receive', lambda *a: json.dumps(hello).encode())
  client = link.Client()
  assert client.project_output == (kr and not raw and enabled)
  assert client.deferred_nav == (kr and enabled)


def test_n16_negotiated_inline_seed_preview_and_live_guidance():
  client, session, loaded, _ = kr_pair(spec=N16)
  assert session.n16_exact_map
  client.deadline = 2.
  client.retain_nav_pixels = True
  image = np.zeros(N16.warped_shape, np.uint8)
  context = np.zeros(N16.packed_nelem, np.float32)
  offset = M._layout(N16) // 4
  nav = sum(N16.packed_sizes[:list(N16.packed_shapes).index('navigation')])
  for frame, level in enumerate([12, 12, 24, 24, 0]):
    if frame % 2 == 0:
      now = D.time.monotonic_ns()
    context[offset:offset+65536] = level
    context[nav+46] = 1 - frame * .01
    meta = (77, now, now + 500_000_000) if level else (0, 0, 0)
    seq = client.infer_begin(image, context, frame, nav_metadata=meta, capture_inline_nav=True)
    assert client.last_map_used == (frame in (1, 3))
    assert client.flush_map() == 0
    assert client.infer_end(seq).size == C.COUNT
    assert np.all(loaded.host_inputs['nav_map'] == level)
    assert loaded.host_inputs['navigation'].flat[46] == context[nav+46]
    pixels = client.map_sender.cached['pixels'] if client.last_map_used else client.preview_inline_map[0]
    assert bytes(pixels) == bytes([level]) * 65536
  assert session.deferred_maps.cached is None


@pytest.mark.parametrize('descriptor', [None, D.descriptor(), D.descriptor(kr=True), dict(D.descriptor(exact=True), version=True)])
def test_n16_reconnect_to_old_or_wrong_host(descriptor):
  client, _, _, _ = kr_pair(spec=N16)
  hello = {'protocol': 2, 'stateful_v2': True, M.CAPABILITY: True,
           D.CAPABILITY: D.descriptor(), D.EXACT_CAPABILITY: descriptor}
  client.t.handler = lambda msg: client.t.send(P.Msg.HELLO_RESP, msg.seq, (json.dumps(hello).encode(),))
  client.hello()
  client.spec = N16
  assert client.deferred_map_available and not client.select_n16_exact_map(True)
  assert client.map_sender is None


def test_n16_host_rejects_unnegotiated_seed():
  client, session, _, _ = kr_pair(spec=N16)
  session.n16_exact_map = False
  now = D.time.monotonic_ns()
  seq = client.infer_begin(np.zeros(N16.warped_shape, np.uint8), np.ones(N16.packed_nelem, np.float32),
                           1, nav_metadata=(7, now, now + 500_000_000))
  with pytest.raises(LinkError, match='BAD_SHAPE'):
    client.infer_end(seq)
  assert session.deferred_maps.cached is None


@pytest.mark.parametrize('enabled,exact', [(False, True), (True, False), (True, True)])
def test_n16_exact_ipc(monkeypatch, enabled, exact):
  hello = {'spec': N16.to_dict(), D.IPC_CAPABILITY: D.descriptor()}
  if exact:
    hello[D.EXACT_CAPABILITY] = D.descriptor(exact=True)
  monkeypatch.setenv('JETLINK_DEFER_NAV', str(int(enabled)))
  monkeypatch.setattr(link.socket, 'AF_UNIX', 1, raising=False)
  monkeypatch.setattr(link.socket, 'socket', lambda *a: NS(connect=lambda *a: None, settimeout=lambda *a: None, close=lambda: None))
  monkeypatch.setattr(link, 'receive', lambda *a: json.dumps(hello).encode())
  client = link.Client()
  assert client.deferred_nav == enabled
  assert client.n16_exact_map == (enabled and exact)


def test_n16_exact_only_for_live_pv5_on_jetson(monkeypatch):
  from openpilot.selfdrive.modeld.jetlink import daemon
  from openpilot.selfdrive.navigation import local_tiles
  monkeypatch.setattr(local_tiles, 'is_pv5', lambda raw: raw == b'pv5')
  client, _, _, _ = kr_pair(spec=N16)
  for raw, host, expected in [(b'pv5', 'jetson', True), (None, 'jetson', False),
                              (b'other', 'jetson', False), (b'pv5', 'app', False)]:
    params = {'CarParams': raw}
    assert daemon.select_n16_exact_map(client, params, {'carrot_host': host}) == expected
    assert client.use_n16_exact_map == expected
