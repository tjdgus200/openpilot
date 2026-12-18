"""Generate synthetic telemetry via the original cereal schema and HUD encoder."""
import ast
import base64
import json
import struct
import sys
from pathlib import Path

repo, output = map(Path, sys.argv[1:3])
sys.path.insert(0, str(repo))
from openpilot.cereal import log  # pylint: disable=wrong-import-position

protocol_source = (repo / "tools/jetlink/hud_protocol.py").read_text()
tree = ast.parse(protocol_source)
functions = {
  name: next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == name)
  for name in ("encode_snapshot", "age_warning_packet", "offroad_park_display")
}
ns = {
  "json": json,
  "HUD_SNAPSHOT_LIMIT": 96 * 1024,
  "EARLY_MAX_AGE_NS": 65_000_000,
  "LDW_MAX_AGE_NS": 300_000_000,
  "OEM_LDW_MAX_AGE_NS": 250_000_000,
  "SIDE_MAX_AGE_NS": 150_000_000,
}
exec(compile(ast.Module(body=list(functions.values()), type_ignores=[]), "<hud_protocol.py>", "exec"), ns)

output.mkdir(exist_ok=True)
rx, sent, stamp = 100.0, 20.0, 19_990_000_000
car = {
  "vEgo": 25.0,
  "vEgoCluster": 24.0,
  "vCruiseCluster": 28.0,
  "gearShifter": "drive",
  "leftBlinker": True,
  "leftBlindspot": True,
}
params = {"carFingerprint": "KIA_PV5", "brand": "hyundai", "notCar": False}
alert = {
  "enabled": True,
  "alertStatus": "critical",
  "alertSize": "full",
  "alertType": "pv5OemLaneDepartureBsd/permanent",
  "alertText1": "즉시 직접 운전하세요",
  "alertText2": "Lane departure and blind spot",
}
model = {"frameId": 1932, "position": {"x": [0., 10., 20.], "y": [0., 0.1, 0.2]}}

def encode(data):
  return base64.b64encode(data).decode("ascii")

def event(service, fields, valid=True, first_segment_words=None):
  args = {service: fields, "logMonoTime": stamp, "valid": valid}
  if first_segment_words is not None:
    args["num_first_segment_words"] = first_segment_words
  return encode(log.Event.new_message(**args).to_bytes())

def record(alert_data=alert, car_data=car, *, tiny=False):
  messages = {"carState": car_data, "carParams": params, "selfdriveState": alert_data, "modelV2": model}
  return {
    "version": 1,
    "sent": sent,
    "events": {name: event(name, fields, first_segment_words=1 if tiny else None) for name, fields in messages.items()},
    "params": {k: encode(v) for k, v in {
      "IsOnroad": b"1", "IsMetric": b"1", "ClusterHudScreenMode": b"8", "LanguageSetting": b"main_ko",
    }.items()},
    "alive": {name: True for name in messages},
    "valid": {name: True for name in messages},
    "mono": {name: stamp for name in messages},
    "received": {name: 19.99 for name in messages},
    "pv5_ldw_critical_ns": 230_000_000,
    "pv5_ldw": [2, 230_000_000],
    "pv5_early_bsd_ns": [0, 60_000_000],
    "battery_hud": {
      "version": 1, "sampled_at": 19.95,
      "can_estimates": {"can_soc_235_percent": {"value": 64.2, "age_s": 0.03}, "can_pack_power_kw": {"value": -11.25, "age_s": 0.02}},
      "fields": {"max_temp_c": {"value": 34.6, "age_s": 0.03}, "min_temp_c": {"value": 29.0, "age_s": 0.03}},
    },
  }

def write(name, data, queued=0.0):
  payload = ns["encode_snapshot"](data)
  payload = ns["age_warning_packet"](payload, sent + queued)
  (output / f"{name}.packet").write_bytes(struct.pack("<d", rx) + payload)

