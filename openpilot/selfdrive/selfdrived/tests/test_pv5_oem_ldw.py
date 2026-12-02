"""Check Comma OEM LDW on the actual message schema without device services."""
import time
from types import SimpleNamespace

import numpy as np
import pytest

from openpilot.cereal import car, log
from openpilot.common import pv5_parked_dashcam
from openpilot.common.pv5_lane_departure_alert import (
  MODEL_LDW_ALERT, OEM_LDW_ALERT, OEM_LDW_TITLES, OEM_LDW_BSD_CRITICAL_ALERT, oem_ldw_bsd_critical_fresh,
)
from openpilot.selfdrive.selfdrived.alertmanager import AlertManager
from openpilot.selfdrive.selfdrived.events import ET, Events
from openpilot.selfdrive.selfdrived import selfdrived
from openpilot.selfdrive.selfdrived.selfdrived import SelfdriveD
from openpilot.selfdrive.ui.soundd import Soundd


NOW = 4_000_000_000
BOOT_NOW = 9_000_000_000
EventName = log.OnroadEvent.EventName
AudibleAlert = car.CarControl.HUDControl.AudibleAlert


@pytest.fixture
def lane_events(monkeypatch):
  monkeypatch.setattr(time, "monotonic_ns", lambda: NOW)
  monkeypatch.setattr(selfdrived, "boot_time_ns", lambda: BOOT_NOW)
  model = SimpleNamespace(leftLaneDeparture=False, rightLaneDeparture=False)

  class Messages:
    valid = {"driverAssistance": True}
    frame = 28

    def __getitem__(self, key):
      assert key == "driverAssistance"
      return model

  driving = SimpleNamespace(is_ldw_enabled=True, sm=Messages(), AM=AlertManager(), events=Events(),
                            pv5_oem_ldw_supported=True, car_state_mono_time=NOW, car_state_valid=True,
                            oem_ldw_side=0, oem_ldw_episode=0, model_ldw_active=False, model_ldw_overlap=False,
                            oem_ldw_bsd_side=0, oem_ldw_bsd_until=0, oem_ldw_escalated=False)
  cs = car.CarState.new_message(canValid=True)

  def step():
    driving.events.clear()
    SelfdriveD.update_lane_departure_events(driving, cs)
    return set(driving.events.names)

  return driving, model, cs, step


@pytest.mark.parametrize(("left", "right", "side"), [(True, False, 1), (False, True, 2), (True, True, 3)])
def test_direction_and_stale_release(lane_events, left, right, side):
  driving, _, cs, step = lane_events
  cs.pv5OemLaneDepartureLeft = left
  cs.pv5OemLaneDepartureRight = right
  driving.is_ldw_enabled = False
  assert step() == {EventName.pv5OemLaneDeparture}
  assert driving.oem_ldw_side == side and OEM_LDW_TITLES[side]
  assert driving.oem_ldw_episode == NOW
  driving.AM.alerts[OEM_LDW_ALERT] = object()

  driving.car_state_mono_time -= pv5_parked_dashcam.FRESH_NS
  assert not step()
  assert not driving.AM.alerts and driving.oem_ldw_episode == driving.oem_ldw_side == 0


def test_oem_alert_is_display_only_and_yields_to_driver_monitoring(lane_events):
  driving, _, cs, step = lane_events
  cs.pv5OemLaneDepartureLeft = True
  assert step() == {EventName.pv5OemLaneDeparture}
  frame = driving.sm.frame
  driving.AM.add_many(frame, driving.events.create_alerts([ET.PERMANENT]))
  driving.AM.process_alerts(frame, set())
  selected = driving.AM.current_alert
  assert selected.alert_type == OEM_LDW_ALERT
  assert selected.visual_alert == car.CarControl.HUDControl.VisualAlert.none
  assert selected.audible_alert == AudibleAlert.none

  driving.events.add(EventName.driverDistracted1)
  driving.AM.add_many(frame + 1, driving.events.create_alerts([ET.PERMANENT]))
  driving.AM.process_alerts(frame + 1, set())
  assert driving.AM.current_alert.alert_type == "driverDistracted1/permanent"


