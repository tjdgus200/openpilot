"""CPU checks for KR v8 staging admission and mapped image staging behavior."""
from dataclasses import replace
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace as NS

import numpy as np
import pytest

from test_nav_rl import SPEC
from jetlink import output_projection
from jetlink.packed_codec import encode
from jetlink.spec import ModelSpec
from jetlink.queues import make_queues
from test_device_state import runtime as runtime


@pytest.fixture
def image_fusion(runtime):
  path = Path(runtime.engine.__file__).with_name('image_fusion.py')
  spec = importlib.util.spec_from_file_location('kr_image_fusion', path)
  module = importlib.util.module_from_spec(spec)
  spec.loader.exec_module(module)
  return module


KR_SHA256 = '82c9330e32bee3909aff9bd34461c51c2b2b4f5434ec06721b2b3b6332a4392e'


def _specs():
  catalog = Path(__file__).resolve().parents[2] / 'openpilot/selfdrive/modeld/model_catalog'
  kr = ModelSpec.from_dict(json.loads((catalog / 'n16-kr-v8.json').read_text(encoding='utf-8')))
  assert kr.sha256 == KR_SHA256
  return SPEC, kr


def test_n16_and_kr_v8_are_staging_eligible_but_other_specs_are_not():
  n16, kr = _specs()
  assert output_projection.staging_eligible(n16)
  assert output_projection.staging_eligible(kr)
  assert not output_projection.staging_eligible(replace(kr, sha256='0' * 64))
  assert not output_projection.staging_eligible(
    replace(kr, output_slices={**kr.output_slices, 'plan': slice(1, 496)}))


@pytest.mark.parametrize('spec', _specs())
def test_real_queue_staging_matches_cpu_fallback_for_kr_and_n16(spec):
  """Exercise regular and compact direct-map input preparation on CPU."""
  baseline_inputs = {name: np.zeros(shape, np.float16 if name == 'new_img' else np.float32)
                     for name, shape in spec.input_shapes.items()}
  staged_inputs = {name: np.zeros(shape, np.float16 if name == 'new_img' else np.float32)
                   for name, shape in spec.input_shapes.items()}
  baseline = make_queues(spec, baseline_inputs)
  staged = make_queues(spec, staged_inputs, direct_map=True, native_image=True)
  assert staged.direct_map is not None

  rng = np.random.default_rng(0x4B525638)
  image = rng.integers(0, 256, spec.warped_shape, dtype=np.uint8)
  packed = rng.uniform(-1, 1, spec.packed_nelem).astype(np.float32)
  map_offset = 0
  for name, size in zip(spec.packed_shapes, spec.packed_sizes, strict=True):
    if name == 'nav_map':
      break
    map_offset += size
  packed[map_offset:map_offset + 65536] = rng.integers(0, 256, 65536, dtype=np.uint8)
  compact, used_compact = encode(packed, spec)
  assert used_compact
  baseline.step_into(image, packed, baseline_inputs)
  staged.step_compact_into(image, compact, staged_inputs)
  for name in spec.input_shapes:
    np.testing.assert_array_equal(staged_inputs[name], baseline_inputs[name], err_msg=name)


def test_image_fusion_stage_gpu_input_buffer_matches_cpu_conversion(image_fusion):
  n16, kr = _specs()
  for spec in (n16, kr):
    target = np.empty(spec.input_shapes['new_img'], np.float16)
    binding = NS(dtype=target.dtype, shape=target.shape, nbytes=target.nbytes, host=target)
    engine = NS(inputs={'new_img': binding})
    fusion = image_fusion.ImageFusion.__new__(image_fusion.ImageFusion)
    fusion.engine, fusion.spec = engine, spec
    fusion.active = 1
    fusion.cpu_cast = None
    fusion.u8 = np.empty(spec.warped_shape, np.uint8)
    image = np.arange(spec.warped_nbytes, dtype=np.uint8).reshape(spec.warped_shape)
    fusion.stage(image, target)
    # This is the result expected from the GPU bit-conversion kernel.
    np.testing.assert_array_equal(fusion.u8.astype(np.float16), image.astype(np.float16))
    fusion.active = 0
    fusion.stage(image, target)
    np.testing.assert_array_equal(target, image.astype(np.float16))


def test_fusion_configure_keeps_exact_identity_and_hardware_gates(monkeypatch, image_fusion):
  n16, kr = _specs()
  calls = []
  class Candidate:
    def __init__(self, engine, spec):
      calls.append(spec.sha256)
  monkeypatch.setattr(image_fusion, 'ImageFusion', Candidate)
  monkeypatch.setattr(image_fusion.Path, 'is_file', lambda self: True)
  monkeypatch.setenv('CARROT_TRT_IMAGE_FUSION', '1')
  for spec in (n16, kr):
    engine = NS(device_state=object())
    assert isinstance(image_fusion.configure(engine, spec), Candidate)
    assert engine.image_fusion_reason == 'qualifying'
  assert calls == [n16.sha256, kr.sha256]

  engine = NS(device_state=object())
  assert image_fusion.configure(engine, replace(kr, sha256='0' * 64)) is None
  assert engine.image_fusion_reason == 'unsupported'
  engine = NS(device_state=None)
  assert image_fusion.configure(engine, kr) is None
  assert calls == [n16.sha256, kr.sha256]
