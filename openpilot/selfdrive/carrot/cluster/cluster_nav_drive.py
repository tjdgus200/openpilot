from __future__ import annotations

import math
import time
from dataclasses import dataclass

import pyray as rl

from cluster_display import display_speed
from cluster_lane_navigation import hud_lane_navigation, lane_direction_masks
from cluster_models import ClusterUiState, NaviLiveState, NaviSpeedInfo
from cluster_navi import fresh_carrot_navi, fresh_hud_traffic_light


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


def _display_lead(state):
    vehicles = state.hud_track_vehicles if state.hud_track_vehicles is not None else state.detected_vehicles
    return min((obj for obj in vehicles if (obj.followed or obj.primary) and 0 < obj.longitudinal_m < math.inf),
               key=lambda obj: (not obj.followed, obj.label != "L1", obj.longitudinal_m), default=None)


def _draw_vehicle_info(renderer, state, current, theme):
    white, muted = theme.text, theme.muted
    ko = renderer.language == "ko"
    metric = renderer.is_metric
    unit = "km/h" if metric else "mph"
    display_kph = state.display_speed_kph if state.display_speed_kph is not None else state.speed_kph
    if not current:
        display_kph = getattr(renderer, "_held_speed_kph", None)
    speed = _speed_text(display_kph, metric) if display_kph is not None and math.isfinite(display_kph) and display_kph >= 0 else "--"
    speed_size = 150 if len(speed) < 3 else 128
    renderer._draw_text(speed, 51, 105, speed_size, white)
    renderer._draw_text(unit, 63 + renderer._measure_text(speed, speed_size)[0], 157, 30, muted)

    gear = state.gear_text if current else None
    if gear in ("P", "R", "N", "D"):
        for index, candidate in enumerate("PRND"):
            renderer._draw_text(candidate, 63 + 45 * index, 230, 33, white if candidate == gear else muted, anchor="center")
    elif gear:
        renderer._draw_text(gear, 53, 230, 30, white)
    lead = _display_lead(state) if current else None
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
    draw_tire_pressures(renderer, state.tpms, theme, x=87, y=382, is_pv5=getattr(state, "is_real_pv5", False))


# Display bands for the PV5's 42 psi cold placard, allowing for pressure rise in use.
# The existing raw low-pressure threshold stays red. These are HUD colors only.
PV5_TIRE_WHITE = (255, 255, 255)
PV5_TIRE_AMBER = (255, 171, 47)
PV5_TIRE_RED = (255, 91, 91)


def pv5_tire_reading(psi, unknown_color):
    if psi is None or not math.isfinite(psi) or psi <= 0:
        return "--", unknown_color
    shown = round(psi)
    if psi < 31:
        return str(shown), PV5_TIRE_RED
    return str(shown), PV5_TIRE_WHITE if 40 <= shown <= 48 else PV5_TIRE_AMBER


