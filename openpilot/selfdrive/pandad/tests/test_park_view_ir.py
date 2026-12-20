"""Compile the real pandad peripheral handler against deterministic PC stubs.

This deliberately extracts process_peripheral_state from the assembled
production source. The test harness supplies only the messages, clocks and
actuator sinks; IR decisions remain the production function's decisions.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest


def _function(source: str, name: str) -> str:
  match = re.search(rf"\bvoid\s+{re.escape(name)}\s*\([^)]*\)\s*\{{", source)
  assert match, f"{name} not found in assembled pandad.cc"
  start = match.start()
  brace = source.index("{", match.start())
  depth, quote, escaped, line_comment, block_comment = 0, None, False, False, False
  i = brace
  while i < len(source):
    ch = source[i]
    nxt = source[i + 1] if i + 1 < len(source) else ""
    if line_comment:
      if ch == "\n":
        line_comment = False
    elif block_comment:
      if ch == "*" and nxt == "/":
        block_comment = False
        i += 1
    elif quote:
      if escaped:
        escaped = False
      elif ch == "\\":
        escaped = True
      elif ch == quote:
        quote = None
    elif ch == "/" and nxt == "/":
      line_comment = True
      i += 1
    elif ch == "/" and nxt == "*":
      block_comment = True
      i += 1
    elif ch in ('"', "'"):
      quote = ch
    elif ch == "{":
      depth += 1
    elif ch == "}":
      depth -= 1
      if depth == 0:
        return source[start:i + 1]
    i += 1
  raise AssertionError(f"unterminated {name} body")


def _class(source: str, name: str) -> str:
  match = re.search(rf"\bclass\s+{re.escape(name)}\s*\{{", source)
  assert match, f"{name} not found in common/util.h"
  brace = source.index("{", match.start())
  depth = 0
  for i in range(brace, len(source)):
    if source[i] == "{":
      depth += 1
    elif source[i] == "}":
      depth -= 1
      if depth == 0:
        end = i + 1
        if end < len(source) and source[end] == ";":
          end += 1
        return source[match.start():end]
  raise AssertionError(f"unterminated class {name}")


HARNESS = r'''#include <algorithm>
#include <cstdint>
#include <cstdlib>
#include <initializer_list>
#include <iostream>
#include <map>
#include <string>
#include <vector>

static uint64_t boot_now = 20'000'000'000ULL;
static uint64_t mono_now = 20'000'000'000ULL;
static int panda_out = -1, hardware_out = -1;
static int fan_out = -1;

struct Params { bool getBool(const char *) const { return false; } };
namespace cereal { struct InitData { enum class DeviceType { UNKNOWN, TICI, TIZI }; }; }
struct DeviceState {
  bool park_driver = false, started = false, offroad = false, wake = false;
  int thermal_status = 0;
  int device_type = 1; // adapter: 1=TICI, 2=TIZI, 0=unsupported
  int fan = 0;
  bool getPv5ParkDriverView() const { return park_driver; }
  bool getStarted() const { return started; }
  bool getPv5ParkOffroad() const { return offroad; }
  bool getPv5ParkWakePending() const { return wake; }
  int getThermalStatus() const { return thermal_status; }
  cereal::InitData::DeviceType getDeviceType() const {
    return device_type == 1 ? cereal::InitData::DeviceType::TICI :
           device_type == 2 ? cereal::InitData::DeviceType::TIZI : cereal::InitData::DeviceType::UNKNOWN;
  }
  uint16_t getFanSpeedPercentDesired() const { return fan; }
};
struct DriverCameraState {
  int integ_lines = 0;
  uint32_t frame_id = 1;
  int getIntegLines() const { return integ_lines; }
  uint32_t getFrameId() const { return frame_id; }
};
struct Event {
  DeviceState device;
  DriverCameraState driver;
  uint64_t stamp = 0;
  bool valid = true;
  DeviceState getDeviceState() const { return device; }
  DriverCameraState getDriverCameraState() const { return driver; }
  uint64_t getLogMonoTime() const { return stamp; }
  bool getValid() const { return valid; }
};
static Event device_event, driver_event;
static bool device_valid = true, device_alive = true, device_updated = true;
static bool camera_valid = true, camera_alive = true, camera_updated = true;
struct BoolMap {
  bool operator[](const std::string &key) const {
    return key == "deviceState" ? device_valid : camera_valid;
  }
  bool operator()(const std::string &key) const { return (*this)[key]; }
};
struct AliveMap {
  bool operator[](const std::string &key) const {
    return key == "deviceState" ? device_alive : camera_alive;
  }
  bool operator()(const std::string &key) const { return (*this)[key]; }
};
struct SubMaster {
  int frame = 1;
  BoolMap valid;
  AliveMap alive;
  SubMaster(std::initializer_list<const char *>) {}
  void update(int) {}
  bool updated(const char *key) const {
    return std::string(key) == "deviceState" ? device_updated : camera_updated;
  }
  Event operator[](const char *key) const {
    return std::string(key) == "deviceState" ? device_event : driver_event;
  }
};
struct PubMaster {};
struct Panda {
  void set_fan_speed(uint16_t p) { fan_out = p; }
  void set_ir_pwr(int16_t p) { panda_out = p; }
};
struct Hardware { static void set_ir_power(int p) { hardware_out = p; } };
static uint64_t nanos_since_boot() { return boot_now; }
static uint64_t nanos_monotonic() { return mono_now; }
namespace util {
template <typename A, typename B, typename C, typename D, typename E>
int map_val(A value, B in_min, C in_max, D out_min, E out_max) {
  return (int)((value - in_min) * (out_max - out_min) / (in_max - in_min) + out_min);
}
}

__IR_CONSTANTS__
int park_view_ir_stock_percent = 0;
bool park_view_ir_override_active = false;
__REAL_FUNCTION__

static void setup(bool park, int integ, bool dvalid, bool dalive, bool cvalid,
                  bool calive, uint64_t dstamp, uint64_t cstamp, bool wake,
                  bool thermal, bool started, bool offroad, int camera_type,
                  bool dupdate=true, bool cupdate=true) {
  (void)thermal; // hardwared folds thermal admission into the permission bit.
  device_event.device.park_driver = park;
  device_event.device.started = started;
  device_event.device.offroad = offroad;
  device_event.device.wake = wake;
  device_event.device.thermal_status = thermal ? 1 : 2; // 0/1 are below red; 2 is red.
  device_event.device.device_type = camera_type;
  device_event.stamp = dstamp;
  device_event.valid = dvalid;
  driver_event.driver.integ_lines = integ;
  driver_event.stamp = cstamp;
  driver_event.valid = cvalid;
  device_valid=dvalid; device_alive=dalive; camera_valid=cvalid; camera_alive=calive;
  device_updated=dupdate; camera_updated=cupdate;
  ++device_event.device.fan;
}

static bool both(int expected) { return panda_out == expected && hardware_out == expected; }
int main(int argc, char **argv) {
  if (argc != 2) return 90;
  Panda panda; PubMaster pm;
  const std::string c = argv[1];
  const uint64_t fresh_dev = mono_now;
  const uint64_t fresh_cam = boot_now;
  if (c == "normal_dark") {
    setup(false, 0, true, true, true, true, fresh_dev, fresh_cam, false, true, false, false, 1);
    process_peripheral_state(&panda, &pm, false); return both(0) ? 0 : 1;
  }
  if (c == "normal_bright") {
    setup(false, 2000, true, true, true, true, fresh_dev, fresh_cam, false, true, false, false, 1);
    for (int i = 0; i < 200; ++i) {
      driver_event.driver.frame_id++;
      process_peripheral_state(&panda, &pm, false);
    }
    return hardware_out > 0 && hardware_out == park_view_ir_stock_percent && !park_view_ir_override_active ? 0 : 2;
  }
  if (c == "park_floor") {
    setup(true, 0, true, true, true, true, fresh_dev, fresh_cam, false, true, false, true, 1);
    process_peripheral_state(&panda, &pm, false);
    if (!both(0)) return 3; // pre-lease camera frame cannot light the IR.
    boot_now += 10'000'000ULL; mono_now += 10'000'000ULL;
    setup(true, 0, true, true, true, true, mono_now, boot_now, false, true, false, true, 1);
    process_peripheral_state(&panda, &pm, false);
    return hardware_out == 2 && panda_out == 1 ? 0 : 4;
  }
  if (c == "no_lease_dark") {
    setup(false, 0, true, true, true, true, fresh_dev, fresh_cam, false, true, false, true, 1);
    process_peripheral_state(&panda, &pm, false); return both(0) ? 0 : 4;
  }
  if (c == "invalid_device") {
    setup(true, 0, false, true, true, true, fresh_dev, fresh_cam, false, true, false, true, 1);
    process_peripheral_state(&panda, &pm, false); return both(0) ? 0 : 5;
  }
  if (c == "stale_device") {
    setup(true, 0, true, true, true, true, fresh_dev - 2'000'000'000ULL, fresh_cam, false, true, false, true, 1);
    process_peripheral_state(&panda, &pm, false); return both(0) ? 0 : 6;
  }
  if (c == "future_device") {
    setup(true, 0, true, true, true, true, fresh_dev + 1, fresh_cam, false, true, false, true, 1);
    process_peripheral_state(&panda, &pm, false); return both(0) ? 0 : 7;
  }
  if (c == "invalid_camera") {
    setup(true, 0, true, true, false, true, fresh_dev, fresh_cam, false, true, false, true, 1);
    process_peripheral_state(&panda, &pm, false); return both(0) ? 0 : 8;
  }
  if (c == "invalid_camera_envelope") {
    setup(true, 0, true, true, true, true, fresh_dev, fresh_cam, false, true, false, true, 1);
    driver_event.valid = false;
    process_peripheral_state(&panda, &pm, false); return both(0) ? 0 : 31;
  }
  if (c == "missing_camera") {
    setup(true, 0, true, true, true, true, fresh_dev, fresh_cam, false, true, false, true, 1, true, false);
    process_peripheral_state(&panda, &pm, false); return both(0) ? 0 : 32;
  }
  if (c == "stale_camera") {
    setup(true, 0, true, true, true, true, fresh_dev, fresh_cam - 2'000'000'000ULL, false, true, false, true, 1);
    process_peripheral_state(&panda, &pm, false); return both(0) ? 0 : 9;
  }
  if (c == "future_camera") {
    setup(true, 0, true, true, true, true, fresh_dev, fresh_cam + 1, false, true, false, true, 1);
    process_peripheral_state(&panda, &pm, false); return both(0) ? 0 : 10;
  }
  if (c == "wake_pending") {
    setup(true, 0, true, true, true, true, fresh_dev, fresh_cam, true, true, false, true, 1);
    process_peripheral_state(&panda, &pm, false); return both(0) ? 0 : 11;
  }
  if (c == "thermal_denied") {
    setup(true, 0, true, true, true, true, fresh_dev, fresh_cam, false, false, false, true, 1);
    process_peripheral_state(&panda, &pm, false); return both(0) ? 0 : 12;
  }
  if (c == "normal_park") {
    setup(true, 0, true, true, true, true, fresh_dev, fresh_cam, false, true, true, false, 1);
    process_peripheral_state(&panda, &pm, false);
    boot_now += 10'000'000ULL; mono_now += 10'000'000ULL;
    setup(true, 0, true, true, true, true, mono_now, boot_now, false, true, true, false, 1);
    process_peripheral_state(&panda, &pm, false);
    return hardware_out == 2 && panda_out == 1 ? 0 : 13;
  }
  if (c == "offroad_false") {
    setup(true, 0, true, true, true, true, fresh_dev, fresh_cam, false, true, false, false, 1);
    process_peripheral_state(&panda, &pm, false); return both(0) ? 0 : 14;
  }
  if (c == "unsupported_type") {
    setup(true, 0, true, true, true, true, fresh_dev, fresh_cam, false, true, false, true, 0);
    process_peripheral_state(&panda, &pm, false); return both(0) ? 0 : 15;
  }
  if (c == "camera_timeout") {
    setup(true, 0, true, true, true, true, fresh_dev, fresh_cam - 1'100'000'000ULL, false, true, false, true, 1);
    process_peripheral_state(&panda, &pm, false); return both(0) ? 0 : 16;
  }
  if (c == "dead_device") {
    setup(true, 0, true, false, true, true, fresh_dev, fresh_cam, false, true, false, true, 1);
    process_peripheral_state(&panda, &pm, false); return both(0) ? 0 : 27;
  }
  if (c == "dead_camera") {
    setup(true, 0, true, true, true, false, fresh_dev, fresh_cam, false, true, false, true, 1);
    process_peripheral_state(&panda, &pm, false); return both(0) ? 0 : 28;
  }
  if (c == "bright_saturated") {
    setup(true, 100, true, true, true, true, fresh_dev, fresh_cam, false, true, false, true, 1);
    process_peripheral_state(&panda, &pm, false); return both(100) ? 0 : 17;
  }
  if (c == "fast_preview_adapts") {
    setup(true, 0, true, true, true, true, fresh_dev, fresh_cam, false, true, false, true, 1);
    process_peripheral_state(&panda, &pm, false); // permission edge
    boot_now += 10'000'000ULL; mono_now += 10'000'000ULL;
    setup(true, 0, true, true, true, true, mono_now, boot_now, false, true, false, true, 1);
    process_peripheral_state(&panda, &pm, false);
    if (hardware_out != 2 || panda_out != 1) return 25;
    for (int i = 0; i < 40; ++i) {
      boot_now += 50'000'000ULL; mono_now += 50'000'000ULL;
      driver_event.driver.frame_id++;
      setup(true, 2000, true, true, true, true, mono_now, boot_now, false, true, false, true, 1);
      process_peripheral_state(&panda, &pm, false);
    }
    // Faster preview filter adapts while stock DM filter remains at its original output.
    return hardware_out > 2 && hardware_out < 100 && park_view_ir_stock_percent == 0 &&
           park_view_ir_override_active && panda_out == hardware_out / 2 ? 0 : 26;
  }
  if (c == "bright_without_permission") {
    setup(false, 2000, true, true, true, true, fresh_dev, fresh_cam, false, true, false, true, 1);
    for (int i = 0; i < 200; ++i) {
      driver_event.driver.frame_id++;
      process_peripheral_state(&panda, &pm, false);
    }
    return hardware_out > 0 && hardware_out == park_view_ir_stock_percent && !park_view_ir_override_active ? 0 : 20;
  }
  if (c == "expired_permission") {
    // A revoked/expired permission is represented by the manager publishing false.
    setup(false, 0, true, true, true, true, fresh_dev, fresh_cam, false, true, false, true, 1);
    process_peripheral_state(&panda, &pm, false); return both(0) ? 0 : 18;
  }
  if (c == "legacy_false") {
    setup(false, 0, true, true, true, true, fresh_dev, fresh_cam, false, true, false, true, 1);
    process_peripheral_state(&panda, &pm, false); return both(0) ? 0 : 19;
  }
  if (c == "revoke_reenter") {
    setup(true, 0, true, true, true, true, fresh_dev, fresh_cam, false, true, false, true, 1);
    process_peripheral_state(&panda, &pm, false); // lease edge; old frame is not sufficient
    boot_now += 10'000'000ULL; mono_now += 10'000'000ULL;
    setup(true, 0, true, true, true, true, mono_now, boot_now, false, true, false, true, 1);
    process_peripheral_state(&panda, &pm, false);
    if (hardware_out != 2 || panda_out != 1) return 21;
    boot_now += 10'000'000ULL; mono_now += 10'000'000ULL;
    setup(false, 0, true, true, true, true, mono_now, boot_now, false, true, false, true, 1);
    process_peripheral_state(&panda, &pm, false);
    if (!both(0)) return 22;
    boot_now += 10'000'000ULL; mono_now += 10'000'000ULL;
    setup(true, 0, true, true, true, true, mono_now, boot_now, false, true, false, true, 1);
    process_peripheral_state(&panda, &pm, false);
    if (!both(0)) return 23; // old session frame cannot authorize re-entry
    boot_now += 10'000'000ULL; mono_now += 10'000'000ULL;
    setup(true, 0, true, true, true, true, mono_now, boot_now, false, true, false, true, 1);
    process_peripheral_state(&panda, &pm, false);
    return hardware_out == 2 && panda_out == 1 ? 0 : 24;
  }
  if (c == "clock_reversal") {
    setup(true, 0, true, true, true, true, fresh_dev, fresh_cam, false, true, false, true, 1);
    process_peripheral_state(&panda, &pm, false);
    boot_now += 10'000'000ULL; mono_now += 10'000'000ULL;
    setup(true, 0, true, true, true, true, mono_now, boot_now, false, true, false, true, 1);
    process_peripheral_state(&panda, &pm, false);
    if (hardware_out != 2 || panda_out != 1) return 29;
    boot_now -= 20'000'000ULL; mono_now += 10'000'000ULL;
    setup(true, 0, true, true, true, true, mono_now, boot_now, false, true, false, true, 1);
    process_peripheral_state(&panda, &pm, false);
    return both(0) ? 0 : 30;
  }
  return 91;
}
'''


@pytest.fixture(scope="module")
def harness(tmp_path_factory):
  compiler = shutil.which("g++") or shutil.which("c++")
  if not compiler:
    pytest.skip("a native C++ compiler is required for the production-path harness")
  source_path = Path(__file__).resolve().parents[1] / "pandad.cc"
  source = source_path.read_text(encoding="utf-8")
  # Fail if accidentally run against the pre-feature baseline or a disconnected stub.
  assert "getPv5ParkDriverView" in source, f"feature source missing: {source_path}"
  constants = "\n".join(re.findall(r"^#define\s+(?:MAX_IR_PANDA_VAL|CUTOFF_IL|SATURATE_IL)\s+.*$", source, re.M))
  repo_root = Path(__file__).resolve().parents[3]
  util_header = Path(os.environ.get("PV5_PARK_IR_UTIL_HEADER", repo_root / "common" / "util.h"))
  util_source = util_header.read_text(encoding="utf-8")
  real_filter = _class(util_source, "FirstOrderFilter")
  generated = HARNESS.replace("__IR_CONSTANTS__", constants + "\n" + real_filter).replace(
    "__REAL_FUNCTION__", _function(source, "process_peripheral_state"))
  build = tmp_path_factory.mktemp("park_ir_native")
  cpp, binary = build / "harness.cc", build / "harness"
  cpp.write_text(generated, encoding="utf-8")
  compiled = subprocess.run([compiler, "-std=c++17", "-O0", "-Wall", "-Werror", str(cpp), "-o", str(binary)],
                            capture_output=True, text=True)
  assert compiled.returncode == 0, f"native harness compilation failed:\n{compiled.stderr}"
  return binary


@pytest.mark.parametrize("case", [
  "normal_dark", "normal_bright", "park_floor", "no_lease_dark",
  "invalid_device", "stale_device", "future_device", "invalid_camera",
  "invalid_camera_envelope", "missing_camera", "stale_camera", "future_camera", "wake_pending", "thermal_denied",
  "normal_park", "offroad_false", "unsupported_type", "camera_timeout",
  "dead_device", "dead_camera", "fast_preview_adapts", "bright_without_permission",
  "expired_permission", "legacy_false", "revoke_reenter", "clock_reversal",
])
def test_production_peripheral_ir_path(harness, case):
  result = subprocess.run([str(harness), case], capture_output=True, text=True)
  assert result.returncode == 0, f"production IR scenario {case!r} failed: {result.stderr}"
