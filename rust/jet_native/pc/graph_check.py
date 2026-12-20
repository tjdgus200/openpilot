from compare import *
import tempfile
aff = sorted(os.sched_getaffinity(0))
os.sched_setaffinity(0, {aff[0]})
for k, win in models.items():
    src = original(win)
    with tempfile.TemporaryDirectory(prefix='jet-native-graph-') as d:
        exe = bindir / 'prepare'
        p = Path(subprocess.check_output([exe, k, src, d], text=True).strip())
        assert sha(p / 'prepared.onnx') == json.loads((work / k / 'contract.json').read_text())['prepared']
        wrong = Path(d) / 'invalid.onnx'
        wrong.write_bytes(b'not an ONNX file')
        assert subprocess.run([exe, k, wrong, d], capture_output=True).returncode != 0
        print(k, 'exact transform and wrong source rejected', flush=True)
