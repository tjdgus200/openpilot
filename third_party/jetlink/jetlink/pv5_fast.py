"""Synchronous optional PV5 data plane. Keep the standalone JetLink import working."""
import ctypes as C
import os
import socket
import time
import sys
import zlib
import threading

try:
  import numpy as np
except ImportError:
  # The minimal bootstrap can negotiate a connection without model packages.
  np = None


def _bind(name, *args):
  if np is None or os.environ.get("PV5_RUST_FAST") != "1" or sys.byteorder != "little":
    return None
  try:
    from openpilot.common.pv5_fast import bind
  except ImportError:
    return None
  return bind("pv5_jl_" + name, C.c_int, *args)


P, N, U, H = C.c_void_p, C.c_size_t, C.c_uint32, C.c_uint16
_finite = _bind("finite", P, N, N)
_image = _bind("image", P, N, P, N)
_map = _bind("map", P, N, N, P, N, U)
_chunks = _bind("chunks", P, N, N, H, U, U, P, N)
_prefetch = _bind("prefetch", P, N)
_scratch = threading.local()
_header = _bind("header", P, H, H, U, U, U, N)
_parse = _bind("parse", P, N, H, N, P)
_transfer = _bind("transfer", C.c_int, P, N, C.c_double, C.c_int)
_endpoint = _bind("endpoint", C.c_int, P, N, C.c_int) if os.getenv("PV5_RUST_AIO") == "1" else None
_scalars = _bind("scalars", P, P, P, P, P, P, P)

# A Jetson process serves one owner at a time but retains its engine across
# handovers. Swap a complete function table at HELLO, never a live buffer.
_host = None
_calls = 0
_last = None


def host_session(abi):
  global _host, _calls, _last
  selected = {}
  if type(abi) is int and abi == 3 and np is not None:
    try:
      from openpilot.common.pv5_fast import bind, packaged
      signatures = dict(finite=(P, N, N), image=(P, N, P, N), map=(P, N, N, P, N, U),
                        prefetch=(P, N), header=(P, H, H, U, U, U, N), parse=(P, N, H, N, P))
      functions = {k: bind('pv5_jl_' + k, C.c_int, *args, library=packaged) for k, args in signatures.items()}
      if all(functions.values()):
        selected = functions
    except (ImportError, OSError, AttributeError, TypeError):
      pass
    selected['requested'] = True
  _host = selected
  _calls, _last = 0, None


def _used():
  global _calls, _last
  _calls += 1
  _last = time.monotonic()


def activity():
  # Only completed native work counts. Report relative age across devices.
  requested = _host.get('requested', False) if _host is not None else os.getenv('PV5_RUST_FAST') == '1'
  ready = _host.get('header') is not None if _host is not None else _header is not None
  age = None if _last is None else max(0., time.monotonic() - _last)
  state = 'off' if not requested else 'missing' if not ready else 'ready' if not _calls else 'active' if age <= 4 else 'stale'
  return {'state': state, 'calls': _calls, 'age': age}


class _Span(C.Structure):
  _fields_ = [('base', P), ('length', N)]


def endpoint(fd, buffers, write):
  """One FunctionFS request under the owner's existing signal mask/watchdog."""
  if _endpoint is None or not 0 < len(buffers) <= 64 or type(fd) is not int:
    return None
  views = [memoryview(b) for b in buffers]
  if not all(v.c_contiguous and (write or not v.readonly) for v in views):
    return None
  arrays = [np.frombuffer(v, np.uint8) for v in views]
  spans = (_Span * len(arrays))(*(_Span(a.ctypes.data, a.nbytes) for a in arrays))
  result = _endpoint(fd, spans, len(spans), int(write))
  if result < 0:
    raise OSError(-result, os.strerror(-result))
  return result


def stage_scalars(views, inputs, prev):
  if _scalars is None:
    return False
  arrays = (inputs['desire_pulse'], inputs['traffic_convention'], inputs['action_t'],
            prev, views['desire'], views['traffic_convention'], views['action_t'])
  if not all(type(a) is np.ndarray and a.dtype == np.float32 and a.flags.c_contiguous and
             a.flags.aligned and a.size == n for a,n in zip(arrays, (8,2,2,8,8,2,2))):
    return False
  if (arrays[0].shape != (8,) or prev.shape != (8,) or not all(a.flags.writeable for a in arrays[3:])
      or any(a.shape not in ((a.size,), (1, a.size)) for a in arrays)
      or any(src.ndim > dst.ndim for src,dst in zip(arrays[1:3], arrays[5:]))):
    return False
  if _scalars(*(a.ctypes.data for a in arrays)) != 1:
    return False
  _used()
  return True


def transfer(sock, views, deadline, write):
  # Only real Linux local sockets. A missing implementation may fall back
  # before I/O. A native failure must NEVER replay already transferred bytes.
  if (_transfer is None or type(sock) is not socket.socket
      or sock.family != socket.AF_UNIX or sock.type != socket.SOCK_STREAM or not 1 <= len(views) <= 12
      or not all(v.c_contiguous and (write or not v.readonly) for v in views)):
    return False
  if deadline is None:
    # The original socket timeout applies per partial operation. Do not
    # convert it into an earlier absolute packet deadline.
    timeout = sock.gettimeout()
    if not timeout or timeout <= 0:
      return False
    deadline = -timeout
  elif deadline < 0:
    raise TimeoutError('IPC send deadline exceeded' if write else 'IPC deadline exceeded')
  arrays = [np.frombuffer(v, np.uint8) for v in views]
  bufs = (_Span * len(views))(*(_Span(a.ctypes.data, a.nbytes) for a in arrays))
  status = _transfer(sock.fileno(), bufs, len(bufs), deadline, int(write))
  if status == 1:
    return True
  if status == -1 or (status == -2 and write):
    raise TimeoutError('IPC send deadline exceeded' if write else 'IPC deadline exceeded')
  if status == -2:
    raise ConnectionError('partial IPC packet timed out')
  raise ConnectionError('IPC disconnected during send' if write else 'IPC disconnected')


