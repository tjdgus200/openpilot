"""PC tests for the Jetson-only cache generation. No GPU or USB I/O."""
import importlib.util
from pathlib import Path
import sys
from types import SimpleNamespace as NS
import threading

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'third_party/jetlink'))
from jetlink.server.cache import EngineCache
from jetlink.server.session import EngineHost, Request
from jetlink.spec import ModelSpec


def module(name, path):
  spec = importlib.util.spec_from_file_location(name, ROOT / path)
  mod = importlib.util.module_from_spec(spec)
  spec.loader.exec_module(mod)
  return mod


@pytest.fixture
def builder(monkeypatch):
  monkeypatch.setitem(sys.modules, 'tensorrt', NS(__version__='10.3.0', IProgressMonitor=object, BuilderFlag=NS(FP16=7)))
  b = module('trt_build_test', 'third_party/jetlink/jetlink/server/backends/trt/build.py')
  monkeypatch.setattr(b, 'device_tag', lambda device=0: 'Orin-sm87')
  return b


@pytest.mark.parametrize('tegra,source,pv5', [(False,True,True),(True,False,True),(True,True,False),(True,True,True)])
def test_scope(builder, monkeypatch, tegra, source, pv5):
  files = {Path('/etc/nv_tegra_release'): tegra, ROOT / 'SOURCE_COMMIT': source,
           ROOT / 'tools/pv5_radar_labels/runtime/notices/provenance.json': pv5}
  monkeypatch.setattr(Path, 'is_file', lambda self: files.get(self, False))
  assert builder._pv5_jetson() is (tegra and source and pv5)


@pytest.mark.parametrize('version,scope,new', [('10.3.0',True,True),('10.3.0',False,False),
                                               ('10.13.3.9',True,False),('11.0',False,False)])
def test_key(builder, version, scope, new, tmp_path):
  builder.PV5_JETSON = scope
  builder.trt.__version__ = version
  key = 'trt' + version + '.Orin-sm87' + ('.pv5r1' if new else '')
  assert builder.version_tag() == key
  assert builder.timing_cache_path(tmp_path).name == 'timing.' + key + '.cache'


def test_build_once_and_reload(builder, tmp_path):
  spec = ModelSpec(sha256='a'*64, nbytes=32, frame_skip=4, input_shapes={'new_img': (1,1,1,2), 'state_history': (1,2)},
                   output_shapes={'outputs': (1,3), 'next_state_history': (1,2)}, output_slices={'plan': slice(0,3)}, checkpoint=None)
  builder.PV5_JETSON = False
  cache = EngineCache(tmp_path, NS(tag=builder.version_tag, suffix='.plan'))
  old = cache.entry(spec.sha256)
  old.path.write_bytes(b'prior')
  old.write_meta({'spec':spec.to_dict()})
  cache.model_path(spec.sha256).write_bytes(bytes(32))
  builder.PV5_JETSON = True
  entry = cache.entry(spec.sha256)
  assert entry.path.name == 'a'*16 + '.trt10.3.0.Orin-sm87.pv5r1.plan'
  assert not entry.exists
  starts = []
  host = EngineHost.__new__(EngineHost)
  host.cache, host.loaded, host.job, host.lock = cache, None, None, threading.RLock()
  host._start = lambda job, *args: starts.append(job.load_only)
  request = Request(spec.sha256, spec.nbytes, spec.frame_skip)
  host.request(request, None)
  entry.path.write_bytes(b'candidate')
  entry.write_meta({'spec':spec.to_dict()})
  host.request(request, None)
  assert starts == [False, True]
  assert old.path.read_bytes() == b'prior'
  assert cache.entry('b'*64).path != entry.path


@pytest.mark.parametrize('version,tag,meta,finite,expected', [
  ('10.3.0','a.pv5r1','10.3.0',True,0), ('10.13.3.9','a.pv5r1','10.3.0',True,74),
  ('10.3.0','a','10.3.0',True,74), ('10.3.0','a.pv5r1','10.13.3.9',True,74),
  ('10.3.0','a.pv5r1','10.3.0',False,76)])
def test_probe(monkeypatch, tmp_path, version, tag, meta, finite, expected):
  before = sys.path[:]
  try:
    p = module('pv5_probe', 'tools/jetlink/probe_release.py')
    monkeypatch.setattr(sys,'argv',['probe',str(tmp_path)])
    monkeypatch.setattr(p.subprocess,'run',lambda *a,**kw: None)
    orig = Path.is_file
    monkeypatch.setattr(Path,'is_file',lambda self: True if self.name in ('nv_tegra_release','provenance.json') else orig(self))
    spec = dict(sha256='a'*64, nbytes=32, frame_skip=4)
    calls = []
    def run():
      calls.append(True)
      return {'plan': np.array([1.0 if finite else np.nan])}
    loaded = NS(spec=NS(to_dict=lambda: spec, warped_shape=(1,), packed_nelem=1), host_inputs={},
                queues=NS(reset=lambda: None, step_into=lambda *a:None, feedback=lambda *a:None), engine=NS(run=run))
    host = NS(request=lambda *a:None,status=lambda *a:{'state':'ready'},loaded=loaded,close=lambda:None)
    backend = NS(runtime_version=version,tag=lambda:tag)
    cache = NS(entry=lambda sha:NS(meta=lambda:{'trt_version':meta,'backend':'trt'}))
    for name in ('blink_driver','update_host','radar_label_runtime','pv5_lane_runtime'):
      monkeypatch.setitem(sys.modules,name,NS(prepare_optional=lambda *a:None))
    monkeypatch.setitem(sys.modules,'model_pin',NS(read_spec=lambda *a:spec))
    monkeypatch.setitem(sys.modules,'jetlink.server.backends.trt',NS(TrtBackend=lambda:backend))
    monkeypatch.setitem(sys.modules,'jetlink.server.cache',NS(EngineCache=lambda *a:cache))
    monkeypatch.setitem(sys.modules,'jetlink.server.session',NS(EngineHost=lambda *a:host, Request=Request))
    if expected:
      with pytest.raises((RuntimeError,ValueError)):
        p.main()
      assert p.STEP == expected
      assert len(calls) == (1 if expected == 76 else 0)
    else:
      p.main()
      assert len(calls)==3
  finally:
    sys.path[:] = before
