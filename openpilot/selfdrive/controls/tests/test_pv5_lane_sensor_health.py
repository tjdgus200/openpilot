from types import SimpleNamespace as NS

import pytest

from openpilot.selfdrive.controls.lib.desire_lib.pv5_blinker import pv5_lane_change_sensors_valid


class Messages(dict):
  pass


NOW = 1_000_000_000


@pytest.fixture
def messages():
  sm = Messages(carState=NS(canValid=True, vehicleSensorsInvalid=False, gearShifter='drive', vEgo=15.,
                            pv5OemBlindspotValid=True, pv5OemBlindspotMonoTime=NOW),
                radarState=NS(pv5FrontScanMonoTime=NOW, radarErrors=NS(canError=False, radarFault=False,
                                                                       wrongConfig=False, radarUnavailableTemporary=False)))
  sm.alive = {'radarState': True}
  sm.valid = {'radarState': True}
  return sm


@pytest.mark.parametrize('service,field', [('carState', 'pv5OemBlindspotMonoTime'), ('radarState', 'pv5FrontScanMonoTime')])
@pytest.mark.parametrize('stamp,expected', [(NOW, True), (NOW - 150_000_000, True), (NOW - 150_000_001, False),
                                             (0, False), (NOW + 1, False)])
def test_source_age_even_when_publications_are_alive(messages, service, field, stamp, expected):
  setattr(messages[service], field, stamp)
  assert pv5_lane_change_sensors_valid(messages, NOW) is expected


@pytest.mark.parametrize('flag', ['canError', 'radarFault', 'wrongConfig', 'radarUnavailableTemporary'])
def test_radar_errors_block(messages, flag):
  setattr(messages['radarState'].radarErrors, flag, True)
  assert not pv5_lane_change_sensors_valid(messages, NOW)


@pytest.mark.parametrize('field,value', [('gearShifter', 'park'), ('canValid', False), ('vehicleSensorsInvalid', True),
                                          ('pv5OemBlindspotValid', False), ('vEgo', float('nan'))])
def test_invalid_car_data_blocks(messages, field, value):
  setattr(messages['carState'], field, value)
  assert not pv5_lane_change_sensors_valid(messages, NOW)


@pytest.mark.parametrize('status', ['alive', 'valid'])
def test_radar_service_required(messages, status):
  getattr(messages, status)['radarState'] = False
  assert not pv5_lane_change_sensors_valid(messages, NOW)
