"""Guard the production camera frame path after retiring PV5 exposure presets."""
from pathlib import Path

CAPTURE_SOURCE = Path(__file__).resolve().parents[1] / "cameras/camera_qcom2.cc"


def test_all_streams_use_stock_exposure():
  source = CAPTURE_SOURCE.read_text(encoding="utf-8")
  delivery = source.split("void CameraState::sendState(", 1)[1].split("void camerad_thread(", 1)[0]
  stock = "calculate_exposure_value(&camera.buf, ae_xywh, 2, camera.cc.stream_type != VISION_STREAM_DRIVER ? 2 : 4)"

  assert delivery.startswith(") {")
  assert delivery.count("calculate_exposure_value(") == 1
  assert delivery.count("set_camera_exposure(") == 1
  assert "const float grey = " + stock + ";" in delivery
  assert "set_camera_exposure(grey);" in delivery
  # Publish captured-frame exposure metadata before updating AE for later frames.
  assert delivery.index("setMeasuredGreyFraction(measured_grey_fraction)") < delivery.index(stock)
  assert delivery.index("set_camera_exposure(grey);") < delivery.index("pm->send(")
  assert "Pv5Exposure" not in delivery
  assert "ModelFov" not in source
  assert "CameraDebugExpGain" in source and "CameraDebugExpTime" in source
