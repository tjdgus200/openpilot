"""Replay the pinned advisories on standardized inputs; no drive controls."""
from types import SimpleNamespace as NS
import struct
import numpy as np
from bench.canref import Decoder,ConvenienceSignals
from openpilot.selfdrive.controls.lib.pv5_lead_departure_notice import Pv5LeadDepartureNotice
from openpilot.selfdrive.selfdrived.pv5_lane_startup import LaneStartupCheck
from openpilot.selfdrive.modeld.pv5_lane_height import scale_lane_geometry
# BOOTTIME now, radar, front, departure, lane, model; lead ID; flags; physical inputs
REC=struct.Struct('<6QiI10d')
OUT=struct.Struct('<???')
def model_fields(m):
    lines=m.laneLines
    if len(lines)!=4 or len(m.roadEdges)!=2 or len(m.laneLineProbs)!=4:return (0,False,False,0.,0.,0.,0.)
    x=np.array(lines[1].x)
    def coords(lines):
        return np.array([[list(l.y),list(l.z)] for l in lines]).transpose(0,2,1)
    a=coords(lines)
    if m.meta.pv5LaneHeightApplied:
        ok=True
    else:
        a,_,ok=scale_lane_geometry(a,coords(m.roadEdges),x)
    ok=ok and all(len(lines[i].x)>0 and lines[i].x[0]==0 for i in (1,2))
    idle=str(m.meta.laneChangeState)=='off' and str(m.meta.desire)=='none'
    return (m.timestampEof,ok,idle,m.laneLineProbs[1],m.laneLineProbs[2],float(a[1,0,0]),float(a[2,0,0]))
def extract(events):
    dec=ConvenienceSignals()
    decode=Decoder.update.__globals__['_decode_oem_lane_geometry']
    prev=None
    lane=(0,0.,0.)
    radar=(0,0,-1,False,0.,0.)
    model=(0,False,False,0.,0.,0.,0.)
    buf=bytearray()
    for e in events:
        name=e.which()
        t=e.logMonoTime
        if name=='can':
            for f in e.can:
                if f.src!=2:continue
                if f.address==0x11a:dec.observe(f.address,f.dat,t)
                elif f.address==0x1b5:
                    data=f.dat
                    g=decode(data)
                    if g and prev and 0<t-prev[0]<=100000000 and (data[2]-prev[1])%256==1:
                        lane=(t,g[0][1],g[1][1])
                    else:lane=(0,0.,0.)
                    prev=(t,data[2]) if g else None
        elif name=='radarState':
            r=e.radarState
            p=r.leadOne
            radar=(t if e.valid else 0,r.pv5FrontScanMonoTime,p.radarTrackId,p.status and p.radar,p.dRel,p.vRel)
        elif name=='modelV2':
            model=model_fields(e.modelV2) if e.valid else (0,False,False,0.,0.,0.,0.)
        elif name=='carState':
            c=e.carState
            valid=e.valid and c.canValid and not c.canTimeout
            cs=NS(canValid=valid,canTimeout=c.canTimeout)
            dec.publish(t,cs)
            rt,ft,tid,seen,d,v=radar
            mt,ok,idle,pl,pr,ml,mr=model
            lt,l,r=lane
            flags=(valid,str(c.gearShifter)=='drive',c.standstill,getattr(cs,'pv5LeadDepartureActive',False),
                   seen,c.leftBlinker or c.rightBlinker,ok,idle,False)
            buf.extend(REC.pack(t,rt,ft,getattr(cs,'pv5LeadDepartureMonoTime',0),lt,mt,tid,
                     sum(int(x)<<i for i,x in enumerate(flags)),c.vEgo,d,v,c.steeringAngleDeg,l,r,pl,pr,ml,mr))
    return buf
def prepare(buf):
    samples=[]
    for t,rt,ft,dt,lt,mt,tid,f,ego,d,v,angle,l,r,pl,pr,ml,mr in REC.iter_unpack(buf):
        valid,drive,stop,active,seen,blink,ok,idle,dup=[bool(f>>i&1) for i in range(9)]
        geo=NS(monoTime=lt,left=NS(quality=3,position=l),right=NS(quality=3,position=r))
        cs=NS(vEgo=ego,canValid=valid,canTimeout=False,standstill=stop,gearShifter='drive' if drive else 'park',
              pv5LeadDepartureActive=active,pv5LeadDepartureMonoTime=dt,steeringAngleDeg=angle,leftBlinker=blink,
              rightBlinker=False,pv5OemLaneGeometry=geo)
        radar=NS(pv5FrontScanMonoTime=ft,leadOne=NS(radarTrackId=tid,dRel=d,vRel=v,status=seen,radar=seen))
        model=NS(timestampEof=mt,meta=NS(pv5LaneHeightApplied=ok,laneChangeState='off' if idle else 'pre',desire='none'),
                 laneLineProbs=[0,pl,pr,0],laneLines=[None,NS(x=[0],y=[ml]),NS(x=[0],y=[mr]),None])
        samples.append((t,rt,cs,radar,model,valid,dup))
    return samples
def run(samples,emit=True):
    notice=Pv5LeadDepartureNotice()
    lane=LaneStartupCheck()
    out=bytearray()
    for t,rt,cs,radar,model,valid,dup in samples:
        departing=notice.update(t,t,rt,cs,radar,enabled=valid,duplicate_notice=dup)
        warning=lane.observe(t,cs,model,car_valid=valid,model_valid=True)
        if emit:out.extend(OUT.pack(departing,warning,lane.done))
    return bytes(out)
