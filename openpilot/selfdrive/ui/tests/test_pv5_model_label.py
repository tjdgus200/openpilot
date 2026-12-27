from copy import deepcopy

import pytest

from openpilot.common import big_model_catalog, pv5_live_switch
from openpilot.common.jetlink_status import jetson_connection_state
from openpilot.selfdrive.ui.onroad.pv5_model_label import driving_model_label


def snapshot(key, *, source=None, now=20.):
  digest = big_model_catalog.model_spec(key)['sha256']
  peer = {'carrot_host': 'jetson', 'carrot_source_commit': source}
  return ({'updated': now, 'state': 'ready', 'peer': peer, 'sha256': digest},
          {'updated': now, 'active': True, 'sha256': digest})


def label(records, now=20., *, fresh=True, usbgpu=False):
  status = jetson_connection_state(records, now, model_output_fresh=fresh)
  return driving_model_label(records, now, model_output_fresh=fresh, jetson_status=status, usbgpu_active=usbgpu)


@pytest.mark.parametrize('key,expected', [
  ('n16', 'N16 Nav'), ('flip-flop', 'Flip Flop'), ('ctv3m', 'CTV3M'),
  ('light-speed', 'Light speed'), ('light-speed-2', 'Light speed v2'),
  ('fairy-tale-v1-1', 'Fairy Tale v1.1'), ('n16-kr-v8', 'N16 KR v8'),
  ('springbok', 'Springbock • PV5'), ('impala', 'Impala'),
])
def test_pv5_usb_model_identity_at_boot_and_after_live_handoff(key, expected):
  source, _ = pv5_live_switch.pins()[key]
  assert label(snapshot(key, source=source)) == expected

  # The Jetson keeps its boot release source commit during a live switch.
  records = snapshot(key, source='a' * 40)
  records[1]['live_model'] = key
  assert label(records) == expected


def test_stock_springbock_remains_distinct_from_pv5_package():
  source, digest = pv5_live_switch.pins()['springbok']
  assert digest == big_model_catalog.model_spec('springbock')['sha256']
  assert label(snapshot('springbock', source='db046c12b59cd8311471adb6fa7a37c81b0b16e1')) == 'Springbock'
  assert label(snapshot('springbock')) == 'Springbock'
  assert label(snapshot('springbock', source=source)) == 'Springbock • PV5'


@pytest.mark.parametrize('version', ['V4.2.14', 'V4.2.25'])
def test_springbock_parallax_models_have_short_labels(version):
  records = snapshot('springbock-noo-v8')
  assert label(records) == 'Springbock PX'
  records[1]['model'] = f'Springbock NOO v8 / Parallax {version}'
  assert label(records) == 'Springbock NOO'


@pytest.mark.parametrize('key,expected', [
  ('cd210', 'CD210'), ('scarab', 'Scarab'), ('k-model', 'K-model Nav'),
  ('polaris-vega-2', 'Polaris Vega 2'), ('crumbly-cheddar', 'Crumbly Cheddar'),
  (None, None), ('selected-but-not-loaded', None), ([], None),
])
def test_internal_fallback_requires_runtime_model_id(key, expected):
  records = snapshot('springbock')
  records[1].update(active=False, internal_model=key)
  assert label(records) == expected
  assert label(records, usbgpu=True) is None


@pytest.mark.parametrize('link_state', [None, 'waiting', 'loading', 'updating', 'retrying', 'ready', 'expired'])
def test_internal_name_is_independent_of_jetson_connection(link_state):
  link, runtime = snapshot('impala')
  if link_state is None:
    link = {}
  elif link_state == 'expired':
    link['updated'] = 17.
  else:
    link['state'] = link_state
  # An external boot choice or a pending switch must not label an internal prediction.
  runtime.update(active=False, internal_model='scarab', selected='springbok')
  assert label((link, runtime)) == 'Scarab'
  assert label((link, runtime), fresh=False) is None
  runtime.update(internal_model='cd210')
  assert label((link, runtime)) == 'CD210'
  runtime['updated'] = 17.
  assert label((link, runtime)) is None


def test_waiting_for_candidate_keeps_the_last_runtime_identity():
  records = snapshot('n16')
  records[1]['selected'] = 'springbok'
  assert label(records) == 'N16 Nav'
  records[1].update(active=False, internal_model='cd210')
  assert label(records) == 'CD210'
  records = snapshot('springbok')
  records[1]['live_model'] = 'springbok'
  assert label(records) == 'Springbock • PV5'


def test_expired_or_conflicting_records_do_not_show_a_name():
  records = snapshot('n16')
  assert label(records, 22.99) == 'N16 Nav'
  assert label(records, 23.) is None
  assert label(records, 19.99) is None
  assert label(records, fresh=False) is None
  assert label(None) is None
  assert label(records, usbgpu=True) is None

  for index, fields in (
    (0, {'state': 'loading'}),
    (0, {'peer': {'carrot_host': 'mac'}}),
    (0, {'peer': {'carrot_host': 'jetson', 'loaded': 'mismatch'}}),
    (0, {'updated': 17.}),
    (1, {'updated': 17.}),
    (1, {'sha256': 'mismatched'}),
    (1, {'live_model': 'springbok'}),
    (1, {'live_model': {'unsupported': True}}),
    (1, {'active': 'true'}),
  ):
    invalid = deepcopy(records)
    invalid[index].update(fields)
    assert label(invalid) is None

  records[0]['sha256'] = records[1]['sha256'] = 'a' * 64
  assert label(records) is None
