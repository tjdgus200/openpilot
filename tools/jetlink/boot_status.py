"""Small, allowlisted boot diagnostics. Never include profiles, keys or journals."""
import ipaddress
import json
import math
from pathlib import Path
import shutil
import subprocess
import time

from host_health import module_power

STAGE = Path('/run/carrot-boot-stage.json')
UNITS = ('carrot-protected-storage', 'carrot-image-setup', 'carrot-jetlink-usbc-host',
         'nv', 'nvpmodel', 'carrot-super-firmware', 'carrot-jetlink-performance', 'NetworkManager', 'ssh',
         'carrot-jetlink-wifi', 'carrot-jetlink', 'carrot-jetlink-xorg', 'carrot-jetlink-hud')
FAILURE_STAGES = {'checking_usb', 'checking_files', 'downloading', 'transferring', 'verifying', 'installing'}
FAILURE_REASONS = {'services_busy', 'probe_failed', 'probe_timeout', 'probe_killed', 'storage',
                   'authentication', 'bundle', 'runtime', 'interrupted', 'rollback', 'activation', 'unknown'}
PROBE_STEPS = {'import', 'model', 'engine', 'inference', 'output', 'hud', 'runtime', 'unknown'}


def update_status(now):
  value = read_json('/run/carrot-jetlink-boot-update.json')
  stamp = value.get('updated')
  if type(stamp) not in (int, float) or not 0 <= now - stamp < 10:
    return {}
  states = {'checking', 'checking_usb', 'transferring', 'downloading', 'verifying', 'installing',
            'waiting_internet', 'waiting_park', 'waiting_comma_reboot', 'ready', 'failed'}
  state = value.get('state')
  if not isinstance(state, str) or state not in states:
    return {}
  error = str(value.get('error') or '').lower()
  # Categories only: neither the diagnostic screen nor its status object
  # receives arbitrary exception text, credentials or update URLs.
  reason = ('validation_failed' if 'validation' in error or 'probe' in error else
            'authentication' if any(x in error for x in ('signature', 'permission', 'auth')) else
            'storage' if any(x in error for x in ('space', 'storage')) else
            'network' if state == 'waiting_internet' else 'update_failed' if error else '')
  failure_stage = value.get('failure_stage')
  failure_reason = value.get('failure_reason')
  probe_step = value.get('probe_step')
  probe_exit = value.get('probe_exit')
  fraction = value.get('fraction')
  fraction = fraction if type(fraction) in (int, float) and math.isfinite(fraction) and 0 <= fraction <= 1 else None
  result = {'state': state, 'fraction': fraction, 'reason': reason}
  if state == 'failed' and isinstance(failure_stage, str) and failure_stage in FAILURE_STAGES:
    result['failure_stage'] = failure_stage
  if state == 'failed' and isinstance(failure_reason, str) and failure_reason in FAILURE_REASONS:
    result['failure_reason'] = failure_reason
  if state == 'failed' and isinstance(probe_step, str) and probe_step in PROBE_STEPS:
    result['probe_step'] = probe_step
  if state == 'failed' and type(probe_exit) is int and -127 <= probe_exit <= 255:
    result['probe_exit'] = probe_exit
  return result


def read_json(path):
  try:
    with Path(path).open() as stream:
      value = json.loads(stream.read(32769))
    return value if isinstance(value, dict) else {}
  except (OSError, ValueError):
    return {}


def stage(name, error=None):
  value = {'stage': name, 'updated': time.monotonic()}
  if error:
    value['error'] = type(error).__name__
  temporary = STAGE.with_suffix('.tmp')
  temporary.write_text(json.dumps(value))
  temporary.replace(STAGE)


def boot_progress():
  now = time.monotonic()
  return {'stage': read_json(STAGE), 'storage': read_json('/run/carrot-storage.json'),
          'update': update_status(now), 'uptime': int(now)}


