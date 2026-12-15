"""Reference encoder for PV5 surrounding-radar HUD projection (single segment)."""
import math
import ast
import struct
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'reference/tools/jetlink'))
sys.path.insert(0, str(ROOT / 'reference'))
sys.path.insert(0, str(ROOT / 'reference/openpilot/selfdrive/carrot/cluster'))

REC = struct.Struct('<7d i BB')
OUT = struct.Struct('<i 6d i')

def _which(ev):
  try: return ev.which()
  except Exception: return ''

def extract(events) -> bytes:
  """Pack all PV5 liveTracks points with their contemporaneous car speed."""
  ego_kph = math.nan
  points = []
  pv5 = None
  for ev in events:
    name = _which(ev)
    if name == 'carState':
      try: ego_kph = float(ev.carState.vEgo) * 3.6 if bool(ev.valid) else math.nan
      except (AttributeError, TypeError, ValueError): pass
    elif name == 'carParams':
      try: pv5 = bool(ev.valid) and ev.carParams.carFingerprint == 'KIA_PV5' and not ev.carParams.notCar
      except AttributeError: pv5 = False
    elif name == 'liveTracks':
      if pv5 is False: raise ValueError("non-PV5 source")
      try:
        if not bool(ev.valid): continue
        for p in ev.liveTracks.points:
          def val(field):
            try:
              x = float(getattr(p, field))
              return x if math.isfinite(x) else math.nan
            except (AttributeError, TypeError, ValueError): return math.nan
          try: tid = int(p.trackId)
          except (AttributeError, TypeError, ValueError): tid = -1
          try: source = 0 if str(p.radarSource).rsplit('.', 1)[-1] == 'frontRadar' else 1
          except AttributeError: source = 0
          points.append((ego_kph, val('dRel'), val('yRel'), val('vRel'), val('vLead'), val('yvRel'), val('aRel'), tid, source, int(bool(getattr(p, 'measured', False)))))
      except AttributeError: pass
  return struct.pack('<I', len(points)) + b''.join(REC.pack(*p) for p in points)

def prepare(data: bytes):
  count, = struct.unpack_from('<I', data)
  from types import SimpleNamespace
  source = (ROOT / 'reference/openpilot/selfdrive/carrot/cluster/cluster_route_replay.py').read_text(encoding='utf-8')
  tree = ast.parse(source)
  wanted = {'live_track_to_radar_point', 'renderer_lateral_from_openpilot_yrel', 'safe_optional_float', 'safe_float', 'safe_optional_int', 'safe_get'}
  nodes = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in wanted]
  env = {'math': math, 'Any': object, 'RadarPoint': SimpleNamespace, 'RADAR_MIN_LONGITUDINAL_M': 0.0,
         'RADAR_FRONT_MAX_LONGITUDINAL_M': 180.0,
         'radar_position_is_zero': lambda d, y: abs(d) <= 1e-3 and abs(y) <= 1e-3,
         'is_corner_radar_source': lambda _s: False}
  exec(compile(ast.Module(body=nodes, type_ignores=[]), '<pinned cluster_route_replay AST>', 'exec'), env)
  rows = []
  for i in range(count):
    ego, d, y, v, vl, yv, a, ident, source_id, measured = REC.unpack_from(data, 4 + i * REC.size)
    track = SimpleNamespace(dRel=d, yRel=y, vRel=v, vLead=vl, yvRel=yv, aRel=a,
                            trackId=ident, measured=bool(measured), radarSource='frontRadar' if source_id == 0 else 'cornerRadar')
    rows.append((ego, ident, source_id, track))
  return env['live_track_to_radar_point'], rows

def run(prepared,emit=True) -> bytes:
  """Use the pinned Python HUD conversion as output oracle."""
  live_track_to_radar_point, rows = prepared
  result = []
  for ego, ident, source, track in rows:
    if source != 0: continue
    point = live_track_to_radar_point(track, ident if ident >= 0 else len(result), ego)
    if point is None or not emit: continue
    result.append((ident, point.longitudinal_m, point.lateral_m,
                   point.relative_speed_mps if point.relative_speed_mps is not None else math.nan,
                   point.absolute_speed_kph if point.absolute_speed_kph is not None else math.nan,
                   point.lateral_speed_mps if point.lateral_speed_mps is not None else math.nan,
                   point.relative_accel_mps2 if point.relative_accel_mps2 is not None else math.nan,
                   point.front_track_id if point.front_track_id is not None else -1))
  return struct.pack('<I', len(result)) + b''.join(OUT.pack(*r) for r in result)
