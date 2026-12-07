from __future__ import annotations

import math
import time
from dataclasses import dataclass

import pyray as rl

from cluster_display import display_speed
from cluster_lane_navigation import hud_lane_navigation, lane_direction_masks
from cluster_models import ClusterUiState, NaviLiveState, NaviSpeedInfo
from cluster_navi import fresh_carrot_navi


RIGHT = 1868
WARNING_RANGE_M = 800
POSITION_STALL_DISTANCE_M = 40
POSITION_NOISE_M = 3
CAMERA_CODES = frozenset((0, 1, 7, 8, 75, 76))
BUMP_CODE = 22


@dataclass
class NaviPositionProgress:
    """Suppress route overlays when a stationary nav fix disagrees with ego travel."""

    session_id: str = ""
    position: tuple[float, float] | None = None
    last_time: float | None = None
    travelled_m: float = 0.0
    cancelled: bool = False

    def reset(self) -> None:
        self.session_id = ""
        self.position = None
        self.last_time = None
        self.travelled_m = 0.0
        self.cancelled = False

    def stalled(self, navi: NaviLiveState, now: float, speed_kph: float | None) -> bool:
        if speed_kph is not None and self.last_time is not None and self.position is not None:
            elapsed = now - self.last_time
            if 0 < elapsed <= 0.5:
                self.travelled_m += max(0.0, speed_kph) / 3.6 * elapsed
        self.last_time = now if speed_kph is not None else None
        fix = navi.vehicle
        if (fix is not None and not fix.virtual_gps and fix.meta.received_mono_s <= now
            and abs(fix.latitude) <= 90 and abs(fix.longitude) <= 180 and (fix.latitude or fix.longitude)):
            point = fix.latitude, fix.longitude
            if self.position is None or location_motion_m(self.position, point) >= POSITION_NOISE_M:
                self.position = point
                self.travelled_m = 0.0
        return self.travelled_m >= POSITION_STALL_DISTANCE_M


def location_motion_m(a: tuple[float, float], b: tuple[float, float]) -> float:
    longitude_delta = (b[1] - a[1] + 180.0) % 360.0 - 180.0
    return 111_195.0 * math.hypot(b[0] - a[0], longitude_delta * math.cos(math.radians((a[0] + b[0]) * 0.5)))


def navigation_for_display(
    state: ClusterUiState, tracker: NaviPositionProgress, now: float, vehicle_current: bool,
) -> NaviLiveState | None:
    raw = state.navi_live
    if not state.onroad or raw is None or not raw.session_id:
        tracker.reset()
        return None
    if tracker.session_id != raw.session_id:
        tracker.reset()
        tracker.session_id = raw.session_id
    navi, _ = fresh_carrot_navi(raw, now)
    if navi is None:
        tracker.last_time = None
        return None
    status = navi.status
    if status is not None:
        tracker.cancelled = not status.guidance_active or status.off_route
    if tracker.cancelled:
        tracker.position = tracker.last_time = None
        tracker.travelled_m = 0.0
        return None
    speed = state.speed_kph if vehicle_current and math.isfinite(state.speed_kph) else None
    return None if tracker.stalled(navi, now, speed) else navi


def road_warning(speed: NaviSpeedInfo | None) -> tuple[int, int, int | None] | None:
    if speed is None:
        return None
    warnings = (
        (speed.sdi_type, speed.sdi_distance_m, speed.sdi_speed_limit_kph),
        (speed.secondary_sdi_type, speed.secondary_sdi_distance_m, speed.secondary_sdi_speed_limit_kph),
    )
    return min(
        ((code, distance, limit) for code, distance, limit in warnings
         if (code in CAMERA_CODES or code == BUMP_CODE) and distance is not None and 0 < distance <= WARNING_RANGE_M),
        key=lambda entry: entry[1], default=None,
    )


def route_progress(route) -> float | None:
    if (route is None or route.total_distance_m <= 0 or route.remaining_distance_m <= 0
        or route.remaining_distance_m > route.total_distance_m):
        return None
    return 1.0 - route.remaining_distance_m / route.total_distance_m


def _color(rgb, alpha=255):
    return rl.Color(*rgb[:3], alpha)


def _speed_text(kph, metric):
    return str(round(display_speed(kph, metric)))


