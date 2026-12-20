"""Shared v1.0 lead trajectory, input validity and acceleration cap regressions."""
from types import SimpleNamespace as NS
from unittest.mock import patch
import numpy as np
import pytest

from openpilot.selfdrive.controls.lib.lead_fusion import LeadLimit, trajectory, GRID, DT
from openpilot.selfdrive.controls.lib.longitudinal_mode import ModelLongitudinal


def pair():
  lead = NS(status=True, dRel=40., vLead=15., aLeadK=-1., aLeadTau=1.5, modelProb=.9, radar=True, yRel=0.)
  eye = NS(prob=.9, a=[0., 1., 1., 1., 1., 1.], x=[41.52], y=[0.], v=[15.])
  return lead, eye


def test_model_residual():
  lead, eye = pair()
  xv, matched = trajectory(lead, eye, 10.)
  assert matched
  accel = np.minimum(GRID / 2., 1.) - np.exp(-GRID / 2.)
  np.testing.assert_allclose(xv[:, 1], 15. + np.cumsum(DT * accel))
  np.testing.assert_allclose(xv[:, 0], 40. + np.cumsum(DT * xv[:, 1]))


@pytest.mark.parametrize("field,value", [('prob', .5), ('prob', .8), ('x', [5.]), ('y', [5.]), ('v', [40.]),
                                         ('a', []), ('a', [np.nan] * 6), ('x', [np.nan])])
def test_unmatched_uses_radar(field, value):
  lead, eye = pair()
  setattr(eye, field, value)
  xv, matched = trajectory(lead, eye, 10.)
  assert not matched
  np.testing.assert_array_equal(xv, trajectory(lead, None, 10.)[0])


def test_pessimistic_fallback_and_bad_measurement():
  lead, eye = pair()
  lead.dRel, eye.x, lead.aLeadK = 5., [6.52], 0.
  xv, matched = trajectory(lead, eye, 30.)
  assert matched
  np.testing.assert_array_equal(xv, trajectory(lead, None, 30.)[0])
  lead.vLead = np.nan
  with pytest.raises(ValueError):
    trajectory(lead, eye, 30.)


class Messages(dict):
  def all_checks(self, keys):
    return True


def inputs():
  lead, eye = pair()
  faults = NS(canError=False, radarFault=False, wrongConfig=False, radarUnavailableTemporary=False)
  cs = NS(vEgo=15., aEgo=0., gearShifter='drive', canValid=True, canTimeout=False, vCruise=100., vCluRatio=1.,
          gasPressed=False, brakePressed=False, softHoldActive=False, carrotCruise=False, stockFcw=False, stockAeb=False)
  md = NS(timestampEof=950000000, leadsV3=[eye], _has=lambda k: True, action=NS(desiredAcceleration=-.5, shouldStop=False))
  rs = NS(mdMonoTime=1000000000, leadOne=lead, leadTwo=NS(status=False), pv5LeadAmbiguous=False, radarErrors=faults)
  sm = Messages(carState=cs, modelV2=md, radarState=rs, controlsState=NS(longControlState='pid'),
                selfdriveState=NS(active=True, personality='standard'), driverMonitoringState=NS(),
                longitudinalPlan=NS(longitudinalControlMode=2, signalAssistAction=0, allowBrake=True, allowThrottle=True, modelMonoTime=1000000000,
                                    fusionLeadPresent=True, fusionLeadSourceTime=950000000, fusionLeadAccel=-1.8, fusionLeadStop=False,
                                    shouldStop=False, fcw=False))
  sm.logMonoTime = dict.fromkeys(sm, 1000000000)
  sm.valid = dict.fromkeys(sm, True)
  return sm


def test_cap_and_fallback():
  sm = inputs()
  selector = ModelLongitudinal(145, fusion=True)
  selector.stamp, selector.ready, selector.accel = 1000000000, True, -.5

  def choose():
    return selector.longitudinal(sm, 1010000000, False, (-4., 2.5))

  assert choose()[0].aTarget == -1.8 and selector.limited
  selector.accel = -2.
  assert choose()[0].aTarget == -2. and not selector.limited
  selector.accel = -.5
  lp = sm['longitudinalPlan']
  lp.fcw = True
  assert choose() == (lp, (-4., -1.8), False)
  lp.fcw = False
  lp.fusionLeadStop = True
  assert choose()[0].shouldStop
  lp.fusionLeadPresent = False
  assert choose()[0].aTarget == -.5
  lp.fusionLeadSourceTime = 0
  assert choose() == (lp, (-4., -.5), False)
  lp.fusionLeadSourceTime, lp.fusionLeadAccel = 950000000, np.nan
  assert choose() == (lp, (-4., -.5), False)
  sm['carState'].gasPressed = True
  assert choose() is None


def test_timestamps_pedal_duplicate_and_fault():
  from unittest.mock import Mock
  sm = inputs()
  m = Mock(params=np.zeros((13, 8)), prev_a=np.zeros(13), last_solve_ok=True, x_sol=np.zeros((13, 3)),
           v_solution=np.full(13, 15.), a_solution=np.zeros(13))
  mod = NS(LongitudinalMpc=lambda: m, T_IDXS=GRID)
  with patch.dict('sys.modules', {'openpilot.selfdrive.controls.lib.longitudinal_mpc_lib.long_mpc': mod}):
    limit = LeadLimit(NS(longitudinalActuatorDelay=.5))
  limit.remember(sm)
  limit.update(sm, 1010000000)
  assert limit.result[4]
  limit.update(sm, 1010000000)
  m.run.assert_called_once()
  sm['carState'].gasPressed = True
  limit.update(sm, 1010000000)
  assert limit.result is None
  sm['carState'].gasPressed = False
  limit.update(sm, 1010000000)
  assert limit.result is None
  sm['radarState'].radarErrors.radarFault = True
  limit.update(sm, 1010000000)
  assert not limit.stamp and limit.result is None
  sm['radarState'].radarErrors.radarFault = False
  m.last_solve_ok = False
  limit.update(sm, 1010000000)
  assert limit.result is None
  m.last_solve_ok = True
  limit.update(sm, 1250000000)
  assert limit.result is None


def test_existing_event_and_radar_schema_with_common_modes():
  from openpilot.cereal import log

  assert log.OnroadEvent.EventName.pv5LeadDeparted == 140
  radar = log.RadarState.new_message()
  radar.pv5LeadAmbiguous = True
  with log.RadarState.from_bytes(radar.to_bytes()) as received:
    assert received.pv5LeadAmbiguous
  assert log.LongitudinalPlan.new_message().longitudinalControlMode == 1
  assert log.ControlsState.new_message().longitudinalControlMode == 1
