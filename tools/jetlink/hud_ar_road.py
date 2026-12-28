"""Pair PV5 road previews with live model geometry in one aspect-fit view."""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass, replace
from itertools import chain, islice
import math

import numpy as np

from hud_ar_filter import ArInput, ArRoad, ArVehicle, KEPT, MAX_DT_S, RADAR_TO_CAMERA_M, RoadFilter, lead_middle
from openpilot.common.transformations.camera import DEVICE_CAMERAS, view_frame_from_device_frame
from openpilot.common.transformations.orientation import rot_from_euler

# Road intrinsics come from the same camera table as modeld. The remote JPEG
# covers the entire source image even though its encoded aspect ratio differs.
INTRINSICS = {cfg.fcam.size: cfg.fcam.focal_length
              for (device, _), cfg in DEVICE_CAMERAS.items() if device in ('tici', 'tizi', 'mici')}
WIDE_INTRINSICS = {cfg.ecam.size: cfg.ecam.focal_length
                   for (device, _), cfg in DEVICE_CAMERAS.items() if device in ('tici', 'tizi', 'mici')}
MAX_PICTURE_AGE_S = 0.35
MAX_MODEL_AGE_S = 0.35
MAX_RADAR_AGE_S = 0.25
# Display-only alignment bounds in the comma clock. Never extend radar life
# by the time for which a picture or its model geometry can still be drawn.
MAX_LEAD_SKEW_NS = 100_000_000  # two nominal model intervals
# Match the cluster's minimum raw-vehicle speed. Lower-speed side returns
# need independent vision evidence before a vehicle symbol is warranted.
SIDE_MOVING_KPH = 8.0
ROADSIDE_ECHO_MAX_KPH = 12.0
ROADSIDE_ECHO_MIN_EGO_KPH = 50.0
ROADSIDE_ECHO_MAX_RANGE_M = 20.0
MAX_RADAR_LIST_SIZE = 128
PREVIOUS_FRAME_MIN_NS = 25_000_000
PREVIOUS_FRAME_MAX_NS = 50_000_000
CAPTURE_TOLERANCE_NS = 1_000
# Modeld pairs the inputs by SOF but publishes only the main input's EOF.
# Bound observed EOF skew independently as a conservative display guard.
MAX_WIDE_EOF_DELTA_NS = 20_000_000
MAX_LOCAL_CLOCK_DISAGREEMENT_S = 0.15


class View:
  """Project through the same aspect-fit transform as the camera quad."""

  def __init__(self, focal, width, height, destination, rpy, wide_rpy=None):
    x, y, w, h = destination
    self.k = min(w / width, h / height)
    self.focal = focal
    self.u0, self.v0 = x + w / 2, y + h / 2
    draw_w, draw_h = self.k * width, self.k * height
    self._picture = self.u0 - draw_w / 2, self.v0 - draw_h / 2, draw_w, draw_h
    device_from_calib = rot_from_euler(np.asarray(rpy))
    if wide_rpy is not None:
      device_from_calib = rot_from_euler(np.asarray(wide_rpy)) @ device_from_calib
    self.rows = (view_frame_from_device_frame @ device_from_calib).tolist()

  @classmethod
  def for_frame(cls, width, height, destination, rpy=(0.0, 0.0, 0.0), *, wide=False, wide_rpy=None):
    focal = (WIDE_INTRINSICS if wide else INTRINSICS).get((width, height))
    if focal is None:
      return None
    return cls(focal, width, height, destination, rpy, wide_rpy if wide else None)

  def picture(self):
    return self._picture

  def points(self, x, y, z):
    x, y, z = np.asarray(x, float), np.asarray(y, float), np.asarray(z, float)
    across, down, depth = (a * x + b * y + c * z for a, b, c in self.rows)
    pixels_per_metre = self.focal * self.k / np.maximum(depth, 0.5)
    return np.stack((self.u0 + across * pixels_per_metre, self.v0 + down * pixels_per_metre), axis=-1)

  def metre(self, x):
    return self.focal * self.k / np.maximum(np.asarray(x), 1.0)


@dataclass
class _Sample:
  source_ns: int
  local_capture: float
  data: ArInput
  road: ArRoad
  model_ns: int


@dataclass(frozen=True)
class _WideSample:
  frame_id: int
  model_time_ns: int
  rpy: tuple[float, float, float]
  main: _Sample


