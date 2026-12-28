"""Verified NAS runtime/model updates; activation only with both services stopped.

Migrated hosts check the attached comma's pin before first inference, including
onroad startup; a separate USB-only gate waits for Internet and applies updates.
Legacy hosts retain offroad staging and next-boot activation until migration.
Failed probes preserve the old release; the new gate still withholds execution.
No OS, user identity, network credentials or vehicle settings are updated.
"""
import argparse
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import tempfile
import time
import urllib.parse
import urllib.request

ROOT = Path('/opt/carrot-jetlink')
PROTECTED_MARKER = Path('/etc/carrot-jetlink-protected.json')
DEFAULT_MANIFEST = 'https://upload.shind0.synology.me/models/jetlink-host-stable/manifest.json'


def verify_signature(manifest):
  from Crypto.PublicKey import ECC
  from Crypto.Signature import eddsa
  value = {k: v for k, v in manifest.items() if k != 'signature'}
  payload = json.dumps(value, sort_keys=True, separators=(',', ':')).encode()
  key = ECC.import_key(Path(__file__).with_name('release-signing-public.pem').read_text())
  eddsa.new(key, 'rfc8032').verify(payload, base64.b64decode(manifest.get('signature', ''), validate=True))


def digest(path):
  value = hashlib.sha256()
  with path.open('rb') as source:
    for block in iter(lambda: source.read(4 << 20), b''):
      value.update(block)
  return value.hexdigest()


def atomic_json(path, value):
  path.parent.mkdir(parents=True, exist_ok=True)
  temporary = path.with_suffix('.tmp')
  with temporary.open('w') as target:
    json.dump(value, target)
    target.flush()
    os.fsync(target.fileno())
  os.replace(temporary, path)


def checked_url(url):
  parsed = urllib.parse.urlsplit(url)
  if parsed.scheme != 'https' or parsed.netloc != 'upload.shind0.synology.me' or not parsed.path.startswith('/models/'):
    raise ValueError('Updates require the configured HTTPS NAS model host')
  return url


def fetch(url, path, sha256, size, progress=None):
  checked_url(url)
  if not re.fullmatch('[0-9a-f]{64}', sha256) or not isinstance(size, int) or not 0 < size <= 4 << 30:
    raise ValueError('Invalid download identity')
  if path.exists() and path.stat().st_size == size and digest(path) == sha256:
    return
  temporary = path.with_suffix('.part')
  try:
    with urllib.request.urlopen(url, timeout=45) as response, temporary.open('wb') as output:
      checked_url(response.url)
      count = 0
      for block in iter(lambda: response.read(1 << 20), b''):
        count += len(block)
        if count > size:
          raise ValueError('Oversized download')
        output.write(block)
        if progress is not None:
          progress(count / size)
      output.flush()
      os.fsync(output.fileno())
    if count != size or digest(temporary) != sha256:
      raise ValueError('Update checksum/length mismatch')
    os.replace(temporary, path)
  finally:
    temporary.unlink(missing_ok=True)


def validate_manifest(manifest):
  if manifest.get('format') != 1 or not re.fullmatch('[0-9a-f]{40}', str(manifest.get('source_commit', ''))):
    raise ValueError('Unsupported release manifest')
  if manifest.get('runtime') != {'arch': 'aarch64', 'l4t': '36.4.7', 'tensorrt': '10.3.0'}:
    raise ValueError('This updater cannot change the OS/runtime ABI')
  if not re.fullmatch('[0-9a-f]{64}', str(manifest.get('model', {}).get('sha256', ''))):
    raise ValueError('Model identity required')
  checked_url(manifest['bundle']['url'])
  checked_url(manifest['model']['url'])


def validate_storage_compatibility(manifest):
  # An older comma may still select the last writable-image release. Never
  # silently replace a protected runtime with code predating its storage contract.
  if PROTECTED_MARKER.exists() and manifest.get('storage_format') != 1:
    raise ValueError('Selected release does not support protected storage; keeping current runtime')


