"""PV5 battery telemetry drawing for the AR camera view."""

from cluster_battery import (
  CAN_MODULE_TEMPS_MAX_AGE_S,
  DRIVE_TEMP_FIELD,
  PV5_CAN_SOC_FIELD,
  BatteryPanelData,
  battery_temperature_color,
  field_max_age_s,
  finite_number,
  format_pack_power_kw,
  format_soc_percent,
  valid_value,
)
from cluster_display import CLUSTER_LANGUAGE_KO


PANEL_FILL = (8, 14, 22, 224)
PANEL_OUTLINE = (214, 230, 250, 45)
LABEL = (204, 218, 232)
VALUE = (255, 255, 255)
UNKNOWN = (155, 160, 165)
REGEN = (80, 235, 140)


def _sample(battery, name, max_age):
  if battery is not None:
    for field, value, age in battery.fields:
      if field == name and finite_number(age) and 0 <= age <= max_age and valid_value(name, value):
        return value
  return None


def _temperature(value):
  return '--' if value is None else f'{value:.0f}°C'


def _draw_expanded_pair(renderer, left, right, gap):
  left_text, left_y, left_size, left_color = left
  right_text, right_y, right_size, right_color = right
  left_width, _ = renderer._measure_text(left_text, left_size)
  right_width, _ = renderer._measure_text(right_text, right_size)
  text_width = left_width + right_width
  if text_width + gap > 456:
    scale = (444 - gap) / text_width
    left_size *= scale
    right_size *= scale
    left_width, _ = renderer._measure_text(left_text, left_size)
    right_width, _ = renderer._measure_text(right_text, right_size)
  x = 1632 - (left_width + gap + right_width) / 2
  renderer._draw_text(left_text, x, left_y, left_size, left_color, anchor='left')
  renderer._draw_text(right_text, x + left_width + gap, right_y, right_size, right_color, anchor='left')


def draw_ev(renderer, battery: BatteryPanelData | None, current: bool, inset: int = 0, *, expanded: bool = False) -> None:
  """Draw in design coordinates using the current, pre-hold HUD battery panel."""
  if not current or (battery is not None and battery.status == 'held'):
    battery = None

  minimum = _sample(battery, 'min_temp_c', CAN_MODULE_TEMPS_MAX_AGE_S)
  maximum = _sample(battery, 'max_temp_c', CAN_MODULE_TEMPS_MAX_AGE_S)
  if minimum is not None and maximum is not None and minimum > maximum:
    minimum = maximum = None
  drive = _sample(battery, DRIVE_TEMP_FIELD, field_max_age_s(DRIVE_TEMP_FIELD))
  soc = _sample(battery, PV5_CAN_SOC_FIELD, field_max_age_s(PV5_CAN_SOC_FIELD))
  power = _sample(battery, 'can_pack_power_kw', field_max_age_s('can_pack_power_kw'))

  power_text = format_pack_power_kw(power)
  if power is not None and power > 0 and power_text != '0':
    power_text = f'+{power_text}'
  regenerating = power is not None and power_text.startswith('-')
  power_color = UNKNOWN if power is None else REGEN if regenerating else VALUE
  korean = renderer.language == CLUSTER_LANGUAGE_KO
  if power_text.startswith('+'):
    power_label = '소비 전력' if korean else 'Power draw'
  elif regenerating:
    power_label = '회생 전력' if korean else 'Regeneration'
  else:
    power_label = '팩 전력' if korean else 'Pack power'

  soc_reading = format_soc_percent(soc)
  power_reading = f'{power_text} kW'
  soc_color = UNKNOWN if soc is None else VALUE
  drive_color = UNKNOWN if drive is None else VALUE
  minimum_color = battery_temperature_color(minimum)
  maximum_color = battery_temperature_color(maximum)
  soc_label = '배터리 잔량' if korean else 'Battery SOC'
  drive_label = '구동계 온도' if korean else 'Drivetrain temp'
  if expanded:
    renderer._draw_text(soc_label if korean else 'Battery charge', 1632, 64 + inset, 28, LABEL, anchor='center')
    if soc is None:
      renderer._draw_text(soc_reading.removesuffix('%'), 1632, 181, 148, soc_color, anchor='center')
    else:
      _draw_expanded_pair(renderer, (soc_reading.removesuffix('%'), 179, 121, soc_color), ('%', 205, 51, soc_color), 12)
    _draw_expanded_pair(renderer, (power_label, 291, 23, LABEL), (power_reading, 291, 38, power_color), 19)
    renderer._rounded_rect(1404, 333, 456, 1, 0, (57, 70, 88))

    readings = (
      (1480, '배터리 최저' if korean else 'Battery min', minimum, minimum_color),
      (1632, '배터리 최고' if korean else 'Battery max', maximum, maximum_color),
      (1784, drive_label, drive, drive_color),
    )
    for x, caption, temperature, color in readings:
      label_width, _ = renderer._measure_text(caption, 19)
      label_size = 19 if label_width <= 148 else 19 * 144 / label_width
      renderer._draw_text(caption, x, 365, label_size, LABEL, anchor='center')
      renderer._draw_text(_temperature(temperature), x, 404, 35, color, anchor='center')
    return

  renderer._rounded_rect(1420, 10 + inset, 414, 74, 22, PANEL_FILL, PANEL_OUTLINE)
  renderer._rounded_rect(1420, 374, 414, 84, 22, PANEL_FILL, PANEL_OUTLINE)
  renderer._draw_text('배터리 최저·최고' if korean else 'Battery min–max', 1538, 28 + inset, 20, LABEL, anchor='center')
  renderer._draw_text(drive_label, 1737, 28 + inset, 18, LABEL, anchor='center')
  renderer._draw_text(_temperature(minimum), 1485, 60 + inset, 28, minimum_color, anchor='center')
  renderer._draw_text('–', 1538, 60 + inset, 22, LABEL, anchor='center')
  renderer._draw_text(_temperature(maximum), 1591, 60 + inset, 28, maximum_color, anchor='center')
  renderer._draw_text(_temperature(drive), 1737, 60 + inset, 31, drive_color, anchor='center')

  renderer._draw_text(soc_label, 1518, 394, 20, LABEL, anchor='center')
  renderer._draw_text(power_label, 1727, 394, 20, LABEL, anchor='center')
  renderer._draw_text(soc_reading, 1518, 429, 39, soc_color, anchor='center')
  renderer._draw_text(power_reading, 1727, 429, 33, power_color, anchor='center')
