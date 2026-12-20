"""Before activation only: imports, pinned engine load/build and finite inference."""
from pathlib import Path
import sys
import os
import subprocess
import time

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(ROOT / 'third_party/jetlink')]


# Numeric process results let the trusted updater classify a rejected candidate
# without reading arbitrary stderr, a cache file, or any model-supplied string.
STEP = 71


def main():
  global STEP
  from model_pin import read_spec
  optional_deadline = time.monotonic() + 900  # Trusted outer probe timeout is 960s.
  from blink_driver import prepare_optional
  prepare_optional()
  import numpy as np
  # Match the standalone systemd entry point: no inherited checkout path.
  env = dict(os.environ)
  env.pop('PYTHONPATH', None)
  env.pop('PYTHONSAFEPATH', None)
  subprocess.run([sys.executable, str(ROOT / 'tools/jetlink/server.py'), '--check-imports'],
                 cwd='/', env=env, check=True, timeout=30, stdout=subprocess.DEVNULL)
  # Importing hud alone misses the renderer imports inside main(). Exercise
  # the real entry point without opening a panel or waiting for vehicle data.
  STEP = 72
  subprocess.run([sys.executable, str(ROOT / 'tools/jetlink/hud.py'), '--help'],
                 cwd=ROOT, check=True, timeout=30, stdout=subprocess.DEVNULL)
  STEP = 71
  import update_host  # noqa: F401
  from jetlink.server.backends.trt import TrtBackend
  from jetlink.server.cache import EngineCache
  from jetlink.server.session import EngineHost, Request
  STEP = 73
  spec = read_spec(ROOT)
  STEP = 74
  backend = TrtBackend()
  cache = EngineCache(Path(sys.argv[1]), backend)
  pv5_jetson = (Path('/etc/nv_tegra_release').is_file() and
                (ROOT / 'tools/pv5_radar_labels/runtime/notices/provenance.json').is_file())
  if pv5_jetson and (backend.runtime_version != '10.3.0' or not backend.tag().endswith('.pv5r1')):
    raise RuntimeError('Expected a PV5 TensorRT 10.3.0 rebuild on Jetson')
  host = EngineHost(cache)
  try:
    host.request(Request(spec['sha256'], spec['nbytes'], spec['frame_skip']), None)
    deadline = time.monotonic() + 900
    while time.monotonic() < deadline:
      status = host.status(spec['sha256'], spec['frame_skip'])
      if status['state'] == 'ready':
        break
      if status['state'] not in ('building', 'loading'):
        raise RuntimeError(str(status))
      time.sleep(.2)
    else:
      raise TimeoutError('Candidate engine preparation timed out')
    if pv5_jetson:
      meta = cache.entry(spec['sha256']).meta()
      if meta.get('trt_version') != '10.3.0' or meta.get('backend') != 'trt':
        raise ValueError('Unexpected TensorRT engine build metadata')
    STEP = 73
    loaded = host.loaded
    if loaded.spec.to_dict() != spec:
      raise ValueError('Candidate engine contract mismatch')
    STEP = 75
    loaded.queues.reset()
    for _ in range(3):
      STEP = 75
      loaded.queues.step_into(np.zeros(loaded.spec.warped_shape, np.uint8),
                             np.zeros(loaded.spec.packed_nelem, np.float32), loaded.host_inputs)
      values = loaded.engine.run()
      STEP = 76
      if not values or not all(np.isfinite(v).all() for v in values.values()):
        raise ValueError('Candidate inference is not finite')
      loaded.queues.feedback(values)
    print('CANDIDATE_PROBE_OK', spec['sha256'], flush=True)
  finally:
    host.close()
  STEP = 77
  from radar_label_runtime import prepare_optional as prepare_labels
  from pv5_lane_runtime import prepare_optional as prepare_lane
  cache = Path(sys.argv[1])
  prepare_labels(cache, optional_deadline)
  prepare_lane(cache, optional_deadline)


if __name__ == '__main__':
  try:
    main()
  except (TimeoutError, subprocess.TimeoutExpired):
    sys.exit(STEP + 10)
  except Exception:
    sys.exit(STEP)
