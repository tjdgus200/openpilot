from dataclasses import replace
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "cluster"))

import cluster_renderer
from cluster_config import CLUSTER_RADAR_DISPLAY_DETAIL, LIGHT_CLUSTER_THEME
from cluster_live import standby_state
from cluster_models import RadarPoint
from cluster_renderer import ClusterUiRenderer
from cluster_scene import HudRadarAssociations, RadarPointMarker, Vec3, deduplicate_hud_radar_draws


def marker(track_id, lateral_m, longitudinal_m=30.0, **fields):
  return RadarPointMarker(center=Vec3(lateral_m, longitudinal_m, .2), radius_m=.2,
                          color=(255, 255, 255, 255), label=f"T{track_id}",
                          longitudinal_m=longitudinal_m, lateral_m=lateral_m,
                          relative_speed_mps=fields.pop("relative_speed_mps", -2.0),
                          front_track_id=track_id, radar_track_id=track_id, **fields)


def selected(associations, now, *points, classified=(), source_times=None):
  associations.advance(now, (round(now * 1e9),) if source_times is None else source_times)
  _, kept = deduplicate_hud_radar_draws((), points, set(classified), associations)
  return tuple(point.radar_track_id for point in kept)


def test_threshold_noise_keeps_previous_representative_with_fresh_coordinates():
  history = HudRadarAssociations()
  winner = marker(31, 0.)
  assert selected(history, 1., winner, marker(32, .54)) == (31,)
  for index in range(1, 20):
    lateral = .56 if index % 2 else .54
    current_winner = marker(31, .02)
    duplicate = marker(32, .02 + lateral)
    now = 1. + index * .05
    history.advance(now, (round(now * 1e9),))
    _, kept = deduplicate_hud_radar_draws((), (duplicate, current_winner), set(), history)
    assert kept == (current_winner,)


@pytest.mark.parametrize(("field", "inside", "outside", "separated"), (
  ("longitudinal_m", 31.24, 31.26, 31.46),
  ("relative_speed_mps", -1.02, -.98, -.79),
  ("lateral_speed_mps", .98, 1.02, 1.21),
))
def test_longitudinal_and_motion_threshold_jitter(field, inside, outside, separated):
  history = HudRadarAssociations()
  winner, duplicate = marker(31, 0., lateral_speed_mps=0.), marker(32, .1, lateral_speed_mps=0.)
  outside_duplicate = replace(duplicate, **{field: outside})
  assert selected(history, 1., winner, outside_duplicate) == (31, 32)
  for frame in range(20):
    jittered = replace(duplicate, **{field: inside}) if frame % 2 == 0 else outside_duplicate
    assert selected(history, 1.05 + frame * .05, jittered, winner) == (32,)
  assert selected(history, 2.05, winner, replace(duplicate, **{field: separated})) == (31, 32)


def test_release_keeps_conservative_limits_when_motion_is_unknown():
  history = HudRadarAssociations()
  winner = marker(31, 0., relative_speed_mps=None)
  duplicate = marker(32, .24, relative_speed_mps=None)
  assert selected(history, 1., winner, duplicate) == (31,)
  assert selected(history, 1.05, winner, replace(duplicate, lateral_m=.26)) == (31, 32)
  winner = replace(winner, relative_speed_mps=-2.)
  duplicate = replace(duplicate, relative_speed_mps=-2., lateral_speed_mps=.98)
  assert selected(history, 1.1, winner, duplicate) == (31,)
  assert selected(history, 1.15, winner, replace(duplicate, lateral_speed_mps=1.02)) == (31, 32)


@pytest.mark.parametrize("separation", (
  {"lateral_m": .8}, {"longitudinal_m": 32.}, {"relative_speed_mps": 0.},
  {"lateral_speed_mps": -2.}, {"relative_speed_mps": None},
  {"lateral_m": float("nan")}, {"relative_speed_mps": float("nan")},
))
def test_hard_separation_is_immediate(separation):
  history = HudRadarAssociations()
  winner, duplicate = marker(31, 0.), marker(32, .54)
  assert selected(history, 1., winner, duplicate) == (31,)
  changed = replace(duplicate, **({"lateral_m": .56} | separation))
  assert selected(history, 1.05, winner, changed) == (31, 32)
  assert not history.matches


def test_outer_band_expires_and_cannot_associate_a_new_pair():
  history = HudRadarAssociations()
  winner = marker(31, 0.)
  assert selected(history, 1., winner, marker(32, .54)) == (31,)
  assert selected(history, 1.05, winner, marker(32, .56), marker(33, -.56)) == (31, 33)
  assert selected(history, 1.249, winner, marker(32, .56)) == (31,)
  assert selected(history, 1.25, winner, marker(32, .56)) == (31, 32)


def test_current_priority_evidence_beats_historical_winner():
  history = HudRadarAssociations()
  winner, duplicate = marker(31, 0.), marker(32, .54)
  assert selected(history, 1., winner, duplicate) == (31,)
  warning = replace(duplicate, cut_in_stage="confirmed")
  assert selected(history, 1.05, winner, warning) == (32,)
  independent = replace(winner, followed=True)
  assert selected(history, 1.10, independent, warning) == (31, 32)
  assert selected(history, 1.15, winner, duplicate, classified=(31, 32)) == (31, 32)


