from dataclasses import replace
from pathlib import Path
import sys

from openpilot.selfdrive.carrot.carrot_navi_cereal import build_carrot_navi_payload


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "cluster"))

from cluster_lane_navigation import hud_lane_navigation, lane_direction_masks
from cluster_models import NaviItemMeta, NaviStatusInfo
from cluster_navi import LIVE_TTL_S, parse_carrot_navi


def _lane_fixture():
  payload = build_carrot_navi_payload({
    "connected": True,
    "session_id": "test",
    "items": {
      "lane_current": {
        "present": True, "sequence": 7, "received_mono_ns": 100_000_000_000,
        "value": {
          "visible": True, "count": 4, "distance_m": 480,
          "turn_info": [2, 8, 8, 32], "available": [0, 0, 0, 32],
        },
      },
    },
  })
  parsed = parse_carrot_navi(payload, now=100.0)
  assert parsed is not None and parsed.lane_current is not None
  return parsed


def test_real_lane_payload_preserves_turn_order_recommendation_and_distance():
  navi = _lane_fixture()
  lane = hud_lane_navigation(navi, 101.0)
  assert lane is not None and lane.distance_m == 480
  assert tuple(map(lane_direction_masks, lane.turn_info, lane.available)) == (
    (2, 0), (8, 0), (8, 0), (32, 32),
  )


def test_lane_navigation_expires_or_rejects_unavailable_guidance():
  navi = _lane_fixture()
  lane = navi.lane_current
  assert hud_lane_navigation(None, 100.0) is None
  assert hud_lane_navigation(replace(navi, session_id=""), 100.0) is None
  assert hud_lane_navigation(navi, 99.9) is None
  assert hud_lane_navigation(navi, 100.0 + LIVE_TTL_S) is None
  for invalid in (
    replace(lane, visible=False),
    replace(lane, distance_m=0),
    replace(lane, turn_info=()),
    replace(lane, available=(0, 0)),
    replace(lane, turn_info=(-1, 0, 64, 128)),
  ):
    assert hud_lane_navigation(replace(navi, lane_current=invalid), 100.0) is None


def test_lane_navigation_prioritizes_current_and_uses_nearest_valid_ahead():
  navi = _lane_fixture()
  lane = navi.lane_current
  near, far = replace(lane, distance_m=150), replace(lane, distance_m=600)
  ahead = (far, replace(lane, distance_m=50, visible=False), near)
  assert hud_lane_navigation(replace(navi, lane_ahead=ahead), 101.0) is lane
  assert hud_lane_navigation(replace(navi, lane_current=None, lane_ahead=ahead), 101.0) is near


def test_combined_arrows_and_recommendation_do_not_fabricate_a_direction():
  assert lane_direction_masks(1 | 2 | 8 | 64, 8 | 32) == (11, 8)
  assert lane_direction_masks(32, -1) == (32, 0)
  assert lane_direction_masks(-1, 32) == (0, 0)


def test_explicit_newer_cancelled_or_off_route_status_suppresses_cached_lane():
  navi = _lane_fixture()
  cancelled = NaviStatusInfo(NaviItemMeta(11, 0, 100.5), "cancelled", False, False, False)
  assert hud_lane_navigation(replace(navi, status=cancelled), 101.0) is None
  off_route = replace(cancelled, guidance_active=True, off_route=True)
  assert hud_lane_navigation(replace(navi, status=off_route), 101.0) is None
  active = replace(cancelled, guidance_active=True)
  assert hud_lane_navigation(replace(navi, status=active), 101.0) is navi.lane_current
  older = replace(cancelled, meta=replace(cancelled.meta, received_mono_s=99.9))
  assert hud_lane_navigation(replace(navi, status=older), 101.0) is navi.lane_current


