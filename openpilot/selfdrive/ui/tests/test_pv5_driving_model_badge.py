import pytest

from openpilot.selfdrive.ui.onroad import pv5_driving_view as driving


@pytest.mark.parametrize('nav_labels', [None, ('N16', 'Hybrid')])
@pytest.mark.parametrize('jetson_status', tuple(driving.JETSON_STATUS))
@pytest.mark.parametrize('model_name', ['N16 Nav', 'Springbock • PV5', 'Crumbly Cheddar'])
@pytest.mark.parametrize('width,height', [(2100, 1020), (1440, 810)])
def test_model_has_a_separate_badge(nav_labels, jetson_status, model_name, width, height, monkeypatch):
  rect = driving.rl.Rectangle(30, 30, width, height)
  labels, rounded = {}, []
  monkeypatch.setattr(driving.rl, 'draw_rectangle_rounded', lambda box, *_: rounded.append(box))
  monkeypatch.setattr(driving.rl, 'draw_rectangle_rounded_lines_ex', lambda *_: None)
  monkeypatch.setattr(driving.rl, 'draw_rectangle_rec', lambda *_: None)
  monkeypatch.setattr(driving.rl, 'draw_line_ex', lambda *_: None)

  def record_label(text, x, y, size, _font, color=driving.INK, align='center'):
    labels[text] = x, y, size, color

  def measure(_font, text, size):
    # Use the real design-to-raster scale and conservative display-font proportions.
    pixels = size * 1.242
    width = sum(pixels * (0.96 if ord(char) > 0x2fff else 0.65) for char in text)
    return driving.rl.Vector2(width, pixels)

  monkeypatch.setattr(driving, 'layout_label', record_label)
  monkeypatch.setattr(driving, 'measure_text_cached', measure)

  driving.render_driving_header(rect, None, '12:05 PM', driving.UNKNOWN_HEALTH, jetson_status, True,
                                nav_labels, vehicle_voltage='13.9 V', model_label=model_name)

  header, model = rounded
  status_caption, status_color = driving.JETSON_STATUS[jetson_status]
  assert labels[status_caption][3] == status_color
  for text in ('젯슨', status_caption):
    x, y, size, _ = labels[text]
    assert x + measure(None, text, size).x / 2 < model.x
    assert header.y <= y <= header.y + header.height
  for text in ('추론 모델', model_name):
    x, y, size, _ = labels[text]
    bounds = measure(None, text, size)
    assert model.x < x - bounds.x / 2 < x + bounds.x / 2 < model.x + model.width
    assert model.y < y - bounds.y / 2 < y + bounds.y / 2 < model.y + model.height
  _, caption_y, caption_size, _ = labels['추론 모델']
  _, name_y, name_size, _ = labels[model_name]
  assert caption_y + measure(None, '추론 모델', caption_size).y / 2 < name_y - measure(None, model_name, name_size).y / 2
  assert model.y >= header.y
  assert model.y + model.height <= header.y + header.height
  assert model.x + model.width < driving.nav_badge_rect(rect).x
  if nav_labels:
    assert labels['NOO N16'][0] > model.x + model.width