def probe_release(release, allowed=None):
  # Only the already-installed, trusted bootstrap helper may run as root here.
  # Never execute a candidate's power helper before its normal validation.
  if Path('/etc/nv_tegra_release').is_file() and Path(__file__).with_name('power_setup.py').is_file():
    from power_setup import run_once
    run_once()
    if allowed is not None and not allowed():
      raise ActivationDeferred('Park permission expired during startup power setup')
  command = ['runuser', '-u', 'jetlink', '--', str(ROOT / 'venv/bin/python'),
             str(release / 'tools/jetlink/probe_release.py'), str(ROOT / 'cache')]
  process = subprocess.Popen(command, start_new_session=True)
  try:
    if allowed is None:
      code = process.wait(timeout=960)
    else:
      deadline = time.monotonic() + 960
      while True:
        if not allowed():
          raise ActivationDeferred('Park permission expired during validation')
        if time.monotonic() >= deadline:
          raise subprocess.TimeoutExpired(command, 960)
        try:
          code = process.wait(timeout=.2)
          break
        except subprocess.TimeoutExpired:
          pass
  except BaseException:
    # Killing only runuser can leave its GPU-building Python child alive.
    # Reap the entire isolated probe group before the old server may start.
    try:
      os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
      pass
    process.wait()
    raise
  if code:
    raise subprocess.CalledProcessError(code, command)


def stage(manifest_url=DEFAULT_MANIFEST):
  checked_url(manifest_url)
  with urllib.request.urlopen(manifest_url, timeout=30) as response:
    checked_url(response.url)
    manifest = json.loads(response.read(65537))
  stage_manifest(manifest)


def check_runtime(manifest):
  l4t = subprocess.check_output(['dpkg-query', '-W', '-f=${Version}', 'nvidia-l4t-core'], text=True)
  if not l4t.startswith('36.4.7-'):
    raise ValueError('Installed L4T does not match the release')
  runtime = subprocess.check_output([str(ROOT / 'venv/bin/python'), '-c', 'import tensorrt; print(tensorrt.__version__)'], text=True).strip()
  if runtime != manifest['runtime']['tensorrt'] or os.uname().machine != 'aarch64':
    raise ValueError('Installed TensorRT/architecture does not match')


def check_bundle(candidate, manifest):
  if (candidate / 'SOURCE_COMMIT').read_text().strip() != manifest['source_commit']:
    raise ValueError('Bundle source identity mismatch')
  pin = candidate / 'openpilot/selfdrive/modeld/jetlink/jetson_model.json'
  if not pin.is_file():
    pin = pin.with_name('cinque_v2.json')
  spec = json.loads(pin.read_text())
  if (spec['sha256'], spec['nbytes']) != (manifest['model']['sha256'], manifest['model']['size']):
    raise ValueError('Bundle model contract differs from manifest')


def selected_commit(selection):
  if selection.get('delivery') == 'usb':
    from usb_release import trusted, registered
    trusted(ROOT, selection)
    validate_storage_compatibility(selection)
    # The boot client repeats its pin every 500 ms. Hash large files during
    # registration/staging/activation, not on this identity-only heartbeat.
    if not registered(ROOT, selection, verify_files=False):
      raise ValueError('Transfer the verified USB package before selecting it')
    return selection['source_commit']
  if selection.get('delivery') == 'local':
    from local_release import resolve
    record = resolve(ROOT, selection)
    validate_storage_compatibility(record)
    return record['source_commit']
  validate_manifest(selection)
  verify_signature(selection)
  validate_storage_compatibility(selection)
  return selection['source_commit']


