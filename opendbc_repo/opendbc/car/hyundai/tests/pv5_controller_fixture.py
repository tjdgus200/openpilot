from types import SimpleNamespace as NS

import pytest

from opendbc.car import Bus, structs
from opendbc.car.hyundai import pv5_carcontroller as carcontroller, pv5_hyundaicanfd as hyundaicanfd
from opendbc.car.hyundai.values import CAR, HyundaiFlags


def setup_controller(monkeypatch, *, mode=None, angle=True, camera=True):
  settings = {"MaxAngleFrames": 89}
  if mode is not None:
    settings["SteerHandoverMode"] = mode  # leftover value on an upgraded device

  def get_int(key):
    assert key != "SteerHandoverMode", "retired setting must not be read"
    return settings.get(key, 0)

  params = NS(get=lambda key: None, get_int=get_int, get_bool=lambda key: False)
  monkeypatch.setattr(carcontroller, "Params", lambda: params)
  monkeypatch.setattr(hyundaicanfd, "Params", lambda: params)
  # Keep actual angle limiting, legacy authority and steering
  # CAN packing. Unrelated cluster/button paths are outside this fixture.
  monkeypatch.setattr(hyundaicanfd, "create_lfahda_cluster", lambda *a, **kw: [])
  monkeypatch.setattr(hyundaicanfd, "create_lfa_icon_non_camera_scc", lambda *a, **kw: [])
  monkeypatch.setattr(carcontroller.CarController, "create_button_messages", lambda *a, **kw: [])
  flags = HyundaiFlags.CANFD
  if angle:
    flags |= HyundaiFlags.ANGLE_CONTROL
  if camera:
    flags |= HyundaiFlags.CAMERA_SCC
  cp = structs.CarParams(carFingerprint=CAR.KIA_EV6, flags=int(flags), wheelbase=3.0, steerRatio=14.26)
  controller = carcontroller.CarController({Bus.pt: "hyundai_canfd_generated"}, cp)
  controller.lkas_max_torque = 25
  cs = NS(out=structs.CarState(canValid=True, steeringPressed=True, steeringTorque=300, vEgoRaw=15),
          modelV2=NS(frameId=1, position=NS(yStd=[0.1] * 33)), is_metric=True,
          adrv_0x161=None, mdps=None, steer_touch_2af=None, lfa_alt={}, lfa={})
  cc = structs.CarControl(enabled=True, latActive=True)
  cc.actuators.steeringAngleDeg = 0.5
  return controller, cs, cc, settings


def step(controller, cs, cc, *, fresh=True):
  if fresh:
    cs.modelV2.frameId = controller.frame // 5 + 1
  return controller.update(cc.as_reader(), cs, (controller.frame + 1) * 10_000_000)
