from openpilot.selfdrive.ui.widgets.pv5_dashboard import render_dashboard
import time
import numpy as np
import pyray as rl
from openpilot.cereal import car, log, messaging
from openpilot.common.pv5_bsd_display import side_observation
from openpilot.common.pv5_charge_display import charge_source_now_ns
from msgq.visionipc import VisionStreamType
from openpilot.selfdrive.ui import UI_BORDER_SIZE
from openpilot.selfdrive.ui.carrot_param_cache import BorderParamSnapshot, TimedSnapshotCache, read_border_params
from openpilot.selfdrive.ui.critical_alert import critical_alert_text
from openpilot.selfdrive.ui.dm_preview import preview_rect
from openpilot.selfdrive.ui.ui_state import ui_state, UIStatus
from openpilot.selfdrive.ui.onroad.alert_renderer import AlertRenderer
from openpilot.selfdrive.ui.onroad.driver_preview import DriverPreview
from openpilot.selfdrive.ui.onroad.hud_renderer import HudRenderer
from openpilot.selfdrive.ui.onroad.model_renderer import ModelRenderer
from openpilot.selfdrive.ui.onroad.pv5_driving_view import DrivingView, Pv5DrivingLayout, SUMMARY_BG, driving_bar_height, fresh_sample, layout_label, layout_scale, nav_badge_rect
from openpilot.selfdrive.ui.onroad.pv5_model_nav_display import Pv5ModelNavDisplay
from openpilot.selfdrive.ui.onroad.pv5_touch import Pv5Touch, TouchTarget
from openpilot.selfdrive.ui.render_diagnostics import RenderDiagnostics
from openpilot.selfdrive.ui.overlay_state import OverlayState
from openpilot.selfdrive.ui.onroad.cameraview import CameraView
from openpilot.system.hardware import HARDWARE, TICI
from openpilot.system.ui.lib.application import FontWeight, gui_app
from openpilot.system.ui.lib.text_draw import draw_text_ui_style
from openpilot.common.transformations.camera import DEVICE_CAMERAS, DeviceCameraConfig, view_frame_from_device_frame
from openpilot.common.transformations.orientation import rot_from_euler
from openpilot.selfdrive.ui.onroad.stopped_fov_preview import StoppedFovPreview

OpState = log.SelfdriveState.OpenpilotState
CALIBRATED = log.LiveCalibrationData.Status.calibrated
ROAD_CAM = VisionStreamType.VISION_STREAM_ROAD
WIDE_CAM = VisionStreamType.VISION_STREAM_WIDE_ROAD
DEFAULT_DEVICE_CAMERA = DEVICE_CAMERAS["tici", "ar0231"]

BORDER_COLORS = {
  UIStatus.DISENGAGED: rl.Color(0x12, 0x28, 0x39, 0xFF),  # Blue for disengaged state
  UIStatus.OVERRIDE: rl.Color(0x89, 0x92, 0x8D, 0xFF),  # Gray for override state
  UIStatus.ENGAGED: rl.Color(0x16, 0x7F, 0x40, 0xFF),  # Green for engaged state
}

WIDE_CAM_MAX_SPEED = 10.0  # m/s (22 mph)
ROAD_CAM_MIN_SPEED = 15.0  # m/s (34 mph)
DUAL_CAMERA_RETRY_SECONDS = 1.0
DUAL_CAMERA_ERRORS = (MemoryError, OSError, RuntimeError)
INF_POINT = np.array([1000.0, 0.0, 0.0])
MAP_RETRY_SECONDS = 5.0
MAP_BACKEND_ERRORS = (ImportError, OSError, MemoryError, RuntimeError)


