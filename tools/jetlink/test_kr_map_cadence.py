"""Synthetic mapsd -> modeld -> JetLink cadence, including cache lifetimes."""
from types import SimpleNamespace as NS

import numpy as np
import pytest

from jetlink import deferred_map as D, packed_codec as M
from openpilot.selfdrive.navigation import map_client
from test_kr_transport import SPEC
from test_nav_rl import SPEC as N16


class Messages(dict):
  def __init__(self):
    super().__init__(navInstructionCarrot=NS(allManeuvers=[]), navRoute=NS(carrotRouteId=123))
    self.recv_time = {'navInstructionCarrot': 10.}
    self.valid = {'navInstructionCarrot': True, 'navRoute': True}


@pytest.fixture(params=['n16-kr-v8', 'n16'])
def stream(monkeypatch, request):
  monkeypatch.setattr('openpilot.common.big_model_catalog.effective_id', lambda: request.param)
  source = map_client.MapInput(pv5=True)
  sm = Messages()
  base = request.param == 'n16'
  sm['navInstructionCarrot'].allManeuvers = [NS(type='turn', modifier='right', distance=100.)]
  model = NS(views={'nav_map': None}, spec=N16 if base else SPEC, client=NS(deferred_nav=True, n16_exact_map=base))
  model.set_nav_metadata = lambda v: setattr(model, 'meta', v)
  source.client = NS(is_connected=lambda: True, recv=lambda _: source.buf)
  monkeypatch.setattr(map_client, 'time', NS(monotonic=lambda: model.now / 1e9, monotonic_ns=lambda: model.now))

  def tick(i, value=None, *, age=0, elapsed=None, frame=None):
    model.now = 10_000_000_000 + (i * 50 if elapsed is None else elapsed) * 1_000_000
    source.buf = None if value is None else NS(width=256, height=256, data=bytes([value]) * 65536)
    source.client.timestamp_eof = model.now - age * 1_000_000
    source.client.timestamp_sof = sm['navRoute'].carrotRouteId
    result = source.update(model, sm, 15., camera_frame=i if frame is None else frame)
    if 'navigation' in result:
      if base:
        assert result['navigation'][10] == 1
        assert result['navigation'][-1] == pytest.approx(1. - .15 * (model.now / 1e9 - 10.))
      else:
        assert not result['navigation'].any()
    if 'nav_map' not in result:
      assert model.meta is None
      return None
    assert model.meta[0] == sm['navRoute'].carrotRouteId
    return int(result['nav_map'][0, 0])

  return tick, model, sm, source


@pytest.mark.parametrize('step', [1, 2, 4])
def test_one_second_through_wire(stream, step):
  tick, model, _, _ = stream
  sender = D.Sender(model.spec, clock=lambda: model.now, exact=model.client.n16_exact_map)
  receiver = D.Receiver(clock=lambda: model.now)
  context = np.zeros(model.spec.packed_nelem, np.float32)
  off = M._layout(model.spec) // 4
  seeds = []
  for i in range(20):
    value = tick(i, i + 1 if i % step == 0 else None)
    assert value == 1 + i // 4 * 4
    assert model.meta[1:] == (10_000_000_000 + i // 4 * 200_000_000, 10_500_000_000 + i // 4 * 200_000_000)
    context[0] = i
    context[off:off + 65536] = value
    payload, flags = sender.prepare(context, i, False, model.meta)
    assert flags == D.FLAG | M.FLAG
    if not sender.used:
      seeds.append(i)
    expanded = receiver.expand(payload, model.spec, exact=model.client.n16_exact_map)
    assert np.frombuffer(expanded, dtype=np.float32, count=1)[0] == i
    assert bytes(expanded[off*4:off*4+65536]) == bytes([value]) * 65536
  assert seeds == [0, 4, 8, 12, 16]


def test_late_and_stalled_maps(stream):
  tick, model, _, _ = stream
  assert tick(0, 1) == 1
  assert tick(4) == 1
  assert tick(5, 2) == 2
  assert tick(6, 3) == 2
  assert tick(9) == 3
  assert model.meta[1] == 10_300_000_000
  assert tick(16) is None


def test_no_extra_age_or_delay_on_gaps(stream):
  tick, _, _, _ = stream
  assert tick(0, 1, age=460) == 1
  assert tick(1, 2) == 2
  assert tick(2, 3, elapsed=255) == 3
  assert tick(3, 4, elapsed=305, frame=8) == 4


@pytest.mark.parametrize('reason', ['blank', 'cancel', 'mismatch', 'expired', 'disconnect', 'toggle'])
def test_invalidation_is_immediate(stream, reason):
  tick, model, sm, source = stream
  assert tick(0, 1) == 1
  assert tick(1, 2) == 1
  if reason == 'cancel':
    sm.valid['navInstructionCarrot'] = False
  if reason in ('mismatch', 'expired'):
    sm['navRoute'].pv5VehicleGuidance = True
    sm['navInstructionCarrot'].pv5VehicleRouteId = 123 if reason == 'expired' else 124
    sm['navInstructionCarrot'].pv5VehicleMonoTime = 8_000_000_000 if reason == 'expired' else 10_000_000_000
  if reason == 'disconnect':
    source.retry_at = 12.
    source.client.is_connected = lambda: False
  if reason == 'toggle':
    source.n16_noo_enabled = False
  assert tick(2, 0 if reason == 'blank' else None) is None
  assert source.image is None and source._n16_slot is None
  source.n16_noo_enabled = True
  source.client.is_connected = lambda: True
  sm.valid['navInstructionCarrot'] = True
  sm['navRoute'].pv5VehicleGuidance = False
  sm['navInstructionCarrot'].pv5VehicleRouteId = 0
  assert tick(3) is None
  assert tick(4, 3) == 3


def test_route_reset_reconnect_and_legacy(stream):
  tick, model, sm, _ = stream
  assert tick(0, 1) == 1
  sm['navRoute'].carrotRouteId = 456
  assert tick(1, 2) == 2
  model.reset = True
  assert tick(2, 3) == 3
  model.reset = False
  model.client = NS(deferred_nav=True, n16_exact_map=model.spec is N16)
  assert tick(3, 4) == 4
  model.client.deferred_nav = False
  assert tick(4, 5, age=1) == 5
  assert tick(5, 6, age=1) == 6