def draw_tire_pressures(renderer, tpms, theme, *, x, y, scale=1.0, is_pv5=False):
    pressures = (tpms.fl, tpms.fr, tpms.rl, tpms.rr)
    if not any(pressure is not None and math.isfinite(pressure) and pressure > 0 for pressure in pressures):
        return
    for tire, pressure in enumerate(pressures):
        column = tire % 2
        bar_x = x + (30 + 34 * column) * scale
        center_y = y + 51 * (tire // 2) * scale
        known = pressure is not None and math.isfinite(pressure) and pressure > 0
        low = known and pressure < 31.0
        color = (255, 91, 91) if low else theme.text if known else theme.muted
        text = str(round(pressure)) if known else "--"
        if is_pv5:
            text, color = pv5_tire_reading(pressure, theme.muted)
        renderer._rounded_rect(bar_x, center_y - 18 * scale, 18 * scale, 36 * scale, 10 * scale, theme.faint)
        if known:
            indicator = (255, 91, 91) if low else (45, 201, 91)
            if is_pv5 and color != PV5_TIRE_WHITE:
                indicator = color
            renderer._rounded_rect(bar_x, center_y + 11 * scale, 18 * scale, 7 * scale, 5 * scale, indicator)
        text_x = x + 113 * column * scale
        if is_pv5 and known and not theme.is_dark:
            renderer._draw_text_with_stroke(text, text_x, center_y, 28 * scale, color, (0, 0, 0), 1, anchor="center")
        else:
            renderer._draw_text(text, text_x, center_y, 28 * scale, color, anchor="center")
    renderer._draw_text("psi", x + 143 * scale, y + 51 * scale, 18 * scale, theme.muted)


def _draw_lane_strip(renderer, lane):
    distance = renderer._format_navi_distance(lane.distance_m)
    distance_width = renderer._measure_text(distance, 29)[0]
    lane_width = min(50.0, (506 - distance_width - 44) / lane.count)
    width = lane.count * lane_width + distance_width + 44
    left = RIGHT - width
    renderer._draw_hud_lane_card(left, 17, width, 88)

    for index, (directions, recommended) in enumerate(zip(lane.turn_info, lane.available, strict=True)):
        cx = left + 16 + (index + 0.5) * lane_width
        shown, highlight = lane_direction_masks(directions, recommended)
        renderer._draw_hud_lane_chip(shown, highlight, cx, 62, lane_width - 5, 58.0)
        if index + 1 < lane.count:
            renderer._draw_hud_lane_divider(cx + lane_width * 0.5, 62)
    renderer._draw_hud_lane_divider(left + 20 + lane.count * lane_width, 62)
    renderer._draw_text(distance, RIGHT - 23, 62, 29, (246, 249, 255), anchor="right")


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


def traffic_signal_cells(traffic, now):
    if traffic is None or traffic.meta is None:
        return ()
    elapsed = max(0, int(now - traffic.meta.received_mono_s))
    cells = []
    for name in ("red", "left", "straight", "right", "uturn"):
        flag = getattr(traffic, f"{name}_on")
        seconds = getattr(traffic, f"{name}_s")
        if flag is not None or seconds is not None:
            remaining = max(0, seconds - elapsed) if seconds and seconds > 0 else None
            active = remaining != 0 and (flag if flag is not None else remaining is not None)
            cells.append((name, active, remaining))
    return tuple(cells)


def _draw_traffic_lamp(renderer, name, active, x, y, theme):
    red, green = (255, 68, 70), (72, 222, 123)
    color = (red if name == "red" else green) if active else theme.faint
    if name in ("red", "straight"):
        rl.draw_circle_v(rl.Vector2(x, y), 10, _color(color))
    elif name == "uturn":
        renderer._draw_nav_drive_uturn(x, y, 0.85, color)
    else:
        _draw_signal_arrow(renderer, x, y, color, right=name == "right")


def _draw_traffic_details(renderer, traffic, cells, x, y, right, text_size, theme):
    active_countdown = next(((remaining, name) for name, active, remaining in cells
                             if active and remaining is not None), None)
    if active_countdown is not None:
        remaining, name = active_countdown
        countdown = f'{remaining}{"초" if renderer.language == "ko" else "s"}'
        renderer._draw_text(countdown, x, y, text_size, (255, 68, 70) if name == "red" else (72, 222, 123))
        x += renderer._measure_text(countdown, text_size)[0] + 12
    if traffic.distance_m is not None and traffic.distance_m > 0:
        distance = renderer._format_navi_distance(traffic.distance_m)
        caption = ("신호등 " if renderer.language == "ko" else "Signal ") + distance
        caption_size = min(19, text_size)
        renderer._draw_text(renderer._ellipsize_text(caption, caption_size, right - x),
                            x, y, caption_size, theme.muted)


def _draw_traffic_lights(renderer, traffic, signal_lights, model_traffic, now, theme):
    left_signal, right_signal = signal_lights
    if traffic is None and not (left_signal or right_signal or model_traffic):
        return
    renderer._rounded_rect(466, 16, 478, 51, 51, (*theme.panel_bg, 243), theme.faint, 2)
    if model_traffic in (1, 2, 3):
        _draw_traffic_lamp(renderer, ("red", "straight", "left")[model_traffic - 1], True, 494, 42, theme)
    _draw_signal_arrow(renderer, 530, 42, (69, 221, 132) if left_signal else theme.faint, right=False)
    _draw_signal_arrow(renderer, 912, 42, (69, 221, 132) if right_signal else theme.faint, right=True)
    if traffic is None:
        return
    cells = traffic_signal_cells(traffic, now)
    for index, (name, active, _) in enumerate(cells):
        _draw_traffic_lamp(renderer, name, active, 565 + 31 * index, 42, theme)
    _draw_traffic_details(renderer, traffic, cells, 566 + 31 * len(cells), 42, 887, 24, theme)


def draw_battery_traffic_lights(renderer, navi, now):
    traffic = fresh_hud_traffic_light(navi, now)
    cells = traffic_signal_cells(traffic, now)
    theme = renderer._current_theme()
    left, top, center_y = 92, 120, 145
    if any(active for _, active, _ in cells):
        renderer._rounded_rect(left, top, 332, 51, 51, (*theme.panel_bg, 243), theme.faint, 2)
        for index, (name, active, _) in enumerate(cells):
            _draw_traffic_lamp(renderer, name, active, left + 26 + 28 * index, center_y, theme)
        _draw_traffic_details(renderer, traffic, cells, left + 28 + 28 * len(cells), center_y, left + 316, 22, theme)
        return

    from openpilot.selfdrive.carrot.signal_display import display_requested, signal_display_status

    if display_requested():
        color, held, online = signal_display_status()
        if online and not held and color in (1, 2):
            renderer._rounded_rect(left, top, 132, 51, 51, (*theme.panel_bg, 243), theme.faint, 2)
            _draw_traffic_lamp(renderer, "red" if color == 1 else "straight", True, left + 26, center_y, theme)
            renderer._draw_text("카메라" if renderer.language == "ko" else "Camera", left + 47, center_y, 19, theme.muted)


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


def _draw_turn_guidance(renderer, distance_m, turn_type, detail, theme):
    distance = renderer._format_navi_distance(distance_m)
    has_icon = renderer._draw_nav_drive_turn(turn_type, RIGHT - 22, 232, theme.text)
    renderer._draw_text(distance, RIGHT - 68 if has_icon else RIGHT, 232, 58, theme.text, anchor="right")
    renderer._draw_text(renderer._ellipsize_text(detail, 26, 488), RIGHT, 284, 26, theme.muted, anchor="right")


def draw_nav_drive(renderer, state, signal_lights, vehicle_current):
    theme = renderer._current_theme()
    now = time.monotonic()
    epoch = time.time()
    turn = state.vehicle_navi_turn if vehicle_current else None
    navi = navigation_for_display(state, renderer._nav_drive_position, now, vehicle_current)
    speed_info = navi.speed if navi is not None else None
    if state.is_real_pv5:
        # SDI is independent of the phone's destination, turn list and route geometry.
        phone = state.navi_live if vehicle_current and state.onroad and state.external_nav_active else None
        speed_info = phone.speed if phone is not None else None
        if (speed_info is not None and (not 0 <= now - speed_info.meta.received_mono_s < 3.
                                        or (phone.vehicle is not None and phone.vehicle.virtual_gps))):
            speed_info = None
    if turn is not None:
        navi = None
    _draw_vehicle_info(renderer, state, vehicle_current, theme)
    traffic = navi.traffic_light if navi is not None else None
    model_traffic = state.traffic_state if vehicle_current else 0
    _draw_traffic_lights(renderer, traffic, signal_lights if vehicle_current else (False, False), model_traffic, now, theme)

    limit_kph = state.speed_limit_kph
    if state.is_real_pv5:
        limit_kph = state.posted_speed_limit_kph
    elif state.speed_limit_source == "n":
        limit_kph = speed_info.road_limit_kph if speed_info is not None else None
    if vehicle_current and limit_kph is not None and limit_kph > 0:
        center = rl.Vector2(1249, 230)
        rl.draw_circle_v(center, 65, _color((233, 33, 49)))
        rl.draw_circle_v(center, 52, rl.WHITE)
        renderer._draw_text(_speed_text(limit_kph, renderer.is_metric), 1249, 230,
                            44, (18, 19, 22), anchor="center")

    ko = renderer.language == "ko"
    renderer._draw_text(_clock(epoch, ko), RIGHT, 428, 49, theme.muted, anchor="right")
    warning = road_warning(speed_info)
    fallback = state.road_warning_fallback if vehicle_current and state.is_real_pv5 else None
    if fallback is not None and fallback[1] <= WARNING_RANGE_M and (warning is None or fallback[1] < warning[1]):
        warning = fallback
    if warning is not None:
        _draw_warning_chip(renderer, warning, state.speed_kph if vehicle_current else None, theme)
    if navi is None:
        if turn is not None:
            _draw_turn_guidance(renderer, turn.distance_m, turn.turn_type, turn.main_text, theme)
        return
    lane = hud_lane_navigation(navi, now)
    if lane is not None:
        _draw_lane_strip(renderer, lane)
    guidance = navi.current
    if guidance is not None and guidance.distance_m >= 0:
        detail = " · ".join(dict.fromkeys(value for value in (guidance.main_text, guidance.road_name) if value))
        _draw_turn_guidance(renderer, guidance.distance_m, guidance.turn_type, detail, theme)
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
