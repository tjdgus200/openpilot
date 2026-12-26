#!/usr/bin/env python3
import os
from functools import partial
os.environ['GMMU'] = '0' # for usbgpu fast loading, noop for qcom
from tinygrad.tensor import Tensor
import time
import threading
import numpy as np
import openpilot.cereal.messaging as messaging
from openpilot.cereal import car, log
from openpilot.cereal.messaging import PubMaster, SubMaster
from msgq.visionipc import VisionIpcClient, VisionStreamType, VisionBuf
from opendbc.car.hyundai.lane_line_time import boot_time_ns
from openpilot.common.swaglog import cloudlog
from openpilot.selfdrive.modeld.egpu_events import log_event
from openpilot.selfdrive.modeld.internal_daylight import InternalDaylight75, daylight75_crops
from openpilot.common.runtime_diagnostics import RuntimeDiagnostics
from openpilot.common.params import Params, UnknownKeyName
from openpilot.common import pv5_parked_dashcam
from openpilot.common.stopping_params import get_stopping_speed
from openpilot.common.filter_simple import FirstOrderFilter
from openpilot.common.realtime import config_realtime_process, DT_MDL
from openpilot.common.transformations.camera import DEVICE_CAMERAS
from openpilot.system.camerad.cameras.nv12_info import get_nv12_info
from openpilot.common.transformations.model import WIDE_MODEL_FOV_CHOICES, get_warp_matrix, wider_model_warp, wide_model_pitch, parse_wide_model_down
from openpilot.selfdrive.controls.lib.desire_helper import DesireHelper
from openpilot.selfdrive.controls.lib.lateral_mode import pv5_filter_delay, supports_pv5_smoothing
from openpilot.selfdrive.controls.lib.desire_lib.pv5_blinker import pv5_lane_change_sensors_valid, pv5_oem_bsd_valid
from openpilot.selfdrive.controls.lib.desire_lib.boundary_observer import BoundaryObserver
from openpilot.selfdrive.carrot.xiaoge.jetson_lane import JetsonLaneObservation
from openpilot.selfdrive.controls.lib.drive_helpers import get_accel_from_plan, smooth_value, get_curvature_from_plan
from openpilot.selfdrive.modeld.parse_model_outputs import Parser
from openpilot.selfdrive.modeld.compile_modeld import make_input_queues, WARP_INPUTS, POLICY_INPUTS
from openpilot.selfdrive.modeld.fill_model_msg import fill_model_msg, fill_driving_model_data, fill_pose_msg, PublishState
from openpilot.common.file_chunker import open_file_chunked
from openpilot.selfdrive.carrot.cluster.cluster_config import (
  CLUSTER_SCREEN_MODE_PARAM, CLUSTER_SCREEN_MODE_YOLO, JETSON_YOLO_ENABLED_PARAM, normalize_cluster_screen_mode,
)
from openpilot.selfdrive.modeld.camera_sync import FrameMeta
from openpilot.selfdrive.modeld.camera_gap import CameraGapTrace
from openpilot.selfdrive.modeld.parallax import policy as parallax
from openpilot.selfdrive.modeld.constants import ModelConstants, Plan
from openpilot.selfdrive.navigation.map_client import MapInput
from openpilot.selfdrive.modeld.signal_shadow import ShadowClient
from openpilot.selfdrive.modeld.helpers import (connect_vision_buffers, get_tg_input_devices, load_oob, lost_vision_buffers, modeld_pkl_path,
                                                refresh_usbgpu_device_cache, usbgpu_compiled_path, usbgpu_pcie_not_ready,
                                                usbgpu_present, wait_for_usbgpu_present, wait_for_vision_streams)

PROCESS_NAME = "openpilot.selfdrive.modeld.modeld"
SEND_RAW_PRED = os.getenv('SEND_RAW_PRED')
SIMULATION = os.getenv('SIMULATION') == '1'

LAT_SMOOTH_SECONDS = 0.0
LONG_SMOOTH_SECONDS = 0.3
MIN_LAT_CONTROL_SPEED = 0.3
USBGPU_MODEL_LOAD_TIMEOUT = 120
USBGPU_DISCOVERY_GRACE_SECONDS = 5.0
USBGPU_DISCOVERY_POLL_INTERVAL = 0.1
USBGPU_INIT_ATTEMPTS = 6
USBGPU_PRECOMPILED_INIT_ATTEMPTS = 2
USBGPU_INIT_RETRY_INTERVAL = 2.0
USBGPU_TMUX_ERROR_REASON = "egpu_error"


def queue_usbgpu_error_tmux(params: Params, context: str) -> bool:
  """Request one tmux capture without replacing another pending diagnostic."""
  try:
    pending_reason = params.get("CarrotException")
    if isinstance(pending_reason, bytes):
      pending_reason = pending_reason.decode("utf-8", errors="ignore")
    if pending_reason in (None, ""):
      params.put("CarrotException", USBGPU_TMUX_ERROR_REASON)
      cloudlog.warning(f"queued {USBGPU_TMUX_ERROR_REASON} tmux capture: {context}")
      return True
    if pending_reason == USBGPU_TMUX_ERROR_REASON:
      return True
    cloudlog.warning(
      f"did not replace pending CarrotException={pending_reason!r} with "
      f"{USBGPU_TMUX_ERROR_REASON}: {context}"
    )
  except Exception:
    cloudlog.exception(f"failed to queue {USBGPU_TMUX_ERROR_REASON} tmux capture: {context}")
  return False


def get_lat_smooth_seconds_dynamic(model_output: dict[str, np.ndarray],
                                   base_lat_smooth_seconds: float) -> tuple[float, float, float]:
  if base_lat_smooth_seconds <= 0.0:
    return 0.0, 0.0, 0.0

  try:
    y_std_1s = float(model_output['plan_stds'][0, 10, Plan.POSITION, 1])
  except Exception:
    y_std_1s = 0.0

  extra_smooth_seconds = float(np.interp(y_std_1s, [0.15, 0.25], [0.0, base_lat_smooth_seconds * 2]))

  dynamic_lat_smooth_seconds = float(np.clip(base_lat_smooth_seconds + extra_smooth_seconds, 0.0, 0.60))

  return dynamic_lat_smooth_seconds, y_std_1s, extra_smooth_seconds


