import ast
import importlib.util
import sys
import time as stdlib_time
import types
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace

import pytest


HUD_RENDERER_PATH = Path(__file__).parents[1] / "onroad" / "hud_renderer.py"


@pytest.fixture
def hud_module(monkeypatch):
  @dataclass(frozen=True)
  class Color:
    r: int
    g: int
    b: int
    a: int

  @dataclass
  class Rectangle:
    x: float
    y: float
    width: float
    height: float

  @dataclass
  class Vector2:
    x: float
    y: float

  raylib = types.ModuleType("pyray")
  raylib.Color = Color
  raylib.Rectangle = Rectangle
  raylib.Vector2 = Vector2
  raylib.WHITE = Color(255, 255, 255, 255)
  raylib.BLACK = Color(0, 0, 0, 255)
  raylib.BLANK = Color(0, 0, 0, 0)
  raylib.GREEN = Color(0, 255, 0, 255)
  raylib.YELLOW = Color(255, 255, 0, 255)
  for name in (
    "draw_circle_v",
    "draw_line_ex",
    "draw_rectangle_gradient_v",
    "draw_rectangle_rec",
    "draw_rectangle_rounded",
    "draw_rectangle_rounded_lines_ex",
    "draw_text_ex",
    "draw_texture_pro",
  ):
    setattr(raylib, name, lambda *args, **kwargs: None)

  class FakeExpButton:
    def __init__(self, *args):
      self.is_pressed = False

    def render(self, rect):
      pass

  class Widget:
    def __init__(self):
      pass

  fake_ui_state = SimpleNamespace(
    CP=None,
    params=None,
    sm=None,
    started_frame=0,
    status=0,
    is_metric=True,
    usbgpu_present=False,
    usbgpu_compiled=False,
    usbgpu_compile_pending=False,
    usbgpu_loading=False,
    usbgpu_active=False,
    usbgpu_startup_failed=False,
  )
  gui_app = SimpleNamespace(
    font=lambda weight: ("font", weight),
    texture=lambda path: ("texture", path),
  )

  stubs = {
    "pyray": raylib,
    "openpilot.common.constants": SimpleNamespace(
      CV=SimpleNamespace(MS_TO_KPH=3.6, MS_TO_MPH=2.2369362920544),
    ),
    "openpilot.selfdrive.ui.onroad.exp_button": SimpleNamespace(ExpButton=FakeExpButton),
    "openpilot.system.hardware.usbgpu": SimpleNamespace(
      usbgpu_badge_state=lambda compiled, loading, active, failed, compile_pending=False: (
        "error" if failed else "loading" if loading else "compile_pending" if compile_pending
        else "active" if active else "ready" if compiled else "not_compiled"
      ),
    ),
    "openpilot.selfdrive.ui.ui_state": SimpleNamespace(
      ui_state=fake_ui_state,
      UIStatus=SimpleNamespace(ENGAGED=1, DISENGAGED=2, OVERRIDE=3),
    ),
    "openpilot.system.ui.lib.application": SimpleNamespace(
      gui_app=gui_app,
      FontWeight=SimpleNamespace(SEMI_BOLD=1, BOLD=2, MEDIUM=3, DISPLAY=4),
    ),
    "openpilot.system.ui.lib.multilang": SimpleNamespace(tr=lambda text: text),
    "openpilot.system.ui.lib.text_measure": SimpleNamespace(
      measure_text_cached=lambda font, text, size: Vector2(len(text) * size, size),
    ),
    "openpilot.system.ui.lib.text_draw": SimpleNamespace(draw_text_ui_style=lambda *args, **kwargs: None),
    "openpilot.system.ui.widgets": SimpleNamespace(Widget=Widget),
  }
  for name, stub in stubs.items():
    monkeypatch.setitem(sys.modules, name, stub)

  module_name = f"_test_carrot_hud_renderer_{id(fake_ui_state)}"
  spec = importlib.util.spec_from_file_location(module_name, HUD_RENDERER_PATH)
  assert spec is not None and spec.loader is not None
  module = importlib.util.module_from_spec(spec)
  monkeypatch.setitem(sys.modules, module_name, module)
  spec.loader.exec_module(module)
  return module, fake_ui_state


class FakeParams:
  def __init__(self, values, failures=None):
    self.values = values
    self.failures = dict(failures or {})
    self.calls = []

  def get_int(self, key):
    self.calls.append(key)
    if self.failures.get(key, 0) > 0:
      self.failures[key] -= 1
      raise RuntimeError(f"failed to read {key}")
    return self.values[key]


def make_param_renderer(module, *, next_refresh=0.0):
  renderer = object.__new__(module.HudRenderer)
  renderer._hud_params_next_refresh_time = next_refresh
  renderer._show_device_state = 91
  renderer._show_date_time = 92
  renderer._show_tpms = 93
  renderer._show_plot_mode = 94
  renderer._longitudinal_personality = 95
  return renderer


def test_direct_hud_param_reads_are_isolated_to_refresh():
  tree = ast.parse(HUD_RENDERER_PATH.read_text(encoding="utf-8"))
  reads = []

  for function in (node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef)):
    for call in (node for node in ast.walk(function) if isinstance(node, ast.Call)):
      func = call.func
      if (
        isinstance(func, ast.Attribute)
        and func.attr == "get_int"
        and isinstance(func.value, ast.Attribute)
        and func.value.attr == "params"
        and isinstance(func.value.value, ast.Name)
        and func.value.value.id == "ui_state"
      ):
        assert len(call.args) == 1 and isinstance(call.args[0], ast.Constant)
        reads.append((function.name, call.args[0].value))

  assert reads == [
    ("_refresh_hud_params", "ShowDeviceState"),
    ("_refresh_hud_params", "ShowDateTime"),
    ("_refresh_hud_params", "ShowTpms"),
    ("_refresh_hud_params", "ShowPlotMode"),
    ("_refresh_hud_params", "LongitudinalPersonality"),
  ]


