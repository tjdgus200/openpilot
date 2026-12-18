"""Offline PC only. Compare the original StatefulQueues and an independent native runner on identical CPU graphs."""
from pathlib import Path, PureWindowsPath
import json, hashlib, sys, os, time, gc, subprocess
import numpy as np
import onnxruntime as ort
from openpilot.common import big_model_catalog as catalog
from jetlink.spec import ModelSpec
from jetlink.queues import StatefulQueues
from jetlink.onnx_patch import patch_file
root = Path(__file__).resolve().parents[1]
hosts = Path(os.environ['JET_TEST_HOSTS'])
models = json.loads(Path(os.environ['JET_WEIGHTS']).read_text(encoding='utf-8-sig'))
work = Path(os.environ['JET_WORK'])
if set(models) != {p.stem for p in (root / 'engine/profiles').glob('*.json')}:
    raise ValueError('expected exactly eight model keys')
bindir = Path(os.environ.get('JET_BIN_DIR', str(root / 'target/release')))
if not __debug__:
    raise RuntimeError('assertions required for QA')

def original(path):
    w = PureWindowsPath(path)
    if w.drive:
        return Path('/mnt') / w.drive[0].lower() / Path(*w.parts[1:])
    return Path(path).resolve(strict=True)

def sha(p):
    with p.open('rb') as fp:
        return hashlib.file_digest(fp, 'sha256').hexdigest()

def record(p, obj):
    tmp = p.with_suffix('.tmp')
    tmp.write_text(json.dumps(obj, indent=2))
    tmp.replace(p)

def frame(i, k, s):
    y, x = np.indices((128, 256), dtype=np.int32)
    n = 0 if i in (0, 10) else i
    a = np.stack([((x * 17 + y * 11 + (x // 23 + y // 19) * 37 + n * 19 + c * 31 + c // 6 * (n // 2) * x // 4) % 256).astype(np.uint8) for c in range(12)])
    packed = np.zeros(s.packed_nelem, dtype=np.float32)
    packed[n % 8] = 1.0
    packed[8] = 1.0
    packed[10] = np.float32(0.1)
    if 'nav_map' in s.packed_shapes:
        m = packed[12:12 + 65536]
        if n not in (4, 5):
            m[:] = (np.arange(65536, dtype=np.float32) + n) % 256
            if k != 'n16-kr-v8':
                m /= 255.0
        packed[-47 + n] = 0.25
    return a.tobytes() + packed.tobytes()

def prepare(k):
    d = work / k
    d.mkdir(exist_ok=True, parents=True)
    src = original(models[k])
    spec = catalog.model_spec(k)
    pin = json.loads((hosts / k / 'usb_host_sha256_release.json').read_bytes())
    assert spec['sha256'] == pin['model']['sha256'] == sha(src) and src.stat().st_size == spec['nbytes']
    s = ModelSpec.from_dict(spec)
    graph = d / 'prepared.onnx'
    if not graph.exists() or not (d / 'contract.json').exists() or sha(graph) != json.loads((d / 'contract.json').read_text())['prepared']:
        patch_file(str(src), str(d / 'build.onnx'))
        (d / 'build.onnx').replace(graph)
    profile = json.loads((root / 'engine/profiles' / (k + '.json')).read_bytes())
    assert profile['spec'] == spec and sha(graph) == profile['prepared'], k
    contract = profile['io']
    record(d / 'contract.json', dict(key=k, prepared=sha(graph), spec=spec, io=contract))
    for i in range(12):
        (d / f'{i}.bin').write_bytes(frame(i, k, s))
    gc.collect()
    print('prepared', k, flush=True)

def python_run(k, run):
    d = work / k
    c = json.loads((d / 'contract.json').read_text())
    s = ModelSpec.from_dict(c['spec'])
    if sha(d / 'prepared.onnx') != c['prepared']:
        raise ValueError(k)
    opts = ort.SessionOptions()
    opts.intra_op_num_threads = opts.inter_op_num_threads = 1
    opts.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
    opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_DISABLE_ALL
    opts.log_severity_level = 3
    sess = ort.InferenceSession(str(d / 'prepared.onnx'), sess_options=opts, providers=['CPUExecutionProvider'])
    data = {v.name: np.zeros(v.shape, dtype={'tensor(float)': np.float32, 'tensor(float16)': np.float16}[v.type]) for v in sess.get_inputs()}
    q = StatefulQueues(s, data)
    names = [v.name for v in sess.get_outputs()]
    frames = [(d / f'{i}.bin').read_bytes() for i in range(12)]
    rows = []
    for i in [0, 1] + list(range(12)):
        raw = frames[i]
        t = time.perf_counter_ns()
        if i in (0, 10):
            q.reset()
        q.step_into(np.frombuffer(raw, np.uint8, s.warped_nbytes).reshape(s.warped_shape), np.frombuffer(raw, np.float32, offset=s.warped_nbytes), data)
        u = time.perf_counter_ns()
        out = dict(zip(names, sess.run(None, data)))
        v = time.perf_counter_ns()
        assert np.isfinite(out['outputs']).all()
        q.feedback(out)
        end = time.perf_counter_ns()
        rows.append(dict(frame=i, prep=u - t, engine=v - u, feedback=end - v, total=end - t, hashes={name: hashlib.sha256(val.tobytes()).hexdigest() for name, val in out.items()}))
    rows = rows[2:]
    assert rows[0]['hashes'] == rows[10]['hashes']
    record(d / f'python{run}.json', rows)
    print('python', k, run, round(np.median([x['total'] for x in rows]) / 1000000.0, 2), flush=True)

def native(k, run):
    d = work / k
    so = next((Path(ort.__file__).parent / 'capi').glob('libonnxruntime.so.1.*'))
    args = [os.environ.get('JET_BIN', str(bindir / 'jet-engine')), str(so), str(d)]
    result = subprocess.run(args, capture_output=True, text=True, timeout=300)
    if result.returncode:
        raise RuntimeError((k, result.returncode, result.stderr[-1500:]))
    rows = json.loads(result.stdout)
    assert len(rows) == 12 and rows[0]['hashes'] == rows[10]['hashes']
    record(d / f'rust{run}.json', rows)
    print('rust', k, run, round(np.median([x['total'] for x in rows]) / 1000000.0, 2), flush=True)
if __name__ == '__main__':
    mode = sys.argv[1]
    for k in sys.argv[2:] or sorted(models):
        if mode == 'prepare':
            prepare(k)
        elif mode == 'first':
            prepare(k)
            python_run(k, 1)
        elif mode.startswith('rust'):
            native(k, int(mode[-1]))
        else:
            python_run(k, int(mode[-1]))
