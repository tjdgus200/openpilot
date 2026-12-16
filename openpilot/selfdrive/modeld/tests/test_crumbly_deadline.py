from types import SimpleNamespace

import pytest

from openpilot.selfdrive.modeld import cheddar_model


class FakeClock:
  def __init__(self):
    self.now = 0.0

  def monotonic(self):
    return self.now


class FakeSelector:
  def __init__(self, clock, ready_times):
    self.clock = clock
    self.ready_times = iter(ready_times)

  def __enter__(self):
    return self

  def __exit__(self, *_args):
    return False

  def register(self, *_args):
    pass

  def select(self, _timeout):
    self.clock.now = next(self.ready_times)
    return [object()]


class FakeStdout:
  def fileno(self):
    return 17


@pytest.fixture
def receive_harness(monkeypatch):
  clock = FakeClock()
  chunks = []
  readiness = []

  monkeypatch.setattr(cheddar_model.time, 'monotonic', clock.monotonic)
  monkeypatch.setattr(cheddar_model.selectors, 'DefaultSelector', lambda: FakeSelector(clock, readiness))
  monkeypatch.setattr(cheddar_model.os, 'read', lambda _fd, _size: chunks.pop(0))

  model = cheddar_model.CheddarModelState.__new__(cheddar_model.CheddarModelState)
  model.process = SimpleNamespace(stdout=FakeStdout(), poll=lambda: 23)
  yield model, clock, chunks, readiness
  model.process = None


@pytest.mark.parametrize(('elapsed', 'succeeds'), [(0.149, True), (0.151, False)])
def test_receive_enforces_deadline_when_selector_reports_readiness(receive_harness, elapsed, succeeds):
  model, _clock, chunks, readiness = receive_harness
  readiness.append(elapsed)
  chunks.append(b'ok\n')

  if succeeds:
    assert model._receive(0.150) == b'ok\n'
  else:
    with pytest.raises(TimeoutError, match='^internal model worker timed out'):
      model._receive(0.150)
    # A response that became ready after the deadline must not be consumed.
    assert chunks == [b'ok\n']


def test_receive_accepts_response_split_across_readiness_events(receive_harness):
  model, _clock, chunks, readiness = receive_harness
  readiness.extend((0.010, 0.020))
  chunks.extend((b'partial', b' response\n'))

  assert model._receive(0.150) == b'partial response\n'


def test_receive_rejects_eof(receive_harness):
  model, _clock, chunks, readiness = receive_harness
  readiness.append(0.010)
  chunks.append(b'')

  with pytest.raises(RuntimeError, match=r'internal model worker exited \(23\)'):
    model._receive(0.150)


def test_receive_rejects_oversized_response(receive_harness):
  model, _clock, chunks, readiness = receive_harness
  readiness.append(0.010)
  chunks.append(b'x' * 32769)

  with pytest.raises(ValueError, match='oversized internal worker response'):
    model._receive(0.150)


def test_receive_rejects_response_read_that_crosses_deadline(receive_harness, monkeypatch):
  model, clock, _chunks, readiness = receive_harness
  readiness.append(0.149)

  def late_read(_fd, _size):
    clock.now = 0.151
    return b'late\n'

  monkeypatch.setattr(cheddar_model.os, 'read', late_read)
  with pytest.raises(TimeoutError, match='^internal model worker timed out'):
    model._receive(0.150)
