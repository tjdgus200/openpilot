"""Keep USB provisioning alive while a Jetson checks/updates its boot release."""
from pathlib import Path
import time
from openpilot.selfdrive.modeld.jetlink.update_permission import Permission, bulk_scheduling, wait_for_permission
from openpilot.common.jetlink_update_failure import FAILURE_STAGES, failure_fields, host_failure
from openpilot.common.jetson_model import is_jetson, selected_release

CAPABILITY = 'carrot_boot_update_v1'
MESSAGE = 0x4003
RELEASE = Path(__file__).with_name('host_release.json')


class RuntimeHandoff(ConnectionError):
  """Reconnect after a boot-gate completion or an accepted retirement request."""

  def __init__(self, message, *, stage='runtime-handoff'):
    super().__init__(message)
    self.stage = stage


class BootReceiverRequired(ValueError):
  """The selected USB package cannot be installed by the attached host."""


def legacy_usb_receiver_required(peer):
  if not is_jetson(peer) or any(peer.get(key) is True for key in (
      CAPABILITY, 'carrot_park_update_v1', 'carrot_boot_update_installed')):
    return False
  try:
    return selected_release(RELEASE, required=True).get('delivery') == 'usb'
  except (OSError, ValueError, KeyError, TypeError):
    return False


class ConnectionStartup:
  """Bounded handshake grace for an attachment after confirmed offroad absence."""
  def __init__(self):
    self.started = None
    self.ready_once = False
    self.next_quick_retry = 0.

  def absent(self, *, offroad, onroad):
    # jetlinkd survives ignition cycles. A previous drive's successful session
    # must not turn the next cold boot's unanswered HELLO into a red fault.
    # A dropout onroad (or contradictory/unknown road state) never rearms this.
    if offroad and not onroad:
      self.started = None
      self.ready_once = False

  def begin(self, now):
    if self.started is None:
      self.started = now

  def waiting(self, error, *, now, preparing):
    return (self.started is not None and
            initial_connection_wait(error, elapsed=now - self.started,
                                    ready_once=self.ready_once, preparing=preparing))

  def retry_delay(self, *, now, matched_pv5_usb):
    # Shorten the first retry after a matching gate or established runtime
    # drops its link. A flapping peer still backs off between attempts.
    if matched_pv5_usb and now >= self.next_quick_retry:
      self.next_quick_retry = now + 5.
      return .25
    return 2.


def initial_connection_wait(error, *, elapsed, ready_once, preparing):
  # Only an unanswered first handshake is ordinary startup. Engine/model
  # errors, unsafe cleanup and failures after a working session remain errors.
  from jetlink.transport.base import LinkError, LinkTimeout
  no_reader = (isinstance(error, LinkError)
               and str(error).startswith(('gadget write had no reader for ',
                                          'gadget write had no reader before deadline;')))
  return (not ready_once and not preparing and 0 <= elapsed < 120
          and (isinstance(error, (TimeoutError, LinkTimeout)) or no_reader))


def same_signed_release(peer):
  # Scheduling hint only. The boot gate still verifies the full signed
  # manifest and the runtime still has to provide the requested model.
  if peer.get('carrot_host') != 'jetson':
    return False
  key = 'usb_source_commit' if peer.get(CAPABILITY) is True else 'carrot_source_commit'
  commit = peer.get(key)
  if not isinstance(commit, str) or len(commit) != 40:
    return False
  try:
    manifest = selected_release(RELEASE, required=True)
    return (isinstance(manifest, dict) and not manifest.get('delivery') and
            bool(manifest.get('signature')) and manifest.get('source_commit') == commit)
  except (OSError, ValueError, KeyError, TypeError):
    return False


def selected_pv5_usb_release():
  try:
    manifest = selected_release(RELEASE, required=True)
    if (manifest.get('delivery') == 'usb' and manifest.get('integrity') == 'sha256'
        and manifest['profile'].startswith('jetson-pv5-')):
      return manifest
  except (OSError, ValueError, KeyError, TypeError, AttributeError):
    pass
  return None


def same_pv5_usb_release(peer):
  # Timing hint only. For a gate, the installed source does not prove USB
  # registration. Keep CHECK, update permission and engine validation intact.
  if peer.get('carrot_host') != 'jetson' or peer.get('protocol') != 2:
    return False
  gate = peer.get(CAPABILITY) is True
  if gate and peer.get('carrot_usb_sha256_check_v1') is not True:
    return False
  manifest = selected_pv5_usb_release()
  key = 'usb_source_commit' if gate else 'carrot_source_commit'
  return manifest is not None and peer.get(key) == manifest['source_commit']