def test_hud_renderer_has_no_subsection_profiling():
  tree = ast.parse(HUD_RENDERER_PATH.read_text(encoding="utf-8"))

  assert not any(
    isinstance(node, ast.ClassDef) and node.name == "HudRenderTimings"
    for node in ast.walk(tree)
  )
  assert not any(
    isinstance(node, ast.Call)
    and isinstance(node.func, ast.Attribute)
    and node.func.attr == "monotonic_ns"
    for node in ast.walk(tree)
  )


def test_big_ui_carrot_text_color_and_fallback(hud_module, monkeypatch):
  from openpilot.selfdrive.car.parallax_auto import OFF, READY, REQUESTS

  module, ui = hud_module
  renderer = object.__new__(module.HudRenderer)
  renderer._debug_speed_panel = False
  renderer._font_display = None
  renderer._draw_round_box = lambda *args, **kwargs: None
  renderer._gps_has_fix = lambda: False
  renderer._get_cruise_gap = renderer._get_active_carrot = renderer._get_nav_path_vertex_count = lambda: 0
  renderer._get_gear_text = lambda: "D"
  texts = []
  monkeypatch.setattr(module, "draw_text_ui_style", lambda text, x, y, size, color, **kw: texts.append((text, color)))

  class SM(dict):
    pass

  cs = SimpleNamespace(parallaxAutoState=READY, carrotCruise=0, softHoldActive=False, brakeHoldActive=False)
  actuators = SimpleNamespace(parallaxActive=True)
  sm = ui.sm = SM(carState=cs, carControl=SimpleNamespace(actuators=actuators), longitudinalPlan=SimpleNamespace(myDrivingMode=1))
  sm.valid = dict.fromkeys(sm, True)
  sm.alive = sm.valid.copy()

  def label():
    texts.clear()
    renderer._draw_carrot_lower_status(100, 100)
    return texts[0]

  gray = ("Carrot", module.rl.Color(180, 180, 180, 230))
  green = ("Carrot", module.rl.Color(0, 255, 0, 230))
  assert label() == gray
  for section in REQUESTS:
    cs.parallaxAutoState = section
    actuators.parallaxActive = False
    assert label() == gray
    actuators.parallaxActive = True
    assert label() == green
    for flags in (sm.alive, sm.valid):
      flags["carControl"] = False
      assert label() == gray
      flags["carControl"] = True
      flags["carState"] = False
      assert label()[0] == "eco"
      flags["carState"] = True
  cs.carrotCruise = 1
  cs.parallaxAutoState = OFF
  assert label()[0] == "eco"
  cs.parallaxAutoState = 0
  assert label() == green
  for hold in ("softHoldActive", "brakeHoldActive"):
    setattr(cs, hold, True)
    assert label()[0] == "eco"
    setattr(cs, hold, False)
  cs.carrotCruise = 0
  assert label() == ("eco", module.rl.WHITE)


def test_initial_cruise_gap_preserves_legacy_fallback(hud_module):
  module, _ = hud_module

  renderer = module.HudRenderer()

  assert renderer._longitudinal_personality == 7
  assert renderer._get_cruise_gap() == 8


def test_hud_params_are_refreshed_once_per_interval(hud_module):
  module, fake_ui_state = hud_module
  params = FakeParams({
    "ShowDeviceState": 1,
    "ShowDateTime": 2,
    "ShowTpms": 3,
    "ShowPlotMode": 4,
    "LongitudinalPersonality": 4,
  })
  fake_ui_state.params = params
  renderer = make_param_renderer(module)

  renderer._refresh_hud_params(0.0)
  assert (
    renderer._show_device_state,
    renderer._show_date_time,
    renderer._show_tpms,
    renderer._show_plot_mode,
    renderer._longitudinal_personality,
  ) == (1, 2, 3, 4, 4)
  assert renderer._hud_params_next_refresh_time == 1.0
  assert params.calls == [
    "ShowDeviceState",
    "ShowDateTime",
    "ShowTpms",
    "ShowPlotMode",
    "LongitudinalPersonality",
  ]

  renderer._refresh_hud_params(0.999)
  assert len(params.calls) == 5

  renderer._refresh_hud_params(1.0)
  assert len(params.calls) == 10
  assert renderer._hud_params_next_refresh_time == 2.0


def test_show_param_failure_keeps_complete_snapshot_and_retries(hud_module):
  module, fake_ui_state = hud_module
  params = FakeParams({
    "ShowDeviceState": 1,
    "ShowDateTime": 2,
    "ShowTpms": 3,
    "ShowPlotMode": 4,
    "LongitudinalPersonality": 4,
  }, failures={"ShowDateTime": 1})
  fake_ui_state.params = params
  renderer = make_param_renderer(module)

  renderer._refresh_hud_params(0.0)

  assert (
    renderer._show_device_state,
    renderer._show_date_time,
    renderer._show_tpms,
    renderer._show_plot_mode,
    renderer._longitudinal_personality,
  ) == (91, 92, 93, 94, 95)
  assert renderer._hud_params_next_refresh_time == 0.0
  assert params.calls == ["ShowDeviceState", "ShowDateTime"]

  renderer._refresh_hud_params(0.1)
  assert (
    renderer._show_device_state,
    renderer._show_date_time,
    renderer._show_tpms,
    renderer._show_plot_mode,
    renderer._longitudinal_personality,
  ) == (1, 2, 3, 4, 4)
  assert renderer._hud_params_next_refresh_time == pytest.approx(1.1)


