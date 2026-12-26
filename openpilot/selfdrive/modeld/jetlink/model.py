"""Native camera warp and a guarded switch between local and Jetlink inference."""
from concurrent.futures import ThreadPoolExecutor
import io
import json
import os
from pathlib import Path
import time

import numpy as np

from openpilot.selfdrive.modeld.jetlink.link import ClientConnection, SPEC, FAULT, state
from jetlink import parallax_wire as px
from openpilot.selfdrive.modeld.jetlink.prepare import WarpPreparation
from openpilot.selfdrive.modeld.jetlink.contracts import model_name, parse_outputs
from openpilot.selfdrive.modeld.jetlink.inputs import fill_inputs
from jetlink import pv5_fast
from openpilot.selfdrive.modeld.model_join import may_join
from openpilot.selfdrive.modeld.parallax import PARALLAX_SHA

try:
  from openpilot.selfdrive.modeld.daylight_luma import apply_daylight75_with_exponents
except ImportError:
  apply_daylight75_with_exponents = None

MODEL_STATUS = Path('/dev/shm/carrot-jetlink-model.json')


def make_warp_inputs():
  from tinygrad import Tensor
  transforms = {k: np.eye(3, dtype=np.float32) for k in ('tfm', 'big_tfm')}
  return transforms, {k: Tensor(v, device='NPY').realize() for k, v in transforms.items()}


def warm_parent_qcom(width, height, inputs):
  # An isolated policy initializes QCOM only in its child. Prime modeld's own
  # device, camera cache-flush helper and JIT dispatch before publishing frames.
  # Use the existing local camera graph, without running a policy or touching
  # live camera buffers. Jetlink still prepares and verifies its own warp later.
  from tinygrad import Device, Tensor
  from tinygrad.runtime.ops_qcom import dcache_flush
  from openpilot.common.file_chunker import open_file_chunked
  from openpilot.selfdrive.modeld.helpers import load_oob, modeld_pkl_path
  from openpilot.system.camerad.cameras.nv12_info import get_nv12_info

  if Device['QCOM'].device != 'QCOM':
    raise RuntimeError('Jetlink camera adapter requires the native QCOM device')
  dcache_flush()
  with open_file_chunked(modeld_pkl_path(False)) as stream:
    warp = load_oob(stream)[width, height]
  size = get_nv12_info(width, height)[3]
  frames = {name: Tensor(np.zeros(size, np.uint8), device='QCOM').realize() for name in ('frame', 'big_frame')}
  warp(**inputs, **frames).numpy()
  return frames


class WarpDispatch:
  """Reuse the static TinyJit input binding, never a frame or a transform value."""
  def __init__(self, jit):
    from tinygrad.helpers import JIT
    self.jit = jit
    self.bindings = {}
    self.capture = getattr(jit, 'captured', None) if JIT else None
    if self.capture is not None and (self.capture.expected_names != ['big_frame', 'big_tfm', 'frame', 'tfm']
                                     or any(variables for _, variables, _, _ in self.capture.expected_input_info)):
      self.capture = None

  def __call__(self, inputs, frames):
    from tinygrad.helpers import JIT
    jit = self.jit
    if (self.capture is None or jit.captured is not self.capture or not JIT or jit.cnt < 2
        or len(inputs) != 2 or len(frames) != 2):
      return jit(**inputs, **frames)
    # The camera ring and the two NPY matrix tensors have stable identities.
    # Let TinyJit check names, views, types, devices and aliases on each miss.
    key = (frames['big_frame'].uop, inputs['big_tfm'].uop, frames['frame'].uop, inputs['tfm'].uop)
    binding = self.bindings.get(key)
    if binding is not None and all(u.realized is not None for u in binding):
      result = self.capture(binding, {})
      jit.cnt += 1
      return result
    result = jit(**inputs, **frames)
    bases = [u.base for u in key]
    if len(set(bases)) == 4 and all(u.realized is not None for u in bases):
      if len(self.bindings) >= 64:
        self.bindings.clear()
      self.bindings[key] = bases
    return result


def _cache_warp_output(jit):
  """Replace only the dedicated, fully overwritten result before the first dispatch."""
  from tinygrad import Device
  from tinygrad.device import BufferSpec
  from tinygrad.runtime.ops_qcom import kgsl, flag
  capture = jit.captured
  ret = capture.ret
  uop = ret.uop.base
  buf = uop.buffer
  if (buf.device != 'QCOM' or buf._base is not None or buf.allocated_views or buf.options is not None or
      buf.nbytes != 393216 or tuple(ret.shape) != (2, 6, 128, 256) or uop not in capture._written_uops):
    return None
  dev = Device['QCOM']
  try:
    obj = dev._gpu_alloc(buf.nbytes, flags=flag('KGSL_CACHEMODE', kgsl.KGSL_CACHEMODE_WRITEBACK))
  except OSError:
    return None
  alloc = obj.meta[0]
  try:
    if alloc.flags & kgsl.KGSL_CACHEMODE_MASK != flag('KGSL_CACHEMODE', kgsl.KGSL_CACHEMODE_WRITEBACK):
      raise ValueError('QCOM output cache mode unavailable')
    kgsl.IOCTL_KGSL_GPUMEM_SYNC_CACHE(dev.fd, id=alloc.id, op=kgsl.KGSL_GPUMEM_CACHE_FLUSH)
  except Exception:
    dev._gpu_free(obj)
    return None
  if buf.is_initialized():
    buf.deallocate()
  buf.options = BufferSpec(nolru=True)
  buf.allocate(opaque=obj)
  return buf


