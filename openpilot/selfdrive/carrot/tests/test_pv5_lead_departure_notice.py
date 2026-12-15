from types import SimpleNamespace as NS

from openpilot.selfdrive.controls.lib.pv5_lead_departure_notice import Pv5LeadDepartureNotice


BASE = 10_000_000_000


def state(t, *, active=False, stamp=None, standstill=True, speed=0.0, gear=2):
  return NS(gearShifter=gear, standstill=standstill, vEgo=speed,
            pv5LeadDepartureMonoTime=BASE + t if stamp is None else stamp,
            pv5LeadDepartureActive=active)


def radar(t, distance, *, track=7, v_rel=1.0, front_stamp=None, status=True, is_radar=True):
  return NS(pv5FrontScanMonoTime=0 if front_stamp is None else front_stamp,
            leadOne=NS(status=status, radar=is_radar, radarTrackId=track, dRel=distance, vRel=v_rel))


def low(detector, t, distance=5.0):
  return detector.update(BASE + t, BASE + t, BASE + t, state(t), radar(t, distance), enabled=True)


def high(detector, t, distance):
  return detector.update(BASE + t, BASE + t, BASE + t, state(t, active=True), radar(t, distance), enabled=True)


def test_requires_low_then_fresh_high_and_same_receding_radar_track():
  detector = Pv5LeadDepartureNotice()
  # A process/service starting while the OEM bit is already high cannot alert.
  assert not high(detector, 0, 5.0)
  low(detector, 50_000_000)
  assert not high(detector, 100_000_000, 5.0)
  assert not high(detector, 200_000_000, 5.8)
  assert not high(detector, 300_000_000, 6.6)
  assert high(detector, 400_000_000, 7.0)
  assert not high(detector, 450_000_000, 8.0)


def test_duplicate_signal_notice_consumes_stop_even_across_invalid_service():
  detector = Pv5LeadDepartureNotice()
  low(detector, 0)
  assert not detector.update(BASE + 50_000_000, BASE + 50_000_000, BASE + 50_000_000,
                             state(50_000_000, active=True), radar(50_000_000, 5.),
                             enabled=True, duplicate_notice=True)
  assert not detector.update(BASE + 400_000_000, BASE + 400_000_000, BASE + 400_000_000,
                             state(400_000_000, active=True), radar(400_000_000, 8.),
                             enabled=False)
  assert not high(detector, 500_000_000, 9.0)


def test_stale_or_invalid_sample_requires_a_new_observed_low():
  detector = Pv5LeadDepartureNotice()
  low(detector, 0)
  stale = state(400_000_000, active=True, stamp=BASE)
  assert not detector.update(BASE + 400_000_000, BASE + 400_000_000, BASE + 400_000_000,
                             stale, radar(400_000_000, 8.), enabled=True)
  assert not high(detector, 500_000_000, 9.0)
  low(detector, 550_000_000)
  assert not high(detector, 600_000_000, 5.0)
  assert not high(detector, 700_000_000, 5.7)
  assert not high(detector, 800_000_000, 6.5)
  assert high(detector, 900_000_000, 7.0)


def test_rejects_track_switch_nonreceding_lead_non_drive_and_moving_ego():
  detector = Pv5LeadDepartureNotice()
  low(detector, 0)
  assert not high(detector, 50_000_000, 5.0)
  assert not detector.update(BASE + 300_000_000, BASE + 300_000_000, BASE + 300_000_000,
                             state(300_000_000, active=True),
                             radar(300_000_000, 7.0, track=8), enabled=True)
  assert not detector.update(BASE + 600_000_000, BASE + 600_000_000, BASE + 600_000_000,
                             state(600_000_000, active=True),
                             radar(600_000_000, 8.0, track=8, v_rel=-0.2), enabled=True)
  assert not detector.update(BASE + 700_000_000, BASE + 700_000_000, BASE + 700_000_000,
                             state(700_000_000, active=True, gear=1),
                             radar(700_000_000, 9.0), enabled=True)
  assert not detector.update(BASE + 800_000_000, BASE + 800_000_000, BASE + 800_000_000,
                             state(800_000_000, active=True, standstill=False, speed=1.0),
                             radar(800_000_000, 10.0), enabled=True)


def test_missing_lead_and_stale_front_scan_break_confirmation():
  detector = Pv5LeadDepartureNotice()
  low(detector, 0)
  assert not high(detector, 50_000_000, 5.0)
  no_lead = radar(200_000_000, 5.0, status=False)
  assert not detector.update(BASE + 200_000_000, BASE + 200_000_000, BASE + 200_000_000,
                             state(200_000_000, active=True), no_lead, enabled=True)
  assert not high(detector, 350_000_000, 6.8)
  stale_radar = radar(400_000_000, 7.2, front_stamp=BASE)
  assert not detector.update(BASE + 400_000_000, BASE + 400_000_000, BASE + 400_000_000,
                             state(400_000_000, active=True), stale_radar, enabled=True)


if __name__ == "__main__":
  for test in (test_requires_low_then_fresh_high_and_same_receding_radar_track,
               test_duplicate_signal_notice_consumes_stop_even_across_invalid_service,
               test_stale_or_invalid_sample_requires_a_new_observed_low,
               test_rejects_track_switch_nonreceding_lead_non_drive_and_moving_ego,
               test_missing_lead_and_stale_front_scan_break_confirmation):
    test()
  print("5 PV5 lead-departure notice cases passed")
