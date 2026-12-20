"""ModelState interface for the isolated internal Cheddar execution process."""
import json
import mmap
import os
from pathlib import Path
import selectors
import subprocess
import sys
import tempfile
import time

import numpy as np

from openpilot.selfdrive.modeld.pv5_cheddar_runtime import CHECKPOINT
from openpilot.selfdrive.modeld.pv5_cheddar_worker import STAGES
from openpilot.selfdrive.modeld.helpers import get_tg_input_devices
from openpilot.selfdrive.modeld.output_validation import validate_compiled_output, validate_parsed_outputs
from openpilot.selfdrive.modeld.parse_model_outputs import Parser
from openpilot.system.camerad.cameras.nv12_info import get_nv12_info


def copy_camera_frame(destination, buffer, width, height):
  """Keep the existing PC camera's tightly packed NV12 compatibility."""
  stride, yh, uvh, _ = get_nv12_info(width, height)
  source = np.frombuffer(buffer.data, np.uint8)
  src_stride = getattr(buffer, 'stride', stride)
  src_uv = getattr(buffer, 'uv_offset', stride * yh)
  if src_stride == stride and src_uv == stride * yh and source.size >= destination.size:
    np.copyto(destination, source[:destination.size])
    return
  if src_stride < width or src_uv < src_stride * height or source.size < src_uv + src_stride * (height // 2):
    raise ValueError('incomplete internal camera frame')
  destination[:] = 0
  y = destination[:stride * yh].reshape(yh, stride)
  uv = destination[stride * yh:].reshape(uvh, stride)
  y[:height, :width] = source[:src_stride * height].reshape(height, src_stride)[:, :width]
  uv[:height // 2, :width] = source[src_uv:src_uv + src_stride * (height // 2)].reshape(height // 2, src_stride)[:, :width]


class CheddarModelState:
  vision_input_names = ('img', 'big_img')
  usbgpu = False
  signal_shadow = None  # The optional observer's CD210 feature contract is incompatible.

  def __init__(self, cam_w, cam_h, pkl_path):
    self.camera_size = cam_w, cam_h
    self.process = self.shared = self.file = None
    self.views = {}
    self.output = None
    self.prev_desire = np.zeros(8, np.float32)
    self.daylight_exponents = None
    self.daylight_crops = (False, False)
    self.parser = Parser()
    try:
      self.file = tempfile.NamedTemporaryFile(prefix='carrot-internal-', delete=False)
      self.runtime_dir = tempfile.TemporaryDirectory(prefix='pv5-crumbly-')
      worker = Path(__file__).with_name('pv5_cheddar_worker.py')
      device = get_tg_input_devices('openpilot.selfdrive.modeld.modeld', False)['WARP_DEV']
      # The device file stores the backend name, while Linux compilation uses
      # the LLVM renderer. Preserve that choice for runtime transfer kernels.
      if device == 'CPU' and sys.platform != 'darwin':
        device = 'CPU:LLVM'
      self.inference_timeout = .15 if device.split(':')[0] == 'QCOM' else 10
      env = os.environ | {'DEV': device, 'IMAGE': '1', 'FLOAT16': '1', 'NOLOCALS': '1',
                          'JIT_BATCH_SIZE': '0', 'OPENPILOT_HACKS': '1'}
      self.process = subprocess.Popen([sys.executable, str(worker), str(pkl_path), self.file.name, str(cam_w), str(cam_h),
                                       self.runtime_dir.name],
                                      stdin=subprocess.PIPE, stdout=subprocess.PIPE, bufsize=0, env=env)
      self.worker_info = info = json.loads(self._receive(110))
      if info['checkpoint'] != CHECKPOINT or info['output_count'] != 2580:
        raise ValueError('internal worker model contract mismatch')
      self.shared = mmap.mmap(self.file.fileno(), info['size'])
      self.views = {name: np.ndarray(spec['shape'], np.dtype(spec['dtype']), buffer=self.shared, offset=spec['offset'])
                    for name, spec in info['layout'].items()}
      self.output = np.ndarray((info['output_count'],), np.float32, buffer=self.shared, offset=info['input_bytes'])
      self.progress_offset = info['input_bytes'] + self.output.nbytes
      if info.get('progress_offset') != self.progress_offset or info['size'] != self.progress_offset + 1:
        raise ValueError('invalid internal progress layout')
      self.frame_count = 0
      self.frame_size = info['frame_size']
      self.input_shapes = {name: [self.frame_size] for name in self.vision_input_names}
      self.output_slices = {name: slice(*value) for name, value in info['output_slices'].items()}
    except BaseException:
      self._failed()
      raise

  def _receive(self, timeout):
    deadline = time.monotonic() + timeout
    with selectors.DefaultSelector() as selector:
      selector.register(self.process.stdout, selectors.EVENT_READ)
      response = b''
      while time.monotonic() < deadline:
        if selector.select(max(0, deadline - time.monotonic())):
          # A sleeping reader can be scheduled after its deadline even when
          # the descriptor is ready. Never publish that late result.
          if time.monotonic() >= deadline:
            break
          chunk = os.read(self.process.stdout.fileno(), 16384)
          if time.monotonic() >= deadline:
            break
          if not chunk:
            raise RuntimeError(f'internal model worker exited ({self.process.poll()})')
          response += chunk
          if len(response) > 32768:
            raise ValueError('oversized internal worker response')
          if response.endswith(b'\n'):
            return response
    raise TimeoutError('internal model worker timed out')

  def _failed(self):
    # Do not reuse an unhealthy worker or silently switch models mid-frame.
    # The manager restarts modeld on the bundled model with fresh history.
    from openpilot.selfdrive.modeld.pv5_internal_model import record_loaded
    try:
      record_loaded(False)
    finally:
      self.close()

  def reset(self):
    try:
      self.process.stdin.write(b'z')
      if self._receive(1) != b'Z\n':
        raise RuntimeError('invalid internal reset response')
      self.prev_desire[:] = 0
    except BaseException:
      self._failed()
      raise

  def run(self, bufs, transforms, inputs, prepare_only):
    try:
      for name in self.vision_input_names:
        copy_camera_frame(self.views[name], bufs[name], *self.camera_size)
      desire = np.asarray(inputs['desire_pulse']).copy()
      desire[0] = 0
      self.views['desire'][:] = np.where(desire - self.prev_desire > .99, desire, 0)
      self.prev_desire[:] = desire
      for name in ('traffic_convention', 'action_t'):
        self.views[name][:] = inputs[name]
      self.views['tfm'][:] = transforms['img']
      self.views['big_tfm'][:] = transforms['big_img']
      self.frame_count += 1
      self.shared[self.progress_offset] = STAGES.index('requested')
      self.process.stdin.write(b'r')
      try:
        response = self._receive(self.inference_timeout)
      except TimeoutError as exc:
        index = self.shared[self.progress_offset]
        stage = STAGES[index] if index < len(STAGES) else 'unknown'
        raise TimeoutError(f'internal model worker timed out (frame={self.frame_count}, stage={stage})') from exc
      fields = response.decode().strip().split(',')
      if len(fields) != 3 or fields[0] != '1':
        raise RuntimeError('invalid internal inference response')
      self.daylight_exponents = (None if fields[1:] == ['-', '-']
                                 else (float(fields[1]), float(fields[2])))
      result = self.output.copy()
      validate_compiled_output(result, 2580)
      if not prepare_only:
        raw = result.copy() if os.getenv('SEND_RAW_PRED') else None
        outputs = self.parser.parse_outputs({name: result[np.newaxis, section] for name, section in self.output_slices.items()})
        validate_parsed_outputs(outputs)
    except BaseException:
      self._failed()
      raise
    # Cheddar advances image, desire and feature history in one graph. On the
    # existing camera catch-up path, advance that history without publishing.
    if prepare_only:
      return None
    if raw is not None:
      outputs['raw_pred'] = raw
    if self.daylight_exponents is not None:
      outputs['_daylight75_exponents'] = self.daylight_exponents
    return outputs

  def update_daylight75(self, crops):
    """Update the worker's camera-specific Y75 crop flags between frames."""
    if len(crops) != 2 or any(type(value) is not bool for value in crops):
      raise ValueError('daylight crops must be a pair of booleans')
    crops = tuple(crops)
    if crops == self.daylight_crops:
      return
    try:
      self.process.stdin.write(b'c' + bytes(crops))
      if self._receive(1) != b'C\n':
        raise RuntimeError('invalid internal daylight response')
    except BaseException:
      self._failed()
      raise
    self.daylight_crops = crops

  def close(self):
    process, self.process = self.process, None
    if process is not None:
      if process.poll() is None:
        process.kill()
      try:
        process.wait(timeout=.2)
      except subprocess.TimeoutExpired:
        # No new context is opened in this instance after any failure.
        pass
      process.stdin.close()
      process.stdout.close()
    if getattr(self, 'runtime_dir', None) is not None:
      self.runtime_dir.cleanup()
      self.runtime_dir = None
    self.views.clear()
    self.output = None
    if self.shared is not None:
      self.shared.close()
      self.shared = None
    if self.file is not None:
      self.file.close()
      Path(self.file.name).unlink(missing_ok=True)
      self.file = None

  def __del__(self):
    if getattr(self, 'process', None) is not None:
      self.close()
