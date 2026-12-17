"""Exercise the Jetson renderer, not just the packet counter."""
from dataclasses import replace
from pathlib import Path
import sys

import pytest

sys.path[:0] = [str(Path(__file__).parent), str(Path(__file__).resolve().parents[2] / 'openpilot/selfdrive/carrot/cluster')]
import hud_health as hud
import hud_protocol
from cluster_battery import packet_from_metrics
from cluster_live import standby_state
from cluster_nav_drive import _draw_vehicle_info


@pytest.fixture
def screen(monkeypatch):
  clock = [100.]
  frames, strokes, messages, history = [], [], [], []
  renderer = hud.HealthRenderer(screen_mode=8, language='ko')
  renderer.is_metric = True
  renderer._trip_soc = hud.TripSocUsage()
  snapshot = [None]
  monkeypatch.setattr(hud_protocol, 'read_snapshot', lambda: snapshot[0])
  monkeypatch.setattr(hud.time, 'monotonic', lambda: clock[0])
  monkeypatch.setattr(hud, '_fresh', lambda *args: {'severity': 'ok'})
  for name in ('rl_push_matrix', 'rl_pop_matrix', 'rl_scalef', 'draw_rectangle'):
    monkeypatch.setattr(hud.rl, name, lambda *a: None)
  monkeypatch.setattr(hud.ClusterUiRenderer, '_draw_alert_overlay', lambda *a: None)
  monkeypatch.setattr(hud.ChargeSession, 'update', lambda self, panel, *_: history.append(panel))
  renderer._draw_text_with_stroke = lambda text, *a, **kw: strokes.append(text)
  renderer._draw_text = lambda text, *a, **kw: messages.append(text)
  renderer._measure_text = lambda text, size: (len(text) * size * .6, size)
  renderer._ellipsize_text = lambda text, *a: text
  renderer._draw_inference_timing = lambda: None
  renderer._draw_host_telemetry = lambda *a: None
  monkeypatch.setattr(hud.ClusterUiRenderer, 'render', lambda self, state, *_: frames.append(state))

  def draw(tick, speed=None, power=None, *, pv5=True, connected=True, age=0., heat=False, soc=None, regen=None):
    now = clock[0] = 100. + tick * .04
    sent = now + 30.
    valid = speed is not None
    record = {'sent': sent, 'received': {'carState': sent-age}, 'events': {'carState': 'encoded'},
              'valid': {'carState': valid}, 'alive': {'carState': True}}
    stats = {'can_pack_power_kw': power, 'can_soc_235_percent': soc, 'can_regen_limit_kw': regen}
    if any(value is not None for value in stats.values()):
      record['battery_hud'] = packet_from_metrics({k: (v, sent) for k, v in stats.items() if v is not None}, sent)
    snapshot[0] = (now, record) if connected else None
    state = replace(standby_state(), is_real_pv5=pv5, onroad=True, speed_kph=speed or 0.,
                    display_speed_kph=speed, gear_text='D', cruise_kph=92., cruise_display_state='active')
    renderer.render(state)
    strokes.clear()
    messages.clear()
    if not valid:
      renderer._draw_speed_block(frames[-1])
    if heat:
      renderer.host_health = {'thermal_severity': 'error'}
    renderer._draw_alert_overlay(None)
    return frames[-1].battery
  return draw, renderer, strokes, messages, history, frames


@pytest.mark.parametrize('mode', [8, 7])
def test_display_only_gap_recovery_and_redraw(screen, mode):
  draw, renderer, strokes, messages, history, frames = screen
  renderer.set_screen_mode(mode)
  draw(0, 93., -8.)
  for tick in (1, 2, 2, 2, 3, 4, 5):
    battery = draw(tick, heat=True)
    assert battery.value('can_pack_power_kw') == -8.
    assert history[-1].value('can_pack_power_kw') is None
    assert '93' in strokes and '-8' in strokes and 'D' not in strokes and 'SET' not in strokes
    assert not renderer._vehicle_data_current and not renderer._nav_drive_vehicle_ready
    assert not any('차량 정보 없음' in m for m in messages)
    assert any('과열' in m for m in messages)
  panel = draw(6)
  assert not panel or panel.value('can_pack_power_kw') is None
  assert strokes == ['--'] and any('차량 정보 없음' in m for m in messages)
  assert draw(7, 0., 0.).value('can_pack_power_kw') == 0.
  assert renderer._vehicle_data_current and renderer._held_speed_kph is None
  draw(8)
  assert strokes.count('0') == 2
  draw(9, 43.)
  assert frames[-1].display_speed_kph == 43. and renderer._held_speed_kph is None


def test_no_initial_value_no_revival_across_gaps_or_other_cars(screen):
  draw, renderer, strokes, messages, *_ = screen
  draw(0)
  assert strokes == ['--'] and messages
  draw(1, 31., 5.)
  draw(2, connected=False)
  assert strokes == ['--'] and messages
  assert not draw(3).fields
  draw(4, 13., -3.)
  assert not draw(5, pv5=False).fields and strokes == ['--']
  assert not draw(6).fields and strokes == ['--']
  draw(7, 12., -7.)
  assert not draw(1).fields and strokes == ['--']


def test_original_motion_timestamp_caps_speed_even_with_few_misses(screen):
  draw, renderer, strokes, messages, *_ = screen
  draw(0, 51., age=.24)
  draw(1)
  assert strokes[0] == '51'
  draw(2)
  assert strokes == ['--'] and messages


def test_nav_only_repeats_digits_not_gear_or_lead(screen):
  draw, renderer, _, messages, _, frames = screen
  renderer.set_screen_mode(hud.CLUSTER_SCREEN_MODE_NAV_DRIVE)
  draw(0, 73.)
  draw(1)
  messages.clear()
  _draw_vehicle_info(renderer, frames[-1], False, renderer._current_theme())
  assert messages == ['73', 'km/h']


def test_mix_slow_and_fast_readouts_without_changing_live_history(screen):
  draw, renderer, strokes, messages, history, _ = screen
  draw(0, 70., 26., soc=75., regen=62.)
  for tick in range(1, 51):
    shown = draw(tick, 70. + tick, -2. if tick == 25 else None)
    assert shown.value('can_soc_235_percent') == 75. and shown.value('can_regen_limit_kw') == 62.
    assert history[-1].value('can_soc_235_percent') is history[-1].value('can_regen_limit_kw') is None
    if tick == 25:
      assert shown.value('can_pack_power_kw') == -2.
    elif tick > 5 and not 25 < tick <= 30:
      assert shown.value('can_pack_power_kw') is None
  shown = draw(51, 0., 0., soc=0., regen=0.)
  assert shown.value('can_soc_235_percent') == shown.value('can_regen_limit_kw') == shown.value('can_pack_power_kw') == 0.
  assert renderer._held_speed_kph is None


def test_link_gap_between_draws_drops_slow_cache_even_without_disconnect_frame(screen):
  draw, *_ = screen
  draw(0, 13., soc=76., regen=50.)
  assert draw(1, 15.).value('can_soc_235_percent') == 76.
  assert not draw(14, 15.).fields
