"""Run the existing Carrot renderer using read-only USB-forwarded cereal data."""
import base64
import json
import os
from pathlib import Path
import sys
import time
import types

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'openpilot/selfdrive/carrot/cluster'))
from hud_protocol import offroad_park_display, read_snapshot, snapshot_event_bytes, SERVICES
from hud_stop import age_stop_packet
from cluster_config import CLUSTER_SCREEN_MODE_NAV_DRIVE, CLUSTER_SCREEN_MODE_PARAM, CLUSTER_SCREEN_MODE_PV5_AR
from openpilot.common.performance_diagnostics import ENABLED as PERF_DIAGNOSTICS

AR_SETTING = base64.b64encode(str(CLUSTER_SCREEN_MODE_PV5_AR).encode()).decode()
NAV_DRIVE_SETTING = base64.b64encode(str(CLUSTER_SCREEN_MODE_NAV_DRIVE).encode()).decode()


def require_usb_display(scan, expected):
  product = scan(expected)
  if product is None:
    raise RuntimeError('Jetson USB display disappeared before opening; retrying')
  return product


def wait_for_usb_display(scan, expected, sleep=time.sleep):
  announced = False
  while scan(expected) is None:
    if not announced:
      print('Waiting for Jetson USB display', flush=True)
      announced = True
    sleep(1.)


def dashboard_ready():
  # Leave panel ownership with the independent detailed boot diagnostic until
  # actual vehicle telemetry arrives. Cached preferences never prove a link.
  snapshot = read_snapshot()
  if offroad_park_display(snapshot, time.monotonic()):
    return True
  return bool(snapshot and snapshot[1].get('alive', {}).get('carState')
              and snapshot[1].get('valid', {}).get('carState')
              and snapshot[1].get('events', {}).get('carState'))


class DisplayParams:
  """Only this renderer sees this adapter; no vehicle Params can be written."""
  def __init__(self, *args, **kwargs):
    self.next_read = 0.
    self.values = {}

  def get(self, key, *args, **kwargs):
    # This adapter exists only inside the Jetson renderer. The saved switch
    # controls the vehicle's USB panel, not a panel attached to this host.
    if key == 'ClusterHud':
      return b'1'
    now = time.monotonic()
    if now >= self.next_read:
      record = read_snapshot()
      # Missing telemetry is not an ignition-off command. Keep the last
      # settings until a fresh C4 snapshot explicitly changes them; SubMaster
      # still invalidates all vehicle data immediately on snapshot loss.
      if record is not None:
        self.values = record[1]['params']
      self.next_read = now + .1
    value = self.values.get(key)
    return base64.b64decode(value) if value is not None else None

  def get_bool(self, key, *args, **kwargs):
    return self.get(key) in (b'1', b'True')

  def external_compute_label(self):
    snapshot = read_snapshot()
    label = snapshot[1].get('external_compute_label', '') if snapshot else ''
    return label if label in ('jetSON', 'MAC', 'Jetlink') else ''

  def get_int(self, key, *args, **kwargs):
    try:
      return int(self.get(key) or 0)
    except ValueError:
      return 0

  def get_float(self, key, *args, **kwargs):
    try:
      return float(self.get(key) or 0)
    except ValueError:
      return 0.

  def put_bool_nonblocking(self, key, value):
    if key == 'ClusterHudConnected':
      Path('/dev/shm/carrot-jetlink-hud-connected').write_text(str(bool(value)))


def select_display_kernels(snapshot):
  # The HUD process is independent of the inference server. Only use its own
  # hash-pinned packaged library, and only on a fresh native publisher snapshot.
  renderer = sys.modules.get('cluster_renderer')
  select = getattr(renderer, 'set_pv5_display_rust', None)
  if select is not None:
    select(snapshot is not None and snapshot[1].get('pv5_display_rust') is True
           and 0 <= time.monotonic() - snapshot[0] <= .3)


