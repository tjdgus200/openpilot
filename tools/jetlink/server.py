"""Pinned upstream server with negotiated Carrot extensions; CAN output is opt-in."""
import os
import json
from pathlib import Path
import sys
import subprocess
import time

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
CHECK_IMPORTS = '--check-imports' in sys.argv

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'third_party/jetlink'))
sys.path.insert(0, str(Path(__file__).resolve().parent))


def prefetch(*, early):
  if '--cache' not in sys.argv or sys.argv.index('--cache') + 1 >= len(sys.argv):
    return False
  from jetlink import plan_warmup
  cache = Path(sys.argv[sys.argv.index('--cache') + 1])
  if early and not plan_warmup.stock_sd_ready(cache):
    return False
  return plan_warmup.start(cache, ROOT/'openpilot/selfdrive/modeld/jetlink/jetson_model.json', early=early)


if __name__ == '__main__' and not CHECK_IMPORTS:
  on_jetson = Path('/etc/nv_tegra_release').is_file()
  # Disk reads only. Keep all model loading, USB and CUDA behind boot approval.
  reading_plan = on_jetson and prefetch(early=True)
  if on_jetson:
    from install_updates import migrate_running_release
    migrate_running_release()
  from boot_update import wait_for_runtime
  print(f'jetlink_boot gate_wait_at={time.monotonic():.3f}', flush=True)
  wait_for_runtime()
  print(f'jetlink_boot approved_at={time.monotonic():.3f}', flush=True)
  if on_jetson and not reading_plan:
    prefetch(early=False)
  if on_jetson and '--backend' in sys.argv and 'trt' in sys.argv:
    from stock_boot import start
    start()

sys.path.insert(0, str(ROOT / 'third_party/jetlink'))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from hud_protocol import HUD_CAPABILITY, HUD_MESSAGE, MAX_HUD_BYTES, HUD_PACKET, HEADER
from hud_rate import CAPABILITY as HUD_RATE_CAPABILITY, FrameRate
from hud_navi import CAPABILITY as NAVI_CAPABILITY, MESSAGE as NAVI_MESSAGE, HostForwarder
from hud_navi import MAP_DEMAND_CAPABILITY, MAP_DEMAND_FIELD, PUMP_CAPABILITY
from hud_wifi import CAPABILITY as HUD_WIFI_CAPABILITY, USB_CAPABILITY as HUD_USB_CAPABILITY
from hud_wifi import REQUEST as HUD_WIFI_REQUEST, RESPONSE as HUD_WIFI_RESPONSE, Worker
from host_reader import ReadAheadTransport
from host_health import health_worker
from host_lpm import SessionLease
from openpilot.common.performance_diagnostics import ENABLED as PERF_DIAGNOSTICS
from blink_protocol import Host as BlinkerHost, CAPABILITY as BLINKER_CAPABILITY, BEGIN as BLINKER_BEGIN, ACK as BLINKER_ACK, DATA as BLINKER_DATA
from wifi_protocol import CAPABILITY as WIFI_CAPABILITY, MESSAGE as WIFI_MESSAGE, receive as receive_wifi
import pv5_ssd_receiver
from model_library import CAPABILITY as LIBRARY_CAPABILITY, REQUEST as LIBRARY_REQUEST, RESPONSE as LIBRARY_RESPONSE, host_request as library_request
from jetlink import protocol as P
from jetlink import pv5_fast
from jetlink import request_chunks, deferred_map, packed_codec, output_projection
from jetlink.transport.base import LinkError
from jetlink.server.session import Session
from jetlink.server import main as server


LAB_BUILD = (Path(__file__).resolve().parents[2] / 'STEERING_LAB').is_file()


