"""Synthetic boundary tests. Do not count these as road observations."""
from compare import EXE,HEAD,frames
from bench import notice,canref,tracking,hud,battery,radar
import struct,subprocess,tempfile,unittest,binascii
from pathlib import Path

def invoke(mode,blob,expect_fail=False):
    with tempfile.TemporaryDirectory() as d:
        f=Path(d)/'input'
        f.write_bytes(blob)
        proc=subprocess.run([EXE,mode,'run',f],capture_output=True)
        if expect_fail:
            assert proc.returncode!=0 and b'panicked' not in proc.stderr
        else:
            proc.check_returncode()
        return proc.stdout

def raw(t,a,b,data):
    return HEAD.pack(t,a,b,len(data))+data

def sample(i,f=7,tid=34,d=10.,v=.4,age=0,shift=0.,w=0.):
    t=1_000_000_000+i*50_000_000
    return notice.REC.pack(t,t-age,t,t,t,t,tid,f,0. if f&4 else 16.,d,v,0.,-1.7,1.7,.95,.95,-1.8+shift,1.6+shift+w)

class Cases(unittest.TestCase):
    def compare(self,mod,data):
        name=mod.__name__.split('.')[-1]
        if mod in (canref,battery,radar):
            arg=frames(data)
            if mod is canref:arg=mod.prepare_frames(arg)
        else:arg=mod.prepare(data)
        ref=mod.run(arg)
        self.assertEqual(invoke(name,data),ref)
        return ref
    def adv(self,seq):
        out=self.compare(notice,b''.join(seq))
        return sum(out[::3]),sum(out[1::3]),sum(out[2::3])
    def test_lead_confirmation_and_dedup(self):
        self.assertEqual(self.adv([sample(0)]+[sample(i,31,d=10.+i*.4) for i in range(1,22)]+
                                   [sample(22)]+[sample(i,31,d=10.+i*.4) for i in range(23,34)])[0],1)
    def test_rearm(self):
        def episode(i):
            return [sample(i)]+[sample(i+k,31,d=10.+k*.4) for k in range(1,9)]
        self.assertEqual(self.adv(episode(0)+[sample(i,3) for i in range(9,52)]+episode(52))[0],2)
    def test_stale_and_suppressed(self):
        for stale,dup in [(300000001,0),(0,256)]:
            self.assertEqual(self.adv([sample(0)]+[sample(i,31|dup,d=10.+i*.4,age=stale) for i in range(1,20)])[0],0)
    def test_lane_window(self):
        for shift,w,warn in [(0.,0.,0),(.22,0.,1),(-.16,.32,1)]:
            self.assertEqual(self.adv([sample(i,195,shift=shift,w=w) for i in range(105)]),(0,warn,5))
    def test_lane_timeout(self):
        self.assertEqual(self.adv([sample(0,195),sample(6001,195)]),(0,0,1))
    def test_crc_counter_and_expiry(self):
        def frame(i,c,ok=True):
            d=bytearray(16)
            d[2]=c
            d[4]=4
            crc=binascii.crc_hqx(d[2:]+b'\x30\x02',0)^0x041d
            d[:2]=(crc^int(not ok)).to_bytes(2,'little')
            return raw(1_000_000+i*50_000_000,0x230,1,d)
        blob=frame(0,255)+frame(1,0)+frame(2,1,False)+frame(3,2)+frame(4,3)+raw(500000000,0,0,b'')
        result=self.compare(canref,blob)
        self.assertEqual([r[2] for r in canref.OUT.iter_unpack(result)],[0,4,0,0,4,0])
    def test_tracking_reset(self):
        seq=bytearray()
        for i in range(25):
            seq.extend(tracking.SCAN.pack(i+1,int(i!=18)))
            if i!=18:seq.extend(tracking.REC.pack(34,i!=12,12.,1.,-.1,.02,float(i)))
        rows=list(tracking.OUT.iter_unpack(self.compare(tracking,seq)))
        self.assertEqual([rows[i][2] for i in [11,12,13,18]],[12,0,1,1])
    def test_bad_lengths(self):
        for m in ('canref','battery','radar','tracking','hud','notice'):
            invoke(m,b'\xff',True)
    def test_invalid_battery_pages(self):
        buf=bytearray()
        for i,(addr,data) in enumerate([(0x215,bytes([0,0,0,2,1])+bytes(27)),
              (0x215,bytes([0,0,0,2,14])+bytes(27)),(0x215,bytes([0,0,0,2,3])+bytes(27)),
              (0x2fa,bytes(32)),(0x2fa,b'\xff'*32),(0x235,b'\xff'),(0x15d,bytes(32)),(0x145,b''),(0x25a,b'')]):
            buf.extend(raw(10**9+i*50000000,addr,0,data))
        self.compare(battery,buf)
    def test_hud_limits(self):
        data=struct.pack('<I',5)+b''.join(hud.REC.pack(50.,d,y,2.,float('nan'),0.,0.,36,0,1)
                for d,y in [(0.,0.),(180.,12.),(180.01,1.),(1.,12.01),(5.,0.)])
        self.assertEqual(struct.unpack_from('<I',self.compare(hud,data))[0],2)
    def test_radar_wrong_bus_length(self):
        data=raw(10,0x3a5,2,bytes(24))+raw(20,0x3a5,1,bytes(23))
        self.assertEqual(self.compare(radar,data),bytes(4))

if __name__=='__main__':unittest.main()
