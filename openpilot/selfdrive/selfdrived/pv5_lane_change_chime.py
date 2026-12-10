import math

from openpilot.selfdrive.controls.lib.desire_lib.indicator_observer import interpolate, path_direction
from openpilot.selfdrive.navigation.source import vehicle_instruction_deadline
from openpilot.selfdrive.selfdrived.pv5_lane_change_alert import CHIME_DURATION_MS, CHIME_REST_MS, CHIME_WINDOW_NS


FRAME_GAP_NS = 150_000_000
PREDICTION_CONFIRM_NS = 200_000_000
REARM_NS = 500_000_000
REPEAT_NS = (CHIME_DURATION_MS + CHIME_REST_MS) * 1_000_000
INTERSECTION_MODIFIERS = {'left': 'left', 'sharp left': 'left', 'right': 'right', 'sharp right': 'right'}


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


def intersection_direction(sm, now, speed):
  stamp = sm.logMonoTime['navInstructionCarrot']
  if (not sm.valid['navInstructionCarrot'] or not 0 < stamp <= now or now - stamp >= 1_000_000_000
      or not math.isfinite(speed)):
    return None
  instruction = sm['navInstructionCarrot']
  if instruction.pv5VehicleRouteId and not vehicle_instruction_deadline(instruction, now / 1e9):
    return None
  distance = instruction.maneuverDistance - max(0., speed) * ((now - stamp) / 1e9)
  if instruction.maneuverType in ('turn', 'end of road') and 0 <= distance <= 35:
    return INTERSECTION_MODIFIERS.get(instruction.maneuverModifier)
  return None


def predicted_turn(model, car, side):
  if (side is None or car.steeringPressed or car.leftBlinker or car.rightBlinker
      or not math.isfinite(car.vEgo) or car.vEgo < 1 / 3.6):
    return False
  index = 1 if side == 'left' else 2
  probs = model.meta.desireState
  if len(probs) < 5 or not all(math.isfinite(p) and 0 <= p <= 1 for p in probs):
    return False
  if probs[index] < .5 or probs[index] - max(p for i, p in enumerate(probs) if i != index) < .3:
    return False
  sign = -1 if side == 'left' else 1
  try:
    position, orientation = model.position, model.orientation
    lateral = interpolate(3., position.t, position.y) - interpolate(.5, position.t, position.y)
    heading = interpolate(3., orientation.t, orientation.z) - interpolate(.5, orientation.t, orientation.z)
    # Both model axes are right-positive. A turn needs substantial heading
    # change and translation, not a steering command or probability alone.
    return sign * lateral >= 2.0 and sign * heading >= math.radians(25)
  except (AttributeError, TypeError, ValueError):
    return False


def clear_manual_wait(meta, car, direction):
  if meta.laneChangeWaitReason not in ('signalDelay', 'steeringTorqueRequired', 'checkingLaneChange'):
    return False
  if meta.autoTurnSignal != 'none' and meta.autoTurnSignalLaneChange:
    return False
  if direction == 'left':
    return car.leftBlinker and meta.laneChangeAvailableLeft
  if direction == 'right':
    return car.rightBlinker and meta.laneChangeAvailableRight
  return False


def observed_maneuver_continues(meta, car, prediction, turn_side, stamp):
  kind, side = prediction
  if (meta.observedIndicator != side or car.steeringPressed or not math.isfinite(car.vEgo) or car.vEgo < 1 / 3.6
      or (car.rightBlinker if side == 'left' else car.leftBlinker) or not 0 < meta.observedIndicatorMonoTime <= stamp):
    return False
  if kind == 'turn':
    return turn_side == side and meta.observedIndicatorSource == 'model_turn' and stamp - meta.observedIndicatorMonoTime < 30_000_000_000
  return meta.observedIndicatorSource in ('model_desire', 'model_path') and stamp - meta.observedIndicatorMonoTime < 12_000_000_000


