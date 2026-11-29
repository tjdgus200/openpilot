import math

from opendbc.car.hyundai.rear_gap import REAR_INPUT_MAX_AGE_NS


def pv5_lane_change_sensors_valid(sm, now_ns):
  car, radar = sm['carState'], sm['radarState']
  errors = radar.radarErrors
  stamps = (car.pv5OemBlindspotMonoTime, radar.pv5FrontScanMonoTime)
  return (sm.alive['radarState'] and sm.valid['radarState']
          and car.canValid and not car.vehicleSensorsInvalid and car.gearShifter == 'drive'
          and math.isfinite(car.vEgo) and car.pv5OemBlindspotValid
          and not (errors.canError or errors.radarFault or errors.wrongConfig or errors.radarUnavailableTemporary)
          and all(stamp > 0 and 0 <= now_ns - stamp <= REAR_INPUT_MAX_AGE_NS for stamp in stamps))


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