def _invalidate_output(result, binding):
  from tinygrad.runtime.ops_qcom import kgsl
  from tinygrad.engine.realize import capturing
  buf, uop = binding
  dev = buf.allocator.dev
  # The GPU always writes this entire dedicated result. The CPU only reads it.
  # Invalidate after completion on *each* frame, including fallback copies.
  dev.synchronize()
  if capturing or result.uop is not uop or uop.base.buffer is not buf:
    raise ValueError('Jetlink output allocation changed')
  kgsl.IOCTL_KGSL_GPUMEM_SYNC_CACHE(dev.fd, id=buf._buf.meta[0].id, op=kgsl.KGSL_GPUMEM_CACHE_INV)
  return buf


class Warp:
  dispatch = None
  cached_output = None

  def __init__(self, width, height, prepared=None, input_buffers=None):
    started, cpu_started = time.monotonic(), time.thread_time()
    from tinygrad import Device
    from openpilot.system.camerad.cameras.nv12_info import get_nv12_info
    # The local model already uses QCOM explicitly. DEFAULT can still be unset
    # and probe every earlier backend, blocking live inference for hundreds of ms.
    if Device['QCOM'].device != 'QCOM':
      raise RuntimeError('Jetlink camera adapter requires the native QCOM device')
    self.size = get_nv12_info(width, height)[3]
    self.transforms, self.inputs = input_buffers if input_buffers is not None else make_warp_inputs()
    self.blobs = {}
    self.timings = (0., 0., 0.)
    self.coherent_output = False
    if prepared is not None:
      inputs_ready = time.monotonic()
      from openpilot.selfdrive.modeld.helpers import load_oob
      value = load_oob(io.BytesIO(prepared))
      if value['identity'] != (width, height, self.size, SPEC.sha256):
        raise ValueError('prepared Jetlink warp contract mismatch')
      self.run_warp = value['warp']
      from openpilot.selfdrive.modeld.jetlink import coherent
      if value.get('coherent_output') is True and coherent.enabled():
        try:
          coherent.install(self.run_warp, SPEC.warped_shape)
          self.coherent_output = True
        except Exception:
          from openpilot.common.swaglog import cloudlog
          cloudlog.exception('Jetlink coherent restore unavailable; retaining original allocation')
          # A failed install may already have retired its candidate allocation.
          # Reload an untouched unlinked capture, never reuse a partial install.
          self.run_warp = load_oob(io.BytesIO(prepared))['warp']
      if input_buffers is not None and px.V8:
        self.dispatch = WarpDispatch(self.run_warp)
      self.init_timings = (inputs_ready - started, time.monotonic() - inputs_ready, time.thread_time() - cpu_started)
      return
    from tinygrad import Tensor, TinyJit
    from openpilot.selfdrive.modeld.compile_modeld import NV12Frame, make_warp
    self.run_warp = TinyJit(make_warp(NV12Frame(width, height, *get_nv12_info(width, height)), 512, 256, SPEC.frame_skip))
    dummy = {k: Tensor(np.zeros(self.size, np.uint8), device='QCOM').realize() for k in ('frame', 'big_frame')}
    for _ in range(3):
      result = self.run_warp(**self.inputs, **dummy).numpy()
      if result.shape != SPEC.warped_shape or result.dtype != np.uint8:
        raise ValueError('unexpected camera warp contract')
    from openpilot.system.hardware import HARDWARE
    from openpilot.selfdrive.modeld.jetlink.warp import validated_warp
    self.run_warp = validated_warp(self.run_warp, NV12Frame(width, height, *get_nv12_info(width, height)),
                                   self.transforms, self.inputs, SPEC.frame_skip, HARDWARE.get_device_type())
    from openpilot.selfdrive.modeld.jetlink.coherent import candidate
    self.run_warp, self.coherent_output = candidate(self.run_warp, NV12Frame(width, height, *get_nv12_info(width, height)),
                                                  self.transforms, self.inputs)

  def prime(self, frames):
    # A different process validated the pixels. Exercise this restored JIT's
    # first dispatch and its completion fence on private QCOM allocations.
    started = time.monotonic()
    buf = _cache_warp_output(self.run_warp) if not self.coherent_output and self.dispatch is not None and self.dispatch.capture is not None else None
    result = self.run_warp(**self.inputs, **frames)
    submitted = time.monotonic()
    if buf is not None:
      if result._buffer() is not buf:
        raise ValueError('Jetlink warp output binding mismatch')
      self.cached_output = buf, result.uop
    self._read_output(result, np.empty(SPEC.warped_shape, np.uint8))
    return (submitted - started) * 1000, (time.monotonic() - submitted) * 1000

  def save_prepared(self, path, width, height):
    from tinygrad import Tensor
    from openpilot.selfdrive.modeld.helpers import dump_oob
    with path.open('wb') as output:
      dump_oob({'identity': (width, height, self.size, SPEC.sha256), 'warp': self.run_warp,
                'coherent_output': self.coherent_output}, output)
    # Verify serialization before handing the executable to modeld. The existing
    # 27-probe exact GPU validation has already selected the implementation.
    restored = Warp(width, height, path.read_bytes())
    rng = np.random.default_rng(7527)
    frames = {k: Tensor(rng.integers(0, 256, self.size, dtype=np.uint8), device='QCOM').realize() for k in ('frame', 'big_frame')}
    expected = self.run_warp(**self.inputs, **frames).numpy()
    for _ in range(3):
      actual = restored.run_warp(**restored.inputs, **frames).numpy()
      if actual.shape != expected.shape or actual.dtype != expected.dtype or not np.array_equal(actual, expected):
        raise ValueError('prepared Jetlink warp serialization changed pixels')

  @staticmethod
  def read_result(result, output_buffer=None):
    if output_buffer is None:
      return result.numpy()
    if (output_buffer.dtype != np.uint8 or output_buffer.shape != tuple(result.shape)
        or not output_buffer.flags.c_contiguous or not output_buffer.flags.writeable):
      # The GPU submission already exists. Preserve its completion fence even
      # when a bad destination prevents copying into the connection-owned slot.
      result.numpy()
      raise ValueError('invalid warp destination')
    # _buffer preserves tinygrad realization/JIT guards; copyout retains the
    # QCOM completion fence. The only removed step is the subsequent IPC copy.
    result._buffer().copyout(memoryview(output_buffer).cast('B'))
    return output_buffer

  def _read_output(self, result, output_buffer):
    if self.cached_output is not None:
      buf = _invalidate_output(result, self.cached_output)
      if (output_buffer is not None and output_buffer.dtype == np.uint8 and output_buffer.shape == tuple(result.shape)
          and output_buffer.flags.c_contiguous and output_buffer.flags.writeable):
        buf.copyout(memoryview(output_buffer).cast('B'))
        return output_buffer
    return self.read_result(result, output_buffer)

  def __call__(self, bufs, transforms, *, prepare=None, output_buffer=None):
    from tinygrad import Tensor
    started = time.monotonic()
    frames = {}
    for key, arg in (('img', 'frame'), ('big_img', 'big_frame')):
      source = np.frombuffer(bufs[key].data, np.uint8)
      if source.size != self.size:
        raise ValueError('camera layout changed')
      cache_key = (key, source.ctypes.data)
      if cache_key not in self.blobs:
        if len(self.blobs) >= 64:
          self.blobs.clear()
          if self.dispatch is not None:
            self.dispatch.bindings.clear()
        self.blobs[cache_key] = Tensor.from_blob(source.ctypes.data, (self.size,), dtype='uint8', device='QCOM')
      frames[arg] = self.blobs[cache_key]
    self.transforms['tfm'][:] = transforms['img']
    self.transforms['big_tfm'][:] = transforms['big_img']
    prepared = time.monotonic()
    result = self.dispatch(self.inputs, frames) if self.dispatch is not None else self.run_warp(**self.inputs, **frames)
    submitted = time.monotonic()
    if prepare is None:
      self.stage_timings = {}
      output = self._read_output(result, output_buffer)
      self.timings = (prepared - started, submitted - prepared, time.monotonic() - submitted)
      return output
    # QCOM submission is asynchronous. Only independent CPU context preparation
    # may overlap it: no second camera frame, GPU call or buffer replacement.
    # Even if preparation fails, drain this submission before local fallback
    # touches the shared QCOM device. Never suppress the preparation exception.
    try:
      if prepare is not None:
        prepare()
    finally:
      inputs_ready = time.monotonic()
      output = self._read_output(result, output_buffer)
      finished = time.monotonic()
      self.timings = (prepared - started, submitted - prepared, finished - submitted)
      self.stage_timings = {'warp_prepare_ms': (prepared - started) * 1000,
                            'warp_submit_ms': (submitted - prepared) * 1000,
                            'input_prepare_ms': (inputs_ready - submitted) * 1000,
                            'warp_read_ms': (finished - inputs_ready) * 1000}
    return output


