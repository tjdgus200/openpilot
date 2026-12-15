"""Offline KR v8 transport microbenchmark with synthetic inputs and no device I/O."""
from __future__ import annotations

import json
import statistics
import time
from pathlib import Path

import numpy as np

from jetlink.spec import ModelSpec
from jetlink import output_projection as projection, packed_codec, deferred_map, pv5_fast
from jetlink.direct_map import DirectMap

ROOT = Path(__file__).resolve().parents[2]
CATALOG = ROOT / 'openpilot/selfdrive/modeld/model_catalog'
ITERATIONS = 250
WARMUP = 25


def stats(samples):
  ordered = sorted(samples)
  return {'mean_us': round(statistics.fmean(samples) / 1000, 2),
          'p99_us': round(ordered[min(len(ordered)-1, int(len(ordered)*.99))] / 1000, 2)}


def timeit(fn):
  for _ in range(WARMUP): fn()
  values = []
  for _ in range(ITERATIONS):
    start = time.perf_counter_ns(); fn(); values.append(time.perf_counter_ns()-start)
  return stats(values)


def main():
  spec = ModelSpec.from_dict(json.loads((CATALOG / 'n16-kr-v8.json').read_text(encoding='utf-8')))
  eligible = getattr(projection, 'kr_eligible', None)
  if eligible is None or not eligible(spec):
    raise SystemExit('KR-specific output_projection.kr_eligible(spec) is unavailable/false')
  assert not projection.eligible(spec), 'KR must not widen the legacy N16 eligibility'

  # Fixed-seed, integer-valued map pixels; representative of renderer-produced
  # byte maps. One route remains stable while the source image/map changes.
  rng = np.random.default_rng(0x4B525638)
  map_a = rng.integers(0, 256, 256*256, dtype=np.uint8).tobytes()
  map_b = rng.integers(0, 256, 256*256, dtype=np.uint8).tobytes()
  maps = [map_a] * 4 + [map_b] * 4
  offset = packed_codec._layout(spec)
  scalar = bytearray(spec.packed_nbytes)
  packed_frames = []
  for i, pixels in enumerate(maps):
    frame = bytearray(scalar)
    frame[offset:offset+len(pixels)*4] = np.frombuffer(pixels, np.uint8).astype('<f4').tobytes()
    # Vary a valid scalar between frames so equality checks cover non-map data.
    frame[:4] = np.asarray([i + .25], dtype='<f4').tobytes()
    packed_frames.append(bytes(frame))

  # Full and compact response serialization are compared from identical outputs.
  full = np.linspace(-1, 1, spec.output_nelem, dtype='<f4')
  driving_count = projection.COUNT
  compact = full[:driving_count].copy()
  assert compact.tobytes() == full[:driving_count].tobytes()
  output = {
    'full_response': timeit(lambda: full.tobytes()),
    'compact_response': timeit(lambda: compact.tobytes()),
    'bytes': {'full_response': full.nbytes, 'compact_response': compact.nbytes},
  }

  # Inline map compression preserves canonical bytes. Deferred map is measured
  # as prepare and receiver expansion with deterministic synthetic clocks.
  def make_dest():
    # Model image is supplied independently; packed queue bindings are the
    # fields affected by these transport paths.
    result = {'new_img': np.zeros(spec.input_shapes['new_img'], np.float16)}
    for name in spec.packed_shapes:
      result[name] = np.zeros(spec.input_shapes[name], np.float32)
    return result

  inline_dest, deferred_dest = make_dest(), make_dest()
  direct = DirectMap(spec, deferred_dest)

  def inline_path(raw):
    wire, encoded = packed_codec.encode(raw, spec)
    compact_bytes = bytes(wire)
    restored = packed_codec.decode(compact_bytes, spec)
    # StatefulQueues.step_into validates the packed scalar context, including
    # all 65,536 floats. DirectMap.fields validates only the non-pixel fields.
    if not pv5_fast.finite(np.frombuffer(restored, np.float32)):
      raise ValueError('non-finite input')
    pos = 0
    for name, count in zip(spec.packed_shapes, spec.packed_sizes, strict=True):
      values = np.frombuffer(restored, dtype='<f4', count=count, offset=pos*4)
      inline_dest[name][...] = values.reshape(inline_dest[name].shape)
      pos += count
    return compact_bytes

  def direct_copy(wire):
    direct.copy(direct.fields(wire, deferred_dest))

  # Deterministic equality checks outside timing for each of the two map images.
  compact_frames = []
  for p in packed_frames:
    compact_wire = inline_path(p)
    compact_frames.append(compact_wire)
    direct_copy(compact_wire)
    for name in spec.packed_shapes:
      assert np.array_equal(inline_dest[name], deferred_dest[name]), name
  assert all(packed_codec.decode(w, spec) == p for p, w in zip(packed_frames, compact_frames))

  class Clock:
    now = 10_000_000_000
    def __call__(self): return self.now

  inline_samples, deferred_samples, deferred_wire_sizes = [], [], []
  def deferred_cycle(check):
    clock = Clock(); clock.now = 10_000_000_000
    sender = deferred_map.Sender(spec, clock=clock)
    receiver = deferred_map.Receiver(clock=clock)
    source_a = clock.now - 20_000_000
    for i, p in enumerate(packed_frames):
      image_index = i // 4
      source_image_ns = source_a + image_index * 200_000_000
      meta = (77, source_image_ns, source_image_ns + 500_000_000)
      inline_wire = inline_path(p)
      packet, _flags = sender.prepare(p, i, False, meta)
      compact_context = receiver.expand(packet, spec)
      direct_copy(compact_context)
      if check:
        assert compact_context == inline_wire, f'compact bytes differ at frame {i}'
        for name in spec.packed_shapes:
          assert np.array_equal(inline_dest[name], deferred_dest[name]), name
      clock.now += 50_000_000

  # Verify a full two-image cycle outside the timed region, then warm both paths.
  deferred_cycle(check=True)
  for _ in range(WARMUP): deferred_cycle(check=False)
  for cycle in range(ITERATIONS):
    clock = Clock(); clock.now = 10_000_000_000
    sender = deferred_map.Sender(spec, clock=clock)
    receiver = deferred_map.Receiver(clock=clock)
    source_a = clock.now - 20_000_000
    for i, p in enumerate(packed_frames):
      image_index = i // 4
      source_image_ns = source_a + image_index * 200_000_000
      meta = (77, source_image_ns, source_image_ns + 500_000_000)
      # Inline A/B: encode + decode + copies into the same model bindings.
      start = time.perf_counter_ns(); inline_wire = inline_path(p)
      inline_samples.append(time.perf_counter_ns() - start)
      # KR A/B: prepare + receiver expansion + direct copies into bindings.
      start = time.perf_counter_ns()
      packet, _flags = sender.prepare(p, i, False, meta)
      compact_context = receiver.expand(packet, spec)
      direct_copy(compact_context)
      deferred_samples.append(time.perf_counter_ns() - start)
      deferred_wire_sizes.append(len(packet))
      clock.now += 50_000_000

  # Report byte counts on the wire and CPU-only timings. Deferred update bytes
  # are amortized over four frames in this representative sequence.
  print(json.dumps({
    'scope': 'host CPU serialization/copy only; synthetic input; no USB/GPU/frame-drop claim',
    'model_sha256': spec.sha256, 'iterations_per_response_case': ITERATIONS,
    'response': output,
    'map': {
      'input_bytes': spec.packed_nbytes,
      'inline_bytes_per_frame': len(compact_frames[0]),
      'deferred_wire_bytes_first_cycle': deferred_wire_sizes[:8],
      'deferred_mean_bytes_per_frame': round(statistics.fmean(deferred_wire_sizes), 1),
      'direct_map_wire_bytes_per_frame': len(compact_frames[0]),
      'inline_encode_decode_copy_mean_p99_us': stats(inline_samples),
      'kr_prepare_expand_direct_copy_mean_p99_us': stats(deferred_samples),
      'parity': 'all 8 frames (4 per image) compact-byte and packed-input tensor equalities asserted',
    },
  }, indent=2))


if __name__ == '__main__': main()
