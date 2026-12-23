"""One short-lived, low-priority reader for a parked owner's explicit history request."""
import contextlib
import ctypes
import json
import os
import resource
import signal
import sys


def main():
  expected_parent = int(sys.argv[1])
  # Stop even if the manager kills the viewer immediately on departure.
  if sys.platform.startswith("linux"):
    if ctypes.CDLL(None).prctl(1, signal.SIGKILL, 0, 0, 0) != 0 or os.getppid() != expected_parent:
      return 1
  os.nice(15)
  resource.setrlimit(resource.RLIMIT_CPU, (6, 7))
  resource.setrlimit(resource.RLIMIT_AS, (384 * 1024**2, 384 * 1024**2))
  signal.alarm(9)
  with contextlib.redirect_stdout(sys.stderr):
    from openpilot.system.parkview.trips import read_trips
    data = read_trips()
  print(json.dumps(data, allow_nan=False, separators=(",", ":")))
  return 0


if __name__ == "__main__":
  sys.exit(main())