@pytest.mark.parametrize("model_first", [False, True])
def test_original_model_warning_retains_can_visual_and_only_one_cue(lane_events, model_first):
  driving, model, cs, step = lane_events
  if model_first:
    model.leftLaneDeparture = True
    assert step() == {EventName.ldw}
    driving.AM.alerts[MODEL_LDW_ALERT] = SimpleNamespace(active=lambda frame: True)

  cs.pv5OemLaneDepartureLeft = True
  assert step() == ({EventName.pv5OemLaneDeparture, EventName.ldw} if model_first else {EventName.pv5OemLaneDeparture})
  model.leftLaneDeparture = True
  assert step() == {EventName.ldw, EventName.pv5OemLaneDeparture}
  if model_first:
    assert MODEL_LDW_ALERT in driving.AM.alerts

  state = log.SelfdriveState.new_message(
    alertType=MODEL_LDW_ALERT, alertText1="Lane Departure Detected", alertHudVisual="ldw", alertSound="prompt")
  SelfdriveD.apply_oem_ldw_alert(driving, state)
  assert state.alertText1 == OEM_LDW_TITLES[1] and state.alertHudVisual == "ldw"
  assert state.alertSound == ("prompt" if model_first else "none")
  assert state.pv5OemLaneDepartureEpisode == (0 if model_first else NOW)

  cs.pv5OemLaneDepartureLeft = False
  assert step() == {EventName.ldw}
  state.alertText1 = "Lane Departure Detected"
  state.alertSound = "prompt"
  SelfdriveD.apply_oem_ldw_alert(driving, state)
  assert state.alertText1 == "Lane Departure Detected" and state.alertHudVisual == "ldw"
  assert state.alertSound == ("prompt" if model_first else "none")
  assert not state.pv5OemLaneDepartureEpisode

  model.leftLaneDeparture = False
  assert not step()
  model.leftLaneDeparture = True
  assert step() == {EventName.ldw}
  assert not driving.model_ldw_overlap

  driving.pv5_oem_ldw_supported = False
  cs.pv5OemLaneDepartureLeft = True
  assert step() == {EventName.ldw}


@pytest.mark.parametrize("preempt", [False, True])
def test_sound_edge_is_consumed_once_even_if_preempted(preempt):
  state = log.SelfdriveState.new_message(alertStatus="userPrompt",
                                        alertType="fcw/permanent" if preempt else OEM_LDW_ALERT,
                                        pv5OemLaneDepartureEpisode=NOW)

  class Messages:
    valid = {"selfdriveState": True}
    updated = {"selfdriveState": True}
    logMonoTime = {"selfdriveState": NOW}

    def __getitem__(self, key):
      if key == "selfdriveState":
        return state
      assert key == "carrotMan"
      return SimpleNamespace(leftSec=100)

  sm = Messages()
  snd = Soundd.__new__(Soundd)
  snd._oem_ldw_episode = 0
  snd.current_alert = AudibleAlert.none
  snd.current_alert_type = ""
  snd.current_sound_frame = 0
  snd.current_volume = 1.
  snd.carrot_count_down = 100
  snd.loaded_sounds = {
    AudibleAlert.prompt: np.ones(3, dtype=np.float32),
    AudibleAlert.warningImmediate: -np.ones(3, dtype=np.float32),
  }

  snd.update_oem_ldw_audio(sm, 4.25)
  assert snd.current_alert == AudibleAlert.none and snd._oem_ldw_episode == 0
  snd.update_oem_ldw_audio(sm, 4.10)
  np.testing.assert_array_equal(snd.get_sound_data(4), [0., 0., 0., 0.] if preempt else [1., 1., 1., 0.])
  state.alertType = OEM_LDW_ALERT
  snd.update_oem_ldw_audio(sm, 4.10)
  np.testing.assert_array_equal(snd.get_sound_data(4), np.zeros(4))

  snd.update_alert(AudibleAlert.none)
  state.pv5OemLaneDepartureEpisode += 300_000_000
  sm.logMonoTime["selfdriveState"] += 300_000_000
  snd.update_oem_ldw_audio(sm, 4.40)
  np.testing.assert_array_equal(snd.get_sound_data(1), [1.])

  state.alertStatus = "critical"
  state.alertType = "fcw/permanent"
  state.alertSound = "warningImmediate"
  snd.get_audible_alert(sm)
  np.testing.assert_array_equal(snd.get_sound_data(3), [-1., -1., -1.])