def _draw_vehicle_info(renderer, state, current, theme):
    white, muted = theme.text, theme.muted
    ko = renderer.language == "ko"
    metric = renderer.is_metric
    unit = "km/h" if metric else "mph"
    display_kph = state.display_speed_kph if state.display_speed_kph is not None else state.speed_kph
    speed = _speed_text(display_kph, metric) if current and math.isfinite(display_kph) and display_kph >= 0 else "--"
    speed_size = 150 if len(speed) < 3 else 128
    renderer._draw_text(speed, 51, 105, speed_size, white)
    renderer._draw_text(unit, 63 + renderer._measure_text(speed, speed_size)[0], 157, 30, muted)

    gear = state.gear_text if current else None
    if gear in ("P", "R", "N", "D"):
        for index, candidate in enumerate("PRND"):
            renderer._draw_text(candidate, 63 + 45 * index, 230, 33, white if candidate == gear else muted, anchor="center")
    elif gear:
        renderer._draw_text(gear, 53, 230, 30, white)
    lead = min((obj for obj in state.detected_vehicles if obj.primary and 0 < obj.longitudinal_m < math.inf),
               key=lambda obj: obj.longitudinal_m, default=None) if current else None
    if lead is not None:
        lead_text = ("앞차 " if ko else "Lead ") + renderer._format_navi_distance(lead.longitudinal_m)
        if lead.absolute_speed_kph is not None and 0 <= lead.absolute_speed_kph < math.inf:
            lead_text += f" · {_speed_text(lead.absolute_speed_kph, metric)} {unit}"
        renderer._draw_text(renderer._ellipsize_text(lead_text, 27, 289), 246, 232, 27, muted)

    if not current:
        return
    if state.lfa_active is not None:
        renderer._draw_text("조향 보조" if ko else "Steer assist", 53, 302, 26,
                            (72, 143, 255) if state.lfa_active else muted)
    if renderer._cruise_set_visible(state):
        renderer._draw_text(f"SET {renderer._cruise_set_speed_text(state)}", 202, 302, 26,
                            white if state.cruise_display_state != "paused" else muted)
    pressures = (state.tpms.fl, state.tpms.fr, state.tpms.rl, state.tpms.rr)
    if any(pressure is not None for pressure in pressures):
        for tire, pressure in enumerate(pressures):
            x = 117 + 34 * (tire % 2)
            center_y = 382 + 51 * (tire // 2)
            known = pressure is not None and math.isfinite(pressure) and pressure > 0
            low = known and pressure < 31.0
            color = (255, 91, 91) if low else white if known else muted
            renderer._rounded_rect(x, center_y - 18, 18, 36, 10, theme.faint)
            if known:
                renderer._rounded_rect(x, center_y + 11, 18, 7, 5, (255, 91, 91) if low else (45, 201, 91))
            renderer._draw_text(str(round(pressure)) if known else "--", 87 + 113 * (tire % 2),
                                center_y, 28, color, anchor="center")
        renderer._draw_text("psi", 230, 433, 18, muted)


def _draw_lane_strip(renderer, lane, theme):
    distance = renderer._format_navi_distance(lane.distance_m)
    distance_width = renderer._measure_text(distance, 29)[0]
    lane_width = min(50.0, (506 - distance_width - 44) / lane.count)
    width = lane.count * lane_width + distance_width + 44
    left = RIGHT - width
    renderer._rounded_rect(left, 17, width, 88, 88, (*theme.panel_bg, 248), theme.faint, 2)

    for index, (directions, recommended) in enumerate(zip(lane.turn_info, lane.available, strict=True)):
        cx = left + 16 + (index + 0.5) * lane_width
        shown, highlight = lane_direction_masks(directions, recommended)
        tile_width = lane_width - 5
        renderer._rounded_rect(cx - tile_width / 2, 29, tile_width, 64, tile_width,
                               (39, 102, 231) if highlight else theme.faint)
        scale = min(1.18, tile_width / 32)
        renderer._draw_hud_lane_arrows(shown & ~highlight, cx, 62, scale, theme.muted, rounded_uturn=True)
        renderer._draw_hud_lane_arrows(highlight, cx, 62, scale, (250, 252, 255), rounded_uturn=True)
    renderer._draw_text(distance, RIGHT - 23, 62, 29, theme.text, anchor="right")


def _draw_warning_chip(renderer, warning, ego_kph, theme):
    ko = renderer.language == "ko"
    code, distance, limit = warning
    bump = code == BUMP_CODE
    over_limit = limit is not None and limit > 0 and ego_kph is not None and ego_kph > limit
    color = (255, 89, 91) if over_limit else (255, 171, 47)
    title = ("방지턱" if ko else "Speed bump") if bump else ("과속 카메라" if ko else "Speed camera")
    if limit is not None and limit > 0:
        title += f' {_speed_text(limit, renderer.is_metric)} {"km/h" if renderer.is_metric else "mph"}'
    title += " · " + renderer._format_navi_distance(distance)
    size = 25
    width = min(494, renderer._measure_text(title, size)[0] + 57)
    left = RIGHT - width
    renderer._rounded_rect(left, 132, width, 45, 45, (*theme.panel_bg, 245), color, 1.5)
    gauge_width = int((width - 36) * distance / WARNING_RANGE_M)
    if gauge_width:
        renderer._rounded_rect(left + 18, 172, gauge_width, 3, 2, color)
    if bump:
        renderer._draw_navi_round_line(rl.Vector2(left + 13, 159), rl.Vector2(left + 22, 151), 2.5, color)
        renderer._draw_navi_round_line(rl.Vector2(left + 22, 151), rl.Vector2(left + 31, 159), 2.5, color)
    else:
        rl.draw_rectangle_lines(round(left + 13), 147, 20, 15, _color(color))
        rl.draw_rectangle(round(left + 19), 145, 7, 2, _color(color))
        rl.draw_circle_lines(round(left + 23), 154, 4, _color(color))
    renderer._draw_text(renderer._ellipsize_text(title, size, width - 53), left + 42, 154, size, color)


def _draw_signal_arrow(renderer, x, y, color, *, right):
    direction = 1 if right else -1
    tip = rl.Vector2(x + direction * 8, y)
    renderer._draw_navi_round_line(rl.Vector2(x - direction * 8, y), tip, 2.5, color)
    for dy in (-5, 5):
        renderer._draw_navi_round_line(rl.Vector2(x + direction * 2, y + dy), tip, 2.5, color)


def _draw_traffic_lights(renderer, traffic, signal_lights, model_traffic, now, theme):
    left_signal, right_signal = signal_lights
    if traffic is None and not (left_signal or right_signal or model_traffic):
        return
    renderer._rounded_rect(466, 16, 478, 51, 51, (*theme.panel_bg, 243), theme.faint, 2)
    model_rgb = {1: (255, 68, 70), 2: (72, 222, 123)}.get(model_traffic)
    if model_rgb:
        rl.draw_circle_v(rl.Vector2(494, 42), 10, _color(model_rgb))
    elif model_traffic == 3:
        _draw_signal_arrow(renderer, 494, 42, (72, 222, 123), right=False)
    _draw_signal_arrow(renderer, 530, 42, (69, 221, 132) if left_signal else theme.faint, right=False)
    _draw_signal_arrow(renderer, 912, 42, (69, 221, 132) if right_signal else theme.faint, right=True)
    if traffic is None:
        return
    elapsed = max(0, int(now - traffic.meta.received_mono_s))
    cells = []
    for name in ("red", "left", "straight", "right", "uturn"):
        flag = getattr(traffic, f"{name}_on")
        seconds = getattr(traffic, f"{name}_s")
        if flag is not None or seconds is not None:
            remaining = max(0, seconds - elapsed) if seconds else None
            active = remaining != 0 and renderer._navi_signal_active(traffic, name, remaining)
            cells.append((name, active, remaining))

    red, green = (255, 68, 70), (72, 222, 123)
    for index, (name, active, _) in enumerate(cells):
        x = 565 + 31 * index
        if name in ("red", "straight"):
            color = (red if name == "red" else green) if active else theme.faint
            rl.draw_circle_v(rl.Vector2(x, 42), 10, _color(color))
        elif name == "uturn":
            renderer._draw_nav_drive_uturn(x, 42, 0.85, green if active else theme.faint)
        else:
            _draw_signal_arrow(renderer, x, 42, green if active else theme.faint, right=name == "right")
    active_countdown = next(((remaining, name) for name, active, remaining in cells
                             if active and remaining is not None), None)
    x = 566 + 31 * len(cells)
    if active_countdown is not None:
        remaining, name = active_countdown
        countdown = f'{remaining}{"초" if renderer.language == "ko" else "s"}'
        renderer._draw_text(countdown, x, 42, 24, red if name == "red" else green)
        x += renderer._measure_text(countdown, 24)[0] + 12
    if traffic.distance_m is not None and traffic.distance_m > 0:
        distance = renderer._format_navi_distance(traffic.distance_m)
        caption = ("신호등 " if renderer.language == "ko" else "Signal ") + distance
        renderer._draw_text(renderer._ellipsize_text(caption, 19, 887 - x), x, 42, 19, theme.muted)


def _draw_route_progress(renderer, progress, theme, segments=()):
    if progress is None:
        return
    x, top, bottom = 1904, 21, 459

    def position(fraction):
        return round(bottom - fraction * (bottom - top))

    marker_y = position(progress)
    renderer._rounded_rect(x - 4, top, 8, bottom - top, 8, theme.faint)
    colors = (theme.faint, (36, 207, 95), (255, 171, 47), (250, 72, 76))
    if segments:
        for i, (start, level) in enumerate(segments):
            end = segments[i + 1][0] if i + 1 < len(segments) else 1.0
            lower, upper = position(max(start, progress)), position(end)
            if lower > upper:
                rl.draw_rectangle(x - 4, upper, 8, lower - upper, _color(colors[level]))
    elif marker_y > top:
        renderer._rounded_rect(x - 4, top, 8, marker_y - top, 8, (65, 136, 248))
    rl.draw_circle_v(rl.Vector2(x, marker_y), 11, _color((65, 136, 248)))
    rl.draw_circle_v(rl.Vector2(x, marker_y), 8, rl.WHITE)


def _clock(epoch, korean):
    clock = time.localtime(epoch)
    if korean:
        return f'{"오전" if clock.tm_hour < 12 else "오후"} {clock.tm_hour % 12 or 12}:{clock.tm_min:02d}'
    return time.strftime("%H:%M", clock)


def draw_nav_drive(renderer, state, signal_lights, vehicle_current):
    theme = renderer._current_theme()
    now = time.monotonic()
    epoch = time.time()
    navi = navigation_for_display(state, renderer._nav_drive_position, now, vehicle_current)
    _draw_vehicle_info(renderer, state, vehicle_current, theme)
    traffic = navi.traffic_light if navi is not None else None
    model_traffic = state.traffic_state if vehicle_current else 0
    _draw_traffic_lights(renderer, traffic, signal_lights if vehicle_current else (False, False), model_traffic, now, theme)

    limit_kph = state.speed_limit_kph
    if state.speed_limit_source == "n":
        limit_kph = navi.speed.road_limit_kph if navi is not None and navi.speed is not None else None
    if vehicle_current and limit_kph is not None and limit_kph > 0:
        center = rl.Vector2(1249, 230)
        rl.draw_circle_v(center, 65, _color((233, 33, 49)))
        rl.draw_circle_v(center, 52, rl.WHITE)
        renderer._draw_text(_speed_text(limit_kph, renderer.is_metric), 1249, 230,
                            44, (18, 19, 22), anchor="center")

    ko = renderer.language == "ko"
    renderer._draw_text(_clock(epoch, ko), RIGHT, 428, 49, theme.muted, anchor="right")
    if navi is None:
        return
    lane = hud_lane_navigation(navi, now)
    if lane is not None:
        _draw_lane_strip(renderer, lane, theme)
    warning = road_warning(navi.speed)
    if warning is not None:
        _draw_warning_chip(renderer, warning, state.speed_kph if vehicle_current else None, theme)
    guidance = navi.current
    if guidance is not None and guidance.distance_m >= 0:
        distance = renderer._format_navi_distance(guidance.distance_m)
        has_icon = renderer._draw_nav_drive_turn(guidance.turn_type, RIGHT - 22, 232, theme.text)
        renderer._draw_text(distance, RIGHT - 68 if has_icon else RIGHT, 232, 58, theme.text, anchor="right")
        detail = " · ".join(dict.fromkeys(value for value in (guidance.main_text, guidance.road_name) if value))
        renderer._draw_text(renderer._ellipsize_text(detail, 26, 488), RIGHT, 284, 26, theme.muted, anchor="right")
    route = navi.route
    status = navi.status
    route_visible = status is None or status.route_present
    if route is not None and route_visible and route.remaining_distance_m > 0 and route.remaining_time_s > 0:
        elapsed = max(0, now - route.meta.received_mono_s)
        if elapsed < route.remaining_time_s:
            eta = _clock(epoch + route.remaining_time_s - elapsed, ko)
            renderer._draw_text(eta + " 도착" if ko else "ETA " + eta, RIGHT, 330, 31, theme.muted, anchor="right")
    traffic_progress = getattr(state, "nav_drive_traffic", None)
    if status is not None and status.guidance_active and status.route_present and traffic_progress is not None:
        progress, segments = traffic_progress
        _draw_route_progress(renderer, progress, theme, segments)
    elif route_visible:
        _draw_route_progress(renderer, route_progress(route), theme)
