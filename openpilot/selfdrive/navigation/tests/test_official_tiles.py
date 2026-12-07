from io import BytesIO
from types import SimpleNamespace as NS

import pytest
import requests

from openpilot.selfdrive.navigation.tiles import OfficialTilesAccessDenied, RemoteTiles


@pytest.mark.parametrize('status,expected,message', [
  (401, OfficialTilesAccessDenied, 'Official map tile access denied'),
  (403, OfficialTilesAccessDenied, 'Official map tile access denied'),
  (503, OSError, 'Unable to fetch map tiles'),
])
def test_official_tile_metadata_errors_are_safe(status, expected, message):
  response = requests.Response()
  response.status_code = status
  response.url = 'https://example.test/private-device-id'
  archive = RemoteTiles.__new__(RemoteTiles)
  archive.expires = 0
  archive.api = NS(dongle_id='private-device-id', get_token=lambda: 'private-token',
                   get=lambda *args, **kwargs: response)

  with pytest.raises(expected) as failure:
    archive._fetch(0, 127)
  assert type(failure.value) is expected
  assert str(failure.value) == message


def test_signed_range_403_is_not_official_metadata_denial():
  response = requests.Response()
  response.status_code = 403
  response.raw = BytesIO()
  archive = RemoteTiles.__new__(RemoteTiles)
  archive.expires = float('inf')
  archive.etag = None
  archive.url = 'https://example.test/range?signature=private-signature'
  archive.session = NS(get=lambda *args, **kwargs: response)

  with pytest.raises(OSError) as failure:
    archive._fetch(0, 127)
  assert type(failure.value) is OSError
  assert str(failure.value) == 'Map tile range request failed (403)'