def _prime_worker_init():
  if hasattr(os, 'sched_setscheduler'):
    os.sched_setscheduler(0, os.SCHED_OTHER, os.sched_param(0))
    os.sched_setaffinity(0, {0, 1, 2})


def _warm_sensors():
  # Exercise the native strip reader and first FFT on private arrays only.
  # No real camera, microphone, alert or inference history is consumed.
  from openpilot.selfdrive.modeld.parallax.vision.side import SideStrips
  side = SideStrips(np.array([[56., 0., 96.], [0., 56., 64.], [0., 0., 1.]]))
  side.calibrate(np.zeros(3))
  strips = side.extract(np.zeros((128, 192), np.uint8))
  features = None
  if os.getenv('CARROT_PARALLAX_AUDIO', '1') == '1':
    from openpilot.selfdrive.modeld.parallax.audio import AudioBuffer, NEED
    scratch = AudioBuffer()
    for stamp, samples in enumerate((800, 800, NEED - 1600)):
      scratch.add_audio(stamp, bytes(samples * 2))
      features = scratch.features(stamp)
  px.add_sensors(np.zeros(px.MOTION, np.float32), strips, features)


def prime_restored_warp(size, prepared, inputs, frames):
  """Only Scarab has a separate GPU process. The adapter stays private until completion."""
  warp = Warp(*size, prepared=prepared, input_buffers=inputs)
  timings = warp.prime(frames)
  navigation = None
  if px.V8:
    from openpilot.selfdrive.modeld.jetlink.noo_v8 import Navigation
    navigation = Navigation()
    try:
      _warm_sensors()
    except Exception:
      # Optional input failures must retain their existing live fallback.
      import logging
      logging.getLogger(__name__).exception('Parallax sensor warmup unavailable')
  return warp, navigation, timings


