"""Apply the existing PV5 MyTrack state machine to recorded front detections."""
import struct,math
from types import SimpleNamespace as Point
from opendbc.car.radar_tracks import MyTrack
SCAN=struct.Struct('<QI')
REC=struct.Struct('<IB5d')
OUT=struct.Struct('<QII?4f')
def extract(events):
    buf=bytearray()
    for e in events:
        if e.which()=='carParams' and (e.carParams.carFingerprint!='KIA_PV5' or e.carParams.notCar):
            raise ValueError('unexpected car')
        if e.which()!='liveTracks':continue
        pts=[]
        if e.valid:
            for p in e.liveTracks.points:
                if str(p.radarSource)!='frontRadar':continue
                fields=(p.dRel,p.yRel,p.vRel,p.yvRel,p.vLead)
                if not 32<=p.trackId<64 or not all(map(math.isfinite,fields)):
                    raise ValueError('unexpected front point')
                pts.append(REC.pack(p.trackId,p.measured,*fields))
        buf.extend(SCAN.pack(e.logMonoTime,len(pts)))
        buf.extend(b''.join(pts))
    return buf
def prepare(data):
    idx=0
    scans=[]
    while idx<len(data):
        stamp,n=SCAN.unpack_from(data,idx)
        idx+=SCAN.size
        pts=[]
        for _ in range(n):
            tid,m,d,y,v,vy,vl=REC.unpack_from(data,idx)
            idx+=REC.size
            pts.append(Point(trackId=tid,measured=m,dRel=d,yRel=y,vRel=v,yvRel=vy,vLead=vl,radarSource='frontRadar'))
        scans.append((stamp,pts))
    return scans
def run(scans,emit=True):
    last={}
    buf=bytearray()
    for stamp,pts in scans:
        current={}
        for p in pts:
            t=last.get(p.trackId) or MyTrack(p.trackId,p,0.05000000074505806)
            t.update(p,0.)
            t.write_acceleration(p)
            current[p.trackId]=t
            if emit:buf.extend(OUT.pack(stamp,p.trackId,t.cnt,t.noisy,p.aLead,p.jLead,t.yRel,t.yvRel))
        last=current
    return bytes(buf)
