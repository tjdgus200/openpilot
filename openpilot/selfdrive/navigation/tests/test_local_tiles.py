import struct

import pytest

from openpilot.selfdrive.navigation import local_tiles
from openpilot.selfdrive.navigation.tests.test_rendering import make_archive, road_tile


@pytest.mark.parametrize('brand,fingerprint,not_car,expected', [
  ('hyundai', 'KIA_PV5', False, True),
  ('hyundai', 'KIA_EV6', False, False),
  ('hyundai', 'KIA_PV5', True, False),
  ('toyota', 'KIA_PV5', False, False),
])
def test_local_basemap_uses_canonical_car_params(brand, fingerprint, not_car, expected):
  from openpilot.cereal import car

  cp = car.CarParams.new_message(brand=brand, carFingerprint=fingerprint, notCar=not_car)
  assert local_tiles.is_pv5(cp.to_bytes()) is expected


@pytest.mark.parametrize('raw', [None, 'KIA_PV5', b'\xff' * 16, b'\x00' * 8, b'\x00' * (1024 * 1024 + 8)],
                         ids=['missing', 'wrong_type', 'corrupt', 'short', 'oversize'])
def test_invalid_car_params_does_not_admit_local_basemap(raw):
  assert local_tiles.is_pv5(raw) is False


def test_local_archive_read_closure_and_revision_check(tmp_path):
  path = tmp_path / 'basemap.pmtiles'
  assert local_tiles.local_revision(path) is None
  path.write_bytes(make_archive())
  revision = local_tiles.local_revision(path)
  archive = local_tiles.open_local_basemap(path, revision)
  try:
    assert archive.get(0, 0, 0) == road_tile()
  finally:
    archive.close()
  assert archive.source.stream.closed

  path.write_bytes(b'replacement')
  with pytest.raises(OSError):
    local_tiles.open_local_basemap(path, revision)
  with pytest.raises(ValueError):
    local_tiles.open_local_basemap(path, local_tiles.local_revision(path))


def test_corrupt_tile_and_large_payload_rejected(tmp_path, monkeypatch):
  path = tmp_path / 'basemap.pmtiles'
  payload = bytearray(make_archive())
  data_offset = struct.unpack_from('<Q', payload, 56)[0]
  payload[data_offset + 15] ^= 0x40
  path.write_bytes(payload)
  archive = local_tiles.open_local_basemap(path, local_tiles.local_revision(path))
  try:
    with pytest.raises((ValueError, OSError)):
      archive.get(0, 0, 0)
  finally:
    archive.close()

  path.write_bytes(make_archive(b'\0' * 5000))
  monkeypatch.setattr(local_tiles, 'MAX_DECODED_BYTES', 1024)
  archive = local_tiles.open_local_basemap(path, local_tiles.local_revision(path))
  try:
    with pytest.raises(ValueError, match='payload exceeds limits'):
      archive.get(0, 0, 0)
  finally:
    archive.close()