def _local_failure(error, stage, package):
  import errno
  from urllib.error import HTTPError
  from jetlink.transport.base import LinkError, LinkTimeout
  reason = getattr(error, 'failure_reason', None)
  if reason == 'cache':
    stage = 'checking_files' if stage == 'checking_usb' else stage
  elif isinstance(error, HTTPError) or reason in ('download_hash', 'download_http'):
    stage, reason = 'downloading', reason or 'download_http'
  elif isinstance(error, (TimeoutError, LinkTimeout)):
    reason = 'usb_timeout' if stage in ('checking_usb', 'transferring', 'verifying', 'installing') else 'interrupted'
  elif isinstance(error, (ConnectionError, LinkError)):
    reason = 'usb_link'
  elif isinstance(error, OSError) and error.errno in (errno.ENOSPC, errno.EROFS, errno.EDQUOT):
    reason = 'storage'
  fields = failure_fields({'failure_stage': stage, 'failure_reason': reason, 'failure_package': package})
  return {'state': 'failed', **fields}


def wait_for_boot_update(client, peer, wifi, connected, publish, sleep=time.sleep):
  if peer.get('carrot_host') != 'jetson' or peer.get(CAPABILITY) is not True:
    return
  stage = 'checking_usb'
  package = None

  def report(value, *, uploading=None):
    nonlocal stage, package
    package = uploading
    state = value.get('state')
    if state == 'connecting_download':
      state = 'downloading'
    stage = state if isinstance(state, str) and state in FAILURE_STAGES else None
    if publish is not None:
      publish('updating', peer=peer, host_update=value)

  try:
    _run_boot_update(client, peer, wifi, connected, report, sleep)
  except RuntimeHandoff:
    raise
  except Exception as exc:
    if stage in FAILURE_STAGES:
      report(_local_failure(exc, stage, package))
    raise


