import math

from openpilot.common.pv5_lane_mount import body_offset

from opendbc.car.hyundai.pv5_rear_gap import REAR_INPUT_MAX_AGE_NS


def pv5_oem_bsd_valid(car, now_ns):
  stamp = car.pv5OemBlindspotMonoTime
  return (car.canValid and not car.vehicleSensorsInvalid and car.pv5OemBlindspotValid
          and stamp > 0 and 0 <= now_ns - stamp <= REAR_INPUT_MAX_AGE_NS)


def pv5_lane_change_sensors_valid(sm, now_ns):
  car, radar = sm['carState'], sm['radarState']
  errors = radar.radarErrors
  stamp = radar.pv5FrontScanMonoTime
  return (sm.alive['radarState'] and sm.valid['radarState']
          and pv5_oem_bsd_valid(car, now_ns) and car.gearShifter == 'drive' and math.isfinite(car.vEgo)
          and not (errors.canError or errors.radarFault or errors.wrongConfig or errors.radarUnavailableTemporary)
          and stamp > 0 and 0 <= now_ns - stamp <= REAR_INPUT_MAX_AGE_NS)


def pv5_initial_boundary_distance(model, left):
  # Only the early manoeuvre can positively locate the original boundary.
  lines, probabilities = model.laneLines, model.laneLineProbs
  if (len(lines) < 3 or len(probabilities) < 3 or not len(lines[1].y) or not len(lines[2].y)
      or not all(0.7 <= p <= 1.0 for p in (probabilities[1], probabilities[2]))):
    return None
  offset = body_offset(model)
  left_y, right_y = lines[1].y[0] + offset, lines[2].y[0] + offset
  distance = -left_y if left else right_y
  return distance if left_y < 0 < right_y and 2.5 <= right_y - left_y <= 5.0 and distance > 1.25 else None


def pv5_right_front_clear(radar):
  # The primary lead omits objects within 5m. Include the full front list.
  for lead in (*radar.leadsRight, radar.leadRight):
    if not lead.status:
      continue
    distance = lead.dRel
    if not math.isfinite(distance):
      return False
    if distance < 0:
      continue
    relative_speed = lead.vRel
    if not math.isfinite(relative_speed) or distance < 5.0 or distance + 3.0 * relative_speed < 5.0:
      return False
  return True


def pv5_blinker_wait_reason(side, sensors_valid):
  if not sensors_valid:
    return 'laneSensorsUnavailable'
  if side.pv5_driver_bsd_hold > 0 or side.bsd_hold_counter > 0:
    return 'blindspot' if side.pv5_driver_bsd_detected_now else 'blindspotHold'
  if not (side.lane_available or side.edge_available):
    return 'adjacentLaneUnavailable'
  if side.pv5_driver_radar_hold > 0 or side.side_object_detected:
    return 'adjacentVehicle' if side.pv5_driver_radar_blocked_now or side.side_object_detected_now else 'adjacentVehicleHold'
  return ''


class Pv5CompletionCrossing:
  """Notification evidence only. Never feed these observations into the steering FSM."""

  def __init__(self):
    self.reset()

  def reset(self):
    self.initial = 0.
    self.near_count = 0
    self.nearest = math.inf
    self.last_near_ns = 0
    self.far_count = 0
    self.crossed = False
    self.settled = 0

  def update(self, model, left, now_ns):
    lines, probs = model.laneLines, model.laneLineProbs
    if (len(lines) < 3 or len(probs) < 3 or
        not all(len(lines[i].y) and math.isfinite(lines[i].y[0]) and 0 < probs[i] <= 1 for i in (1, 2))):
      self.reset()
      return False

    offset = body_offset(model)
    l_dist, r_dist = -(lines[1].y[0] + offset), lines[2].y[0] + offset
    target, opposite = (l_dist, r_dist) if left else (r_dist, l_dist)
    # During a real crossing both line scores can briefly collapse. Require the
    # boundary to approach on the requested side, then reappear on the other
    # side. A lone jump, a return to center or confidence recovery cannot qualify.
    plausible = 1.8 <= target + opposite <= 5.0 and min(target, opposite) >= -.2
    near = plausible and target < 1.0 and opposite > 1.5 and opposite - target > .8
    far = plausible and opposite < 1.0 and target > 1.5 and target - opposite > .8
    if self.crossed and near:
      self.reset()
    if plausible and not near and not self.near_count and not far:
      self.initial = max(self.initial, target)
    if near:
      if now_ns - self.last_near_ns > 150_000_000:
        self.near_count = 0
        self.nearest = math.inf
      self.near_count += 1
      self.nearest = min(self.nearest, target)
      self.last_near_ns = now_ns
      self.far_count = 0
    elif not self.crossed:
      # Bound the relabel window independently of the maneuver timeout.
      if now_ns - self.last_near_ns > 1_000_000_000:
        self.near_count = 0
        self.nearest = math.inf
      if far and self.near_count >= 3 and self.initial - self.nearest >= .35 and target - self.nearest > 1.5:
        self.far_count += 1
        self.crossed = self.far_count >= 3
      else:
        self.far_count = 0

    # Confirm a stable lane at the natural finish, never while straddling a line.
    settled = (self.crossed and plausible and min(target, opposite) >= .75 and
               min(probs[1], probs[2]) >= .7)
    self.settled = self.settled + 1 if settled else 0
    return self.settled >= 3