def test_personality_failure_uses_gap_eight_and_retries_next_frame(hud_module):
  module, fake_ui_state = hud_module
  params = FakeParams({
    "ShowDeviceState": 1,
    "ShowDateTime": 2,
    "ShowTpms": 3,
    "ShowPlotMode": 4,
    "LongitudinalPersonality": 4,
  }, failures={"LongitudinalPersonality": 1})
  fake_ui_state.params = params
  renderer = make_param_renderer(module)

  renderer._refresh_hud_params(0.0)

  assert (renderer._show_device_state, renderer._show_date_time, renderer._show_tpms, renderer._show_plot_mode) == (1, 2, 3, 4)
  assert renderer._get_cruise_gap() == 8
  assert renderer._hud_params_next_refresh_time == 0.0

  renderer._refresh_hud_params(0.1)
  assert renderer._get_cruise_gap() == 5
  assert renderer._hud_params_next_refresh_time == pytest.approx(1.1)
  assert params.calls.count("LongitudinalPersonality") == 2


def test_speed_limit_snapshot_reads_submaster_once(hud_module):
  module, fake_ui_state = hud_module
  carrot_man = SimpleNamespace(xSpdLimit="80", xSignType=2.0, nRoadLimitSpeed=90)

  class CountingSubMaster:
    def __init__(self):
      self.calls = 0

    def __getitem__(self, key):
      assert key == "carrotMan"
      self.calls += 1
      if self.calls > 1:
        raise AssertionError("carrotMan was read more than once")
      return carrot_man

  fake_ui_state.sm = CountingSubMaster()
  renderer = object.__new__(module.HudRenderer)

  assert renderer._get_speed_limit_info() == (80, 2, 90)
  assert fake_ui_state.sm.calls == 1


def test_speed_panel_reuses_one_snapshot(hud_module, monkeypatch):
  module, _ = hud_module
  renderer = object.__new__(module.HudRenderer)
  renderer._blink_timer = 15
  renderer._disp_timer = 63
  speed_limit_info = (80, 2, 90)
  snapshots = []
  calls = []

  monkeypatch.setattr(renderer, "_get_speed_limit_info", lambda: calls.append("snapshot") or speed_limit_info)
  monkeypatch.setattr(renderer, "_draw_carrot_main_background", lambda bx, by, info: (calls.append("background"), snapshots.append(info)))
  monkeypatch.setattr(renderer, "_draw_carrot_traffic_light", lambda bx, by: calls.append("traffic"))
  monkeypatch.setattr(renderer, "_draw_carrot_speed_panel", lambda bx, by: calls.append("speed"))
  monkeypatch.setattr(renderer, "_draw_carrot_lower_status", lambda bx, by: calls.append("status"))
  monkeypatch.setattr(renderer, "_draw_carrot_speed_limit_box", lambda bx, by, info: (calls.append("limit"), snapshots.append(info)))
  monkeypatch.setattr(renderer, "_draw_carrot_device_state", lambda bx, by: calls.append("device"))
  monkeypatch.setattr(renderer, "_draw_turn_info_hud", lambda rect: calls.append("navigation"))

  renderer._draw_set_speed_carrot(module.rl.Rectangle(10, 20, 1000, 600))

  assert calls == ["snapshot", "background", "traffic", "speed", "status", "limit", "device", "navigation"]
  assert snapshots[0] is speed_limit_info
  assert snapshots[1] is speed_limit_info
  # Painting must not advance animation time; a reused layer skips this method.
  assert renderer._blink_timer == 15
  assert renderer._disp_timer == 63


@pytest.mark.parametrize(("car_params", "visible"), (
  (SimpleNamespace(notCar=False, carFingerprint='KIA_PV5'), False),
  (SimpleNamespace(notCar=False, carFingerprint='KIA_EV6'), True),
  (SimpleNamespace(notCar=True, carFingerprint='KIA_PV5'), True),
  (None, True),
))
def test_legacy_turn_card_is_hidden_only_for_real_pv5(hud_module, monkeypatch, car_params, visible):
  module, fake_ui_state = hud_module
  renderer = module.HudRenderer()
  fake_ui_state.CP = car_params
  fake_ui_state.sm = {"carrotMan": SimpleNamespace(
    activeCarrot=2, xTurnInfo=2, xDistToTurn=124, nGoPosDist=4200, nGoPosTime=300,
    atcType="turn right", szSdiDescr="Parking enforcement point", szPosRoadName="", szTBTMainText="",
  )}
  draw_calls = []
  monkeypatch.setattr(renderer, "_draw_round_box", lambda *args, **kwargs: draw_calls.append("box"))
  monkeypatch.setattr(renderer, "_draw_texture_rect", lambda texture, *args: draw_calls.append(texture))
  monkeypatch.setattr(module, "draw_text_ui_style", lambda text, *args, **kwargs: draw_calls.append(text))

  renderer._draw_turn_info_hud(module.rl.Rectangle(0, 0, 2160, 1080))

  if visible:
    assert draw_calls[:3] == ["box", "box", renderer._ic_turn_r]
    assert "124 m" in draw_calls
    assert "Parking enforcement point" in draw_calls
    assert any(isinstance(call, str) and call.startswith("도착: 5.0분") for call in draw_calls)
    assert draw_calls[-1] == "4.2km"
  else:
    assert draw_calls == []