def get_action_from_model(model_output: dict[str, np.ndarray], prev_action: log.ModelDataV2.Action,
                          lat_action_t: float, long_action_t: float, v_ego: float, lat_smooth_seconds: float, vEgoStopping: float,
                          *, blendful=None) -> log.ModelDataV2.Action:
  plan = model_output['plan'][0]
  desired_accel, should_stop, _, desired_velocity_now = get_accel_from_plan(plan[:,Plan.VELOCITY][:,0],
                                                   plan[:,Plan.ACCELERATION][:,0],
                                                   ModelConstants.T_IDXS,
                                                   action_t=long_action_t,
                                                   vEgoStopping=vEgoStopping)
  if 'action' not in model_output:
    #plan = model_output['plan'][0]
    #desired_accel, should_stop = get_accel_from_plan(plan[:,Plan.VELOCITY][:,0],
    #                                                 plan[:,Plan.ACCELERATION][:,0],
    #                                                 ModelConstants.T_IDXS,
    #                                                 action_t=long_action_t)
    desired_curvature = get_curvature_from_plan(plan[:,Plan.T_FROM_CURRENT_EULER][:,2],
                                                plan[:,Plan.ORIENTATION_RATE][:,2],
                                                ModelConstants.T_IDXS,
                                                v_ego,
                                                lat_action_t)
  else:
    desired_accel = model_output['action'][0,1]
    desired_curvature = model_output['action'][0,0] / (max(2.5, v_ego))**2
    #should_stop = (v_ego < 0.3 and desired_accel < 0.1)
  if blendful is not None:
    desired_curvature += blendful(desired_curvature)
  desired_accel = smooth_value(desired_accel, prev_action.desiredAcceleration, LONG_SMOOTH_SECONDS)
  desired_velocity_now = smooth_value(desired_velocity_now, prev_action.desiredVelocity, LONG_SMOOTH_SECONDS)

  if v_ego > MIN_LAT_CONTROL_SPEED:
    desired_curvature = smooth_value(desired_curvature, prev_action.desiredCurvature, lat_smooth_seconds)
  else:
    desired_curvature = prev_action.desiredCurvature

  return log.ModelDataV2.Action(desiredCurvature=float(desired_curvature),
                                desiredAcceleration=float(desired_accel),
                                shouldStop=bool(should_stop),
                                desiredVelocity=float(desired_velocity_now))

