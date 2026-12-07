from __future__ import annotations

import math

from cluster_models import NaviLaneInfo, NaviLiveState
from cluster_navi import LIVE_TTL_S, STATUS_TTL_S


# Direction bits exported by LaneExport.dirs() in CarrotNM-lane.
LANE_UTURN = 1
LANE_LEFT = 2
LANE_STRAIGHT = 8
LANE_RIGHT = 32
DIRECTION_MASK = LANE_UTURN | LANE_LEFT | LANE_STRAIGHT | LANE_RIGHT


def _drawable_lane(lane: NaviLaneInfo | None, now: float, cancelled_at: float | None) -> bool:
    return (
        lane is not None
        and lane.visible
        and 0 < lane.count <= 16
        and lane.count == len(lane.turn_info) == len(lane.available)
        and 0 < lane.distance_m
        and 0 <= now - lane.meta.received_mono_s < LIVE_TTL_S
        and (cancelled_at is None or lane.meta.received_mono_s > cancelled_at)
        and any(mask > 0 and mask & DIRECTION_MASK for mask in lane.turn_info)
    )


def hud_lane_navigation(navi: NaviLiveState | None, now: float) -> NaviLaneInfo | None:
    if navi is None or not navi.session_id or not math.isfinite(now):
        return None
    cancelled_at = None
    status = navi.status
    if status is not None and (not status.guidance_active or status.off_route):
        status_time = status.meta.received_mono_s
        if 0 <= now - status_time < STATUS_TTL_S:
            cancelled_at = status_time
    if _drawable_lane(navi.lane_current, now, cancelled_at):
        return navi.lane_current
    return min(
        (lane for lane in navi.lane_ahead if _drawable_lane(lane, now, cancelled_at)),
        key=lambda lane: lane.distance_m,
        default=None,
    )


def lane_direction_masks(directions: int, recommended: int) -> tuple[int, int]:
    shown = max(0, directions) & DIRECTION_MASK
    return shown, shown & max(0, recommended)