class JoiningModel:
  warp_cache_enabled = False
  refresh_warp_cache = False
  prewarm_allowed = False
  prewarming = False
  prewarm_attempted = False
  pv5_warp_cache_enabled = False
  daylight75 = (False, False)
  wide_yolo_enabled = True
  wide_yolo_preview = False
  lane_review_request = None

  priming = None
  primed_noo = None
  camera_frame = None
  live_handoff = None
  model_switch_internal_at = None

  def __init__(self, small, width, height):
    from openpilot.selfdrive.modeld.parse_model_outputs import Parser
    from openpilot.system.hardware import HARDWARE
    self.warp_cache_enabled = HARDWARE.get_device_type() == 'mici' and os.getenv('JETLINK_WARP_CACHE', '1') == '1'
    self.phase_enabled = HARDWARE.get_device_type() == 'mici'
    self.source_sof = 0
    self.small = small
    self.warp = None
    self.warp_size = (width, height)
    # Keep small NPY-only inputs ready, independent of the local model's buffers.
    self.warp_inputs = make_warp_inputs()
    if self.phase_enabled and getattr(small, 'isolated_runtime', False):
      # Reuse the dummy buffers and create the thread before the first live
      # frame. No dummy allocation or thread migration on the handoff path.
      self.prime_frames = warm_parent_qcom(width, height, self.warp_inputs[1])
      self.prime_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix='jetlink-prime')
      self.prime_pool.submit(_prime_worker_init).result()
    self.preparation = None
    self.parser = Parser()
    self.client = None
    self.connection = None
    self.active = False
    self.usbgpu = False
    self.vision_input_names = ['img', 'big_img']
    self.parallax_input = None
    self.noo_motion = None
    self.packed = np.zeros(SPEC.packed_nelem, np.float32)
    self.spec = SPEC
    self.views = {name: a.reshape(shape) for (name, shape), a in zip(
      SPEC.packed_shapes.items(), np.split(self.packed, np.cumsum(SPEC.packed_sizes[:-1])), strict=True)}
    self.prev_desire = np.zeros(8, np.float32)
    self.frame = 0
    self.radar_label_marker = None
    self.join_allowed = False
    self.next_join = 0.
    self.next_status = 0.
    self.ready = False
    self.reset = True
    self.error = ''
    self.small_runs = 0
    self.last_slow_log = 0.
    from openpilot.common.jetlink_maintenance import Owner
    self.maintenance = Owner()

  def update(self, sm, metadata):
    self.camera_frame = getattr(metadata, 'frame_id', None)
    self.source_sof = metadata.timestamp_sof if self.phase_enabled else 0
    now = time.monotonic()
    if self.live_handoff is not None:
      self.live_handoff.update(metadata, now)
    self.join_allowed = may_join(now, {k: sm[k] for k in ('carState', 'selfdriveState', 'carControl')},
                                {k: sm.valid[k] and sm.alive[k] for k in ('carState', 'selfdriveState', 'carControl')}, sm.recv_time)
    cs, cc, sd = sm['carState'], sm['carControl'], sm['selfdriveState']
    self.prewarm_allowed = (self.warp_cache_enabled and self.join_allowed and
                            str(getattr(cs, 'gearShifter', '')) == 'park' and cs.standstill and abs(cs.vEgo) < .01 and
                            not (cc.enabled or cc.latActive or cc.longActive or sd.enabled or sd.active))
    if now >= self.next_status:
      self.ready = state().get('state') == 'ready'
      record = {'active': self.active, 'ready': self.ready, 'model': model_name(self.spec, cache_catalog=self.live_handoff is not None), 'sha256': self.spec.sha256,
                'nav_model': 'nav_map' in self.spec.input_shapes or (px.V8 and self.spec.sha256 == PARALLAX_SHA),
                'rust': pv5_fast.activity(),
                'error': self.error, 'updated': now, 'warp_preparing': self.preparation is not None or self.priming is not None,
                'execution': {'cpu_overlap': os.getenv('JETLINK_CPU_OVERLAP', '1') != '0',
                              'coherent_warp': bool(getattr(self.warp, 'coherent_output', False)),
                              'shared_input': getattr(self.client, 'shared', None) is not None,
                              'daylight75_available': apply_daylight75_with_exponents is not None,
                              'daylight75_requested_crops': self.daylight75,
                              'compact_reply': self.spec.sha256 == PARALLAX_SHA or bool(getattr(self.client, 'project_output', False))}}
      if self.live_model_id is not None:
        record['live_model'] = self.live_model_id
      # A fast Jetson return may occur between UI polls. Keep the original
      # event time so the UI can expire/deduplicate it even after that return.
      if self.model_switch_internal_at is not None and 0 <= now - self.model_switch_internal_at < 5.:
        record['model_switch_internal_at'] = self.model_switch_internal_at
      if self.live_handoff is not None and not self.active:
        # The external spec stays selected even while the internal model runs.
        record['internal_model'] = getattr(self.small, 'pv5_internal_id', None)
      tmp = MODEL_STATUS.with_suffix('.tmp')
      tmp.write_text(json.dumps(record))
      os.replace(tmp, MODEL_STATUS)
      self.next_status = now + 1

  def update_daylight75(self, crops):
    if crops != self.daylight75 and any(crops) and apply_daylight75_with_exponents is None:
      from openpilot.common.swaglog import cloudlog
      cloudlog.warning('Jetlink daylight Y75 unavailable: native module missing')
    self.daylight75 = crops

  @property
  def live_model_id(self):
    return getattr(self.client, 'pv5_live_model', None)

  def set_nav_metadata(self, value):
    self.nav_metadata = value

  def _reset_small(self):
    if hasattr(self.small, 'reset'):
      self.small.reset()
      return
    # Captured JITs keep buffer identities: clear in place, never replace queues.
    self.small.prev_desire[:] = 0
    for array in self.small.npy.values():
      array[:] = 0
    for name, tensor in self.small.input_queues.items():
      if name.endswith('_q'):
        tensor._buffer().copyin(memoryview(bytearray(tensor.numel() * tensor.dtype.itemsize)))

  def reset_parked_history(self):
    self._reset_small()
    self.reset = True
    self.packed.fill(0)
    self.prev_desire.fill(0)

  def live_output_admissible(self, valid):
    handoff = self.live_handoff
    if handoff.publication is None:
      return True
    request, backend = handoff.publication
    if backend == 'internal' and not self.active:
      return True  # Renewal of native ownership, not a backend change.
    stages = ('requested',) if backend == 'internal' else ('ready', 'active')
    if valid and handoff.after_inference(request, stages):
      return True
    handoff.publication = None
    if backend == 'external':
      self.client.close()
      self.client = None
      self.next_status = 0.
    return False

  def live_output_published(self, valid):
    handoff = self.live_handoff
    if handoff is None:
      return
    publication, handoff.publication = handoff.publication, None
    if not valid:
      return
    if publication is None:
      if self.active and handoff.active_ack is not None:
        handoff.ack(handoff.active_ack, 'active')
      return
    request, backend = publication
    if backend == 'internal':
      if self.active:
        self.client.close()
        self.client = None
        self.active = False
        self.model_switch_internal_at = time.monotonic()
        self.next_join = self.next_status = 0.
        self.small_runs += 1
      if handoff.after_inference(request, ('requested', 'loading')):
        handoff.ack(request, 'internal')
      elif (handoff.request is not None and handoff.request['token'] == request['token']
            and handoff.request['state'] in ('requested', 'loading')):
        handoff.ack(request, 'waiting_control')
    else:
      self.active = True
      self.error = ''
      self.next_status = 0.
      handoff.ack(request, 'active')

  def _try_live_internal(self, handoff, request, bufs, transforms, inputs):
    from openpilot.selfdrive.modeld.output_validation import validate_parsed_outputs
    from openpilot.common.swaglog import cloudlog

    try:
      self._reset_small()
      result = self.small.run(bufs, transforms, inputs, False)
      if result is None or 'plan' not in result:
        raise ValueError('missing internal driving output')
      validate_parsed_outputs({name: value for name, value in result.items() if not name.startswith('_')})
    except Exception:
      cloudlog.exception('Jetlink live switch could not prove the internal model')
      handoff.ack(request, 'failed')
      return None
    if handoff.after_inference(request, ('requested',)):
      handoff.publication = (request, 'internal')
      return result
    return None

  def run(self, bufs, transforms, inputs, prepare_only):
    from openpilot.common.swaglog import cloudlog
    maintenance = getattr(self, 'maintenance', None)
    held = maintenance is not None and maintenance.held(external=self.client is not None or self.active)
    handoff = self.live_handoff
    request = handoff.request if handoff is not None else None
    live_candidate = False
    join_ready, join_allowed = self.ready, self.join_allowed
    if request is not None:
      from openpilot.common import pv5_live_switch as live
      from openpilot.selfdrive.modeld.jetlink.live_handoff import ready_for

      stage, token = request['state'], request['token']
      changing = token != handoff.failed and stage != 'failed'
      if not self.active:
        # A request owns join admission even across restart and failure.
        join_ready = changing and stage in ('ready', 'active') and ready_for(state(), request, request['sha256'])
        join_allowed = (join_ready and not prepare_only and (stage != 'active' or self.join_allowed)
                        and handoff.can_switch(require_legacy=stage == 'active'))
        live_candidate = join_allowed and not held
        if self.client is not None and (not join_allowed or not live.matches(request, self.client.spec)):
          self.client.close()
          self.client = None
      elif changing and stage == 'requested' and not held and not prepare_only:
        if handoff.can_switch() and ready_for(state(), request, self.spec.sha256):
          result = self._try_live_internal(handoff, request, bufs, transforms, inputs)
          if result is not None:
            return result
        else:
          handoff.ack(request, 'waiting_control')
    if held:
      if self.connection is not None:
        self.connection.close()
        self.connection = None
      if self.preparation is not None:
        self.preparation.close()
        self.preparation = None
    # The low-priority isolated worker needs the camera dimensions, not a USB
    # session. Never install its result or create a client before normal admission.
    if (self.warp is None and self.priming is None and self.preparation is None and not self.ready and self.prewarm_allowed
        and not self.prewarm_attempted and self.small_runs >= 3 and time.monotonic() >= self.next_join
        and os.getenv('JETLINK_WARP_EARLY', '1') == '1'):
      self.prewarm_attempted = True
      try:
        self.preparation = WarpPreparation(*self.warp_size, use_cache=True, refresh_cache=False)
        self.prewarming = True
        cloudlog.warning('Jetlink warp prewarm starting after %d internal outputs', self.small_runs)
      except Exception:
        cloudlog.exception('Jetlink prewarm skipped; keeping local model')
    if self.prewarming and self.preparation is not None and self.preparation.future.done():
      if self.preparation.future.cancelled() or self.preparation.future.exception() is not None:
        self.preparation.close()
        self.preparation = None
        self.prewarming = False
    if self.ready:
      self.prewarming = False
    if self.preparation is not None and not self.ready and not self.prewarming:
      self.preparation.close()
      self.preparation = None
    if self.priming is not None and self.priming.done():
      try:
        self.warp, self.primed_noo, timings = self.priming.result()
        self.prime_pool.shutdown(wait=False)
        self.prime_frames = self.prime_pool = None
        cloudlog.warning('Jetlink modeld warp primed camera=%s submit/read ms %.2f/%.2f', self.camera_frame, *timings)
      except Exception as exc:
        self.refresh_warp_cache = True
        self.error = str(exc)
        self.next_join = time.monotonic() + 30
        cloudlog.exception('Jetlink warp prime failed; retaining internal model')
      self.priming = None
    if (not held and self.warp is None and self.priming is None and self.small_runs >= 3 and join_ready and
        join_allowed and time.monotonic() >= self.next_join):
      try:
        if self.preparation is None:
          cloudlog.warning('Jetlink warp preparation starting after %d internal outputs', self.small_runs)
          self.preparation = WarpPreparation(*self.warp_size, use_cache=self.warp_cache_enabled or self.pv5_warp_cache_enabled,
                                            refresh_cache=self.refresh_warp_cache)
        if self.preparation.future.done():
          prepared, seconds = self.preparation.future.result()
          if getattr(self.small, 'isolated_runtime', False) and self.phase_enabled:
            # No camera borrow and no worker wakeup on the warmup thread.
            # Continue normal local inference and recheck admission every frame.
            self.priming = self.prime_pool.submit(prime_restored_warp, self.warp_size, prepared, self.warp_inputs,
                                                    self.prime_frames)
            cloudlog.warning('Jetlink warp prime started camera=%s', self.camera_frame)
          else:
            self.warp = Warp(*self.warp_size, prepared=prepared, input_buffers=self.warp_inputs)
            cloudlog.warning('Jetlink warp install input/restore/cpu seconds: %s', getattr(self.warp, 'init_timings', ()))
          cache_status = self.preparation.cache_status
          self.preparation = None
          self.refresh_warp_cache = False
          cloudlog.warning('Jetlink warp prepared in %.3fs; cache=%s', seconds, cache_status)
      except Exception as exc:
        cloudlog.exception('Jetlink warp preparation failed; retaining internal model')
        if self.preparation is not None:
          if self.preparation.cache_status == 'hit':
            self.refresh_warp_cache = True
          self.preparation.close()
          self.preparation = None
        self.error = str(exc)
        self.next_join = time.monotonic() + 30
    if self.connection is not None and not (join_ready and join_allowed):
      self.connection.close()
      self.connection = None
    defer_candidate = False
    if (not held and self.warp is not None and self.client is None and self.small_runs >= 3 and
        join_ready and join_allowed and time.monotonic() >= self.next_join):
      try:
        if self.connection is None:
          self.connection = ClientConnection()
        if self.connection.future.done():
          self.client = self.connection.future.result()
          self.connection = None
          if getattr(self.client, 'pv5_live_only', False) and not live_candidate:
            raise ValueError('PV5 USB profile requires a live handoff')
          if request is not None and not live.matches(request, self.client.spec):
            raise ValueError('Jetlink live switch received an unexpected model spec')
          self.spec = self.client.spec
          self.packed = np.zeros(self.spec.wire_packed_nelem, np.float32)
          fields = np.split(self.packed[:self.spec.packed_nelem], np.cumsum(self.spec.packed_sizes[:-1]))
          self.views = {name: a.reshape(shape) for (name, shape), a in zip(self.spec.packed_shapes.items(), fields, strict=True)}
          if px.V8 and self.spec.sha256 == PARALLAX_SHA:
            from openpilot.selfdrive.modeld.jetlink.noo_v8 import Navigation
            self.noo, self.primed_noo = self.primed_noo or Navigation(), None
            self.views.update(self.noo.views)
          self.prev_desire[:] = 0
          self.reset = True
          # Refresh navigation/parallax inputs from the installed contract before
          # issuing the first candidate inference.
          defer_candidate = live_candidate
          if request is not None:
            self.client.pv5_live_model = request['target']
            self.next_status = 0.
      except Exception as exc:
        transport_failed = self.connection is not None and isinstance(exc, OSError)
        if self.client is not None:
          self.client.close()
          self.client = None
        self.connection = None
        self.error = str(exc)
        self.next_join = time.monotonic() + 5
        # A transient local connection error keeps the verified ready request.
        if live_candidate and stage == 'ready' and not transport_failed:
          handoff.ack(request, 'failed')
    if self.client is not None and not defer_candidate:
      transport_failed = False
      try:
        self.frame = (self.frame + 1) & 0xFFFFFFFF
        started = time.monotonic()
        # Same-frame CPU context only; Warp drains this submission even if
        # preparation fails, before the existing local-model fallback runs.
        def prepare():
          fill_inputs(self.views, inputs, self.prev_desire)
          if self.spec.sha256 == PARALLAX_SHA:
            pending, self.parallax_input = self.parallax_input, None
            sample = pending() if pending is not None else None
            wire = self.packed[self.spec.packed_nelem:]
            wire[:px.MOTION] = 0 if sample is None else sample
            if px.V8:
              self.noo.pack(wire, getattr(self, 'nav_metadata', None), self.noo_motion)

        if os.getenv('JETLINK_CPU_OVERLAP', '1') == '0':
          prepare()
          prepare = None
        images = self.warp(bufs, transforms, prepare=prepare,
                           output_buffer=self.client.image_buffer())
        # Warp has fenced the current pair and copied it into the outbound
        # buffer. Modify these crops before either transport publishes them.
        exponents = None
        if apply_daylight75_with_exponents is not None and any(self.daylight75):
          exponents = apply_daylight75_with_exponents(images, *self.daylight75)
        warped = time.monotonic()
        map_options = {'nav_metadata': getattr(self, 'nav_metadata', None)} if getattr(self.client, 'deferred_nav', False) else {}
        marker = getattr(self, 'radar_label_marker', None)
        yolo_available = self.wide_yolo_enabled and getattr(self.client, 'wide_labels_available', False)
        label_frame = yolo_available and marker is not None and marker.geometry is not None
        preview_frame = (yolo_available and self.wide_yolo_preview
                         and getattr(self.client, 'wide_yolo_preview_available', False))
        if label_frame or preview_frame:
          map_options['wide_labels'] = True
        if preview_frame:
          map_options['wide_yolo_preview'] = True
        lane_request = self.lane_review_request
        if lane_request and (getattr(self.client, 'lane_color_available', False)
                             or (lane_request[0] in (1, 2) and getattr(self.client, 'lane_review_available', False))):
          map_options['lane_review'] = lane_request
        try:
          result = self.client.infer(images, self.packed, self.frame, self.reset, source_sof=self.source_sof, **map_options)
        except OSError:
          transport_failed = True
          raise
        replied = time.monotonic()
        if label_frame:
          marker.identify(self.frame, images)
        self.reset = False
        if 'prev_feat' in self.views:
          self.views['prev_feat'][:] = result[self.spec.output_slices['hidden_state']]
        if not self.active and not live_candidate:
          timings = getattr(self.warp, 'timings', (0., 0., 0.))
          cloudlog.warning('Jetlink active: %s %s camera=%s prepare/submit/read/roundtrip ms %.2f/%.2f/%.2f/%.2f',
                           model_name(self.spec, cache_catalog=self.live_handoff is not None), self.spec.sha256, self.camera_frame, *(v*1000 for v in timings), (replied-warped)*1000)
          self.active = True
          self.error = ''
          self.next_status = 0
        # As in the generic eGPU runtime, run the full recurrent graph for each
        # received pair. Camera gaps still propagate unchanged into pose validity.
        correction = None
        if px.V8 and self.spec.sha256 == PARALLAX_SHA:
          correction = self.noo.predict(result)
        if getattr(self.client, 'project_output', False):
          parsed = parse_outputs(self.parser, self.spec, result, kr_projected=True)
        else:
          parsed = parse_outputs(self.parser, self.spec, result)
        if lane_request and getattr(self.client, 'last_lane_review', None) is not None:
          parsed['_pv5_lane_review'] = self.client.last_lane_review
        if lane_request and getattr(self.client, 'last_color_review', None) is not None:
          parsed['_pv5_color_review'] = self.client.last_color_review
        if exponents is not None:
          parsed['_daylight75_exponents'] = exponents
        if correction is not None:
          parsed['_noo'] = correction
        if os.getenv('SEND_RAW_PRED'):
          parsed['raw_pred'] = result.copy()
        finished = time.monotonic()
        if finished - started > .05 and finished - self.last_slow_log >= 1:
          self.last_slow_log = finished
          cloudlog.warning('Jetlink slow frame %d: warp %.2f (prepare/submit/read %.2f/%.2f/%.2f), '
                           + 'roundtrip %.2f, parse %.2f ms; server gpu/queue/total %.2f/%.2f/%.2f ms',
                           self.frame, (warped-started)*1000, *(v*1000 for v in self.warp.timings),
                           (replied-warped)*1000, (finished-replied)*1000, *(v/1000 for v in self.client.timings))
        if not live_candidate:
          return parsed
        if (handoff.after_inference(request, ('ready', 'active'))
            and ready_for(state(), request, request['sha256'])):
          handoff.publication = (request, 'external')
          return parsed
        # A candidate result from an expired admission must never be published.
        self.client.close()
        self.client = None
      except Exception as exc:
        cloudlog.exception('Jetlink failed; restoring local model')
        self.error = str(exc)
        if live_candidate and stage == 'ready' and not transport_failed:
          handoff.ack(request, 'failed')
        self.client.close()
        self.client = None
        if self.active:
          # Existing commIssue event requests disengagement even if local
          # inference recovers immediately; never silently switch under control.
          FAULT.write_text(str(time.monotonic()))
          self._reset_small()
        self.active = False
        self.next_join = time.monotonic() + 5
        self.next_status = 0
    result = self.small.run(bufs, transforms, inputs, prepare_only)
    if result is not None:
      # Loading the PKL alone leaves its first execution cold (~0.8 s on C4).
      # Execute the native fallback before allowing an external-model join.
      self.small_runs += 1
      if held:
        maintenance.completed()
      if (request is not None and token != handoff.failed and stage in ('requested', 'loading')
          and not self.active and self.client is None and not prepare_only):
        from openpilot.selfdrive.modeld.output_validation import validate_parsed_outputs
        try:
          if 'plan' not in result:
            raise ValueError('missing internal driving output')
          validate_parsed_outputs({name: value for name, value in result.items() if not name.startswith('_')})
        except ValueError:
          handoff.ack(request, 'failed')
          return None
        if handoff.can_switch():
          handoff.publication = (request, 'internal')
        else:
          handoff.ack(request, 'waiting_control')
    return result
