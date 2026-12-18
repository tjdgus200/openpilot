"""PC-only matched CPU comparison. Alternate order on a single reserved affinity, same model and inputs."""
from compare import *
import tempfile, shutil, signal

def stop(a, b):
    raise TimeoutError('benchmark timed out')
signal.signal(signal.SIGALRM, stop)
reverse = os.environ.get('JET_REVERSE') == '1'

def run(k, d):
    so = next((Path(ort.__file__).parent / 'capi').glob('libonnxruntime.so.1.*'))
    exe = os.environ.get('JET_BIN', str(bindir / 'jet-engine'))
    proc = subprocess.Popen([exe, str(so), str(d)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, env={**os.environ, 'JET_PAIR_SYNC': '1'})
    try:
        signal.alarm(360)
        assert proc.stdout.readline().strip() == 'ready'
        baseline = json.loads((work / k / 'python1.json').read_text())
        rust_rows = []

        def trigger(i):
            proc.stdin.write(str(i) + '\n')
            proc.stdin.flush()
            rust_rows.append(json.loads(proc.stdout.readline()))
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
            if i % 2 == int(reverse):
                trigger(i)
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
            if i % 2 != int(reverse):
                trigger(i)
        rows = rows[2:]
        assert rows[0]['hashes'] == rows[10]['hashes']
        assert proc.wait(timeout=20) == 0
        rust_rows = rust_rows[2:]
        for i, (a, b, c) in enumerate(zip(rows, rust_rows, baseline, strict=True)):
            assert i == a['frame'] == b['frame'] == c['frame']
            assert a['hashes'] == b['hashes'] == c['hashes'], (k, i)
        record(work / k / ('interleaved_reverse.json' if reverse else 'interleaved.json'), {'python': rows, 'rust': rust_rows})
        print(k, 'match', [(round(np.median([v['total'] for v in run]) / 1000000.0, 2), round(np.median([v['prep'] + v['feedback'] for v in run]) / 1000000.0, 3)) for run in [rows, rust_rows]], flush=True)
    finally:
        signal.alarm(0)
        if proc.poll() is None:
            proc.kill()
            proc.wait()
if __name__ == '__main__':
    core = max(os.sched_getaffinity(0))
    os.sched_setaffinity(0, [core])
    print('one CPU', core, 'ORT', ort.__version__, flush=True)
    for k in sys.argv[1:] or sorted(models, reverse=reverse):
        with tempfile.TemporaryDirectory(prefix='jet-pair-') as tmp:
            d = Path(tmp) / k
            d.mkdir()
            for p in ['prepared.onnx', 'contract.json', *[f'{i}.bin' for i in range(12)]]:
                shutil.copyfile(work / k / p, d / p)
            run(k, d)
            gc.collect()
