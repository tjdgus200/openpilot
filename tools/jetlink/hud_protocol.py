"""Read-only display snapshots over a negotiated Jetlink extension."""
import base64
import ctypes
import json
import math
import os
from pathlib import Path
import re
import secrets
import struct
import socket
import subprocess
import sys
import time
from hud_rate import PARAM as FPS_PARAM, rate, selection, RATES, FrameRate

# Optional native acceleration. The default path remains Python unless the
# shared loader explicitly enables a compatible PV5 Rust ABI.
try:
  from openpilot.common.pv5_fast import bind as _pv5_bind
  _DISPLAY_B64_ENCODE = _pv5_bind('pv5_display_b64_encode', ctypes.c_ssize_t,
    ctypes.c_char_p, ctypes.c_size_t, ctypes.c_void_p, ctypes.c_size_t)
except (ImportError, AttributeError, OSError, TypeError):
  _DISPLAY_B64_ENCODE = None


def _native_bytes(function, value, capacity):
  if function is None:
    return None
  output = ctypes.create_string_buffer(capacity) if capacity else None
  result = function(value if value else None, len(value),
                    ctypes.addressof(output) if output is not None else None, capacity)
  if result < 0 or result > capacity:
    return None
  return output.raw[:result] if output is not None else b''


def _b64encode(value):
  value = bytes(value)
  native = _native_bytes(_DISPLAY_B64_ENCODE, value, ((len(value) + 2) // 3) * 4)
  return native if native is not None else base64.b64encode(value)


from openpilot.common import pv5_parked_dashcam
from openpilot.common.pv5_bsd_display import EARLY_MAX_AGE_NS, SIDE_MAX_AGE_NS, remaining_ns as bsd_remaining_ns, side_observation
from openpilot.common.pv5_lane_departure_alert import (
  OEM_LDW_BSD_CRITICAL_ALERT, OEM_LDW_MAX_AGE_NS, oem_ldw_bsd_critical_fresh,
)
from openpilot.common.performance_diagnostics import ENABLED as PERF_DIAGNOSTICS

HUD_MESSAGE = 0x4000
HUD_CAPABILITY = 'carrot_hud_v1'
MAX_HUD_BYTES = 512 * 1024
HUD_SNAPSHOT_LIMIT = 96 * 1024
HUD_PACKET = Path('/dev/shm/carrot-jetlink-hud.packet')
HEADER = struct.Struct('<d')
PUBLISHER_RATE = struct.Struct('<4sB')
RATE_MAGIC = b'HFPS'
ROAD_STREAM_FIELDS = (b'"pv5_ar_hevc":', b'"pv5_ar_wide_hevc":')
ROAD_SESSION_VALUE = re.compile(rb'\s*([1-9][0-9]{0,9})\s*(?=[,}])')
PARKED_BRIGHTNESS_PARAM = 'Pv5ParkedHudBrightness'
AUTO_BRIGHTNESS_FALLBACK = 80  # Matches the existing USB HUD fallback.
LDW_MAX_AGE_NS = 300_000_000
SERVICES = ('carState', 'carParams', 'modelV2', 'radarState', 'liveTracks', 'longitudinalPlan',
            'lateralPlan', 'controlsState', 'selfdriveState', 'carControl', 'carOutput', 'deviceState',
            'roadCameraState', 'cameraOdometry', 'liveCalibration', 'livePose', 'drivingModelData',
            'liveDelay', 'liveParameters', 'liveTorqueParameters', 'navInstruction', 'navInstructionCarrot',
            'navRoute', 'carrotMan', 'carrotNavi', 'wideRoadCameraState')
PARK_TELEMETRY_SERVICES = ('carState', 'carParams', 'selfdriveState', 'deviceState')
HUD_TRACK_ROLE_MODES = ('OA==', 'MTA=', 'MTE=')  # Stored settings for displayed modes 8, 10 and 11.
PARAMS = ('ClusterHud', 'ClusterHudDebug', 'JetsonHudFps', 'JetsonInputFusion', 'ClusterHudBrightness', 'ClusterHudOrientation',
          'ClusterHudMirror', 'ClusterHudTheme', 'ClusterHudRadarInfo', 'ClusterHudRadarDisplay',
          'ClusterHudRadarSourceColor', 'ClusterHudCameraViewMode', 'ClusterHudPanelLayout',
          'ClusterHudScreenMode', 'ClusterHudNavDriveScale', 'JetsonYoloEnabled', 'ShowPlotMode', 'LanguageSetting', 'IsMetric', 'ShowDateTime',
          'IsOnroad', 'CarParams', 'CalibrationParams', 'CustomSteerRatio', 'SteerActuatorDelay',
          'LateralAccelerationFactor', 'UsbGpuActive')


def carrot_display_status(snapshot, now):
  """0 = regular driving mode, 1 = waiting, 2 = active, 3 = steering applied."""
  if snapshot is None:
    return 0
  try:
    received, record = snapshot
    code = record.get('pv5_carrot')
    if type(code) is not int or code not in (1, 2, 3):
      return 0
    age = now - received
    if not 0 <= age < .3:
      return 0
    sent = record['sent']
    for key in ('carState', 'carControl', 'controlsState'):
      # Count age on the comma before transmission and residence on the HUD.
      # A stale or partial control snapshot must never show applied steering.
      if not (record['valid'].get(key) is True and record['alive'].get(key) is True
              and record['events'].get(key)
              and 0 <= sent - record['received'][key] < .3 - age
              and 0 <= sent - record['mono'][key] * 1e-9 < .3 - age):
        return 0 if key == 'carState' else 1
    return code
  except (KeyError, TypeError, ValueError, OverflowError, AttributeError):
    return 0


def battery_parked(sm, now):
  """Attest fresh PV5 motion in the sender's clock domain."""
  cp = sm['carParams']
  if sm.valid.get('carParams') is not True:
    return None
  if cp.carFingerprint != 'KIA_PV5' or cp.notCar:
    return False
  if sm.valid.get('carState') is not True or sm.alive.get('carState') is not True:
    return None
  seen = sm.recv_time.get('carState', 0.)
  source_ns = sm.logMonoTime.get('carState', 0)
  if not (seen > 0 and source_ns > 0
          and 0 <= now - seen <= .3 and 0 <= now - source_ns / 1e9 <= .3):
    return None
  cs = sm['carState']
  gear = str(cs.gearShifter)
  if not cs.canValid or cs.canTimeout or gear == 'unknown':
    return None
  # Wheel/fusion noise is nonzero even during a stationary PV5 charge.
  return (gear == 'park' and cs.standstill
          and abs(cs.vEgo) <= .1 and abs(cs.vEgoRaw) <= .1)


class Publisher:
  """Keep cereal decoding, JSON and preview work outside the USB owner's GIL."""
  def __init__(self, navi=False, nav_map=False, rate_control=False, map_demand=False, *, offroad_park=False, parked_only=False):
    import os
    from hud_recovery import ExitedChild
    self.path = Path(f'/dev/shm/carrot-jetlink-display-{os.getpid()}-{secrets.token_hex(8)}.packet')
    self.last_sent = 0.
    self.road_socket = None
    self.road_active = False
    self._road_stream = self._idle_road_pending = None
    self.target_fps = 10
    self.rate_control = rate_control
    self.nav_map = nav_map
    self.park_telemetry_only = False
    self.park_offroad_packet = False
    self.snapshot_child = None
    self.media_socket = self.media_process = None
    self.offroad_park = offroad_park
    self.parked_only = parked_only
    self.navi = navi
    self.map_demand = map_demand
    self.set_media_paused(False)
    self.snapshot_child = ExitedChild(self._start_snapshot, self._clear_snapshot)

  def set_media_paused(self, paused):
    from hud_recovery import stop_child
    if paused:
      self._set_road_stream(None)
      process, source = self.media_process, self.media_socket
      self.media_process = self.media_socket = None
      if source is not None:
        source.close()
      stop_child(process)
    elif self.navi and self.media_process is None:
      source, child = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
      try:
        source.setblocking(False)
        self.media_process = subprocess.Popen(['chrt', '--other', '0', sys.executable,
          str(Path(__file__).with_name('hud_navi.py')), str(child.fileno()),
          *(['--map-demand'] if self.map_demand else [])], pass_fds=(child.fileno(),),
          stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL)
        self.media_socket = source
      except BaseException:
        source.close()
        raise
      finally:
        child.close()

  @property
  def process(self):
    child = getattr(self, 'snapshot_child', None)
    return child.process if child is not None else None

  def _clear_snapshot(self):
    self.path.unlink(missing_ok=True)
    self.path.with_suffix('.tmp').unlink(missing_ok=True)

  def _start_snapshot(self):
    args = ['chrt', '--other', '0', sys.executable, str(Path(__file__).with_name('hud_publisher.py')), str(self.path),
            *(['--offroad-park'] if self.offroad_park else []), *(['--parked-only'] if self.parked_only else []),
            *(['--nav-map'] if self.nav_map else []), *(['--rate-control'] if self.rate_control else [])]
    if self.nav_map and self.navi and self.offroad_park and not self.parked_only:
      # A separate, bounded, nonblocking queue: video may not evict map
      # fragments or share backpressure with the HUD status snapshot.
      source = None
      try:
        source, child = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        with child:
          source.setblocking(False)
          process = subprocess.Popen([*args, '--road-fd', str(child.fileno())], pass_fds=(child.fileno(),),
                                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL)
      except OSError:
        if source is not None:
          source.close()
      else:
        previous, self.road_socket = self.road_socket, source
        if previous is not None:
          previous.close()
        return process
    return subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL)

  def _set_road_stream(self, stream):
    previous = getattr(self, '_road_stream', None)
    if (stream is None or previous is None or previous[0] is not stream[0]
        or previous[1:] != stream[1:]):
      self._idle_road_pending = None
    self._road_stream = stream
    self.road_active = stream is not None

  def _road_snapshot_stream(self, body):
    source = getattr(self, 'road_socket', None)
    if source is None or self.park_telemetry_only or self.park_offroad_packet:
      return None
    for field in ROAD_STREAM_FIELDS:
      pos = body.find(field)
      if pos != -1:
        match = ROAD_SESSION_VALUE.match(body, pos + len(field))
        if match is not None and (session := int(match[1])) < 2**31:
          return source, field, session
    return None

  def defer_road_packet(self, packet):
    stream = self._road_stream
    if stream is not None and stream[0] is self.road_socket:
      self._idle_road_pending = packet

  def road_packet(self):
    from hud_navi import CHUNK, HEADER as FRAGMENT, ROAD_PREFIX
    source = self.road_socket
    stream = getattr(self, '_road_stream', None)
    if (source is None or stream is None or stream[0] is not source
        or self.park_telemetry_only or getattr(self, 'park_offroad_packet', False) or self.media_socket is None
        or not 0 <= time.monotonic() - self.last_sent < .3):
      self._set_road_stream(None)
      return None
    packet = getattr(self, '_idle_road_pending', None)
    self._idle_road_pending = None
    try:
      if packet is None:
        packet = source.recv(CHUNK + FRAGMENT.size)
      if not packet:
        self._set_road_stream(None)
      elif len(packet) > FRAGMENT.size:
        epoch, captured, _, _ = FRAGMENT.unpack_from(packet)
        if epoch == ROAD_PREFIX | stream[2] and 0 <= time.monotonic_ns() - captured < 300_000_000:
          return packet
    except BlockingIOError:
      pass
    except OSError:
      self._set_road_stream(None)
    return None

  def _snapshot_unavailable(self):
    self._set_road_stream(None)
    child = getattr(self, 'snapshot_child', None)
    if child is not None:
      child.request_if_exited()

  def media_packet(self):
    if self.media_socket is not None and not getattr(self, 'park_telemetry_only', False):
      from hud_navi import CHUNK, HEADER as MEDIA_HEADER
      try:
        return self.media_socket.recv(CHUNK + MEDIA_HEADER.size)
      except BlockingIOError:
        pass
    return None

  def packet(self):
    try:
      with self.path.open('rb') as f:
        stamp, = HEADER.unpack(f.read(HEADER.size))
        if stamp == self.last_sent or not 0 <= time.monotonic() - stamp < .3:
          if not 0 <= time.monotonic() - stamp < .3:
            self._snapshot_unavailable()
          return None
        body = f.read(96 * 1024 + PUBLISHER_RATE.size + 1)
      if not 0 < len(body) <= 96 * 1024 + PUBLISHER_RATE.size:
        self._set_road_stream(None)
        return None
      if body.startswith(RATE_MAGIC):
        if len(body) <= PUBLISHER_RATE.size:
          self._set_road_stream(None)
          return None
        _, fps = PUBLISHER_RATE.unpack_from(body)
        self.target_fps = rate(fps) if getattr(self, 'rate_control', False) else 10
        body = body[PUBLISHER_RATE.size:]
      if len(body) > 96 * 1024:
        self._set_road_stream(None)
        return None
      self.last_sent = stamp
      child = getattr(self, 'snapshot_child', None)
      if child is not None:
        child.healthy()
      self.park_telemetry_only = b'"park_telemetry_only":' in body
      self.park_offroad_packet = b'"pv5_park_offroad_ns":' in body
      self._set_road_stream(self._road_snapshot_stream(body))
      if (b'"pv5_side_object":' in body or b'"pv5_early_bsd_ns":' in body or b'"pv5_ldw":' in body
          or b'"pv5_ldw_critical_ns":' in body or b'"parked_brightness":' in body
          or b'"parked_screen_off_ns":' in body or b'"hud_role_wait_ns":' in body
          or b'"can_regen_limits":' in body or b'"pv5_stop_motion":' in body or self.park_telemetry_only):
        return age_warning_packet(body, time.monotonic())
      return body
    except (OSError, struct.error):
      self._snapshot_unavailable()
      return None

  def close(self):
    if self.snapshot_child is not None:
      self.snapshot_child.closed.set()
    try:
      self.set_media_paused(True)
    finally:
      if self.snapshot_child is not None:
        self.snapshot_child.close()
      if getattr(self, 'road_socket', None) is not None:
        self.road_socket.close()
        self.road_socket = None
      self._clear_snapshot()


class SnapshotBuilder:
  def __init__(self, nav_map=False, rate_control=False, *, offroad_park=False, parked_only=False):
    from openpilot.cereal import messaging
    from openpilot.common.params import Params
    self.offroad_park, self.parked_only = offroad_park, parked_only
    self.road_sender = self.road_socket = None
    self.road_displayed = False
    self.radar_input = None
    if parked_only:
      services = [*PARK_TELEMETRY_SERVICES, 'carControl', 'managerState']
    else:
      from hud_radar_source import HudRadarSource, radar_socket_errors
      try:
        self.radar_input = HudRadarSource(messaging)
      except radar_socket_errors(messaging):
        pass
      services = [name for name in SERVICES if name != 'radarState' or self.radar_input is None]
      services.extend(('driverMonitoringState', 'parkedDashcamState', 'managerState'))
    self.sm = messaging.SubMaster(services)
    self.params = Params()
    self.cached = {}
    self.settings = {}
    self.steering_car_params = None
    self.parked_brightness_percent = 0
    self.parked_screen_off_enabled = False
    self.parked_screen_timeout = None
    self.next_params = self.next_send = 0.
    self.target_fps, self.requested_fps = 10, 10
    self.rate_control = rate_control
    self.host_release = None
    release_file = Path(__file__).resolve().parents[2] / 'openpilot/selfdrive/modeld/jetlink/host_release.json'
    from openpilot.common.jetson_model import selected_release
    self.host_release = selected_release(release_file)
    self.camera = None
    self.camera_retry_at = 0.
    self.camera_preview_requested = True
    from hud_nav_map import NavPreviewPublisher
    self.nav_map = NavPreviewPublisher() if nav_map else None
    from openpilot.selfdrive.carrot.cluster.cluster_system_monitor import NetworkAddressProvider
    self.network = None if parked_only else NetworkAddressProvider()
    self.battery = None
    self.battery_retry_at = 0.0
    self.radar_context = None
    self.receive_radar = None

  def select_radar_context(self, cp, enabled=True):
    if getattr(self, 'radar_context', None) is not None:
      self.radar_context.close()
      self.radar_context = None
    if (enabled and cp is not None and not cp.notCar and cp.carFingerprint == 'KIA_PV5'
        and os.environ.get('PV5_RADAR_LABELS', '1') == '1'):
      try:
        from openpilot.common.pv5_radar_label_context import RadarContext
        self.radar_context = RadarContext(self.receive_radar)
        # Closing an MSGQ subscriber does not reclaim its shared reader slot.
        # Keep one reader for the publisher lifetime, even across YOLO toggles.
        self.receive_radar = self.radar_context.receive_radar
      except (ImportError, OSError):
        pass

  def close(self):
    radar_input = getattr(self, 'radar_input', None)
    if radar_input is not None:
      radar_input.close()
    if getattr(self, 'route_traffic', None) is not None:
      self.route_traffic.close()
    if getattr(self, 'road_sender', None) is not None:
      self.update_road(time.monotonic())
    if getattr(self, 'road_socket', None) is not None:
      self.road_socket.close()
      self.road_socket = None
    if self.battery is not None:
      self.battery.close()
    if getattr(self, 'radar_context', None) is not None:
      self.radar_context.close()
      self.radar_context = None
    self.receive_radar = None
    if self.camera is not None:
      self.camera.close()
    if self.network is not None:
      self.network.close()

  def update_road(self, now, status_snapshot=None):
    self.road_displayed = False
    sender = getattr(self, 'road_sender', None)
    if (status_snapshot is not None and getattr(self, 'road_socket', None) is not None
        and self.settings.get('Pv5ArHighQuality') == 'MQ=='):
      try:
        from openpilot.common.jetlink_status import fresh_value
        from hud_ar_stream import RoadSender, eligible
        if eligible(self.sm, self.settings, now):
          wide = self.settings.get('Pv5ArWideCamera') == 'MQ=='
          if sender is not None and sender.wide != wide:
            sender.close()
            self.road_sender = sender = None
          if sender is None:
            self.road_sender = sender = RoadSender(self.road_socket, wide=wide)
          self.road_displayed = sender.update(fresh_value(status_snapshot[0], now), now)
          return sender.session
      except Exception:
        pass  # Keep the normal low resolution stream on every optional-path failure.
    if sender is not None:
      sender.close()
      self.road_sender = None
    return None

  def camera_previews(self, status_snapshot=None):
    from openpilot.common.jetlink_status import LINK_STATUS, _fresh, fresh_value, host_label
    now = time.monotonic()
    link = _fresh(LINK_STATUS, now) if status_snapshot is None else fresh_value(status_snapshot[0], now)
    try:
      host_display = (host_label(link.get('peer')) == 'jetSON' and
                      0 <= now - float(link['telemetry_updated']) < 3 and
                      link['telemetry'].get('carrot_hud_connected') is True)
    except (KeyError, TypeError, ValueError):
      host_display = False
    enabled = (self.camera_preview_requested and not getattr(self, 'road_displayed', False)
               and (host_display or self.params.get_int('ClusterHud') == 1) and
               (self.params.get_bool('IsOnroad') or self.params.get_int('ClusterHudDebug') >= 1))
    try:
      if self.camera is not None and (not enabled or getattr(self.camera, 'closed', False)):
        if self.camera.close() is False:
          return {}  # Keep ownership while termination/cleanup is unconfirmed.
        self.camera = None
      if not enabled or now < getattr(self, 'camera_retry_at', 0.):
        return {}
      if self.camera is None:
        from hud_camera import CameraPublisher
        self.camera = CameraPublisher()
      return self.camera.latest
    except Exception:
      # This optional panel must not stop vehicle/status snapshot publication.
      # CameraPublisher handles exited-child backoff; imports/other failures are
      # also limited here, within the existing low-priority snapshot cadence.
      self.camera_retry_at = now + 2.
      return {}

  def configure_stop_motion(self, now):
    from hud_stop import StopMotion, stop_state
    if not hasattr(self, 'stop_motion'):
      self.stop_motion = StopMotion()
    self.stop_motion.configure(stop_state(self.sm, time.monotonic()), now)
    self.battery.stop_motion = self.stop_motion

  def add_stop_motion(self, record):
    stop_motion = getattr(self, 'stop_motion', None)
    if stop_motion is not None:
      wire = stop_motion.packet(record['sent'])
      if wire is not None:
        record['pv5_stop_motion'] = wire

  def battery_snapshot(self, now):
    try:
      from openpilot.selfdrive.carrot.cluster.cluster_config import (
        CLUSTER_SCREEN_MODE_BATTERY, CLUSTER_SCREEN_MODE_DEBUG_GRAPH, CLUSTER_SCREEN_MODE_NAVI,
        CLUSTER_SCREEN_MODE_PARAM, CLUSTER_SCREEN_MODE_PV5_AR, normalize_cluster_screen_mode,
      )
      mode = normalize_cluster_screen_mode(self.params.get(CLUSTER_SCREEN_MODE_PARAM))
      cp = self.sm['carParams']
      vehicle = cp.carFingerprint
      live_pv5 = (vehicle == 'KIA_PV5' and getattr(cp, 'notCar', True) is False
                  and getattr(self.sm, 'valid', {}).get('carParams') is True)
      details = (mode == CLUSTER_SCREEN_MODE_BATTERY or
                 mode == CLUSTER_SCREEN_MODE_PV5_AR and live_pv5)
      if details and vehicle == 'KIA_PV5' and getattr(cp, 'notCar', True) is False and not live_pv5:
        # A temporary loss of vehicle identity must not switch the display
        # to the auxiliary temperature readings or carry a previous CAN sweep.
        if self.battery is not None and self.battery.vehicle is not None:
          self.battery.close(keep_can=True)
        if getattr(self, 'stop_motion', None) is not None:
          self.stop_motion.configure(None, now)
        return {'version': 1, 'sampled_at': now, 'status': 'waiting', 'fields': {}}
      power_only = live_pv5 and mode not in (CLUSTER_SCREEN_MODE_DEBUG_GRAPH, CLUSTER_SCREEN_MODE_NAVI) and not details
      if not (details or power_only):
        if getattr(self, 'stop_motion', None) is not None:
          if self.sm.valid.get('carParams') and not live_pv5:
            self.stop_motion.reset()
          else:
            self.stop_motion.configure(None, now)
        if self.battery is not None and self.battery.vehicle is not None:
          # Pause decoding; MSGQ cannot reclaim a reader slot on each toggle.
          self.battery.close(keep_can=True)
        return None
      if now < self.battery_retry_at:
        return {'version': 1, 'sampled_at': now, 'status': 'waiting', 'fields': {}} if details else None
      if self.battery is None:
        from hud_battery import BatteryPublisher
        self.battery = BatteryPublisher()
      if live_pv5:
        self.configure_stop_motion(now)
      elif getattr(self, 'stop_motion', None) is not None:
        self.stop_motion.reset()
      if power_only:
        return self.battery.live_power(now, clock=time.monotonic)
      return self.battery.update(vehicle, True, now, clock=time.monotonic, receive_cells=live_pv5)
    except Exception:
      # Optional battery telemetry must not expire the other HUD services.
      # Retry slowly without forwarding exception text or CAN payloads.
      if self.battery is not None:
        self.battery.close(keep_can=True)
      if getattr(self, 'stop_motion', None) is not None:
        self.stop_motion.configure(None, now)
      self.battery_retry_at = now + 5.0
      return {'version': 1, 'sampled_at': now, 'status': 'waiting', 'fields': {}}

  def parked_telemetry_packet(self, now, boot_now, *, offroad=False):
    if self.camera is not None and self.camera.close() is not False:
      self.camera = None
    self.parked_screen_timeout = None
    self.target_fps = 10
    self.next_send = now + .1
    battery = {'version': 1, 'sampled_at': now, 'status': 'waiting', 'fields': {}}
    if now >= self.battery_retry_at:
      try:
        if self.battery is None:
          from hud_battery import BatteryPublisher
          self.battery = BatteryPublisher()
        if not offroad:
          self.configure_stop_motion(now)
        elif getattr(self, 'stop_motion', None) is not None:
          self.stop_motion.reset()
        battery = self.battery.parked_can(now, clock=time.monotonic)
      except Exception:
        if self.battery is not None:
          self.battery.close(keep_can=True)
        if getattr(self, 'stop_motion', None) is not None:
          self.stop_motion.configure(None, now)
        self.battery_retry_at = now + 5.
    sent = time.monotonic()
    if self.battery is not None:
      battery = self.battery.prepare_for_send(battery, sent)
    fields = ('deviceState',) if offroad else PARK_TELEMETRY_SERVICES
    record = {'version': 1, 'sent': sent, 'events': {k: self.cached[k] for k in fields if k in self.cached},
              'params': {**self.settings, FPS_PARAM: 'MA=='},
              'received': {k: self.sm.recv_time[k] for k in fields},
              'mono': {k: self.sm.logMonoTime[k] for k in fields},
              'valid': {k: self.sm.valid[k] for k in fields},
              'alive': {k: self.sm.alive[k] for k in fields},
              'battery_hud': {**battery, 'parked': True}, 'park_telemetry_only': True}
    if offroad:
      # Hardwared owns Park. No stale vehicle event or synthesized onroad bit
      # is required on the host. Send the remaining source lifetime only.
      remaining = self.sm.logMonoTime['deviceState'] + pv5_parked_dashcam.OFFROAD_PARK_LEASE_NS - round(sent * 1e9)
      if not 0 < remaining <= pv5_parked_dashcam.OFFROAD_PARK_LEASE_NS:
        return None
      # The deviceState attestation can precede the next Params refresh.
      record['params']['IsOnroad'] = 'MA=='
      record['pv5_park_offroad_ns'] = remaining
      return encode_snapshot(record)
    self.add_stop_motion(record)
    oldest = min(self.sm.logMonoTime[k] for k in ('carState', 'carControl', 'selfdriveState'))
    remaining = pv5_parked_dashcam.FRESH_NS - (round(sent * 1e9) - oldest)
    if 0 < remaining <= pv5_parked_dashcam.FRESH_NS and pv5_parked_dashcam.quiet_park_notice(self.sm['selfdriveState']):
      record['parked_screen_off_ns'] = boot_now + remaining
    return encode_snapshot(record)


  def charging_display(self, source_now):
    from openpilot.common.pv5_charge_display import can_charge_active, charge_display_parked

    return (
      charge_display_parked(self.sm, source_now, getattr(self, 'steering_car_params', None))
      and can_charge_active(self.sm['carState'], source_now)
    )

  def charging_auto_brightness(self, sent, source_now):
    from openpilot.selfdrive.carrot.cluster.cluster_config import normalize_cluster_brightness_percent

    # Explicit manual brightness still goes through the renderer. When auto
    # can see the wide camera, it already computes brightness independently.
    setting = base64.b64decode(self.settings.get('ClusterHudBrightness', 'MA=='))
    if normalize_cluster_brightness_percent(setting) != 0:
      return None
    if (self.snapshot_source_fresh('wideRoadCameraState', sent, source_now, .25)
        and math.isfinite(self.sm['wideRoadCameraState'].exposureValPercent)):
      return None
    if not self.snapshot_source_fresh('deviceState', sent, source_now, 1.) or not self.sm['deviceState'].started:
      return None
    # Deployed renderers otherwise use the physical comma backlight here.
    oldest = min(self.sm.logMonoTime[name] for name in ('carState', 'carControl', 'selfdriveState'))
    remaining = (pv5_parked_dashcam.FRESH_NS - (source_now - oldest)) / 1e9
    if remaining > 0:
      return [AUTO_BRIGHTNESS_FALLBACK, remaining]

  def snapshot_source_fresh(self, name, sent, source_now, lifetime):
    seen = self.sm.recv_time.get(name, 0.)
    source = self.sm.logMonoTime.get(name, 0)
    return (self.sm.alive.get(name) and self.sm.valid.get(name) and seen > 0 and source > 0
            and 0 <= sent - seen < lifetime and 0 <= source_now - source < lifetime * 1e9)

  def carrot_status(self, sent, source_now):
    # The stock Jetson HUD schema predates Parallax. Resolve the label here,
    # using the same subscribed messages and rules as the local cluster.
    if not self.sm.valid.get('carParams') or not self.snapshot_source_fresh('carState', sent, source_now, .3):
      return 0
    cp = self.sm['carParams']
    if getattr(cp, 'notCar', True) or getattr(cp, 'carFingerprint', '') != 'KIA_PV5':
      return 0
    from openpilot.selfdrive.carrot.cruise_display import ACTIVE, carrot_cruise_color, carrot_cruise_label
    color = carrot_cruise_color(self.sm)
    if color is None:
      return 0
    if color != ACTIVE or not (self.snapshot_source_fresh('carControl', sent, source_now, .3)
                               and self.snapshot_source_fresh('controlsState', sent, source_now, .3)):
      return 1
    return 3 if carrot_cruise_label(self.sm) == 'Carrot+' else 2

  def parked_brightness(self, sent, *, charging_source_now=None):
    if charging_source_now is not None:
      if str(self.sm['selfdriveState'].alertStatus) == 'critical':
        return None
      return self.charging_auto_brightness(sent, charging_source_now)
    percent = getattr(self, 'parked_brightness_percent', 0)
    if not percent:
      return None
    cp = self.steering_car_params
    now_ns = round(sent * 1e9)
    if (cp is None or not pv5_parked_dashcam.supported_for(cp)
        or not pv5_parked_dashcam.monitoring_pause_allowed(self.sm, now_ns)
        or str(self.sm['selfdriveState'].alertStatus) == 'critical'):
      return None
    oldest = min(self.sm.logMonoTime[name] for name in
                 ('carState', 'carControl', 'selfdriveState', 'parkedDashcamState'))
    # Only the remaining source lifetime travels, since the host clock is independent.
    remaining = (pv5_parked_dashcam.FRESH_NS - (now_ns - oldest)) / 1e9
    return [percent, remaining]

  def parked_screen_off_deadline(self, sent, boot_now):
    from openpilot.common.pv5_charge_display import stationary_park

    # The monitored publishers stamp Python messages in CLOCK_MONOTONIC.
    # Use BOOTTIME separately to detect a broken session across suspend.
    source_now = round(sent * 1e9)
    remaining = 0
    if self.parked_screen_timeout is None:
      self.parked_screen_timeout = pv5_parked_dashcam.ParkedScreenTimeout()
    cp = self.steering_car_params
    if (self.parked_screen_off_enabled and cp is not None and pv5_parked_dashcam.supported_for(cp)
        and self.snapshot_source_fresh('deviceState', sent, source_now, 1.) and self.sm['deviceState'].started
        and pv5_parked_dashcam.monitoring_pause_allowed(self.sm, source_now)
        and stationary_park(self.sm['carState'])):
      state = self.sm['selfdriveState']
      oldest = min(self.sm.logMonoTime[name] for name in
                   ('carState', 'carControl', 'selfdriveState', 'parkedDashcamState'))
      if str(state.alertStatus) != 'critical' and str(state.alertSize) == 'none':
        remaining = pv5_parked_dashcam.FRESH_NS - (source_now - oldest)
    if self.parked_screen_timeout.update(boot_now, remaining):
      return boot_now + remaining

  def side_object(self, sent, boot_ns):
    if not (self.sm.valid.get('carParams') and self.sm.valid.get('carState') and getattr(self.sm['carState'], 'pv5SideObjectMask', 0)):
      return None
    cp = self.sm['carParams']
    if cp.carFingerprint != 'KIA_PV5' or cp.notCar or not self.snapshot_source_fresh('carState', sent, round(sent * 1e9), .15):
      return None
    return side_observation(self.sm['carState'], boot_ns)

  def early_bsd(self, sent):
    if not (self.sm.valid.get('carState') and self.sm.alive.get('carState') and self.sm.valid.get('carParams')):
      return None
    cp = self.sm['carParams']
    if cp.carFingerprint != 'KIA_PV5' or cp.notCar:
      return None
    remaining = bsd_remaining_ns(self.sm['carState'], self.sm.logMonoTime.get('carState', 0), round(sent * 1e9))
    return remaining if any(remaining) else None

  def lane_departure(self, sent):
    if not (self.sm.valid.get('carState') and self.sm.alive.get('carState') and self.sm.valid.get('carParams')):
      return None
    cp = self.sm['carParams']
    if cp.carFingerprint != 'KIA_PV5' or cp.notCar:
      return None
    cs = self.sm['carState']
    left = getattr(cs, 'pv5OemLaneDepartureLeft', False) is True
    right = getattr(cs, 'pv5OemLaneDepartureRight', False) is True
    if not (left or right) or not cs.canValid or cs.canTimeout:
      return None
    received = self.sm.recv_time.get('carState', 0.)
    source_ns = self.sm.logMonoTime.get('carState', 0)
    if not (0 < received <= sent and 0 < source_ns <= round(sent * 1e9)):
      return None
    age_ns = round(sent * 1e9) - min(source_ns, round(received * 1e9))
    if age_ns < LDW_MAX_AGE_NS:
      return int(left) | (int(right) << 1), LDW_MAX_AGE_NS - age_ns

  def lane_departure_critical(self, sent):
    service = 'selfdriveState'
    if not (self.sm.valid.get(service) is True and self.sm.alive.get(service) is True):
      return 0
    received = self.sm.recv_time.get(service, 0.)
    if not 0 < received <= sent:
      return 0
    now_ns = round(sent * 1e9)
    state = self.sm[service]
    if (state.alertType != OEM_LDW_BSD_CRITICAL_ALERT or str(state.alertStatus) != 'critical'
        or str(state.alertSize) != 'full' or not oem_ldw_bsd_critical_fresh(self.sm, now_ns)):
      return 0
    # The producer's absolute deadline remains on comma's clock. Budget the
    # source receipt too so a queued envelope cannot extend the warning.
    receive_age_ns = now_ns - round(received * 1e9)
    return max(0, min(state.pv5OemLdwBsdUntil - now_ns, OEM_LDW_MAX_AGE_NS - receive_age_ns))

  def packet(self):
    from openpilot.cereal import log
    from openpilot.common.jetlink_status import badge, read_status
    from openpilot.common.pv5_charge_display import charge_source_now_ns
    now = time.monotonic()
    if now < self.next_send:
      return None
    self.sm.update(0)
    source_now = time.monotonic_ns()
    offroad = getattr(self, 'offroad_park', False) and pv5_parked_dashcam.offroad_park_requested(self.sm, source_now)
    deep_park = offroad or pv5_parked_dashcam.telemetry_only_requested(self.sm, source_now)
    if getattr(self, 'parked_only', False) and not deep_park:
      self.next_send = now + .1
      return None
    was_deep_park = getattr(self, 'was_deep_park', False)
    radar_input = getattr(self, 'radar_input', None)
    if radar_input is not None:
      known_mode = self.settings.get('ClusterHudScreenMode') in HUD_TRACK_ROLE_MODES
      radar_input.update(self.sm, time.monotonic(), record=known_mode and not deep_park)
    for name in PARK_TELEMETRY_SERVICES if deep_park else SERVICES:
      if self.sm.updated[name]:
        event = log.Event.new_message(logMonoTime=self.sm.logMonoTime[name], valid=self.sm.valid[name])
        setattr(event, name, self.sm[name])
        if (deep_park and name == 'selfdriveState' and event.selfdriveState.alertType == 'dashcamMode/permanent'
            and pv5_parked_dashcam.quiet_park_notice(event.selfdriveState)):
          # Existing Jetson receivers ignore the sleep lease under visible
          # alerts. Hide only the normal recording label in this HUD copy.
          event.selfdriveState.alertSize = 'none'
        self.cached[name] = _b64encode(event.to_bytes()).decode('ascii')
    if now >= self.next_params or deep_park != was_deep_park:
      previous_car_params = self.settings.get('CarParams')
      previous_yolo_enabled = self.settings.get('JetsonYoloEnabled') != 'MA=='
      self.settings = {}
      for key in PARAMS:
        try:
          value = self.params.get(key)
          if value is not None:
            if isinstance(value, bool):
              value = b'1' if value else b'0'
            self.settings[key] = base64.b64encode(value if isinstance(value, bytes) else str(value).encode()).decode()
        except Exception:
          pass
      try:
        percent = self.params.get(PARKED_BRIGHTNESS_PARAM)
      except Exception:
        percent = None
      self.parked_brightness_percent = percent if type(percent) is int and 1 <= percent <= 100 else 0
      try:
        self.parked_screen_off_enabled = self.params.get(pv5_parked_dashcam.SCREEN_OFF_PARAM) is True
      except Exception:
        self.parked_screen_off_enabled = False
      if not self.parked_screen_off_enabled:
        self.parked_screen_timeout = None
      car_params = self.settings.get('CarParams')
      if car_params != previous_car_params:
        self.steering_car_params = None
        if car_params:
          from capnp import KjException
          from openpilot.cereal import car
          try:
            with car.CarParams.from_bytes(base64.b64decode(car_params)) as cp:
              self.steering_car_params = cp.as_builder()
          except (KjException, ValueError):
            pass
      from openpilot.selfdrive.carrot.cluster.cluster_config import (
        CLUSTER_CAMERA_VIEW_MODE_PARAM, CLUSTER_SCREEN_MODE_DEBUG_GRAPH, CLUSTER_SCREEN_MODE_NAVI, CLUSTER_SCREEN_MODE_NAV_DRIVE,
        CLUSTER_SCREEN_MODE_PARAM, CLUSTER_SCREEN_MODE_PV5_AR, cluster_camera_view_is_road_camera, normalize_cluster_screen_mode,
      )
      screen = normalize_cluster_screen_mode(base64.b64decode(self.settings.get(CLUSTER_SCREEN_MODE_PARAM, '')))
      cp = getattr(self, 'steering_car_params', None)
      if screen == CLUSTER_SCREEN_MODE_PV5_AR:
        live_cp = self.sm['carParams']
        self.camera_preview_requested = (self.sm.valid.get('carParams') is True and
                                         live_cp.carFingerprint == 'KIA_PV5' and not live_cp.notCar)
        if self.camera_preview_requested:
          for option in ('Pv5ArWideCamera', 'Pv5ArHighQuality'):
            if option == 'Pv5ArHighQuality' and getattr(self, 'road_socket', None) is None:
              continue
            try:
              if self.params.get_bool(option) is True:
                self.settings[option] = 'MQ=='
            except (KeyError, TypeError, ValueError, RuntimeError, OSError, AttributeError):
              pass
      else:
        self.camera_preview_requested = screen != CLUSTER_SCREEN_MODE_NAV_DRIVE
      if self.camera_preview_requested and cp is not None and cp.carFingerprint == 'KIA_PV5' and not cp.notCar:
        # Layout 8 and the other camera-capable layouts retain their saved background.
        view = base64.b64decode(self.settings.get(CLUSTER_CAMERA_VIEW_MODE_PARAM, ''))
        self.camera_preview_requested = ((screen == CLUSTER_SCREEN_MODE_PV5_AR or cluster_camera_view_is_road_camera(view)) and
                                         screen not in (CLUSTER_SCREEN_MODE_DEBUG_GRAPH, CLUSTER_SCREEN_MODE_NAVI))
      yolo_enabled = self.settings.get('JetsonYoloEnabled') != 'MA=='
      if not deep_park and (car_params != previous_car_params or yolo_enabled != previous_yolo_enabled or was_deep_park):
        self.select_radar_context(self.steering_car_params, yolo_enabled)
      self.next_params = now + 1
      try:
        self.requested_fps = RATES[selection(base64.b64decode(self.settings.get(FPS_PARAM, 'MA==')))]
      except (ValueError, TypeError):
        self.requested_fps = 10
    mode = self.settings.get('ClusterHudScreenMode')
    nav_drive = not deep_park and (mode == 'MTA=' or (mode == 'MTE=' and self.sm.valid.get('carParams')
                                 and self.sm['carParams'].carFingerprint == 'KIA_PV5' and not self.sm['carParams'].notCar))
    if not nav_drive and getattr(self, 'route_traffic', None) is not None:
      self.route_traffic.close()
      self.route_traffic = None
    if deep_park:
      if getattr(self, 'road_sender', None) is not None:
        self.update_road(now)
      if not was_deep_park:
        self.select_radar_context(None, False)
        self.cached = {k: self.cached[k] for k in PARK_TELEMETRY_SERVICES if k in self.cached}
      self.was_deep_park = True
      if offroad:
        return self.parked_telemetry_packet(now, charge_source_now_ns(), offroad=True)
      return self.parked_telemetry_packet(now, charge_source_now_ns())
    self.was_deep_park = False
    # Display cadence follows the saved selection onroad too, including
    # startup/reconnect in Drive. It does not require or validate vehicle data;
    # the USB owner's model-first idle budget still limits actual transmissions.
    self.target_fps = getattr(self, 'requested_fps', 10) if getattr(self, 'rate_control', False) else 10
    self.settings[FPS_PARAM] = base64.b64encode(str(RATES.index(self.target_fps)).encode()).decode()
    period = 1. / self.target_fps
    self.next_send = now + period
    status_snapshot = read_status()
    device_badge = badge(status_snapshot)
    # SubMaster timestamps carState inside update(), after the cadence check.
    # Using the earlier timestamp would reject a freshly received Drive state.
    road_session = self.update_road(time.monotonic(), status_snapshot) if getattr(self, 'road_socket', None) is not None else None
    record = {'version': 1, 'sent': now, 'events': self.cached, 'params': self.settings,
              **({'jetson_release': self.host_release} if self.host_release is not None else {}),
              'vehicle_network_address': self.network.address(),
              'external_compute_label': device_badge[0] if device_badge and device_badge[1] == 'active' else '',
              'received': self.sm.recv_time, 'mono': self.sm.logMonoTime,
              'valid': self.sm.valid, 'alive': self.sm.alive, 'cameras': self.camera_previews(status_snapshot)}
    wide_ar = self.settings.get('Pv5ArWideCamera') == 'MQ=='
    if wide_ar:
      # The JPEG worker already samples both lenses. Leave its cache untouched.
      cameras = record['cameras']
      record['cameras'] = {'wide': cameras['wide']} if 'wide' in cameras else {}
    if road_session is not None:
      # Older HUDs must not acknowledge or draw a wide stream as a road frame.
      record['pv5_ar_wide_hevc' if wide_ar else 'pv5_ar_hevc'] = road_session
    if _DISPLAY_B64_ENCODE is not None:
      record['pv5_display_rust'] = True
    if PERF_DIAGNOSTICS:
      if not hasattr(self, 'source_rate'):
        self.source_rate = FrameRate()
      self.source_rate.frame(now)
      record['hud_source_fps'] = self.source_rate.sample(now)
    if nav_drive:
      from openpilot.selfdrive.carrot.cluster.cluster_nav_traffic import RouteTrafficReceiver
      if getattr(self, 'route_traffic', None) is None:
        self.route_traffic = RouteTrafficReceiver()
      nav = self.sm['carrotNavi']
      active = (self.sm.valid.get('carrotNavi') and self.sm.alive.get('carrotNavi') and nav.connected
                and nav.navigationStatus.meta.present and nav.navigationStatus.guidanceActive and not nav.navigationStatus.offRoute)
      traffic = self.route_traffic.poll(nav.sessionId if active else '', now)
      if traffic is not None:
        record['nav_drive_traffic'] = traffic
    from hud_signal import signal_packet
    record['signal_display'] = signal_packet(now)
    from openpilot.common.indicator_display import current
    record['indicator_display'] = current()
    if self.nav_map is not None:
      preview = self.nav_map.packet(self.settings.get('ClusterHudScreenMode') == 'Nw==')
      if preview is not None:
        record['nav_map_preview'] = preview
    battery = self.battery_snapshot(now)
    # SubMaster stamps arrivals inside update(), after the cadence timestamp
    # above. Seal the snapshot after sampling/building so fresh services never
    # look future-dated, and slow optional work still counts toward their age.
    record['sent'] = time.monotonic()
    self.add_stop_motion(record)
    status = self.carrot_status(record['sent'], round(record['sent'] * 1e9))
    if status:
      record['pv5_carrot'] = status
    if battery is not None:
      if self.battery is not None:
        battery = self.battery.prepare_for_send(battery, record['sent'])
      parked = battery_parked(self.sm, record['sent'])
      record['battery_hud'] = battery if parked is None else {**battery, 'parked': parked}
    source_now = charge_source_now_ns()
    if self.settings.get('ClusterHudScreenMode') in HUD_TRACK_ROLE_MODES:
      sent_ns = round(record['sent'] * 1e9)
      record['hud_role_wait_ns'] = 0
      if radar_input is not None and self.sm.valid.get('radarState') and self.sm.alive.get('radarState'):
        refs = radar_input.history.packet(sent_ns, self.sm.logMonoTime['radarState'])
        if refs:
          record['hud_radar_refs'] = refs
      if (self.snapshot_source_fresh('carState', record['sent'], sent_ns, .25)
          and getattr(self.sm['carState'], 'pv5OemBlindspotValid', False)):
        record['source_can_offset_ns'] = max(0, source_now - sent_ns)
    elif radar_input is not None:
      radar_input.history.clear()
    charging_source_now = source_now if self.charging_display(source_now) else None
    parked_brightness = self.parked_brightness(record['sent'], charging_source_now=charging_source_now)
    if parked_brightness is not None:
      record['parked_brightness'] = parked_brightness
    if getattr(self, 'parked_screen_off_enabled', False):
      screen_off_deadline = self.parked_screen_off_deadline(record['sent'], source_now)
      if screen_off_deadline is not None:
        record['parked_screen_off_ns'] = screen_off_deadline
    # Only the advisory crosses the link, never the driver-monitoring event.
    if self.settings.get('IsOnroad') == 'MQ==':
      from openpilot.common.hud_driving_feedback import pv5_steering_warning
      record['steering_warning'] = pv5_steering_warning(self.sm, record['sent'], cp=getattr(self, 'steering_car_params', None))
    from input_fusion import gate, selection as fusion_selection, PARAM as FUSION_PARAM
    try:
      requested = base64.b64decode(self.settings.get(FUSION_PARAM, 'MQ=='))
    except (ValueError, TypeError):
      requested = None
    record['input_fusion'] = {'mode': fusion_selection(requested), 'parked': gate(self.sm, record['sent']),
                              'hud_fps': self.target_fps}
    if getattr(self, 'radar_context', None) is not None:
      try:
        marker = self.radar_context.sample()
        if marker is not None:
          record['radar_labels'] = marker
      except (AttributeError, ImportError, KeyError, ValueError, TypeError, OSError):
        pass
    side = self.side_object(record['sent'], source_now)
    if side is not None:
      record['pv5_side_object'] = side
    early_bsd = self.early_bsd(record['sent'])
    if early_bsd is not None:
      record['pv5_early_bsd_ns'] = early_bsd
    lane_departure = self.lane_departure(record['sent'])
    if lane_departure is not None:
      record['pv5_ldw'] = lane_departure
    critical_ldw = self.lane_departure_critical(record['sent'])
    if critical_ldw:
      record['pv5_ldw_critical_ns'] = critical_ldw
    return encode_snapshot(record)

def age_warning_packet(body, now):
  # The model-first transport may wait for idle time after the snapshot was
  # built. Charge that wait before sending, without altering older packet data.
  try:
    record = json.loads(body)
    age_ns = round((now - record['sent']) * 1e9)
  except (ValueError, TypeError, KeyError, OverflowError):
    return body
  if 'pv5_stop_motion' in record:
    from hud_stop import age_stop_packet
    stop_motion = age_stop_packet(record.pop('pv5_stop_motion'), age_ns / 1e9)
    if stop_motion is not None:
      record['pv5_stop_motion'] = stop_motion
  if 'hud_role_wait_ns' in record:
    record['hud_role_wait_ns'] = max(0, age_ns)
  remaining = record.pop('pv5_early_bsd_ns', None)
  if age_ns >= 0 and isinstance(remaining, list) and len(remaining) == 2:
    left = tuple(value - age_ns if type(value) is int and age_ns < value <= EARLY_MAX_AGE_NS else 0 for value in remaining)
    if any(left):
      record['pv5_early_bsd_ns'] = left
  hint = record.pop('pv5_side_object', None)
  if isinstance(hint, list) and len(hint) == 2:
    mask, ttl = hint
    if type(mask) is int and mask in (1, 2, 3) and type(ttl) is int and 0 <= age_ns < ttl <= SIDE_MAX_AGE_NS:
      record['pv5_side_object'] = (mask, ttl - age_ns)
  lane_departure = record.pop('pv5_ldw', None)
  if age_ns >= 0 and isinstance(lane_departure, list) and len(lane_departure) == 2:
    sides, remaining_ns = lane_departure
    if (type(sides) is int and sides in (1, 2, 3) and type(remaining_ns) is int
        and age_ns < remaining_ns <= LDW_MAX_AGE_NS):
      record['pv5_ldw'] = (sides, remaining_ns - age_ns)
  critical_ldw = record.pop('pv5_ldw_critical_ns', None)
  if type(critical_ldw) is int and 0 <= age_ns < critical_ldw <= OEM_LDW_MAX_AGE_NS:
    record['pv5_ldw_critical_ns'] = critical_ldw - age_ns
  parked_brightness = record.pop('parked_brightness', None)
  if age_ns >= 0 and isinstance(parked_brightness, list) and len(parked_brightness) == 2:
    percent, remaining = parked_brightness
    age = age_ns / 1e9
    if type(percent) is int and 1 <= percent <= 100 and type(remaining) in (int, float) and age < remaining <= .25:
      record['parked_brightness'] = (percent, remaining - age)
  screen_off_deadline = record.pop('parked_screen_off_ns', None)
  if age_ns >= 0 and type(screen_off_deadline) is int:
    from openpilot.common.pv5_charge_display import charge_source_now_ns
    remaining = screen_off_deadline - charge_source_now_ns()
    if 0 < remaining <= pv5_parked_dashcam.FRESH_NS:
      # Only the relative lease crosses the link. The two hosts' clocks differ.
      record['parked_screen_off_ns'] = remaining
  if 'pv5_park_offroad_ns' in record:
    remaining = record['pv5_park_offroad_ns']
    if type(remaining) is not int or not 0 <= age_ns < remaining <= pv5_parked_dashcam.OFFROAD_PARK_LEASE_NS:
      return None
    record['pv5_park_offroad_ns'] = remaining - age_ns
  if record.pop('park_telemetry_only', False):
    from hud_battery import prepare_native_can_for_send
    record['battery_hud'] = prepare_native_can_for_send(record['battery_hud'], now)
    # Use actual send time so the existing receiver can account for producer wait.
    # Source receipt times are already in the same clock domain.
    record['sent'] = now
  elif isinstance(battery := record.get('battery_hud'), dict):
    from openpilot.selfdrive.carrot.cluster.cluster_battery import (
      CAN_MAX_AGE_S, PV5_CAN_CLIMATE_POWER_KEY, PV5_CAN_REGEN_LIMIT_KEY,
    )
    # Keep legacy ages and sent time. Include the USB queue wait for newer fields.
    for key in (PV5_CAN_REGEN_LIMIT_KEY, PV5_CAN_CLIMATE_POWER_KEY):
      if key not in battery:
        continue
      if age_ns < 0:
        battery.pop(key)
        continue
      elapsed = record['sent'] - battery['sampled_at']
      fresh = {}
      for name, item in battery[key].items():
        age = item['age_s'] + age_ns / 1e9
        if age + elapsed <= CAN_MAX_AGE_S:
          fresh[name] = {**item, 'age_s': age}
      if fresh:
        battery[key] = fresh
      else:
        battery.pop(key)
  return encode_snapshot(record) if 'hud_role_wait_ns' in record else json.dumps(record, separators=(',', ':')).encode()


def encode_snapshot(record):
  data = json.dumps(record, separators=(',', ':')).encode()
  size = len(data)
  if size <= HUD_SNAPSHOT_LIMIT:
    return data
  from openpilot.selfdrive.carrot.cluster.cluster_battery import PV5_CAN_CLIMATE_POWER_KEY
  if isinstance(battery := record.get('battery_hud'), dict) and PV5_CAN_CLIMATE_POWER_KEY in battery:
    record['battery_hud'] = {key: item for key, item in battery.items() if key != PV5_CAN_CLIMATE_POWER_KEY}
    return encode_snapshot(record)
  if 'pv5_side_object' in record:
    record.pop('pv5_side_object')
    return encode_snapshot(record)
  if 'hud_radar_refs' in record:
    record.pop('hud_radar_refs')
    return encode_snapshot(record)
  if 'source_can_offset_ns' in record:
    record.pop('source_can_offset_ns')
    return encode_snapshot(record)
  if 'nav_drive_traffic' in record:
    record.pop('nav_drive_traffic')
    return encode_snapshot(record)
  if 'pv5_early_bsd_ns' in record and 'pv5_ldw' not in record and 'pv5_ldw_critical_ns' not in record:
    # Keep existing early BSD admission when this path has no confirmed LDW.
    record.pop('pv5_early_bsd_ns')
    data = json.dumps(record, separators=(',', ':')).encode()
    size = len(data)
    if size <= HUD_SNAPSHOT_LIMIT:
      return data
  if 'radar_labels' in record:
    radar_labels = record.pop('radar_labels')
    data = encode_snapshot(record)
    if not isinstance(radar_labels, (list, tuple)):
      return data

    # Preserve the existing HUD packet, then spend only its remaining space on
    # a contiguous suffix of whole markers. Avoid re-encoding retained fields.
    prefix = (b',' if len(data) > 2 else b'') + b'"radar_labels":['
    remaining = HUD_SNAPSHOT_LIMIT - len(data) - len(prefix) - 1
    markers = []
    for marker in reversed(radar_labels):
      comma = bool(markers)
      if remaining < 2 + comma or not isinstance(marker, dict):
        break
      encoded = json.dumps(marker, separators=(',', ':')).encode()
      if len(encoded) + comma > remaining:
        break
      remaining -= len(encoded) + comma
      markers.append(encoded)
    if markers:
      record['radar_labels'] = radar_labels[-len(markers):]
      return b''.join((data[:-1], prefix, b','.join(reversed(markers)), b']}'))
    return data

  def value_size(value):
    return len(json.dumps(value, separators=(',', ':')).encode())

  def without_field(mapping, key, size):
    if key in mapping:
      # Include exactly one comma unless this was the only item. json.dumps
      # keeps the insertion order; the final encode uses the original object.
      size -= value_size(key) + 1 + value_size(mapping[key]) + (len(mapping) > 1)
      mapping.pop(key)
    return size

  def small_scalar(value):
    return value is None or type(value) in (bool, int, float) or isinstance(value, str) and len(value) <= 1024

  def small_metadata(value):
    # Cost heuristic only: either branch still performs exact JSON sizing.
    return small_scalar(value) or (isinstance(value, dict) and len(value) <= 16
      and all(small_scalar(key) and small_scalar(item) for key, item in value.items()))

  if size > HUD_SNAPSHOT_LIMIT:
    # Optional signal metadata must not evict an existing camera or NAV image.
    # Re-encoding the remainder is cheaper than encoding a large removed value
    # just to count its bytes. Skip this whole encode when neither key exists.
    if all(small_metadata(record.get(key)) for key in ('indicator_display', 'signal_display')):
      size = without_field(record, 'indicator_display', size)
      size = without_field(record, 'signal_display', size)
    elif 'indicator_display' in record or 'signal_display' in record:
      record.pop('indicator_display', None)
      record.pop('signal_display', None)
      data = json.dumps(record, separators=(',', ':')).encode()
      size = len(data)
      if size <= HUD_SNAPSHOT_LIMIT:
        return data
  if size > HUD_SNAPSHOT_LIMIT:
    if 'cameras' in record:
      size += 2 - value_size(record['cameras'])
    else:
      size += value_size('cameras') + 3 + bool(record)
    record['cameras'] = {}
  if size > HUD_SNAPSHOT_LIMIT:
    size = without_field(record, 'nav_map_preview', size)
  if size > HUD_SNAPSHOT_LIMIT:
    # Own the replacement: cached service events must never be mutated.
    events = dict(record['events'].items())
    size = without_field(events, 'navRoute', size)
    record['events'] = events
  if size > HUD_SNAPSHOT_LIMIT and 'parked_brightness' in record:
    size = without_field(record, 'parked_brightness', size)
  if size > HUD_SNAPSHOT_LIMIT:
    size = without_field(record, 'parked_screen_off_ns', size)
  if size > HUD_SNAPSHOT_LIMIT:
    # Keep both warnings ahead of optional display imagery. If the core is
    # still too large, drop LDW before the existing same-side BSD hint.
    size = without_field(record, 'pv5_ldw', size)
  if size > HUD_SNAPSHOT_LIMIT:
    size = without_field(record, 'pv5_early_bsd_ns', size)
  if size > HUD_SNAPSHOT_LIMIT:
    size = without_field(record, 'pv5_ldw_critical_ns', size)
  if size > HUD_SNAPSHOT_LIMIT:
    raise ValueError('HUD snapshot exceeds bounded display allocation')
  data = json.dumps(record, separators=(',', ':')).encode()
  if len(data) > HUD_SNAPSHOT_LIMIT:
    raise ValueError('HUD snapshot exceeds bounded display allocation')
  return data


_cached_snapshot = None
_next_snapshot_read = 0.
_snapshot_signature = None
_event_snapshot = None
_event_bytes = {}


def snapshot_event_bytes(value, name):
  """Share immutable wire bytes only; every consumer owns its cereal builder."""
  global _event_snapshot, _event_bytes
  if value is not _event_snapshot:
    _event_snapshot, _event_bytes = value, {}
  encoded = value['events'][name]
  cached = _event_bytes.get(name)
  if cached is None or cached[0] != encoded:
    raw = base64.b64decode(encoded)
    # The complete snapshot is already bounded. Keep at most its fixed services.
    if name in SERVICES:
      _event_bytes[name] = encoded, raw
    return raw
  return cached[1]


def offroad_park_display(snapshot, now):
  if snapshot is None:
    return False
  received, record = snapshot
  remaining = record.get('pv5_park_offroad_ns')
  if type(remaining) is not int or not 0 < remaining <= pv5_parked_dashcam.OFFROAD_PARK_LEASE_NS:
    return False
  age = now - received
  return 0 <= age < .5 and age * 1e9 < remaining


def read_snapshot():
  global _cached_snapshot, _next_snapshot_read, _snapshot_signature
  now = time.monotonic()
  if now < _next_snapshot_read:
    if _cached_snapshot is None or 0 <= now - _cached_snapshot[0] < .5:
      return _cached_snapshot
    # A newer packet can already be on disk when the cached one expires.
    # Recheck once at expiry without extending the old packet's lifetime.
  _next_snapshot_read = now + .02
  try:
    with HUD_PACKET.open('rb') as f:
      info = os.fstat(f.fileno())
      signature = (str(HUD_PACKET), info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
      # The server publishes with atomic replace. Match the opened file, never
      # a stat from before open; unchanged packets need no JSON/base64 reparse.
      if signature == _snapshot_signature and _cached_snapshot:
        if 0 <= now - _cached_snapshot[0] < .5:
          return _cached_snapshot
        _cached_snapshot, _snapshot_signature = None, None
        return None
      data = f.read(MAX_HUD_BYTES + HEADER.size + 1)
    _cached_snapshot, _snapshot_signature = None, None
    if len(data) > MAX_HUD_BYTES + HEADER.size:
      return None
    received, = HEADER.unpack_from(data)
    if not 0 <= time.monotonic() - received < .5:
      return None
    value = json.loads(data[HEADER.size:])
    if isinstance(value, dict) and type(value.get('version')) is int and value['version'] == 1:
      _cached_snapshot = received, value
      _snapshot_signature = signature
      return _cached_snapshot
  except (OSError, ValueError, struct.error):
    pass
  _cached_snapshot, _snapshot_signature = None, None
  return None
