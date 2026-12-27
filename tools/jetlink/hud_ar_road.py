"""Pair PV5 road previews with live model geometry and one shared crop."""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass, replace
import math

import numpy as np

from hud_ar_filter import ArInput, ArRoad, KEPT, MAX_DT_S, RoadFilter, lead_middle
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
PREVIOUS_FRAME_MIN_NS = 25_000_000
PREVIOUS_FRAME_MAX_NS = 50_000_000
CAPTURE_TOLERANCE_NS = 1_000
# Modeld pairs the inputs by SOF but publishes only the main input's EOF.
# Bound observed EOF skew independently as a conservative display guard.
MAX_WIDE_EOF_DELTA_NS = 20_000_000
MAX_LOCAL_CLOCK_DISAGREEMENT_S = 0.15
HORIZON_FRACTION = 176 / 480


class View:
  """Project into the exact center crop used by the camera quad."""

  def __init__(self, focal, width, height, destination, rpy, wide_rpy=None):
    x, y, w, h = destination
    self.k = max(w / width, 2 * max(HORIZON_FRACTION, 1 - HORIZON_FRACTION) * h / height)
    self.focal = focal
    # Place the image's optical center at the upstream mode 4 horizon. Use
    # enough overscan to keep the source behind all edges of the destination.
    self.u0, self.v0 = x + w / 2, y + h * HORIZON_FRACTION
    width, height = self.k * width, self.k * height
    self._picture = self.u0 - width / 2, self.v0 - height / 2, width, height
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


@dataclass(frozen=True)
class _Sample:
  source_ns: int
  local_capture: float
  data: ArInput
  road: ArRoad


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


def _lead(sm, now, mono, model):
  if not _fresh(sm, 'radarState', now, .25):
    return None, None
  radar = sm['radarState']
  lead = getattr(radar, 'leadOne', None)
  if getattr(radar, 'mdMonoTime', None) != mono or not getattr(lead, 'status', False):
    return None, None
  d, y, v = (float(getattr(lead, name, math.nan)) for name in ('dRel', 'yRel', 'vRel'))
  if not (0.5 <= d <= 150 and abs(y) <= 15 and abs(v) <= 100):
    return None, None
  try:
    middle = lead_middle(d, y, model.leadsV3)
  except (AttributeError, TypeError, IndexError, ValueError):
    middle = None
  return (d, y, v), middle


class ArRoadSource:
  """Keep bounded history in the source clock and render only coherent pairs.

  Source capture tuples are (frame ID, source EOF ns, local EOF seconds,
  source width, source height) and must come from the JPEG being drawn.
  """

  def __init__(self):
    self._roads = RoadFilter()
    self._history = deque(maxlen=KEPT)
    self._wide_history = deque(maxlen=KEPT)
    self._last_model = 0
    self._projected_key = self._projected = None

  def reset(self):
    self._roads.reset()
    self._history.clear()
    self._wide_history.clear()
    self._last_model = 0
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
    if not mono or mono == self._last_model:
      return
    try:
      if not self._record(sm, now, mono, calibration, wide_rpy):
        self.reset()
    except (AttributeError, KeyError, TypeError, ValueError, IndexError, OverflowError):
      self.reset()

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
    lead, middle = _lead(sm, now, mono, model)
    stop = None
    if _fresh(sm, 'longitudinalPlan', now, .25):
      plan = sm['longitudinalPlan']
      if (getattr(plan, 'modelMonoTime', None) == mono and getattr(plan, 'trafficState', None) == 1
          and len(path[0]) > 31 and 0 < path[0][31] < 60):
        stop = float(path[0][31])
    data = ArInput(fid, capture, path, lanes, probs, rpy, height[0], speed, yaw, side, lead, middle, stop, motion)
    if not motion or prev is None or not prev.data.yaw_known or capture - prev.data.t > MAX_DT_S:
      self._roads.reset()
    road = self._roads.update(data)
    # A fading mark from a past lead/stop may otherwise appear on a new
    # picture without an observation associated with that picture.
    if lead is None or stop is None:
      road = replace(road, lead=None if lead is None else road.lead,
                     lead_alpha=0.0 if lead is None else road.lead_alpha,
                     close=road.close and lead is not None,
                     stop_alpha=0.0 if stop is None else road.stop_alpha)
    sample = _Sample(capture_ns, local_capture, data, road)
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
    key = wide, fid, source_ns, width, height, tuple(destination), match.source_ns
    if key != self._projected_key:
      view = View.for_frame(width, height, destination, match.road.rpy, wide=wide, wide_rpy=wide_rpy)
      if view is None:
        return None
      road = match.road
      if not wide and source_ns - match.source_ns > CAPTURE_TOLERANCE_NS:
        road = RoadFilter.project(match.data, road, source_ns / 1e9)
        # Only lanes/path are carried onto the following camera frame.
        road = replace(road, lead=None, lead_alpha=0.0, close=False, stop_alpha=0.0)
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