def _wide_calibration(calibration):
  try:
    rpy = tuple(float(value) for value in calibration.wideFromDeviceEuler)
  except (AttributeError, TypeError, ValueError, OverflowError):
    return None
  # Apply the same sanity bound as the main calibration before projecting.
  return rpy if len(rpy) == 3 and all(abs(value) <= .5 for value in rpy) else None


def _fresh(sm, name, now, lifetime):
  return (sm.valid.get(name, False) and sm.alive.get(name, False)
          and 0 <= now - sm.recv_time.get(name, 0.0) <= lifetime)


def _line_axes(line, *, lane=False):
  axes = tuple(np.asarray(tuple(axis), dtype=float) for axis in (line.x, line.y, line.z))
  if not 4 <= len(axes[0]) <= 128 or any(axis.shape != axes[0].shape for axis in axes):
    return None
  if not all(np.isfinite(axis).all() and (np.abs(axis) <= 1000).all() for axis in axes):
    return None
  if lane and (np.diff(axes[0]) <= 0).any():
    return None
  return axes


def _motion(sm, now, frame_id, capture_ns, rpy):
  if not _fresh(sm, 'cameraOdometry', now, .3) or not _fresh(sm, 'carState', now, .2):
    return 0.0, 0.0, 0.0, False
  pose = sm['cameraOdometry']
  car_delta = sm.generations.get('carState', 0) - capture_ns
  trans, rot = getattr(pose, 'trans', ()), getattr(pose, 'rot', ())
  if (getattr(pose, 'frameId', None) != frame_id or getattr(pose, 'timestampEof', None) != capture_ns
      or abs(car_delta) > 150_000_000 or len(trans) != 3 or len(rot) != 3):
    return 0.0, 0.0, 0.0, False
  speed = float(getattr(sm['carState'], 'vEgo', math.nan))
  calib_from_device = rot_from_euler(np.asarray(rpy)).T
  side = float((calib_from_device @ tuple(trans))[1])
  yaw = float((calib_from_device @ tuple(rot))[2])
  if not (0 <= speed <= 100 and abs(side) <= 10 and abs(yaw) <= 3):
    return 0.0, 0.0, 0.0, False
  return speed, yaw, side, True


@dataclass(frozen=True)
class _RadarLead:
  d: float
  y: float
  v: float
  track_id: int | None
  speed_kph: float | None

  def vehicle(self, cutin):
    return ArVehicle(self.d + RADAR_TO_CAMERA_M, -self.y, self.d, self.speed_kph, cutin, self.track_id)


def _number(value):
  try:
    return float(value) if type(value) in (int, float) else math.nan
  except OverflowError:
    return math.nan


def _lead_observation(lead, ego_speed, *, tracked=False):
  if getattr(lead, 'status', False) is not True:
    return None
  track_id = getattr(lead, 'radarTrackId', -1)
  if (getattr(lead, 'radar', False) is not True or type(track_id) is not int or not 0 <= track_id < 2**31):
    track_id = None
  if tracked and track_id is None:
    return None
  distance, lateral, relative = (_number(getattr(lead, name, None)) for name in ('dRel', 'yRel', 'vRel'))
  if not (0.5 <= distance <= 150. and abs(lateral) <= 15. and abs(relative) <= 100.):
    return None
  speed = _number(getattr(lead, 'vLead', None))
  # Zero is also LeadData's absent-field default. Confirm it with the
  # ego speed and relative motion before showing a stopped lead.
  speed_known = 0. < speed <= 100. or (speed == 0. and abs(ego_speed + relative) <= .5)
  return _RadarLead(distance, lateral, relative, track_id, speed * 3.6 if speed_known else None)


@dataclass(frozen=True)
class _LiveLead:
  radar_ns: int
  model_ns: int
  expires: float
  target: _RadarLead


def _without_lead(road):
  return replace(road, lead=None, lead_alpha=0., lead_m=0, lead_v=0., close=False, lead_kph=None, lead_cutin=False)


def _radar(sm, now):
  if not _fresh(sm, 'radarState', now, MAX_RADAR_AGE_S):
    return None
  radar = sm['radarState']
  radar_ns = sm.generations.get('radarState', 0)
  model_ns = getattr(radar, 'mdMonoTime', None)
  errors = getattr(radar, 'radarErrors', None)
  if (type(radar_ns) is not int or type(model_ns) is not int or not 0 < model_ns <= radar_ns
      or any(getattr(errors, name, False) is not False for name in
             ('canError', 'radarFault', 'wrongConfig', 'radarUnavailableTemporary'))):
    return None
  wait = getattr(sm, 'hud_role_wait_ns', 0) / 1e9
  sent = (radar_ns - sm.source_monotonic_offset_ns) / 1e9
  expires = min(sent, sm.recv_time['radarState']) + MAX_RADAR_AGE_S - wait
  return (radar, radar_ns, expires) if 0 <= wait and sent <= now <= expires else None