def selected_state(driving):
  frame = driving.sm.frame
  driving.AM.add_many(frame, driving.events.create_alerts([ET.PERMANENT]))
  driving.AM.process_alerts(frame, set())
  alert = driving.AM.current_alert
  state = log.SelfdriveState.new_message(
    alertType=alert.alert_type, alertText1=alert.alert_text_1, alertText2=alert.alert_text_2,
    alertHudVisual=alert.visual_alert, alertSize=alert.alert_size, alertStatus=alert.alert_status, alertSound=alert.audible_alert)
  SelfdriveD.apply_oem_ldw_alert(driving, state)
  driving.sm.frame += 1
  return state


@pytest.mark.parametrize(("ldw", "bsd", "side"), [
  (1, 2, 0), (2, 1, 0), (3, 1, 1), (1, 3, 1), (2, 3, 2), (3, 3, 3), (0, 3, 0), (3, 0, 0),
])
def test_critical_direction_requires_fresh_same_side_oem_bsd(lane_events, ldw, bsd, side):
  driving, _, cs, step = lane_events
  cs.pv5OemLaneDepartureLeft, cs.pv5OemLaneDepartureRight = bool(ldw & 1), bool(ldw & 2)
  cs.pv5OemBlindspotLeft, cs.pv5OemBlindspotRight = bool(bsd & 1), bool(bsd & 2)
  cs.pv5OemBlindspotValid = True
  cs.pv5OemBlindspotMonoTime = BOOT_NOW - 10_000_000
  cs.leftBlindspot = cs.rightBlindspot = True  # Derived/predicted signals must not escalate.
  step()
  state = selected_state(driving)
  assert driving.oem_ldw_bsd_side == side
  assert (state.alertType == OEM_LDW_BSD_CRITICAL_ALERT) == bool(side)
  assert state.alertHudVisual == "none"
  if side:
    assert state.alertStatus == "critical" and state.alertSize == "full" and state.alertSound == "warningSoft"
    assert state.pv5OemLdwBsdUntil == NOW + 140_000_000
    assert ["", "왼쪽", "오른쪽", "양쪽"][side] in state.alertText1 and "사각지대" in state.alertText2
    assert not state.pv5OemLaneDepartureEpisode
  else:
    assert state.pv5OemLdwBsdUntil == 0


@pytest.mark.parametrize("bad", ["stale", "future", "invalid_bsd", "invalid_can", "invalid_car_state"])
def test_combined_alert_clears_immediately_and_preserves_existing_can_warning(lane_events, bad):
  driving, model, cs, step = lane_events
  model.leftLaneDeparture = True
  step()
  baseline = selected_state(driving)
  assert baseline.alertType == MODEL_LDW_ALERT and baseline.alertHudVisual == "ldw" and baseline.alertSound == "prompt"

  cs.pv5OemLaneDepartureLeft = cs.pv5OemBlindspotLeft = cs.pv5OemBlindspotValid = True
  cs.pv5OemBlindspotMonoTime = BOOT_NOW
  step()
  critical = selected_state(driving)
  assert critical.alertType == OEM_LDW_BSD_CRITICAL_ALERT and critical.alertHudVisual == baseline.alertHudVisual

  if bad == "stale":
    cs.pv5OemBlindspotMonoTime -= 150_000_000
  elif bad == "future":
    cs.pv5OemBlindspotMonoTime += 1
  elif bad == "invalid_bsd":
    cs.pv5OemBlindspotValid = False
  elif bad == "invalid_can":
    cs.canValid = False
  else:
    driving.car_state_valid = False
  step()
  fallback = selected_state(driving)
  assert fallback.alertType == MODEL_LDW_ALERT and fallback.alertHudVisual == baseline.alertHudVisual
  assert fallback.alertSound == "none"  # Escalation is the audible cue for this overlap.
  assert fallback.pv5OemLdwBsdUntil == 0 and fallback.pv5OemLaneDepartureEpisode == 0