def _run_boot_update(client, peer, wifi, connected, report, sleep):
  manifest = selected_release(RELEASE, required=True)
  from openpilot.common.jetlink_maintenance import CAPABILITY as INTERNAL_CAPABILITY, lease
  internal_gate = (peer.get(INTERNAL_CAPABILITY) is True and peer.get('engine_state') == 'none'
                   and 'loaded' in peer and peer['loaded'] is None)
  parked_gate = peer.get('carrot_park_update_gate_v1') is True
  from openpilot.selfdrive.modeld.jetlink import pv5_profile
  boot = manifest
  target = pv5_profile.gate_target(boot) if internal_gate else None
  if target is not None:
    manifest = pv5_profile.verified(target)
    # A reconnect can meet an older receiver still validating a candidate.
    # Do not issue a new BEGIN or renew its lease with a different manifest.
    while connected():
      current = client.state().get('carrot_update')
      if not isinstance(current, dict) or current.get('state') == 'ready':
        raise RuntimeHandoff('PV5 gate reached runtime')
      if current.get('state') not in ('installing', 'verifying', 'downloading'):
        break
      report(current)
      sleep(.2)
    else:
      raise ConnectionError('Jetson disconnected during gate recovery')
  retargeted = manifest != boot

  def check_choice():
    if internal_gate and pv5_profile.gate_target(boot) != target:
      client.t.send_json(MESSAGE, client._next_seq(), {'pause': True})
      raise RuntimeHandoff('PV5 selection changed at idle gate', stage='profile-reselection')

  if parked_gate or internal_gate:
    from openpilot.common.params import Params
    from openpilot.selfdrive.modeld.jetlink.park_update import GatePermission
    # A native ownership proof names the frozen code release. Never repurpose
    # it for a different profile or clear the receiver's paired reboot barrier.
    permission = GatePermission(Params(), allow_internal=internal_gate and not retargeted)
    def waiting():
      # Explicit revocation also reaches a candidate probe already in progress.
      client.t.send_json(MESSAGE, client._next_seq(), {'pause': True})
      report({'state': 'waiting_park', 'fraction': None})
      if wifi is not None:
        wifi.send(client)
      client.state()
  if manifest.get('delivery') == 'local' and peer.get('carrot_local_release_v1') is not True:
    raise ValueError('Install the PC-prepared package for this Jetson model on Jetson first')
  usb_change = False
  if manifest.get('delivery') == 'usb':
    from tools.jetlink.usb_release import SHA256_CAPABILITY, CHECK_CAPABILITY, RESUME_CAPABILITY  # noqa: TID251
    from tools.jetlink.usb_release_client import DownloadUnavailable, PermissionLost, available, upload  # noqa: TID251
    if peer.get(SHA256_CAPABILITY) is not True:
      raise BootReceiverRequired('Install and locally enable the SHA-256 USB receiver on Jetson once')
    usb_change = peer.get('usb_source_commit') != manifest['source_commit']
    if not usb_change:
      # A server installed through NAS can have the same commit but no USB
      # catalog. Query without writes; legacy SHA receivers check offroad.
      usb_change = peer.get(CHECK_CAPABILITY) is not True
      if not usb_change:
        report({'state': 'checking_usb', 'fraction': None, 'integrity': 'sha256'})
        usb_change = not available(client, manifest, connected)
    if usb_change:
      from openpilot.common.params import Params
      if not parked_gate and not retargeted:
        permission = Permission(Params(), allow_parked=(peer.get('engine_state') == 'none'
                                                       and 'loaded' in peer and peer['loaded'] is None),
                                allow_internal=internal_gate)
      def allowed():
        return connected() and permission.allowed()
      def waiting():
        if parked_gate:
          client.t.send_json(MESSAGE, client._next_seq(), {'pause': True})
        report({'state': 'waiting_park', 'fraction': None, 'integrity': 'sha256',
                'reason': getattr(permission, 'reason', 'vehicle_data_unavailable')})
        if wifi is not None:
          wifi.send(client)
        client.state()
      with bulk_scheduling():
        from tools.jetlink.pv5_color_source import register as register_lane_source  # noqa: TID251
        options = {'resume': True} if peer.get(RESUME_CAPABILITY) is True else {}
        cache = Path('/data/jetson-usb-cache')
        main_registered = False
        def progress(state, fraction):
          report({'state': state, 'fraction': fraction, 'integrity': 'sha256'},
                 uploading='lane' if main_registered else 'main')
        while True:
          wait_for_permission(permission, connected, waiting, sleep)
          check_choice()
          try:
            if not main_registered:
              upload(client, manifest, cache, allowed, progress, **options)
              main_registered = True
            register_lane_source(client, manifest, cache, allowed, progress, **options)
            # Registration has returned. Do not attribute a later loss of the
            # selection reply to the last file or the optional observer.
            report({'state': 'verifying', 'fraction': None, 'integrity': 'sha256'})
            break
          except PermissionLost:
            # Permission loss is not a reason to tear down/re-enumerate USB.
            # Renew permission before any new BEGIN or file-byte request.
            if not connected():
              raise ConnectionError('Jetson disconnected during USB transfer') from None
          except DownloadUnavailable:
            check_choice()
            # The HTTPS fetch runs on comma. A server timeout by itself does
            # not require a new Jetson handshake or discarding staged bytes.
            for _ in range(5):
              if not connected():
                raise ConnectionError('Jetson disconnected during download wait') from None
              report({'state': 'retrying_download', 'fraction': None, 'integrity': 'sha256'})
              if wifi is not None:
                wifi.send(client)
              client.state()
              sleep(1.)
  sent = False
  while connected():
    if usb_change or parked_gate or internal_gate:
      wait_for_permission(permission, connected, waiting, sleep)
    if not sent:
      check_choice()
      if target is not None:
        pv5_profile.remember(target)
      sent = True
    # The release selection is independent of NetworkManager profile reads.
    # Network provisioning stays on its private channel and out of status/logs.
    selection = manifest
    if internal_gate and not retargeted and lease().allowed():
      selection = {'manifest': manifest, 'internal': lease().proof}
    client.t.send_json(MESSAGE, client._next_seq(), selection)
    if wifi is not None:
      wifi.send(client)
    value = client.state().get('carrot_update')
    if not isinstance(value, dict):
      # The gate may hand USB to the runtime before our final STATE_REQ.
      # Greet the new server instead of sending boot selections indefinitely.
      break
    report(host_failure(value) if value.get('state') == 'failed' else value)
    if value.get('state') in ('failed', 'waiting_internet', 'waiting_park', 'waiting_comma_reboot'):
      check_choice()
    if value.get('state') == 'ready':
      break
    sleep(.2 if parked_gate or internal_gate else .5)
  # The gate has no model. A fresh connection must greet the real server.
  if not connected():
    raise ConnectionError('Jetson disconnected during boot release check')
  raise RuntimeHandoff('Jetson boot gate ended; reconnecting to runtime')
