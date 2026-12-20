"""Combine matched CPU replays. Keep timings and reference hashes for independent inspection."""
from pathlib import Path
from statistics import median
import json
import math
import os
import sys

ROOT = Path(__file__).resolve().parents[1]
WORK = Path(os.environ['JET_WORK'])
TARGET = Path(sys.argv[1])
NAMES = ('python', 'rust')
PASSES = ('interleaved', 'interleaved_reverse')
if not __debug__:
    raise RuntimeError("run without optimization for assertion checks")


def read(path):
    return json.loads(path.read_bytes())


def stats(rows):
    def measure(data):
        ordered = sorted(data)
        return {'median_ms': median(data)/1e6, 'p95_ms': ordered[math.ceil(0.95*len(data))-1]/1e6}
    return {name: measure([sum(frame[k] for k in keys) for frame in rows])
            for name, keys in [('support', ['prep','feedback']), ('engine', ['engine']), ('total', ['total'])]}


def summarize(pair):
    out = {name: stats(pair[name]) for name in NAMES}
    for part in ('support','engine','total'):
        def med(name):
            return out[name][part]['median_ms']
        out[part+'_change_pct'] = (med('rust')/med('python')-1)*100
        out[part+'_delta_ms'] = med('rust')-med('python')
    paired = [r['total']-p['total'] for p, r in zip(pair['python'],pair['rust'],strict=True)]
    out['median_paired_total_delta_ms'] = median(paired)/1e6
    out['total_rust_shorter'] = sum(v < 0 for v in paired)
    return out


report = {'base':'d29895d4244a28adef6ba94276fd2eabe9f1e653', 'environment': 'WSL x86_64, ONNX Runtime 1.23.2 CPU EP, 1 thread, sequential, optimizations disabled, single CPU affinity', 'inputs':'12 deterministic synthetic frames per model after 2 warmups. Same sequence twice with opposite measurement order. No physical I/O or Jetson timing.', 'models':{}, 'unit':'Raw elapsed time in ns; summary in ms. P95 uses nearest rank. Hashes are SHA-256.', 'totals':{'unique_frames':0,'unique_tensor_comparisons':0,'exact_wire_outputs':0}}
overall = {n: [] for n in NAMES}
by_run = {run:{n:[] for n in NAMES} for run in PASSES}
for path in sorted((ROOT/'engine/profiles').glob('*.json')):
    k = path.stem
    profile = read(path)
    d = WORK/k
    contract = read(d/'contract.json')
    for fld in ('prepared','spec','key','io'):
        assert profile[fld] == contract[fld], (k,fld)
    wire = read(d/'session.json')
    assert wire['exact_replies']==14 and wire['resident_model_on_reconnect']
    assert all(wire[x] is True for x in ('bad_model_rejected','reset_and_hello_gate','truncation_and_nonfinite_rejected'))
    previous = read(d/'python1.json')
    assert len(previous)==12 and previous[0]['hashes']==previous[10]['hashes']
    hashes = [p['hashes'] for p in previous]
    pair = {n:[] for n in NAMES}
    timing = {}
    for run in PASSES:
        data = read(d/(run+'.json'))
        timing[run] = {}
        for n in NAMES:
            assert len(data[n])==12
            for i,row in enumerate(data[n]):
                assert row['frame']==i and row['hashes']==hashes[i],(k,i,n)
                assert row['total']==row['prep']+row['engine']+row['feedback']
            rows = [{key:value for key,value in row.items() if key!='hashes'} for row in data[n]]
            timing[run][n]=rows
            pair[n].extend(rows)
            by_run[run][n].extend(rows)
            overall[n].extend(rows)
    report['totals']['unique_frames']+=len(hashes)
    report['totals']['unique_tensor_comparisons']+=sum(map(len,hashes))
    report['totals']['exact_wire_outputs']+=wire['exact_replies']
    m = summarize(pair)
    report['models'][k] = dict(summary=m,session=wire,hashes=hashes,timing=timing,prepared=profile['prepared'])
    print(k, *(round(m[n]['total']['median_ms'],2) for n in NAMES), round(m['total_change_pct'],2), round(m['support_change_pct'],2))
assert len(report['models'])==8
report['totals']['timed_frames_each']=len(overall['rust'])
report['runs']={name:summarize(rows) for name,rows in by_run.items()}
report['overall']=summarize(overall)
report['wire_benchmark_windows_us']={name:read(ROOT/'session/tests'/('bench_'+name+'.json')) for name in NAMES}
TARGET.write_text(json.dumps(report, indent=2)+'\n',encoding='utf-8')
print(report['totals'])
print(report['overall'])
print('order variation',[(k,round(x['total_change_pct'],3),round(x['support_change_pct'],3)) for k,x in report['runs'].items()])