def finite(value):
  fn = _finite if _host is None else _host.get('finite')
  if fn is not None and value.flags.c_contiguous and value.dtype in (np.float32, np.float16):
    result = fn(value.ctypes.data, value.nbytes, value.itemsize)
    if result >= 0:
      _used()
      return result == 1
  return bool(np.isfinite(value).all())


def image(src, dst):
  fn = _image if _host is None else _host.get('image')
  if (fn is None or src.dtype != np.uint8 or dst.dtype != np.float16 or
      not src.flags.c_contiguous or not dst.flags.c_contiguous or not dst.flags.writeable or
      src.size != dst.size or np.shares_memory(src, dst)):
    return False
  if fn(src.ctypes.data, src.nbytes, dst.ctypes.data, dst.nbytes) != 1:
    return False
  _used()
  return True


def map_bytes(raw, offset, expand):
  fn = _map if _host is None else _host.get('map')
  if fn is None:
    return None
  data = np.frombuffer(raw, np.uint8)
  size = data.nbytes + (196608 if expand else -196608)
  if not 0 < size <= 1 << 20:
    return None
  # One private transient buffer per direction. The caller gets immutable
  # bytes, so a subsequent frame cannot change an outstanding request.
  key = 'expanded' if expand else 'compact'
  out = getattr(_scratch, key, None)
  if out is None or out.size != size:
    out = np.empty(size, np.uint8)
    setattr(_scratch, key, out)
  status = fn(data.ctypes.data, data.nbytes, offset, out.ctypes.data, size, int(expand))
  if status == 1:
    _used()
    return out.tobytes()
  return False if status == 0 else None


def stage_map(value, target):
  if (_map is None or value.dtype not in (np.float32, np.uint8) or value.size != 65536 or target.dtype != np.float32 or
      target.size != 65536 or not value.flags.c_contiguous or not target.flags.c_contiguous or
      not target.flags.writeable or np.shares_memory(value, target)):
    return False
  return _map(value.ctypes.data, value.nbytes, 0, target.ctypes.data, target.nbytes, 1 if value.dtype == np.uint8 else 2) == 1


def wire_header(version, kind, seq, flags, length, align):
  fn = _header if _host is None else _host.get('header')
  if (fn is None or not all(isinstance(v, int) for v in (kind, seq, flags))
      or not 0 <= kind <= 65535 or not 0 <= seq <= 0xffffffff or not 0 <= flags <= 0xffffffff
      or not 0 <= length <= 16 << 20):
    return None
  out = C.create_string_buffer(32)
  pad = fn(out, version, kind, seq, flags, length, align)
  if pad >= 0:
    _used()
  return (out.raw, pad) if pad >= 0 else None


def parse_header(view, offset, version, align):
  fn = _parse if _host is None else _host.get('parse')
  if fn is None:
    return None
  row = (U * 4)()
  pad = fn(C.byref(C.c_char.from_buffer(view, offset)), len(view)-offset, version, align, row)
  # Reuse the reference protocol's diagnostic errors and desync latch on rejection.
  return (*row, pad) if pad >= 0 else None


class Batch(list):
  """AIO can consume the contiguous backing store without a second b''.join."""
  def __init__(self, data):
    self.data = data
    view = memoryview(data)
    super().__init__(view[i:i+32768] for i in range(0, len(data), 32768))


def packets(parts, size, kind, seq, workspace=None):
  if _chunks is None or not 1 <= len(parts) <= 32 or not isinstance(seq, int) or not 0 <= seq <= 0xffffffff:
    return None
  count = (size + 32719) // 32720
  wire_size = ((size + count*48 + 16383) // 16384) * 16384
  if not count or wire_size > (1 << 20) + 32768:
    return None
  crc = 0
  for part in parts:
    crc = zlib.crc32(part, crc)
  arrays = [np.frombuffer(part, np.uint8) for part in parts]
  spans = (_Span * len(arrays))(*(_Span(a.ctypes.data, a.nbytes) for a in arrays))
  # Only the synchronous writer may reuse this span. Its AIO backend copies
  # every submitted packet to a kernel-owned slot before returning to Python.
  if workspace is not None:
    if (not workspace or type(workspace[0]) is not np.ndarray or workspace[0].dtype != np.uint8
        or workspace[0].ndim != 1 or not workspace[0].flags.c_contiguous or not workspace[0].flags.writeable
        or workspace[0].size < wire_size or any(np.shares_memory(workspace[0], a) for a in arrays)):
      workspace[:] = [np.empty(wire_size, np.uint8)]
    data = workspace[0][:wire_size]
  else:
    data = np.empty(wire_size, np.uint8)
  if _chunks(spans, len(spans), size, kind, seq, crc, data.ctypes.data, wire_size) == count:
    _used()
    return Batch(memoryview(data))
  return None


def prefetch(payload):
  fn = _prefetch if _host is None else _host.get('prefetch')
  if fn is None or not isinstance(payload, memoryview) or not payload.c_contiguous:
    return None
  src = np.frombuffer(payload, np.uint8)
  return fn(src.ctypes.data, src.nbytes)
