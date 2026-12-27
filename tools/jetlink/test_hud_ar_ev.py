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
    self.font_width_scale = 1.0

  def _rounded_rect(self, x, y, width, height, radius, fill, outline=None):
    self.panels.append((x, y, width, height, radius, fill, outline))

  def _measure_text(self, text, size):
    glyph_width = sum(0.55 if char.isascii() else 1.0 for char in text)
    spacing = (len(text) - 1) * max(1.0, size * 0.02)
    return glyph_width * size * self.font_width_scale + spacing, size

  def _draw_text(self, text, x, y, size, color, anchor):
    self.elements.append((text, x, y, size, color, anchor))

  def colors(self):
    return {text: color for text, _, _, _, color, _ in self.elements}

  def bounds(self):
    for text, x, _, size, _, anchor in self.elements:
      width, _ = self._measure_text(text, size)
      left = x - width / 2 if anchor == 'center' else x
      yield text, left, left + width


def panel(metrics, *, elapsed=0.0):
  wire = packet_from_metrics(metrics, 10.0)
  return remote_panel((10.0, {'sent': 10.0, 'battery_hud': wire}), 10.0 + elapsed)


def render(battery, current=True, language='en', *, expanded=False, inset=0):
  painter = Painter(language)
  draw_ev(painter, battery, current, inset, expanded=expanded)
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

  def test_expanded_approved_korean_sample_geometry(self):
    battery = panel({
      'min_temp_c': (20.0, 10.0), 'max_temp_c': (24.0, 10.0), DRIVE_TEMP_FIELD: (38.0, 10.0),
      PV5_CAN_SOC_FIELD: (76.4, 10.0), 'can_pack_power_kw': (12.6, 10.0),
    })
    painter = render(battery, language='ko', expanded=True)
    self.assertEqual(painter.panels, [(1404, 333, 456, 1, 0, (57, 70, 88), None)])
    positions = {text: (x, y, size, anchor) for text, x, y, size, _, anchor in painter.elements}
    self.assertEqual(positions['배터리 잔량'], (1632, 64, 28, 'center'))
    self.assertEqual(positions['76.4'][1:], (179, 121, 'left'))
    self.assertEqual(positions['%'][1:], (205, 51, 'left'))
    self.assertEqual(positions['소비 전력'][1:], (291, 23, 'left'))
    self.assertEqual(positions['+12.6 kW'][1:], (291, 38, 'left'))
    for x, caption, reading in ((1480, '배터리 최저', '20°C'), (1632, '배터리 최고', '24°C'),
                                (1784, '구동계 온도', '38°C')):
      self.assertEqual(positions[caption], (x, 365, 19, 'center'))
      self.assertEqual(positions[reading], (x, 404, 35, 'center'))
    bounds = {text: (left, right) for text, left, right in painter.bounds()}
    for left_text, right_text, gap in (('76.4', '%', 12), ('소비 전력', '+12.6 kW', 19)):
      self.assertAlmostEqual(bounds[right_text][0] - bounds[left_text][1], gap)
      self.assertAlmostEqual((bounds[left_text][0] + bounds[right_text][1]) / 2, 1632)

  def test_expanded_handles_long_english_and_wide_readings(self):
    for soc, digits in ((100.0, '100'), (99.99, '99.99')):
      with self.subTest(soc=soc):
        painter = Painter('en')
        painter.font_width_scale = 1.4
        battery = panel({
          'min_temp_c': (-40.0, 10.0), 'max_temp_c': (80.0, 10.0), DRIVE_TEMP_FIELD: (212.0, 10.0),
          PV5_CAN_SOC_FIELD: (soc, 10.0), 'can_pack_power_kw': (-499.99, 10.0),
        })
        draw_ev(painter, battery, True, 12, expanded=True)
        self.assertEqual(painter.elements[0][:4], ('Battery charge', 1632, 76, 28))
        self.assertEqual(painter.colors()['-499.99 kW'], (80, 235, 140))
        bounds = {text: (left, right) for text, left, right in painter.bounds()}
        self.assertTrue({digits, '%', 'Regeneration', 'Drivetrain temp', '212°C'} <= bounds.keys())
        for left, right in bounds.values():
          self.assertTrue(1380 <= left < right <= 1890)
        for left_text, right_text in ((digits, '%'), ('Regeneration', '-499.99 kW'),
                                      ('Battery min', 'Battery max'), ('Battery max', 'Drivetrain temp')):
          self.assertLess(bounds[left_text][1], bounds[right_text][0])

  def test_expanded_preserves_unknowns_and_neutral_power(self):
    valid = panel({PV5_CAN_SOC_FIELD: (100.0, 10.0), 'can_pack_power_kw': (-100.0, 10.0)})
    stale = panel({PV5_CAN_SOC_FIELD: (90.0, 9.5), 'can_pack_power_kw': (-50.0, 9.5)}, elapsed=.125)
    for battery, current in ((valid, False), (replace(valid, status='held'), True), (None, True), (stale, True)):
      with self.subTest(battery=battery, current=current):
        painter = render(battery, current, expanded=True)
        placeholders = [text for text, _, _, _, color, _ in painter.elements if color == (155, 160, 165)]
        self.assertEqual(placeholders, ['--', '-- kW', '--', '--', '--'])
        self.assertIn('Pack power', painter.colors())
        self.assertNotIn('%', painter.colors())
    zero = panel({PV5_CAN_SOC_FIELD: (0.0, 10.0), 'can_pack_power_kw': (-.001, 10.0)})
    self.assertTrue({'0', '%', '0 kW', 'Pack power'} <= render(zero, expanded=True).colors().keys())


if __name__ == '__main__':
  unittest.main()
