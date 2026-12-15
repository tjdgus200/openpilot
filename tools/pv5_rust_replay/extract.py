"""Prepare private, local-only inputs from recorded PV5 log segments; no vehicle I/O."""
import sys,sqlite3,struct,zstandard,capnp,json,hashlib,re,os
from pathlib import Path
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from functools import lru_cache
ROOT=Path(__file__).resolve().parent
DATA=ROOT/'data'
REF=ROOT/'reference'
sys.path[:0]=[str(ROOT),str(ROOT/'bench'),str(REF),str(REF/'opendbc_repo'),str(REF/'tools/jetlink')]
@lru_cache
def schema():
 c=REF/'openpilot/cereal'
 return capnp.SchemaParser().load(str(c/'log.capnp'), imports=[str(c),str(REF/'opendbc_repo/opendbc/car')])
def events(path):
 with path.open('rb') as f,zstandard.ZstdDecompressor(max_window_size=128<<20).stream_reader(f) as dec:
  buf=dec.read((256<<20)+1)
 if not buf or len(buf)>256<<20:raise ValueError('invalid segment size')
 yield from schema().Event.read_multiple_bytes(buf,traversal_limit_in_words=2**22)
def inventory(base):
 with sqlite3.connect((base/'archive.sqlite').resolve().as_uri()+'?mode=ro',uri=True) as db:
  rows=db.execute("""SELECT f.id,s.manifest FROM segments s JOIN links l ON l.segment_id=s.id JOIN files f ON f.id=l.file_id
    WHERE f.name LIKE '%rlog%' AND f.status='complete' ORDER BY s.created DESC LIMIT 120""").fetchall()
 first={};extra=[];used=set()
 for key,meta in rows:
  if key in used:continue
  if not re.fullmatch('[A-Za-z0-9_-]+',key):raise ValueError('bad key')
  used.add(key)
  trip=json.loads(meta)['segment'].rpartition('--')[0]
  if trip not in first:first[trip]=key
  else:extra.append(key)
 return [base/'objects'/key/'rlog.zst' for key in list(first.values())+extra]
def one(job):
 i,path,mode=job
 name=f'{i:03d}'
 dest=DATA/(name+'.'+mode)
 if mode=='can':
  counts=Counter()
  buf=bytearray()
  pack=struct.Struct('<QIBB').pack
  for e in events(path):
   k=e.which()
   if k=='can':
    now=e.logMonoTime
    for f in e.can:
     a,b,d=f.address,f.src,f.dat
     if b>2:continue
     if len(d)>64:raise ValueError('invalid DLC')
     buf.extend(pack(now,a,b,len(d)));buf.extend(d)
     counts['frames']+=1
     if b==1 and 0x3a5<=a<=0x3c4:counts['radar']+=1
     if b==0 and a==0x215:counts['cells']+=1
    counts['can']+=1
   elif k=='liveTracks':counts['tracks']+=1
   elif k=='carParams' and str(e.carParams.carFingerprint)!='KIA_PV5':raise ValueError('vehicle mismatch')
 elif mode in ('hud','notice','tracking'):
  mod=__import__(mode)
  buf=mod.extract(events(path))
  counts=Counter(bytes=len(buf))
 else:raise ValueError(mode)
 tmp=dest.with_suffix('.'+mode+'.part')
 tmp.write_bytes(buf);os.replace(tmp,dest)
 return (name,dict(counts))
if __name__=='__main__':
 import argparse
 ap=argparse.ArgumentParser()
 ap.add_argument("mode",choices=['can','hud','notice','tracking'])
 ap.add_argument("--archive",type=Path,required=True)
 ap.add_argument("--count",type=int,default=12)
 ap.add_argument("--start",type=int,default=0)
 ap.add_argument("--workers",type=int,default=4)
 a=ap.parse_args()
 DATA.mkdir(exist_ok=True)
 inp=inventory(a.archive)
 jobs=[(i,inp[i],a.mode) for i in range(a.start,min(a.count,len(inp)))]
 with ProcessPoolExecutor(a.workers) as workers:
  for item in workers.map(one,jobs):
   print(*item,flush=True)