class ModelState:
  prev_desire: np.ndarray  # for tracking the rising edge of the pulse
  check_output = False

  def __init__(self, cam_w: int, cam_h: int, usbgpu: bool, pkl_path=None, *, enable_shadow=True, single_file=False):
    input_devices = get_tg_input_devices(PROCESS_NAME, usbgpu)
    self.WARP_DEV, self.QUEUE_DEV = input_devices['WARP_DEV'], input_devices['QUEUE_DEV']
    pkl_path = pkl_path or modeld_pkl_path(usbgpu)
    with (pkl_path.open('rb') if single_file else open_file_chunked(pkl_path)) as artifact:
      jits = load_oob(artifact)
    metadata = jits['metadata']
    self.input_shapes = metadata['input_shapes']
    self.vision_input_names = [k for k in self.input_shapes if 'img' in k]
    self.output_slices = metadata['output_slices']

    self.prev_desire = np.zeros(ModelConstants.DESIRE_LEN, dtype=np.float32)
    self.usbgpu = usbgpu
    self.pv5_internal_id = None if usbgpu else 'cd210'
    self.internal_daylight = InternalDaylight75() if not usbgpu else None

    self.frame_skip = ModelConstants.MODEL_RUN_FREQ // ModelConstants.MODEL_CONTEXT_FREQ
    self.input_queues, self.npy = make_input_queues(self.input_shapes, self.frame_skip, device=self.QUEUE_DEV)
    self.full_frames: dict[str, Tensor] = {}
    self._blob_cache: dict[int, Tensor] = {}
    self.parser = Parser()
    self.frame_buf_params = {k: get_nv12_info(cam_w, cam_h) for k in ('img', 'big_img')}
    self.run_policy = jits['run_policy']
    self.warp = jits[(cam_w,cam_h)]
    self.signal_shadow = ShadowClient.optional(modeld_pkl_path(False).parent / 'driving_supercombo.onnx') if enable_shadow and not usbgpu else None

  def slice_outputs(self, model_outputs: np.ndarray, output_slices: dict[str, slice]) -> dict[str, np.ndarray]:
    parsed_model_outputs = {k: model_outputs[np.newaxis, v] for k,v in output_slices.items()}
    return parsed_model_outputs

  def reset(self):
    # Returning from a recovered external model must not reuse old local history.
    self.prev_desire[:] = 0
    for array in self.npy.values():
      array[:] = 0
    for name, tensor in self.input_queues.items():
      if name.endswith('_q'):
        tensor._buffer().copyin(memoryview(bytearray(tensor.numel() * tensor.dtype.itemsize)))

  def run(self, bufs: dict[str, VisionBuf], transforms: dict[str, np.ndarray],
          inputs: dict[str, np.ndarray], prepare_only: bool) -> dict[str, np.ndarray] | None:
    for key in bufs.keys():
      stride, y_height, uv_height, yuv_size = self.frame_buf_params[key]
      frame_data = np.frombuffer(bufs[key].data, dtype=np.uint8)
      if self.WARP_DEV.split(':', 1)[0] in ('CUDA', 'NV'):
        # VisionIPC buffers are host memory on discrete GPUs. from_blob would
        # incorrectly treat their address as a GPU pointer and fault.
        uv_offset = stride * y_height
        if len(frame_data) != yuv_size or bufs[key].stride != stride or bufs[key].uv_offset != uv_offset:
          # PC camera sources may provide tightly packed NV12. Convert them to
          # the Venus layout expected by the compiled model warp.
          src_stride = bufs[key].stride
          src_uv_offset = bufs[key].uv_offset
          packed_frame = np.zeros(yuv_size, dtype=np.uint8)
          src_y_height = min(bufs[key].height, src_uv_offset // src_stride)
          src_uv_height = min(bufs[key].height // 2, max(0, len(frame_data) - src_uv_offset) // src_stride)
          copy_width = min(bufs[key].width, src_stride, stride)
          src_y = frame_data[:src_stride * src_y_height].reshape(src_y_height, src_stride)
          src_uv = frame_data[src_uv_offset:src_uv_offset + src_stride * src_uv_height].reshape(src_uv_height, src_stride)
          dst_y = packed_frame[:uv_offset].reshape(y_height, stride)
          dst_uv = packed_frame[uv_offset:uv_offset + stride * uv_height].reshape(uv_height, stride)
          dst_y[:src_y_height, :copy_width] = src_y[:, :copy_width]
          dst_uv[:src_uv_height, :copy_width] = src_uv[:, :copy_width]
          frame_data = packed_frame
        self.full_frames[key] = Tensor(frame_data, device=self.WARP_DEV).realize()
      else:
        ptr = frame_data.ctypes.data
        # Integrated GPUs can access the VisionIPC ringbuffer directly.
        cache_key = (key, ptr)
        if cache_key not in self._blob_cache:
          self._blob_cache[cache_key] = Tensor.from_blob(ptr, (yuv_size,), dtype='uint8', device=self.WARP_DEV)
        self.full_frames[key] = self._blob_cache[cache_key]

    # Model decides when action is completed, so desire input is just a pulse triggered on rising edge
    inputs['desire_pulse'][0] = 0
    self.npy['desire'][:] = np.where(inputs['desire_pulse'] - self.prev_desire > .99, inputs['desire_pulse'], 0)
    self.prev_desire[:] = inputs['desire_pulse']
    self.npy['traffic_convention'][:] = inputs['traffic_convention']
    self.npy['action_t'][:] = inputs['action_t']
    self.npy['tfm'][:,:] = transforms['img'][:,:]
    self.npy['big_tfm'][:,:] = transforms['big_img'][:,:]

    warped = self.warp(**{k: self.input_queues[k] for k in WARP_INPUTS}, frame=self.full_frames['img'], big_frame=self.full_frames['big_img'])

    if prepare_only:
      return None

    exponents = None
    if self.internal_daylight is not None and self.internal_daylight.crops is not None:
      exponents = self.internal_daylight.apply(warped)

    outs, = self.run_policy(
      **{k: self.input_queues[k] for k in POLICY_INPUTS if k in self.input_queues}, warped=warped
    )
    model_output = outs.numpy()[0]
    shadow_payload = self.signal_shadow.capture(model_output, self.npy) if self.signal_shadow is not None else None
    if (self.usbgpu or self.check_output) and not np.all(np.isfinite(model_output)):
      raise RuntimeError("eGPU model output is not finite" if self.usbgpu else "Vega 2 model output is not finite")
    outputs_dict = self.parser.parse_outputs(self.slice_outputs(model_output, self.output_slices))
    self.npy['prev_feat'][:] = model_output[self.output_slices['hidden_state']]

    if SEND_RAW_PRED:
      outputs_dict['raw_pred'] = model_output.copy()
    if exponents is not None:
      outputs_dict['_daylight75_exponents'] = exponents
    if shadow_payload is not None:
      outputs_dict['_signal_shadow'] = shadow_payload
    return outputs_dict


class VegaModelState(ModelState):
  check_output = True

  def __init__(self, cam_w, cam_h, pkl_path):
    from openpilot.selfdrive.modeld.pv5_internal_model import record_loaded
    super().__init__(cam_w, cam_h, False, pkl_path, enable_shadow=False, single_file=True)
    self.record_loaded = record_loaded

  def run(self, bufs, transforms, inputs, prepare_only):
    try:
      return super().run(bufs, transforms, inputs, prepare_only)
    except Exception:
      # Let the manager restart the process with clean parser, action and model
      # history. Missing model output still reaches the existing control gates.
      self.record_loaded(False)
      raise


def main(demo=False):
  cloudlog.warning("modeld init")

  params = Params()
  usbgpu_pkl_path = usbgpu_compiled_path()
  _compiled = usbgpu_pkl_path is not None
  _hardware_seen = params.get_bool("UsbGpuHardwareSeen")
  _present = usbgpu_present()
  if not _present and _compiled and _hardware_seen:
    cloudlog.warning(
      f"eGPU USB not present at modeld start; waiting up to {USBGPU_DISCOVERY_GRACE_SECONDS:.1f}s for SuperSpeed enumeration"
    )
    _present = wait_for_usbgpu_present(USBGPU_DISCOVERY_GRACE_SECONDS, USBGPU_DISCOVERY_POLL_INTERVAL)
    if _present:
      cloudlog.warning("eGPU USB enumerated during startup grace period")
    else:
      cloudlog.warning("eGPU USB still absent after startup grace period; using internal model")
  _startup_failed = params.get_bool("UsbGpuStartupFailed")
  USBGPU = _present and _compiled and not _startup_failed
  cloudlog.warning(f"usbgpu present: {_present}, compiled: {_compiled}, startup_failed: {_startup_failed}, requested: {USBGPU}")
  params.put_bool("UsbGpuPresent", _present)
  if _present or _compiled:
    params.put_bool("UsbGpuHardwareSeen", True)
  params.put_bool("UsbGpuCompiled", _compiled)
  params.put_bool("UsbGpuLoading", USBGPU)
  params.put_bool("UsbGpuNavModel", False)
  params.put_bool("UsbGpuActive", False)
  if _present and (not _compiled or _startup_failed):
    queue_usbgpu_error_tmux(params, "USB present but eGPU model unavailable at startup")
  use_wide_camera = bool(params.get("UseWideCamera", return_default=True))

  config_realtime_process(7, 54)

  CP = None

  def requires_dual():
    nonlocal CP
    if not use_wide_camera or demo or not pv5_parked_dashcam.supported(SIMULATION):
      return False
    waiting_for_identity = CP is None
    if waiting_for_identity:
      CP = messaging.log_from_bytes(params.get("CarParams", block=True), car.CarParams)
    required = pv5_parked_dashcam.requires_dual_road_cameras(CP, use_wide_camera, SIMULATION)
    if required and waiting_for_identity:
      cloudlog.warning("PV5 wide camera enabled: waiting for both road camera streams and buffers")
    return required

  vipc_client_main_stream, use_extra_client = wait_for_vision_streams(
    lambda: VisionIpcClient.available_streams("camerad", block=False),
    VisionStreamType.VISION_STREAM_ROAD, VisionStreamType.VISION_STREAM_WIDE_ROAD, use_wide_camera, requires_dual,
  )

  main_wide_camera = vipc_client_main_stream == VisionStreamType.VISION_STREAM_WIDE_ROAD
  vipc_client_main = VisionIpcClient("camerad", vipc_client_main_stream, True)
  vipc_client_extra = VisionIpcClient("camerad", VisionStreamType.VISION_STREAM_WIDE_ROAD, False)
  cloudlog.warning(f"vision stream set up, use_wide_camera: {use_wide_camera}, main_wide_camera: {main_wide_camera}, use_extra_client: {use_extra_client}")

  connect_vision_buffers(vipc_client_main, requires_dual)
  if use_extra_client:
    connect_vision_buffers(vipc_client_extra, requires_dual)

  cloudlog.warning(f"connected main cam with buffer size: {vipc_client_main.buffer_len} ({vipc_client_main.width} x {vipc_client_main.height})")
  if use_extra_client:
    cloudlog.warning(f"connected extra cam with buffer size: {vipc_client_extra.buffer_len} ({vipc_client_extra.width} x {vipc_client_extra.height})")

  st = time.monotonic()
  cloudlog.warning("loading model")
  model = None
  usbgpu_model_loaded = False
  if USBGPU:
    usbgpu_model = None
    precompiled = usbgpu_pkl_path.name == 'model.pkl' and (usbgpu_pkl_path.parent / 'installed.json').is_file()
    # Repeatedly reloading the same large PKL cannot repair a persistently down
    # PCIe link. One retry allows delayed readiness, then start the internal model.
    init_attempts = USBGPU_PRECOMPILED_INIT_ATTEMPTS if precompiled else USBGPU_INIT_ATTEMPTS

    def load_usbgpu_model():
      nonlocal usbgpu_model
      for attempt in range(1, init_attempts + 1):
        try:
          if precompiled:
            from openpilot.selfdrive.modeld.precompiled_runner import PrecompiledModelState
            usbgpu_model = PrecompiledModelState(vipc_client_main.width, vipc_client_main.height, usbgpu_pkl_path)
          else:
            usbgpu_model = ModelState(vipc_client_main.width, vipc_client_main.height, True, usbgpu_pkl_path)
          return
        except Exception as exc:
          if usbgpu_pcie_not_ready(exc) and attempt < init_attempts:
            cloudlog.warning(f"eGPU PCIe link not ready; retrying ({attempt}/{init_attempts}): {exc!r}")
            time.sleep(USBGPU_INIT_RETRY_INTERVAL)
            refresh_usbgpu_device_cache()
            continue
          cloudlog.exception("eGPU model load failed")
          queue_usbgpu_error_tmux(params, "model load failed")
          return

    loader = threading.Thread(target=load_usbgpu_model, name="usbgpu-model-loader", daemon=True)
    loader.start()
    loader.join(USBGPU_MODEL_LOAD_TIMEOUT)
    if loader.is_alive():
      cloudlog.error(f"eGPU model load timed out after {USBGPU_MODEL_LOAD_TIMEOUT}s")
      queue_usbgpu_error_tmux(params, "model load timed out")
      params.put_bool("UsbGpuStartupFailed", True)
      params.put_bool("UsbGpuLoading", False)
      # A Python thread cannot be stopped safely. Terminate modeld so the
      # process restart releases every tinygrad/libusb resource, then use the
      # internal model for the rest of this ignition cycle.
      raise RuntimeError("eGPU model loader did not terminate")
    model = usbgpu_model
    if model is None:
      params.put_bool("UsbGpuStartupFailed", True)
    usbgpu_model_loaded = model is not None
    params.put_bool("UsbGpuNavModel", 'nav_map' in getattr(model, 'views', {}))
    params.put_bool("UsbGpuActive", usbgpu_model_loaded)

  # Keep the internal-GPU model ready so a USB disconnect or runtime error does
  # not take modeld down while driving.
  phase_start = time.monotonic()
  # A standby model must not spawn a separate experimental ONNX observer that
  # receives no live samples. Keep standby inference/warmup and fallback intact;
  # optional comparison remains available when internal inference starts active.
  internal_warmed = False
  from openpilot.common import big_model_catalog as catalog
  small_model = None
  if catalog.internal_id() == "cd210" and not demo and not SIMULATION and os.path.isfile('/AGNOS'):
    from openpilot.selfdrive.modeld import pv5_internal_model as internal_model
    if (candidate := internal_model.prepared_path()) is not None:
      if CP is None:
        CP = messaging.log_from_bytes(params.get("CarParams", block=True), car.CarParams)
      if internal_model.supported_car(CP):
        from openpilot.selfdrive.modeld.internal_model_warmup import warm_internal_model_from_camera
        alternate = None
        try:
          selected = internal_model.starting()
          model_class = VegaModelState
          if selected == internal_model.CRUMBLY:
            from openpilot.selfdrive.modeld.pv5_cheddar_model import CheddarModelState
            model_class = CheddarModelState
          alternate = model_class(vipc_client_main.width, vipc_client_main.height, candidate)
          warm_internal_model_from_camera(alternate, vipc_client_main)
          alternate.pv5_internal_id = selected
          internal_model.record_loaded(True)
          small_model = alternate
          internal_warmed = True
        except Exception:
          if hasattr(alternate, 'close'):
            alternate.close()
          del alternate
          internal_model.record_loaded(False)
          cloudlog.exception('Internal alternative load failed; using the bundled internal model')
  if small_model is None and (model is None or USBGPU):
    from openpilot.selfdrive.modeld.internal_model import load as load_internal
    small_model = load_internal(vipc_client_main.width, vipc_client_main.height, ModelState,
                             enable_shadow=not usbgpu_model_loaded)
  if usbgpu_model_loaded and not internal_warmed:
    from openpilot.selfdrive.modeld.internal_model_warmup import warm_internal_model_from_camera
    warm_internal_model_from_camera(small_model, vipc_client_main)
  cloudlog.warning("model startup internal model: %.3fs, loaded=%s", time.monotonic() - phase_start, small_model is not None)
  if model is None:
    model = small_model
  # Keep the existing eGPU selection unchanged. A separate USB owner handles
  # external computers and late server startup through the selected Jetlink model.
  if not USBGPU and os.path.isfile('/AGNOS'):
    phase_start = time.monotonic()
    adapter_ready = False
    try:
      from openpilot.selfdrive.modeld.jetlink.model import JoiningModel
      model = JoiningModel(model, vipc_client_main.width, vipc_client_main.height)
      adapter_ready = True
    except Exception:
      cloudlog.exception('Jetlink camera adapter unavailable; retaining internal model')
    cloudlog.warning("model startup Jetlink wrapper: %.3fs, created=%s", time.monotonic() - phase_start, adapter_ready)
  # Loading is not complete until the first model result is published. The
  # first eGPU execution can spend several seconds initializing queues/kernels
  # after the PKL has loaded; clearing this here causes a false commIssue while
  # modelV2 and its downstream services are still waiting for their first data.
  usbgpu_startup_pending = usbgpu_model_loaded
  egpu_recovery = None
  internal_needs_reset = False
  if usbgpu_model_loaded and precompiled:
    from openpilot.selfdrive.modeld.egpu_recovery import EgpuRecovery
    try:
      egpu_recovery = EgpuRecovery(usbgpu_pkl_path, vipc_client_main.width, vipc_client_main.height)
    except Exception:
      cloudlog.exception('eGPU background recovery unavailable')
  if not usbgpu_startup_pending:
    params.put_bool("UsbGpuLoading", False)
  cloudlog.warning(f"models loaded in {time.monotonic() - st:.1f}s, modeld starting")

  # messaging
  pm = PubMaster(["modelV2", "drivingModelData", "cameraOdometry"])
  parallax_enabled = parallax.prepare(cloudlog)
  if parallax_enabled:
    from openpilot.selfdrive.modeld.parallax.sensors import Sensors
    from openpilot.selfdrive.modeld.jetlink.noo_readout import apply_readout
    from openpilot.selfdrive.modeld.lane_assist import LaneAssist, Switch as LaneAssistSwitch
    px_sensors = Sensors(messaging, cloudlog)
    lane_assist = LaneAssist()
    lane_switch = LaneAssistSwitch(params)
  extra_services = ["controlsState"] if parallax_enabled else []
  sm = SubMaster(["deviceState", "carState", "roadCameraState", "liveCalibration", "driverMonitoringState", "carControl",
                  "selfdriveState", "livePose", "liveDelay", "carrotMan", "radarState", "navInstructionCarrot", "navRoute", *extra_services])

  publish_state = PublishState()
  params = Params()

  # setup filter to track dropped frames
  frame_dropped_filter = FirstOrderFilter(0., 10., 1. / ModelConstants.MODEL_RUN_FREQ)
  frame_id = 0
  last_vipc_frame_id = 0
  run_count = 0

  model_transform_main = np.zeros((3, 3), dtype=np.float32)
  model_transform_extra = np.zeros((3, 3), dtype=np.float32)
  live_calib_seen = calib_done = False
  buf_main, buf_extra = None, None
  meta_main = FrameMeta()
  meta_extra = FrameMeta()


  if demo:
    from opendbc.car.car_helpers import get_demo_car_params

    CP = get_demo_car_params()
  elif CP is None:
    CP = messaging.log_from_bytes(params.get("CarParams", block=True), car.CarParams)
  # A persisted Jetson-only PV5 model cannot authorize itself on another car.
  if not USBGPU and hasattr(model, 'pv5_warp_cache_enabled'):
    from openpilot.common.big_model_catalog import catalog, effective_id
    if catalog()[effective_id()].get('pv5_only') and (demo or SIMULATION or CP.notCar or CP.brand != 'hyundai' or CP.carFingerprint != 'KIA_PV5'):
      model = model.small
  live_handoff = None
  if (hasattr(model, 'live_handoff') and not demo and pv5_parked_dashcam.supported_for(CP, SIMULATION)
      and CP.brand == 'hyundai'):
    from openpilot.selfdrive.modeld.jetlink.live_handoff import LiveHandoff
    live_handoff = model.live_handoff = LiveHandoff()
  reset_parked_history = None
  if not demo and not USBGPU and pv5_parked_dashcam.supported_for(CP, SIMULATION):
    if hasattr(model, 'pv5_warp_cache_enabled'):
      model.pv5_warp_cache_enabled = True
    # Jetlink resets both histories. If its wrapper failed to load, reset the native model.
    reset_parked_history = getattr(model, 'reset_parked_history', None) or model.reset
  parked_pm = PubMaster(['parkedDashcamState']) if reset_parked_history is not None else None
  radar_label_marker = None
  wide_yolo_supported = (os.environ.get('PV5_RADAR_LABELS', '1') == '1' and use_extra_client
                         and not (demo or SIMULATION or main_wide_camera or CP.notCar)
                         and CP.carFingerprint == 'KIA_PV5' and hasattr(model, 'radar_label_marker'))
  if wide_yolo_supported:
    try:
      from openpilot.common.pv5_radar_label_context import CaptureMarker
      radar_label_marker = model.radar_label_marker = CaptureMarker()
    except (ImportError, OSError):
      pass
  parked_paused = False
  parked_resume_capture_ns = 0
  parked_status_at = 0
  cloudlog.info("modeld got CarParams: %s", CP.brand)

  # TODO this needs more thought, use .2s extra for now to estimate other delays
  # TODO Move smooth seconds to action function
  lat_delay = CP.steerActuatorDelay + .2 + LAT_SMOOTH_SECONDS
  long_delay = CP.longitudinalActuatorDelay + LONG_SMOOTH_SECONDS
  prev_action = log.ModelDataV2.Action()

  from opendbc.car.tesla.values import TeslaFlags
  DH = DesireHelper(tesla_auto_signals=CP.brand == "tesla" and bool(CP.flags & TeslaFlags.AUTO_TURN_SIGNALS),
                    boundary_indicator_supported=CP.carFingerprint == 'HYUNDAI_IONIQ_5_PE')
  boundary_observer = BoundaryObserver(cloudlog.event) if DH.boundary_indicator_supported else None
  pv5_lane_source = CP.carFingerprint == 'KIA_PV5' and not CP.notCar
  pv5_parallax_steering = pv5_lane_source and CP.brand == 'hyundai' and not (demo or SIMULATION)
  pv5_filter_supported = not (demo or SIMULATION) and supports_pv5_smoothing(CP)
  # Latch once at modeld startup. Do not switch coordinate systems mid-maneuver.
  pv5_lane_height = (pv5_lane_source and CP.brand == 'hyundai' and not (demo or SIMULATION)
                     and params.get_bool('Pv5LaneHeightCorrection'))
  lane_offload = (pv5_lane_source and use_extra_client
                  and not (main_wide_camera or demo or SIMULATION) and hasattr(model, 'lane_review_request'))
  lane_observer = JetsonLaneObservation() if lane_offload else None
  xiaoge_enabled = False
  lane_threshold = .25
  nav_input = MapInput(pv5=pv5_lane_source and not (demo or SIMULATION), params=params)
  traffic_dtype = np.float64
  if hasattr(model, 'client'):
    from openpilot.selfdrive.modeld.jetlink.inputs import traffic_convention_dtype
    traffic_dtype = traffic_convention_dtype(CP, model, demo=demo, simulation=SIMULATION)


  frame = 0
  custom_lat_delay = 0.0
  lat_smooth_seconds = LAT_SMOOTH_SECONDS
  vEgoStopping = get_stopping_speed(params)
  camera_yaw_trim_deg = params.get_float("CameraYawTrimDeg") * 0.01
  lat_delay_dynamic = lat_smooth_seconds
  diagnostics = RuntimeDiagnostics('modeld', cloudlog.event)
  recover_dual_camera = use_extra_client and requires_dual()
  camera_gap = CameraGapTrace(cloudlog.event, recover_backlog=recover_dual_camera)
  wide_fov_index = 0
  wide_model_down = 0
  stock_transform_extra = model_transform_extra
  has_wide_camera = False
  next_wide_fov_poll = 0.0
  while True:
    loop_start = time.monotonic()
    if diagnostics.enabled:
      cpu_start = time.thread_time()
    frame += 1
    if frame % ModelConstants.MODEL_RUN_FREQ == 1:
      crops = daylight75_crops(params, main_wide_camera, use_extra_client)
      # Keep the internal fallback ready while an external model is active.
      # Scarab and K-model perform the warp in an isolated worker without a Y75 hook.
      if hasattr(small_model, 'update_daylight75'):
        small_model.update_daylight75(crops)
      elif (daylight := getattr(small_model, 'internal_daylight', None)) is not None:
        daylight.set_crops(crops)
      if model is not small_model and hasattr(model, 'update_daylight75'):
        model.update_daylight75(crops)
    if frame % 100 == 0:
      custom_lat_delay = params.get_float("SteerActuatorDelay") * 0.01
      lat_smooth_seconds = params.get_float("LatSmoothSec") * 0.01
      long_delay = params.get_float("LongActuatorDelay")*0.01
      vEgoStopping = get_stopping_speed(params)
      camera_yaw_trim_deg = params.get_float("CameraYawTrimDeg") * 0.01
      # eGPU power follows ignition on the vehicle. Keep UI state current when
      # the shared USB hub is connected or removed after modeld starts.
      usbgpu_present_now = usbgpu_present()
      params.put_bool_nonblocking("UsbGpuPresent", usbgpu_present_now)
      if usbgpu_present_now:
        params.put_bool_nonblocking("UsbGpuHardwareSeen", True)
      params.put_bool_nonblocking("UsbGpuCompiled", usbgpu_compiled_path() is not None)

    frames = camera_gap.receive(vipc_client_main, vipc_client_extra if use_extra_client else None)
    if frames is None:
      if recover_dual_camera and lost_vision_buffers(vipc_client_main, vipc_client_extra):
        # Model and Jetlink warps cache tensors by address/fd. Let manager
        # replace this process so no backend can use an unmapped camera buffer.
        cloudlog.warning("PV5 camera buffer generation changed; restarting modeld")
        return
      cloudlog.debug("camera pair unavailable or out of sync")
      continue
    buf_main, meta_main, buf_extra, meta_extra = frames

    camera_ready = time.monotonic()
    sm.update(0)
    if hasattr(model, 'update'):
      model.update(sm, meta_main)
    desire = DH.desire
    is_rhd = sm["driverMonitoringState"].isRHD
    frame_id = sm["roadCameraState"].frameId
    v_ego = max(sm["carState"].vEgo, 0.)
    #lat_delay = sm["liveDelay"].lateralDelay + LAT_SMOOTH_SECONDS
    wide_fov_changed = False
    if loop_start >= next_wide_fov_poll:
      next_wide_fov_poll = loop_start + 0.25
      if lane_observer is not None:
        xiaoge_enabled = params.get_bool("ShareData")
        lane_threshold = max(0, min(100, params.get("OnnxLaneThreshold", return_default=True))) / 100
      if wide_yolo_supported:
        try:
          model.wide_yolo_enabled = params.get(JETSON_YOLO_ENABLED_PARAM, return_default=True) is not False
        except UnknownKeyName:
          model.wide_yolo_enabled = True  # An older native Params registry has no saved switch.
        model.wide_yolo_preview = (model.wide_yolo_enabled and
                                   normalize_cluster_screen_mode(params.get(CLUSTER_SCREEN_MODE_PARAM)) == CLUSTER_SCREEN_MODE_YOLO)
      selection = params.get_int("Pv5WideModelFov")
      selection = selection if 1 <= selection <= len(WIDE_MODEL_FOV_CHOICES) else 0
      wide_fov_changed = selection != wide_fov_index
      wide_fov_index = selection
      # Keep typed and legacy raw Params compatible, without native get_int's
      # std::stoi exception path for a missing/corrupt setting.
      down = params.get("Pv5WideModelDown") if CP.carFingerprint == "KIA_PV5" and not CP.notCar else 0
      down = parse_wide_model_down(down)
      wide_fov_changed |= down != wide_model_down
      wide_model_down = down

    calibration_updated = sm.updated["liveCalibration"] and sm.seen['roadCameraState'] and sm.seen['deviceState']
    if calibration_updated:
      device_from_calib_euler = np.array(sm["liveCalibration"].rpyCalib, dtype=np.float32)

      calib_done = sm["liveCalibration"].calStatus == log.LiveCalibrationData.Status.calibrated
      applied_yaw_trim_deg = camera_yaw_trim_deg if calib_done else 0.0

      if applied_yaw_trim_deg != 0.0:
        device_from_calib_euler[2] -= np.radians(applied_yaw_trim_deg)

      dc = DEVICE_CAMERAS[(str(sm['deviceState'].deviceType), str(sm['roadCameraState'].sensor))]
      model_transform_main = get_warp_matrix(device_from_calib_euler, dc.ecam.intrinsics if main_wide_camera else dc.fcam.intrinsics, False).astype(np.float32)
      has_wide_camera = use_extra_client or main_wide_camera
      stock_transform_extra = get_warp_matrix(device_from_calib_euler, dc.ecam.intrinsics if has_wide_camera else dc.fcam.intrinsics, True)
      live_calib_seen = True

    if calibration_updated or wide_fov_changed:
      extra = stock_transform_extra
      if has_wide_camera and wide_model_down:
        extra = get_warp_matrix(wide_model_pitch(device_from_calib_euler, wide_model_down), dc.ecam.intrinsics, True)
      model_transform_extra = extra.astype(np.float32)
      if has_wide_camera and wide_fov_index:
        model_transform_extra = wider_model_warp(extra, WIDE_MODEL_FOV_CHOICES[wide_fov_index - 1])
      if radar_label_marker is not None and live_calib_seen:
        radar_label_marker.calibrate(sm['liveCalibration'], sm.logMonoTime['liveCalibration'], dc.ecam.intrinsics,
                                    model_transform_extra, calib_done and sm.valid['liveCalibration'])

    if parked_pm is not None:
      now_ns = time.monotonic_ns()
      pause = pv5_parked_dashcam.recording_requested(sm, now_ns)
      if pause != parked_paused or (pause and now_ns >= parked_status_at):
        status = messaging.new_message('parkedDashcamState', valid=True)
        status.parkedDashcamState.inferencePaused = pause
        parked_pm.send('parkedDashcamState', status)
        parked_status_at = now_ns + 100_000_000
      if pause:
        parked_paused = True
        last_vipc_frame_id = meta_main.frame_id
        continue
      if parked_paused:
        parked_resume_capture_ns = meta_main.timestamp_sof
        reset_parked_history()
        prev_action = log.ModelDataV2.Action()
        publish_state = PublishState()
        frame_dropped_filter.x = 0.
        run_count = 0
        parked_paused = False

    traffic_convention = np.zeros(2, dtype=traffic_dtype)
    traffic_convention[int(is_rhd)] = 1

    vec_desire = np.zeros(ModelConstants.DESIRE_LEN, dtype=np.float32)
    if desire >= 0 and desire < ModelConstants.DESIRE_LEN:
      vec_desire[desire] = 1

    # tracked dropped frames
    vipc_dropped_frames = max(0, meta_main.frame_id - last_vipc_frame_id - 1)
    frames_dropped = frame_dropped_filter.update(min(vipc_dropped_frames, 10))
    if run_count < 10: # let frame drops warm up
      frame_dropped_filter.x = 0.
      frames_dropped = 0.
    run_count = run_count + 1

    frame_drop_ratio = frames_dropped / (1 + frames_dropped)
    prepare_only = vipc_dropped_frames > 0
    if prepare_only:
      cloudlog.error(f"camera dropped {vipc_dropped_frames} frames; advancing model history")

    bufs = {name: buf_extra if 'big' in name else buf_main for name in model.vision_input_names}
    transforms = {name: model_transform_extra if 'big' in name else model_transform_main for name in model.vision_input_names}
    frame_delay = DT_MDL # compensate for time passed since the frame was captured: current_time - timestamp_eof is 50ms on average
    action_delay = DT_MDL / 2 # middle of the interval between model output (current state) and next frame (expected state)
    lat_action_t = lat_delay_dynamic + frame_delay + action_delay
    if pv5_filter_supported:
      # Add the active controls filter once. Keep it out of the next frame's dynamic delay.
      lat_action_t += pv5_filter_delay(sm, time.monotonic_ns())
    long_action_t = long_delay + frame_delay + action_delay
    inputs: dict[str, np.ndarray] = {
      'desire_pulse': vec_desire,
      'traffic_convention': traffic_convention,
      'action_t': np.array([lat_action_t, long_action_t], dtype=np.float32),
    }

    live_model_id = model.live_model_id if live_handoff is not None else None
    inputs.update(nav_input.update(model, sm, v_ego, camera_frame=meta_main.frame_id, live_model_id=live_model_id))

    inference_started = time.monotonic()
    if lane_observer is not None:
      lane_client = getattr(model, 'client', None)
      camera_valid = (not prepare_only and live_calib_seen and sm.valid['liveCalibration'] and sm.alive['liveCalibration']
                      and sm['liveCalibration'].calStatus == log.LiveCalibrationData.Status.calibrated)
      model.lane_review_request = lane_observer.request(
        lane_client, meta_main.timestamp_sof, frame, camera_frame=meta_main.frame_id, enabled=xiaoge_enabled and camera_valid)
    if parallax_enabled:
      px_mode = params.get_int('CarrotCruiseMode')
      px_calibrated = use_extra_client and calib_done and not prepare_only
      if hasattr(model, 'parallax_input'):
        model.noo_motion = None
        if parallax.valid_input(1, sm, meta_main, meta_extra, px_calibrated, inference_started):
          model.noo_motion = (meta_main.frame_id, meta_main.timestamp_eof, parallax.motion_speed(sm['carState']),
                              sm['controlsState'].curvature)
        sample = parallax.request(px_mode, sm, meta_main, meta_extra, px_calibrated, inference_started)
        audio = px_sensors.read_audio(active=sample is not None, defer=getattr(model, 'active', False))
        model.parallax_input = None
        if sample is not None:
          model.parallax_input = partial(px_sensors.prepare, sample, buf_extra, dc.ecam.intrinsics, device_from_calib_euler, audio)
    mt1 = time.perf_counter()
    if diagnostics.enabled:
      camera_age_at_run_ms = (inference_started - meta_main.timestamp_eof * 1e-9) * 1000
      inference_cpu_start = time.thread_time()
    if live_handoff is not None:
      live_handoff.calibrated = (live_calib_seen and sm.valid['liveCalibration'] and sm.alive['liveCalibration']
                                 and sm['liveCalibration'].calStatus == log.LiveCalibrationData.Status.calibrated)
    try:
      model_output = model.run(bufs, transforms, inputs, prepare_only)
    except Exception as exc:
      if not params.get_bool("UsbGpuActive") or small_model is None:
        raise
      cloudlog.exception("eGPU model failed, falling back to internal GPU")
      queue_usbgpu_error_tmux(params, "runtime model execution failed")
      params.put_bool("UsbGpuActive", False)
      params.put_bool("UsbGpuNavModel", False)
      params.put_bool("UsbGpuStartupFailed", True)
      params.put_bool("UsbGpuLoading", False)
      usbgpu_startup_pending = False
      model = small_model
      live_handoff = None
      if internal_needs_reset:
        model.reset()
        internal_needs_reset = False
      if egpu_recovery is not None:
        try:
          egpu_recovery.failed(exc)
        except Exception:
          cloudlog.exception('eGPU recovery could not be armed')
          egpu_recovery = None
      else:
        log_event('retry_stopped', reason='background recovery unavailable', retry=False, active_model='internal')
      run_count = 0
      # The failed USB wait can outlive this camera buffer by a second. Receive
      # a fresh synchronized pair before running/publishing the internal model.
      # Account for the consumed failed frame; the next frame still performs
      # the ordinary dropped-frame catch-up when required.
      last_vipc_frame_id = meta_main.frame_id
      continue
    mt2 = time.perf_counter()
    if diagnostics.enabled:
      inference_cpu_ms = (time.thread_time() - inference_cpu_start) * 1000
    model_execution_time = mt2 - mt1
    inference_backend, inference_usbgpu = type(model).__name__, model.usbgpu

    if model_output is not None:
      shadow_payload = model_output.pop('_signal_shadow', None)
      if shadow_payload is not None:
        shadow_client, shadow_sample = shadow_payload
        shadow_client.submit(shadow_sample, meta_main.frame_id, meta_extra.frame_id, meta_main.timestamp_eof)
      modelv2_send = messaging.new_message('modelV2')
      drivingdata_send = messaging.new_message('drivingModelData')
      posenet_send = messaging.new_message('cameraOdometry')

      lat_smooth_seconds_dynamic, y_std_1s, lat_smooth_extra = get_lat_smooth_seconds_dynamic(
          model_output,
          lat_smooth_seconds,
        )
      if custom_lat_delay > 0.0:
        lat_delay_dynamic = custom_lat_delay + lat_smooth_seconds_dynamic
      else:
        lat_delay_dynamic = sm["liveDelay"].lateralDelay + lat_smooth_seconds_dynamic

      action = get_action_from_model(model_output, prev_action, lat_action_t, long_action_t, v_ego, lat_smooth_seconds_dynamic, vEgoStopping)
      if parallax_enabled:
        parallax.publish(model_output, action, px_mode, sm, meta_main, meta_extra, px_calibrated, inference_started)
        corrections = model_output.pop('_noo', None)
        if corrections is not None:
          apply_readout(action, corrections, modelv2_send.modelV2.nooReadout)
        if pv5_parallax_steering:
          now = time.monotonic()
          lane_assist.apply(action, model_output, sm, meta_main.frame_id,
                            DH.lane_change_state != log.LaneChangeState.off, now, enabled=lane_switch.update(now))
        if action.parallaxMode:
          scene = model_output.pop('_parallax_scene', None)
          modelv2_send.modelV2.parallaxHead = 'V4.2.14'
          if scene is not None:
            from openpilot.selfdrive.modeld.parallax.scene import publish_scene
            publish_scene(modelv2_send.modelV2, scene)
        else:
          model_output.pop('_parallax_scene', None)
      fill_model_msg(modelv2_send, model_output, action,
                     publish_state, meta_main.frame_id, meta_extra.frame_id, frame_id,
                     frame_drop_ratio, meta_main.timestamp_eof, model_execution_time, live_calib_seen,
                     pv5_lane_height=pv5_lane_height)

      exponents = model_output.pop('_daylight75_exponents', None)
      if exponents is not None:
        # For a single source the displayed feed follows its primary model crop.
        if main_wide_camera:
          modelv2_send.modelV2.daylightWideRoadExponent = exponents[0]
        else:
          modelv2_send.modelV2.daylightRoadExponent = exponents[0]
          if use_extra_client:
            modelv2_send.modelV2.daylightWideRoadExponent = exponents[1]

      desire_state = modelv2_send.modelV2.meta.desireState
      l_lane_change_prob = desire_state[log.Desire.laneChangeLeft]
      r_lane_change_prob = desire_state[log.Desire.laneChangeRight]
      lane_change_prob = l_lane_change_prob + r_lane_change_prob
      indicator_now = time.monotonic()
      indicator_valid = modelv2_send.valid and all(
        sm.valid[k] and sm.alive[k] and 0 <= indicator_now-sm.recv_time[k] < .35
        for k in ('carState', 'carControl'))
      pv5_lane_codes = (-1, -1) if pv5_lane_source else None
      if lane_observer is not None:
        if modelv2_send.valid and getattr(model, 'active', False) and model.client is lane_client:
          decision_ns = boot_time_ns()
          lane_observer.publish(modelv2_send.modelV2.meta, decision_ns, model_output.get('_pv5_color_review'), lane_threshold)
          pv5_lane_codes = lane_observer.lane_codes(decision_ns, lane_threshold)
        elif lane_observer.client is not None:
          lane_observer.reset()
      pv5_sensor_now = boot_time_ns() if pv5_lane_source and indicator_valid else 0
      DH.update(sm['carState'], modelv2_send.modelV2, sm['carControl'].latActive, lane_change_prob, sm['carrotMan'], sm['radarState'],
                indicator_valid=indicator_valid, indicator_curvature=sm['carControl'].actuators.curvature, pv5_lane_codes=pv5_lane_codes,
                pv5_sensors_valid=pv5_sensor_now > 0 and pv5_lane_change_sensors_valid(sm, pv5_sensor_now),
                pv5_bsd_valid=pv5_sensor_now > 0 and pv5_oem_bsd_valid(sm['carState'], pv5_sensor_now),
                pv5_atc_valid=pv5_lane_source and sm.valid['carrotMan'] and sm.alive['carrotMan']
                and 0 <= indicator_now - sm.recv_time['carrotMan'] < .35,
                pv5_completion_now_ns=modelv2_send.logMonoTime if pv5_lane_source and indicator_valid else 0)
      modelv2_send.modelV2.meta.laneChangeState = DH.lane_change_state
      modelv2_send.modelV2.meta.laneChangeDirection = DH.lane_change_direction
      modelv2_send.modelV2.meta.pv5AutoLaneChangeDoneMonoTime = DH.pv5_auto_lane_change_done_mono_time
      modelv2_send.modelV2.meta.pv5AutoLaneChangeDoneDirection = DH.pv5_auto_lane_change_done_direction
      modelv2_send.modelV2.meta.desireLog = DH.desireLog #carrot
      modelv2_send.modelV2.meta.laneChangeBlinkerHold = DH.blinker_hold_direction
      modelv2_send.modelV2.meta.leverTurn = DH.lever_turn
      modelv2_send.modelV2.meta.autoTurnSignal = DH.auto_turn_signal
      modelv2_send.modelV2.meta.autoTurnSignalLaneChange = DH.auto_turn_signal_lane_change
      modelv2_send.modelV2.meta.autoTurnSignalDirection = DH.auto_signal_direction
      modelv2_send.modelV2.meta.autoTurnSignalRequestId = DH.auto_signal_request_id
      modelv2_send.modelV2.meta.manualLaneIndicator = DH.boundary_indicator.request_direction
      modelv2_send.modelV2.meta.manualLaneIndicatorMonoTime = int(DH.boundary_indicator.request_time * 1e9)
      observation = DH.model_indicator.active
      modelv2_send.modelV2.meta.observedIndicator = observation.direction if observation else 0
      modelv2_send.modelV2.meta.observedIndicatorMonoTime = int(DH.model_indicator.request_time * 1e9)
      modelv2_send.modelV2.meta.observedIndicatorSource = DH.model_indicator.reason
      modelv2_send.modelV2.meta.indicatorIsolationMask = DH.boundary_indicator.blocked
      modelv2_send.modelV2.meta.indicatorJournalMonoTime = int(DH.indicator_journal_time * 1e9)
      preparation = DH.model_indicator.candidate
      if preparation and not (DH.model_path_indicator_enabled if preparation[1] == 'model_path' else DH.model_desire_indicator_enabled):
        preparation = None
      if DH.boundary_indicator_enabled and DH.boundary_indicator.episode:
        preparation = (DH.boundary_indicator.episode['direction'], 'manual')
      modelv2_send.modelV2.meta.indicatorPrepareDirection = preparation[0] if preparation and not observation else 0
      modelv2_send.modelV2.meta.indicatorPrepareSource = preparation[1] if preparation and not observation else ''
      if boundary_observer is not None:
        # Read-only experiment: independent of navigation freshness, no request/desire assignment.
        boundary_observer.observe(indicator_now, sm['carState'], modelv2_send.modelV2,
          enabled=DH.boundary_indicator_enabled,
          valid=modelv2_send.valid and sm.valid['carState'] and sm.alive['carState'] and
                0 <= indicator_now-sm.recv_time['carState'] < .35,
          busy=DH.lane_change_state in (log.LaneChangeState.laneChangeStarting, log.LaneChangeState.laneChangeFinishing),
          legacy_direction=DH.boundary_indicator.request_direction)

      drivingdata_send.drivingModelData.meta.laneChangeState = DH.lane_change_state
      drivingdata_send.drivingModelData.meta.laneChangeDirection = DH.lane_change_direction

      modelv2_send.modelV2.meta.laneWidthLeft = float(DH.left.lane_width)
      modelv2_send.modelV2.meta.laneWidthRight = float(DH.right.lane_width)
      modelv2_send.modelV2.meta.distanceToRoadEdgeLeft = float(DH.left.dist_to_edge)
      modelv2_send.modelV2.meta.distanceToRoadEdgeRight = float(DH.right.dist_to_edge)
      modelv2_send.modelV2.meta.desire = DH.desire
      modelv2_send.modelV2.meta.laneChangeProb = DH.lane_change_ll_prob
      # Retain the wire field for older log/replay readers; this limiter is retired.
      modelv2_send.modelV2.meta.modelTurnSpeed = 200.0
      modelv2_send.modelV2.meta.laneChangeWaitReason = DH.lane_change_wait_reason
      modelv2_send.modelV2.meta.laneChangeAvailableLeft = DH.lane_change_available_left
      modelv2_send.modelV2.meta.laneChangeAvailableRight = DH.lane_change_available_right
      mt3 = time.perf_counter()
      drivingdata_send.drivingModelData.modelExecutionTime = mt3 - mt1

      fill_driving_model_data(drivingdata_send, modelv2_send)
      # Slow PC inference can exceed locationd's rewind window. The simulator
      # pose represents current simulated motion, so timestamp it at publish.
      pose_timestamp_eof = time.monotonic_ns() if SIMULATION else meta_main.timestamp_eof
      fill_pose_msg(posenet_send, model_output, meta_main.frame_id, vipc_dropped_frames, pose_timestamp_eof, live_calib_seen)
      if parked_resume_capture_ns:
        posenet_send.cameraOdometry.parkedDashcamResumeMonoTime = parked_resume_capture_ns
      live_publication_valid = modelv2_send.valid and drivingdata_send.valid and posenet_send.valid
      if live_handoff is not None and not model.live_output_admissible(live_publication_valid):
        last_vipc_frame_id = meta_main.frame_id
        continue
      prev_action = action
      pm.send('modelV2', modelv2_send)
      pm.send('drivingModelData', drivingdata_send)
      pm.send('cameraOdometry', posenet_send)
      if live_handoff is not None:
        model.live_output_published(live_publication_valid)
      if (radar_label_marker is not None and model.wide_yolo_enabled
          and getattr(model, 'radar_label_marker', None) is radar_label_marker and model.active and modelv2_send.valid):
        radar_label_marker.publish(model.frame, (meta_extra.timestamp_sof + meta_extra.timestamp_eof) // 2)
      if usbgpu_startup_pending:
        # Clear only after all first-frame outputs are on the bus so selfdrived
        # cannot observe "ready" before modelV2 and its dependants can run.
        params.put_bool("UsbGpuLoading", False)
        usbgpu_startup_pending = False
        cloudlog.warning("eGPU first model output published; startup complete")
        log_event('live_output_resumed', frame_id=meta_main.frame_id, active_model='eGPU')
    last_vipc_frame_id = meta_main.frame_id
    if egpu_recovery is not None and model is small_model:
      try:
        # Observe actual publication and full post-camera work, not just a
        # successful GPU call. Recovery never supplies a substitute prediction.
        now = time.monotonic()
        healthy_output = (model_output is not None and modelv2_send.valid and
                          0 <= now - meta_main.timestamp_eof * 1e-9 < .15)
        egpu_recovery.observe(healthy_output, now - camera_ready, vipc_dropped_frames)
        recovered = egpu_recovery.tick(sm, params.get_bool('UsbGpuPresent'))
        if recovered is not None:
          model = recovered
          internal_needs_reset = True
          params.put_bool('UsbGpuStartupFailed', False)
          params.put_bool('UsbGpuNavModel', 'nav_map' in getattr(model, 'views', {}))
          params.put_bool('UsbGpuActive', True)
          params.put_bool('UsbGpuLoading', True)
          usbgpu_startup_pending = True
          run_count = 0
          cloudlog.warning('eGPU recovered; selected at the Jetlink transition gate')
      except Exception:
        cloudlog.exception('eGPU recovery disabled; retaining internal model')
        if egpu_recovery.task is not None:
          egpu_recovery.task.cancel.set()
        egpu_recovery = None
    if camera_gap.detailed:
      camera_gap.record(meta_main.frame_id, vipc_dropped_frames, inference_backend,
                        camera_wait=(camera_ready - loop_start) * 1000,
                        before_inference=(inference_started - camera_ready) * 1000,
                        inference=model_execution_time * 1000,
                        postprocess=(time.perf_counter() - mt2) * 1000,
                        loop=(time.monotonic() - loop_start) * 1000)
    else:
      camera_gap.record(meta_main.frame_id, vipc_dropped_frames, inference_backend)
    if diagnostics.enabled:
      diagnostics.record(
        context={'backend': inference_backend, 'usbgpu': inference_usbgpu, 'frame_id': meta_main.frame_id},
        camera_wait_ms=(camera_ready - loop_start) * 1000,
        camera_age_at_run_ms=camera_age_at_run_ms,
        inference_ms=model_execution_time * 1000, inference_thread_cpu_ms=inference_cpu_ms,
        postprocess_ms=(time.perf_counter() - mt2) * 1000,
        loop_ms=(time.monotonic() - loop_start) * 1000, thread_cpu_ms=(time.thread_time() - cpu_start) * 1000,
        dropped_frames=vipc_dropped_frames, published=int(model_output is not None),
        **(getattr(getattr(model, 'warp', None), 'stage_timings', {}) if getattr(model, 'active', False) else {}),
      )


if __name__ == "__main__":
  try:
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument('--demo', action='store_true', help='A boolean for demo mode.')
    args = parser.parse_args()
    main(demo=args.demo)
  except KeyboardInterrupt:
    cloudlog.warning("got SIGINT")