def test_device_info_updates_only_on_first_frame_or_new_service_frame(hud_module, monkeypatch):
  module, fake_ui_state = hud_module
  renderer = object.__new__(module.HudRenderer)
  renderer._mounting_angle = module.MountingAngleDisplay()
  renderer._display_clock = SimpleNamespace(tick=lambda: 1.0)
  renderer._blink_phase = 0.0
  renderer._device_info_loaded = False
  renderer._device_info_recv_frames = (-1, -1)
  renderer.is_cruise_set = True
  renderer.set_speed = 10
  renderer.speed = 20
  fake_ui_state.started_frame = 2
  fake_ui_state.sm = SimpleNamespace(
    recv_frame={"carState": 1, "deviceState": 10, "peripheralState": 20},
  )
  refreshes = []

  def update_device_info():
    refreshes.append(True)
    renderer._device_info_loaded = True

  monkeypatch.setattr(renderer, "_update_device_info", update_device_info)

  renderer._update_state()
  assert len(refreshes) == 1

  renderer._update_state()
  assert len(refreshes) == 1

  fake_ui_state.sm.recv_frame["deviceState"] = 11
  renderer._update_state()
  assert len(refreshes) == 2

  fake_ui_state.sm.recv_frame["peripheralState"] = 21
  renderer._update_state()
  assert len(refreshes) == 3


def test_device_display_cache_follows_service_receive_frames(hud_module):
  module, fake_ui_state = hud_module
  renderer = object.__new__(module.HudRenderer)
  renderer._mounting_angle = module.MountingAngleDisplay()
  renderer._display_clock = SimpleNamespace(tick=lambda: 1.0)
  renderer._blink_phase = 0.0
  renderer._device_info_loaded = False
  renderer._device_info_recv_frames = (-1, -1)
  renderer.is_cruise_set = True
  renderer.set_speed = 10
  renderer.speed = 20
  device_state = SimpleNamespace(
    freeSpacePercent=55.0,
    memoryUsagePercent=20,
    cpuTempC=[40.0, 42.0],
    cpuUsagePercent=[10.0, 20.0],
  )
  peripheral_state = SimpleNamespace(voltage=12_500)

  class FakeSubMaster(dict):
    pass

  sm = FakeSubMaster(deviceState=device_state, peripheralState=peripheral_state)
  sm.recv_frame = {"carState": 1, "deviceState": 10, "peripheralState": 20}
  fake_ui_state.started_frame = 2
  fake_ui_state.sm = sm

  renderer._update_state()
  assert renderer._device_info_recv_frames == (10, 20)
  assert (
    renderer._cpu_temp_text,
    renderer._memory_usage_text,
    renderer._disk_usage_text,
    renderer._voltage_text,
  ) == ("41°C", "20%", "45%", "12.5V")

  device_state.cpuTempC = [50.0]
  device_state.memoryUsagePercent = 30
  device_state.freeSpacePercent = 40.0
  peripheral_state.voltage = 13_250
  renderer._update_state()
  assert (
    renderer._cpu_temp_text,
    renderer._memory_usage_text,
    renderer._disk_usage_text,
    renderer._voltage_text,
  ) == ("41°C", "20%", "45%", "12.5V")

  sm.recv_frame["deviceState"] = 11
  renderer._update_state()
  assert renderer._device_info_recv_frames == (11, 20)
  assert (
    renderer._cpu_temp_text,
    renderer._memory_usage_text,
    renderer._disk_usage_text,
    renderer._voltage_text,
  ) == ("50°C", "30%", "60%", "13.2V")


def test_incomplete_device_info_is_retried(hud_module):
  module, fake_ui_state = hud_module
  renderer = object.__new__(module.HudRenderer)
  device_state = SimpleNamespace(
    freeSpacePercent=55.0,
    memoryUsagePercent=20,
    cpuUsagePercent=[10.0, 20.0],
  )
  peripheral_state = SimpleNamespace(voltage=12_500)
  fake_ui_state.sm = {
    "deviceState": device_state,
    "peripheralState": peripheral_state,
  }

  renderer._update_device_info()
  assert renderer._device_info_loaded is False

  device_state.cpuTempC = [40.0, 42.0]
  renderer._update_device_info()
  assert renderer._device_info_loaded is True
  assert renderer._cpu_temp == pytest.approx(41.0)
  assert renderer._cpu_usage == pytest.approx(15.0)
  assert renderer._voltage == pytest.approx(12.5)
  assert renderer._cpu_temp_text == "41°C"
  assert renderer._memory_usage_text == "20%"
  assert renderer._disk_usage_text == "45%"
  assert renderer._voltage_text == "12.5V"


