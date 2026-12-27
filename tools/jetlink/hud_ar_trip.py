"""PV5 onroad Park recap. No independent poll, trip counter or battery estimate."""
import time

from cluster_battery import PV5_CAN_SOC_FIELD, finite_number, valid_value
from cluster_display import display_speed, speed_unit
from cluster_renderer import rl, rl_color

TEXT = (240, 247, 255)
SOFT = (167, 191, 218)
BLUE = (115, 195, 255)
MINT = (90, 232, 195)
AMBER = (255, 196, 111)
CARD = (22, 42, 71)
EDGE = (43, 67, 96)


def eligible(state, fresh, offroad, charging):
  speed = getattr(state, 'speed_kph', None)
  return (fresh and not offroad and charging is None and getattr(state, 'is_real_pv5', False)
          and state.onroad and getattr(state, 'pv5_hud_gear', None) == 'P' and state.gear_text == 'P'
          and finite_number(speed) and 0 <= speed <= .1 and getattr(getattr(state, 'alert', None), 'status', None) != 2)


def net_soc(points):
  # A signed percentage-point change over observed driving samples. Do not
  # multiply by a nominal capacity or mix a held/charging value into this delta.
  if len(points) < 2:
    return None
  (start, initial), (end, last) = points[0], points[-1]
  if (finite_number(start) and finite_number(end) and end > start and
      valid_value(PV5_CAN_SOC_FIELD, initial) and valid_value(PV5_CAN_SOC_FIELD, last)):
    return round(initial - last, 1)
  return None


def _graph(ui, points, ko):
  text = ui._draw_text
  x, y, w, h = 625, 207, 501, 146
  if net_soc(points) is None:
    text('주행 중 잔량 기록 부족' if ko else 'Not enough SOC samples', x+w/2, y+h/2, 26, SOFT, anchor='center')
    return
  first, last = points[0], points[-1]
  samples = [v for _, v in points if v is not None]
  # Use the observed range, with at least one percentage point of headroom.
  high, low = max(samples) + .5, min(samples) - .5
  for i in range(4):
    gy = round(y+i*h/3)
    rl.draw_rectangle(x, gy, w, 1, rl_color(EDGE))
  previous = None
  for stamp, soc in points:
    if soc is None:
      previous = None
      continue
    xx = x + w * (stamp-first[0]) / (last[0]-first[0])
    yy = y + h * (high-soc) / (high-low)
    current = rl.Vector2(xx, yy)
    if previous is not None:
      rl.draw_line_ex(previous, current, 4., rl_color(MINT))
    else:
      rl.draw_circle_v(current, 4., rl_color(MINT))
    previous = current
  for xt, val in ((x, first[1]), (x+w, last[1])):
    yt = y + h * (high-val) / (high-low)
    rl.draw_circle_v(rl.Vector2(xt, yt), 7., rl_color(MINT))
    rl.draw_circle_v(rl.Vector2(xt, yt), 3., rl_color(CARD))
  text(('시작  ' if ko else 'First  ') + f'{first[1]:.1f}%', x, 396, 24, SOFT)
  text(('마지막  ' if ko else 'Last  ') + f'{last[1]:.1f}%', x+w, 396, 24, MINT, anchor='right')


def draw_summary(ui, state, battery):
  ko = ui.language == 'ko'
  text = ui._draw_text
  box = ui._rounded_rect
  def fit(label, x, y, size, width, color, anchor='left'):
    scale = min(1., width / max(1., ui._measure_text(label, size)[0]))
    text(label, x, y, size*scale, color, anchor=anchor)

  rl.draw_rectangle_gradient_v(0, 0, 1920, 480, rl_color((7, 16, 36)), rl_color((10, 32, 52)))
  box(72, 48, 48, 46, 18, (43, 97, 171))
  text('P', 96, 71, 34, TEXT, anchor='center')
  text('주행 요약' if ko else 'Trip summary', 140, 70, 38, TEXT)
  text(time.strftime('%H:%M'), 1848, 70, 35, TEXT, anchor='right')
  report = state.trip_report
  has_trip = report is not None and finite_number(report.moving_time_s) and report.moving_time_s > 0
  points = report.soc_history if report is not None else ()
  delta = net_soc(points)
  soc = battery.value(PV5_CAN_SOC_FIELD)
  valid_soc = valid_value(PV5_CAN_SOC_FIELD, soc)
  cold, hot = battery.value('min_temp_c'), battery.value('max_temp_c')
  # Values are sampled by the existing speed integrator, not an odometer.
  text('이번 주행 거리' if ko else 'Trip distance', 76, 151, 27, SOFT)
  distance = ui._trip_distance_text(report.distance_m) if has_trip else '--'
  fit(distance, 72, 226, 85, 474, TEXT)
  rl.draw_rectangle(76, 290, 460, 2, rl_color(EDGE))
  text('이동 시간' if ko else 'Moving time', 76, 332, 23, SOFT)
  text('평균 속도' if ko else 'Avg speed', 330, 332, 23, SOFT)
  duration = ui._trip_format_time(report.moving_time_s) if has_trip else '--'
  avg = f'{display_speed(report.average_speed_kph, ui.is_metric):.1f} {speed_unit(ui.is_metric)}' if has_trip else '--'
  fit(duration, 76, 390, 40, 235, BLUE)
  fit(avg, 330, 390, 37, 218, TEXT)

  box(582, 117, 586, 322, 40, CARD, EDGE)
  text('주행 중 배터리 잔량' if ko else 'Battery during drive', 617, 159, 28, TEXT)
  text('SOC', 1130, 159, 21, MINT, anchor='right')
  _graph(ui, points, ko)

  def tile(x, y, title, value, color, level=None):
    box(x, y, 316, 153, 38, CARD, EDGE)
    text(title, x+24, y+34, 24, SOFT)
    fit(value, x+24, y+88, 46, 268, color if value != '--' else SOFT)
    if level is not None:
      box(x+24, y+129, 268, 7, 7, (55, 78, 106))
      if level > 0:
        box(x+24, y+129, 268*min(1., level), 7, 7, color)

  used = '--' if delta is None else f'{abs(delta):.1f}%p'
  title = ('잔량 순증가' if ko else 'Net SOC gain') if delta is not None and delta < 0 else ('잔량 순사용' if ko else 'Net SOC used')
  tile(1200, 117, title, used, BLUE)
  tile(1532, 117, '현재 배터리' if ko else 'Battery now',
       f'{soc:.1f}%' if valid_soc else '--', MINT, soc/100 if valid_soc else None)
  temps = f'{cold:.0f} – {hot:.0f}°C' if finite_number(cold) and finite_number(hot) and cold <= hot else '--'
  tile(1200, 286, '배터리 최저·최고' if ko else 'Battery min · max', temps, TEXT)
  counts = f'{report.hard_brake_count}  ·  {report.hard_corner_count}' if has_trip else '--'
  tile(1532, 286, '급제동 · 급커브' if ko else 'Hard brakes · turns', counts, AMBER)