def test_jetson_lane_clock_translation_preserves_age_and_ignores_invalid_stamps():
  import base64
  from unittest.mock import patch

  from openpilot.cereal import log

  sys.path.insert(0, str(Path(__file__).resolve().parents[4] / "tools/jetlink"))
  import hud

  def snapshot(local_s, sender_s, event_s, lane_s, generation, cancelled=False):
    def ns(seconds):
      return round(seconds * 1e9)
    payload = {
      "schemaVersion": 1,
      "generation": generation,
      "sessionId": "test",
      "connected": True,
      "guidanceCurrent": {"meta": {"present": True, "receivedMonoTimeNanos": ns(lane_s)}},
      "laneCurrent": {
        "meta": {"present": True, "sequence": 7, "receivedMonoTimeNanos": ns(lane_s)},
        "visible": True, "count": 4, "distanceM": 480,
        "turnInfo": [2, 8, 8, 32], "available": [0, 0, 0, 32],
      },
    }
    if cancelled:
      payload["navigationStatus"] = {
        "meta": {"present": True, "sequence": 8, "receivedMonoTimeNanos": ns(event_s)},
        "guidanceActive": False,
      }
    event = log.Event.new_message(logMonoTime=ns(event_s), carrotNavi=payload)
    return local_s, {
      "sent": sender_s,
      "valid": {"carrotNavi": True},
      "alive": {"carrotNavi": True},
      "received": {"carrotNavi": event_s},
      "mono": {"carrotNavi": ns(event_s)},
      "events": {"carrotNavi": base64.b64encode(event.to_bytes()).decode()},
    }

  for sender_s in (5.0, 205.0):
    sm = hud.RemoteSubMaster(["carrotNavi"])
    first = snapshot(100.0, sender_s, sender_s, sender_s - 2.0, 1)
    with patch.object(hud, "read_snapshot", return_value=first):
      sm.update()
      sm.update()
    raw = sm["carrotNavi"]
    assert not sm.updated["carrotNavi"]
    assert raw.laneCurrent.meta.receivedMonoTimeNanos == 98_000_000_000
    assert raw.guidanceCurrent.meta.receivedMonoTimeNanos == round((sender_s - 2.0) * 1e9)
    assert hud_lane_navigation(parse_carrot_navi(raw, now=100.0), 100.0).distance_m == 480

    # Another cereal publication carries the same underlying lane packet.
    # A distinct relay offset must preserve the original translated time.
    repeated = snapshot(104.3, sender_s + 4.0, sender_s + 4.0, sender_s - 2.0, 2)
    with patch.object(hud, "read_snapshot", return_value=repeated):
      sm.update()
    assert sm.updated["carrotNavi"]
    assert sm["carrotNavi"].laneCurrent.meta.receivedMonoTimeNanos == 98_000_000_000
    assert hud_lane_navigation(parse_carrot_navi(sm["carrotNavi"], now=104.3), 104.3) is None

  for stamp, expected_present in ((0.0, False), (205.1, False), (195.0, True), (1.0, False)):
    sm = hud.RemoteSubMaster(["carrotNavi"])
    with patch.object(hud, "read_snapshot", return_value=snapshot(100.0, 205.0, 205.0, stamp, 1)):
      sm.update()
    assert sm["carrotNavi"].laneCurrent.meta.present is expected_present
    assert hud_lane_navigation(parse_carrot_navi(sm["carrotNavi"], now=100.0), 100.0) is None

  sm = hud.RemoteSubMaster(["carrotNavi"])
  with patch.object(hud, "read_snapshot", return_value=snapshot(100.0, 5.0, 5.0, 4.0, 1, cancelled=True)):
    sm.update()
  cancelled = parse_carrot_navi(sm["carrotNavi"], now=100.0)
  assert cancelled is not None and cancelled.lane_current is not None and cancelled.status is not None
  assert cancelled.status.meta.received_mono_s == 100.0
  assert hud_lane_navigation(cancelled, 100.0) is None


def test_lane_arrow_tips_clear_recommended_card_edges_and_underline(monkeypatch):
  import cluster_renderer as renderer

  card_parts = []
  arrow_y = []

  class ChipRecorder:
    _draw_hud_lane_chip = renderer.ClusterUiRenderer._draw_hud_lane_chip
    _draw_hud_lane_chip_arrows = renderer.ClusterUiRenderer._draw_hud_lane_chip_arrows

    def _rounded_rect(self, _x, y, _width, height, _radius, color, *_outline):
      card_parts.append((y, height, color))

  def record_shaft(start, stop, width, _color):
    radius = width / 2
    arrow_y.extend((min(start.y, stop.y) - radius, max(start.y, stop.y) + radius))

  def record_joint(center, radius, _color):
    arrow_y.extend((center.y - radius, center.y + radius))

  def record_head(first, second, third, _color):
    arrow_y.extend(point.y for point in (first, second, third))

  monkeypatch.setattr(renderer.rl, "draw_line_ex", record_shaft)
  monkeypatch.setattr(renderer.rl, "draw_circle_v", record_joint)
  monkeypatch.setattr(renderer.rl, "draw_triangle", record_head)

  recorder = ChipRecorder()
  left, right, straight, uturn = renderer.LANE_LEFT, renderer.LANE_RIGHT, renderer.LANE_STRAIGHT, renderer.LANE_UTURN
  for width, height in ((56.0, 45.0), (45.0, 58.0), (20.0, 45.0), (18.0, 58.0)):
    for shown, selected in ((straight, straight), (left | straight, left), (straight | right, right), (uturn | left, uturn)):
      card_parts.clear()
      arrow_y.clear()
      recorder._draw_hud_lane_chip(shown, selected, 60.0, 50.0, width, height)
      card_top, _, fill = card_parts[0]
      underline_top, _, underline = card_parts[1]
      assert fill == renderer.HUD_LANE_RECOMMENDED_FILL
      assert underline == renderer.HUD_LANE_RECOMMENDED_UNDERLINE
      assert min(arrow_y) >= card_top + 2.0
      assert max(arrow_y) <= underline_top - 2.0