class RemoteSubMaster:
  def __init__(self, services):
    from openpilot.cereal import log
    self.log = log
    self.services = services
    self.data = {}
    self.updated = dict.fromkeys(services, False)
    self.valid = dict.fromkeys(services, False)
    self.alive = dict.fromkeys(services, False)
    self.recv_time = dict.fromkeys(services, 0.)
    self.logMonoTime = dict.fromkeys(services, 0)
    self.generations = {}
    self.last_received = 0.
    self.source_monotonic_offset_ns = 0
    self.source_can_offset_ns = None
    self.hud_radar_refs = ()
    self.hud_role_wait_ns = 0
    self._navi_hud_times = {}
    self.carrot_navi_local_clock = False
    self.label_radar = None
    if 'liveTracks' in services and os.environ.get('PV5_RADAR_LABELS') == '1':
      from hud_track_classes import HUD_RADAR
      self.label_radar = HUD_RADAR
    self.steering_warning = 0
    self._stop_motion = None
    for name in services:
      self.data[name] = log.Event.new_message(**{name: {}}) if name != 'liveTracks' else log.Event.new_message(liveTracks={})

  def __getitem__(self, key):
    return getattr(self.data[key], key)

  def stop_motion(self, now):
    if self._stop_motion is None:
      return None
    received, wire = self._stop_motion
    aged = age_stop_packet(wire, now - received)
    return (aged[1], aged[3]) if aged is not None else None

  def update(self, timeout=0):
    self.updated = dict.fromkeys(self.services, False)
    snapshot = read_snapshot()
    select_display_kernels(snapshot)
    if snapshot is None:
      self.source_can_offset_ns = None
      self.hud_radar_refs = ()
      self.hud_role_wait_ns = 0
      self.valid = dict.fromkeys(self.services, False)
      self.alive = dict.fromkeys(self.services, False)
      self.steering_warning = 0
      self._stop_motion = None
      return
    received, value = snapshot
    warning = value.get('steering_warning')
    self.steering_warning = warning if type(warning) is int and warning in (1, 2, 3) and 0 <= time.monotonic() - received <= 0.3 else 0
    if received == self.last_received:
      return
    self.last_received = received
    self._stop_motion = received, value.get('pv5_stop_motion')
    shift = received - value['sent']
    # Embedded carState timestamps still use the comma's monotonic clock.
    self.source_monotonic_offset_ns = -round(shift * 1e9)
    can_offset = value.get('source_can_offset_ns')
    self.source_can_offset_ns = can_offset if type(can_offset) is int and can_offset >= 0 else None
    from openpilot.common.hud_radar_identity import parsed_history
    self.hud_radar_refs = parsed_history(value.get('hud_radar_refs', ()))
    role_wait = value.get('hud_role_wait_ns', 0)
    self.hud_role_wait_ns = role_wait if type(role_wait) is int and role_wait >= 0 else 0
    nav_drive = value.get('params', {}).get(CLUSTER_SCREEN_MODE_PARAM) in (NAV_DRIVE_SETTING, AR_SETTING)
    for name in self.services:
      if name not in SERVICES:
        continue
      self.valid[name] = bool(value['valid'].get(name, False))
      self.alive[name] = bool(value['alive'].get(name, False))
      self.recv_time[name] = received + (value['received'].get(name, 0.) - value['sent'])
      mono = value['mono'].get(name, 0)
      if name not in value['events'] and (
          name == 'carrotNavi' or (name in ('modelV2', 'navInstructionCarrot', 'navRoute')
                                     and mono != self.generations.get(name))):
        self.valid[name] = False
        continue
      self.logMonoTime[name] = int(mono + shift * 1e9)
      navi_mode_changed = name == 'carrotNavi' and nav_drive != self.carrot_navi_local_clock
      if name not in value['events'] or (mono == self.generations.get(name) and not navi_mode_changed):
        continue
      raw = snapshot_event_bytes(value, name)
      with self.log.Event.from_bytes(raw) as reader:
        if reader.which() != name:
          raise ValueError('display service identity mismatch')
        self.data[name] = reader.as_builder()
      if name == 'carrotNavi':
        self._rebase_navi_hud_times(self.data[name].carrotNavi, round(value['sent'] * 1e9), nav_drive)
        self.carrot_navi_local_clock = nav_drive
      if name == 'liveTracks' and self.label_radar is not None:
        self.label_radar.observe(self.data[name])
      self.generations[name] = mono
      self.updated[name] = True

  def _rebase_navi_hud_times(self, navi, source_sent_ns, nav_drive):
    previous = self._navi_hud_times
    self._navi_hud_times = {}
    if not navi.connected:
      return
    # Lane and traffic HUDs both use local freshness timestamps. Keep the
    # traffic timestamp stable across screen changes that reuse the same item.
    items = (navi.laneCurrent, *navi.laneAhead, navi.navigationStatus, navi.trafficSignal)
    if nav_drive:
      items += (navi.vehicle, navi.guidanceCurrent, navi.guidanceNext, navi.speed, navi.crossroad, navi.route)
    for item in items:
      meta = item.meta
      if not meta.present:
        continue
      source_ns = meta.receivedMonoTimeNanos
      key = (navi.sessionId, source_ns)
      # New cereal publications can carry the same source record. Freeze its
      # local timestamp so relay timing changes cannot extend its lifetime.
      local_ns = previous.get(key, source_ns - self.source_monotonic_offset_ns)
      if not 0 < source_ns <= source_sent_ns or local_ns <= 0:
        meta.present = False
        continue
      meta.receivedMonoTimeNanos = local_ns
      self._navi_hud_times[key] = local_ns