def test_round_box_reuses_scratch_rectangle_without_changing_draw_geometry(hud_module, monkeypatch):
  module, _ = hud_module
  renderer = object.__new__(module.HudRenderer)
  renderer._round_box_rect = module.rl.Rectangle(0, 0, 0, 0)
  fill_color = module.rl.Color(1, 2, 3, 4)
  line_color = module.rl.Color(5, 6, 7, 8)
  calls = []

  def snapshot(kind, rect, *args):
    calls.append((kind, id(rect), (rect.x, rect.y, rect.width, rect.height), args))

  monkeypatch.setattr(module.rl, "draw_rectangle_rounded", lambda rect, *args: snapshot("fill", rect, *args))
  monkeypatch.setattr(module.rl, "draw_rectangle_rounded_lines_ex", lambda rect, *args: snapshot("line", rect, *args))

  renderer._draw_round_box(1, 2, 3, 4, fill_color, line_color, 0.25, 8, 2)
  renderer._draw_round_box(5, 6, 7, 8, fill_color, line_color, 0.5, 4, 3)

  assert [call[0] for call in calls] == ["fill", "line", "fill", "line"]
  assert len({call[1] for call in calls}) == 1
  assert [call[2] for call in calls] == [
    (1.0, 2.0, 3.0, 4.0),
    (1.0, 2.0, 3.0, 4.0),
    (5.0, 6.0, 7.0, 8.0),
    (5.0, 6.0, 7.0, 8.0),
  ]
  assert calls[0][3] == (0.25, 8, fill_color)
  assert calls[1][3] == (0.25, 8, 2.0, line_color)
  assert calls[2][3] == (0.5, 4, fill_color)
  assert calls[3][3] == (0.5, 4, 3.0, line_color)


@pytest.mark.parametrize(("value", "expected_text", "expected_color_name"), (
  (4.9, "  -", "WHITE_220"),
  (5.0, "5", "TPMS_LOW"),
  (5.1, "5", "TPMS_LOW"),
  (30.9, "31", "TPMS_LOW"),
  (31.0, "31", "WHITE_220"),
  (31.1, "31", "WHITE_220"),
  (59.9, "60", "WHITE_220"),
  (60.0, "60", "WHITE_220"),
  (60.1, "  -", "WHITE_220"),
))
def test_tpms_legacy_display_boundaries(hud_module, value, expected_text, expected_color_name):
  module, _ = hud_module
  renderer = object.__new__(module.HudRenderer)

  assert renderer._get_tpms_text(value) == expected_text
  assert renderer._get_tpms_color(value) == getattr(module.COLORS, expected_color_name)


@pytest.mark.parametrize(("show_tpms", "expected_y"), (
  (0, []),
  (1, [180]),
  (2, [675]),
  (3, [180, 675]),
))
def test_tpms_position_follows_show_tpms(hud_module, monkeypatch, show_tpms, expected_y):
  module, fake_ui_state = hud_module
  renderer = object.__new__(module.HudRenderer)
  renderer._show_tpms = show_tpms
  fake_ui_state.sm = {
    "carState": SimpleNamespace(tpms=SimpleNamespace(fl=31, fr=32, rl=33, rr=34)),
  }
  calls = []
  monkeypatch.setattr(renderer, "_draw_tpms_values", lambda bx, by, dw, *values: calls.append((bx, by, dw, values)))

  renderer._draw_tpms(module.rl.Rectangle(10, 50, 1000, 750))

  assert [call[1] for call in calls] == expected_y
  assert all(call[0] == 885 and call[2] == 80 for call in calls)
  assert all(call[3] == (31.0, 32.0, 33.0, 34.0) for call in calls)


def test_date_text_formats_only_when_minute_key_changes(hud_module, monkeypatch):
  module, _ = hud_module
  renderer = object.__new__(module.HudRenderer)
  renderer._show_date_time = 1
  renderer._date_time_minute_key = None
  renderer._date_time_text = ""
  renderer._date_text = ""
  renderer._font_display = object()
  moments = iter((
    stdlib_time.struct_time((2026, 7, 16, 12, 1, 1, 3, 197, 0)),
    stdlib_time.struct_time((2026, 7, 16, 12, 1, 59, 3, 197, 0)),
    stdlib_time.struct_time((2026, 7, 16, 12, 2, 0, 3, 197, 0)),
    stdlib_time.struct_time((2026, 7, 16, 13, 2, 0, 3, 197, 0)),
  ))
  localtime_calls = []
  strftime_calls = []
  draw_calls = []

  def fake_localtime():
    localtime_calls.append(True)
    return next(moments)

  def fake_strftime(fmt, now):
    strftime_calls.append((fmt, now.tm_hour, now.tm_min))
    return f"{fmt}:{now.tm_hour:02d}:{now.tm_min:02d}"

  monkeypatch.setattr(module.time, "localtime", fake_localtime)
  monkeypatch.setattr(module.time, "strftime", fake_strftime)
  monkeypatch.setattr(module, "draw_text_ui_style", lambda *args, **kwargs: draw_calls.append((args, kwargs)))
  rect = module.rl.Rectangle(0, 0, 1000, 600)

  for _ in range(4):
    renderer._draw_date_time(rect)

  assert len(localtime_calls) == 4
  assert len(strftime_calls) == 6
  assert strftime_calls == [
    ("%H:%M", 12, 1), ("%m-%d", 12, 1),
    ("%H:%M", 12, 2), ("%m-%d", 12, 2),
    ("%H:%M", 13, 2), ("%m-%d", 13, 2),
  ]
  assert len(draw_calls) == 8
  assert renderer._date_time_minute_key == (2026, 197, 13, 2, 0)
  assert renderer._date_text.endswith(f"({module.WEEKDAYS_KO[4]})")

  renderer._show_date_time = 0
  monkeypatch.setattr(module.time, "localtime", lambda: pytest.fail("hidden date HUD read the clock"))
  renderer._draw_date_time(rect)
  assert len(draw_calls) == 8


