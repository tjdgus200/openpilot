"""Reuse the vendored C fault generator against the Rust writer on Linux."""
import ast
import ctypes
import os
from pathlib import Path
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT/'tools/jetlink'))
import test_request_writer as original

pytestmark = pytest.mark.skipif(sys.platform != 'linux' or not os.getenv('PV5_RUST_STATIC'), reason='needs Linux Rust staticlib')


@pytest.fixture(scope='module')
def fault_library(tmp_path_factory):
  folder = tmp_path_factory.mktemp('rustwriter')
  tree = ast.parse(Path(original.__file__).read_text())
  code = next(ast.literal_eval(n.value) for n in ast.walk(tree) if isinstance(n,ast.Assign)
              and getattr(n.targets[0],'id',None) == 'harness')
  code = code.replace('#include "request_writer.c"', '#define DEPTH 128').replace('fake_syscall','__wrap_syscall')
  source = folder/'fault.c'
  source.write_text(code)
  path = folder/'fault.so'
  subprocess.run(['gcc','-O2','-shared','-fPIC',str(source),'-Wl,--wrap=syscall','-Wl,--whole-archive',
                  os.environ['PV5_RUST_STATIC'],'-Wl,--no-whole-archive','-lpthread','-ldl','-lm','-o',str(path)],check=True)
  lib = ctypes.CDLL(str(path),use_errno=True)
  real = original.library()
  for suffix in ('create','poll','send','close'):
    name = 'jetlink_writer_'+suffix
    fn = getattr(lib,'pv5_'+name)
    fn.argtypes = getattr(real,name).argtypes
    fn.restype = getattr(real,name).restype
    setattr(lib,name,fn)
  return lib


@pytest.mark.parametrize('mode', [0,1,2,3,4,5,6,8,9])
def test_completion(fault_library,mode):
  original.test_completion_reordering_and_faults_keep_context_until_close(fault_library,mode)


@pytest.mark.parametrize('test', [
  original.test_failed_destroy_never_releases_owned_context,
  original.test_deferred_send_returns_before_notifications_and_owns_all_bytes,
  original.test_deferred_late_error_latches_before_next_send,
  original.test_deferred_close_does_not_destroy_pending_kernel_buffers,
  original.test_small_physical_writes_preserve_framed_bytes_and_bounded_ownership,
])
def test_lifetime(fault_library,test):
  test(fault_library)