class DisplayTelemetry:
  def __init__(self, original):
    self.original = original
    self.study = None
    self.blinker = None
    self.input_comparison = None
    self.health = health_worker() if Path('/etc/nv_tegra_release').is_file() else None

  def read(self):
    connected = False
    quality = None
    map_requested = None
    try:
      status = json.loads(Path('/dev/shm/carrot-jetlink-hud-status.json').read_text())
      connected = 0 <= time.monotonic() - status['updated'] < 2
      if connected and type(status.get('map_requested')) is bool:
        map_requested = status['map_requested']
      if connected and PERF_DIAGNOSTICS:
        from openpilot.common.hud_quality_status import quality_status
        quality = quality_status(status.get('quality'))
    except (OSError, ValueError, KeyError, TypeError, ImportError):
      # Optional HUD diagnostics must never tear down the inference session.
      pass
    comparison = getattr(self, 'input_comparison', None)
    return {**self.original.read(), 'carrot_hud_connected': connected,
            **({'pv5_rust': pv5_fast.activity()} if getattr(self, 'rust_session', False) else {}),
            **({MAP_DEMAND_FIELD: map_requested} if map_requested is not None else {}),
            **({'pv5_ar_hevc': status['pv5_ar_hevc']} if connected and type(status.get('pv5_ar_hevc')) is int
               and 2 <= status['pv5_ar_hevc'] < 2**32 else {}),
            **({'carrot_input_fusion': comparison.report() if not comparison.measure else comparison.value}
               if comparison is not None else {}),
            **({'carrot_hud_quality': quality} if quality else {}),
            **({('studyEntry3' if LAB_BUILD else 'study426'): self.study} if self.study is not None else {}),
            **({'carrot_blinker': self.blinker.telemetry()} if self.blinker is not None and self.blinker.worker is not None else {}),
            **({'carrot_health': self.health.read()} if self.health else {})}


