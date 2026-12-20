"""PV5 Group 2 frame decoder mirroring the pinned radar_interface.py fields."""
import ast
import struct
from functools import lru_cache
from pathlib import Path


@lru_cache(maxsize=1)
def _interface_helpers():
  src = Path(__file__).resolve().parents[1] / "reference/opendbc_repo/opendbc/car/hyundai/radar_interface.py"
  tree = ast.parse(src.read_text(encoding="utf-8"), filename=str(src))
  wanted = {"PV5_GROUP2_MESSAGE_SIZE", "canfd_group2_track_status", "pv5_group2_raw_evidence"}
  nodes = []
  for node in tree.body:
    if isinstance(node, ast.FunctionDef) and node.name in wanted:
      nodes.append(node)
    elif isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id in wanted for t in node.targets):
      nodes.append(node)
  ns = {}
  exec(compile(ast.Module(body=nodes, type_ignores=[]), str(src), "exec"), ns)
  return ns["canfd_group2_track_status"], ns["pv5_group2_raw_evidence"]


@lru_cache(maxsize=1)
def _decoder():
  """Load production Python fallback bit extraction and the pinned Group 2 DBC fields."""
  import re
  from types import SimpleNamespace as Signal
  root=Path(__file__).resolve().parents[1]/'reference/opendbc_repo/opendbc'
  tree=ast.parse((root/'can/parser.py').read_text(encoding='utf8'))
  ns={'Signal':Signal}
  nodes=[n for n in tree.body if isinstance(n,ast.FunctionDef) and n.name=='get_raw_value']
  exec(compile(ast.Module(body=nodes,type_ignores=[]),'parser.py','exec'),ns)
  source=(root/'dbc/generator/hyundai/hyundai_canfd_radar.py').read_text(encoding='utf8')
  block=source.split('range(0x3a5,')[1].split('"""')[1]
  fields={}
  order=[i*8+j for i in range(64) for j in range(7,-1,-1)]
  for name,bit,width,endian,sign in re.findall(r'SG_ (\w+) : (\d+)\|(\d+)@(\d)([+-])',block):
    start,width=int(bit),int(width)
    le=endian=='1'
    msb,lsb=(start+width-1,start) if le else (start,order[order.index(start)+width-1])
    fields[name]=Signal(msb=msb,lsb=lsb,size=width,is_little_endian=le,is_signed=sign=='-')
  reader=ns['get_raw_value']
  def read(data,name):
    sig=fields[name]
    value=reader(data,sig)
    if sig.is_signed:
      value-=((value>>(sig.size-1))&1)*(1<<sig.size)
    return value
  return read


def run(frames,emit=True):
  records = []
  read = _decoder()
  status_helper, evidence_helper = _interface_helpers()
  for ts, addr, bus, data in frames:
    if bus != 1 or not 0x3A5 <= addr <= 0x3C4 or len(data) != 24:
      continue
    track_id = 32 + addr - 0x3A5
    valid_count = read(data, 'VALID_CNT')
    signal_status = read(data, 'VALID')
    measured, status = status_helper({"VALID_CNT": valid_count, "VALID": signal_status})
    d = read(data, 'LONG_DIST')
    y = read(data, 'LAT_DIST')
    v = read(data, 'REL_SPEED')
    a = read(data, 'REL_ACCEL')
    vy = read(data, 'LAT_SPEED')
    lane = read(data, 'IN_MYLANE')
    evidence = evidence_helper(data)
    sub, miss, related_slot, related_id = evidence
    if not emit:continue
    records.append(struct.pack("<QIBBBBiiiiiBBBBB", ts, addr, track_id,
                               int(measured), status, valid_count, d, y, v,
                               a, vy, lane, sub, miss, related_slot,
                               related_id))
  return struct.pack("<I", len(records)) + b"".join(records)