@pytest.mark.parametrize("real_pv5", (False, True))
@pytest.mark.parametrize("reuse", (False, True))
def test_render_keeps_sampling_and_interactions_live(hud_module, monkeypatch, reuse, real_pv5):
  module, state = hud_module
  if real_pv5:
    state.CP = SimpleNamespace(carFingerprint="KIA_PV5", notCar=False)
    state.is_onroad = lambda: True
  renderer = object.__new__(module.HudRenderer)
  renderer._mounting_angle = module.MountingAngleDisplay()
  renderer._driving_feedback = SimpleNamespace(draw=lambda *a, **k: None, draw_popup=lambda *a, **k: None)
  renderer._show_tpms = 0
  renderer._engaged = False
  monkeypatch.setitem(sys.modules, "openpilot.common.indicator_display", SimpleNamespace(draw=lambda *a, **k: None))
  renderer.is_cruise_available = False
  renderer._show_plot_mode = 6
  renderer._font_display = object()
  renderer._font_semi_bold = object()
  renderer._overlay_state = None
  renderer._clean_layout = None
  renderer._blink_timer = renderer._disp_timer = 0
  renderer._overlay = SimpleNamespace(draw=lambda rect, callback, key, **kwargs: None if reuse else callback(rect))
  calls = []

  renderer._exp_button = SimpleNamespace(render=lambda rect: calls.append("button"))
  renderer._plot_renderer = SimpleNamespace(
    update=lambda mode: calls.append(("sample", mode)),
    paint=lambda rect, font: calls.append("plot"),
  )
  monkeypatch.setattr(renderer, "_refresh_hud_params", lambda now: calls.append(("params", now)))
  monkeypatch.setattr(renderer, "_draw_date_time", lambda rect: calls.append("date"))
  monkeypatch.setattr(renderer, "_draw_tpms", lambda rect: calls.append("tpms"))
  monkeypatch.setattr(renderer, "_draw_egpu_badge", lambda rect: calls.append("egpu"))
  monkeypatch.setattr(renderer, "_draw_cruise_speed_animation", lambda rect: calls.append("animation"))
  monkeypatch.setattr(module.rl, "draw_rectangle_gradient_v", lambda *args: calls.append("header"))
  monkeypatch.setattr(module.time, "monotonic", lambda: 12.5)

  renderer._render(module.rl.Rectangle(0, 0, 1000, 600))

  assert calls == [("params", 12.5), ("sample", 6)] + ([] if reuse else [
    "header",
    "plot",
    "date",
    "tpms",
    "egpu",
  ]) + ["button", "animation"]


def test_info_bar_only_keeps_popup_and_indicator_above_the_bar(hud_module, monkeypatch):
  module, _ = hud_module
  renderer = object.__new__(module.HudRenderer)
  calls = []
  renderer._clean_layout = SimpleNamespace(info_bar_only=True)
  renderer._font_display = renderer._font_semi_bold = None
  renderer._plot_renderer = SimpleNamespace(update=lambda mode: calls.append(("plot", mode)))
  renderer._refresh_hud_params = lambda now: None
  renderer._draw_clean_layout = lambda rect, now: calls.append("bar")
  renderer._engaged = False
  renderer._driving_feedback = SimpleNamespace(draw_popup=lambda *args, **kwargs: calls.append("popup"))
  monkeypatch.setitem(sys.modules, "openpilot.common.indicator_display",
                      SimpleNamespace(draw=lambda *args: calls.append("indicator")))
  renderer._render(module.rl.Rectangle(0, 0, 2160, 1080))
  assert calls == [("plot", 0), "bar", "indicator", "popup"]


@pytest.mark.parametrize("failed,jetlink_badge,expected", (
  (False, None, []), (True, None, ["eGPU ERROR"]), (False, ("JetLink error", "error"), ["JetLink error"]),
))
def test_info_bar_only_retains_gpu_fault_badges(hud_module, monkeypatch, failed, jetlink_badge, expected):
  module, state = hud_module
  renderer = object.__new__(module.HudRenderer)
  renderer._font_display = renderer._font_semi_bold = None
  state.usbgpu_present = state.usbgpu_compiled = True
  state.usbgpu_startup_failed = failed
  state.jetlink_badge = jetlink_badge
  drawn = []
  monkeypatch.setattr(module.rl, "draw_text_ex", lambda _, text, *args: drawn.append(text))
  renderer._draw_egpu_badge(module.rl.Rectangle(0, 0, 2160, 1080), warnings_only=True, compact_jetson=True)
  assert drawn == expected


@pytest.mark.parametrize('badge', [('jetSON READY', 'ready'), ('jetSON 사용 중', 'active')])
def test_compact_header_replaces_duplicate_healthy_jetson_badge(hud_module, monkeypatch, badge):
  module, state = hud_module
  renderer = object.__new__(module.HudRenderer)
  renderer._font_display = renderer._font_semi_bold = None
  state.jetlink_badge = badge
  drawn = []
  monkeypatch.setattr(module.rl, 'draw_text_ex', lambda _, text, *args: drawn.append(text))
  rect = module.rl.Rectangle(0, 0, 2160, 1080)
  renderer._draw_egpu_badge(rect, compact_jetson=True)
  assert drawn == []
  renderer._draw_egpu_badge(rect)
  assert drawn == [badge[0]]


