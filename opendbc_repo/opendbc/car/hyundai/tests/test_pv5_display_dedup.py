from types import SimpleNamespace
from unittest.mock import Mock

from opendbc.can import CANPacker
from opendbc.car import structs
from opendbc.car.hyundai import pv5_hyundaicanfd as fd
from opendbc.car.hyundai.tests.test_scc_lead import make_cs
from opendbc.car.hyundai.values import CAR, HyundaiFlags
from openpilot.cereal import log


def test_same_tick_display_reuse_preserves_frames_and_filter_cadence(monkeypatch):
  monkeypatch.setattr(fd, "Params", lambda: SimpleNamespace(get_int=lambda key: 0, get=lambda key: "0"))
  bus = SimpleNamespace(ECAN=0, CAM=2)
  cp = SimpleNamespace(carFingerprint=CAR.KIA_PV5, notCar=False, flags=HyundaiFlags.CAMERA_SCC)
  cc = SimpleNamespace(enabled=True, latActive=True)
  hud = structs.CarControl().hudControl
  jerk = SimpleNamespace(carrot_cruise=0, jerk_u=1.4, jerk_l=2.0)

  def radar(y):
    return log.RadarState.new_message(leadOne={"status": True, "dRel": 25., "yRel": y, "vRel": 0.1}).as_reader()

  model = log.ModelDataV2.new_message(position={"x": [0., 50.], "y": [0., 1.]}).as_reader()
  packers = [CANPacker("hyundai_canfd_generated") for _ in range(2)]
  cs = make_cs(None)
  cs.out.leftBlinker = cs.out.rightBlinker = False
  cs.lfahda_cluster = cs.cruise_buttons_msg = cs.adrv_0x161 = cs.adrv_0x200 = cs.adrv_0x1ea = None
  cs.ccnc_0x162 = {name: 0 for name in packers[0].dbc.name_to_msg["CCNC_0x162"].sigs}
  cs.ccnc_0x162.update(FF_DETECT=12, FF_DISTANCE=25., FF_LATERAL=1.9)
  cs.modelV2 = model

  reference, candidate = fd.DisplayLeadLateralFilter(), fd.DisplayLeadLateralFilter()
  expected = []
  for frame, state in enumerate([radar(-0.5)] + [radar(-2.5)] * 9 + [None, radar(-1.5)]):
    cs.radarState = state
    raw = reference.update(state, model)

    def send(packer, **display):
      ccnc = fd.create_ccnc_messages(cp, packer, bus, frame, cc, cs, hud, 0., False, False, 0, False, 0, 0, **display)
      scc = fd.create_acc_control_scc2(packer, bus, cc.enabled, -0.5, -0.8, False, False, 80., hud, jerk, cs, **display)
      return ccnc, scc

    before = send(packers[0], hud_lateral=raw)
    selected = Mock(wraps=fd._display_lead)
    geometry = Mock(wraps=fd._display_lead_lateral)
    filtered = Mock(wraps=candidate.filter.update)
    with monkeypatch.context() as patch:
      patch.setattr(fd, "_display_lead", selected)
      patch.setattr(fd, "_display_lead_lateral", geometry)
      patch.setattr(candidate.filter, "update", filtered)
      display = candidate.update_display(state, model)
      assert send(packers[1], hud_lead=display) == before
    assert selected.call_count == 1
    assert geometry.call_count == filtered.call_count == int(state is not None)
    expected.append(display.lateral)
    assert display.lateral == raw

  assert expected[0] == 0.0
  assert all(a < b for a, b in zip(expected[1:9], expected[2:10]))
  assert expected[10] == 0.0
  assert expected[11] == 1.0
  assert packers[0].counters == packers[1].counters
