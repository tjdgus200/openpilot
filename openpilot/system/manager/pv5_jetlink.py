"""Latch the optional PV5 transport before the manager prepares its workers."""
import os
from pathlib import Path


def configure_jetlink(params, worker, device, *, environ=None, mode_file=Path('/data/jetlink-transport')):
  env = os.environ if environ is None else environ
  if worker is None or not worker.enabled or device not in ('tici', 'tizi') or 'JETLINK_TRANSPORT' in env:
    return
  try:
    mode_file.lstat()
  except FileNotFoundError:
    pass
  except OSError:
    return  # Leave unreadable configuration to the daemon's strict parser.
  else:
    return

  try:
    choice = params.get('Pv5JetlinkTransport')
    if type(choice) is not int or choice not in (1, 2, 3):
      return
    from openpilot.selfdrive.navigation.local_tiles import is_pv5
    if not is_pv5(params.get('CarParamsPersistent')):
      return
  except Exception:
    return  # A missing key or invalid vehicle record retains automatic discovery.

  if choice == 3:
    # A process predicate alone can be overridden by the park handoff.
    worker.enabled = False
  else:
    # Reuse the existing plain gadget (including Jetson v2 first) or iOS setup.
    # Manager children inherit one choice even after a daemon crash or detach.
    env['JETLINK_TRANSPORT'] = 'usb' if choice == 1 else 'ios'
