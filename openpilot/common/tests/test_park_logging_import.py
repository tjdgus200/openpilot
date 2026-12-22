"""Cold Park workers that only log Python data need no NumPy runtime."""
import subprocess
import sys

import pytest


@pytest.mark.parametrize('first', ['logging', 'numpy'])
def test_cold_logging_import_and_json_compatibility(first):
  # Run in a child so imports from another test cannot hide allocation.
  code = """
import json
import sys
if sys.argv[1] == 'numpy':
  import numpy
loaded = 'numpy' in sys.modules
from openpilot.common.logging_extra import json_robust_dumps
assert json.loads(json_robust_dumps([True, False, None, {1, 2}])) == [True, False, None, repr({1, 2})]
assert ('numpy' in sys.modules) == loaded
import numpy
for value in (False, True):
  assert json.loads(json_robust_dumps(numpy.bool_(value))) is value
for other in (numpy.int32(1), numpy.array([1, 2])):
  assert json.loads(json_robust_dumps(other)) == repr(other)
"""
  subprocess.run([sys.executable, '-B', '-c', code, first], check=True, timeout=20)
