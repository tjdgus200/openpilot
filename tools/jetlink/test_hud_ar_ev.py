"""Check AR EV draw calls using the live battery wire decoder and an in-memory painter."""

from dataclasses import replace
from pathlib import Path
import sys
import unittest

CLUSTER_PATH = Path(__file__).resolve().parents[2] / 'openpilot/selfdrive/carrot/cluster'
sys.path.insert(0, str(CLUSTER_PATH))

from cluster_battery import DRIVE_TEMP_FIELD, PV5_CAN_SOC_FIELD, packet_from_metrics, remote_panel
from hud_ar_ev import draw_ev


class Painter:
  def __init__(self, language):
    self.language = language
    self.panels = []
    self.elements = []

  def _rounded_rect(self, x, y, width, height, radius, fill, outline):
    self.panels.append((x, y, width, height, radius, fill, outline))

  def _draw_text(self, text, x, y, size, color, anchor):
    self.elements.append((text, x, y, size, color, anchor))

  def colors(self):
    return {text: color for text, _, _, _, color, _ in self.elements}


def panel(metrics, *, elapsed=0.0):
  wire = packet_from_metrics(metrics, 10.0)
  return remote_panel((10.0, {'sent': 10.0, 'battery_hud': wire}), 10.0 + elapsed)


def render(battery, current=True, language='en'):
  painter = Painter(language)
  draw_ev(painter, battery, current)
  return painter


class TestArEv(unittest.TestCase):
  def test_fresh_can_fields_and_existing_colors(self):
    battery = panel({
      'min_temp_c': (7.0, 10.0),
      'max_temp_c': (36.0, 10.0),
      DRIVE_TEMP_FIELD: (141.0, 10.0),
      PV5_CAN_SOC_FIELD: (68.3, 10.0),
      'can_soc_2fa_percent': (66.0, 10.0),
      'can_pack_power_kw': (-25.25, 10.0),
      'pack_power_kw': (18.0, 10.0),
    })
    self.assertEqual(battery.status, 'unverified')
    korean = render(battery, language='ko').colors()
    english = render(battery).colors()
    self.assertTrue({'배터리 최저·최고', '구동계 온도', '배터리 잔량', '회생 전력'} <= korean.keys())
    self.assertTrue({'Battery min–max', 'Drivetrain temp', 'Battery SOC', 'Regeneration'} <= english.keys())
    expected = {
      '7°C': (160, 215, 255),
      '36°C': (255, 80, 80),
      '141°C': (255, 255, 255),
      '68.3%': (255, 255, 255),
      '-25.25 kW': (80, 235, 140),
    }
    for text, color in expected.items():
      self.assertEqual(korean[text], color)
      self.assertEqual(english[text], color)
    self.assertNotIn('66%', english)
    self.assertNotIn('+18 kW', english)

  def test_noncurrent_held_or_missing_panel_shows_unknown(self):
    fresh = panel({
      'min_temp_c': (7.0, 10.0), 'max_temp_c': (36.0, 10.0), DRIVE_TEMP_FIELD: (25.0, 10.0),
      PV5_CAN_SOC_FIELD: (68.3, 10.0), 'can_pack_power_kw': (-25.25, 10.0),
    })
    for battery, current in ((fresh, False), (replace(fresh, status='held'), True), (None, True)):
      with self.subTest(battery=battery, current=current):
        painter = render(battery, current)
        placeholders = [text for text, _, _, _, color, _ in painter.elements if color == (155, 160, 165)]
        self.assertEqual(placeholders, ['--', '--', '--', '--%', '-- kW'])

  def test_each_sample_keeps_own_age_and_validity(self):
    battery = panel({
      'min_temp_c': (7.0, 7.5),
      'max_temp_c': (18.0, 8.0),
      DRIVE_TEMP_FIELD: (20.0, 9.5),
      PV5_CAN_SOC_FIELD: (0.0, 10.0),
      'can_pack_power_kw': (0.0, 10.0),
    }, elapsed=.125)
    self.assertIsNotNone(battery.value('min_temp_c'))
    text = render(battery).colors()
    self.assertNotIn('7°C', text)
    self.assertNotIn('20°C', text)
    self.assertTrue({'18°C', '0%', '0 kW'} <= text.keys())

    inconsistent = replace(battery, fields=(('min_temp_c', 31.0, 0.0), ('max_temp_c', 29.0, 0.0),
                                            (DRIVE_TEMP_FIELD, 20.5, 0.0), ('can_pack_power_kw', 5000.0, 0.0),
                                            (PV5_CAN_SOC_FIELD, 95.0, float('nan'))))
    checked = render(inconsistent)
    placeholders = [text for text, _, _, _, color, _ in checked.elements if color == (155, 160, 165)]
    self.assertEqual(placeholders, ['--', '--', '--', '--%', '-- kW'])

  def test_unknown_and_zero_power_use_neutral_label(self):
    cases = (
      (None, '-- kW'),
      (panel({'can_pack_power_kw': (-15.0, 9.5)}, elapsed=.125), '-- kW'),
      (panel({'can_pack_power_kw': (-.001, 10.0)}), '0 kW'),
      (panel({'can_pack_power_kw': (0.0, 10.0)}), '0 kW'),
    )
    for battery, expected in cases:
      with self.subTest(battery=battery):
        labels = render(battery, language='ko').colors()
        self.assertIn(expected, labels)
        self.assertIn('팩 전력', labels)
        self.assertNotIn('회생 전력', labels)

  def test_power_sign_and_display_bounds(self):
    for power, expected, label in ((21.5, '+21.5 kW', 'Power draw'), (-.001, '0 kW', 'Pack power'),
                                   (-499.99, '-499.99 kW', 'Regeneration')):
      with self.subTest(power=power):
        painter = render(panel({'can_pack_power_kw': (power, 10.0)}))
        self.assertIn(expected, painter.colors())
        self.assertIn(label, painter.colors())
        for (x, y, w, h, _, fill, _), (top, bottom) in zip(painter.panels, ((5, 88), (370, 464)), strict=True):
          self.assertTrue(1375 <= x <= x + w <= 1850)
          self.assertTrue(top <= y <= y + h <= bottom)
          self.assertTrue(210 <= fill[3] < 255)
        for text, x, y, size, _, anchor in painter.elements:
          with self.subTest(text=text):
            self.assertEqual(anchor, 'center')
            self.assertNotIn('/', text)
            self.assertTrue(1375 <= x <= 1850)
            self.assertTrue(5 <= y - size / 2 < y + size / 2 <= 88 or 370 <= y - size / 2 < y + size / 2 <= 464)


if __name__ == '__main__':
  unittest.main()
