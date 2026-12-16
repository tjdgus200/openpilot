from types import SimpleNamespace as NS

import pytest

from openpilot.selfdrive.carrot.radar_motion import DPathRadarController


def pair(enabled=True, pv5=True, yaw=0.0, measured=True, closing=False):
  controller = DPathRadarController(enable_radar_tracks=3, pv5_refinements=pv5, check_lead_pair=enabled,
                                    enable_vision_transition=True)
  model = NS(position=NS(x=(0., 100.), y=(0., 0.)),
             leadsV3=(NS(prob=0.999, x=(10.92,), y=(0.28,), v=(3.45,), xStd=(1.0,), yStd=(0.22,), vStd=(0.35,)),))
  for i in range(21):
    pts = [NS(track_id=k, d_rel=d + vr * i * 0.05, y_rel=y, v_rel=vr, measured=valid, source="frontRadar",
              a_rel=0., v_lead=3.2 + vr, a_lead=0., yv_rel=0., j_lead=0., trackState=2)
           for k, d, y, vr, valid in ((55, 7., -1.45, -1. if closing else 1.4, True), (38, 15., 0., -0.2, measured))]
    yield controller.update(time_s=10. + i * 0.05, radar_points=pts, v_ego=3.2, model=model, yaw_rate_rad_s=yaw)


def test_pv5_pair_is_bounded_and_preserves_both_mpc_leads():
  on, off = list(pair()), list(pair(enabled=False))
  assert any(x.pv5_lead_ambiguous for x in on)
  assert not any(x.pv5_lead_ambiguous for x in off + on[:4] + on[-2:])
  for x, y in zip(on, off, strict=True):
    assert (x.lead_one, x.lead_two) == (y.lead_one, y.lead_two)


@pytest.mark.parametrize("case", [dict(pv5=False), dict(yaw=0.2), dict(measured=False), dict(closing=True)])
def test_skip_unconfirmed_or_urgent_pairs(case):
  assert not any(x.pv5_lead_ambiguous for x in pair(**case))
