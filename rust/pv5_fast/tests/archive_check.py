from pathlib import Path
import sys, base64, numpy as np, json
root=Path(__file__).resolve().parents[3]
sys.path.extend([str(root/'tools/pv5_rust_replay'),str(root/'tools/jetlink')])
from openpilot.selfdrive.ui.onroad import path_geometry as geo
from jetlink import pv5_fast as fast,request_chunks as chunks,protocol as p
from jetlink.transport.base import Message
import importlib.util
spec=importlib.util.spec_from_file_location('active_hud_protocol',root/'tools/jetlink/hud_protocol.py')
hp=importlib.util.module_from_spec(spec)
spec.loader.exec_module(hp)
assert str(root) in geo.__file__ and str(root) in fast.__file__
import extract as archive
archive.REF = root
from extract import events, inventory
from concurrent.futures import ProcessPoolExecutor
def one(path):
  native=geo._RUST_SAMPLE_PATH
  assert native and fast._chunks and hp._DISPLAY_B64_ENCODE
  frames=diff=packets=0
  maxerr=0.
  for event in events(path):
    if event.which()!='modelV2':continue
    position=event.modelV2.position
    if len(position.x)!=33:continue
    line=np.column_stack((position.x,position.y,position.z)).astype(np.float32)
    if not np.isfinite(line).all(): continue
    d=2.;ds=[]
    while d<100:ds.append(d);d+=d*.15
    ds.append(100.)
    geo._RUST_SAMPLE_PATH=None
    expected=geo.sample_path(line,ds)
    geo._RUST_SAMPLE_PATH=native
    actual=geo.sample_path(line,ds)
    err=float(np.max(np.abs(actual-expected)))
    assert err<1e-10
    maxerr=max(maxerr,err)
    diff+=int(err!=0)
    frames+=1
    if frames%20==1:
      data=event.as_builder().to_bytes()
      enc=hp._b64encode(data)
      assert enc==base64.b64encode(data) and base64.b64decode(enc)==data
      wire=chunks.packets(0x4000,frames,(enc,),contiguous=True)
      assert isinstance(wire,fast.Batch)
      recv=chunks.Receiver()
      for frame in wire:
        _,_,t,seq,flags,size,_=p.unpack_header(frame)
        out=recv.accept(Message(t,seq,flags,frame[32:32+size]),0)
      assert bytes(out.payload)==enc
      packets+=1
  return frames,diff,maxerr,packets
if __name__=='__main__':
  paths=inventory(Path(sys.argv[1]))
  with ProcessPoolExecutor(3) as pool:
    results=list(pool.map(one,paths))
  stats=dict(segments=len(paths),with_path=sum(bool(r[0]) for r in results),paths=sum(r[0] for r in results),changed=sum(r[1] for r in results),max_error=max(r[2] for r in results),display_wire_roundtrips=sum(r[3] for r in results))
  print(stats)
  Path('archive_stats.json').write_text(json.dumps(stats))
