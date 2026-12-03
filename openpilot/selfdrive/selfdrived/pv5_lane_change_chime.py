import math

from openpilot.selfdrive.controls.lib.desire_lib.indicator_observer import path_direction
from openpilot.selfdrive.selfdrived.pv5_lane_change_alert import CHIME_WINDOW_NS


FRAME_GAP_NS = 150_000_000
PREDICTION_CONFIRM_NS = 200_000_000
REARM_NS = 500_000_000


def predicted_lane_change(model, car, curvature):
  # Self-directed model maneuvers can run without the DesireHelper lane-change state.
  if (car.leftBlinker or car.rightBlinker or car.steeringPressed or not math.isfinite(car.vEgo)
      or car.vEgo < 30 / 3.6 or model.meta.desire != 'none'):
    return 0
  probs = model.meta.desireState
  if len(probs) < 5 or not all(math.isfinite(p) and 0 <= p <= 1 for p in probs):
    return 0
  direction = 1 if probs[3] > probs[4] else 2
  candidate = direction + 2
  probability = probs[candidate]
  if probability < .5 or probability - max(p for i, p in enumerate(probs) if i != candidate) < .3:
    return 0
  if len(model.laneLineProbs) != 4 or len(model.laneLines) != 4:
    return 0
  outer = 0 if direction == 1 else 3
  if not all(.5 <= model.laneLineProbs[i] <= 1 and len(model.laneLines[i].y) > 8 for i in (1, 2, outer)):
    return 0
  for i in (0, 4, 8):
    left, right = model.laneLines[1].y[i], model.laneLines[2].y[i]
    adjacent = model.laneLines[outer].y[i]
    width = left - adjacent if direction == 1 else adjacent - right
    if not (2.5 <= right - left <= 4.8 and 2.5 <= width <= 4.8):
      return 0
  if not model.laneLines[1].y[0] < 0 < model.laneLines[2].y[0]:
    return 0
  return direction if path_direction(model, curvature) == direction else 0


def target_blocked(car, left):
  return (car.leftBlindspot or car.pv5OemBlindspotLeft) if left else (car.rightBlindspot or car.pv5OemBlindspotRight)


class LaneChangeChime:
  def __init__(self):
    self.last_stamp = 0
    self.candidate = 0
    self.candidate_since = 0
    self.candidate_frames = 0
    self.idle_since = 0
    self.in_attempt = False
    self.started = 0
    self.deferred_direction = None

  def update(self, now, car, model, control, *, stamp, valid, quiet, carried_pre_direction=None, active_alert=False):
    if not (valid and 0 < stamp <= now and now - stamp <= FRAME_GAP_NS and control.latActive
            and car.canValid and not car.canTimeout and car.gearShifter == 'drive'
            and not (car.leftBlinker and car.rightBlinker)):
      self.candidate = self.idle_since = self.started = 0
      return 0

    meta = model.meta
    phase = str(meta.laneChangeState)
    direction = str(meta.laneChangeDirection)
    committed = (phase == 'laneChangeStarting' and
                 (direction, str(meta.desire)) in (('left', 'laneChangeLeft'), ('right', 'laneChangeRight')))
    # AlertManager can retain a silent wait popup while the first Starting frame arrives.
    # Hold the original edge briefly and publish it only once the wait popup clears.
    defer = committed and direction == carried_pre_direction
    if (not (quiet or defer) or
        self.deferred_direction is not None and
        (not committed or direction != self.deferred_direction or target_blocked(car, direction == 'left'))):
      self.started = 0
    if not self.started:
      self.deferred_direction = None
    if stamp == self.last_stamp:
      return self.audible_start(now, quiet, active_alert)
    if stamp < self.last_stamp:
      self.candidate = self.idle_since = self.started = 0
      return 0
    if stamp - self.last_stamp > FRAME_GAP_NS:
      self.candidate = self.idle_since = self.started = 0
    self.last_stamp = stamp

    prediction = predicted_lane_change(model, car, control.actuators.curvature) if phase == 'off' else 0
    if prediction != self.candidate:
      self.candidate = prediction
      self.candidate_since = stamp
      self.candidate_frames = 0
    self.candidate_frames += bool(prediction)
    confirmed = prediction and self.candidate_frames >= 4 and stamp - self.candidate_since >= PREDICTION_CONFIRM_NS

    if committed or confirmed:
      if not self.in_attempt:
        left = (meta.laneChangeDirection == 'left') if committed else prediction == 1
        self.started = now if (quiet or defer) and not target_blocked(car, left) else 0
        self.deferred_direction = direction if self.started and defer else None
      self.in_attempt = True
    else:
      self.started = 0
    if prediction or phase in ('laneChangeStarting', 'laneChangeFinishing'):
      self.idle_since = 0
    else:
      self.idle_since = self.idle_since or stamp
      if stamp - self.idle_since >= REARM_NS:
        self.in_attempt = False

    return self.audible_start(now, quiet, active_alert)

  def audible_start(self, now, quiet, active_alert):
    audible = quiet and (self.deferred_direction is None or active_alert)
    return self.started if audible and 0 <= now - self.started <= CHIME_WINDOW_NS else 0
