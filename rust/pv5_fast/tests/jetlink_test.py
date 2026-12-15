"""Explicit native path checks, independent of the upstream compatibility tests."""
import ast
import os
from pathlib import Path
import socket
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

import numpy as np
from jetlink import pv5_fast as f, request_chunks as chunks, protocol as p
from jetlink.transport.base import Message

ROOT = Path(__file__).resolve().parents[3]


class LayoutTests(unittest.TestCase):
  def test_only_active_tree_is_loaded(self):
    module = ast.parse((ROOT/'openpilot/selfdrive/ui/ui.py').read_text(encoding='utf-8'))
    main = next(n for n in module.body if isinstance(n, ast.FunctionDef) and n.name == 'main')
    select = next(n for n in main.body if isinstance(n,ast.If) and getattr(n.test,'id',None) == 'BIG_UI')
    self.assertFalse(any('layouts.main' in (n.module or '') for n in module.body if isinstance(n,ast.ImportFrom)))
    for big in (True, False):
      calls = []
      def load(name, *args):
        calls.append(name)
        return type('Module', (), {'MainLayout':int, 'MiciMainLayout':str})
      scope = {'BIG_UI':big, '__builtins__':{'__import__':load}}
      exec(compile(ast.Module([select],type_ignores=[]),'layout','exec'),scope)
      self.assertEqual(calls,['openpilot.selfdrive.ui.' + ('' if big else 'mici.') + 'layouts.main'])
      self.assertIsInstance(scope['layout'],int if big else str)