def _ego_speed(sm, now, radar, skew_ns=0):
  car_ns = sm.generations.get('carState', 0)
  used_ns = getattr(radar, 'carStateMonoTime', None)
  wait = getattr(sm, 'hud_role_wait_ns', 0) / 1e9
  if (_fresh(sm, 'carState', now + wait, .2) and type(used_ns) is int and type(car_ns) is int
      and 0 < used_ns <= sm.generations['radarState'] and 0 < car_ns and abs(used_ns - car_ns) <= skew_ns
      and 0 <= now + wait - (car_ns - sm.source_monotonic_offset_ns) / 1e9 <= .2):
    speed = _number(getattr(sm['carState'], 'vEgo', None))
    if 0. <= speed <= 100.:
      return speed
  return math.nan


def _primary_packet(sm, now, mono, previous, last_ns):
  packet = _radar(sm, now)
  if packet is None:
    return None, None
  message, ns, expires = packet
  md = message.mdMonoTime
  if ns < last_ns or mono - md > MAX_LEAD_SKEW_NS:
    return None, None
  # An early radar message may revoke a track, but cannot supply coordinates
  # for the old model. The same packet can be paired when that model arrives.
  exact = message if md == mono else None
  if ns == last_ns and previous is None:
    return exact, None
  ego = _ego_speed(sm, now, message, MAX_LEAD_SKEW_NS)
  target = _lead_observation(getattr(message, 'leadOne', None), ego)
  if target is None:
    return exact, None
  if previous is not None and ns == previous.radar_ns:
    # The immutable publication may outlive the carState that confirmed its
    # zero speed. A repeated draw never refreshes its expiration.
    if target.track_id == previous.target.track_id and target.speed_kph is None and previous.target.speed_kph == 0.:
      target = replace(target, speed_kph=0.)
    expires = min(expires, previous.expires)
  return exact, _LiveLead(ns, md, expires, target) if now <= expires else None


def _continuous(previous, current, refs):
  a, b = previous.target, current.target
  if a.track_id != b.track_id or current.model_ns < previous.model_ns:
    return False
  # The transport can include a loss/replacement between two HUD snapshots.
  if any(md == 0 or track != b.track_id for ns, md, track, _ in refs if previous.radar_ns < ns <= current.radar_ns):
    return False
  if b.track_id is not None:
    return True
  # Anonymous vision leads have no ID. Do not smooth across a position jump.
  dt = (current.model_ns - previous.model_ns) / 1e9
  return abs(b.d - (a.d + a.v * dt)) <= max(4., .18 * b.d) and abs(a.y - b.y) <= 1.8


def _same_body(a, b):
  # LeadData carries no cross-sensor identity link. Only suppress near-
  # identical position and motion observations across different track IDs.
  return abs(a.d - b.d) <= .6 and abs(a.y - b.y) <= .35 and abs(a.v - b.v) <= .75


def _radar_list(radar, name):
  try:
    return islice(iter(getattr(radar, name, ())), MAX_RADAR_LIST_SIZE)
  except TypeError:
    return ()


def _vision_supports_side(lead, model):
  for seen in _radar_list(model, 'leadsV3'):
    try:
      if (seen.prob > .5 and abs(seen.x[0] - lead.d - RADAR_TO_CAMERA_M) <= 1.5
          and abs(seen.y[0] + lead.y) <= .9):
        return True
    except (AttributeError, TypeError, ValueError, IndexError):
      continue
  return False


def _tracked_leads(sources, ego_speed):
  leads = {}
  for item in sources:
    lead = _lead_observation(item, ego_speed, tracked=True)
    if lead is not None:
      leads.setdefault(lead.track_id, lead)
  return leads