class CarrotSession(Session):
  def _send(self, msg_type, seq, parts=(), flags=0):
    if (getattr(self, '_lane_review', None) is not None and msg_type == P.Msg.INFER_RESP
        and P.unpack_infer_resp(parts[0])[1] != P.Status.OK):
      self._lane_review.invalidate()
    if msg_type == P.Msg.INFER_RESP and self.telemetry.health is not None:
      status = P.unpack_infer_resp(parts[0])[1]
      if status != P.Status.OK:
        self.telemetry.health.record_error('Inference', f'result status {status}')
    result = super()._send(msg_type, seq, parts, flags)
    if msg_type == P.Msg.INFER_RESP and getattr(self, 'labels', None) is not None:
      self.labels.finish(seq, P.unpack_infer_resp(parts[0])[1] == P.Status.OK)
    measurement = getattr(self, '_input_measurement', None)
    if msg_type == P.Msg.INFER_RESP and measurement is not None:
      raw = self.t.transport if isinstance(self.t, ReadAheadTransport) else self.t
      ready = getattr(raw, 'last_send_ready', None)
      comparison = getattr(self, 'input_comparison', None)
      if comparison is not None:
        if P.unpack_infer_resp(parts[0])[1] != P.Status.OK:
          comparison.failed = min(comparison.failed + 1, 1_000_000)
        elif ready is not None and ready[:2] == (msg_type, seq):
          comparison.record(measurement, ready[2])
    return result

  def _error(self, seq, error, detail=''):
    if self.telemetry.health is not None:
      self.telemetry.health.record_error(error, detail)
    return super()._error(seq, error, detail)

  def __init__(self, *args, **kwargs):
    self.hud_inference_timing = Path('/etc/nv_tegra_release').is_file()
    super().__init__(*args, **kwargs)
    self._lane_review = None
    if self.hud_inference_timing and os.environ.get('PV5_LANE_REVIEW') == '1':
      try:
        from pv5_lane_runtime import Predictor, installed_plan
        plan = installed_plan()
        if plan is not None:
          from pv5_lane_worker import LaneReview
          self._lane_device = None
          self._lane_review = LaneReview(lambda: Predictor(*plan, device=self._lane_device))
          self.lane_review_result = self._lane_review.latest
          self.lane_color_result = self._lane_review.latest_color
          self.lane_review_offer = self._offer_lane_review
      except (ImportError, OSError, RuntimeError):
        pass
    self.labels = None
    self.labels_supported = False
    if self.hud_inference_timing and os.environ.get('PV5_RADAR_LABELS') == '1':
      try:
        from parallel_radar_labels import assets
        self.labels_supported = all(path.is_file() for path in assets())
      except (ImportError, OSError):
        pass
      if self.labels_supported:
        self.run_with_labels = self._run_with_labels
        self.next_label_open = 0.
    # Only the separately signed lab build contains this observer.
    if LAB_BUILD:
      from jetlink.park_host import ParkObserver
      self.host.shadow_view_sink = ParkObserver()
    self.request_chunks = request_chunks.Receiver()
    self.deferred_maps = deferred_map.Receiver()
    self.deferred_negotiated = False
    self.n16_exact_map = False
    self.kr_map_negotiated = False
    # Restore the bounded USB display receiver. The new capability is separate
    # from old HUD support so a Wi-Fi-only comma never starts USB accidentally.
    self.usb_display = True
    self.hud_wifi_supported = False
    self.t.measure_send_ready = PERF_DIAGNOSTICS
    if sys.platform == 'linux':
      self.t = ReadAheadTransport(self.t)
    self.telemetry = DisplayTelemetry(self.telemetry)
    from input_fusion import Comparison
    self.input_comparison = Comparison()
    self.telemetry.input_comparison = self.input_comparison
    self.blinker = BlinkerHost()
    self.telemetry.blinker = self.blinker
    self.navi = HostForwarder() if sys.platform == 'linux' and self.usb_display else None
    self.hud_wifi = None
    self.last_model_request = 0.
    self.ssd_receiver = None
    self.maintenance_hold = False
    self._runtime_hello_seen = False
    self.power_lease = SessionLease(self.t.transport if isinstance(self.t, ReadAheadTransport) else self.t)

  def _offer_lane_review(self, frame, flags, stamp, warped, slices, output, valid):
    self._lane_review.offer(frame, stamp, warped, slices, output, valid)

  def _reset(self, seq):
    self._close_ssd_receiver()
    if getattr(self, '_lane_review', None) is not None:
      self._lane_review.invalidate()
    if getattr(self, 'labels', None) is not None:
      self.labels.invalidate()
    super()._reset(seq)
    if self.hud_inference_timing:
      self.host.frame_stats.samples.clear()

  def _close_ssd_receiver(self):
    receiver = getattr(self, 'ssd_receiver', None)
    if receiver is not None:
      receiver.close()
      self.ssd_receiver = None

  def _enable_ssd_receiver(self):
    try:
      from openpilot.common.jetson_model import read_spec
      path = self.host.cache.models
      if pv5_ssd_receiver.nvme_cache(path):
        models = pv5_ssd_receiver.pinned_models()
        installed = read_spec(ROOT)
        if installed['sha256'] in models and installed['nbytes'] == models[installed['sha256']]:
          self.ssd_receiver = pv5_ssd_receiver.Receiver(path, models, pv5_ssd_receiver.offroad_not_contradicted)
    except (OSError, ImportError, ValueError, KeyError, TypeError, AttributeError):
      self.ssd_receiver = None

  def _send_json(self, msg_type, seq, obj, flags=0):
    if msg_type == P.Msg.ENGINE_RESP and obj.get('state') == 'failed' and self.telemetry.health is not None:
      self.telemetry.health.record_error('Engine', obj.get('detail', 'failed'))
    if msg_type == P.Msg.HELLO_RESP:
      host = 'mac' if sys.platform == 'darwin' else (
        'jetson' if Path('/etc/nv_tegra_release').is_file() else 'unknown')
      legacy_display = sys.platform == 'linux' and self.usb_display
      obj = {**obj, HUD_CAPABILITY: legacy_display, NAVI_CAPABILITY: legacy_display,
             PUMP_CAPABILITY: legacy_display, WIFI_CAPABILITY: host == 'jetson', 'carrot_host': host,
             MAP_DEMAND_CAPABILITY: host == 'jetson' and (legacy_display or self.hud_wifi_supported),
             HUD_WIFI_CAPABILITY: self.hud_wifi_supported,
             HUD_USB_CAPABILITY: host == 'jetson' and legacy_display,
             HUD_RATE_CAPABILITY: host == 'jetson' and legacy_display, LIBRARY_CAPABILITY: host == 'jetson'}
      if host == 'jetson' and self.blinker.supported():
        obj[BLINKER_CAPABILITY] = True
      if self.deferred_negotiated:
        obj[deferred_map.CAPABILITY] = deferred_map.descriptor()
        if getattr(self, 'n16_exact_map', False):
          obj[deferred_map.EXACT_CAPABILITY] = deferred_map.descriptor(exact=True)
      if getattr(self, 'kr_map_negotiated', False):
        obj[deferred_map.KR_CAPABILITY] = deferred_map.descriptor(kr=True)
      if host == 'jetson':
        if getattr(self, '_lane_review', None) is not None and self.t.protocol_version == 2:
          obj[P.LANE_REVIEW_CAPABILITY] = True
          obj[P.LANE_COLOR_CAPABILITY] = True
        if getattr(self, 'labels_supported', False) and self.t.protocol_version == 2:
          obj[P.WIDE_LABELS_CAPABILITY] = True
          obj[P.WIDE_YOLO_PREVIEW_CAPABILITY] = True
        from park_update import supported, usb_connection, CAPABILITY as PARK_UPDATE_CAPABILITY
        obj[PARK_UPDATE_CAPABILITY] = usb_connection(self.t) and supported()
        from park_update import INTERNAL_CAPABILITY
        obj[INTERNAL_CAPABILITY] = obj[PARK_UPDATE_CAPABILITY]
        if obj[PARK_UPDATE_CAPABILITY]:
          self._enable_ssd_receiver()
          if self.ssd_receiver is not None:
            obj[pv5_ssd_receiver.CAPABILITY] = True
        obj[request_chunks.CAPABILITY] = request_chunks.descriptor()
        obj['carrot_source_commit'] = (ROOT / 'SOURCE_COMMIT').read_text().strip()
        obj['carrot_boot_update_installed'] = Path('/opt/carrot-jetlink/boot-update-required').is_file()
    return super()._send_json(msg_type, seq, obj, flags)

  def handle(self, msg):
    if not getattr(msg, 'received_ns', 0):
      msg.received_ns = time.monotonic_ns()
    from park_update import REQUEST as PARK_UPDATE_REQUEST, RESPONSE as PARK_UPDATE_RESPONSE
    if msg.msg_type == PARK_UPDATE_REQUEST:
      if msg.seq <= self.last_seq:
        return
      self.last_seq = msg.seq
      from park_update import prepare as park_prepare, launch as park_launch, usb_connection
      accepted = False
      try:
        if not usb_connection(self.t):
          raise ValueError('Park handoff requires the physical protocol2 USB connection')
        value = json.loads(bytes(msg.payload)) if len(msg.payload) <= 65536 else {}
        if 'internal' in value and time.monotonic() - getattr(self, 'last_model_request', 0.) < 1.:
          raise ValueError('External inference has not retired')
        park_prepare(msg.payload, msg.received_ns / 1e9, Path('/opt/carrot-jetlink'))
        self.maintenance_hold = getattr(self, 'maintenance_hold', False) or 'internal' in value
        accepted = True
      except (OSError, ValueError, TypeError, KeyError, ImportError):
        pass
      self._send_json(PARK_UPDATE_RESPONSE, msg.seq, {'accepted': accepted})
      if accepted:
        try:
          park_launch(Path('/opt/carrot-jetlink'))
        except (OSError, subprocess.SubprocessError):
          # Keep the live runtime if the fixed local worker cannot be started.
          # The comma reconnects and may retry; no forced USB reset/reboot.
          pass
      return
    if getattr(self, 'maintenance_hold', False):
      self._error(msg.seq, 'update_required', 'Native model owns inference during Jetson maintenance')
      return
    if msg.msg_type == 0x4003 and not getattr(self, '_runtime_hello_seen', False):
      from park_update import usb_connection
      if usb_connection(self.t):
        # A queued boot selection has no reply. Let STATE_REQ complete the handoff.
        return
    if msg.msg_type == pv5_ssd_receiver.REQUEST:
      if msg.seq <= self.last_seq:
        return
      self.last_seq = msg.seq
      receiver = getattr(self, 'ssd_receiver', None)
      if receiver is None:
        self._error(msg.seq, 'unsupported', 'PV5 SSD staging unavailable')
        return
      now = time.monotonic()
      with self.host.lock:
        busy = now - getattr(self.host, 'ssd_last_inference', 0.) < pv5_ssd_receiver.LEASE_SECONDS or (
          self.host.job is not None and self.host.job.state == 'building')
        result = receiver.handle(msg.payload, msg.received_ns / 1e9, busy)
      self._send_json(pv5_ssd_receiver.RESPONSE, msg.seq, result)
      return
    if msg.msg_type == LIBRARY_REQUEST:
      if msg.seq <= self.last_seq:
        return
      self.last_seq = msg.seq
      try:
        if len(msg.payload) > 1024:
          raise ValueError('oversized library request')
        result = library_request(self.host, json.loads(bytes(msg.payload)), ROOT)
      except (OSError, ValueError, TypeError) as exc:
        result = {'error': str(exc)[:160]}
      self._send_json(LIBRARY_RESPONSE, msg.seq, result)
      return
    if getattr(self, 'power_lease', None) is not None:
      self.power_lease.touch()
    if msg.msg_type == P.Msg.HELLO_REQ:
      self._runtime_hello_seen = True
      if getattr(self, 'blinker', None) is not None:
        self.blinker.close()
        self.blinker = BlinkerHost()
        self.telemetry.blinker = self.blinker
      self.request_chunks.clear()
      self.deferred_maps.clear()
      self.deferred_negotiated = False
      self.n16_exact_map = False
      self.kr_map_negotiated = False
      rust_abi = None
      try:
        offer = json.loads(bytes(msg.payload)).get('client') or {}
        rust_abi = offer.get('pv5_rust_abi')
        self.deferred_negotiated = self.t.protocol_version == 2 and deferred_map.matches(offer.get(deferred_map.CAPABILITY))
        self.n16_exact_map = self.deferred_negotiated and deferred_map.matches(offer.get(deferred_map.EXACT_CAPABILITY), exact=True)
        self.kr_map_negotiated = (self.t.protocol_version == 2 and
                                  deferred_map.matches(offer.get(deferred_map.KR_CAPABILITY), kr=True))
      except (ValueError, AttributeError):
        pass
      if getattr(self, 'hud_inference_timing', False):
        from park_update import usb_connection
        pv5_fast.host_session(rust_abi if usb_connection(self.t) else None)
        self.telemetry.rust_session = True
    elif msg.msg_type == request_chunks.MESSAGE:
      if self.t.protocol_version != 2:
        raise request_chunks.LinkError('chunked requests require protocol 2')
      msg = self.request_chunks.accept(msg, self.last_seq)
      if msg is None:
        return
      msg.received_ns = time.monotonic_ns()
    elif getattr(self, 'request_chunks', None) is not None and self.request_chunks.key is not None:
      if msg.seq <= self.last_seq:
        return
      self.request_chunks.clear()
      raise request_chunks.LinkError('interrupted chunked request')
    if msg.msg_type == P.Msg.ENGINE_REQ:
      if getattr(self, '_lane_review', None) is not None:
        self._lane_review.invalidate()
      self.deferred_maps.clear()
      if getattr(self, 'labels', None) is not None:
        self.labels.invalidate()
    if msg.msg_type == deferred_map.MESSAGE:
      if msg.seq <= self.last_seq:
        return
      try:
        with self.host.lock:
          if (not self.deferred_negotiated or self.t.protocol_version != 2 or
              self.host.loaded is None or not output_projection.eligible(self.host.loaded.spec)):
            raise ValueError('unnegotiated map staging')
          self.deferred_maps.accept(msg.seq, msg.payload)
        self.last_seq = msg.seq
      except ValueError as exc:
        self.deferred_maps.clear()
        raise LinkError(str(exc)) from exc
      return
    if msg.msg_type in (BLINKER_BEGIN, BLINKER_DATA):
      if msg.seq <= self.last_seq:
        return
      self.last_seq = msg.seq
      blinker = getattr(self, 'blinker', None)
      if msg.msg_type == BLINKER_BEGIN:
        result = {'ready': False}
        try:
          if blinker is not None and len(msg.payload) < 64 and json.loads(bytes(msg.payload)) == {'version': 2}:
            result = blinker.begin()
        except (OSError, ValueError, RuntimeError):
          pass
        self._send_json(BLINKER_ACK, msg.seq, result)
      elif blinker is not None:
        blinker.send(msg.payload)
      return
    if msg.msg_type == HUD_WIFI_REQUEST:
      if msg.seq <= self.last_seq:
        return
      self.last_seq = msg.seq
      ready = False
      try:
        if not self.hud_wifi_supported or len(msg.payload) > 128:
          raise ValueError('HUD Wi-Fi negotiation unavailable')
        request = json.loads(bytes(msg.payload))
        key = request['key']
        if not isinstance(key, str) or len(key) != 64 or len(bytes.fromhex(key)) != 32:
          raise ValueError('HUD Wi-Fi session key')
        if self.hud_wifi is not None:
          self.hud_wifi.close()
          self.hud_wifi = None
        self.hud_wifi = Worker('receive', key)
        ready = True
      except (OSError, ValueError, KeyError, TypeError, RuntimeError):
        pass  # Never log the session key or affect the model contract.
      self._send_json(HUD_WIFI_RESPONSE, msg.seq, {'ready': ready})
      return
    if msg.msg_type == WIFI_MESSAGE:
      if msg.seq > self.last_seq:
        self.last_seq = msg.seq
        receive_wifi(msg.payload)
      return
    if msg.msg_type == NAVI_MESSAGE:
      if msg.seq > self.last_seq:
        self.last_seq = msg.seq
        if self.usb_display and self.navi is not None:
          self.navi.send(msg.payload)
      return
    if msg.msg_type != HUD_MESSAGE:
      return super().handle(msg)
    if msg.seq <= self.last_seq:
      return
    self.last_seq = msg.seq
    if not self.usb_display:
      return  # Reject USB display even before negotiation or after WLAN failure.
    if not 0 < len(msg.payload) <= MAX_HUD_BYTES:
      return  # Display data must never change or invalidate a model result.
    temporary = HUD_PACKET.with_suffix('.tmp')
    try:
      comparison = getattr(self, 'input_comparison', None)
      if comparison is not None:
        comparison.observe(msg.payload, msg.received_ns / 1e9)
      with temporary.open('wb') as f:
        f.write(HEADER.pack(time.monotonic()))
        f.write(msg.payload)
      os.replace(temporary, HUD_PACKET)
      if not PERF_DIAGNOSTICS:
        return
      now = time.monotonic()
      if not hasattr(self, 'hud_frame_rate'):
        self.hud_frame_rate = FrameRate()
        self.hud_rate_next = now + 1.
      self.hud_frame_rate.frame(now)
      if now >= self.hud_rate_next:
        path = HUD_PACKET.with_name('carrot-jetlink-hud-rate.json')
        tmp = path.with_suffix('.tmp')
        tmp.write_text(json.dumps({'updated': now, 'fps': self.hud_frame_rate.sample(now)}))
        os.replace(tmp, path)
        self.hud_rate_next = now + 1.
    except OSError:
      pass  # An unavailable display does not stop inference.

  def _infer(self, loaded, msg):
    self.last_model_request = time.monotonic()
    self.host.ssd_last_inference = self.last_model_request
    comparison = getattr(self, 'input_comparison', None)
    if comparison is not None:
      comparison.before(loaded)
    self._input_measurement = getattr(msg, 'received_ns', None) if PERF_DIAGNOSTICS else None
    try:
      if msg.payload.nbytes < P.INFER_REQ_SIZE:
        raise ValueError('incomplete frame')
      frame, flags = P.unpack_infer_req(msg.payload)
      review = getattr(self, '_lane_review', None)
      if review is not None:
        request = flags & P.LANE_MASK
        self._lane_device = getattr(loaded.engine, 'label_device', None)
        if self.t.protocol_version != 2 or flags & P.Flag.RESET_QUEUES or self._lane_device is None:
          request = 0
        if flags & P.LANE_COLOR_FLAG:
          review.set_color_side(request // P.LANE_LEFT_FLAG, frame)
        else:
          review.set_side(1 if request == P.LANE_LEFT_FLAG else 2 if request == P.LANE_RIGHT_FLAG else 0, frame)
      if flags & deferred_map.FLAG:
        from jetlink.block_codec import FLAG as LZ4_FLAG
        if (self.t.protocol_version != 2 or not output_projection.negotiated(
            loaded.spec, self.deferred_negotiated, getattr(self, 'kr_map_negotiated', False)) or
            not flags & packed_codec.FLAG or flags & (LZ4_FLAG | P.Flag.RESET_QUEUES)):
          raise ValueError('unnegotiated map reference')
        if msg.payload.nbytes < P.INFER_REQ_SIZE + loaded.spec.warped_nbytes:
          raise ValueError('incomplete image')
      else:
        # Every inline request supersedes the old image, including cancellation.
        self.deferred_maps.clear()
    except ValueError:
      if getattr(self, '_lane_review', None) is not None:
        self._lane_review.invalidate()
      self.deferred_maps.clear()
      self._input_measurement = None
      self._send(P.Msg.INFER_RESP, msg.seq, (P.pack_infer_resp(0, P.Status.BAD_SHAPE, 0, 0, 0),))
      return
    try:
      return super()._infer(loaded, msg)
    except Exception:
      if comparison is not None:
        comparison.failed = min(comparison.failed + 1, 1_000_000)
      raise
    finally:
      self._input_measurement = None

  def _run_with_labels(self, engine, warped, frame, flags, msg):
    if flags & P.Flag.RESET_QUEUES:
      if self.labels is not None:
        self.labels.invalidate()
      return engine.run()
    enabled = (bool(flags & P.WIDE_LABELS_FLAG) and self.t.protocol_version == 2
               and getattr(engine, 'label_device', None) is not None and tuple(warped.shape) == (2, 6, 128, 256))
    labels = self.labels
    if enabled and labels is None and time.monotonic() >= self.next_label_open:
      self.next_label_open = time.monotonic() + 5.
      try:
        from parallel_radar_labels import ParallelRadarLabels
        self.labels = labels = ParallelRadarLabels.open(engine.label_device)
      except (ImportError, OSError, RuntimeError, MemoryError):
        pass
    if labels is not None:
      try:
        labels.set_request(enabled, bool(flags & P.WIDE_YOLO_PREVIEW_FLAG))
      except Exception:
        labels.close()
        self.run_with_labels = None
        return engine.run()
    if not enabled or labels is None:
      return engine.run()

    def offer():
      try:
        labels.offer(msg.seq, frame, msg.received_ns, warped)
      except Exception:
        # A Python handoff fault must not escape between enqueue and the
        # driving engine's fence, which also protects its pinned allocations.
        labels.close()
        self.run_with_labels = None

    return engine.run(after_enqueue=offer)

  def _resolve_context(self, spec, flags, context):
    if flags & deferred_map.FLAG:
      try:
        return flags & ~deferred_map.FLAG, self.deferred_maps.expand(context, spec, exact=getattr(self, 'n16_exact_map', False))
      except ValueError:
        self.deferred_maps.clear()
        raise
    return flags, context

  def close(self):
    self._close_ssd_receiver()
    if getattr(self, 'hud_inference_timing', False):
      pv5_fast.host_session(None)
    if getattr(self, '_lane_review', None) is not None:
      self._lane_review.close()
    if getattr(self, 'labels', None) is not None:
      self.labels.close()
    if self.hud_inference_timing:
      self.host.frame_stats.samples.clear()
    try:
      if getattr(self, 'input_comparison', None) is not None:
        self.input_comparison.close()
      if getattr(self, 'blinker', None) is not None:
        self.blinker.close()
      if self.hud_wifi is not None:
        self.hud_wifi.close()
        self.hud_wifi = None
      if self.navi is not None:
        self.navi.close()
      if isinstance(self.t, ReadAheadTransport):
        self.t.close()
      super().close()
    finally:
      if getattr(self, 'power_lease', None) is not None:
        self.power_lease.close()


if __name__ == '__main__':
  if CHECK_IMPORTS:
    print('SERVER_IMPORTS_OK')
    raise SystemExit(0)
  if Path('/etc/nv_tegra_release').is_file():
    from blink_driver import prepare_optional
    from pv5_lane_runtime import configure_installed as configure_lane_review
    from radar_label_runtime import configure_installed
    configure_installed()
    configure_lane_review()
    print(f'jetlink_boot imports_at={time.monotonic():.3f}', flush=True)
    prepare_optional()
    print(f'jetlink_boot adapters_at={time.monotonic():.3f}', flush=True)
    health_worker()
  server.Session = CarrotSession
  raise SystemExit(server.main())
