"""USB HUD snapshots interrupted before a write may be read in the next idle window."""
import sys
from types import SimpleNamespace

import pytest

import hud_protocol
from hud_protocol import HEADER, HUD_MESSAGE, Publisher
from hud_rate import IdleBudget


@pytest.fixture
def sender(monkeypatch, tmp_path):
  if sys.platform == 'win32':
    monkeypatch.setitem(sys.modules, 'fcntl', SimpleNamespace())
  from openpilot.selfdrive.modeld.jetlink import daemon

  class Sender:
    def __init__(self):
      self.now = 100.02
      self.request_pending = False
      self.sent = []
      self.budget = IdleBudget()
      self.budget.model_started(100.)
      self.publisher = Publisher.__new__(Publisher)
      self.publisher.path = tmp_path / 'snapshot'
      self.publisher.last_sent = 99.9
      self.client = SimpleNamespace(t=SimpleNamespace(send=self.send), _next_seq=lambda: len(self.sent) + 1)
      self.write_snapshot(100.01, b'first')

    def send(self, kind, seq, parts):
      assert kind == HUD_MESSAGE
      assert not self.request_pending
      self.sent.append(parts[0])

    def write_snapshot(self, stamp, payload):
      self.publisher.path.write_bytes(HEADER.pack(stamp) + payload)

    def pump(self):
      return daemon.publish_idle_hud(self.client, self.publisher, self.budget, None)

    def next_window(self, elapsed=.05):
      self.request_pending = False
      self.now += elapsed
      self.budget.model_started(self.now - .02)

    def preempt_after_read(self):
      read = self.publisher.packet

      def preempt(*args, **kwargs):
        packet = read(*args, **kwargs)
        self.request_pending = True
        return packet

      with monkeypatch.context() as patch:
        patch.setattr(self.publisher, 'packet', preempt)
        self.pump()
      assert not self.sent

  sender = Sender()
  clock = SimpleNamespace(monotonic=lambda: sender.now)
  monkeypatch.setattr(daemon, 'time', clock)
  monkeypatch.setattr(hud_protocol, 'time', clock)
  monkeypatch.setattr(daemon, 'request_ready', lambda *_: sender.request_pending)
  return sender


@pytest.mark.parametrize(('elapsed', 'replacement', 'expected'), [
  (.05, None, [b'first']),
  (.31, None, []),
  (.05, b'newer', [b'newer']),
])
def test_preempted_snapshot_is_reread_only_if_current(sender, elapsed, replacement, expected):
  sender.preempt_after_read()
  sender.next_window(elapsed)
  if replacement is not None:
    sender.write_snapshot(sender.now, replacement)
  sender.pump()
  sender.pump()
  assert sender.sent == expected


def test_snapshot_is_not_retried_after_transport_failure(sender, monkeypatch):
  def fail(*args):
    raise ConnectionError('partial frame')

  with monkeypatch.context() as patch:
    patch.setattr(sender.client.t, 'send', fail)
    with pytest.raises(ConnectionError, match='partial frame'):
      sender.pump()
  sender.next_window()
  sender.pump()
  assert not sender.sent


def test_mode_mismatch_drops_snapshot_even_when_send_admission_would_fail(sender):
  # Idle USB output rejects an offroad Park snapshot before the USB write check.
  sender.write_snapshot(100.01, b'{"sent":100.01,"pv5_park_offroad_ns":100000000}')
  sender.preempt_after_read()
  assert sender.publisher.park_offroad_packet
  sender.next_window()
  assert sender.publisher.packet() is None
