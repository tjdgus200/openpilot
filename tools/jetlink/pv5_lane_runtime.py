"""Prepare the optional UNetMultiLane color observer while inference services are stopped."""
import hashlib
from contextlib import ExitStack
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
from pv5_color_source import DESCRIPTOR_BYTES, DESCRIPTOR_SHA, MODEL_BYTES, MODEL_NAME, MODEL_SHA, PROFILE, UPSTREAM_COMMIT

ROOT = Path(__file__).resolve().parents[2]
MODEL_MEMBER = 'tools/jetlink/private_lane_model/' + MODEL_NAME
MODEL = ROOT / MODEL_MEMBER
CATALOG_ROOT = Path('/opt/carrot-jetlink')
CACHE = Path('/opt/carrot-jetlink/cache/pv5-lane-review')
# The paired-package exporter verifies and includes this provenance file.
PV5_PACKAGE = ROOT / 'tools/pv5_radar_labels/runtime/notices/provenance.json'
PLAN = 'unet-multilane-fp32-v1.plan'
INPUT_SHAPE = (1, 3, 480, 640)
SHAPES = {'seg_output': (1, 9, 480, 640), 'cls_output': (1, 8, 11)}


def read_model(path):
  if path.is_symlink() or not path.is_file() or path.stat().st_size != MODEL_BYTES:
    raise ValueError('Unexpected UNetMultiLane file size or type')
  with path.open('rb') as file:
    data = file.read(MODEL_BYTES + 1)
  if len(data) != MODEL_BYTES or hashlib.sha256(data).hexdigest() != MODEL_SHA:
    raise ValueError('Unexpected UNetMultiLane digest')
  return data


def registered_source():
  from local_release import owned, resolve
  selection = {'format': 1, 'delivery': 'local', 'profile': PROFILE,
               'model': {'size': MODEL_BYTES, 'sha256': MODEL_SHA}}
  record = resolve(CATALOG_ROOT, selection)
  if record['source_commit'] != UPSTREAM_COMMIT or record['bundle'] != {'size': DESCRIPTOR_BYTES, 'sha256': DESCRIPTOR_SHA}:
    raise ValueError('Unexpected PV5 observer source registration')
  model = record['directory'] / 'model.onnx'
  owned(model)
  return read_model(model)


def _plan_record(cache, marker_path, release=None):
  try:
    marker = json.loads(marker_path.read_text())
    digest = marker['plan']
    if (marker['format'] == 3 and marker['model'] == MODEL_SHA and re.fullmatch('[a-f0-9]{40}', marker['release'])
        and (release is None or release == marker['release']) and re.fullmatch('[a-f0-9]{64}', digest)
        and type(marker['bytes']) is int and 0 < marker['bytes'] <= 128 << 20):
      plan = cache / (digest + '.plan')
      if plan.stat().st_size == marker['bytes']:
        return plan, digest
  except (OSError, ValueError, KeyError, TypeError):
    pass
  return None


def installed_plan(cache=CACHE):
  try:
    commit = (ROOT / 'SOURCE_COMMIT').read_text().strip()
  except OSError:
    return None
  if not re.fullmatch('[a-f0-9]{40}', commit):
    return None
  return (_plan_record(cache, cache / (commit + '.json'), commit)
          or _plan_record(cache, cache / 'validated.json', commit))


def configure_installed(cache=CACHE):
  # The flag configures the primary TRT stream's priority as well as HELLO.
  # Only a negotiated per-frame request can load or run the optional predictor.
  if 'PV5_LANE_REVIEW' not in os.environ and PV5_PACKAGE.is_file() and installed_plan(cache) is not None:
    os.environ['PV5_LANE_REVIEW'] = '1'


class Predictor:
  def __init__(self, path, digest, device=0):
    import numpy as np
    from jetlink.server.backends.trt.engine import TrtEngine
    from jetlink.server.backends.trt import cudart
    if hashlib.sha256(path.read_bytes()).hexdigest() != digest:
      raise ValueError('Lane plan digest mismatch')
    engine = TrtEngine(str(path), device=device, background=True)
    with ExitStack() as cleanup:
      cleanup.callback(engine.close)
      if (engine.input_shapes != {'data': INPUT_SHAPE} or engine.output_shapes != SHAPES
          or any(b.dtype != np.float32 for b in engine.bindings.values())):
        raise ValueError('Unexpected UNetMultiLane tensor contract')
      self.input = engine.host_input('data')
      self.engine = engine
      self.start = cudart.timing_event_create()
      cleanup.callback(cudart.event_destroy, self.start)
      self.end = cudart.timing_event_create()
      cleanup.callback(cudart.event_destroy, self.end)
      self.gpu_ms = None
      self.cleanup = cleanup.pop_all()

  def __call__(self, blob):
    self.input[:] = blob
    outputs, self.gpu_ms = self.engine.run_timed_observer(self.start, self.end)
    return outputs

  def close(self):
    self.cleanup.close()