def _roadside_echo_ids(leads, protected):
  # A PV5 recording showed five near-static returns spaced 1.7-1.8 m
  # along the guardrail. Look for three distinct close returns in a row,
  # with no independently corroborated vehicle among them.
  sides = ([], [])
  for lead in leads:
    if (lead.track_id not in protected and lead.d <= ROADSIDE_ECHO_MAX_RANGE_M
        and lead.speed_kph is not None and lead.speed_kph < ROADSIDE_ECHO_MAX_KPH
        and lead.speed_kph - 3.6 * lead.v >= ROADSIDE_ECHO_MIN_EGO_KPH):
      points = sides[1] if lead.y < 0. else sides[0]
      points.append(lead)
  echoes = set()
  for points in sides:
    points.sort(key=lambda lead: lead.d)
    for a, b, c in zip(points, points[1:], points[2:]):
      if (1.0 <= b.d - a.d <= 2.5 and 1.0 <= c.d - b.d <= 2.5
          and max(a.y, b.y, c.y) - min(a.y, b.y, c.y) <= .35):
        echoes.update((a.track_id, b.track_id, c.track_id))
  return echoes


def _traffic(radar, model, ego_speed, primary):
  cutin_sources = chain(_radar_list(radar, 'leadsCutIn'), (getattr(radar, 'leadCutInRisk', None),))
  side_sources = chain.from_iterable(_radar_list(radar, name) for name in
                                     ('leadsLeft', 'leadsRight', 'leadsLeft2', 'leadsRight2'))
  cutin_leads = _tracked_leads(cutin_sources, ego_speed)
  side_leads = _tracked_leads(side_sources, ego_speed)
  vision_ids = {lead.track_id for lead in side_leads.values()
                if lead.speed_kph is not None and lead.speed_kph < ROADSIDE_ECHO_MAX_KPH
                and _vision_supports_side(lead, model)}
  protected_ids = set(cutin_leads) | vision_ids | {None if primary is None else primary.track_id}
  echo_ids = _roadside_echo_ids(side_leads.values(), protected_ids)
  traffic = []
  accepted = {}
  primary_cutin = False
  for leads, cutin in ((cutin_leads, True), (side_leads, False)):
    for track_id, lead in leads.items():
      if primary is not None and (track_id == primary.track_id or _same_body(lead, primary)):
        if cutin and track_id == primary.track_id and _same_body(lead, primary):
          primary_cutin = True
        continue
      if track_id in accepted:
        continue
      if not cutin and (track_id in echo_ids or lead.speed_kph is None
                        or (lead.speed_kph < SIDE_MOVING_KPH and track_id not in vision_ids)):
        continue
      if any(_same_body(lead, other) for other in accepted.values()):
        continue
      accepted[track_id] = lead
      traffic.append(lead.vehicle(cutin))
  traffic.sort(key=lambda vehicle: (vehicle.distance_m, vehicle.track_id))
  return primary_cutin, tuple(traffic)


