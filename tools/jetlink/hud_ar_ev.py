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


def draw_ev(renderer, battery: BatteryPanelData | None, current: bool, inset: int = 0) -> None:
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

  renderer._rounded_rect(1420, 10 + inset, 414, 74, 22, PANEL_FILL, PANEL_OUTLINE)
  renderer._rounded_rect(1420, 374, 414, 84, 22, PANEL_FILL, PANEL_OUTLINE)
  renderer._draw_text('배터리 최저·최고' if korean else 'Battery min–max', 1538, 28 + inset, 20, LABEL, anchor='center')
  renderer._draw_text('구동계 온도' if korean else 'Drivetrain temp', 1737, 28 + inset, 18, LABEL, anchor='center')
  renderer._draw_text(_temperature(minimum), 1485, 60 + inset, 28, battery_temperature_color(minimum), anchor='center')
  renderer._draw_text('–', 1538, 60 + inset, 22, LABEL, anchor='center')
  renderer._draw_text(_temperature(maximum), 1591, 60 + inset, 28, battery_temperature_color(maximum), anchor='center')
  renderer._draw_text(_temperature(drive), 1737, 60 + inset, 31, UNKNOWN if drive is None else VALUE, anchor='center')

  renderer._draw_text('배터리 잔량' if korean else 'Battery SOC', 1518, 394, 20, LABEL, anchor='center')
  renderer._draw_text(power_label, 1727, 394, 20, LABEL, anchor='center')
  renderer._draw_text(format_soc_percent(soc), 1518, 429, 39, UNKNOWN if soc is None else VALUE, anchor='center')
  renderer._draw_text(f'{power_text} kW', 1727, 429, 33, power_color, anchor='center')
