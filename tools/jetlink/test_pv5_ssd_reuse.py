"""Exercise the Jetson engine request against synthetic SSD fixtures."""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'third_party/jetlink'))

from jetlink import protocol
from jetlink.server.backends.base import ArtifactInvalid
from jetlink.server.cache import EngineCache
from jetlink.server.session import EngineHost, Loaded, Session
from jetlink.spec import ModelSpec
from jetlink.transport.base import Message


class FixtureBackend:
  name = 'fixture'
  suffix = '.plan'

  def __init__(self):
    self.events = []

  def tag(self):
    return 'fixture'

  def load(self, artifact, *, report):
    self.events.append(('load', artifact.name))
    if artifact.read_bytes() != b'valid plan':
      raise ArtifactInvalid('fixture invalid plan')
    return SimpleNamespace(close=lambda: self.events.append(('close', artifact.name)))

  def build(self, model, artifact, *, report, meta_extra):
    self.events.append(('build', model.name))
    artifact.write_bytes(b'valid plan')


class SSDReuseTest(unittest.TestCase):
  def setUp(self):
    directory = self.enterContext(tempfile.TemporaryDirectory())
    self.backend = FixtureBackend()
    self.cache = EngineCache(directory, self.backend)
    self.host = EngineHost(self.cache)
    self.addCleanup(self.host.close)
    self.host._start = self.run_job
    self.host._warm = lambda engine, spec: Loaded(spec.sha256, spec, engine, None, {})
    self.specs = {sha: ModelSpec(sha256=sha, nbytes=32, frame_skip=4,
                                 input_shapes={'new_img': (1, 1, 1, 2)},
                                 output_shapes={'outputs': (1, 3)},
                                 output_slices={'plan': slice(0, 3)}, checkpoint=None)
                  for sha in ('a' * 64, 'b' * 64)}
    self.host._derive_spec = lambda path, frame_skip: next(
      spec for sha, spec in self.specs.items() if self.cache.model_path(sha) == path)
    self.jobs = []
    self.responses = []
    self.session = SimpleNamespace(host=self.host, request=None,
                                   _send_json=lambda *args: self.responses.append(args),
                                   progress=lambda *args: None, engine_update=lambda: None)
    self.a, self.b = self.specs.values()

  def run_job(self, job, request, entry, model, spec):
    # The real job body still runs. Inline scheduling makes assertions deterministic.
    self.jobs.append(job.load_only)
    self.host.job = job
    self.host._run(job, request, entry, model, spec)

  def store_plan(self, spec, plan=b'valid plan'):
    entry = self.cache.entry(spec.sha256)
    entry.path.write_bytes(plan)
    entry.write_meta({'spec': spec.to_dict()})
    return entry.path.name

  def request(self, spec, *, nbytes=None):
    seq = len(self.responses) + 1
    data = {'sha256': spec.sha256, 'nbytes': spec.nbytes if nbytes is None else nbytes, 'frame_skip': spec.frame_skip}
    message = Message(protocol.Msg.ENGINE_REQ, seq, 0, memoryview(json.dumps(data).encode()))
    Session.on_engine_req(self.session, message)
    kind, received_seq, response = self.responses[-1]
    self.assertEqual((kind, received_seq), (protocol.Msg.ENGINE_RESP, seq))
    if response['state'] == 'ready':
      self.assertEqual(response['spec'], spec.to_dict())
      self.assertEqual(self.host.loaded_sha(), spec.sha256)
      self.assertEqual(self.host.job.state, 'ready')
      self.assertEqual(self.cache.last_loaded(), (spec.sha256, spec.frame_skip))
    return response['state']

  def test_cached_engine_switch_a_to_b_and_back_without_onnx(self):
    a_plan, b_plan = self.store_plan(self.a), self.store_plan(self.b)
    self.assertEqual(self.request(self.a), 'ready')
    self.assertEqual(self.request(self.b, nbytes=0), 'ready')
    self.assertEqual(self.request(self.a), 'ready')
    self.assertEqual(self.jobs, [True, True, True])
    self.assertEqual(self.backend.events, [('load', a_plan), ('close', a_plan), ('load', b_plan),
                                           ('close', b_plan), ('load', a_plan)])
    self.assertEqual(list(self.cache.models.iterdir()), [])

  def test_missing_model_and_truncated_onnx_leave_resident_engine(self):
    a_plan = self.store_plan(self.a)
    self.assertEqual(self.request(self.a), 'ready')
    self.assertEqual(self.request(self.b), 'need_upload')
    self.cache.model_path(self.b.sha256).write_bytes(b'short')
    self.assertEqual(self.request(self.b), 'need_upload')
    self.assertEqual(self.host.loaded_sha(), self.a.sha256)
    self.assertEqual(self.backend.events, [('load', a_plan)])

  def test_complete_local_onnx_can_build_without_upload_using_exact_size(self):
    model = self.cache.model_path(self.b.sha256)
    model.write_bytes(b'x' * self.b.nbytes)
    self.assertEqual(self.request(self.b, nbytes=0), 'need_upload')
    self.assertEqual(self.request(self.b), 'ready')
    self.assertEqual(self.jobs, [False])
    self.assertEqual(self.backend.events, [('build', model.name), ('load', self.cache.entry(self.b.sha256).path.name)])

  def test_invalid_cached_plan_rebuilds_from_local_onnx(self):
    plan = self.store_plan(self.b, b'invalid plan')
    model = self.cache.model_path(self.b.sha256)
    model.write_bytes(b'x' * self.b.nbytes)
    self.assertEqual(self.request(self.b), 'ready')
    self.assertEqual(self.jobs, [True])
    self.assertEqual(self.backend.events, [('load', plan), ('build', model.name), ('load', plan)])
