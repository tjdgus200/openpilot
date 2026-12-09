from openpilot.cereal import car


def pv5_uses_angle_pid(CP):
  return (not CP.notCar and CP.brand == 'hyundai' and CP.carFingerprint == 'KIA_PV5' and
          CP.steerControlType == car.CarParams.SteerControlType.angle and CP.lateralTuning.which() == 'pid')
