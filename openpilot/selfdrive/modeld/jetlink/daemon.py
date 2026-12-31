"""USB gadget owner and Jetlink client, isolated from modeld's frame deadline."""
import fcntl
import gc
import json
import logging
import os
from pathlib import Path
import socket
import sys
import time

import numpy as np

from openpilot.common.jetlink_peer import classify_auto_peer, may_provision
from openpilot.common.jetlink_update_failure import failure_fields
from openpilot.common.jetson_model import is_jetson
from openpilot.common import pv5_parked_dashcam
from openpilot.selfdrive.modeld.jetlink import VENDOR
from openpilot.selfdrive.modeld.jetlink.link import (SOCKET, STATUS, REQUEST, REPLY, PacketReader, send, send_parts,
                                                     WIDE_LABELS_IPC_FLAG, WIDE_YOLO_PREVIEW_IPC_FLAG, LANE_LEFT_IPC, LANE_RIGHT_IPC, LANE_COLOR_IPC)
from openpilot.selfdrive.modeld.jetlink.phase import Publisher as PhasePublisher
from openpilot.selfdrive.modeld.jetlink.mac import prepare, PreparationDeferred
from openpilot.selfdrive.modeld.jetlink.compat import ProtocolChoice
from openpilot.selfdrive.modeld.jetlink.cleanup import CleanupFailure, UnsafeCleanupError
from openpilot.selfdrive.modeld.jetlink.mobile import transport_mode, setup_gadget, MobileCable, AutoTransport, MobileLinkError
from openpilot.selfdrive.modeld.jetlink.power import UsbInputPower
from openpilot.selfdrive.modeld.jetlink.scheduling import UsbCompletionPriority
from openpilot.selfdrive.modeld.jetlink.contracts import JETSON_SPEC, model_name
from openpilot.selfdrive.modeld.jetlink.selection import ModelChanged, app_pick, check_loaded
from openpilot.selfdrive.modeld.jetlink.startup import (CAPABILITY as BOOT_UPDATE_CAPABILITY, wait_for_boot_update,
                                                      BootReceiverRequired, legacy_usb_receiver_required,
                                                       RuntimeHandoff, ConnectionStartup, same_signed_release,
                                                       same_pv5_usb_release, selected_pv5_usb_release)
from jetlink.client import JetlinkClient
from jetlink import pv5_fast
from jetlink.protocol import WIDE_LABELS_CAPABILITY, WIDE_YOLO_PREVIEW_CAPABILITY
from jetlink.protocol import LANE_REVIEW_CAPABILITY, LANE_COLOR_CAPABILITY, pack_lane_result, pack_color_result
from jetlink.transport.base import LinkError, LinkTimeout
from jetlink.transport.ffs import FfsTransport

GADGET = '/sys/kernel/config/usb_gadget/jetlink'
ROLE = Path('/sys/class/power_supply/usb/typec_mode')
DATA_ROLE = Path('/sys/class/usbpd/usbpd0/current_dr')
TRANSPORT_MODE = 'usb'
SESSION_MODE = 'usb'
ACTIVE_UDC = None
SESSION_DETACHED = False
log = logging.getLogger('carrot.jetlink')
LAST_STATUS_EVENT = None
LAST_UPDATE_FAILURE = None
sys.path.insert(0, str(VENDOR.parents[1] / 'tools/jetlink'))
from hud_protocol import Publisher, HUD_MESSAGE
from hud_rate import IdleBudget, request_ready
from hud_wifi import publisher as display_publisher, USB_CAPABILITY as HUD_USB_CAPABILITY
from hud_navi import CAPABILITY as NAVI_CAPABILITY, MESSAGE as NAVI_MESSAGE
from hud_navi import send_ready_after_reply, PUMP_CAPABILITY
from wifi_protocol import CAPABILITY as WIFI_CAPABILITY, Publisher as WifiPublisher


def update_affinity():
  from openpilot.common.params import Params
  onroad = Params().get_bool('IsOnroad') and Path('/sys/devices/system/cpu/cpu7/online').read_text().strip() == '1'
  # Keep USB completion and IPC work off modeld/DM's core7. Pinning the
  # reader there delayed runnable reads behind DM and blocked the host's
  # response write. Include the normal-priority watchdog in this placement.
  # Model/DM policies and the display children's separate policy are unchanged.
  cores = set(range(4))
  os.sched_setscheduler(0, os.SCHED_FIFO if onroad else os.SCHED_OTHER, os.sched_param(1 if onroad else 0))
  for thread in Path('/proc/self/task').iterdir():
    try:
      os.sched_setaffinity(int(thread.name), cores)
    except ProcessLookupError:
      pass


def publish_hud(client, publisher, *, include_media=True, parked_only=False, offroad_only=False, admit=None, admit_send=None):
  # Packet construction/Cap'n Proto encoding is in the publisher child. These
  # scopes measure only snapshot access and synchronous writes on the USB owner.
  metrics = {'display_snapshot_read_ms': 0., 'display_hud_send_ms': 0., 'display_media_read_ms': 0.,
             'display_media_send_ms': 0., 'display_hud_bytes': 0, 'display_media_bytes': 0}
  if publisher is not None and (admit is None or admit()):
    started = time.monotonic()
    last_sent = getattr(publisher, 'last_sent', None)
    try:
      packet = publisher.packet()
    except Exception:
      log.exception('display snapshot unavailable')
      return metrics
    if (parked_only and not publisher.park_telemetry_only) or offroad_only != getattr(publisher, 'park_offroad_packet', False):
      return metrics  # Never send a pending road snapshot after entry.
    ready = time.monotonic()
    metrics['display_snapshot_read_ms'] = (ready - started) * 1000
    if packet:
      if (admit_send or admit) is None or (admit_send or admit)():
        client.t.send(HUD_MESSAGE, client._next_seq(), [packet])
        metrics['display_hud_bytes'] = len(packet)
      elif last_sent is not None:
        # Reading consumes the timestamp. If no write started, let the next idle
        # window re-read the latest snapshot using the normal freshness checks.
        publisher.last_sent = last_sent
    sent = time.monotonic()
    metrics['display_hud_send_ms'] = (sent - ready) * 1000
    # At most one small fragment per call. No video
    # decoding or unbounded stream draining occurs on the USB owner's thread.
    media = publisher.media_packet() if include_media and (admit is None or admit()) else None
    ready = time.monotonic()
    metrics['display_media_read_ms'] = (ready - sent) * 1000
    if media:
      client.t.send(NAVI_MESSAGE, client._next_seq(), [media])
      metrics['display_media_bytes'] = len(media)
    metrics['display_media_send_ms'] = (time.monotonic() - ready) * 1000
  return metrics


def publish_idle_hud(client, publisher, budget, connection, *, navigation=False, fast_receiver=False):
  """Admit expendable display work only while no model request is ready.

  This is admission control, not a hard USB deadline. Never cancel a partly
  written framed message: doing so corrupts the shared inference stream.
  """
  def admit():
    return budget.within_window(time.monotonic()) and not request_ready(connection, 0.)
  def admit_send():
    return budget.within_window(time.monotonic(), writing=True) and not request_ready(connection, 0.)
  def admit_media():
    return budget.within_window(time.monotonic(), media=True) and not request_ready(connection, 0.)

  budget.open_window(time.monotonic())
  if not admit():
    return {}
  metrics = publish_hud(client, publisher, include_media=False, admit=admit, admit_send=admit_send) or {}
  budget.observe(time.monotonic(), metrics)
  budget.open_media_window(time.monotonic())
  if navigation and admit_media():
    started = time.monotonic()
    send_ready_after_reply(client, publisher, fast_receiver=fast_receiver, admit=admit_media)
    budget.observe(time.monotonic(), {'display_media_send_ms': (time.monotonic() - started) * 1000})
  return metrics


