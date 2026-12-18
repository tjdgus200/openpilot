"""Render the selected PV5 final automatic lane-change completion alert."""

import pyray as rl

from openpilot.common.hud_driving_feedback import lane_change_completion_active


LANE_CHANGE_COMPLETE_ALERT = 'pv5LaneChangeComplete/warning'
LANE_CHANGE_COMPLETE_MAX_AGE_NS = 1_500_000_000


def lane_change_complete_fresh(state, now_ns, sm=None):
  stamp = getattr(state, 'pv5LaneChangeCompleteMonoTime', 0)
  local_ns = now_ns - getattr(sm, 'source_monotonic_offset_ns', 0)
  return (0 < stamp <= now_ns and now_ns - stamp <= LANE_CHANGE_COMPLETE_MAX_AGE_NS
          and lane_change_completion_active(state, sm, local_ns))


def is_lane_change_complete_alert(alert):
  return (alert is not None and alert.alert_type == LANE_CHANGE_COMPLETE_ALERT
          and alert.status == 0 and alert.size == 1)


def draw_lane_change_complete(alert, viewport, draw_text):
  if not is_lane_change_complete_alert(alert):
    return False

  height = min(viewport.height * .24, viewport.width * .12, 204.)
  width = height * 4.5
  box = rl.Rectangle(viewport.x + (viewport.width - width) / 2,
                     viewport.y + viewport.height * .32, width, height)
  green = rl.Color(102, 230, 162, 255)
  ink = rl.Color(14, 30, 30, 255)
  rl.draw_rectangle_rounded(box, .26, 8, ink)
  rl.draw_rectangle_rounded_lines_ex(box, .26, 8, max(2., height * .018), green)

  x, y = box.x + height * .64, box.y + height * .5
  rl.draw_circle_v(rl.Vector2(x, y), height * .27, rl.Color(30, 68, 52, 255))
  start = rl.Vector2(x - height * .12, y)
  elbow = rl.Vector2(x - height * .03, y + height * .09)
  end = rl.Vector2(x + height * .13, y - height * .10)
  stroke = height * .055
  rl.draw_line_ex(start, elbow, stroke, green)
  rl.draw_line_ex(elbow, end, stroke, green)
  rl.draw_circle_v(elbow, stroke * .5, green)

  text_x = box.x + height * 1.05
  text_width = box.x + box.width - text_x - height * .18
  title = rl.Rectangle(text_x, box.y + height * .11, text_width, height * .43)
  detail = rl.Rectangle(text_x, box.y + height * .54, text_width, height * .33)
  draw_text(title, alert.text1, True)
  draw_text(detail, alert.text2, False)
  return True