def _build(model, path):
  import tensorrt as trt
  logger = trt.Logger(trt.Logger.WARNING)
  builder = trt.Builder(logger)
  net = builder.create_network(0)
  parser = trt.OnnxParser(net, logger)
  if not parser.parse(model):
    raise ValueError('TensorRT could not parse the pinned lane ONNX')
  config = builder.create_builder_config()
  config.clear_flag(trt.BuilderFlag.TF32)
  config.max_aux_streams = 0
  config.set_memory_pool_limit(trt.MemoryPoolType.WORKSPACE, 256 << 20)
  plan = builder.build_serialized_network(net, config)
  data = bytes(plan) if plan is not None else b''
  if not 0 < len(data) <= 128 << 20:
    raise ValueError('Invalid serialized UNetMultiLane engine')
  path.write_bytes(data)


def _smoke(path, digest):
  import numpy as np
  predictor = Predictor(path, digest)
  try:
    result = predictor(np.zeros(INPUT_SHAPE, np.float32))
    if not all(np.isfinite(v).all() for v in result.values()):
      raise ValueError('Nonfinite UNetMultiLane smoke output')
  finally:
    predictor.close()


def prepare(cache=CACHE):
  for unit in ('carrot-jetlink.service', 'carrot-jetlink-hud.service'):
    status = subprocess.run(['systemctl', 'show', unit, '-p', 'LoadState', '-p', 'ActiveState'],
                            check=True, text=True, capture_output=True, timeout=5)
    fields = dict(row.split('=', 1) for row in status.stdout.splitlines() if '=' in row)
    if fields.get('LoadState') != 'loaded' or fields.get('ActiveState') not in ('inactive', 'failed'):
      raise RuntimeError('Lane plan preparation requires stopped inference and HUD services')
  commit = (ROOT / 'SOURCE_COMMIT').read_text().strip()
  if not re.fullmatch('[a-f0-9]{40}', commit):
    raise ValueError('Unrecognized release')
  cache.mkdir(mode=0o700, exist_ok=True, parents=True)
  with tempfile.TemporaryDirectory(dir=cache) as temporary:
    staged = Path(temporary) / PLAN
    # Private bundles can provision the original once, including for a later
    # TensorRT rebuild after a public update on an offline Jetson.
    cached_model = cache / MODEL_NAME
    model = None
    if MODEL.is_file():
      model = read_model(MODEL)
      try:
        read_model(cached_model)
      except (OSError, ValueError):
        source = Path(temporary) / MODEL_NAME
        source.write_bytes(model)
        os.replace(source, cached_model)
    previous = installed_plan(cache) or _plan_record(cache, cache / 'validated.json')
    if previous is not None:
      try:
        _smoke(*previous)
      except (OSError, ValueError, RuntimeError):
        previous = None
    if previous is None:
      if model is None:
        try:
          model = read_model(cached_model)
        except (ValueError, OSError):
          model = registered_source()
      _build(model, staged)
      digest = hashlib.sha256(staged.read_bytes()).hexdigest()
      _smoke(staged, digest)
      os.replace(staged, cache / (digest + '.plan'))
    else:
      _, digest = previous
    size = (cache / (digest + '.plan')).stat().st_size
    marker = json.dumps({'format': 3, 'release': commit, 'model': MODEL_SHA, 'plan': digest, 'bytes': size})
    # Preserve the previous release's validated engine across a rejected update.
    for name in (commit + '.json', 'validated.json'):
      record = Path(temporary) / name
      record.write_text(marker)
      os.replace(record, cache / name)


def prepare_optional(cache, deadline):
  remaining = deadline - time.monotonic()
  lane_cache = cache / CACHE.name
  if remaining < 1 or not PV5_PACKAGE.is_file():
    return False
  if not (MODEL.is_file() or (lane_cache / MODEL_NAME).is_file() or (CATALOG_ROOT / 'local-releases' / PROFILE / 'model.onnx').is_file()
          or _plan_record(lane_cache, lane_cache / 'validated.json')):
    return False
  try:
    # A CUDA/parser crash or timeout in this process must not reject the driving model.
    subprocess.run([sys.executable, __file__, 'prepare', str(lane_cache)],
                   check=True, timeout=min(remaining, 180))
    return True
  except (OSError, subprocess.SubprocessError) as exc:
    print(f'Optional lane review unavailable: {exc}', file=sys.stderr, flush=True)
    return False


if __name__ == '__main__':
  if sys.argv[1:2] != ['prepare'] or len(sys.argv) > 3:
    raise SystemExit('Usage: pv5_lane_runtime.py prepare [cache-directory]')
  sys.path[:0] = [str(ROOT), str(ROOT / 'third_party/jetlink')]
  prepare(Path(sys.argv[2]) if len(sys.argv) == 3 else CACHE)