def host_attached():
  global SESSION_DETACHED
  attached = _role_attached()
  if attached and ACTIVE_UDC is not None:
    try:
      attached = (Path('/sys/class/udc') / ACTIVE_UDC / 'state').read_text().strip() == 'configured'
    except OSError:
      # A selected active session must not treat unknown controller presence
      # as a working cable. Startup arbitration uses the transport's checks.
      attached = False
  if not attached and ACTIVE_UDC is not None:
    SESSION_DETACHED = True
  return attached


def _role_attached():
  if TRANSPORT_MODE == 'auto':
    try:
      return DATA_ROLE.read_text().strip() == 'ufp'
    except FileNotFoundError:
      # Older systems have no data-role attribute. Never substitute the power
      # role when a present attribute reports dfp or is unreadable.
      pass
    except OSError:
      return False
  try:
    if TRANSPORT_MODE in ('ios', 'android'):
      return DATA_ROLE.read_text().strip() == 'ufp'
    # CC orientation alone also detects eGPU/hub cables. Require the peer to
    # be a source/host: never seize the existing eGPU's USB role.
    return ROLE.read_text().strip().startswith('Source attached')
  except OSError:
    return False


def publish(status, spec=None, **extra):
  global LAST_STATUS_EVENT, LAST_UPDATE_FAILURE
  now = time.monotonic()
  peer = extra.get('peer') or {}
  update = extra.get('host_update') or {}
  update_failure_state = None
  if status == 'updating' and is_jetson(peer) and update.get('state') in ('failed', 'receiver_required'):
    update_failure_state = update['state']
    update_failure_fields = failure_fields(update) if update_failure_state == 'failed' else {}
    extra.pop('error', None)
    extra['host_update'] = {'state': update_failure_state, **update_failure_fields}
    LAST_UPDATE_FAILURE = {'updated': now, 'state': update_failure_state, **update_failure_fields}
  elif (status not in ('connecting', 'retrying', 'updating') or (peer and not is_jetson(peer)) or
        update.get('state') in ('ready', 'waiting_comma_reboot')):
    LAST_UPDATE_FAILURE = None
  if LAST_UPDATE_FAILURE is not None:
    extra['host_update_failure'] = LAST_UPDATE_FAILURE
  record = dict(state=status, updated=now, rust=pv5_fast.activity(), model=model_name(spec) if spec else 'App selection',
                rust_boot=os.getenv('PV5_RUST_MANAGED', 'unknown'),
                sha256=spec.sha256 if spec else None,
                transport=SESSION_MODE if TRANSPORT_MODE == 'auto' else TRANSPORT_MODE,
                configured_transport=TRANSPORT_MODE, **extra)
  temporary = STATUS.with_suffix('.tmp')
  temporary.write_text(json.dumps(record))
  os.replace(temporary, STATUS)
  preparation = extra.get('preparation') or {}
  event = dict(state=status, stage=preparation.get('stage'), detail=str(extra.get('error') or '')[:300],
               message=str(preparation.get('message') or '')[:300], transport=record['transport'],
               host=peer.get('carrot_host'), source_commit=peer.get('carrot_source_commit'),
               loaded_sha256=peer.get('loaded'), requested_sha256=JETSON_SPEC.sha256 if is_jetson(peer) and spec is None else record['sha256'])
  if update_failure_state is not None:
    event['update_failure_state'] = update_failure_state
    event.update(update_failure_fields)
  if event != LAST_STATUS_EVENT:
    from openpilot.common.swaglog import cloudlog
    # SwagLogger treats the presence of "error" as ERROR, even an empty string.
    severity = {'error': True} if status in ('retrying', 'blocked') else {}
    cloudlog.event('jetlinkConnectionState', **event, **severity)
    LAST_STATUS_EVENT = event


class CarrotTransport(FfsTransport):
  def enable_read_pipeline(self):
    from openpilot.cereal import messaging
    sm = messaging.SubMaster(['carState', 'carControl', 'selfdriveState'])
    end = time.monotonic() + 1.
    while time.monotonic() < end:
      sm.update(100)
    if not (all(sm.valid.values()) and all(sm.alive.values()) and sm['carState'].standstill
            and str(sm['carState'].gearShifter) == 'park' and sm['carState'].vEgo == 0
            and not sm['carControl'].enabled and not sm['selfdriveState'].active):
      raise ValueError('AIO diagnostic requires fresh Park/inactive state')
    from openpilot.selfdrive.modeld.jetlink.aio import load_library
    library = load_library()
    if library is not None:
      self._aio_library = library
      log.info('Jetson diagnostic: four 16KB AIO reads enabled')

  def _read_packet(self, buf):
    library = getattr(self, '_aio_library', None)
    if library is None:
      return super()._read_packet(buf)
    reader = getattr(self, '_aio_reader', None)
    if reader is None:
      from openpilot.selfdrive.modeld.jetlink.aio import Reader
      self._aio_reader = reader = Reader(self.ep_out, library)
    return reader.read_into(buf)

  def _finish_reads(self):
    reader = getattr(self, '_aio_reader', None)
    if reader is not None:
      reader.close()
      self._aio_reader = None

  def _configured(self):
    deadline = getattr(self, '_probe_deadline', None)
    if deadline is not None and time.monotonic() >= deadline:
      raise LinkTimeout('Auto USB discovery deadline expired')
    return super()._configured()

  def _write_timeout(self, default=None):
    timeout = super()._write_timeout(default)
    deadline = getattr(self, '_probe_deadline', None)
    if deadline is not None:
      remaining = deadline - time.monotonic()
      if remaining <= 0:
        raise LinkTimeout('Auto USB discovery deadline expired')
      return remaining if timeout is None else min(timeout, remaining)
    return timeout

  def recv(self, timeout=None):
    deadline = getattr(self, '_probe_deadline', None)
    if deadline is not None:
      remaining = deadline - time.monotonic()
      if remaining <= 0:
        raise LinkTimeout('Auto USB discovery deadline expired before HELLO receive')
      timeout = remaining if timeout is None else min(timeout, remaining)
    return super().recv(timeout)

  def _wait_for_host_ready(self):
    deadline = getattr(self, '_probe_deadline', None)
    if deadline is not None and time.monotonic() >= deadline:
      return False
    return super()._wait_for_host_ready()

  def close(self):
    # FfsTransport.close clears _reader even if its bounded join times out.
    # Retain the original objects across repeated close calls and recovery.
    threads = getattr(self, '_cleanup_threads', [])
    for thread in (getattr(self, '_reader', None), getattr(getattr(self, '_write_guard', None), 'thread', None)):
      if thread is not None and thread not in threads:
        threads.append(thread)
    self._cleanup_threads = threads
    self._cleanup_started = True
    try:
      super().close()
    except Exception as exc:
      raise UnsafeCleanupError(f'FunctionFS cleanup incomplete: {exc}', check=self.cleanup_complete) from exc
    problem = self._cleanup_problem()
    if problem:
      raise UnsafeCleanupError(problem, check=self.cleanup_complete)

  def cleanup_complete(self):
    """Observe only; no USB writes, joins, new workers, or native teardown."""
    return self._cleanup_problem() is None

  def _cleanup_problem(self):
    if not getattr(self, '_cleanup_started', False) or not getattr(self, '_closing', False):
      return 'FunctionFS cleanup has not completed; refusing to rebind'
    threads = (*getattr(self, '_cleanup_threads', ()), *getattr(self, '_close_threads', ()))
    if any(thread.is_alive() for thread in threads):
      return 'FunctionFS cleanup left an active reader/watchdog/endpoint closer; refusing to rebind'
    if getattr(getattr(self, '_aio_reader', None), 'context', None) is not None:
      return 'FunctionFS AIO cleanup incomplete; refusing to rebind'
    if getattr(self, '_request_writer', None) is not None:
      return 'FunctionFS native writer cleanup incomplete; refusing to rebind'
    if any(getattr(self, name, -1) not in (-1, None) for name in ('_state_fd', 'ep_in', 'ep_out', 'ep0')):
      return 'FunctionFS endpoint cleanup incomplete; refusing to rebind'
    gadget = getattr(self, 'gadget', None)
    if gadget is not None:
      try:
        bound = (Path(gadget) / 'UDC').read_text().strip()
      except OSError:
        return 'Cannot verify FunctionFS controller cleanup; refusing to rebind'
      if bound:
        return 'FunctionFS controller remains bound; refusing to rebind'
    return None

  def _widen_affinity(self):
    os.sched_setaffinity(0, set(range(min(4, os.cpu_count() or 1))))

  def _raise_reader_priority(self):
    # The short USB receive/copy worker is realtime, below modeld/DM.
    # Display workers remain normal priority. Existing camera/control/sensor
    # placements and priorities are untouched.
    os.sched_setscheduler(0, os.SCHED_FIFO, os.sched_param(1))


