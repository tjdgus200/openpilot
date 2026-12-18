"""Feed v2 protocol frames via pipes, including re-registration and malformed messages."""
from compare import *
from jetlink import protocol as P
import struct, signal

def deadline(a, b):
    raise TimeoutError('wire replay timed out')
signal.signal(signal.SIGALRM, deadline)

def replay(k):
    d = work / k
    so = next((Path(ort.__file__).parent / 'capi').glob('libonnxruntime.so.1.*'))
    exe = os.environ.get('JET_HOST', str(bindir / 'jet-host'))
    proc = subprocess.Popen([exe, 'replay', str(so), str(d), k], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    ref = json.loads((d / 'python1.json').read_text())
    pin = json.loads((d / 'contract.json').read_text())['spec']
    request = {n: pin[n] for n in ('sha256', 'nbytes', 'frame_skip')}
    seq = 0

    def send(kind, payload, reply):
        nonlocal seq
        seq += 1
        if isinstance(payload, dict):
            payload = json.dumps(payload).encode()
        proc.stdin.write(P.pack_header(kind, seq, len(payload)) + payload)
        proc.stdin.flush()
        h = proc.stdout.read(32)
        _, _, msg, s, flags, n, _ = P.unpack_header(h)
        assert msg == reply and seq == s and (n <= 16 << 20), (msg, reply, s, seq, n)
        data = proc.stdout.read(n)
        assert len(data) == n
        if flags & 128:
            assert proc.stdout.read(1) == b'\x00'
        return data

    def select():
        msg = json.loads(send(3, request, 4))
        assert msg['state'] == 'ready' and msg['spec'] == pin

    def infer(i, reset=0, bad=0):
        raw = (d / f'{i}.bin').read_bytes()
        if bad == 1:
            raw = raw[:-4]
        if bad == 2:
            raw = raw[:393216] + struct.pack('<f', float('nan')) + raw[393220:]
        data = send(8, P.pack_infer_req(800 + i, reset) + raw, 9)
        f, status, *_ = P.unpack_infer_resp(data)
        if bad:
            assert status != 0, (bad, status)
        else:
            assert f == 800 + i and status == 0, (f, status)
            assert hashlib.sha256(data[20:]).hexdigest() == ref[i]['hashes']['outputs'], (k, i)
    try:
        signal.alarm(240)
        hello = json.loads(send(1, {'client': {}}, 2))
        assert hello['protocol'] == 2 and hello['stateful_v2'] and (hello['loaded'] == pin['sha256'])
        infer(0, 0, 3)
        assert json.loads(send(3, {**request, 'sha256': 'a' * 64}, 4))['state'] == 'failed'
        infer(0, 0, 3)
        select()
        for i in range(12):
            infer(i, int(i in (0, 10)))
        infer(0, 0, 1)
        infer(0, 0, 2)
        infer(0)
        assert json.loads(send(1, {'client': {}}, 2))['loaded'] == pin['sha256']
        infer(0, 0, 3)
        select()
        infer(0)
        proc.stdin.close()
        assert proc.wait(timeout=10) == 0
        record(d / 'session.json', {'model': k, 'exact_replies': 14, 'bad_model_rejected': True, 'truncation_and_nonfinite_rejected': True, 'reset_and_hello_gate': True, 'resident_model_on_reconnect': True})
        print(k, '14 reply vectors and failure checks passed', flush=True)
    finally:
        signal.alarm(0)
        if proc.poll() is None:
            proc.kill()
            proc.wait()
if __name__ == '__main__':
    aff = sorted(os.sched_getaffinity(0))
    os.sched_setaffinity(0, {aff[0]})
    for k in sys.argv[1:] or sorted(models):
        replay(k)