def stage_manifest(manifest, progress=None):
  if manifest.get('delivery') == 'usb':
    from usb_release import selection
    selected_commit(manifest)
    from local_release import stage as stage_local
    stage_local(ROOT, selection(manifest), progress)
    return
  if manifest.get('delivery') == 'local':
    from local_release import stage as stage_local
    stage_local(ROOT, manifest, progress)
    return
  from finalize_sd_image import extract_bundle
  validate_manifest(manifest)
  verify_signature(manifest)
  validate_storage_compatibility(manifest)
  commit = manifest['source_commit']
  if (ROOT / 'current/SOURCE_COMMIT').read_text().strip() == commit:
    return
  # Installation dependencies and kernel changes need a separately tested image.
  check_runtime(manifest)
  updates = ROOT / 'updates'
  updates.mkdir(exist_ok=True)
  bundle = updates / (commit + '.tar.gz')
  item = manifest['bundle']
  fetch(item['url'], bundle, item['sha256'], item['size'], progress=progress)
  release = ROOT / 'releases' / commit
  if not release.exists():
    with tempfile.TemporaryDirectory(dir=ROOT / 'releases', prefix='update-') as temporary:
      candidate = Path(temporary)
      extract_bundle(bundle, candidate)
      check_bundle(candidate, manifest)
      (candidate / '.bundle-sha256').write_text(item['sha256'])
      candidate.chmod(0o755)
      os.rename(candidate, release)
  elif not (release / '.bundle-sha256').exists() or (release / '.bundle-sha256').read_text() != item['sha256']:
    raise ValueError('Existing release has a different identity')
  model = manifest['model']
  destination = ROOT / 'cache/models' / (model['sha256'][:16] + '.onnx')
  fetch(model['url'], destination, model['sha256'], model['size'], progress=progress)
  # Cache files are consumed and managed by the unprivileged inference service.
  import pwd
  owner = pwd.getpwnam('jetlink')
  os.chown(destination, owner.pw_uid, owner.pw_gid)
  atomic_json(updates / 'pending.json', manifest)
  atomic_json(updates / 'status.json', {'state': 'staged', 'source_commit': commit, 'updated': time.time()})
  os.sync()


class ActivationDeferred(RuntimeError):
  """Keep the verified pending release until fresh Park permission returns."""


def failure_details(error, *, probing=False):
  """Allowlisted diagnostics only. Old probe releases can still return generic exit 1."""
  if probing:
    if isinstance(error, (subprocess.TimeoutExpired, TimeoutError)):
      return {'failure_reason': 'probe_timeout'}
    if isinstance(error, subprocess.CalledProcessError):
      code = error.returncode
      steps = {71: 'import', 72: 'hud', 73: 'model', 74: 'engine', 75: 'inference', 76: 'output', 77: 'runtime'}
      timed_out = 81 <= code <= 87
      reason = 'probe_timeout' if timed_out else 'probe_killed' if code < 0 or code in (137, 143) else 'probe_failed'
      result = {'failure_reason': reason, 'probe_step': steps.get(code - 10 if timed_out else code, 'unknown')}
      if -127 <= code <= 255:
        result['probe_exit'] = code
      return result
    return {'failure_reason': 'probe_failed'}
  text = str(error).lower()
  if isinstance(error, PermissionError) or any(word in text for word in ('signature', 'permission', 'authentication')):
    reason = 'authentication'
  elif any(word in text for word in ('space', 'storage', 'read-only file system', 'disk quota')):
    reason = 'storage'
  elif any(word in text for word in ('tensorrt', 'l4t', 'runtime mismatch', 'architecture')):
    reason = 'runtime'
  elif any(word in text for word in ('checksum', 'manifest', 'bundle', 'sha256', 'integrity')):
    reason = 'bundle'
  elif 'stopped inference' in text or isinstance(error, (subprocess.CalledProcessError, subprocess.TimeoutExpired)):
    reason = 'services_busy'
  else:
    reason = 'unknown'
  return {'failure_reason': reason}