def parked_telemetry_reader():
  if not pv5_parked_dashcam.supported():
    return lambda **_: False
  from openpilot.common.params import Params
  params = sm = None
  next_poll = next_eligibility = 0
  last_car_params = None
  real_pv5 = False

  def requested(*, offroad_only=False):
    nonlocal params, sm, next_poll, next_eligibility, last_car_params, real_pv5
    now = time.monotonic_ns()
    if now >= next_eligibility:
      next_eligibility = now + 1_000_000_000
      try:
        if params is None:
          params = Params()
        opted_in = (params.get_bool(pv5_parked_dashcam.TELEMETRY_ONLY_PARAM)
                    and pv5_parked_dashcam.setting_enabled(params))
        raw = (params.get('CarParams') or params.get('CarParamsPersistent')) if opted_in else None
      except Exception:
        # Optional standby must not interrupt normal inference on a missing
        # Params directory or a native Params build without the new setting.
        raw = None
      if raw != last_car_params:
        last_car_params = raw
        real_pv5 = False
        if raw:
          from capnp import KjException
          from openpilot.cereal import car
          try:
            with car.CarParams.from_bytes(raw) as cp:
              real_pv5 = cp.brand == 'hyundai' and pv5_parked_dashcam.supported_for(cp)
          except (KjException, TypeError, ValueError):
            pass
      if real_pv5 and sm is None:
        from openpilot.cereal import messaging
        sm = messaging.SubMaster(['managerState', 'deviceState'])
        next_poll = 0
      elif not real_pv5:
        sm = None
    if sm is None:
      return False
    if now >= next_poll:
      sm.update(0)
      now = time.monotonic_ns()
      next_poll = now + 500_000_000
    if pv5_parked_dashcam.offroad_park_requested(sm, now):
      return True
    stamp = sm.logMonoTime['managerState']
    # Only manager owns the stop/restart decision. A missed car sample can
    # revoke the screen lease sooner without starting a parked engine warm-up.
    return (not offroad_only and real_pv5 and sm.valid['managerState'] and 0 < stamp <= now < stamp + pv5_parked_dashcam.MANAGER_LEASE_NS
            and sm['managerState'].pv5ParkTelemetryOnly)

  return requested


def serve_parked_display(client, peer, requested, params, *, offroad_requested=None):
  # A Jetson can reconnect after modeld has stopped. Keep the negotiated
  # display transport alive without requesting or warming an engine.
  if not host_attached():
    raise LinkError('Jetson disconnected before parked display')
  publisher = None
  if peer.get('carrot_host') == 'jetson' and peer.get(HUD_USB_CAPABILITY) is True:
    publisher = display_publisher(client, peer, lambda **_: Publisher(offroad_park=True, parked_only=True))
  next_status = 0.
  connected = None
  try:
    while host_attached() and requested():
      started = time.monotonic()
      if started >= next_status:
        client.last_state = client.state()
        hud_connected = publisher is not None and client.last_state.get('carrot_hud_connected') is True
        if hud_connected != connected:
          params.put_bool_nonblocking('ClusterHudConnected', hud_connected)
          connected = hud_connected
        publish('parked', peer=peer, telemetry=client.last_state, telemetry_updated=time.monotonic())
        next_status = started + 2.
      if publisher is not None and peer.get(HUD_USB_CAPABILITY) is True:
        publish_parked_hud(client, publisher, offroad_requested)
      time.sleep(max(.001, started + .05 - time.monotonic()))
  finally:
    if publisher is not None:
      publisher.close()
  if not host_attached():
    raise LinkError('Jetson disconnected during parked display')


def publish_parked_hud(client, publisher, offroad_requested):
  if offroad_requested is not None and offroad_requested():
    return publish_hud(client, publisher, include_media=False, parked_only=True, offroad_only=True)
  return publish_hud(client, publisher, include_media=False, parked_only=True)


def serve_local(listener, client, peer, wifi=None, parked_telemetry=None, *, resident_retry=None, offroad_requested=None):
  from blink_protocol import Sender as BlinkerSender
  factory = Publisher
  if peer.get('carrot_host') == 'jetson' and peer.get(HUD_USB_CAPABILITY) is True:
    factory = lambda **kwargs: Publisher(offroad_park=True, **kwargs)
  publisher = display_publisher(client, peer, factory)
  phase = PhasePublisher()
  blinker = None

  def set_parked(parked):
    nonlocal blinker
    if publisher is not None and hasattr(publisher, 'set_media_paused'):
      publisher.set_media_paused(parked)
    if parked:
      if blinker is not None:
        blinker.close()
        blinker = None
    elif blinker is None:
      blinker = BlinkerSender(client, peer)
    return blinker if blinker is not None and blinker.worker is not None else None

  try:
    _serve_local(listener, client, peer, publisher, phase, wifi, parked_telemetry=parked_telemetry,
                 set_parked=set_parked, resident_retry=resident_retry, offroad_requested=offroad_requested)
  finally:
    if blinker is not None:
      blinker.close()
    phase.close()
    if publisher is not None:
      publisher.close()


def select_n16_exact_map(client, params, peer):
  if not getattr(client, 'n16_exact_map_available', False):
    return False
  try:
    from openpilot.selfdrive.navigation.local_tiles import is_pv5
    enabled = peer.get('carrot_host') == 'jetson' and is_pv5(params.get('CarParams'))
  except Exception:
    enabled = False
  return client.select_n16_exact_map(enabled)


def jetson_nav_preview(spec, params, peer):
  if peer.get('carrot_host') != 'jetson':
    return None
  try:
    # Display-only capability. Do not relax negotiated projection or map codecs.
    shapes = spec.packed_shapes
    if (not spec.stateful or shapes.get('nav_map') != (1, 1, 256, 256)
        or shapes.get('navigation') != (1, 47)):
      return None
    from openpilot.cereal import car, messaging
    raw = params.get('CarParams')
    cp = messaging.log_from_bytes(raw, car.CarParams) if raw else None
    if cp is not None and cp.carFingerprint == 'KIA_PV5' and not cp.notCar:
      from openpilot.selfdrive.navigation.model_input_preview import JetsonNavInputPreview
      return JetsonNavInputPreview(spec, params)
  except Exception:
    # An optional local preview must never obstruct the inference connection.
    pass
  return None


