"""Prepare the selected internal model once at startup. CD210 stays available independently."""
import hashlib
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import traceback

from openpilot.common import big_model_catalog as catalog
from openpilot.selfdrive.modeld import cheddar_runtime as runtime

ROOT = Path(__file__).resolve().parent


class PreparationError(RuntimeError):
  def __init__(self, reason):
    super().__init__(reason)
    self.reason = reason


def artifact_for(key):
  return ROOT / 'models' / f'{key}_tinygrad.pkl'


def prepare():
  key = catalog.internal_id()
  if key not in runtime.MODELS:
    return
  artifact = artifact_for(key)
  from openpilot.selfdrive.modeld.helpers import get_tg_input_devices
  device = get_tg_input_devices('openpilot.selfdrive.modeld.modeld', False)['WARP_DEV']
  if device == 'CPU' and sys.platform != 'darwin':
    device = 'CPU:LLVM'
  identity = hashlib.sha256((device + runtime.MODELS[key][0]).encode())
  for source in (Path(__file__), Path(runtime.__file__), ROOT / 'precompiled_artifact.py',
                 ROOT.parents[1] / 'system/camerad/cameras/nv12_info.py'):
    identity.update(source.read_bytes())
  try:
    runtime.ensure_runtime(artifact.parent / '.cheddar-runtime')
  except Exception as exc:
    raise PreparationError('runtime') from exc
  marker = artifact.with_suffix('.stamp')
  if artifact.is_file() and marker.is_file() and marker.read_text() == identity.hexdigest():
    return
  env = os.environ | {'DEV': device, 'OPENBLAS_NUM_THREADS': '1', 'OMP_NUM_THREADS': '1'}
  if device == 'QCOM':
    env.update(IMAGE='1', FLOAT16='1', NOLOCALS='1', JIT_BATCH_SIZE='0', OPENPILOT_HACKS='1')
  onnx = ROOT / 'models' / f'{key}.onnx'
  if not onnx.is_file():
    raise PreparationError('model_file')
  with tempfile.TemporaryDirectory(dir=artifact.parent, prefix=f'.{key}-') as directory:
    output = Path(directory) / artifact.name
    try:
      subprocess.run([sys.executable, runtime.__file__, '--model', key, '--onnx', str(onnx),
                      '--output', str(output), '--camera-resolutions', '1928x1208', '1344x760'],
                     env=env, check=True, timeout=600)
    except subprocess.TimeoutExpired as exc:
      raise PreparationError('timeout') from exc
    except subprocess.CalledProcessError as exc:
      raise PreparationError('compile') from exc
    if not output.is_file():
      raise PreparationError('artifact')
    output.replace(artifact)
    marker.write_text(identity.hexdigest())


def load(width, height, default, *, enable_shadow):
  key = catalog.internal_id()
  if key in runtime.MODELS:
    artifact = artifact_for(key)
    try:
      from openpilot.selfdrive.modeld.cheddar_model import CheddarModelState
      return CheddarModelState(width, height, artifact, model=key)
    except Exception as exc:
      traceback.print_exc()
      from openpilot.common.file_chunker import get_manifest_path
      reason = 'worker'
      if isinstance(exc, TimeoutError):
        reason = 'timeout'
      elif not artifact.is_file() and not Path(get_manifest_path(artifact)).is_file():
        reason = 'artifact'
      catalog.internal_failed(reason)
      try:
        artifact.with_suffix('.stamp').unlink(missing_ok=True)
      except OSError:
        traceback.print_exc()
  return default(width, height, False, enable_shadow=enable_shadow)


def prepare_for_boot():
  try:
    prepare()
  except Exception as exc:
    traceback.print_exc()
    reason = 'storage' if isinstance(exc, OSError) else 'unknown'
    catalog.internal_failed(exc.reason if isinstance(exc, PreparationError) else reason)


if __name__ == '__main__':
  prepare_for_boot()