@unittest.skipUnless(os.getenv('PV5_RUST_FAST') == '1','requires PV5 Rust library')
class JetlinkTests(unittest.TestCase):
  def test_native_symbols(self):
    for name in ('_finite','_image','_map','_chunks','_header','_parse','_scalars','_prefetch'):
      self.assertIsNotNone(getattr(f,name),name)

  def test_excluded_kernels_are_not_shipped(self):
    from openpilot.common.pv5_fast import _library
    lib = _library()
    self.assertIsNotNone(lib)
    for name in ('jl_receive_chunk', 'display_b64_decode', 'display_frame_read', 'display_frame_pack',
                 'display_manifest_json', 'geometry_centerline_strip', 'geometry_centerline_width_specs'):
      self.assertFalse(hasattr(lib, 'pv5_' + name), name)
    self.assertFalse(hasattr(f, 'output'))
    self.assertFalse(hasattr(f, 'receive_chunk'))

  def test_half_and_image(self):
    bits = np.arange(65536,dtype=np.uint16)
    half = bits.view(np.float16)
    self.assertTrue(f.finite(half[np.isfinite(half)]))
    self.assertFalse(f.finite(half))
    for x in half[~np.isfinite(half)]:
      self.assertFalse(f.finite(np.array([x],np.float16)))
    for x in (np.inf, -np.inf, np.nan):
      self.assertFalse(f.finite(np.array([x],np.float32)))
    self.assertTrue(f.finite(np.array([0.,-0.,1.,1.e-40],np.float32)))
    src = bits.astype(np.uint8)
    out = np.empty_like(src,dtype=np.float16)
    self.assertTrue(f.image(src,out))
    self.assertEqual(out.tobytes(),src.astype(np.float16).tobytes())

  def test_scalars(self):
    from openpilot.selfdrive.modeld.jetlink.inputs import fill_inputs
    prev = np.zeros(8,np.float32)
    views = dict(desire=np.zeros((1,8),np.float32),action_t=np.zeros((1,2),np.float32),
                 traffic_convention=np.zeros((1,2),np.float32),navigation=np.ones(47,np.float32),
                 nav_map=np.ones((256,256),np.float32))
    other = {k:v.copy() for k,v in views.items()}
    prior = prev.copy()
    rng = np.random.default_rng(73)
    for i in range(100):
      value = rng.random(8,dtype=np.float32)
      value[:4] = [1.,.99,np.nextafter(np.float32(.99),np.float32(1)),float(i%2)]
      inputs = dict(desire_pulse=value,action_t=value[4:6].copy(),traffic_convention=value[6:].copy())
      with patch.object(f,'_scalars',None):
        fill_inputs(other,inputs,prior)
      self.assertTrue(f.stage_scalars(views,inputs,prev))
      for name in ('desire','traffic_convention','action_t'):
        self.assertEqual(views[name].tobytes(),other[name].tobytes())
      self.assertEqual(prev.tobytes(),prior.tobytes())
    fill_inputs(views,inputs,prev)
    self.assertFalse(views['nav_map'].any() or views['navigation'].any())

  def test_wire_and_duplicates(self):
    for size in (1,16336,16337,32719,32720,32721,65440,459000,1048576):
      payload = (bytes(range(256))*4096)[:size]
      with patch.object(f,'_chunks',None):
        expected = chunks.packets(8,55,(payload,))
      actual = chunks.packets(8,55,(b'',payload[:11],payload[11:32722],payload[32722:]),contiguous=True)
      self.assertIsInstance(actual,f.Batch)
      self.assertEqual(actual.data,b''.join(expected))
      size0 = p.unpack_header(actual[0])[5]
      self.assertEqual(f.prefetch(actual[0][32:32+size0]), len(actual.data)-len(actual[0]))
      rx = chunks.Receiver()
      for row in actual:
        _,_,kind,seq,flags,n,_ = p.unpack_header(row)
        msg = Message(kind,seq,flags,row[32:32+n])
        result = rx.accept(msg,0)
        if result is None:
          self.assertIsNone(rx.accept(msg,0))
      self.assertEqual(bytes(result.payload),payload)
      self.assertIsNone(rx.accept(msg,55))

  @unittest.skipUnless(sys.platform == 'linux','Linux only')
  def test_partial_and_disconnect(self):
    self.assertIsNotNone(f._transfer)
    data = bytes(range(256))*4096
    tx,rx = socket.socketpair()
    with tx,rx,ThreadPoolExecutor(1) as pool:
      tx.setsockopt(socket.SOL_SOCKET,socket.SO_SNDBUF,4096)
      buf = bytearray(len(data))
      deadline = time.monotonic()+2
      task = pool.submit(f.transfer,rx,[memoryview(buf)],deadline,False)
      self.assertTrue(f.transfer(tx,[memoryview(data[:8192]),memoryview(data[8192:])],deadline,True))
      self.assertTrue(task.result(3))
      self.assertEqual(data,buf)
      tx.settimeout(.5)
      rx.settimeout(.5)
      self.assertTrue(f.transfer(tx,[memoryview(b'abc')],None,True))
      self.assertTrue(f.transfer(rx,[memoryview(buf)[:3]],None,False))
      self.assertEqual(buf[:3],b'abc')
      with self.assertRaises(TimeoutError):
        f.transfer(rx,[memoryview(buf)],time.monotonic()+.01,False)
      tx.sendall(b'x')
      with self.assertRaisesRegex(ConnectionError,'partial'):
        f.transfer(rx,[memoryview(buf)],time.monotonic()+.02,False)
      tx.close()
      with self.assertRaises(ConnectionError):
        f.transfer(rx,[memoryview(buf)],time.monotonic()+.1,False)

  @unittest.skipUnless(sys.platform == 'linux' and os.getenv('PV5_RUST_AIO')=='1','Linux AIO only')
  def test_native_aio_and_endpoint(self):
    from jetlink.transport.request_writer import Writer,library
    from openpilot.selfdrive.modeld.jetlink.aio import Reader,load_library
    for lib in (library(),load_library()):
      self.assertTrue(os.path.samefile(lib._name,os.environ['PV5_RUST_LIB']))
    with tempfile.TemporaryFile() as fp:
      writer = Writer(fp.fileno(),library(),regular=True,deferred=True,quantum=8192)
      try:
        packets = chunks.packets(8,77,(bytes(range(256))*3900,),contiguous=True,workspace=writer.workspace)
        expected = bytes(packets.data)
        writer.send(packets,.5)
        changed = chunks.packets(8,78,(bytes(3900*256),),contiguous=True,workspace=writer.workspace)
        self.assertIs(changed.data.obj.base, packets.data.obj.base)
        self.assertNotEqual(expected,bytes(packets.data))
      finally:
        writer.close()
      reader = Reader(fp.fileno(),load_library(),offset_step=16384)
      try:
        dest = bytearray(16384)
        for i in range(0,len(expected),16384):
          self.assertEqual(reader.read_into(dest),16384)
          self.assertEqual(dest,expected[i:i+16384])
      finally:
        reader.close()
    with tempfile.TemporaryFile() as fp:
      self.assertEqual(f.endpoint(fp.fileno(),[b'abc',b'd'],True),4)
      fp.seek(0)
      buf = bytearray(16)
      self.assertEqual(f.endpoint(fp.fileno(),[buf],False),4)
      self.assertEqual(buf[:4],b'abcd')
      with self.assertRaises(OSError):
        f.endpoint(-1,[buf],False)
