"""Check the managed PV5 BLE scheduler with native CAN battery fields."""
import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest

from openpilot.selfdrive.carrot import obd_battery, obd_debug
from test_obd_battery import coolant_payload, payload, response


def test_live_battery_polls_only_shared_dids_with_saved_confirmations(monkeypatch):
  import jeepney.io.asyncio

  now = 100.
  commands, snapshots = [], []
  config = {'version': 1, 'address': '00:11:22:33:44:55',
            'confirmed_fields': ['cell_voltages_v', 'module_temps_c', 'soc_percent']}

  @asynccontextmanager
  async def router(_):
    yield None

  class Link:
    def __init__(self, *_):
      pass

    async def connect(self):
      pass

    async def command(self, command):
      commands.append(command)
      return response({'220101': payload(), '220106': coolant_payload()}[command])

    async def close(self):
      return True

  async def advance(delay):
    nonlocal now
    assert obd_battery.REQUEST_GAP_MIN <= delay <= obd_battery.POWER_PERIOD
    now += delay
    if now >= 105.:
      raise asyncio.CancelledError

  def forbid_monitor():
    pytest.fail('Duplicate cell requests must not subscribe to carState')

  def record(state, values=None, *_, **__):
    if state == 'receiving':
      snapshots.append(values.copy())

  monkeypatch.setattr(jeepney.io.asyncio, 'open_dbus_router', router)
  monkeypatch.setattr(obd_debug, 'Control', lambda: SimpleNamespace(active=lambda _: None))
  monkeypatch.setattr(obd_battery, 'time', SimpleNamespace(monotonic=lambda: now))
  monkeypatch.setattr(obd_battery, 'Link', Link)
  monkeypatch.setattr(obd_battery, 'read_json', lambda _: config)
  monkeypatch.setattr(obd_battery, 'vehicle_monitor', forbid_monitor)
  monkeypatch.setattr(obd_battery, 'write_snapshot', record)
  monkeypatch.setattr(obd_battery.asyncio, 'sleep', advance)

  with pytest.raises(asyncio.CancelledError):
    asyncio.run(obd_battery.run())

  assert set(commands) == {'220101', '220106'}
  assert commands.count('220101') > commands.count('220106') >= 2
  assert {'pack_voltage_v', 'pack_current_a', 'charge_mode', 'coolant_inlet_c'} <= snapshots[-1].keys()
  assert not {'cell_voltages_v', 'module_temps_c', 'soc_percent', 'max_temp_c', 'min_temp_c',
              'cell_delta_mv', 'pack_power_kw'} & snapshots[-1].keys()
