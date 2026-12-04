import json
from types import SimpleNamespace

import numpy as np
import pytest

from openpilot.selfdrive.navigation.model_input_preview import (
  INFO_ONLY_LAYOUT, MAP_SIZE, PREVIEW_HEADER, STATUS_TTL_NS, JetsonNavInputPreview, read_preview, read_status,
)


@pytest.fixture
def preview(tmp_path):
  settings = SimpleNamespace(enabled=False, layout=0)
  params = SimpleNamespace(get_bool=lambda _: settings.enabled, get_int=lambda _: settings.layout)
  spec = SimpleNamespace(packed_shapes={'desire': (1, 8), 'nav_map': (1, 1, 256, 256), 'navigation': (1, 47)})
  publisher = JetsonNavInputPreview(spec, params, status_path=tmp_path / 'status', preview_path=tmp_path / 'pixels')
  packed = np.zeros(8 + MAP_SIZE + 47, dtype=np.float32)
  return publisher, packed, settings


def test_zero_and_current_command(preview):
  publisher, packed, _ = preview
  timestamp = 1_000_000_000
  publisher.publish(publisher.sample(packed, timestamp, timestamp))
  status = read_status(path=publisher.status_path, now_ns=timestamp)
  assert (status['map_state'], status['navigation_state'], status['command']) == ('blank', 'zero', None)
  assert not publisher.preview_path.exists()

  packed[8] = 5
  packed[-47 + 15], packed[-1] = 1., 3.5
  timestamp += 250_000_000
  publisher.publish(publisher.sample(packed, timestamp, timestamp))
  status = read_status(path=publisher.status_path, now_ns=timestamp)
  assert (status['map_state'], status['navigation_state'], status['command']) == ('ready', 'command', 15)
  assert status['distance_m'] == 350.
  assert not publisher.preview_path.exists()
  assert read_status(path=publisher.status_path, now_ns=timestamp - 1) is None
  assert read_status(path=publisher.status_path, now_ns=timestamp + STATUS_TTL_NS) is None


def test_preview_uses_deferred_selected_plane_and_source_expiry(preview):
  publisher, packed, settings = preview
  timestamp = 1_000_000_000
  settings.enabled, settings.layout = True, INFO_ONLY_LAYOUT
  publisher.publish(publisher.sample(packed, timestamp, timestamp))
  assert not publisher.preview_path.exists()
  timestamp += 250_000_000
  actual_sent = bytes([12, 18]) + bytes(MAP_SIZE - 2)
  selected_cache = {'pixels': actual_sent, 'meta': (2, timestamp - 100, timestamp + 600)}
  packed[8] = 200  # New local map staged for a later request, never overlay it for this frame.
  publisher.publish(publisher.sample(packed, timestamp - 1, timestamp, deferred_cache=selected_cache))
  status = read_status(path=publisher.status_path, now_ns=timestamp)
  assert status['map_image_ns'] == timestamp - 100
  assert read_preview(status, path=publisher.preview_path, now_ns=timestamp) == actual_sent
  assert read_preview(status, path=publisher.preview_path, now_ns=timestamp + 600) is None
  publisher.preview_path.write_bytes(PREVIEW_HEADER.pack(timestamp) + bytes(MAP_SIZE))
  assert read_preview(status, path=publisher.preview_path, now_ns=timestamp) is None

  # Changing layout revokes the snapshot and deletes the optional pixel file.
  settings.layout = 0
  timestamp += 250_000_000
  publisher.publish(publisher.sample(packed, timestamp, timestamp))
  assert read_status(path=publisher.status_path, now_ns=timestamp)['preview'] is False
  assert not publisher.preview_path.exists()
  publisher.close()
  assert not publisher.status_path.exists()


@pytest.mark.parametrize('compact', [False, True])
def test_preview_of_inline_shared_input_does_not_reread_live_slot(preview, compact):
  publisher, packed, settings = preview
  timestamp = 1_000_000_000
  settings.enabled, settings.layout = True, INFO_ONLY_LAYOUT
  publisher.publish(publisher.sample(packed, timestamp, timestamp))
  timestamp += 250_000_000
  actual = np.zeros(MAP_SIZE, dtype=np.uint8 if compact else np.float32)
  actual[100] = 255
  nav = np.zeros(47, dtype=np.float32)
  nav[10], nav[-1] = 1., 1.5
  packed[108], packed[-47 + 15], packed[-1] = 1, 1., 38.
  publisher.publish(publisher.sample(packed, timestamp - 1, timestamp, shared_nav=nav,
                                     inline_map=(actual.tobytes(), compact)))
  status = read_status(path=publisher.status_path, now_ns=timestamp)
  assert status['command'] == 10 and status['distance_m'] == 150.
  assert read_preview(status, path=publisher.preview_path, now_ns=timestamp) == actual.astype(np.uint8).tobytes()


@pytest.mark.parametrize('map_ready', [False, True])
def test_raw_shared_status_uses_scalar_without_reading_pixels_or_showing_preview(preview, map_ready):
  publisher, _, settings = preview
  # Enabling on this sample must wait for a captured map on the next frame.
  settings.enabled, settings.layout = True, INFO_ONLY_LAYOUT
  nav = np.zeros(47, dtype=np.float32)
  publisher.publish(publisher.sample(None, 1, 1, shared_nav=nav, inline_map=map_ready))
  status = read_status(path=publisher.status_path, now_ns=1)
  assert status['map_state'] == ('ready' if map_ready else 'blank')
  assert status['preview'] is False
  assert not publisher.preview_path.exists()


@pytest.mark.parametrize('changes', [
  {'map_image_ns': None},
  {'map_expires_ns': 0},
  {'preview': 0},
  {'map_state': 'invalid'},
  {'navigation_state': 'command', 'command': 15, 'distance_m': float('nan')},
  {'navigation_state': 'command', 'command': 47, 'distance_m': 10},
])
def test_reject_corrupt_status(preview, changes):
  publisher, packed, _ = preview
  status, _ = publisher.sample(packed, 1, 1)
  publisher.status_path.write_text(json.dumps(status | changes))
  assert read_status(path=publisher.status_path, now_ns=1) is None