class LaneChangeChime:
  def __init__(self):
    self.last_stamp = 0
    self.candidate = None
    self.candidate_since = 0
    self.candidate_frames = 0
    self.active_side = None
    self.explicit_lane_side = None
    self.suppressed_wait_side = None
    self.held_side = None
    self.idle_since = 0
    self.started = 0
    self.next_pulse = 0
    self.deferred_direction = None

  def cancel_audio(self):
    self.started = 0
    self.deferred_direction = None

  def update(self, now, car, model, control, *, stamp, valid, quiet, carried_pre_direction=None,
             active_alert=False, turn_side=None):
    if not (valid and 0 < stamp <= now and now - stamp <= FRAME_GAP_NS and stamp >= self.last_stamp
            and control.latActive and car.canValid and not car.canTimeout and car.gearShifter == 'drive'
            and not (car.leftBlinker and car.rightBlinker)):
      self.candidate = self.active_side = self.explicit_lane_side = None
      if self.held_side is not None and now >= self.next_pulse:
        self.next_pulse = now + REPEAT_NS
      self.cancel_audio()
      return 0

    meta = model.meta
    phase = str(meta.laneChangeState)
    direction = str(meta.laneChangeDirection)
    desire = str(meta.desire)
    lane_request = (direction, desire) in (('left', 'laneChangeLeft'), ('right', 'laneChangeRight'))
    committed = phase == 'laneChangeStarting' and lane_request
    explicit_turn = (phase == 'off' and (turn_side, desire) in (('left', 'turnLeft'), ('right', 'turnRight'))
                     and math.isfinite(car.vEgo) and car.vEgo >= 1 / 3.6)

    fresh_frame = stamp != self.last_stamp
    if fresh_frame and stamp - self.last_stamp > FRAME_GAP_NS:
      self.candidate = self.explicit_lane_side = None
      self.cancel_audio()

    finishing = phase == 'laneChangeFinishing' and (lane_request or
                                                   (desire == 'none' and self.explicit_lane_side == direction))
    if fresh_frame:
      signal_side = 'left' if car.leftBlinker else 'right' if car.rightBlinker else None
      if signal_side != self.suppressed_wait_side:
        self.suppressed_wait_side = None
      if committed or finishing:
        self.explicit_lane_side = direction
        if signal_side == direction:
          self.suppressed_wait_side = direction
      elif phase != 'preLaneChange' or self.explicit_lane_side != signal_side:
        self.explicit_lane_side = None

    # Keep a completed maneuver's held signal quiet through input faults.
    # Only fresh signal evidence can release the wait suppression.
    pre = (phase == 'preLaneChange' and direction != self.explicit_lane_side and direction != self.suppressed_wait_side
           and clear_manual_wait(meta, car, direction))
    if fresh_frame:
      self.last_stamp = stamp
      prediction = None
      if phase == 'off' and desire == 'none':
        # After independent confirmation, an observed maneuver can light its own
        # indicator. The observer clears the direction on completion or cancellation.
        if (self.candidate and self.active_side == self.candidate[1]
            and observed_maneuver_continues(meta, car, self.candidate, turn_side, stamp)):
          prediction = self.candidate
        elif predicted_turn(model, car, turn_side):
          prediction = ('turn', turn_side)
        elif lane_side := predicted_lane_change(model, car, control.actuators.curvature):
          prediction = ('lane', 'left' if lane_side == 1 else 'right')
      if prediction != self.candidate:
        self.candidate = prediction
        self.candidate_since, self.candidate_frames = stamp, 0
      self.candidate_frames += bool(prediction)
      confirmed = prediction and self.candidate_frames >= 4 and stamp - self.candidate_since >= PREDICTION_CONFIRM_NS
      if committed or finishing or pre:
        self.active_side = direction
      elif explicit_turn:
        self.active_side = turn_side
      else:
        self.active_side = prediction[1] if confirmed else None

    side = self.active_side
    if side is None:
      self.cancel_audio()
      if fresh_frame:
        self.idle_since = self.idle_since or stamp
        if stamp - self.idle_since >= REARM_NS:
          self.held_side = None
      return 0
    self.idle_since = 0
    if self.held_side != side:
      self.held_side = side
      self.next_pulse = now

    matching_wait = carried_pre_direction == side
    allowed = ((quiet or pre and matching_wait) and not target_blocked(car, side == 'left')
               and (phase != 'preLaneChange' or pre))
    can_defer = committed and matching_wait and not target_blocked(car, side == 'left')
    if self.deferred_direction is not None:
      if not (can_defer or allowed) or now - self.started > CHIME_WINDOW_NS:
        self.cancel_audio()
      elif allowed and active_alert:
        self.deferred_direction = None
        return self.started
      else:
        return 0

    if not allowed:
      self.cancel_audio()
      if fresh_frame and now >= self.next_pulse:
        self.next_pulse = now + REPEAT_NS
        if can_defer:
          self.started, self.deferred_direction = now, side
      return 0

    if fresh_frame and now >= self.next_pulse:
      self.started = now
      self.next_pulse = now + REPEAT_NS
    return self.started