def test_detailed_jetson_warning_clears_the_status_header(hud_module, monkeypatch):
  module, state = hud_module
  renderer = object.__new__(module.HudRenderer)
  renderer._font_display = renderer._font_semi_bold = None
  state.jetlink_badge = ('Jetson 업데이트 USB 전송 실패 · 재시도 대기', 'error')
  boxes = []
  monkeypatch.setattr(module.rl, 'draw_rectangle_rounded', lambda rect, *_: boxes.append(rect))
  rect = module.rl.Rectangle(0, 0, 2100, 1020)
  renderer._draw_egpu_badge(rect, warnings_only=True, compact_jetson=True)
  assert len(boxes) == 1
  assert boxes[0].y >= module.DRIVING_HEADER_HEIGHT


def test_vehicle_navigation_profile_does_not_force_speed_with_cruise_off(hud_module):
  module, _ = hud_module
  sm = {
    "longitudinalPlan": SimpleNamespace(cruiseTarget=0.0),
    "carrotMan": SimpleNamespace(
      vehicleNaviActive=True,
      vehicleNaviSpeed=105,
      desiredSpeed=105,
      desiredSource="hda_section",
    ),
  }

  override = module.SetSpeedOverride().compute(sm, set_speed_kph=105)

  assert not override.active
  assert override.speed_kph == 105
  assert override.label == "MAX"
  assert override.speed_color_mode == 0
  assert not override.force_persist


def test_pv5_set_speed_steps_update_the_direction_without_restarting_the_pulse(hud_module):
  module, _ = hud_module
  feedback = module.SetSpeedFeedback()

  assert feedback.update(70, True, 1, 10., True) == (1., 0)
  assert feedback.update(71, True, 1, 11., True) == (1.2, 1)
  scale, direction = feedback.update(75, True, 1, 11.5, True)
  assert 1. < scale < 1.2 and direction == 1
  assert feedback.update(80, True, 1, 12., True) == (1., 1)
  assert feedback.update(80, True, 1, 12.81, True) == (1., 0)
  assert feedback.update(79, True, 1, 13., True) == (1.2, -1)


def test_pv5_set_speed_feedback_reseeds_across_alert_invalid_data_units_and_session(hud_module):
  module, _ = hud_module
  feedback = module.SetSpeedFeedback()

  assert feedback.update(70, True, 1, 10., True) == (1., 0)
  assert feedback.update(71, True, 1, 11., True) == (1.2, 1)
  assert feedback.update(72, True, 1, 11.1, False) == (1., 0)
  assert feedback.update(75, True, 1, 11.2, True) == (1., 0)
  assert feedback.update(None, True, 1, 11.3, True) == (1., 0)
  assert feedback.update(73, True, 1, 11.4, True) == (1., 0)
  assert feedback.update(45, False, 1, 11.5, True) == (1., 0)
  assert feedback.update(48, False, 2, 11.6, True) == (1., 0)
  assert feedback.update(49, False, 2, 11.7, True) == (1.2, 1)
  assert feedback.update(50, False, 2, 11.8, True, stock=True) == (1., 0)


@pytest.mark.parametrize('direction', (-1, 1))
def test_pv5_set_speed_feedback_stays_at_set_anchor(hud_module, monkeypatch, direction):
  module, _ = hud_module
  drawing = sys.modules[module.render_bottom_bar.__module__]
  labels, lines, fills = [], [], []
  monkeypatch.setattr(drawing, 'layout_label', lambda *args, **kwargs: labels.append(args))
  monkeypatch.setattr(drawing.rl, 'draw_line_ex', lambda *args: lines.append(args))
  monkeypatch.setattr(drawing.rl, 'draw_rectangle_rounded', lambda *args: fills.append(args))
  rect = module.rl.Rectangle(30, 20, 2100, 1020)
  status = (drawing.ControlStatus.COMMA, drawing.ControlStatus.COMMA)

  module.render_bottom_bar(rect, None, '97', 'km/h', '104', status)
  baseline = next(label for label in labels if label[0] == '104')
  assert lines == []
  assert len(fills) == 2
  labels.clear()
  fills.clear()

  module.render_bottom_bar(rect, None, '97', 'km/h', '103', status,
                           set_speed_scale=1.2, set_speed_direction=direction)
  pulse = next(label for label in labels if label[0] == '103')
  assert pulse[1:3] == baseline[1:3]
  assert pulse[3] == pytest.approx(baseline[3] * 1.2)
  box, _, _, fill = fills[-1]
  assert len(fills) == 3 and fill == drawing.SET_SPEED_PULSE_BG
  assert box.x < pulse[1] < box.x + box.width
  assert box.y < pulse[2] < box.y + box.height
  assert len(lines) == 2 and all(line[3] == drawing.ACCENT for line in lines)
  arrow_base, arrow_tip = lines[0][:2]
  assert direction * (arrow_base.y - arrow_tip.y) > 0
  assert arrow_base.x - lines[0][2] / 2 - pulse[1] >= 145
  assert lines[1][1].x + lines[1][2] / 2 < box.x + box.width


def test_control_feedback_is_independent_and_blinks_only_for_fresh_on_off_edges(hud_module):
  module, _ = hud_module
  status = module.ControlStatus
  feedback = module.CommaControlFeedback()
  off, on, unknown = status.INACTIVE, status.COMMA, status.UNKNOWN

  assert feedback.update((off, on), 1, 10.0, True) == (False, False)
  assert feedback.update((on, on), 1, 10.1, True) == (True, False)
  assert feedback.update((on, on), 1, 10.34, True) == (False, False)
  assert feedback.update((on, on), 1, 10.45, True) == (True, False)
  assert feedback.update((on, on), 1, 10.59, True) == (False, False)
  assert feedback.update((on, off), 1, 10.60, True) == (False, True)
  assert feedback.update((on, unknown), 1, 10.61, True) == (False, False)
  assert feedback.update((on, on), 1, 10.62, True) == (False, False)
  assert feedback.update((off, on), 1, 10.63, False) == (False, False)
  assert feedback.update((off, off), 1, 10.64, True) == (False, False)
  assert feedback.update((on, on), 2, 10.65, True) == (False, False)
  assert feedback.update((off, off), 2, 11.00, True) == (False, False)
  assert feedback.update((off, status.STOCK), 2, 11.10, True) == (False, True)


