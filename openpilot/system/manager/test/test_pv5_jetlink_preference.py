import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest


def preference(tmp_path, *, choice=1, device='tizi', env=None, raw=None, enabled=True):
  from openpilot.cereal import car
  from openpilot.system.manager.pv5_jetlink import configure_jetlink

  if raw is None:
    raw = car.CarParams.new_message(brand='hyundai', carFingerprint='KIA_PV5').to_bytes()
  data = {'CarParamsPersistent': raw, 'Pv5JetlinkTransport': choice}
  worker = SimpleNamespace(enabled=enabled)
  env = {} if env is None else env
  configure_jetlink(data, worker, device, environ=env, mode_file=tmp_path / 'transport')
  return worker, env, data


@pytest.mark.parametrize('device', ['tici', 'tizi'])
@pytest.mark.parametrize('choice,expected', [(0, None), (1, 'usb'), (2, 'ios'), (3, None)])
def test_startup_snapshot(tmp_path, device, choice, expected):
  worker, env, data = preference(tmp_path, choice=choice, device=device)
  data['Pv5JetlinkTransport'] = (choice + 1) % 4
  assert worker.enabled == (choice != 3)
  assert env == ({} if expected is None else {'JETLINK_TRANSPORT': expected})


@pytest.mark.parametrize('choice', [None, -1, 4, 1.0, True, b'1', '3'])
def test_corrupt_preference_keeps_auto(tmp_path, choice):
  worker, env, _ = preference(tmp_path, choice=choice)
  assert worker.enabled and not env


@pytest.mark.parametrize('choice', [1, 2, 3])
def test_explicit_overrides_are_never_replaced(tmp_path, choice):
  for original in ('android', 'auto', 'ios', ''):
    worker, env, _ = preference(tmp_path, choice=choice, env={'JETLINK_TRANSPORT': original})
    assert worker.enabled and env == {'JETLINK_TRANSPORT': original}
  file = tmp_path / 'transport'
  file.write_text('android')
  worker, env, _ = preference(tmp_path, choice=choice)
  assert worker.enabled and not env
  file.unlink()
  file.symlink_to(tmp_path / 'missing')
  worker, env, _ = preference(tmp_path, choice=choice)
  assert worker.enabled and not env


def test_pv5_c3_only_and_no_enabling_disabled_process(tmp_path):
  from openpilot.cereal import car
  for choice in (1, 2, 3):
    for device in ('mici', 'pc', ''):
      worker, env, _ = preference(tmp_path, device=device, choice=choice)
      assert worker.enabled and not env
    for raw in (b'', b'bad', car.CarParams.new_message(brand='hyundai', carFingerprint='KIA_EV6').to_bytes(),
                car.CarParams.new_message(brand='hyundai', carFingerprint='KIA_PV5', notCar=True).to_bytes()):
      worker, env, _ = preference(tmp_path, raw=raw, choice=choice)
      assert worker.enabled and not env
    worker, env, _ = preference(tmp_path, choice=choice, enabled=False)
    assert not worker.enabled and not env


def test_manager_configures_before_workers():
  script = (Path(__file__).parents[1] / 'manager.py').read_text(encoding='utf-8')
  assert script.index('configure_jetlink(params,') < script.index('p.prepare()')
  assert script.count('configure_jetlink(params,') == 1


@pytest.mark.parametrize('choice,helper', [(0, 'setup_mobile.sh'), (1, 'setup_gadget.sh'), (2, 'setup_mobile.sh'), (3, None)])
def test_existing_gadget_path_without_real_usb(tmp_path, monkeypatch, choice, helper):
  from openpilot.selfdrive.modeld.jetlink import mobile
  worker, env, _ = preference(tmp_path, choice=choice)
  calls = []
  monkeypatch.setattr(mobile, 'GADGET', tmp_path / 'gadget')
  monkeypatch.setattr(mobile, '_root', lambda script, *args: calls.append(script))
  if worker.enabled:
    mode = mobile.transport_mode(env, tmp_path / 'transport')
    mobile.setup_gadget(mode)
  assert calls == ([] if helper is None else [helper])


def test_boot_setting_visible_in_pv5_performance(monkeypatch):
  from openpilot.selfdrive.carrot.server.features import settings
  from openpilot.selfdrive.carrot.server.services import settings as service
  root = Path(__file__).parents[3]
  data = service.read_settings_file(str(root / 'selfdrive/carrot_settings.json'))
  groups, by_name, index = service.group_index(data)
  monkeypatch.setitem(settings.settings_cache, 'categories', service.build_menu_categories(data, by_name))
  monkeypatch.setattr(settings, '_pv5_rust_status', lambda: {})
  for scope in ('unknown', 'other'):
    monkeypatch.setattr(settings, 'current_vehicle_camera_scope', lambda s=scope: s)
    other = settings._settings_catalog_payload((data, groups, by_name, index), 'hyundai')
    assert all(i['name'] != 'Pv5JetlinkTransport' for i in other['items_by_group']['PV5'])
  monkeypatch.setattr(settings, 'current_vehicle_camera_scope', lambda: 'pv5')
  catalog = settings._settings_catalog_payload((data, groups, by_name, index), 'hyundai')
  item, = [i for i in catalog['items_by_group']['PV5'] if i['name'] == 'Pv5JetlinkTransport']
  assert item['control'] == 'select' and (item['min'], item['max'], item['default']) == (0, 3, 0)
  assert all(len(by_name[item['name']]['options'][lang]) == 4 for lang in ('ko', 'en', 'zh'))
  assert [(c['id'], g['id']) for c in catalog['categories'] for g in c['groups']
          for s in g['sections'] if item['name'] in s['items']] == [('PV5', 'PV5_PERFORMANCE')]
  assert '{"Pv5JetlinkTransport", {PERSISTENT, INT, "0"}}' in (root / 'common/params_keys.h').read_text(encoding='utf-8')


def test_api_cannot_clamp_bad_choice_to_off(monkeypatch):
  from aiohttp import web
  from aiohttp.test_utils import TestClient, TestServer
  from openpilot.selfdrive.carrot.server.features import params as feature
  writes = []
  key = 'Pv5JetlinkTransport'
  spec = {'min': 0, 'max': 3, 'default': 0}
  monkeypatch.setattr(feature, 'HAS_PARAMS', True)
  monkeypatch.setattr(feature, 'get_settings_cached', lambda: ({}, {}, {key: spec}, []))
  monkeypatch.setattr(feature, 'set_param_value', lambda name, value, p: writes.append((name, value)))
  monkeypatch.setattr(feature, 'get_param_values', lambda *args: {key: 0})
  monkeypatch.setattr(feature, 'append_param_change', lambda *args, **kwargs: None)
  monkeypatch.setattr(feature, 'is_drive_engaged', lambda request: False)

  async def run():
    app = web.Application()
    feature.register(app)
    async with TestClient(TestServer(app)) as client:
      for bad in (4, -1, 2.9, True, None, '3'):
        assert (await client.post('/api/param_set', json={'name': key, 'value': bad})).status == 400
      assert (await client.post('/api/param_set', json={'name': key, 'value': 3}, headers={'Sec-Fetch-Site': 'cross-site'})).status == 403
      for value in range(4):
        assert (await client.post('/api/param_set', json={'name': key, 'value': value})).status == 200

  asyncio.run(run())
  assert writes == [(key, value) for value in range(4)]