def main():
  from hud_quality import NAMES
  from hud_rate import PARAM, RATES, selection, FrameRate
  from hud_quality import CpuJpegError, codec_options
  import hud_quality
  override = None
  if '--jetson-quality-profile' in sys.argv:
    index = sys.argv.index('--jetson-quality-profile')
    if index + 1 >= len(sys.argv) or sys.argv[index + 1] not in NAMES:
      raise SystemExit('Unknown Jetson HUD quality profile')
    override = NAMES.index(sys.argv[index + 1])
    del sys.argv[index:index + 2]
  if '--help' not in sys.argv:
    from boot_update import wait_for_runtime
    wait_for_runtime()
    from radar_label_runtime import configure_installed
    configure_installed()
  if '--help' not in sys.argv:
    settings = DisplayParams()
    while not (settings.get_int('ClusterHud') == 1 and
               (settings.get_bool('IsOnroad') or settings.get_int('ClusterHudDebug') >= 1
                or offroad_park_display(read_snapshot(), time.monotonic()))):
      time.sleep(.2)
  from openpilot.cereal import log
  params_module = types.ModuleType('openpilot.common.params')
  params_module.Params = DisplayParams
  sys.modules[params_module.__name__] = params_module
  messaging = types.ModuleType('openpilot.cereal.messaging')
  messaging.SubMaster = RemoteSubMaster
  from hud_navi import RemoteMediaSocket, MediaPump, map_requested
  def sub_sock(service, **kwargs):
    if service != 'carrotNaviMedia':
      raise ValueError(f'unsupported display subscription: {service}')
    return RemoteMediaSocket()
  messaging.sub_sock = sub_sock
  messaging.drain_sock = lambda sock: sock.drain()
  def from_bytes(data, schema=log.Event):
    with schema.from_bytes(data) as reader:
      return reader.as_builder()
  messaging.log_from_bytes = from_bytes
  sys.modules[messaging.__name__] = messaging
  from hud_signal import install as install_signal_display
  remote_signals = install_signal_display(read_snapshot)
  from blink_display import Remote
  from openpilot.common import indicator_display
  indicator_display.current = Remote(read_snapshot, time.monotonic).read
  import cluster_live_camera
  from hud_camera import RemoteRoadCamera
  cluster_live_camera.LiveRoadCamera = RemoteRoadCamera
  import cluster_system_monitor
  import hud_runtime_stats  # Preserve the actual Jetson sampler for PV5 display.
  from hud_stats import VehicleSystemStats, VehicleCpuOverlay, VehicleNetworkAddress
  cluster_system_monitor.SystemStatsSampler = VehicleSystemStats
  cluster_system_monitor.ClusterProcessCoreUsageSampler = VehicleCpuOverlay
  cluster_system_monitor.NetworkAddressProvider = VehicleNetworkAddress
  import cluster_navi_source
  display_metrics = {}
  from openpilot.selfdrive.navigation import preview as nav_preview
  from hud_nav_map import RemoteNavPreview
  remote_nav_preview = RemoteNavPreview(read_snapshot, nav_preview.PREVIEW_PATH)
  nav_preview.preview_fresh = remote_nav_preview.fresh
  BaseNaviSource = cluster_navi_source.NaviIpcMediaSource
  class RemoteNaviSource:
    def __init__(self, *args, **kwargs):
      self.source = BaseNaviSource(*args, **kwargs)
      self.source._socket.on_map_reconnect = self.source.clear_map
      self.pump = MediaPump(self.source)

    def update(self, navi_live):
      dashboard = self.pump.update(navi_live)
      frame = next((f for f in dashboard.media if f.key == 'render:map_main' and f.present), None)
      if PERF_DIAGNOSTICS:
        display_metrics['map'] = {'sequence': frame.sequence if frame else None,
                                  'width': frame.width if frame else None,
                                  'height': frame.height if frame else None,
                                  'age_ms': dashboard.map_frame_age_ms,
                                  'stalled': dashboard.map_stream_stalled,
                                  'decode_drops': self.source._h264_worker.dropped_requests,
                                  'received': dashboard.received_count}
      return dashboard

    def close(self):
      self.pump.close()
  cluster_navi_source.NaviIpcMediaSource = RemoteNaviSource
  vehicle_stats = VehicleSystemStats()
  import main as cluster
  class RemoteOutputGate(cluster.ClusterHudOutputGateParamReader):
    def parked_display_allowed(self):
      return offroad_park_display(read_snapshot(), time.monotonic())

  cluster.ClusterHudOutputGateParamReader = RemoteOutputGate
  class RemoteLiveSource(cluster.OpenpilotLiveSource):
    def __init__(self, *args, **kwargs):
      super().__init__(*args, **kwargs)
      # Reuse this display's decoded model history. Do not open a second subscriber.
      from weakref import ref
      HealthRenderer.ar_source = ref(self.sm)

    def set_navi_map_layout(self, screen_mode, camera_mode):
      source = self._carrot_navi_media
      cp = self.sm['carParams'] if self.sm.valid.get('carParams') else None
      pv5 = cp is not None and cp.carFingerprint == 'KIA_PV5' and not cp.notCar
      layout = (pv5, screen_mode, camera_mode)
      if source is not None and layout != getattr(self, '_navi_map_layout', None):
        self._navi_map_layout = layout
        requested = map_requested(screen_mode, camera_mode) if pv5 else None
        source.pump.set_map_requested(requested)
        display_metrics['map_requested'] = requested

  cluster.OpenpilotLiveSource = RemoteLiveSource
  from hud_health import HealthRenderer
  cluster.ClusterUiRenderer = HealthRenderer
  if (Path(__file__).resolve().parents[2] / 'STEERING_LAB').is_file():
    try:
      from tools.jetlink.study.lab.turn_readout import label
    except ImportError:
      pass
    else:
      class LabHealthRenderer(HealthRenderer):
        @staticmethod
        def turn_lab_label():
          snapshot = read_snapshot()
          return label() if snapshot is not None and 'studyEntry3' in snapshot[1] else ""

      cluster.ClusterUiRenderer = LabHealthRenderer
  if '--help' not in sys.argv:
    scan = cluster.find_supported_usb_product
    wait_for_usb_display(scan, cluster.product_id_for_hud_mode(1))
    # The common PC renderer falls back to an invisible window if the USB
    # panel is absent. A headless Jetson must wait/retry, including the race
    # where it disappears between the preflight scan and opening the device.
    cluster.find_supported_usb_product = lambda expected: require_usb_display(scan, expected)
  class Display(cluster.TuringUsbDisplay):
    next_status = 0.

    def encode_jpeg(self, *args, **kwargs):
      try:
        if self.jpeg_encoder == 'turbojpeg':
          from hud_cpu_jpeg import Encoder
          if getattr(self, '_cpu_jpeg', None) is None:
            self._cpu_jpeg = Encoder()
          return self._cpu_jpeg.encode(*args, quality=self.jpeg_quality, **kwargs)
        return super().encode_jpeg(*args, **kwargs)
      except (ImportError, OSError, RuntimeError, AttributeError, ValueError, TypeError) as exc:
        raise CpuJpegError('CPU JPEG encoder unavailable or failed') from exc

    def close(self):
      try:
        super().close()
      finally:
        self._cpu_jpeg = None

    def send_jpeg(self, *args, **kwargs):
      result = super().send_jpeg(*args, **kwargs)
      self.publish_status()
      return result

    def send_h264_chunk(self, *args, **kwargs):
      result = super().send_h264_chunk(*args, **kwargs)
      self.publish_status()
      return result

    def publish_status(self):
      now = time.monotonic()
      if PERF_DIAGNOSTICS:
        if getattr(self, '_output_rate', None) is None:
          self._output_rate = FrameRate()
        self._output_rate.frame(now)
      if now >= self.next_status:
        path = Path('/dev/shm/carrot-jetlink-hud-status.json')
        tmp = path.with_suffix('.tmp')
        if PERF_DIAGNOSTICS:
          stats = vehicle_stats.sample()
          remote_nav_preview.fresh()
          display_metrics['nav_model_map'] = remote_nav_preview.status
          signal_color, signal_held, signal_online = remote_signals.status()
          display_metrics['signal_display'] = {'enabled': remote_signals.enabled, 'color': signal_color,
                                               'held': signal_held, 'online': signal_online}
        quality = {}
        if PERF_DIAGNOSTICS:
          quality = dict(self_quality())
          quality['output_fps'] = self._output_rate.sample(now)
          try:
            with Path('/dev/shm/carrot-jetlink-hud-rate.json').open('rb') as source:
              transfer = json.loads(source.read(257))
            if 0 <= now - transfer['updated'] < 3:
              quality['usb_fps'] = transfer['fps']
          except (OSError, ValueError, KeyError, TypeError):
            pass
          snapshot = read_snapshot()
          if snapshot is not None:
            quality['source_fps'] = snapshot[1].get('hud_source_fps')
        status = {'updated': now}
        video = sys.modules.get('hud_ar_stream')
        if video is not None and (demand := video.receiver_status(now)):
          status['pv5_ar_hevc'] = demand
        if display_metrics.get('map_requested') is not None:
          status['map_requested'] = display_metrics['map_requested']
        if PERF_DIAGNOSTICS:
          status.update(display_metrics, quality=quality,
                        vehicle_network_address=VehicleNetworkAddress().address(),
                        vehicle_cpu=stats.cpu_core_percents, vehicle_memory_percent=stats.memory_used_percent)
        tmp.write_text(json.dumps(status))
        os.replace(tmp, path)
        self.next_status = now + 1
  cluster.TuringUsbDisplay = Display
  # Live production uses pinned CPU TurboJPEG Q92. Legacy codec overrides are
  # confined to the explicit, separately gated private bench entry point.
  settings, extra_args = DisplayParams(), sys.argv[1:]
  class QualityWatch:
    def read(self):
      target = selection(settings.get_int(PARAM))
      # Packet freshness is a DATA state, not an encoder/USB lifecycle change.
      # HealthRenderer clears stale values and draws the waiting strip in place.
      # Reopening here turns any telemetry gap into brightness-off -> boot screen
      # -> USB initialization, and can repeat even while inference is healthy.
      return int(override is None and target != requested)
  # Reuse the renderer's clean, main-loop exit instead of throwing from a USB
  # sender thread. This adapter is private to the host and does not change the
  # comma's ClusterHudEncoder behavior. A zero sentinel means unchanged.
  cluster.ClusterHudEncoderParamReader = QualityWatch
  def self_quality():
    from hud_runtime_stats import quality_status
    return quality_status()
  from display_owner import panel_owner
  base = [__file__, '--input', 'live', '--output', 'usb', '--fps', '10', '--cluster-hud-mode', '1',
          '--cluster-hud-encoder', '0']
  requested = 0
  while True:
    if '--help' not in sys.argv:
      while not dashboard_ready():
        time.sleep(.2)
    target = selection(settings.get_int(PARAM)) if override is None else override
    # Q92/FPS are display preferences, applied onroad at startup and on change.
    # Reopen only HUD resources; no model session or update permission changes.
    requested = target
    effective, error = requested, ''
    codec = 6 if override is None else requested
    while True:
      hud_quality.RUN_PROFILE = (requested, effective, error)
      hud_quality.RUN_FPS = override is None
      hud_runtime_stats.QUALITY_STATUS = {}
      fps = RATES[effective] if override is None else 10
      sys.argv = [*base, *codec_options(NAMES[codec]), *extra_args]
      if override is None:
        if codec == 6:
          sys.argv += ['--usb-async']
        sys.argv += ['--fps', str(fps)]
      try:
        if '--help' in sys.argv:
          cluster.main()
        else:
          with panel_owner(hud=True):
            select_display_kernels(read_snapshot())
            cluster.main(exit_on_error=False)
        if QualityWatch().read():
          break  # Recreate only the display; finally paths close all buffers.
        return
      except (CpuJpegError, RuntimeError) as exc:
        if not isinstance(exc, CpuJpegError) and not isinstance(exc.__cause__, CpuJpegError):
          raise
        if codec == 0:
          raise
        codec = 0
        effective, error = 0, 'CPU JPEG unavailable; using baseline H.264'
        print(error, flush=True)


if __name__ == '__main__':
  main()
