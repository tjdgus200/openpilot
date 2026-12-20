import base64
import json
import os
import random
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path[:0] = [str(ROOT / 'tools/jetlink'), str(ROOT)]
import hud_protocol as hp
from openpilot.selfdrive.carrot.server.services.asset_manifest import inject_asset_manifest


class DisplayWireTests(unittest.TestCase):
  def test_native_optional_binding_is_controlled_by_loader(self):
    expected = os.environ.get('PV5_RUST_FAST') == '1' and bool(os.environ.get('PV5_RUST_LIB'))
    self.assertEqual(bool(hp._DISPLAY_B64_ENCODE), expected)

  def test_base64_matches_python_for_lengths_and_binary(self):
    rng = random.Random(1215)
    for n in list(range(260)) + [1024, 4095, 65535]:
      value = bytes(rng.randrange(256) for _ in range(n))
      self.assertEqual(hp._b64encode(value), base64.b64encode(value))
      self.assertEqual(base64.b64decode(hp._b64encode(value)), value)

  def test_read_only_asset_manifest_json_parity_and_html_escape(self):
    assets = []
    for i in range(96):
      assets.append({'id': f'bundle-{i}', 'kind': 'bundle', 'path': f'generated/PV5-{i}.js',
                     'hash': 'a' * 64, 'source': 'tag <PV5> "✓"\\'})
    manifest = {'schemaVersion': 1, 'assets': assets}
    expected = json.dumps(manifest, ensure_ascii=False, separators=(',', ':')).replace('<', '\\u003c').encode()
    html = inject_asset_manifest('<script id="carrotAssetManifest" type="application/json"></script>', manifest)
    self.assertIn(expected.decode(), html)

  def test_snapshot_json_bytes_and_bounded_fallback(self):
    record = {'version': 1, 'sent': 12.5, 'text': 'PV5 ✓'}
    self.assertEqual(hp.encode_snapshot(record), json.dumps(record, separators=(',', ':')).encode())
    oversized = {'version': 1, 'sent': 12.5, 'cameras': {'road': 'x' * hp.HUD_SNAPSHOT_LIMIT},
                 'nav_map_preview': 'y' * hp.HUD_SNAPSHOT_LIMIT}
    encoded = hp.encode_snapshot(oversized)
    self.assertLessEqual(len(encoded), hp.HUD_SNAPSHOT_LIMIT)
    self.assertEqual(json.loads(encoded)['cameras'], {})


if __name__ == '__main__':
  unittest.main()
