"""Actual wide-input geometry and live modeld statements; no vehicle/GPU safety claim."""
import ast
from pathlib import Path
from types import SimpleNamespace as NS

import numpy as np
import pytest

from openpilot.common.transformations.camera import DEVICE_CAMERAS
from openpilot.common.transformations.model import WIDE_MODEL_FOV_CHOICES, get_warp_matrix, wide_model_pitch, wider_model_warp

ROOT = Path(__file__).resolve().parents[2]
CORNERS = np.array([[0, 511, 511, 0], [0, 0, 255, 255], [1, 1, 1, 1]])


def polygon(warp):
  rays = warp @ CORNERS
  assert np.isfinite(rays).all() and (rays[2] > 0).all()
  return (rays[:2] / rays[2]).T


@pytest.mark.parametrize('selection', range(5))
@pytest.mark.parametrize('rpy', [(0., 0., 0.), (.04, -.08, .03), (-.04, .08, -.03)])
def test_all_steps_move_every_corner_down_and_preserve_calibration(selection, rpy):
  rpy = np.array(rpy, np.float32)
  original = rpy.copy()
  lens = DEVICE_CAMERAS['tizi', 'ox03c10'].ecam
  previous = None
  for down in range(101):
    adjusted = wide_model_pitch(rpy, down)
    warp = get_warp_matrix(adjusted, lens.intrinsics, True)
    if selection:
      warp = wider_model_warp(warp, WIDE_MODEL_FOV_CHOICES[selection - 1])
    points = polygon(warp)
    if previous is not None:
      assert (points[:, 1] > previous[:, 1]).all()
    # Current C3X camera envelope, with these explicitly assumed calibrations.
    assert (points[:, 0] >= 0).all() and (points[:, 0] < lens.width).all()
    assert (points[:, 1] >= 0).all() and (points[:, 1] < lens.height).all()
    np.testing.assert_array_equal(rpy, original)
    np.testing.assert_array_equal(adjusted[[0, 2]], original[[0, 2]])
    previous = points


@pytest.mark.parametrize('bad', [-1, 101, 1000, 1.5, np.nan, True, None])
def test_geometry_rejects_invalid_offset(bad):
  with pytest.raises(ValueError):
    wide_model_pitch(np.zeros(3), bad)


@pytest.mark.parametrize('main_wide, dual', [(False, True), (False, False), (True, False)])
@pytest.mark.parametrize('down', [0, 1, 50, 100, b'10', '100', None, -1, 999])
def test_pv5_stock_camera_matrices_ignore_retired_settings(main_wide, dual, down):
  # Run the actual settings poll and calibration update, including the next
  # calibration after a stale setting change, with camera IPC replaced.
  source = ROOT / 'selfdrive/modeld/modeld.py'
  main = next(n for n in ast.parse(source.read_text()).body if isinstance(n, ast.FunctionDef) and n.name == 'main')
  loop = next(n for n in main.body if isinstance(n, ast.While) and
              any(isinstance(c, ast.Assign) and ast.unparse(c.targets[0]) == 'calibration_updated' for c in n.body))
  start = next(i for i, n in enumerate(loop.body) if isinstance(n, ast.If) and ast.unparse(n.test).startswith('loop_start >= '))
  stop = next(i for i, n in enumerate(loop.body) if isinstance(n, ast.If) and ast.unparse(n.test) == 'parked_pm is not None')
  code = compile(ast.Module(body=loop.body[start:stop], type_ignores=[]), str(source), 'exec')
  settings = {'Pv5WideModelFov': 4, 'Pv5WideModelDown': down}
  sm = type('Messages', (dict,), {})(liveCalibration=NS(rpyCalib=[.01, -.02, .005], calStatus=1),
                                    deviceState=NS(deviceType='tizi'), roadCameraState=NS(sensor='ox03c10'))
  sm.updated = {'liveCalibration': True}
  sm.seen = {'roadCameraState': True, 'deviceState': True}
  state = dict(np=np, log=NS(LiveCalibrationData=NS(Status=NS(calibrated=1))),
               DEVICE_CAMERAS=DEVICE_CAMERAS, get_warp_matrix=get_warp_matrix,
               sm=sm, params=NS(get_int=settings.__getitem__, get=settings.__getitem__),
               loop_start=10., next_camera_settings_poll=0., lane_observer=None, wide_yolo_supported=False,
               radar_label_marker=None, camera_yaw_trim_deg=0., main_wide_camera=main_wide, use_extra_client=dual)
  dc = DEVICE_CAMERAS['tizi', 'ox03c10']
  for updated, selection in [(True, 4), (False, 1), (True, 2)]:
    sm.updated['liveCalibration'] = updated
    if updated:
      sm['liveCalibration'].rpyCalib[1] += .01
    settings['Pv5WideModelFov'] = selection
    state['loop_start'] += .3
    exec(code, state)
    rpy = np.array(sm['liveCalibration'].rpyCalib, np.float32)
    for name, lens, large in [('main', dc.ecam if main_wide else dc.fcam, False),
                              ('extra', dc.ecam if main_wide or dual else dc.fcam, True)]:
      expected = get_warp_matrix(rpy, lens.intrinsics, large).astype(np.float32)
      np.testing.assert_array_equal(state['model_transform_' + name], expected)


@pytest.mark.parametrize('car, not_car, expected', [('KIA_PV5', False, 0.), ('OTHER', False, 1.), ('KIA_PV5', True, 1.)])
def test_stored_manual_yaw_cannot_shift_pv5_or_freeze_automatic_calibration(car, not_car, expected):
  cp = NS(carFingerprint=car, notCar=not_car)
  reads = []
  params = NS(get_float=lambda key: reads.append(key) or 100.)
  for file, name in [('modeld/modeld.py', 'camera_yaw_trim_deg'), ('locationd/calibrationd.py', 'yaw_trim_deg')]:
    path = ROOT / 'selfdrive' / file
    main = next(n for n in ast.parse(path.read_text()).body if isinstance(n, ast.FunctionDef) and n.name == 'main')
    assignments = [n for n in ast.walk(main) if isinstance(n, ast.Assign)]
    def get(key):
      return [n for n in assignments if ast.unparse(n.targets[0]) == key]
    env = dict(CP=cp, params=params, params_reader=params, calibrator=NS(cal_status=1),
               log=NS(LiveCalibrationData=NS(Status=NS(calibrated=1))))
    for node in get('pv5_lane_source') + get('pv5') + get(name):
      exec(compile(ast.Module([node], type_ignores=[]), str(path), 'exec'), env)
      if ast.unparse(node.targets[0]) == name:
        assert env[name] == expected
    assert len(get(name)) == (2 if file.startswith('modeld') else 1)
    if file.startswith('locationd'):
      for key in ('trim_active', 'calib_done', 'freeze_calibration'):
        [node] = get(key)
        exec(compile(ast.Module([node], type_ignores=[]), str(path), 'exec'), env)
      assert env['freeze_calibration'] is bool(expected)
  assert reads == (['CameraYawTrimDeg'] * 3 if expected else [])