@pytest.mark.parametrize("break_kind", ("loss", "host_rewind", "source_rewind", "host_gap", "source_loss", "source_gap"))
def test_unknown_or_discontinuous_tracks_cannot_inherit_a_match(break_kind):
  history = HudRadarAssociations()
  winner = marker(31, 0.)
  assert selected(history, 1., winner, marker(32, .54), source_times=(1_000_000_000, 1_000_000_000)) == (31,)
  now, source_times = 1.1, (1_100_000_000, 1_100_000_000)
  if break_kind == "loss":
    assert selected(history, 1.05, winner, source_times=(1_050_000_000, 1_050_000_000)) == (31,)
  elif break_kind == "host_rewind":
    now = .99
  elif break_kind == "host_gap":
    now = 1.31
  elif break_kind == "source_rewind":
    source_times = (900_000_000, 1_100_000_000)
  elif break_kind == "source_loss":
    source_times = (None, 1_100_000_000)
  elif break_kind == "source_gap":
    source_times = (1_310_000_000, 1_100_000_000)
  assert selected(history, now, winner, marker(32, .56), source_times=source_times) == (31, 32)


@pytest.mark.parametrize("transition", ("cache_deadline", "page", "fault", "offroad", "non_pv5"))
def test_renderer_applies_and_resets_hysteresis(transition, monkeypatch):
  renderer = ClusterUiRenderer()
  renderer.deduplicate_radar_markers = True
  monkeypatch.setattr(renderer, "_uses_traffic_vehicle_bodies", lambda: True)
  now = 1.
  monkeypatch.setattr(cluster_renderer.time, "monotonic", lambda: now)
  point = RadarPoint("T31", 30., 0., "liveTracks", relative_speed_mps=-2.,
                     front_track_id=31, radar_track_id=31)
  duplicate = replace(point, label="T32", lateral_m=.54, front_track_id=32, radar_track_id=32)
  state = replace(standby_state(), onroad=True, is_real_pv5=True, radar_display_mode=CLUSTER_RADAR_DISPLAY_DETAIL,
                  radar_points=(point, duplicate))

  def ids(state, *, current=True):
    renderer._hud_radar_source_times = (round(now * 1e9),) if current else ()
    scene = renderer._scene_for_state(state, True, LIGHT_CLUSTER_THEME)
    return {item.radar_track_id for item in (*scene.vehicles, *scene.radar_points) if item.radar_track_id is not None}

  assert ids(state) == {31}
  state = replace(state, radar_points=(point, replace(duplicate, lateral_m=.56)))
  now = 1.05
  assert ids(state) == {31}
  now = 1.25 if transition == "cache_deadline" else 1.1
  if transition == "page":
    state = replace(state, radar_info_mode=state.radar_info_mode + 1)
  elif transition == "offroad":
    state = replace(state, onroad=False)
  elif transition == "non_pv5":
    state = replace(state, is_real_pv5=False)
  assert ids(state, current=transition != "fault") == {31, 32}


@pytest.mark.parametrize("new_packets", ("neither", "raw_tracks", "lead_only"))
def test_stationary_scene_cache_renews_only_from_new_radar_packets(new_packets, monkeypatch):
  renderer = ClusterUiRenderer()
  renderer.deduplicate_radar_markers = True
  monkeypatch.setattr(renderer, "_uses_traffic_vehicle_bodies", lambda: True)
  now = 1.
  monkeypatch.setattr(cluster_renderer.time, "monotonic", lambda: now)
  point = RadarPoint("T31", 30., 0., "liveTracks", relative_speed_mps=-2.,
                     front_track_id=31, radar_track_id=31)
  duplicate = replace(point, label="T32", lateral_m=.54, front_track_id=32, radar_track_id=32)
  state = replace(standby_state(), onroad=True, is_real_pv5=True, radar_display_mode=CLUSTER_RADAR_DISPLAY_DETAIL,
                  radar_points=(point, duplicate))
  renderer._hud_radar_source_times = (1_000_000_000, 1_000_000_000)
  first = renderer._scene_for_state(state, True, LIGHT_CLUSTER_THEME)
  for frame in range(1, 21):
    now = 1. + frame * .05
    current_ns = round(now * 1e9)
    lead_ns = current_ns if new_packets == "lead_only" else 1_000_000_000
    raw_ns = current_ns if new_packets == "raw_tracks" else 1_000_000_000
    renderer._hud_radar_source_times = (lead_ns, raw_ns)
    assert renderer._scene_for_state(state, True, LIGHT_CLUSTER_THEME) is first

  now += .05
  renderer._hud_radar_source_times = tuple(stamp + 50_000_000 for stamp in renderer._hud_radar_source_times)
  state = replace(state, radar_points=(point, replace(duplicate, lateral_m=.56)))
  scene = renderer._scene_for_state(state, True, LIGHT_CLUSTER_THEME)
  ids = {item.radar_track_id for item in (*scene.vehicles, *scene.radar_points) if item.radar_track_id is not None}
  assert ids == ({31} if new_packets == "raw_tracks" else {31, 32})


def test_hud_source_time_rejects_stale_invalid_and_future_raw_tracks(monkeypatch):
  monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[4] / "tools" / "jetlink"))
  from hud_health import hud_radar_source_times

  lead_ns, raw_ns = 99_970_000_000, 99_900_000_000
  usable = {"radarState": True, "liveTracks": True}
  record = {"sent": 100., "mono": {"radarState": lead_ns, "liveTracks": raw_ns},
            "events": usable, "alive": usable, "valid": usable.copy()}
  assert hud_radar_source_times((20., record), 20.04) == (lead_ns, raw_ns)
  assert hud_radar_source_times((20., record), 20.06) == (lead_ns, None)
  record["valid"]["liveTracks"] = False
  assert hud_radar_source_times((20., record), 20.04) == (lead_ns, None)
  record["valid"]["liveTracks"] = True
  record["mono"]["liveTracks"] = 100_001_000_000
  assert hud_radar_source_times((20., record), 20.04) == (lead_ns, None)