write("critical", record(), queued=0.02)
write("clear", record({"enabled": True}))
write("far", record(tiny=True))
write("reverse", record({"enabled": False}, {"gearShifter": "reverse"}))
write("blank-red", record({"alertStatus": "critical", "alertSize": "full"}))
wrong = record()
wrong["events"]["carState"] = wrong["events"]["selfdriveState"]
write("wrong-event", wrong)
invalid = record()
invalid["events"]["carState"] = event("carState", car, False)
write("invalid", invalid)
old = record()
old["received"]["carState"] = sent - 0.2
write("old-motion", old)
wrong_stamp = record()
wrong_stamp["mono"]["carState"] = stamp - 1
write("wrong-stamp", wrong_stamp)
no_pv5 = record({"enabled": False})
no_pv5["events"]["carParams"] = event("carParams", {**params, "notCar": True})
write("notcar", no_pv5)
print(f"Fixtures generated from {log.__file__}")

# Compare the wire envelope against the original vendor entry points.
from Crypto.Cipher import DES
from types import SimpleNamespace
vendor = repo / "openpilot/selfdrive/carrot/cluster/.vendor/turing-smart-screen-python-main/library/lcd/lcd_comm_turing_usb.py"
base = ast.parse(vendor.read_text())
vendor_names = {"build_command_packet_header", "encrypt_with_des", "encrypt_command_packet"}
vendor_nodes = [node for node in base.body if isinstance(node, ast.FunctionDef) and node.name in vendor_names]
const_clock = SimpleNamespace(time=lambda: 1.25, mktime=lambda _: 0, localtime=lambda: (1970, 1, 1))
vendor_globals = {"time": const_clock, "struct": struct, "DES": DES}
exec(compile(ast.Module(body=vendor_nodes, type_ignores=[]), "<lcd_comm_turing_usb.py>", "exec"), vendor_globals)
for cmd, fields in ((10, b""), (13, b"\x02"), (14, b"\x51"), (15, b"\x0a"), (101, b"\x00\x00\x00\x04")):
  header = vendor_globals["build_command_packet_header"](cmd)
  header[8:8+len(fields)] = fields
  (output / f"turing-{cmd}.bin").write_bytes(vendor_globals["encrypt_command_packet"](header))

# Camera JPEGs exercise the actual small preview encoder and relay field names.
from io import BytesIO
import numpy as np
source = ast.parse((repo / "tools/jetlink/hud_camera.py").read_text())
jpeg_node = next(node for node in source.body if isinstance(node, ast.FunctionDef) and node.name == "jpeg_preview")
camera_globals = {"np": np, "BytesIO": BytesIO, "WIDTH": 384, "HEIGHT": 240}
exec(compile(ast.Module(body=[jpeg_node], type_ignores=[]), "<hud_camera.py>", "exec"), camera_globals)

def camera_jpeg(y, u, v):
  nv12 = bytes([y]) * (384 * 240) + bytes([u, v]) * (384 * 120 // 2)
  return encode(camera_globals["jpeg_preview"](nv12))

def camera_record(mode, *, selfdrive=None, camera_time=19.95, speed=25., gear="drive", jpeg=None):
  data = record(selfdrive or {"enabled": True}, {**car, "vEgo": speed, "gearShifter": gear})
  data["params"]["ClusterHudCameraViewMode"] = encode(str(mode).encode())
  data["cameras"] = {
    name: {
      "width": 384, "height": 240, "source_width": 1928, "source_height": 1208,
      "frame": frame, "time": camera_time, "capture_time": camera_time - 0.02,
      "jpeg": jpeg or camera_jpeg(*color),
    }
    for name, frame, color in (("road", 775, (164, 50, 60)), ("wide", 272, (150, 190, 56)))
  }
  return data

write("camera-road", camera_record(2))
write("camera-wide", camera_record(3))
write("camera-auto-low", camera_record(4, speed=8.))
write("camera-auto-middle", camera_record(4, speed=12.))
write("camera-auto-high", camera_record(4, speed=20.))
write("camera-critical", camera_record(2, selfdrive=alert))
write("camera-reverse", camera_record(2, gear="reverse"))
write("camera-stale", camera_record(2, camera_time=19.69))
write("camera-invalid", camera_record(2, jpeg=encode(b"not jpeg")))
repeat_path = output / "camera-repeat.packet"
repeat = camera_record(2)
repeat["sent"] = 20.05
# A duplicate image on the updated source packet should retain its original
# freshness horizon, even with exaggerated local delivery delay.
repeat["received"]["carState"] = 20.05
repeat_path.write_bytes(struct.pack("<d", 100.28) + ns["encode_snapshot"](repeat))
