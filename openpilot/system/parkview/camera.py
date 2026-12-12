"""Read-only, lease-gated snapshots for the authenticated parked phone view."""
from __future__ import annotations

import os
import io
import stat
import time
from pathlib import Path

LEASE_SECONDS = 3.0
_LEASE_DIR = Path("/dev/shm/openpilot-park-view")
_LEASE_FILE = _LEASE_DIR / "camera.lease"
_MAX_AGE_NS = 1_200_000_000
_MAX_SIZE = (960, 540)


def _private_dir(create: bool = False) -> bool:
  # The service is TICI-only; fail closed on platforms without POSIX ownership.
  if not hasattr(os, "getuid"):
    return False
  try:
    if create:
      _LEASE_DIR.mkdir(mode=0o700, parents=False, exist_ok=True)
    st = _LEASE_DIR.lstat()
    return (stat.S_ISDIR(st.st_mode) and not stat.S_ISLNK(st.st_mode)
            and st.st_uid == os.getuid() and stat.S_IMODE(st.st_mode) == 0o700)
  except OSError:
    return False


def renew_camera_lease(lens: str) -> bool:
  """Renew the private local lease for one selected lens; authenticated server only."""
  if lens not in ("road", "wide", "driver"):
    return False
  if not _private_dir(create=True):
    return False
  deadline = time.monotonic_ns() + int(LEASE_SECONDS * 1e9)
  tmp = _LEASE_DIR / f".lease-{os.getpid()}-{time.monotonic_ns()}"
  try:
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    with os.fdopen(fd, "w") as f:
      f.write(f"{lens} {deadline}")
      f.flush()
      os.fsync(f.fileno())
    os.replace(tmp, _LEASE_FILE)
    return True
  except OSError:
    try:
      tmp.unlink()
    except OSError:
      pass
    return False


def clear_camera_lease() -> None:
  if _private_dir():
    try:
      _LEASE_FILE.unlink()
    except OSError:
      pass


def camera_lease_lens(now_ns: int | None = None) -> str | None:
  """Return the selected lens only for a well-formed, fresh private lease."""
  if not _private_dir():
    return None
  try:
    st = _LEASE_FILE.lstat()
    if not stat.S_ISREG(st.st_mode) or stat.S_ISLNK(st.st_mode) or st.st_uid != os.getuid() or stat.S_IMODE(st.st_mode) != 0o600:
      return None
    fields = _LEASE_FILE.read_text().split()
    if (len(fields) != 2 or fields[0] not in ("road", "wide", "driver") or
        not fields[1].isascii() or not fields[1].isdigit()):
      return None
    lens, deadline_text = fields
    deadline = int(deadline_text)
    now_ns = time.monotonic_ns() if now_ns is None else now_ns
    return lens if now_ns < deadline <= now_ns + int(LEASE_SECONDS * 1e9) else None
  except (OSError, UnicodeError, ValueError):
    return None


def camera_lease_active(now_ns: int | None = None) -> bool:
  return camera_lease_lens(now_ns) is not None


class CameraReader:
  """Nonblocking fresh NV12 capture; no topic publication, audio, or recording."""
  def __init__(self, max_size: tuple[int, int] = _MAX_SIZE, max_age_ns: int = _MAX_AGE_NS, vipc_name: str = "camerad"):
    self.max_size = max_size
    self.max_age_ns = max_age_ns
    self.vipc_name = vipc_name
    self._created_ns = time.clock_gettime_ns(time.CLOCK_BOOTTIME) if hasattr(time, "CLOCK_BOOTTIME") else time.monotonic_ns()
    self._clients = {}
    self._last_frame = {}

  def read(self, camera: str) -> bytes | None:
    if camera not in ("road", "wide", "driver") or camera_lease_lens() != camera:
      return None
    try:
      from msgq.visionipc import VisionIpcClient, VisionStreamType
      import numpy as np
      from PIL import Image
      stream = {"road": VisionStreamType.VISION_STREAM_ROAD,
                "wide": VisionStreamType.VISION_STREAM_WIDE_ROAD,
                "driver": VisionStreamType.VISION_STREAM_DRIVER}[camera]
      client = self._clients.get(camera)
      if client is None:
        client = VisionIpcClient(self.vipc_name, stream, True)
        self._clients[camera] = client
      if not client.is_connected() and not (client.connect(False) and client.num_buffers):
        return None
      buf = client.recv(timeout_ms=0)
      if buf is None:
        return None
      now = time.clock_gettime_ns(time.CLOCK_BOOTTIME) if hasattr(time, "CLOCK_BOOTTIME") else time.monotonic_ns()
      eof = int(client.timestamp_eof)
      if eof < self._created_ns or now - eof < 0 or now - eof > self.max_age_ns:
        return None
      frame_id = int(client.frame_id)
      if self._last_frame.get(camera) == frame_id:
        return None
      self._last_frame[camera] = frame_id
      w, h, stride = int(buf.width), int(buf.height), int(buf.stride)
      if min(w, h) <= 0 or stride < w or w > 8192 or h > 8192:
        return None
      y = np.frombuffer(buf.data, dtype=np.uint8, count=stride * h).reshape(h, stride)[:, :w]
      uv_h = h // 2
      uv = np.frombuffer(buf.data, dtype=np.uint8, count=stride * uv_h, offset=int(buf.uv_offset)).reshape(uv_h, stride)
      uv = uv[:h // 2, :w]
      # Subsample NV12 planes before RGB conversion and JPEG encoding.
      scale = max(1, (w + self.max_size[0] - 1) // self.max_size[0], (h + self.max_size[1] - 1) // self.max_size[1])
      ys = y[::scale, ::scale].astype(np.int16)
      u = uv[::scale, 0::2 * scale].astype(np.int16) - 128
      v = uv[::scale, 1::2 * scale].astype(np.int16) - 128
      u = np.repeat(np.repeat(u, 2, axis=0), 2, axis=1)[:ys.shape[0], :ys.shape[1]]
      v = np.repeat(np.repeat(v, 2, axis=0), 2, axis=1)[:ys.shape[0], :ys.shape[1]]
      rgb = np.stack((ys + (1.402 * v).astype(np.int16), ys - (0.344 * u + 0.714 * v).astype(np.int16), ys + (1.772 * u).astype(np.int16)), axis=2).clip(0, 255).astype(np.uint8)
      image = Image.fromarray(rgb)
      output = io.BytesIO()
      image.save(output, format="JPEG", quality=72, optimize=False)
      return output.getvalue()
    except Exception:
      return None

  def close(self) -> None:
    # The native VisionIpcClient destructor releases its socket and mappings.
    self._clients.clear()
    self._last_frame.clear()
