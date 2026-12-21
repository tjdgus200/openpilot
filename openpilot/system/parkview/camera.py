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
_CONNECT_RETRY_SECONDS = 0.2
_CONNECT_TIMEOUT_MS = 250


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


def _nv12_rgb(y, uv, scale: int):
  """Convert bounded bands so only the final RGB image needs a full output buffer."""
  import numpy as np

  # Keep the same nearest-neighbor chroma samples, signed truncation and
  # saturation as the original conversion, including a partial last pair.
  luma = y[::scale, ::scale]
  height, width = luma.shape
  rgb = np.empty((height, width, 3), dtype=np.uint8)
  for start in range(0, height, 64):
    end = min(start + 64, height)
    ys = luma[start:end].astype(np.int16)
    chroma = uv[::scale][start // 2:(end + 1) // 2]
    u = chroma[:, 0::2 * scale].astype(np.int16) - 128
    v = chroma[:, 1::2 * scale].astype(np.int16) - 128
    for channel, delta in enumerate((1.402 * v, -(0.344 * u + 0.714 * v), 1.772 * u)):
      offset = np.repeat(np.repeat(delta.astype(np.int16), 2, axis=0), 2, axis=1)
      rgb[start:end, :, channel] = np.clip(ys + offset[:end - start, :width], 0, 255)
  return rgb


def _park_image(buf, w, h, stride, scale):
  from PIL import Image
  try:
    from openpilot.system.parkview._park_rgb import convert
  except ImportError:
    # Source-only installations retain the bounded NumPy implementation.
    import numpy as np
    y = np.frombuffer(buf.data, dtype=np.uint8, count=stride * h).reshape(h, stride)[:, :w]
    uv = np.frombuffer(buf.data, dtype=np.uint8, count=stride * (h // 2),
                       offset=int(buf.uv_offset)).reshape(h // 2, stride)[:, :w]
    return Image.fromarray(_nv12_rgb(y, uv, scale))

  size = ((w + scale - 1) // scale, (h + scale - 1) // scale)
  return Image.frombytes("RGB", size, convert(buf.data, w, h, stride, int(buf.uv_offset), scale))


class CameraReader:
  """Nonblocking fresh NV12 capture; no topic publication, audio, or recording."""
  def __init__(self, max_size: tuple[int, int] = _MAX_SIZE, max_age_ns: int = _MAX_AGE_NS, vipc_name: str = "camerad"):
    self.max_size = max_size
    self.max_age_ns = max_age_ns
    self.vipc_name = vipc_name
    self._created_ns = time.clock_gettime_ns(time.CLOCK_BOOTTIME) if hasattr(time, "CLOCK_BOOTTIME") else time.monotonic_ns()
    self._clients = {}
    self._last_frame = {}
    self._last_connect_attempt = {}
    self._awaiting_frame = set()

  def _reconnect_if_needed(self, camera: str, client, now_boot_ns: int) -> bool:
    """Reconnect the existing client at a bounded rate after empty/stale mappings."""
    now_monotonic = time.monotonic()
    connected = client.is_connected() and bool(client.num_buffers)
    if connected:
      if camera in self._awaiting_frame:
        last_attempt = self._last_connect_attempt.get(camera)
        needs_reconnect = last_attempt is None or now_monotonic - last_attempt >= self.max_age_ns * 1e-9
      else:
        eof = int(client.timestamp_eof)
        needs_reconnect = (eof <= 0 or now_boot_ns < eof or now_boot_ns - eof > self.max_age_ns)
    else:
      needs_reconnect = True

    if not needs_reconnect:
      return False

    last_attempt = self._last_connect_attempt.get(camera, float("-inf"))
    if now_monotonic - last_attempt < _CONNECT_RETRY_SECONDS:
      return False

    # connect() frees and reimports mappings on this same object. Limit that
    # FD/mmap work to 5 Hz even when read() is polled for every phone frame.
    self._last_connect_attempt[camera] = now_monotonic
    self._awaiting_frame.add(camera)
    connect_nogil = getattr(client, "connect_nogil", None)
    if not callable(connect_nogil):
      # Older native extensions expose only connect(), which may block while
      # waiting for the publisher's FD reply and hold the GIL. Fail closed
      # rather than risking an unbounded Park View request stall.
      return False
    try:
      return bool(connect_nogil(_CONNECT_TIMEOUT_MS) and client.num_buffers)
    except Exception:
      return False

  def frame_is_fresh(self, lens: str) -> bool:
    """Read-only BOOTTIME age check for the last accepted frame after worker completion."""
    if lens not in ("road", "wide", "driver"):
      return False
    frame = self._last_frame.get(lens)
    if frame is None:
      return False
    eof = frame[1]
    now = time.clock_gettime_ns(time.CLOCK_BOOTTIME) if hasattr(time, "CLOCK_BOOTTIME") else time.monotonic_ns()
    return eof >= self._created_ns and now >= eof and now - eof <= self.max_age_ns

  def read(self, camera: str) -> bytes | None:
    if camera not in ("road", "wide", "driver") or camera_lease_lens() != camera:
      return None
    try:
      from msgq.visionipc import VisionIpcClient, VisionStreamType
      stream = {"road": VisionStreamType.VISION_STREAM_ROAD,
                "wide": VisionStreamType.VISION_STREAM_WIDE_ROAD,
                "driver": VisionStreamType.VISION_STREAM_DRIVER}[camera]
      client = self._clients.get(camera)
      if client is None:
        client = VisionIpcClient(self.vipc_name, stream, True)
        self._clients[camera] = client
      # An old received timestamp can mean polling paused while the publisher
      # kept running. Try the current mappings before reimporting their FDs.
      buf = client.recv(timeout_ms=0) if client.is_connected() and client.num_buffers else None
      now = time.clock_gettime_ns(time.CLOCK_BOOTTIME) if hasattr(time, "CLOCK_BOOTTIME") else time.monotonic_ns()
      eof = int(client.timestamp_eof) if buf is not None else 0
      if buf is None or not self._created_ns <= eof <= now <= eof + self.max_age_ns:
        if not self._reconnect_if_needed(camera, client, now):
          return None
        buf = client.recv(timeout_ms=0)
        if buf is None:
          return None
        now = time.clock_gettime_ns(time.CLOCK_BOOTTIME) if hasattr(time, "CLOCK_BOOTTIME") else time.monotonic_ns()
        eof = int(client.timestamp_eof)
      if eof < self._created_ns or now - eof < 0 or now - eof > self.max_age_ns:
        self._awaiting_frame.add(camera)
        return None
      frame_id = int(client.frame_id)
      previous = self._last_frame.get(camera)
      if previous is not None and eof <= previous[1]:
        return None
      w, h, stride = int(buf.width), int(buf.height), int(buf.stride)
      if min(w, h) <= 0 or stride < w or w > 8192 or h > 8192:
        return None
      self._last_frame[camera] = (frame_id, eof)
      self._awaiting_frame.discard(camera)
      # Subsample NV12 planes before RGB conversion and JPEG encoding.
      scale = max(1, (w + self.max_size[0] - 1) // self.max_size[0], (h + self.max_size[1] - 1) // self.max_size[1])
      with _park_image(buf, w, h, stride, scale) as image, io.BytesIO() as output:
        image.save(output, format="JPEG", quality=72, optimize=False)
        encoded = output.getvalue()
      return encoded if self.frame_is_fresh(camera) else None
    except Exception:
      return None

  def close(self) -> None:
    # The native VisionIpcClient destructor releases its socket and mappings.
    self._clients.clear()
    self._last_frame.clear()
    self._last_connect_attempt.clear()
    self._awaiting_frame.clear()