class AugmentedRoadView(CameraView):
  def __init__(self, stream_type: VisionStreamType = VisionStreamType.VISION_STREAM_ROAD):
    self._pv5_comma_device = TICI and HARDWARE.get_device_type() in ('tici', 'tizi')
    super().__init__("camerad", stream_type, model_daylight=True, lazy=self._pv5_comma_device)
    self._fov_preview = StoppedFovPreview()
    self._set_placeholder_color(BORDER_COLORS[UIStatus.DISENGAGED])

    self.device_camera: DeviceCameraConfig | None = None
    self.view_from_calib = view_frame_from_device_frame.copy()
    self.view_from_wide_calib = view_frame_from_device_frame.copy()

    self._matrix_cache_key = (0, 0.0, 0.0, stream_type)
    self._cached_matrix: np.ndarray | None = None
    self._content_rect = rl.Rectangle()
    self._suppress_camera_for_cluster = False
    self._pv5_layout = Pv5DrivingLayout(ui_state.params)
    self._quick_settings = None
    self._pv5_touch = Pv5Touch()
    self._pv5_input_routed = False
    self._quick_touch_blocked = False
    self._quick_available = False
    self._pv5_was_awake = True
    self._pv5_model_nav = Pv5ModelNavDisplay(ui_state.params)
    self._pv5_nav = None
    self._map_retry_after = 0.
    self._pv5_road = None
    self._pv5_font = gui_app.font(FontWeight.DISPLAY) if self._pv5_comma_device else None
    self._using_pv5_layout = False
    self._active_pv5_session = False
    self._camera_visible = False
    self._dual_camera_active = False
    self._pv5_wide_camera = None
    self._dual_camera_retry_after = {}
    self._identity_frame = -1
    self._identity_from_param = False
    self._identity_check_after = 0.
    self._calibration_frame = -1

    self.model_renderer = None
    self._render_diagnostics = RenderDiagnostics('ui')
    self._hud_renderer = HudRenderer()
    self._overlay_state = OverlayState()
    self._hud_renderer._overlay_state = self._overlay_state
    self.alert_renderer = AlertRenderer()
    self.driver_state_renderer = DriverPreview()

    # debug
    self._pm = messaging.PubMaster(['uiDebug'])
    # uiDebug.plotMode용 ShowPlotMode 캐시 — 파일 읽기라 매 프레임 금지, ~2초 스로틀
    self._plot_mode = 0
    self._plot_mode_next_t = 0.0
    self._border_params = TimedSnapshotCache(
      BorderParamSnapshot(),
      lambda: read_border_params(ui_state.params, ui_state.params_memory),
    )

  def _refresh_plot_mode(self, now: float) -> None:
    if now < self._plot_mode_next_t:
      return
    self._plot_mode_next_t = now + 2.0
    try:
      self._plot_mode = min(max(ui_state.params.get_int("ShowPlotMode"), 0), 255)
    except Exception:
      self._plot_mode = 0

  def set_cluster_hud_connected(self, connected: bool, show_camera: bool = False) -> None:
    was_hidden = self._suppress_camera_for_cluster
    self._suppress_camera_for_cluster = connected and not show_camera
    if self._suppress_camera_for_cluster and not was_hidden and self.model_renderer is not None:
      cp = ui_state.CP
      if cp is not None and not cp.notCar and cp.carFingerprint == 'KIA_PV5':
        self.model_renderer._overlay.release_during_frame()

  def _render(self, rect):
    # plotMode 갱신(가끔 파일 읽기)은 drawTime 창 밖에서 — total을 오염시키지 않는다
    now = time.monotonic()
    self._pv5_input_routed = self._quick_touch_blocked = False
    self._refresh_plot_mode(now)
    # Only render when system is started to avoid invalid data access
    start_draw = time.monotonic() if self._render_diagnostics.enabled else 0.0
    if not ui_state.started:
      self._release_pv5_views()
      return
    if getattr(ui_state, 'park_telemetry_only', False):
      self._release_pv5_views()
      rl.draw_rectangle_rec(rect, rl.BLACK)
      layout_label('주차 저전력 대기 · 녹화 중지', rect.x + rect.width / 2, rect.y + rect.height / 2,
                   52 * layout_scale(rect), self._pv5_font)
      self.alert_renderer.footer_clearance = 0.
      self.alert_renderer.render(rect)
      return
    timing = self._render_diagnostics
    timing.start()
    # Draw order and uiDebug status remain; wall/CPU profiling is opt-in.
    # scissor begin/end는 raylib 배치 flush 지점이라 특정 구간에 귀속시키지 않는다 —
    # total과 구간 합의 차이(미귀속)로 남는다. extras = carrot 테두리(+텍스트)
    cam_ms = model_ms = ds_ms = hud_ms = alert_ms = extras_ms = 0.0

    preview_was_active = self._fov_preview.active
    eligible = self._use_pv5_layout(now)
    sm = ui_state.sm
    selected = self._pv5_layout.update(ui_state, now) if eligible else DrivingView.CAMERA
    info_bar_only = eligible and self._pv5_layout.info_bar_only
    preview_suppressed = eligible and (info_bar_only or selected == DrivingView.PARKED or self._pv5_layout.park_summary_priority)
    if eligible and not preview_suppressed:
      # The explicit preview may activate while camera-mode buffers are absent.
      self._fov_preview.update(ui_state, sm.alive['roadCameraState'], sm.alive['wideRoadCameraState'], explicit_only=True)
    elif not eligible:
      self._fov_preview.update(ui_state, ROAD_CAM in self.available_streams, WIDE_CAM in self.available_streams)
    preview_active = self._fov_preview.active and not preview_suppressed
    self._using_pv5_layout = eligible and not preview_active
    if preview_active:
      self._pv5_layout.close_selector()
    view = selected if self._using_pv5_layout else DrivingView.CAMERA
    camera = (view in (DrivingView.CAMERA, DrivingView.SPLIT, DrivingView.DUAL_CAMERA)
              and (preview_active or not self._suppress_camera_for_cluster))
    show_model = camera and view == DrivingView.CAMERA and not preview_active

    if self._active_pv5_session and not eligible:
      self._release_pv5_views()
    self._active_pv5_session = eligible
    self._sync_view_resources(view, camera, show_model, now)
    if preview_active:
      self.switch_stream(WIDE_CAM if self._fov_preview.wide else ROAD_CAM)
    elif view == DrivingView.SPLIT and camera:
      self.switch_stream(ROAD_CAM)
    elif view == DrivingView.CAMERA:
      if preview_was_active and self._switching:
        self.switch_stream(self.stream_type)
      if not self._suppress_camera_for_cluster:
        self._switch_stream_if_needed(ui_state.sm)
        self._update_calibration()

    # Create inner content area with border padding
    self._content_rect = rl.Rectangle(
      rect.x + UI_BORDER_SIZE,
      rect.y + UI_BORDER_SIZE,
      rect.width - 2 * UI_BORDER_SIZE,
      rect.height - 2 * UI_BORDER_SIZE,
    )

    alert = self.alert_renderer.get_alert(sm)
    alert_visible = alert is not None
    urgent_alert = alert_visible and (alert.status != log.SelfdriveState.AlertStatus.normal
                                      or alert.size == log.SelfdriveState.AlertSize.full)
    quick_available = self._using_pv5_layout and not urgent_alert and critical_alert_text(ui_state, now) is None
    if self._quick_available and not quick_available:
      self.dismiss_quick_settings()
    self._quick_available = quick_available
    self._hud_renderer.pv5_touch_handler = self._route_pv5_touch if self._using_pv5_layout else None
    self._hud_renderer.pv5_touch_suspended = self._quick_touch_blocked
    model_nav_visible = self._using_pv5_layout and not alert_visible and view not in (DrivingView.SUMMARY, DrivingView.PARKED)
    self._pv5_layout.model_nav_labels = self._pv5_model_nav.update(
      now, ui_state.started_frame, ui_state.started_time,
      visible=model_nav_visible and self._pv5_model_nav.active_model(now, ui_state.started_frame),
      preview_allowed=model_nav_visible,
    )

    if info_bar_only:
      rl.draw_rectangle_rec(rect, rl.BLACK)

    # Enable scissor mode to clip all rendering within content rectangle boundaries
    # This creates a rendering viewport that prevents graphics from drawing outside the border
    rl.begin_scissor_mode(
      int(self._content_rect.x),
      int(self._content_rect.y),
      int(self._content_rect.width),
      int(self._content_rect.height)
    )

    _t = time.monotonic() if timing.enabled else 0.0
    if view == DrivingView.PARKED:
      rl.draw_rectangle_rec(self._content_rect, SUMMARY_BG)
    elif view == DrivingView.SUMMARY:
      timing.call('summary', self._pv5_layout.draw_summary, self._content_rect, ui_state, now, self._pv5_font, self._pv5_road)
    elif view == DrivingView.DUAL_CAMERA:
      if camera:
        timing.call('camera', self._draw_dual_camera, self._content_rect, now)
      else:
        self._draw_suppressed_camera(self._content_rect)
    elif view in (DrivingView.ROAD, DrivingView.SPLIT):
      target_fps = self._pv5_layout.road_target_fps(now)
      target_fps = min(target_fps, gui_app.request_render_fps(target_fps))
      content = self._content_rect
      scene = rl.Rectangle(content.x, content.y, content.width, content.height - driving_bar_height(content))
      if view == DrivingView.SPLIT:
        left = rl.Rectangle(scene.x, scene.y, scene.width / 2, scene.height)
        if camera:
          rl.draw_rectangle_rec(left, rl.BLACK)
          timing.call('camera', self._draw_split_camera, left)
        else:
          self._draw_suppressed_camera(left)
        scene = rl.Rectangle(left.x + left.width, left.y, left.width, left.height)
      # raylib scissor state is flat. Restore the outer content clip before
      # drawing footer, menus and alerts over both halves of the view.
      rl.end_scissor_mode()
      rl.begin_scissor_mode(int(scene.x), int(scene.y), int(scene.width), int(scene.height))
      try:
        timing.call('road', self._pv5_road.render, scene, ui_state, now, False, target_fps)
      finally:
        rl.end_scissor_mode()
        rl.begin_scissor_mode(int(content.x), int(content.y), int(content.width), int(content.height))
    elif view == DrivingView.MAP:
      timing.call('map', self._draw_pv5_map, self._content_rect, now)
    elif not info_bar_only and not preview_active and self._suppress_camera_for_cluster:
      self._draw_suppressed_camera(self._content_rect)
    elif not info_bar_only:
      # Render the base camera view
      timing.call('camera', super()._render, rect)
    cam_ms = (time.monotonic() - _t) * 1000.0 if timing.enabled else 0.0

    if show_model or not self._using_pv5_layout:
      self._overlay_state.update(ui_state, self.client, self.stream_type, self._suppress_camera_for_cluster)

    if show_model:
      # Draw the model overlay only with the camera view
      _t = time.monotonic() if timing.enabled else 0.0
      timing.call('model', self.model_renderer.render, self._content_rect)
      model_ms = (time.monotonic() - _t) * 1000.0 if timing.enabled else 0.0
    if self._pv5_model_nav.preview_visible:
      content = self._content_rect
      timing.call('model_nav_input', self._pv5_model_nav.render, content, driving_bar_height(content), self._pv5_font)
    self._hud_renderer.set_driving_feedback_mode(
      large=self._suppress_camera_for_cluster and not preview_active, warning=alert_visible,
    )
    self._hud_renderer.set_clean_layout(self._pv5_layout if self._using_pv5_layout else None)
    clean_footer = driving_bar_height(self._content_rect) if self._using_pv5_layout and not self._pv5_layout.selector_pinned else 0.
    _t = time.monotonic() if timing.enabled else 0.0
    if not info_bar_only:
      content = self._content_rect
      dashboard_rect = rl.Rectangle(content.x, content.y, content.width, content.height - clean_footer) if clean_footer else content
      render_dashboard(dashboard_rect, onroad=True, alert=alert_visible)
    timing.call('hud', self._hud_renderer.render, self._content_rect)  # includes plot when enabled
    if model_nav_visible and quick_available and not self.quick_settings_visible and not self._pv5_layout.selector_pinned:
      cs = fresh_sample(sm, 'carState', ui_state.started_frame, now, .15)
      if getattr(cs, 'pv5SideObjectMask', 0):
        hint = side_observation(cs, charge_source_now_ns())
        if hint and max(cs.pv5HudBsdLeftUntil, cs.pv5HudBsdRightUntil) <= round(now * 1e9):
          self._draw_side_observation(hint[0])
    hud_ms = (time.monotonic() - _t) * 1000.0 if timing.enabled else 0.0
    _t = time.monotonic() if timing.enabled else 0.0
    if self._using_pv5_layout and not self._hud_renderer.clean_layout_visible:
      self.dismiss_quick_settings()
    if self.quick_settings_visible:
      self._quick_settings.render(self._content_rect, self._pv5_font, now)
    self.alert_renderer.footer_clearance = clean_footer
    timing.call('alert', self.alert_renderer.render, self._content_rect)
    alert_ms = (time.monotonic() - _t) * 1000.0 if timing.enabled else 0.0
    _t = time.monotonic() if timing.enabled else 0.0
    if not info_bar_only:
      if self._hud_renderer.clean_layout_visible:
        content = self._content_rect
        _, _, dm_width, dm_height = preview_rect(content.x, content.y, content.width, content.height, compact=False)
        dm_position = self._pv5_layout.driver_position(content, dm_width, dm_height)
        timing.call('driver_state', self.driver_state_renderer.draw_onroad, self._content_rect, alert_visible, dm_position)
      else:
        timing.call('driver_state', self.driver_state_renderer.draw_onroad, self._content_rect, alert_visible)
    ds_ms = (time.monotonic() - _t) * 1000.0 if timing.enabled else 0.0

    # Custom UI extension point - add custom overlays here
    # Use self._content_rect for positioning within camera bounds

    # End clipping region
    rl.end_scissor_mode()

    # Draw colored border based on driving state
    _t = time.monotonic() if timing.enabled else 0.0
    if not info_bar_only:
      timing.call('border', self._draw_border_carrot, rect)
    extras_ms = (time.monotonic() - _t) * 1000.0 if timing.enabled else 0.0

    # publish uiDebug
    msg = messaging.new_message('uiDebug', valid=True)
    ud = msg.uiDebug
    ud.drawTimeMillis = (time.monotonic() - start_draw) * 1000 if timing.enabled else 0.0
    ud.cameraTimeMillis = cam_ms
    ud.modelTimeMillis = model_ms
    ud.driverStateTimeMillis = ds_ms
    ud.hudTimeMillis = hud_ms
    ud.alertTimeMillis = alert_ms
    ud.extrasTimeMillis = extras_ms
    ud.plotMode = self._plot_mode
    ud.recording = gui_app.is_recording()
    self._pm.send('uiDebug', msg)
    timing.finish()

  def _draw_side_observation(self, mask):
    rect = self._content_rect
    scale = layout_scale(rect)
    ink = rl.Color(106, 231, 245, 255)
    y = rect.y + .5 * rect.height
    for bit, x in ((1, rect.x + 14 * scale), (2, rect.x + rect.width - 166 * scale)):
      if mask & bit:
        rl.draw_rectangle_rec(rl.Rectangle(x, y - 30 * scale, 152 * scale, 60 * scale), rl.Color(6, 30, 45, 230))
        rl.draw_rectangle_rec(rl.Rectangle(x if bit == 1 else x + 145 * scale, y - 30 * scale, 7 * scale, 60 * scale), ink)
        layout_label('옆 물체', x + 76 * scale, y, 32 * scale, self._pv5_font, ink)

  def _use_pv5_layout(self, now: float) -> bool:
    if not self._pv5_comma_device:
      return False
    frame = ui_state.started_frame
    if frame != self._identity_frame:
      self._identity_frame = frame
      self._identity_from_param = False
      self._identity_check_after = 0.
    # Start from the session-scoped Param written by card before its first
    # low-rate CarParams message. The manager clears this key at ride start.
    cp = fresh_sample(ui_state.sm, 'carParams', frame, now, 60.)
    if cp is not None:
      self._identity_from_param = not cp.notCar and cp.carFingerprint == 'KIA_PV5'
    elif now >= self._identity_check_after:
      self._identity_check_after = now + 1.
      try:
        data = ui_state.params.get('CarParams')
        cp = messaging.log_from_bytes(data, car.CarParams) if data else None
        self._identity_from_param = cp is not None and not cp.notCar and cp.carFingerprint == 'KIA_PV5'
      except Exception:
        self._identity_from_param = False
    return self._identity_from_param

  def _sync_view_resources(self, view, camera: bool, model: bool, now: float) -> None:
    if view == DrivingView.MAP:
      if self._pv5_nav is None and now >= self._map_retry_after:
        try:
          from openpilot.selfdrive.ui.onroad.pv5_navigation_view import Pv5NavigationView
          self._pv5_nav = Pv5NavigationView()
        except MAP_BACKEND_ERRORS:
          self._map_retry_after = now + MAP_RETRY_SECONDS
    else:
      self._map_retry_after = 0.
      if self._pv5_nav is not None:
        self._deactivate_pv5_map()
    if view in (DrivingView.ROAD, DrivingView.SUMMARY, DrivingView.SPLIT):
      if self._pv5_road is None:
        from openpilot.selfdrive.ui.onroad.pv5_summary_road import Pv5RoadView
        self._pv5_road = Pv5RoadView()
    elif self._pv5_road is not None:
      self._pv5_road.close()
      self._pv5_road = None

    if model:
      if self.model_renderer is None:
        self.model_renderer = ModelRenderer()
        self.model_renderer._overlay_state = self._overlay_state
        self._cached_matrix = None
    elif self._active_pv5_session and self.model_renderer is not None:
      self.model_renderer._overlay.release_during_frame()
      self.model_renderer = None
      self._cached_matrix = None
    if view == DrivingView.DUAL_CAMERA and camera:
      if not self._dual_camera_active:
        # The primary view may cache a wide subscription from the full screen.
        # Start with one owner for each stream and never show wide in the road tile.
        self._overlay_state.key = None
        self.release_camera()
        self._stream_type = ROAD_CAM
        self._dual_camera_active = True
    else:
      self._release_dual_camera()
    if camera:
      self._camera_visible = True
    elif self._active_pv5_session and self._camera_visible:
      self._overlay_state.key = None
      self.release_camera()
      self._camera_visible = False
      self._stream_type = ROAD_CAM
      self._calibration_frame = -1

  def _draw_split_camera(self, rect: rl.Rectangle) -> None:
    super()._render(rect, fit_frame=True)

  def _release_dual_camera(self) -> None:
    if self._pv5_wide_camera is not None:
      self._pv5_wide_camera.release_camera()
      self._pv5_wide_camera = None
    if self._dual_camera_active:
      self._dual_camera_active = False
      self._dual_camera_retry_after.clear()

  def _draw_wide_camera(self, rect: rl.Rectangle, now: float) -> bool:
    if self._pv5_wide_camera is None:
      self._pv5_wide_camera = CameraView("camerad", WIDE_CAM, model_daylight=True, lazy=True, manage_offroad=False)
    return self._pv5_wide_camera._render(rect, fit_frame=True, frame_time=now)

  def _draw_dual_camera(self, rect: rl.Rectangle, now: float) -> None:
    scale = layout_scale(rect)
    reserve = 150 * scale
    title_height = 56 * scale
    width = rect.width / 2
    height = rect.height - reserve - title_height
    rl.draw_rectangle_rec(rect, SUMMARY_BG)
    for i, title in enumerate(('일반각', '광각')):
      tile = rl.Rectangle(rect.x + i * width, rect.y + title_height, width, height)
      x = tile.x + width / 2
      layout_label(title, x, rect.y + title_height / 2, 32 * scale, self._pv5_font)
      rl.draw_rectangle_rec(tile, rl.BLACK)
      painted = False
      if now >= self._dual_camera_retry_after.get(i, 0.):
        try:
          painted = (super()._render(tile, fit_frame=True, frame_time=now) if i == 0
                     else self._draw_wide_camera(tile, now))
        except DUAL_CAMERA_ERRORS:
          camera = self if i == 0 else self._pv5_wide_camera
          if camera is not None:
            camera.release_camera()
          self._dual_camera_retry_after[i] = now + DUAL_CAMERA_RETRY_SECONDS
      if not painted:
        layout_label('영상 대기 중', x, tile.y + height / 2, 30 * scale, self._pv5_font)

  def _draw_suppressed_camera(self, rect: rl.Rectangle) -> None:
    rl.draw_rectangle_rec(rect, rl.BLACK)
    if self._using_pv5_layout:
      scale = layout_scale(rect)
      x, y = rect.x + rect.width / 2, rect.y + rect.height / 2
      layout_label('카메라 표시가 꺼져 있습니다', x, y, 40 * scale, self._pv5_font)
      layout_label('캐럿 웹에서 콤마 카메라 표시를 켤 수 있습니다', x, y + 58 * scale, 29 * scale, self._pv5_font)

  def _draw_pv5_map(self, rect: rl.Rectangle, now: float) -> None:
    if self._pv5_nav is not None:
      try:
        self._pv5_nav.render(rect, ui_state, now)
        return
      except MAP_BACKEND_ERRORS:
        self._map_retry_after = now + MAP_RETRY_SECONDS
        self._deactivate_pv5_map()
    rl.draw_rectangle_rec(rect, SUMMARY_BG)
    layout_label('지도 표시 준비 중', rect.x + rect.width / 2, rect.y + rect.height / 2,
                 40 * layout_scale(rect), self._pv5_font)

  def _deactivate_pv5_map(self) -> None:
    nav, self._pv5_nav = self._pv5_nav, None
    try:
      nav.deactivate()
    except MAP_BACKEND_ERRORS:
      pass

  def _release_pv5_views(self) -> None:
    self.dismiss_quick_settings()
    self._pv5_model_nav.close()
    if self._active_pv5_session:
      self._sync_view_resources(DrivingView.CAMERA, False, False, time.monotonic())
      self._active_pv5_session = self._using_pv5_layout = False
      self._pv5_layout.close_selector()
      self._hud_renderer.set_clean_layout(None)

  def hide_event(self):
    self._release_pv5_views()
    super().hide_event()

  def _offroad_transition(self):
    super()._offroad_transition()
    if not ui_state.is_onroad():
      self._release_pv5_views()

  @property
  def quick_settings_visible(self) -> bool:
    return self._quick_settings is not None and self._quick_settings.visible

  def dismiss_quick_settings(self) -> None:
    if self.quick_settings_visible or self._pv5_touch.target is not None:
      self._quick_touch_blocked = self._pv5_input_routed = True
    if self._quick_settings is not None:
      self._quick_settings.close()
    self._pv5_touch.reset()
    self._pv5_layout.cancel_press()

  def _process_mouse_events(self):
    if not self._pv5_input_routed:
      super()._process_mouse_events()

  def _nav_touch_target(self, rect, point, selector_visible):
    if not selector_visible or self._pv5_layout.selector_pinned or self._pv5_layout.model_nav_labels is None:
      return None
    if rl.check_collision_point_rec(point, nav_badge_rect(rect)):
      return TouchTarget.NAV_BADGE
    card = self._pv5_model_nav.card
    if card is not None and rl.check_collision_point_rec(point, card):
      return TouchTarget.NAV_MAP
    return None

  def _route_pv5_touch(self, rect, wheel_rect, selector_visible, now):
    from openpilot.selfdrive.ui.ui_state import device

    self._pv5_input_routed = True
    awake = self._pv5_was_awake and device.awake
    self._pv5_was_awake = device.awake
    if not awake or not self._touch_valid() or self._quick_touch_blocked or not self._quick_available:
      self.dismiss_quick_settings()
      return False, False

    wheel_tap = False
    touch = self._pv5_touch
    if touch.target is TouchTarget.WHEEL and wheel_rect is None:
      touch.reset()
    for event in gui_app.mouse_events:
      if event.slot != 0:
        continue
      point = event.pos
      if event.left_pressed:
        self._pv5_layout.cancel_press()
        touch.reset()
        if self.quick_settings_visible:
          self._quick_settings.press(rect, point)
          target = TouchTarget.PANEL
        elif not rl.check_collision_point_rec(point, self.rect):
          continue
        elif wheel_rect is not None and rl.check_collision_point_rec(point, wheel_rect):
          target = TouchTarget.WHEEL
        elif selector_visible and self._pv5_layout.press(rect, point, now):
          target = TouchTarget.LAYOUT
        else:
          target = self._nav_touch_target(rect, point, selector_visible) or TouchTarget.CANVAS
        touch.press(target, point, layout_scale(rect), event.t)
      elif touch.target is not None and event.left_released:
        target, tap, swipe = touch.release(point, event.t)
        if target is TouchTarget.PANEL:
          if tap:
            self._quick_settings.release(rect, point, now)
          else:
            self._quick_settings.cancel_press()
          if swipe < 0:
            self._quick_settings.close()
        elif target is TouchTarget.WHEEL:
          wheel_tap |= tap and rl.check_collision_point_rec(point, wheel_rect)
        elif target is TouchTarget.LAYOUT:
          if tap and selector_visible:
            self._pv5_layout.release(rect, point, now)
          else:
            self._pv5_layout.cancel_press()
        elif swipe > 0 and self._quick_available:
          if self._quick_settings is None:
            from openpilot.selfdrive.ui.onroad.pv5_quick_settings import Pv5QuickSettings
            self._quick_settings = Pv5QuickSettings(ui_state.params, self._pv5_layout)
          self._pv5_layout.close_selector()
          self._quick_settings.open(now)
        elif target in (TouchTarget.NAV_BADGE, TouchTarget.NAV_MAP):
          if tap and not self.quick_settings_visible and target is self._nav_touch_target(rect, point, selector_visible):
            if target is TouchTarget.NAV_BADGE:
              self._pv5_model_nav.toggle_preview(now)
            else:
              self._pv5_model_nav.expanded = not self._pv5_model_nav.expanded
        elif tap and self._click_callback is not None and rl.check_collision_point_rec(point, self.rect):
          self._click_callback()
      elif touch.target is not None and event.left_down:
        touch.move(point)

    return touch.target is TouchTarget.WHEEL and not touch.moved, wheel_tap

  def _handle_mouse_press(self, mouse_pos):
    self._pv5_layout.cancel_press()
    if self._hud_renderer.user_interacting():
      return
    if self._hud_renderer.layout_selector_visible and self._pv5_layout.press(self._content_rect, mouse_pos, time.monotonic()):
      return
    if self._click_callback is not None:
      self._click_callback()

  def close(self):
    if model_nav := getattr(self, '_pv5_model_nav', None):
      model_nav.close()
    if getattr(self, '_pv5_wide_camera', None) is not None:
      self._release_dual_camera()
    if getattr(self, '_pv5_nav', None) is not None:
      self._deactivate_pv5_map()
    if getattr(self, '_pv5_road', None) is not None:
      self._pv5_road.close()
      self._pv5_road = None
    if model := getattr(self, 'model_renderer', None):
      model._overlay.close()
      self.model_renderer = None
    if hud := getattr(self, '_hud_renderer', None):
      hud._overlay.close()
    if preview := getattr(self, 'driver_state_renderer', None):
      preview.close()
    super().close()

  def _handle_mouse_release(self, mouse_pos):
    if self._hud_renderer.layout_selector_visible:
      self._pv5_layout.release(self._content_rect, mouse_pos, time.monotonic())
    else:
      self._pv5_layout.cancel_press()

  def _draw_border(self, rect: rl.Rectangle):
    rl.draw_rectangle_lines_ex(rect, UI_BORDER_SIZE, rl.BLACK)
    border_roundness = 0.12
    border_color = BORDER_COLORS.get(ui_state.status, BORDER_COLORS[UIStatus.DISENGAGED])
    border_rect = rl.Rectangle(rect.x + UI_BORDER_SIZE, rect.y + UI_BORDER_SIZE,
                               rect.width - 2 * UI_BORDER_SIZE, rect.height - 2 * UI_BORDER_SIZE)
    rl.draw_rectangle_rounded_lines_ex(border_rect, border_roundness, 10, UI_BORDER_SIZE, border_color)

  def _switch_stream_if_needed(self, sm):
    if sm['selfdriveState'].experimentalMode and WIDE_CAM in self.available_streams:
      v_ego = sm['carState'].vEgo
      if v_ego < WIDE_CAM_MAX_SPEED:
        target = WIDE_CAM
      elif v_ego > ROAD_CAM_MIN_SPEED:
        target = ROAD_CAM
      else:
        # Hysteresis zone - keep current stream
        target = self.stream_type
    else:
      target = ROAD_CAM

    if self.stream_type != target:
      self.switch_stream(target)

  def _update_calibration(self):
    # Update device camera if not already set
    sm = ui_state.sm
    if not self.device_camera and sm.seen['roadCameraState'] and sm.seen['deviceState']:
      self.device_camera = DEVICE_CAMERAS[(str(sm['deviceState'].deviceType), str(sm['roadCameraState'].sensor))]

    # Check if live calibration data is available and valid
    calibration_frame = sm.recv_frame['liveCalibration']
    if calibration_frame == self._calibration_frame or not (sm.seen['liveCalibration'] and sm.valid['liveCalibration']):
      return
    self._calibration_frame = calibration_frame

    calib = sm['liveCalibration']
    if len(calib.rpyCalib) != 3 or calib.calStatus != CALIBRATED:
      return

    # Update view_from_calib matrix
    device_from_calib = rot_from_euler(calib.rpyCalib)
    self.view_from_calib = view_frame_from_device_frame @ device_from_calib

    # Update wide calibration if available
    if hasattr(calib, 'wideFromDeviceEuler') and len(calib.wideFromDeviceEuler) == 3:
      wide_from_device = rot_from_euler(calib.wideFromDeviceEuler)
      self.view_from_wide_calib = view_frame_from_device_frame @ wide_from_device @ device_from_calib

  def _draw_frame_overlay(self, dst_rect: rl.Rectangle) -> None:
    target = WIDE_CAM if self._fov_preview.wide else ROAD_CAM
    if self._fov_preview.active and self.stream_type == target and not self._switching:
      self._fov_preview.draw(self.frame, dst_rect)

  def _calc_frame_matrix(self, rect: rl.Rectangle) -> np.ndarray:
    if self._fov_preview.active:
      return super()._calc_frame_matrix(rect)
    # Check if we can use cached matrix
    cache_key = (
      ui_state.sm.recv_frame['liveCalibration'],
      self._content_rect.width,
      self._content_rect.height,
      self.stream_type
    )
    if cache_key == self._matrix_cache_key and self._cached_matrix is not None:
      return self._cached_matrix

    # Get camera configuration
    device_camera = self.device_camera or DEFAULT_DEVICE_CAMERA
    is_wide_camera = self.stream_type == WIDE_CAM
    intrinsic = device_camera.ecam.intrinsics if is_wide_camera else device_camera.fcam.intrinsics
    calibration = self.view_from_wide_calib if is_wide_camera else self.view_from_calib
    zoom = 2.0 if is_wide_camera else 1.1

    # Calculate transforms for vanishing point
    calib_transform = intrinsic @ calibration
    kep = calib_transform @ INF_POINT

    # Calculate center points and dimensions
    x, y = self._content_rect.x, self._content_rect.y
    w, h = self._content_rect.width, self._content_rect.height
    cx, cy = intrinsic[0, 2], intrinsic[1, 2]

    # Calculate max allowed offsets with margins
    margin = 5
    max_x_offset = cx * zoom - w / 2 - margin
    max_y_offset = cy * zoom - h / 2 - margin

    # Calculate and clamp offsets to prevent out-of-bounds issues
    try:
      if abs(kep[2]) > 1e-6:
        x_offset = np.clip((kep[0] / kep[2] - cx) * zoom, -max_x_offset, max_x_offset)
        y_offset = np.clip((kep[1] / kep[2] - cy) * zoom, -max_y_offset, max_y_offset)
      else:
        x_offset, y_offset = 0, 0
    except (ZeroDivisionError, OverflowError):
      x_offset, y_offset = 0, 0

    # Cache the computed transformation matrix to avoid recalculations
    self._matrix_cache_key = cache_key
    self._cached_matrix = np.array([
      [zoom * 2 * cx / w, 0, -x_offset / w * 2],
      [0, zoom * 2 * cy / h, -y_offset / h * 2],
      [0, 0, 1.0]
    ])

    video_transform = np.array([
      [zoom, 0.0, (w / 2 + x - x_offset) - (cx * zoom)],
      [0.0, zoom, (h / 2 + y - y_offset) - (cy * zoom)],
      [0.0, 0.0, 1.0]
    ])
    self.model_renderer.set_transform(video_transform @ calib_transform)

    return self._cached_matrix

  def _get_border_color(self, status: UIStatus) -> rl.Color:
    return BORDER_COLORS.get(status, BORDER_COLORS[UIStatus.DISENGAGED])


  def _draw_border_carrot(self, rect: rl.Rectangle):
    sm = ui_state.sm
    if not sm.alive["carState"]:
      self._draw_border(rect)
      return

    car_state = sm["carState"]

    x = float(rect.x)
    y = float(rect.y)
    w = float(rect.width)
    h = float(rect.height)

    mid_y = y + h / 2.0
    center_gap = 200.0
    gap_half = center_gap / 2.0

    thickness = float(UI_BORDER_SIZE)
    roundness = 0.18
    segments = 10

    # ---------- colors ----------
    if car_state.steeringPressed:
      top_color = self._get_border_color(UIStatus.OVERRIDE)
    elif ui_state.lat_active:
      top_color = self._get_border_color(UIStatus.ENGAGED)
    else:
      top_color = self._get_border_color(UIStatus.DISENGAGED)

    bottom_color = self._get_border_color(ui_state.status)

    left_blink = bool(car_state.leftBlinker)
    right_blink = bool(car_state.rightBlinker)

    # ---------- geometry ----------
    top_h = max(0.0, mid_y - gap_half - y)
    bottom_y = mid_y + gap_half
    bottom_h = max(0.0, y + h - bottom_y)

    # blinker box
    blink_w = UI_BORDER_SIZE
    blink_h = center_gap
    blink_y = mid_y - blink_h / 2.0

    left_blink_rect = rl.Rectangle(
      x,
      blink_y,
      blink_w,
      blink_h
    )
    right_blink_rect = rl.Rectangle(
      x + w - blink_w,
      blink_y,
      blink_w,
      blink_h
    )

    # ---------- top inverted U ----------
    # top horizontal
    rl.draw_rectangle(
      int(x),
      int(y),
      int(w),
      int(thickness),
      top_color
    )

    # top left vertical
    rl.draw_rectangle(
      int(x),
      int(y),
      int(thickness),
      int(top_h),
      top_color
    )

    # top right vertical
    rl.draw_rectangle(
      int(x + w - thickness),
      int(y),
      int(thickness),
      int(top_h),
      top_color
    )

    # ---------- bottom U ----------
    # bottom left vertical
    rl.draw_rectangle(
      int(x),
      int(bottom_y),
      int(thickness),
      int(bottom_h),
      bottom_color
    )

    # bottom right vertical
    rl.draw_rectangle(
      int(x + w - thickness),
      int(bottom_y),
      int(thickness),
      int(bottom_h),
      bottom_color
    )

    # bottom horizontal
    rl.draw_rectangle(
      int(x),
      int(y + h - thickness),
      int(w),
      int(thickness),
      bottom_color
    )

    # ---------- blinkers ----------
    rl.draw_rectangle_rounded(
      left_blink_rect,
      roundness,
      segments,
      rl.ORANGE if left_blink else rl.BLACK
    )
    rl.draw_rectangle_rounded_lines_ex(
      left_blink_rect,
      roundness,
      segments,
      1.0,
      top_color
    )

    rl.draw_rectangle_rounded(
      right_blink_rect,
      roundness,
      segments,
      rl.ORANGE if right_blink else rl.BLACK
    )
    rl.draw_rectangle_rounded_lines_ex(
      right_blink_rect,
      roundness,
      segments,
      1.0,
      top_color
    )

    if self._using_pv5_layout and not ui_state.show_debug_ui:
      return

    border_params = self._border_params.refresh(time.monotonic())
    # ---------- text ----------
    text_margin = 30.0
    font_size = 30.0
    line_margin = 2.0

    top = str(car_state.logCarrot)
    top_left = ""
    top_right = ""
    bottom = ""
    bottom_left = ""
    bottom_right = ""

    top_left = border_params.top_left
    try:
      if sm.alive["carParams"] and sm["carParams"].openpilotLongitudinalControl:
        top_left = border_params.top_left_op_long
    except Exception:
      pass

    try:
      top_right_parts = []

      if sm.alive["liveDelay"]:
        live_delay = sm["liveDelay"]
        top_right_parts.append(
          f"LD[{live_delay.calPerc:.0f}%,{live_delay.lateralDelay:.2f}]"
        )

      if sm.alive["liveTorqueParameters"]:
        ltp = sm["liveTorqueParameters"]
        live_valid = "ON" if ltp.liveValid else "OFF"
        top_right_parts.append(
          f"LT[{ltp.calPerc:.0f}%,{live_valid}]({ltp.latAccelFactorFiltered:.2f}/{ltp.frictionCoefficientFiltered:.2f})"
        )

      if sm.alive["liveParameters"]:
        lp = sm["liveParameters"]
        top_right_parts.append(f"SR({lp.steerRatio:.1f},{border_params.custom_sr:.1f})")

      top_right = ", ".join(top_right_parts)
    except Exception:
      print("Error accessing live debug data for top right text")
      top_right = ""

    if sm.alive["lateralPlan"]:
      lat_plan = sm["lateralPlan"]
      bottom = str(lat_plan.latDebugText)

    bottom_left = border_params.bottom_left
    bottom_right = border_params.bottom_right

    # text positions
    top_text_y = y + line_margin
    bottom_text_y = bottom_y + bottom_h - font_size - 2
    draw_text_ui_style(top, x + w / 2.0, top_text_y, font_size, rl.WHITE,
                       align="center_top", y_offset=0.0)
    draw_text_ui_style(top_left, x + text_margin, top_text_y, font_size, rl.WHITE,
                       align="left_top", y_offset=0.0)
    draw_text_ui_style(top_right, x + w - text_margin, top_text_y, font_size, rl.WHITE,
                       align="right_top", y_offset=0.0)

    draw_text_ui_style(bottom, x + w / 2.0, bottom_text_y, font_size, rl.WHITE,
                       align="center_top", y_offset=0.0)
    draw_text_ui_style(bottom_left, x + text_margin, bottom_text_y, font_size, rl.WHITE,
                       align="left_top", y_offset=0.0)
    draw_text_ui_style(bottom_right, x + w - text_margin, bottom_text_y, font_size, rl.WHITE,
                       align="right_top", y_offset=0.0)

if __name__ == "__main__":
  gui_app.init_window("OnRoad Camera View")
  road_camera_view = AugmentedRoadView(ROAD_CAM)
  gui_app.push_widget(road_camera_view)
  print("***press space to switch camera view***")
  try:
    for _ in gui_app.render():
      ui_state.update()
      if rl.is_key_released(rl.KeyboardKey.KEY_SPACE):
        if WIDE_CAM in road_camera_view.available_streams:
          stream = ROAD_CAM if road_camera_view.stream_type == WIDE_CAM else WIDE_CAM
          road_camera_view.switch_stream(stream)
  finally:
    road_camera_view.close()
