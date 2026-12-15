"""Oracle: actual pinned OEM decoder, backed by its original checksum implementation."""
import ast,struct
from types import SimpleNamespace as NS
from pathlib import Path
from itertools import groupby
from opendbc.car.crc import CRC16_XMODEM
from opendbc.car.hyundai.pv5_convenience import ConvenienceSignals
ROOT=Path(__file__).resolve().parents[1]/'reference/opendbc_repo/opendbc/car/hyundai'
def load():
    ns=dict(CRC16_XMODEM=CRC16_XMODEM,ConvenienceSignals=ConvenienceSignals)
    for name in ['hyundaicanfd.py','pv5_oem_navi.py']:
        source=ast.parse((ROOT/name).read_text(encoding='utf8'))
        if name=='hyundaicanfd.py':
            source.body=[n for n in source.body if getattr(n,'name','')=='hkg_can_fd_checksum']
        else:
            source.body=[n for n in source.body if not isinstance(n,(ast.Import,ast.ImportFrom))]
        exec(compile(source,name,'exec'),ns)
    return ns['Pv5OemNavi']
Decoder=load()
OUT=struct.Struct('<QQBQBQBQddQ?Q?dddHBQBIQBI')
def prepare_frames(frames):
    return [(t,[(a,d,b) for _,a,b,d in fs]) for t,fs in groupby(frames,key=lambda f:f[0])]
def run(batches,emit=True):
    dec=Decoder()
    pt=NS(bus=0,ts_nanos={},dat={})
    out=bytearray()
    for t,frames in batches:
        for a,d,b in frames:
            if a==0x364 and b==0:
                pt.ts_nanos['CANFD_HDA_INFO_364']={'LinkClass':t}
                pt.dat[a]=d
        geo=NS(left=NS(position=0.),right=NS(position=0.),monoTime=0)
        ret=NS(canValid=True,canTimeout=False,gearShifter='drive',pv5OemLaneGeometry=geo)
        dec.update([(t,frames)],pt,ret)
        if not emit:continue
        g=getattr(ret,'vehicleGps',{})
        get=lambda key:getattr(ret,key,0)
        out.extend(OUT.pack(t,get('pv5CameraLineCountMonoTime'),get('pv5CameraLineCountCandidate'),
            get('pv5VehicleMapLaneCountMonoTime'),get('pv5VehicleMapLaneCountCode'),
            get('pv5VehicleTbtMonoTime'),get('pv5VehicleTbtTurnInfo'),geo.monoTime,geo.left.position,geo.right.position,
            get('pv5LeadDepartureMonoTime'),get('pv5LeadDepartureActive'),g.get('sampleMonoTime',0),g.get('valid',False),
            g.get('latitude',0.),g.get('longitude',0.),g.get('speed',0.),g.get('headingDeg',0),g.get('ageHint',0),
            get('vehicleNaviTurnMonoTime'), get('vehicleNaviTurnInfo'),get('vehicleNaviTurnDistance'),
            get('pv5VehicleTbtMonoTime'), get('pv5VehicleTbtIcon'),get('pv5VehicleTbtDistanceM')))
    return bytes(out)