def test_control_feedback_blinks_on_comma_oem_handoff_and_keeps_unassisted_transitions_quiet(hud_module):
  module, _ = hud_module
  status = module.ControlStatus
  feedback = module.CommaControlFeedback()

  assert feedback.update((status.INACTIVE, status.COMMA), 1, 10., True) == (False, False)
  assert feedback.update((status.INACTIVE, status.STOCK), 1, 10.1, True) == (False, True)
  assert feedback.update((status.INACTIVE, status.STOCK), 1, 10.3, True) == (False, False)
  assert feedback.update((status.INACTIVE, status.COMMA), 1, 10.34, True) == (False, True)
  assert feedback.update((status.INACTIVE, status.UNKNOWN), 1, 10.4, True) == (False, False)
  assert feedback.update((status.INACTIVE, status.INACTIVE), 1, 10.5, True) == (False, False)
  assert feedback.update((status.INACTIVE, status.DRIVER), 1, 10.6, True) == (False, False)


def test_on_off_control_tiles_use_distinct_fills_and_keep_pulse_in_the_tile(hud_module, monkeypatch):
  module, _ = hud_module
  drawing = sys.modules[module.render_bottom_bar.__module__]
  status = module.ControlStatus
  fills = []
  monkeypatch.setattr(drawing.rl, 'draw_rectangle_rounded', lambda rect, _radius, _segments, fill: fills.append((rect, fill)))
  rect = module.rl.Rectangle(30, 20, 2100, 1020)
  drawing.render_bottom_bar(rect, None, '20', 'km/h', '--', (status.COMMA, status.INACTIVE))
  assert [fill for _, fill in fills] == [drawing.CONTROL_ACTIVE_BG, drawing.CONTROL_INACTIVE_BG]
  baseline = fills[:]
  fills.clear()
  drawing.render_bottom_bar(rect, None, '20', 'km/h', '--', (status.COMMA, status.INACTIVE), control_pulse=(True, False))
  assert fills[0] == (baseline[0][0], drawing.CONTROL_PULSE_BG[status.COMMA])
  assert fills[1] == baseline[1]


def test_paused_and_off_steering_tiles_are_distinct(hud_module, monkeypatch):
  module, _ = hud_module
  drawing = sys.modules[module.render_bottom_bar.__module__]
  status = module.ControlStatus
  fills, labels, borders = [], [], []
  monkeypatch.setattr(drawing.rl, 'draw_rectangle_rounded', lambda _rect, _radius, _segments, fill: fills.append(fill))
  monkeypatch.setattr(drawing.rl, 'draw_rectangle_rounded_lines_ex', lambda *_args: borders.append(_args[-2:]))
  monkeypatch.setattr(drawing, 'layout_label', lambda text, _x, _y, size, *_args, **_kwargs: labels.append((text, size)))
  rect = module.rl.Rectangle(30, 20, 2100, 1020)

  drawing.render_bottom_bar(rect, None, '20', 'km/h', '--', (status.PAUSED, status.PAUSED))
  assert fills == [drawing.CONTROL_PAUSED_BG, drawing.CONTROL_PAUSED_BG]
  assert labels.count(('일시정지', 72.)) == 2
  assert ('조향', 46.) in labels and ('가감속', 46.) in labels
  assert borders == [(4., drawing.CONTROL_PAUSED_BORDER)] * 2
  fills.clear()
  labels.clear()

  drawing.render_bottom_bar(rect, None, '20', 'km/h', '--', (status.INACTIVE, status.DRIVER))
  assert fills == [drawing.CONTROL_OFF_BG, drawing.CONTROL_INACTIVE_BG]
  assert ('꺼짐', 72.) in labels and ('운전자', 72.) in labels


def test_posted_limit_sign_disappears_when_the_data_expires(hud_module, monkeypatch):
  module, _ = hud_module
  drawing = sys.modules[module.render_bottom_bar.__module__]
  labels, circles = [], []
  monkeypatch.setattr(drawing, 'layout_label', lambda *args, **kwargs: labels.append(args))
  monkeypatch.setattr(drawing.rl, 'draw_circle_v', lambda *args: circles.append(args))
  rect = module.rl.Rectangle(30, 20, 2100, 1020)
  status = (drawing.ControlStatus.COMMA, drawing.ControlStatus.STOCK)

  drawing.render_bottom_bar(rect, None, '101', 'km/h', '102', status, posted_limit=103)

  actual = next(label for label in labels if label[0] == '101')
  limit = next(label for label in labels if label[0] == '103')
  target = next(label for label in labels if label[0] == '102')
  assert actual[1] < limit[1] < target[1]
  assert [circle[2] for circle in circles] == [drawing.POSTED_LIMIT_RING, drawing.INK]
  assert all(circle[0].x == limit[1] and circle[0].y == limit[2] for circle in circles)

  labels.clear()
  circles.clear()
  drawing.render_bottom_bar(rect, None, '101', 'km/h', '102', status)
  assert circles == []
  assert ('--', *limit[1:3]) == next(label[:3] for label in labels if label[0] == '--')
