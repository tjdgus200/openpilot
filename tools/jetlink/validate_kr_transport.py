"""PC-only A/B comparison using a locally supplied, pinned N16 or KR v8 model.

Replay synthetic images and changing maps through the real codecs and host
session with a CPU engine. No hardware timing is measured.
"""
import argparse
import hashlib
import tempfile
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import patch

import numpy as np


def main():
  if not __debug__ or Path('/TICI').exists() or Path('/etc/nv_tegra_release').exists():
    raise RuntimeError('Use a PC with Python assertions enabled')
  args = argparse.ArgumentParser(description=__doc__)
  args.add_argument('--onnx', type=Path, required=True)
  args.add_argument('--model', choices=('n16', 'n16-kr-v8'), default='n16-kr-v8')
  options = args.parse_args()
  source = options.onnx
  base = options.model == 'n16'
  import onnxruntime as ort
  from jetlink import deferred_map, output_projection, packed_codec
  from jetlink.onnx_patch import patch_file
  from jetlink.queues import make_queues
  from test_kr_transport import SPEC as KR, kr_pair
  from test_nav_rl import SPEC as N16
  from test_kr_map_cadence import Messages
  from openpilot.selfdrive.modeld.jetlink.contracts import parse_outputs
  from openpilot.selfdrive.modeld.parse_model_outputs import Parser
  from openpilot.selfdrive.navigation import map_client

  SPEC = N16 if base else KR
  with source.open('rb') as stream:
    assert source.stat().st_size == SPEC.nbytes
    assert hashlib.file_digest(stream, 'sha256').hexdigest() == SPEC.sha256
  opts = ort.SessionOptions()
  opts.intra_op_num_threads = 2
  opts.inter_op_num_threads = 1
  opts.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
  with tempfile.TemporaryDirectory() as tmp:
    patched = Path(tmp) / 'model.onnx'
    patch_file(str(source), str(patched))
    session = ort.InferenceSession(str(patched), sess_options=opts, providers=['CPUExecutionProvider'])

  now = 1_000_000_000

  def clock():
    return now

  def create_path(active):
    client, server, loaded, _ = kr_pair(direct=active, spec=SPEC)
    client.project_output = active
    client.deadline = 30.0  # CPU loopback only
    client.map_sender = deferred_map.Sender(SPEC, clock=clock, exact=client.use_n16_exact_map)
    server.deferred_maps = deferred_map.Receiver(clock=clock)
    types = {'tensor(float16)': np.float16, 'tensor(float)': np.float32}
    inputs = {v.name: np.zeros(v.shape, types[v.type]) for v in session.get_inputs()}
    loaded.host_inputs = inputs
    loaded.queues = make_queues(SPEC, inputs, direct_map=active, native_image=active)

    def run():
      loaded.outputs = dict(zip([v.name for v in session.get_outputs()], session.run(None, inputs), strict=True))
      return loaded.outputs

    loaded.engine.run = run
    loaded.engine.last_gpu_us = 0
    return client, loaded

  paths = [create_path(False), create_path(True)]
  baseline, candidate = [loaded for _, loaded in paths]
  rng = np.random.default_rng(1234)
  # Independent reference below selects a 5 Hz stream. The candidate sees
  # extra maps between ticks, invalid guidance at 7 and a reset at 10.
  with patch('openpilot.common.big_model_catalog.effective_id', return_value=options.model):
    source_map = map_client.MapInput(pv5=True)
  model = NS(views={'nav_map': None}, spec=SPEC, client=NS(deferred_nav=True, n16_exact_map=base))
  model.set_nav_metadata = lambda v: setattr(model, 'meta', v)
  source_map.client = NS(is_connected=lambda: True, recv=lambda _: buf, timestamp_sof=8)
  sm = Messages()
  sm['navInstructionCarrot'].allManeuvers = [NS(type='turn', modifier='right', distance=100.)]
  sm.recv_time['navInstructionCarrot'] = now * 1e-9
  sm['navRoute'].carrotRouteId = 8
  timer = NS(monotonic=lambda: now * 1e-9, monotonic_ns=clock)
  references = 0
  for frame in range(12):
    if frame % 4 == 0:
      stamp = now
      pixels = rng.integers(0, 256, 65536, dtype=np.uint8)
    image = rng.integers(0, 256, SPEC.warped_shape, dtype=np.uint8)
    context = np.zeros(SPEC.packed_nelem, np.float32)
    context[8], context[10] = 1, .1
    offset = packed_codec._layout(SPEC) // 4
    if frame != 7:
      context[offset:offset + 65536] = pixels
    buf = None
    if frame % 4 == 0 or frame in (2, 6):
      buf = NS(width=256, height=256, data=(pixels if frame % 4 == 0 else 255 - pixels).tobytes())
      source_map.client.timestamp_eof = now
    sm.valid['navInstructionCarrot'] = frame != 7
    model.reset = frame in (0, 10)
    with patch.object(map_client, 'time', timer):
      selected = source_map.update(model, sm, 15., camera_frame=frame)
    assert model.meta == ((8, stamp, stamp + 500_000_000) if frame != 7 else None)
    # A negotiated IPC link serializes missing metadata as three zeros.
    wire_meta = deferred_map.META.unpack(deferred_map.META.pack(*deferred_map.metadata(model.meta, now)))
    scheduled = context.copy()
    scheduled[offset:offset + 65536] = selected['nav_map'].ravel() if 'nav_map' in selected else 0
    nav_start = sum(SPEC.packed_sizes[:list(SPEC.packed_shapes).index('navigation')])
    if base and frame != 7:
      context[nav_start + 10] = 1
      context[nav_start + 46] = (100. - 15. * frame * .05) / 100.
    scheduled[nav_start:nav_start + 47] = selected.get('navigation', 0)
    assert scheduled.tobytes() == context.tobytes(), frame
    results = []
    for active, (client, _) in enumerate(paths):
      seq = client.infer_begin(image, scheduled if active else context, frame, reset=model.reset,
                               nav_metadata=wire_meta if active else None)
      assert client.flush_map() == 0
      result = client.infer_end(seq)
      assert result.size == (output_projection.COUNT if active else output_projection.FULL_COUNT)
      results.append(parse_outputs(Parser(), SPEC, result, kr_projected=bool(active) and not base))
    for name in candidate.host_inputs:
      assert baseline.host_inputs[name].tobytes() == candidate.host_inputs[name].tobytes(), (frame, name)
    for name in candidate.outputs:
      assert baseline.outputs[name].tobytes() == candidate.outputs[name].tobytes(), (frame, name)
    assert set(results[1]) == set(results[0]) - output_projection.OMITTED
    assert all(results[0][k].tobytes() == v.tobytes() for k, v in results[1].items())
    references += paths[1][0].last_map_used
    now += 50_000_000
  assert references == 5
  print(f'12 matched frames, {references} exact map references, {len(SPEC.state_pairs)} state pairs')


if __name__ == '__main__':
  main()