class ArRoadSource:
  """Keep bounded history in the source clock and render only coherent pairs.

  Source capture tuples are (frame ID, source EOF ns, local EOF seconds,
  source width, source height) and must describe the picture being drawn.
  """

  def __init__(self):
    self._roads = RoadFilter()
    self._history = deque(maxlen=KEPT)
    self._wide_history = deque(maxlen=KEPT)
    self.reset()

  def reset(self):
    self._roads.reset()
    self._history.clear()
    self._wide_history.clear()
    self._last_model = 0
    self._last_radar = 0
    self._live = None
    self._lead_epoch = 0
    self._paired = False
    self._projected_key = self._projected = None

  def update(self, sm, now):
    if (not sm.valid.get('carParams', False)
        or not _fresh(sm, 'modelV2', now, MAX_MODEL_AGE_S)
        or not _fresh(sm, 'liveCalibration', now, 1.0)):
      self.reset()
      return
    cp, calibration = sm['carParams'], sm['liveCalibration']
    if cp.carFingerprint != 'KIA_PV5' or cp.notCar or str(calibration.calStatus) != 'calibrated':
      self.reset()
      return
    wide_rpy = _wide_calibration(calibration)
    if wide_rpy is None:
      self._wide_history.clear()
    mono = sm.generations.get('modelV2', 0)
    try:
      if not mono:
        self.reset()
      elif mono == self._last_model:
        # A radar-only snapshot can revoke even an already projected picture.
        radar = self._observe(sm, now, mono)
        if radar is not None and self._live is not None:
          self._late_pair(sm, now, radar)
      elif not self._record(sm, now, mono, calibration, wide_rpy):
        self.reset()
    except (AttributeError, KeyError, TypeError, ValueError, IndexError, OverflowError):
      self.reset()

  def _late_pair(self, sm, now, radar):
    # Narrow and wide histories share this sample. Fill a missing observation
    # without stepping either filter twice or losing it on the next HUD draw.
    sample = self._history[-1]
    target = self._live.target
    if sample.road.lead is not None and sample.data.lead_epoch == self._lead_epoch:
      if sample.road.lead_kph is None and target.speed_kph is not None:
        sample.road = replace(sample.road, lead_kph=target.speed_kph)
      return
    cutin, traffic = _traffic(radar, sm['modelV2'], _ego_speed(sm, now, radar), target)
    sample.data = replace(sample.data, lead_epoch=self._lead_epoch, lead=(target.d, target.y, target.v))
    sample.road = replace(sample.road, lead=(target.d + RADAR_TO_CAMERA_M, -target.y), lead_alpha=1.,
                          lead_m=round(target.d), lead_v=target.v, lead_kph=target.speed_kph,
                          lead_cutin=cutin, close=False, traffic=traffic)

  def _observe(self, sm, now, mono):
    previous = self._live
    radar, live = _primary_packet(sm, now, mono, previous, self._last_radar)
    stamp = sm.generations.get('radarState', 0)
    if type(stamp) is int:
      self._last_radar = max(self._last_radar, stamp)
    if (live is None or previous is None or now > previous.expires
        or not _continuous(previous, live, getattr(sm, 'hud_radar_refs', ()))):
      if previous is not None:
        self._lead_epoch += 1
      self._paired = False
    if live is not None and live.model_ns == mono:
      self._paired = True
    self._live = live
    return radar

  def _record(self, sm, now, mono, calibration, wide_rpy):
    model = sm['modelV2']
    fid, capture_ns = int(model.frameId), int(model.timestampEof)
    capture = capture_ns / 1e9
    local_capture = (capture_ns - sm.source_monotonic_offset_ns) / 1e9
    if (not 0 <= fid < 2**32 or not 0 < capture_ns <= mono <= capture_ns + int(MAX_MODEL_AGE_S * 1e9)
        or not 0 <= now - local_capture <= MAX_MODEL_AGE_S):
      return False
    prev = self._history[-1] if self._history else None
    if prev is not None and (mono < self._last_model or capture_ns <= prev.source_ns or fid <= prev.data.frame_id):
      self.reset()
      prev = None
    rpy = tuple(float(value) for value in calibration.rpyCalib)
    height = tuple(float(value) for value in calibration.height)
    if len(rpy) != 3 or not all(abs(v) <= .5 for v in rpy) or len(height) != 1 or not .4 <= height[0] <= 3.0:
      return False
    path = _line_axes(model.position)
    lanes = tuple(_line_axes(line, lane=True) for line in model.laneLines)
    probs = tuple(float(prob) for prob in model.laneLineProbs)
    if (path is None or len(lanes) != 4 or any(line is None for line in lanes)
        or len(probs) != 4 or not all(0 <= prob <= 1 for prob in probs)):
      return False
    speed, yaw, side, motion = _motion(sm, now, fid, capture_ns, rpy)
    radar = self._observe(sm, now, mono)
    live = self._live
    primary = live.target if live is not None else None
    if primary is not None and radar is None:
      # Only the selected vehicle can bridge asynchronous model publication.
      # Use relative motion, not a timer holding the last printed distance.
      if live.model_ns < mono and self._paired and primary.track_id is not None:
        # Prefer actual camera intervals when the radar's model was received.
        lag_ns = capture_ns - prev.source_ns if prev is not None and prev.model_ns == live.model_ns else mono - live.model_ns
        lag = lag_ns / 1e9
        d = primary.d + lag * primary.v
        y = primary.y + lag * yaw * (primary.d + RADAR_TO_CAMERA_M)
        primary = replace(primary, d=d, y=y) if lag_ns <= MAX_LEAD_SKEW_NS and .5 <= d <= 150. and abs(y) <= 15. else None
      else:
        primary = None
    lead = middle = None
    if primary is not None:
      lead = primary.d, primary.y, primary.v
      try:
        middle = lead_middle(primary.d, primary.y, model.leadsV3)
      except (AttributeError, TypeError, IndexError, ValueError, OverflowError):
        pass
    stop = None
    if _fresh(sm, 'longitudinalPlan', now, .25):
      plan = sm['longitudinalPlan']
      if (getattr(plan, 'modelMonoTime', None) == mono and getattr(plan, 'trafficState', None) == 1
          and len(path[0]) > 31 and 0 < path[0][31] < 60):
        stop = float(path[0][31])
    data = ArInput(fid, capture, path, lanes, probs, rpy, height[0], speed, yaw, side, lead, middle, stop, motion, self._lead_epoch)
    if not motion or prev is None or not prev.data.yaw_known or capture - prev.data.t > MAX_DT_S:
      self._roads.reset()
    road = self._roads.update(data)
    if stop is None:
      road.stop_alpha = 0.0
    if primary is not None:
      road.lead_kph = primary.speed_kph
    if radar is not None:
      road.lead_cutin, road.traffic = _traffic(radar, model, _ego_speed(sm, now, radar), primary)
    sample = _Sample(capture_ns, local_capture, data, road, mono)
    self._history.append(sample)
    extra_fid = getattr(model, 'frameIdExtra', None)
    if wide_rpy is None or type(extra_fid) is not int or not 0 < extra_fid < 2**32:
      self._wide_history.clear()
    elif self._wide_history and extra_fid <= self._wide_history[-1].frame_id:
      self._wide_history.clear()
    else:
      self._wide_history.append(_WideSample(extra_fid, mono, wide_rpy, sample))
    self._last_model = mono
    return True

  def scene(self, capture, destination, now, *, wide=False):
    if capture is None:
      return None
    fid, source_ns, local_capture, width, height = capture
    if (type(fid) is not int or not 0 <= fid < 2**32 or type(source_ns) is not int or source_ns <= 0
        or not 0 <= now - local_capture <= MAX_PICTURE_AGE_S):
      return None
    wide_rpy = None
    if wide:
      wide_sample = self._match_wide(fid, source_ns, local_capture, now)
      if wide_sample is None:
        return None
      match, wide_rpy = wide_sample.main, wide_sample.rpy
    else:
      match = self._match(fid, source_ns, local_capture, now)
    if match is None:
      return None
    live = self._live if self._live is not None and now <= self._live.expires else None
    key = wide, fid, source_ns, width, height, tuple(destination), match.road, self._lead_epoch, live is not None
    if key != self._projected_key:
      view = View.for_frame(width, height, destination, match.road.rpy, wide=wide, wide_rpy=wide_rpy)
      if view is None:
        return None
      road = match.road
      if road.lead is not None and (live is None or match.data.lead_epoch != self._lead_epoch):
        road = _without_lead(road)
      if not wide and source_ns - match.source_ns > CAPTURE_TOLERANCE_NS:
        road = RoadFilter.project(match.data, road, source_ns / 1e9)
        # Reproject only the continuously selected lead. Side cars, stop
        # lines and cut-in classifications still require their exact frame.
        road.stop_alpha, road.lead_cutin, road.traffic = 0., False, ()
        if road.lead is not None and (live.target.track_id is None or not .5 <= road.lead[0] - RADAR_TO_CAMERA_M <= 150.):
          road = _without_lead(road)
      self._projected_key, self._projected = key, (road, view)
    return self._projected

  def _match_wide(self, fid, source_ns, local_capture, now):
    for sample in reversed(self._wide_history):
      if sample.frame_id == fid:
        delta = source_ns - sample.main.source_ns
        if (abs(delta) <= MAX_WIDE_EOF_DELTA_NS and source_ns <= sample.model_time_ns
            and abs((local_capture - sample.main.local_capture) - delta / 1e9) <= MAX_LOCAL_CLOCK_DISAGREEMENT_S
            and 0 <= now - sample.main.local_capture <= MAX_MODEL_AGE_S):
          return sample
        break
    return None

  def _match(self, fid, source_ns, local_capture, now):
    previous = None
    for sample in reversed(self._history):
      delta = source_ns - sample.source_ns
      clocks_match = abs((local_capture - sample.local_capture) - delta / 1e9) <= MAX_LOCAL_CLOCK_DISAGREEMENT_S
      fresh = 0 <= now - sample.local_capture <= MAX_MODEL_AGE_S
      if sample.data.frame_id == fid:
        return sample if abs(delta) <= CAPTURE_TOLERANCE_NS and clocks_match and fresh else None
      if (sample.data.frame_id + 1 == fid and PREVIOUS_FRAME_MIN_NS <= delta <= PREVIOUS_FRAME_MAX_NS
          and clocks_match and fresh and sample.data.yaw_known):
        previous = sample
    return previous
