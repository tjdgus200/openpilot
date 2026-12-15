"""Offline byte-for-byte comparison and single-process CPU measurements."""
from extract import ROOT,DATA
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
import sys,struct,subprocess,importlib,time,json,argparse,statistics,gc,hashlib
EXE=ROOT/'target/release'/('pv5-replay.exe' if sys.platform=='win32' else 'pv5-replay')
MODES=dict(canref='can',battery='can',radar='can',tracking='tracking',hud='hud',notice='notice')
HEAD=struct.Struct('<QIBB')
def frames(buf):
    items=[]
    i=0
    while i<len(buf):
        t,a,b,n=HEAD.unpack_from(buf,i)
        i+=14
        if n>64 or i+n>len(buf):raise ValueError('bad frame')
        items.append((t,a,b,buf[i:i+n]))
        i+=n
    return items
def file(i,m):
    return DATA/f'{i:03d}.{MODES[m]}'
def prepare(m,mod,path,raw=None):
    if MODES[m]=='can':
        if raw is None:raw=frames(path.read_bytes())
        return mod.prepare_frames(raw) if m=='canref' else raw
    return mod.prepare(path.read_bytes())
def check(job):
    i,modes=job
    raw=None
    stats={}
    for m in modes:
        mod=importlib.import_module('bench.'+m)
        path=file(i,m)
        if MODES[m]=='can' and raw is None:raw=frames(path.read_bytes())
        arg=prepare(m,mod,path,raw)
        ref=mod.run(arg)
        rust=subprocess.check_output([EXE,m,'run',path])
        h=4 if m in ('hud','radar') else 0
        size=41 if m=='radar' else (mod.OUT.size if hasattr(mod,'OUT') else getattr(mod,'SIZE',1))
        assert (len(ref)-h)%size==0
        n=(len(ref)-h)//size
        if h:assert struct.unpack_from('<I',ref)[0]==n
        item=dict(rows=n,bytes=len(ref),equal=ref==rust,sha=hashlib.sha256(ref).hexdigest())
        if m=='notice':
            item.update(lead=sum(ref[::3]),warning=sum(ref[1::3]),completed=int(any(ref[2::3])))
        if m=='tracking':
            item.update(mature=sum(row[2]>=6 for row in mod.OUT.iter_unpack(ref)))
        if ref!=rust:
            idx=next((j for j,(a,b) in enumerate(zip(ref,rust)) if a!=b),min(len(ref),len(rust)))
            item.update(first=divmod(idx-h,size),rust_bytes=len(rust))
        stats[m]=item
        del arg,ref,rust
    return i,stats
def bench(m,n,repeats,emit):
    mod=importlib.import_module('bench.'+m)
    paths=[file(i,m) for i in range(n)]
    args=[prepare(m,mod,p) for p in paths]
    def once():
        for a in args:mod.run(a,emit=emit)
    gc.collect()
    once()
    def pytime():
        passes=0
        start=time.perf_counter_ns()
        c=time.process_time_ns()
        while True:
            once()
            passes+=1
            if time.perf_counter_ns()-start>=550000000:break
        return (time.process_time_ns()-c,time.perf_counter_ns()-start,passes)
    def rstime():
        return tuple(map(int,subprocess.check_output([EXE,m,'bench',*paths]).split()))
    runs={'py':[],'rs':[]}
    for j in range(repeats):
        for key in (('py','rs') if j%2==0 else ('rs','py')):
            cpu,wall,k=(pytime if key=='py' else rstime)()
            runs[key].append(dict(cpu_ms=cpu/k/1e6,wall_ms=wall/k/1e6,passes=k))
    p,r=[statistics.median(x['cpu_ms'] for x in runs[key]) for key in runs]
    return dict(segments=n,python_ms=p,rust_ms=r,percent_less=(1-r/p)*100,runs=runs)
if __name__=='__main__':
    ap=argparse.ArgumentParser()
    ap.add_argument('action',choices=['check','bench'])
    ap.add_argument('modes',nargs='*')
    ap.add_argument('--count',type=int,default=12)
    ap.add_argument('--workers',type=int,default=4)
    ap.add_argument('--repeats',type=int,default=3)
    ap.add_argument('--no-python-pack',action='store_true',help='sensitivity test, omit Python validation record packing only')
    ap.add_argument('--out',type=Path,default=ROOT/'results')
    a=ap.parse_args()
    a.out.mkdir(exist_ok=True)
    modes=a.modes or list(MODES)
    assert all(m in MODES for m in modes)
    if a.action=='check':
        results={m:[] for m in modes}
        with ProcessPoolExecutor(a.workers) as pool:
            for i,row in pool.map(check,((i,modes) for i in range(a.count))):
                for m,x in row.items():
                    results[m].append(x)
                    if not x['equal']:print('mismatch',i,m,x,flush=True)
                if i%10==9: print(i+1,flush=True)
        ok=True
        for m,rows in results.items():
            n=sum(x['rows'] for x in rows)
            success=all(x['equal'] for x in rows) and n>0
            ok &= success
            print(m,success,n,sum(bool(x['rows']) for x in rows))
            (a.out/(m+'.check.json')).write_text(json.dumps(rows,indent=1))
        sys.exit(0 if ok else 1)
    for m in modes:
        data=bench(m,a.count,a.repeats,not a.no_python_pack)
        print(m,data['python_ms'],data['rust_ms'],data['percent_less'],flush=True)
        (a.out/(m+('.lean.json' if a.no_python_pack else '.bench.json'))).write_text(json.dumps(data,indent=1))