@pytest.mark.parametrize("higher", [EventName.driverDistracted2, EventName.driverUnresponsive3, EventName.fcw, EventName.stockAeb])
def test_combined_warning_yields_to_higher_priority(lane_events, higher):
  driving, _, cs, step = lane_events
  cs.pv5OemLaneDepartureLeft = cs.pv5OemBlindspotLeft = cs.pv5OemBlindspotValid = True
  cs.pv5OemBlindspotMonoTime = BOOT_NOW
  step()
  driving.events.add(higher)
  state = selected_state(driving)
  name = next(name for name, value in EventName.schema.enumerants.items() if value == higher)
  assert state.alertType == f"{name}/permanent"
  assert state.pv5OemLdwBsdUntil > NOW



def test_combined_audio_escalates_continues_and_stops_without_normal_retrigger(lane_events, monkeypatch):
  driving, _, cs, step = lane_events
  cs.pv5OemLaneDepartureLeft = True
  step()
  ordinary = selected_state(driving)

  class AudioMessages(dict):
    valid = {"selfdriveState": True}
    updated = {"selfdriveState": True, "carrotMan": False}
    logMonoTime = {"selfdriveState": NOW}
    recv_time = {"selfdriveState": time.monotonic()}

  sm = AudioMessages(selfdriveState=ordinary, carrotMan=SimpleNamespace(leftSec=100))
  snd = Soundd.__new__(Soundd)
  snd._oem_ldw_episode = snd._oem_ldw_bsd_until = 0
  snd.current_alert = AudibleAlert.none
  snd.current_alert_type = ""
  snd.current_sound_frame = 0
  snd.current_volume = 0.2
  snd.carrot_count_down = 100
  snd.loaded_sounds = {
    AudibleAlert.prompt: np.full(4, 0.5, dtype=np.float32),
    AudibleAlert.warningSoft: np.array([0.25, -0.25], dtype=np.float32),
  }
  snd.critical_gains = {AudibleAlert.warningSoft: 4.0}
  snd.update_oem_ldw_audio(sm, 4.0)
  np.testing.assert_allclose(snd.get_sound_data(1), [0.1])

  cs.pv5OemBlindspotLeft = cs.pv5OemBlindspotValid = True
  cs.pv5OemBlindspotMonoTime = BOOT_NOW
  step()
  critical = selected_state(driving)
  sm["selfdriveState"] = critical
  assert oem_ldw_bsd_critical_fresh(sm, NOW)
  snd.current_volume = 0.0
  snd.get_audible_alert(sm)
  snd.update_oem_ldw_audio(sm, 4.0)
  np.testing.assert_array_equal(snd.get_sound_data(5), [1., -1., 1., -1., 1.])
  snd.get_audible_alert(sm)
  np.testing.assert_array_equal(snd.get_sound_data(3), [-1., 1., -1.])

  # The audio callback also obeys the deadline between main-thread passes.
  monkeypatch.setattr(time, "monotonic_ns", lambda: critical.pv5OemLdwBsdUntil - 30_000)
  np.testing.assert_array_equal(snd.get_sound_data(3), [1., 0., 0.])
  monkeypatch.setattr(time, "monotonic_ns", lambda: critical.pv5OemLdwBsdUntil)
  assert not oem_ldw_bsd_critical_fresh(sm, critical.pv5OemLdwBsdUntil)
  np.testing.assert_array_equal(snd.get_sound_data(3), [0., 0., 0.])
  sm.updated["selfdriveState"] = False
  snd.get_audible_alert(sm)
  assert snd.current_alert == AudibleAlert.none

  cs.pv5OemBlindspotValid = False
  step()
  sm["selfdriveState"] = selected_state(driving)
  sm.updated["selfdriveState"] = True
  assert sm["selfdriveState"].alertType == OEM_LDW_ALERT
  assert sm["selfdriveState"].pv5OemLaneDepartureEpisode == 0
  snd.get_audible_alert(sm)
  snd.update_oem_ldw_audio(sm, 4.15)
  np.testing.assert_array_equal(snd.get_sound_data(3), [0., 0., 0.])