def activate(allowed=None):
  pending = ROOT / 'updates/pending.json'
  transaction = ROOT / 'updates/transaction.json'
  if not pending.exists() and not transaction.exists():
    return
  for name in ('carrot-jetlink', 'carrot-jetlink-hud'):
    if subprocess.run(['systemctl', 'is-active', '--quiet', name], timeout=5).returncode not in (3, 4):
      raise RuntimeError('Activation requires stopped inference and HUD services; use the next boot')
  if transaction.exists():
    saved = json.loads(transaction.read_text())
    old = Path(saved['release'])
    if old.is_symlink() or old.resolve().parent != (ROOT / 'releases').resolve() or not old.is_dir():
      raise ValueError('Invalid recovery release')
    link = ROOT / 'current.recovery'
    link.unlink(missing_ok=True)
    link.symlink_to(old)
    os.replace(link, ROOT / 'current')
    if saved['last_loaded'] is not None:
      (ROOT / 'cache/last-loaded.json').write_text(saved['last_loaded'])
    if pending.exists():
      os.replace(pending, pending.with_name('interrupted.json'))
    os.sync()  # Recovery must be durable before its retry record disappears.
    transaction.unlink()
    atomic_json(ROOT / 'updates/status.json', {'state': 'recovered', 'updated': time.time()})
    os.sync()
    return
  manifest = json.loads(pending.read_text())
  if manifest.get('delivery') == 'local':
    from local_release import verify_staged
    manifest = verify_staged(ROOT, manifest)
  else:
    validate_manifest(manifest)
    verify_signature(manifest)
    validate_storage_compatibility(manifest)
  release = ROOT / 'releases' / manifest['source_commit']
  if release.is_symlink() or release.resolve().parent != (ROOT / 'releases').resolve():
    raise ValueError('Invalid release directory')
  previous = (ROOT / 'current').resolve()
  remembered = ROOT / 'cache/last-loaded.json'
  previous_model = remembered.read_bytes() if remembered.exists() else None
  saved = {'release': str(previous), 'last_loaded': previous_model.decode() if previous_model else None}
  probing = False
  atomic_json(transaction, saved)
  os.sync()
  try:
    if allowed is not None and not allowed():
      raise ActivationDeferred('Fresh Park permission required')
    # No USB/control connection: load/build and execute synthetic tensors in a
    # separate process before the new sources are reachable by the vehicle.
    probing = True
    if allowed is None:
      probe_release(release)
    else:
      probe_release(release, allowed=allowed)
    probing = False
    if allowed is not None and not allowed():
      raise ActivationDeferred('Park permission expired during validation')
    link = ROOT / 'current.next'
    link.unlink(missing_ok=True)
    link.symlink_to(release)
    atomic_json(ROOT / 'updates/previous.json', saved)
    if allowed is not None and not allowed():
      raise ActivationDeferred('Park permission expired before activation')
    os.replace(link, ROOT / 'current')
    atomic_json(ROOT / 'updates/status.json', {'state': 'applied', 'source_commit': manifest['source_commit'], 'updated': time.time()})
    pending.unlink()
    os.sync()
    transaction.unlink()
    os.sync()
    # Legacy images migrate networking independently of inference. Protected
    # images keep their immutable recovery worker and never write the base OS.
    installer = release / 'tools/jetlink/install_wifi.py'
    if not Path('/etc/carrot-jetlink-protected.json').exists() and installer.is_file():
      try:
        subprocess.run(['/usr/bin/python3', str(installer)], check=True, timeout=30,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        subprocess.run(['systemctl', 'daemon-reload'], check=True, timeout=10)
      except (OSError, subprocess.SubprocessError):
        print('Network helper refresh deferred; existing worker retained', flush=True)
  except Exception as error:
    (ROOT / 'current.next').unlink(missing_ok=True)
    if (ROOT / 'current').resolve() != previous:
      link = ROOT / 'current.rollback'
      link.unlink(missing_ok=True)
      link.symlink_to(previous)
      os.replace(link, ROOT / 'current')
    if previous_model is not None:
      remembered.write_bytes(previous_model)
    deferred = isinstance(error, ActivationDeferred)
    atomic_json(ROOT / 'updates/status.json', {'state': 'waiting_park' if deferred else 'rejected',
                                            'error': str(error)[:240], 'updated': time.time()})
    if pending.exists() and not deferred:
      os.replace(pending, pending.with_name('rejected.json'))
    os.sync()
    transaction.unlink(missing_ok=True)
    os.sync()
    if deferred:
      raise
    details = failure_details(error, probing=probing)
    if details['failure_reason'] == 'unknown':
      details['failure_reason'] = 'activation'
    print('Candidate rejected; retaining previous release:', details['failure_reason'], flush=True)
    return details


def automatic_stage():
  # The private bootstrap channel arrives before model readiness. Its public
  # subset allows a newly connected host to stage the comma's pinned release.
  control_file = Path('/dev/shm/carrot-jetlink-bootstrap.json')
  try:
    control = json.loads(control_file.read_text())
    if 0 <= time.monotonic() - control['received'] < 15:
      if control.get('onroad') is False and control.get('jetson_release') is not None:
        stage_manifest(control['jetson_release'])
      return
  except (OSError, ValueError, KeyError, TypeError):
    pass
  from hud_protocol import read_snapshot
  snapshot = read_snapshot()
  if snapshot is None:
    return  # Missing telemetry never means parked/offroad.
  import base64
  if base64.b64decode(snapshot[1].get('params', {}).get('IsOnroad', '')) != b'0':
    return
  manifest = snapshot[1].get('jetson_release')
  if manifest is not None:
    # Carrot selects the compatible signed host/model release. Never silently
    # fall back to a different channel if that selection fails verification.
    stage_manifest(manifest)
  else:
    stage()  # Compatibility for C4 releases predating version pinning.


def early_boot_display():
  """Use the previously installed PV5 screen while waiting for the first USB pin."""
  unit = Path('/etc/systemd/system/carrot-jetlink-boot-display.service')
  try:
    if (not unit.is_file() or 'User=jetlink' not in unit.read_text().splitlines()
        or (ROOT / 'updates/transaction.json').exists() or (ROOT / 'updates/pending.json').exists()
        or not PROTECTED_MARKER.exists()
        or json.loads(Path('/run/carrot-storage.json').read_text()).get('state') != 'protected'):
      return
    # Use only the helper shipped in the enrolled bootstrap, never import
    # Python from a candidate archive. The display unit runs unprivileged.
    from local_release import owned
    from usb_release import sha256_enabled
    if not sha256_enabled(ROOT):
      return
    helper = ROOT / 'updater/install_updates.py'
    if Path(__file__).resolve().parent != helper.parent:
      return
    owned(helper)
    active = (ROOT / 'current').resolve(strict=True)
    if active.parent != ROOT / 'releases' or not re.fullmatch('[0-9a-f]{40}', active.name):
      return
    owned(active, directory=True)
    owned(active / '.bundle-sha256')
    source = active / 'tools/jetlink'
    if ((active / 'SOURCE_COMMIT').read_text().strip() != active.name or
        not (source / 'hud_ar_road.py').is_file() or not (source / 'boot_display.py').is_file() or
        (source / 'update_host.py').read_bytes() != Path(__file__).read_bytes()):
      return
    import install_updates
    if Path(install_updates.__file__).resolve() == helper and not install_updates.BOOT_DISPLAY_DROPIN.exists():
      install_updates.configure_runtime_boot_display(ROOT, early=True)
  except (ImportError, OSError, RuntimeError, ValueError, TypeError, AttributeError, subprocess.SubprocessError):
    print('Early HUD unavailable; retaining recovery display', flush=True)


def main():
  import fcntl
  parser = argparse.ArgumentParser(description=__doc__)
  parser.add_argument('action', choices=['stage', 'activate', 'automatic', 'boot', 'parked-boot'])
  parser.add_argument('--manifest', default=DEFAULT_MANIFEST)
  args = parser.parse_args()
  if os.geteuid() != 0:
    raise PermissionError('Run through the installed update service (root)')
  from boot_update import enabled, boot
  boot_gate = enabled()
  if args.action == 'automatic' and boot_gate:
    return  # All required updates now complete before this boot's first model.
  if args.action == 'activate' and boot_gate:
    # A separate transient service has no startup timeout and survives the old
    # image's oneshot apply service finishing. No writes to a protected OS.
    subprocess.run(['systemd-run', '--unit=carrot-jetlink-boot-gate',
                    '--property=Restart=on-failure', '--property=RestartSec=3',
                    '--property=Nice=19', '--property=CPUAffinity=0 1',
                    str(ROOT / 'venv/bin/python'), str(Path(__file__).resolve()), 'boot'], check=True, timeout=15)
    early_boot_display()
    return
  if Path('/etc/carrot-jetlink-protected.json').exists():
    status = json.loads(Path('/run/carrot-storage.json').read_text())
    if status.get('state') != 'protected':
      print('DATA unavailable; keeping immutable recovery runtime', flush=True)
      if not boot_gate:
        return
      # Leave the services blocked and expose the storage failure over USB.
  with Path('/run/carrot-jetlink-update.lock').open('w') as lock:
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    if args.action == 'parked-boot':
      from park_update import enter
      enter()
    elif args.action == 'boot':
      if not boot_gate:
        raise RuntimeError('Boot gate policy is not enabled for this boot')
      boot()
    elif args.action == 'activate':
      activate()
    elif args.action == 'automatic':
      automatic_stage()
    else:
      stage(args.manifest)


if __name__ == '__main__':
  main()