def _serve_local(listener, client, peer, publisher, phase, wifi=None, blinker=None, parked_telemetry=None, set_parked=None,
                 *, resident_retry=None, offroad_requested=None):
  from openpilot.common.params import Params
  from openpilot.common.runtime_diagnostics import RuntimeDiagnostics
  from openpilot.common.swaglog import cloudlog
  params = Params()
  diagnostics = RuntimeDiagnostics('jetlinkd', cloudlog.event, peak_metric='usb_exchange_ms')
  from tools.jetlink.model_library import Client as ModelLibrary  # noqa: TID251 -- shared standalone host protocol
  library = ModelLibrary(peer)
  from openpilot.selfdrive.modeld.jetlink.park_update import Watcher as ParkUpdateWatcher
  park_update = ParkUpdateWatcher(peer, params, resident_retry=resident_retry)
  last_status = 0.
  last_ping = time.monotonic()
  telemetry_updated = 0.
  hud_connected = None
  spec = client.spec
  usb_display = publisher is not None and (peer.get('carrot_host') != 'jetson' or peer.get(HUD_USB_CAPABILITY) is True)
  requested = True
  follows_app = peer.get('protocol') == 3 and may_provision(peer, session_mode())
  idle_budget = IdleBudget()
  was_parked = None
  live_usb = (peer.get('carrot_host') == 'jetson' and session_mode() == 'usb'
              and peer.get('carrot_internal_update_v1') is True and Path('/TICI').is_file())
  stager = None
  if live_usb:
    from openpilot.common import pv5_live_switch
    from openpilot.selfdrive.modeld.jetlink import live_engine, pv5_ssd
    stager = pv5_ssd.Stager.connect(peer)
    # HELLO predates ensure_engine and ten successful reset inferences.
    peer = dict(peer, loaded=spec.sha256)
  next_live_check = 0.

  def reconcile_pick():
    # Use the USB owner's verified state before advertising ready on IPC.
    pv5_live_switch.reconcile(dict(state='ready', transport='usb', updated=time.monotonic(), peer=peer, sha256=spec.sha256))

  def display_idle(connection, parked=False):
    if not usb_display:
      return {}
    if parked:
      return publish_parked_hud(client, publisher, offroad_requested)
    return publish_idle_hud(client, publisher, idle_budget, connection,
                            navigation=bool(peer.get(NAVI_CAPABILITY)),
                            fast_receiver=peer.get(PUMP_CAPABILITY) is True)

  while host_attached():
    parked = parked_telemetry is not None and parked_telemetry()
    if parked and (not is_jetson(peer) or peer.get(HUD_USB_CAPABILITY) is not True):
      # Retire an independent legacy Wi-Fi/media worker before standby.
      # The next HELLO enters the status-only wait for this peer.
      raise PreparationDeferred('Host session paused while ignition is on in Park')
    if parked != was_parked:
      if set_parked is not None:
        blinker = set_parked(parked)
      last_status = 0.
    if not parked:
      if was_parked:
        client.last_state = client.state()
        check_loaded(client, client.last_state)
        telemetry_updated = last_ping = time.monotonic()
      if live_usb and was_parked is not False:
        reconcile_pick()
      park_update.tick(client)
      if live_usb and time.monotonic() >= next_live_check:
        next_live_check = time.monotonic() + .1
        updated = live_engine.switch(client, peer, host_attached, publish)
        if updated is not None:
          spec = updated
          peer = dict(peer, loaded=spec.sha256)
          reconcile_pick()
          telemetry_updated = last_ping = time.monotonic()
          last_status = 0.
          requested = True
    was_parked = parked
    if not parked and follows_app and requested and params.get_bool('IsOffroad') and not params.get_bool('IsOnroad'):
      # The App's Use Model must not compete with our old ENGINE_REQ.
      # HELLO clears that request without dropping the physical cable.
      fresh_peer = client.hello()
      check_loaded(client, fresh_peer)
      requested = False
    if time.monotonic() - last_status >= 1:
      if not parked:
        update_affinity()
      publish('parked' if parked else 'ready', spec=None if parked else spec,
              peer=peer, telemetry=client.last_state, telemetry_updated=telemetry_updated)
      last_status = time.monotonic()
    try:
      if hasattr(listener, 'settimeout'):
        listener.settimeout(1. / (2 * getattr(publisher, 'target_fps', 10)))
      connection, _ = listener.accept()
    except TimeoutError:
      if not parked:
        library.idle(client, params)
        if stager is not None:
          stager.idle(client, params)
        if blinker is not None:
          blinker.send(client)
        if wifi is not None:
          wifi.send(client)
      display_idle(listener, parked)
      if time.monotonic() - last_ping > 2:
        client.last_state = client.state()
        if not parked:
          check_loaded(client, client.last_state)
        telemetry_updated = time.monotonic()
        last_ping = time.monotonic()
      continue
    with connection:
      if parked or (parked_telemetry is not None and parked_telemetry()):
        continue  # Return ownership to modeld only after the parked lease ends.
      connection.settimeout(.5)
      from jetlink import deferred_map
      reader = PacketReader(REQUEST.size + spec.warped_nbytes + spec.wire_packed_nbytes + deferred_map.META.size)
      from openpilot.selfdrive.modeld.jetlink import shared_input
      shared = None
      nav_preview = None
      first_request = True
      try:
        if not requested:
          check_loaded(client, client.state())
          result = client.ensure_engine(spec.sha256, spec.nbytes, frame_skip=spec.frame_skip, build_timeout=30)
          if result.to_dict() != spec.to_dict():
            raise ModelChanged('Jetlink model contract changed before local inference')
          requested = True
        from jetlink import output_projection as projection
        compact_reply = client.output_projection_available
        deferred_available = bool(getattr(client, 'deferred_map_available', False))
        hello = {'spec': spec.to_dict(), 'peer': peer, shared_input.CAPABILITY: shared_input.supported()}
        if live_usb and spec.sha256 != JETSON_SPEC.sha256:
          hello['pv5_live_only'] = True
        from jetlink import parallax_wire as px
        if spec.sha256 == px.MODEL_SHA:
          hello[px.CAPABILITY] = px.SPEC_SHA
        wide_labels_available = getattr(client, 'wide_labels_available', False)
        lane_available = getattr(client, 'lane_review_available', False)
        color_available = getattr(client, 'lane_color_available', False)
        if color_available:
          hello[LANE_COLOR_CAPABILITY] = True
        if lane_available:
          hello[LANE_REVIEW_CAPABILITY] = True
        wide_yolo_preview_available = wide_labels_available and getattr(client, 'wide_yolo_preview_available', False)
        if wide_labels_available:
          hello[WIDE_LABELS_CAPABILITY] = True
        if wide_yolo_preview_available:
          hello[WIDE_YOLO_PREVIEW_CAPABILITY] = True
        if compact_reply:
          hello[projection.IPC_CAPABILITY] = projection.descriptor(kr=projection.kr_eligible(spec))
        if deferred_available:
          hello[deferred_map.IPC_CAPABILITY] = deferred_map.descriptor(kr=projection.kr_eligible(spec))
          if select_n16_exact_map(client, params, peer):
            hello[deferred_map.EXACT_CAPABILITY] = deferred_map.descriptor(exact=True)
        nav_preview = jetson_nav_preview(spec, params, peer)
        if nav_preview is not None:
          client.retain_nav_pixels = True
          if client.map_sender is not None:
            client.map_sender.retain_pixels = True
        send(connection, json.dumps(hello).encode())
        while host_attached():
          if diagnostics.enabled:
            loop_started = time.monotonic()
            cpu_started = time.thread_time()
          park_update.tick(client)
          if time.monotonic() - last_status >= 1:
            update_affinity()
            if publisher is not None:
              connected = bool((client.last_state or {}).get('carrot_hud_connected'))
              if connected != hud_connected:
                params.put_bool_nonblocking('ClusterHudConnected', connected)
                hud_connected = connected
            publish('ready', spec=spec, peer=peer, timings=list(client.last_timings),
                    telemetry=client.last_state, telemetry_updated=telemetry_updated,
                    navigation_tail=getattr(publisher, 'tail_stats', {}))
            last_status = time.monotonic()
          if diagnostics.enabled:
            receive_started = time.monotonic()
          try:
            target_fps = getattr(publisher, 'target_fps', 10)
            if usb_display and not request_ready(connection, 1. / (2 * target_fps)):
              # A ready model request always wins. Poll before the original
              # complete-packet read: never shorten its partial-read deadline.
              if (parked_telemetry is not None
                  and (idle_budget.last_model is None or time.monotonic() - idle_budget.last_model > .5)
                  and parked_telemetry()):
                break
              display_idle(connection)
              if (time.monotonic() - last_ping > 2
                  and (idle_budget.last_model is None or time.monotonic() - idle_budget.last_model > .5)
                  and not request_ready(connection, 0.)):
                client.last_state = client.state()
                check_loaded(client, client.last_state)
                telemetry_updated = time.monotonic()
                last_ping = time.monotonic()
              continue
            request = reader.receive(connection)
          except TimeoutError:
            if parked_telemetry is not None and parked_telemetry():
              break
            if blinker is not None:
              blinker.send(client)
            if wifi is not None:
              wifi.send(client)
            display_idle(connection)
            if time.monotonic() - last_ping > 2:
              client.last_state = client.state()
              check_loaded(client, client.last_state)
              telemetry_updated = time.monotonic()
              last_ping = time.monotonic()
            continue
          if parked_telemetry is not None and parked_telemetry():
            break
          received = time.monotonic()
          idle_budget.model_started(received)
          if first_request and bytes(request) == shared_input.SETUP:
            first_request = False
            shared = shared_input.Reader.offer(connection, spec)
            send(connection, shared.nonce)
            continue
          first_request = False
          if diagnostics.enabled:
            wire_request_bytes = 4 + len(request)
          nav_meta = None
          base_sizes = [REQUEST.size + spec.warped_nbytes + spec.wire_packed_nbytes]
          if shared is not None:
            base_sizes.append(shared_input.TOKEN.size)
          for base_size in base_sizes:
            if len(request) == base_size + deferred_map.META.size:
              nav_meta = deferred_map.META.unpack_from(request, base_size)
              request = request[:base_size]
              break
          shared_request = shared is not None and len(request) == shared_input.TOKEN.size
          if shared_request:
            frame, reset, source_sof, images, packed = shared.read(request)
          else:
            if len(request) != REQUEST.size + spec.warped_nbytes + spec.wire_packed_nbytes:
              raise ValueError('invalid local inference request')
            frame, reset, source_sof = REQUEST.unpack_from(request)
            images = np.frombuffer(request, np.uint8, spec.warped_nbytes, REQUEST.size).reshape(spec.warped_shape)
            packed = np.frombuffer(request, np.float32, spec.wire_packed_nelem, REQUEST.size + spec.warped_nbytes)
          lane_flags = reset & (LANE_LEFT_IPC | LANE_RIGHT_IPC)
          color = bool(reset & LANE_COLOR_IPC)
          side = lane_flags // LANE_LEFT_IPC
          invalid_lane = (not color_available or not side) if color else (side and (not lane_available or side == 3))
          if (reset not in range(256) or invalid_lane or (side and reset & 1) or
              (reset & WIDE_LABELS_IPC_FLAG and not wide_labels_available) or
              (reset & WIDE_YOLO_PREVIEW_IPC_FLAG and not (wide_yolo_preview_available and reset & WIDE_LABELS_IPC_FLAG)) or
              (reset & projection.IPC_FLAG and not compact_reply) or
              bool(reset & deferred_map.IPC_FLAG) != (nav_meta is not None) or
              (nav_meta is not None and not deferred_available)):
            raise ValueError('invalid reset flag')
          client.project_output = bool(reset & projection.IPC_FLAG)
          if not pv5_fast.finite(packed):
            raise ValueError('invalid local model context')
          started = time.monotonic()
          map_options = {'nav_metadata': nav_meta} if nav_meta is not None else {}
          if lane_flags:
            map_options['lane_color_side' if color else 'lane_review_side'] = side
          if reset & WIDE_LABELS_IPC_FLAG:
            map_options['wide_labels'] = True
          if reset & WIDE_YOLO_PREVIEW_IPC_FLAG:
            map_options['wide_yolo_preview'] = True
          sample_nav = nav_preview is not None and nav_preview.due(int(received * 1e9))
          if sample_nav and shared_request:
            map_options['capture_inline_nav'] = True
            map_options['retain_inline_nav_pixels'] = nav_preview.preview_requested
          feed = getattr(client, '_view_source', None)
          if feed is not None:
            feed.sof = int(source_sof)
          seq = client.infer_begin(images, packed, frame, reset=bool(reset & 1), want_state=(frame % 20 == 0), **map_options)
          sent = time.monotonic()
          if peer.get('carrot_host') == 'jetson':
            phase.sent(source_sof)
          if diagnostics.enabled:
            phase_done = time.monotonic()
          # flush_map may replace the selected reference with the next frame's
          # image. Keep the immutable original cache entry for this sample.
          deferred_sample = sample_nav and client.last_map_used
          sent_map = client.map_sender.cached if deferred_sample else None
          map_bytes = client.flush_map() if nav_meta is not None else 0
          if diagnostics.enabled:
            map_done = time.monotonic()
          # Nothing display-only may run between submit and reply to modeld.
          # A faster GPU must never wait behind a slow HUD snapshot/media write.
          previous_state = client.last_state
          output = client.infer_end(seq)
          if diagnostics.enabled:
            receive = getattr(getattr(client, 't', None), 'last_receive', None) or {}
            receive_metrics = {f'response_reader_{key}_max_ms': receive[key] * 1000
                               for key in ('prepare', 'read_wait', 'handoff') if key in receive}
          check_loaded(client, client.last_state)
          if client.last_state is not previous_state:
            telemetry_updated = time.monotonic()
          completed = time.monotonic()
          idle_budget.completed(completed, completed - started)
          shared_nav = None
          if sample_nav and shared_request:
            try:
              shared_nav = packed[nav_preview.navigation_slice].copy()
            except MemoryError:
              pass
          try:
            lane_tail = ()
            if color:
              lane_tail = (pack_color_result(client.last_color_review),)
            elif lane_flags:
              lane_tail = (pack_lane_result(client.last_lane_review),)
            send_parts(connection, REPLY.pack(frame, *client.last_timings), output, *lane_tail)
          finally:
            # Preserve the send/response split even when modeld already timed
            # out and the local reply raises BrokenPipeError.
            if completed - started > .05:
              log.warning('USB frame %d: send %.1f response %.1f IPC %.1f ms', frame,
                          (sent-started)*1000, (completed-sent)*1000, (time.monotonic()-completed)*1000)
          replied = time.monotonic()
          if feed is not None:
            feed.record(started, sent, completed, client)
          if sample_nav:
            try:
              inline_map = client.preview_inline_map if shared_request and not deferred_sample else None
              have_map = ('pixels' in sent_map if sent_map is not None else not shared_request or inline_map is not None)
              have_navigation = not shared_request or shared_nav is not None
              if have_map and have_navigation and idle_budget.allowed(replied) and not request_ready(connection, 0.):
                nav_preview.publish(nav_preview.sample(packed, int(received * 1e9), int(completed * 1e9),
                                                       shared_nav=shared_nav, inline_map=inline_map,
                                                       deferred_cache=sent_map, metadata=nav_meta))
            except Exception:
              # Optional display data must not interfere with the active connection.
              nav_preview.next_sample = int(replied * 1e9) + 1_000_000_000
            finally:
              if shared_request:
                client.preview_inline_map = None
          if blinker is not None:
            blinker.send(client)
          # Reply first. If the next model request is already queued, or this
          # exchange used its budget, skip display work altogether.
          display_metrics = display_idle(connection)
          if diagnostics.enabled:
            tail_done = time.monotonic()
          if wifi is not None:
            wifi.send(client)
          # Record in rlog as well as stderr. Receive time includes normal idle
          # waiting; the reply tail may delay admission of the NEXT request.
          if diagnostics.enabled:
            finished = time.monotonic()
            diagnostics.record(
              context={'frame_id': frame, 'usb_seq': seq},
              housekeeping_ms=(receive_started-loop_started)*1000,
              ipc_receive_ms=(received-receive_started)*1000,
              ipc_request_bytes=wire_request_bytes,
              ipc_shared_input=int(shared_request),
              request_parse_ms=(started-received)*1000,
              usb_send_ms=(sent-started)*1000,
              request_bytes=getattr(client, 'last_request_bytes', spec.infer_req_nbytes),
              phase_ms=(phase_done-sent)*1000,
              map_stage_ms=(map_done-phase_done)*1000,
              map_stage_bytes=map_bytes,
              map_deferred_used=int(nav_meta is not None and getattr(client, 'last_map_used', False)),
              hud_ms=(map_done-phase_done)*1000,  # Legacy metric includes map staging.
              usb_response_ms=(completed-map_done)*1000,
              # Display runs only after this frame's IPC reply. Its idle tail
              # must not be attributed to this frame's inference exchange.
              usb_exchange_ms=(completed-started)*1000,
              submit_to_response_ms=(completed-sent)*1000,
              display_early_media_ms=0.,
              display_early_media_bytes=0,
              ipc_reply_ms=(replied-completed)*1000,
              display_tail_ms=(tail_done-replied)*1000,
              wifi_tail_ms=(finished-tail_done)*1000,
              server_gpu_ms=client.last_timings[0]/1000,
              server_queue_ms=client.last_timings[1]/1000,
              server_total_ms=client.last_timings[2]/1000,
              loop_ms=(finished-loop_started)*1000,
              thread_cpu_ms=(time.thread_time()-cpu_started)*1000,
              **display_metrics,
              **receive_metrics,
            )
      except RuntimeHandoff:
        raise
      except (ConnectionError, BrokenPipeError, ValueError) as exc:
        log.info('local client ended: %s', exc)
      finally:
        if nav_preview is not None:
          client.retain_nav_pixels = False
          if client.map_sender is not None:
            client.map_sender.retain_pixels = False
            if client.map_sender.cached is not None:
              client.map_sender.cached.pop('pixels', None)
          nav_preview.close()
        if shared is not None:
          shared.close()
    last_ping = time.monotonic()