def collect(system_stats=None, *, handoff=None):
  # A diagnostic command must not keep the USB panel away from the HUD
  # for seconds. Other callers do not hold the panel lock.
  units = {}
  try:
    result = subprocess.run(['systemctl', 'show', '--property=Id,ActiveState,SubState,Result',
                             *[name + '.service' for name in UNITS]],
                            capture_output=True, text=True, timeout=.25 if handoff else 3)
    for section in result.stdout.strip().split('\n\n'):
      fields = dict(line.split('=', 1) for line in section.splitlines() if '=' in line)
      name = fields.get('Id', '').removesuffix('.service')
      if name in UNITS:
        units[name] = {key: fields.get(key, 'unknown') for key in ('ActiveState', 'SubState', 'Result')}
  except (OSError, subprocess.SubprocessError):
    pass
  if handoff and handoff():
    return None
  addresses = []
  try:
    result = subprocess.run(['ip', '-j', '-4', 'addr', 'show', 'scope', 'global'],
                            capture_output=True, text=True, timeout=.25 if handoff else 2, check=True)
    for interface in json.loads(result.stdout):
      for entry in interface.get('addr_info', []):
        address = ipaddress.ip_address(entry.get('local', ''))
        if not address.is_link_local and not address.is_loopback:
          addresses.append(str(address))
  except (OSError, ValueError, subprocess.SubprocessError):
    pass
  if handoff and handoff():
    return None
  network = read_json('/dev/shm/carrot-jetlink-network-status.json')
  stamp = network.get('updated')
  if type(stamp) not in (int, float) or not 0 <= time.monotonic() - stamp < 6:
    network = {}
  temperatures = []
  for path in Path('/sys/class/thermal').glob('thermal_zone*/temp'):
    try:
      temperature = int(path.read_text()) / 1000
      if -20 <= temperature <= 150:
        temperatures.append(temperature)
    except (OSError, ValueError, TypeError):
      pass
  try:
    disk = shutil.disk_usage('/opt/carrot-jetlink')
    storage_free = f'{disk.free / (1 << 30):.1f} / {disk.total / (1 << 30):.1f} GiB'
  except OSError:
    storage_free = '--'
  spec = read_json('/opt/carrot-jetlink/current/openpilot/selfdrive/modeld/jetlink/jetson_model.json')
  sha = spec.get('sha256', '')
  model = model_name(sha)
  return {**boot_progress(), 'firmware': read_json('/run/carrot-super-firmware.json'),
          'units': units, 'addresses': addresses[:4], 'wifi': network.get('state', 'waiting'),
          'model': model, 'storage_free': storage_free, 'temp_c': max(temperatures, default=None),
          'cpu_percent': getattr(system_stats, 'cpu_used_percent', None),
          'memory_percent': getattr(system_stats, 'memory_used_percent', None),
          'power_w': module_power()}


def model_name(sha):
  # Independent of the optional checkout/import environment on the boot display.
  return {
    '82c9330e32bee3909aff9bd34461c51c2b2b4f5434ec06721b2b3b6332a4392e': 'N16 KR v8',
    '01effc679eb46d6036ce0302673a87fe2dcfcc95a679daeeb929679e53c3647a': 'N16 Nav',
    '35976b11be3904eb78e32f7dc55a6abf8e9433ac5aa391a1998f1e9ce001b199': 'Flip Flop',
    '404a18cfd86d29637d20c697dfde245bb47c666ae016730ab674c65f4d1e1aa4': 'CTV3M',
    '6274eb4a3f3eb7ad1ab341d222bbba2ba709b06645dbbd15ac4971d6cb22ab21': 'Light speed',
    '909a140019050a9d7f00db22dd4f4085928d2af9474a82244672ddab964f95a8': 'Light speed v2',
    'be6030a8b0c6a5a0d8b77675c6f1bd652ccfc32c818fbb914b2bc4a8799345b7': 'Fairy Tale v1.1',
    '833d8f965c5db6dcfdf4ef6a5ac29e1470283b3e10bb6c0fd9094c3cca5b6432': 'Springbok',
    '1c0b59d6b9e5a499cf491bdd7020303f30bd2b022a5fba68ca57d42f4cb2627d': 'Impala',
  }.get(sha, '--') if isinstance(sha, str) else '--'


def persist_result(directory, value):
  """Called once at the end of storage boot, on the already guarded setup mount."""
  from persistent_state import durable_write
  # Restrict persisted content even if a caller accidentally supplies raw logs.
  record = {'format': 1, 'boot_id': Path('/proc/sys/kernel/random/boot_id').read_text().strip(),
            'stage': str(value.get('stage', 'unknown'))[:48],
            'error': str(value.get('error', ''))[:80]}
  durable_write(Path(directory) / 'BOOT-STATUS.json', json.dumps(record).encode(), 0o600)
