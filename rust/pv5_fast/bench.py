"""Run once per backend in a fresh Linux process with project & JetLink on PYTHONPATH."""
import base64
import json
import os
import time
from types import SimpleNamespace

import numpy as np
import hud_protocol as hud
from jetlink import packed_codec as codec, pv5_fast as fast, request_chunks as chunks, protocol
from jetlink.transport.base import Message
from jetlink.input_cast import native_u8_to_f16
from openpilot.selfdrive.modeld.jetlink.inputs import fill_inputs
from openpilot.selfdrive.ui.onroad.path_geometry import sample_path
from openpilot.selfdrive.carrot.route_points import limit_route_points
from openpilot.selfdrive.carrot.server.services.asset_manifest import inject_asset_manifest

enabled = os.getenv('PV5_RUST_FAST') == '1'
assert bool(fast._image) == enabled
rng = np.random.default_rng(461)
image = rng.integers(256, size=(2, 6, 128, 256), dtype=np.uint8)
dest = np.empty_like(image, dtype=np.float16)
pixels = rng.integers(256, size=(256, 256), dtype=np.uint8)
shapes = dict(desire=(1,8), traffic_convention=(1,2), action_t=(1,2), nav_map=(1,1,256,256), navigation=(1,47))
sizes = [int(np.prod(s)) for s in shapes.values()]
packed = np.zeros(sum(sizes), np.float32)
spec = SimpleNamespace(stateful=True, packed_shapes=shapes, packed_sizes=sizes, packed_nbytes=packed.nbytes)
views = {k:arr.reshape(shapes[k]) for k,arr in zip(shapes,np.split(packed,np.cumsum(sizes[:-1])),strict=True)}
inputs = dict(desire_pulse=np.zeros(8,np.float32), traffic_convention=np.array([0,1],np.float32),
              action_t=np.zeros(2,np.float32),nav_map=pixels,navigation=np.ones(47,np.float32))
prev = np.zeros(8,np.float32)

def prepare():
  fill_inputs(views, inputs, prev)

prepare()
compact, ok = codec.encode(packed, spec)
assert ok and codec.decode(compact,spec) == packed.tobytes()
parts = (bytes(16), image, compact)
reply = bytes(16) + rng.random(6500,dtype=np.float32).tobytes()
lut = np.arange(256, dtype=np.float16).view(np.uint16)
native_cast = native_u8_to_f16()
def convert():
  if not fast.image(image, dest):
    np.take(lut, image.reshape(-1), out=dest.reshape(-1).view(np.uint16),mode='clip')

workspace = []
def frame(data):
  packets = chunks.packets(0x4000, 3, data, contiguous=True,workspace=workspace)
  return packets.data if isinstance(packets, fast.Batch) else b''.join(packets)

def messages(data):
  wire = memoryview(data)
  for at in range(0,len(wire),32768):
    row = wire[at:at+32768]
    _,_,kind,seq,flags,size,_ = protocol.unpack_header(row)
    yield Message(kind,seq,flags,row[32:32+size])

def restore(msgs):
  rx = chunks.Receiver()
  for msg in msgs:
    result = rx.accept(msg, 0)
  return result.payload

msgs = list(messages(bytearray(frame(parts))))
assert bytes(restore(msgs)) == b''.join(memoryview(p).cast('B') for p in parts)
def check_reply():
  output = np.frombuffer(reply, np.float32, 6500, 16).copy()
  return output if np.all(np.isfinite(output)) else None

def cycle():
  prepare()
  encoded, ok = codec.encode(packed,spec)
  assert ok
  body = restore(messages(frame((parts[0],image,encoded))))
  codec.decode(body[16+image.size:],spec)
  convert()
  return check_reply()

def cycle_cast():
  global convert
  saved = convert
  try:
    if not enabled:
      convert = lambda:native_cast(image,dest)
    return cycle()
  finally:
    convert = saved

assert cycle().tobytes() == reply[16:] and np.array_equal(dest,image)
line = rng.random((33,3),dtype=np.float32)
line[:,0] = np.linspace(0,140,33)
distances = list(np.geomspace(2,100,29))
points = [(i,-i) for i in range(20000)]
assets = dict(schemaVersion=1, assets=[dict(id=str(i),kind='bundle',path='generated/a.js',hash='a'*64) for i in range(128)])
raw = reply[:16384]
b64 = base64.b64encode(raw)
cases = {'jetlink_cycle':cycle, 'inputs':prepare, 'pack_map':lambda:codec.encode(packed,spec),
         'unpack_map':lambda:codec.decode(compact,spec), 'tx':lambda:frame(parts),
         'rx':lambda:restore(msgs), 'image':convert, 'reply':check_reply,
         'ui':lambda:sample_path(line,distances), 'hud_encode':lambda:hud._b64encode(raw),
         'hud_decode':lambda:base64.b64decode(b64),'hud_frame':lambda:hud.HEADER.pack(1.) + raw,
         'nav':lambda:limit_route_points(points,4096),'web':lambda:inject_asset_manifest('<script id="carrotAssetManifest" type="application/json"></script>',assets)}
if native_cast is not None:
  cases['c_cast'] = lambda:native_cast(image,dest)
  cases['jetlink_cycle_c'] = cycle_cast

result = {}
for key,fn in cases.items():
  for _ in range(16):
    fn()
  start = time.process_time_ns()
  samples = []
  for _ in range(500):
    tick = time.perf_counter_ns()
    fn()
    samples.append((time.perf_counter_ns()-tick)/1e3)
  result[key] = [round((time.process_time_ns()-start)/500e3,2),round(float(np.percentile(samples,95)),2)]
print(json.dumps(result))