def initial_protocol(mode):
  # The pinned Parallax and PV5 USB runtimes and their boot updaters speak v2.
  # Auto's separate iOS TCP HELLO still always starts at v3.
  from jetlink.parallax_wire import MODEL_SHA
  from openpilot.common.big_model_catalog import last_vehicle_is_pv5
  choice = ProtocolChoice()
  if choice.automatic and mode in ('usb', 'auto'):
    if ((mode == 'usb' and JETSON_SPEC.sha256 == MODEL_SHA)
        or (last_vehicle_is_pv5() and selected_pv5_usb_release() is not None)):
      choice.version = 2
  return choice


def main():
  global TRANSPORT_MODE, SESSION_MODE, ACTIVE_UDC, SESSION_DETACHED
  logging.basicConfig(level=logging.INFO)
  TRANSPORT_MODE = transport_mode()
  SESSION_MODE = TRANSPORT_MODE
  ACTIVE_UDC, SESSION_DETACHED = None, False
  protocol = initial_protocol(TRANSPORT_MODE)
  if TRANSPORT_MODE in ('ios', 'android'):
    if protocol.version != 3:
      raise ValueError('Phone Jetlink mode requires protocol 3')
    protocol.automatic = False
  # Like modeld, do not let cyclic GC scan the manager's inherited object graph
  # while an inference reply is due. Collect between USB sessions instead.
  gc.disable()
  # The manager forks us with its large, long-lived Python object graph.
  # Session cleanup must not dirty all those shared pages on the first plug-in.
  # Freeze only once, before creating any USB session; new session cycles still
  # participate in the existing between-session collections below.
  gc.freeze()
  os.sched_setscheduler(0, os.SCHED_OTHER, os.sched_param(0))
  os.sched_setaffinity(0, set(range(min(4, os.cpu_count() or 1))))
  lock = open('/dev/shm/carrot-jetlink.lock', 'w')
  fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
  Path(SOCKET).unlink(missing_ok=True)
  listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
  listener.bind(SOCKET)
  os.chmod(SOCKET, 0o600)
  listener.listen(1)
  listener.settimeout(.05)
  peer = None
  owner = cable = None
  cleanup_error = None
  usb_probes = 0
  usb_mode = None
  tcp_seen = False
  mobile_unavailable = False
  startup = ConnectionStartup()
  from openpilot.selfdrive.modeld.jetlink.park_update import ResidentRetry, wait_for_running_update
  resident_retry = ResidentRetry()
  usb_power = UsbInputPower()
  parked_telemetry = parked_telemetry_reader()
  parked_telemetry()  # Subscribe before USB HELLO so an already-parked reconnect sees hardwared.
  try:
    while True:
      usb_power.step()
      if not usb_power.protected:
        # PV5 always uses independent main power. Fail only the optional link.
        publish('blocked', peer=None, error=usb_power.error)
        time.sleep(1)
        continue
      update_affinity()
      if cleanup_error:
        if isinstance(cleanup_error, CleanupFailure) and cleanup_error.poll(time.monotonic()):
          # All old workers, native buffers, endpoint closers and UDC ownership
          # are gone. A new owner still performs HELLO, prepare and reset warmup.
          log.info('Jetlink cleanup verified complete; retrying a fresh session')
          cleanup_error = None
          owner = cable = peer = None
          usb_probes, usb_mode, tcp_seen = 0, None, False
          ACTIVE_UDC, SESSION_DETACHED = None, False
          SESSION_MODE = TRANSPORT_MODE
          publish('retrying', peer=None, preparation={'stage': 'cleanup-complete'})
          continue  # Recheck the USB input-power policy before opening anything.
        publish('blocked', peer=None, error=cleanup_error)
        time.sleep(1)  # Keep status fresh while ownership is rechecked every 5s.
        continue
      if SESSION_DETACHED or not host_attached():
        if not _role_attached():
          resident_retry = ResidentRetry()
        from openpilot.common.params import Params
        road_params = Params()
        startup.absent(offroad=road_params.get_bool('IsOffroad'), onroad=road_params.get_bool('IsOnroad'))
        if owner is not None or cable is not None:
          cleanup_error = close_resources(cable, owner)
          owner = cable = None
        peer = None
        SESSION_MODE = TRANSPORT_MODE
        usb_probes, usb_mode, tcp_seen = 0, None, False
        mobile_unavailable = False
        ACTIVE_UDC, SESSION_DETACHED = None, False
        # Forget a previous host's wire choice after a physical detach.
        protocol = initial_protocol(TRANSPORT_MODE)
        if TRANSPORT_MODE in ('ios', 'android'):
          protocol.automatic = False
        if cleanup_error:
          continue
        hint = {}
        if TRANSPORT_MODE in ('auto', 'ios', 'android'):
          hint['preparation'] = {'stage': 'usb-role', 'message': 'Phone must host USB; use a powered USB 3 hub or adapter'}
        publish('waiting', peer=peer, **hint)
        time.sleep(1)
        continue
      client = None
      park_feed = view_process = None
      wifi = None
      transport = None
      usb_priority = UsbCompletionPriority()
      preparing = False
      handed_off = False
      matched_pv5_usb = ready = quick_retry = False
      startup.begin(time.monotonic())
      try:
        publish('connecting', peer=peer, protocol=protocol.version)
        gc.collect()
        if owner is None:
          # Optional iOS networking must not make existing bulk USB depend on
          # NCM, dnsmasq or a firewall backend. Cleanup is verified below first.
          publish('connecting', peer=peer, preparation={'stage': 'usb-setup'})
          setup_gadget('usb' if mobile_unavailable else TRANSPORT_MODE)
          udc = next(Path('/sys/class/udc').iterdir()).name
          owner = CarrotTransport('/dev/ffs-jetlink', gadget=GADGET, udc=udc)
          if TRANSPORT_MODE in ('auto', 'ios') and not mobile_unavailable:
            cable = MobileCable(owner)
            publish('connecting', peer=peer, preparation={'stage': 'network-setup'})
            cable.start()
            if TRANSPORT_MODE == 'auto':
              log.warning('%s', AutoTransport.diagnostic)
        else:
          udc = owner.bound_udc
        transport = owner
        if TRANSPORT_MODE == 'auto' and usb_mode is not None:
          SESSION_MODE = usb_mode
        elif TRANSPORT_MODE in ('auto', 'ios') and not mobile_unavailable:
          limit = 2 if protocol.automatic else 1
          arbitration = (AutoTransport(owner, cable, allow_usb=not tcp_seen,
                                       grace=AutoTransport.RETRY_GRACE if usb_probes >= limit else None)
                         if TRANSPORT_MODE == 'auto' else None)
          while host_attached():
            try:
              if arbitration is not None:
                transport, SESSION_MODE = arbitration.accept(timeout=1.)
                if transport is owner and usb_probes >= limit:
                  usb_probes = 0
                if transport is not owner:
                  # A decisive dial locks this attachment to NCM even if its
                  # HELLO fails or the App takes a long time to redial.
                  tcp_seen = True
              else:
                transport = cable.accept(timeout=1.)
              break
            except (TimeoutError, LinkTimeout):
              message = ''
              if arbitration:
                message = ('NCM selected; waiting for the App to redial, without USB probing' if tcp_seen else
                           arbitration.fallback_diagnostic if usb_probes >= limit else arbitration.diagnostic)
              hint = {'preparation': {'stage': 'transport-selection', 'message': message}} if arbitration else {}
              publish('connecting', peer=None, protocol=protocol.version, **hint)
          else:
            raise LinkError('Cable disconnected before a transport was selected')
        wire_protocol = protocol
        if session_mode() == 'ios':
          if not protocol.automatic and protocol.version != 3:
            raise ValueError('Selected iOS cable requires protocol 3')
          wire_protocol = ProtocolChoice('3')
        transport.protocol_version = wire_protocol.version
        from openpilot.common.big_model_catalog import lab_active
        if transport is owner and wire_protocol.version == 2 and lab_active():
          from jetlink.park_client import ParkFeed
          park_feed = ParkFeed()
        client = JetlinkClient(transport, name='carrot-jetlink', allow_output_projection=True, shadow_view_source=park_feed,
                               allow_request_chunks=os.getenv('JETLINK_REQUEST_CHUNKS', '1') != '0')
        client.pv5_rust = os.environ.get('PV5_RUST_MANAGED') == '1' and os.environ.get('PV5_RUST_FAST') == '1'
        if TRANSPORT_MODE == 'auto' and transport is owner and usb_mode is None and not mobile_unavailable:
          usb_probes += 1
          publish('connecting', peer=None, preparation={'stage': 'usb-probe',
                  'message': f'Bounded USB HELLO probe {usb_probes}/{limit}, protocol {wire_protocol.version} (3 seconds); failure re-enumerates NCM'})
          peer = probe_usb(client, wire_protocol)
        else:
          peer = greet(client, wire_protocol)
        preparing = True
        if TRANSPORT_MODE == 'auto':
          selected = classify_auto_peer(peer, 'tcp' if transport is not owner else 'usb')
          if selected is None and transport is owner and legacy_usb_peer(peer):
            selected = 'usb'
          if selected is None:
            raise ValueError('Unrecognized Jetlink App HELLO on the selected auto transport')
          SESSION_MODE = selected
          if transport is owner:
            usb_mode = selected
        speed = (Path('/sys/class/udc') / udc / 'current_speed').read_text().strip()
        validate_speed(speed, TRANSPORT_MODE, peer=peer, selected=session_mode())
        ACTIVE_UDC = udc
        matched_pv5_usb = (transport is owner and session_mode() == 'usb'
                           and same_pv5_usb_release(peer))
        from openpilot.common.params import Params
        params = Params()
        def peer_parked():
          return parked_telemetry(offroad_only=not is_jetson(peer))

        def offroad_requested():
          return parked_telemetry(offroad_only=True)

        def wait_for_park_exit():
          if peer_parked():
            serve_parked_display(client, peer, peer_parked, params, offroad_requested=offroad_requested)

        wait_for_park_exit()
        if peer.get(WIFI_CAPABILITY) is True:
          # Keep provisioning in the worker and pump it during normal operation.
          # A matching release can start its USB checks while the worker runs.
          started = time.monotonic()
          wait_wifi = not (matched_pv5_usb or same_signed_release(peer))
          wifi = WifiPublisher()
          wifi.send(client, initial=wait_wifi)
          log.info('jetlink_boot wifi_wait=%s seconds=%.3f gate=%s', wait_wifi, time.monotonic()-started,
                   peer.get(BOOT_UPDATE_CAPABILITY) is True)
        wait_for_boot_update(client, peer, wifi, host_attached, publish)
        wait_for_running_update(client, peer, params, host_attached, publish, wifi=wifi, resident_retry=resident_retry)
        publish('loading', peer=peer)
        from openpilot.selfdrive.modeld.jetlink.contracts import JETSON_SPEC
        from openpilot.selfdrive.modeld.jetlink.update_permission import Permission, wait_for_permission
        setup_permission = Permission(params, allow_parked=(peer.get('engine_state') == 'none'
                                                           and 'loaded' in peer and peer['loaded'] is None),
                                      allow_internal=peer.get('carrot_internal_update_v1') is True) if is_jetson(peer) else None
        from openpilot.selfdrive.modeld.jetlink.live_engine import resume_spec
        expected_spec = resume_spec(peer, JETSON_SPEC) if setup_permission is not None else JETSON_SPEC
        needs_setup = setup_permission is not None and peer.get('loaded') != expected_spec.sha256
        def setup_allowed(permission=setup_permission, current=params):
          return not peer_parked() and (permission.allowed() if permission is not None else (
            current.get_bool('IsOffroad') and not current.get_bool('IsOnroad')))
        last_progress = 0.

        def progress(stage, fraction, message, current_peer=peer):
          nonlocal last_progress
          if time.monotonic() - last_progress >= 1:
            publish('loading', peer=current_peer, preparation={'stage': stage, 'fraction': fraction, 'message': str(message)[:160]})
            last_progress = time.monotonic()

        client.pv5_app = pv5_app_session(peer, session_mode(), params)
        peer = wait_for_selection(client, peer, progress, wait_for_park_exit)
        if needs_setup:
          legacy_receiver = legacy_usb_receiver_required(peer)
          def waiting_for_park(report=progress, current_wifi=wifi, current_client=client):
            wait_for_park_exit()
            if legacy_receiver and setup_permission.reason == 'boot_receiver_required':
              publish('updating', peer=peer, host_update={'state': 'receiver_required'})
            else:
              report('waiting-park', None, 'Jetson setup waits for fresh Park and zero speed')
            if current_wifi is not None:
              current_wifi.send(current_client)
            current_client.state()
          wait_for_permission(setup_permission, host_attached, waiting_for_park)
        wait_for_park_exit()
        prepare(client, peer, setup_allowed,
                host_attached, progress, mode=session_mode(), jetson_spec=expected_spec)
        spec = client.spec
        if spec is None:
          raise ValueError('Jetlink preparation completed without a model spec')
        # Volatile parked diagnostic only until native cancellation/latency is
        # verified. Other peers and all ordinary boots retain serial reads.
        if (peer.get('carrot_host') == 'jetson' and transport is owner
            and Path('/dev/shm/carrot-jetlink-aio-test').is_file()):
          owner.enable_read_pipeline()
        # Warm independently of camera/modeld; every real session resets state.
        usb_priority.start(peer, bulk_usb=transport is owner)
        def check_warmup():
          wait_for_park_exit()
          if needs_setup and not setup_allowed():
            raise PreparationDeferred('Jetson setup requires fresh Park/zero-speed state or offroad')

        from jetlink import parallax_wire as px
        if px.V8 and spec.sha256 == px.MODEL_SHA and params.get_int('CarrotCruiseMode') in (1, 2, 3):
          from openpilot.selfdrive.modeld.jetlink.noo_v8 import warm_parallax
          log.warning('Jetlink v8 synthetic Parallax warmup before IPC: %s', warm_parallax(client, check_warmup))
        else:
          for frame in range(10):
            check_warmup()
            client.infer(np.zeros(spec.warped_shape, np.uint8), np.zeros(spec.wire_packed_nelem, np.float32), frame, reset=True)
        if needs_setup and not setup_allowed():
          raise PreparationDeferred('Jetson setup permission expired')
        log.info('Jetlink ready: %s', peer)
        startup.ready_once = True
        ready = True
        if (park_feed is not None and park_feed.sock is not None and getattr(client, '_views_negotiated', False)
            and peer.get('carrot_host') == 'jetson' and transport is owner):
          try:
            import subprocess
            view_process = subprocess.Popen([sys.executable, '-B', '-m', 'openpilot.selfdrive.modeld.jetlink.owner_views',
                                             str(os.getpid()), str(peer['carrot_source_commit'])],
                                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
          except Exception:
            log.warning('Optional owner view observer unavailable')
        if is_jetson(peer):
          from openpilot.common.jetlink_maintenance import lease
          lease().release()
        if is_jetson(peer):
          serve_local(listener, client, peer, wifi, parked_telemetry, resident_retry=resident_retry,
                      offroad_requested=offroad_requested)
        else:
          serve_local(listener, client, peer, wifi, peer_parked)
      except RuntimeHandoff as exc:
        handed_off = True
        quick_retry = matched_pv5_usb
        log.info('%s', exc)
        publish('connecting', peer=peer, preparation={'stage': exc.stage})
      except BootReceiverRequired as exc:
        log.info('%s', exc)
        publish('updating', peer=peer, host_update={'state': 'receiver_required'})
      except PreparationDeferred as exc:
        log.info('%s', exc)
        publish('loading', peer=peer, preparation={'stage': 'waiting', 'message': str(exc)})
      except UnsafeCleanupError as exc:
        log.exception('Jetlink constructor cleanup was unsafe')
        cleanup_error = CleanupFailure(f'Unsafe Jetlink cleanup; waiting for verified release: {exc}', (exc.check,))
        publish('blocked', peer=None, error=cleanup_error)
      except MobileLinkError as exc:
        log.exception('Jetlink cable setup failed')
        if TRANSPORT_MODE == 'auto' and not mobile_unavailable:
          mobile_unavailable = True
          error = str(exc) if '[adb-handoff:' in str(exc) else f'iOS/NCM unavailable; retrying bulk USB after verified cleanup: {exc}'
          publish('retrying', peer=None, error=error[:300])
        else:
          publish('retrying', peer=None, error=str(exc)[:300])
      except Exception as exc:
        quick_retry = (matched_pv5_usb and (ready or peer.get(BOOT_UPDATE_CAPABILITY) is True)
                       and isinstance(exc, (LinkError, ConnectionError, TimeoutError)))
        if startup.waiting(exc, now=time.monotonic(), preparing=preparing):
          log.info('Waiting for initial Jetlink handshake: %s', exc)
          publish('connecting', peer=peer, error=str(exc)[:300], preparation={'stage': 'waiting-host'})
        else:
          log.exception('Jetlink connection failed')
          publish('retrying', peer=peer, error=str(exc)[:300])
      finally:
        if park_feed is not None:
          park_feed.close()
        if view_process is not None and view_process.poll() is None:
          try:
            view_process.terminate()
            view_process.wait(timeout=.2)
          except Exception:
            pass
        ACTIVE_UDC = None
        if client is not None and client.last_state is not None and 'carrot_hud_connected' in client.last_state:
          from openpilot.common.params import Params
          try:
            Params().put_bool_nonblocking('ClusterHudConnected', False)
          except Exception:
            log.exception('Jetlink HUD cleanup failed')
        cleanup_error = CleanupFailure.combine(close_resources(usb_priority, wifi, client), cleanup_error)
        if client is None and transport is not owner:
          cleanup_error = CleanupFailure.combine(close_resources(transport), cleanup_error)
        if TRANSPORT_MODE not in ('auto', 'ios'):
          if client is None:
            cleanup_error = CleanupFailure.combine(close_resources(owner), cleanup_error)
          owner = None
        elif transport is owner or cable is None or getattr(cable, 'listener', None) is None:
          # Failed startup is not a valid persistent listener. Do not retry a
          # gadget whose cleanup could not prove the previous owner is gone.
          cleanup_error = CleanupFailure.combine(close_resources(cable, owner), cleanup_error)
          cable = owner = None
        peer = None
        SESSION_MODE = TRANSPORT_MODE
      time.sleep(.25 if handed_off and TRANSPORT_MODE == 'usb' else startup.retry_delay(
        now=time.monotonic(), matched_pv5_usb=quick_retry and cleanup_error is None))
  finally:
    close_resources(cable, owner, listener)
    Path(SOCKET).unlink(missing_ok=True)
    publish('stopped')


def close_resources(*resources):
  """Keep every failed ownership proof; unknown failures require manual repair."""
  failures = []
  checks = []
  for resource in resources:
    if resource is not None:
      try:
        resource.close()
      except Exception as exc:
        log.exception('Jetlink %s cleanup failed', type(resource).__name__)
        failures.append(f'{type(resource).__name__}: {exc}')
        checks.append(exc.check if isinstance(exc, UnsafeCleanupError) else None)
  if not failures:
    return None
  action = 'waiting for verified release' if all(callable(check) for check in checks) else 'restart/reboot offroad before retrying'
  return CleanupFailure(f'Unsafe Jetlink cleanup; {action}: ' + '; '.join(failures), checks)


def session_mode():
  return SESSION_MODE if TRANSPORT_MODE == 'auto' else TRANSPORT_MODE


def legacy_usb_peer(peer):
  if not (isinstance(peer, dict) and type(peer.get('protocol')) is int and peer['protocol'] in (2, 3)):
    return False
  # The signed-update bootstrap intentionally has no inference backend/device.
  # It must reach Wi-Fi provisioning and wait_for_boot_update before model setup.
  if peer.get('carrot_host') == 'jetson' and peer.get(BOOT_UPDATE_CAPABILITY) is True:
    return True
  return (peer.get('carrot_host') in (None, 'jetson') and peer.get('backend') == 'trt'
          and isinstance(peer.get('device'), str) and 'orin' in peer['device'].lower())


def probe_usb(client, protocol, timeout=3.):
  """Bound endpoint readiness, every write and HELLO receive; never parallel TCP."""
  client.t._probe_deadline = time.monotonic() + timeout
  try:
    return greet(client, protocol, timeout=timeout)
  finally:
    client.t._probe_deadline = None


def validate_speed(speed, mode, peer=None, selected=None):
  accepted = ('super-speed', 'super-speed-plus')
  phone_or_mac = mode in ('ios', 'android')
  if mode == 'auto':
    path = 'tcp' if selected == 'ios' else 'usb'
    phone_or_mac = classify_auto_peer(peer, path) is not None
  if phone_or_mac:
    accepted += ('high-speed',)
  if speed not in accepted:
    raise RuntimeError(f'Unsupported USB speed {speed!r} for {mode}; use a USB 3 data cable')
  if mode == 'auto' and speed == 'high-speed':
    log.warning('Recognized %s App is using USB 2; real-time throughput is not guaranteed', selected)


def pv5_app_session(peer, mode, params):
  if peer.get('protocol') != 3 or not may_provision(peer, mode) or not callable(getattr(params, 'get', None)):
    return False
  from openpilot.selfdrive.navigation.local_tiles import is_pv5
  try:
    return is_pv5(params.get('CarParams') or params.get('CarParamsPersistent'))
  except (OSError, RuntimeError, ValueError):
    return False


def wait_for_selection(client, peer, progress, wait_for_park_exit=None):
  if peer.get('protocol') != 3 or not may_provision(peer, session_mode()):
    return peer
  while peer.get('loaded') is None and app_pick(client, peer) is None:
    if not host_attached():
      raise PreparationDeferred('Jetlink host disconnected before App model preparation')
    if wait_for_park_exit is not None:
      wait_for_park_exit()
    progress('app-selection', None, 'With ignition off, select Use Model in the Jetlink App')
    time.sleep(1)
    current = client.state()
    if not isinstance(current, dict) or 'loaded' not in current:
      raise ValueError('Jetlink App did not report its loaded model')
    peer = dict(peer, loaded=current['loaded'])
    if app_pick(client, current) is not None:
      peer['pick'] = current['pick']
  return peer


def greet(client, protocol, timeout=None):
  try:
    return client.hello() if timeout is None else client.hello(timeout=timeout)
  except LinkError:
    attempted = protocol.version
    protocol.handshake_failed()
    log.warning('Jetlink HELLO failed using protocol %d; next fresh session will use %d',
                attempted, protocol.version)
    raise


if __name__ == '__main__':
  main()
