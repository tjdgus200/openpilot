"""Exercise Park View HTTP responsiveness while a native camera read blocks."""
import asyncio
import threading

from aiohttp.test_utils import TestClient, TestServer
import pytest

from openpilot.system.parkview import config, server
from openpilot.system.parkview.tests.test_server import Source


WAIT_SECONDS = 2.0


class BlockingReader:
  def __init__(self, source, index):
    self.source = source
    self.index = index
    self.entered = threading.Event()
    self.release = threading.Event()
    self.finished = threading.Event()
    self.closed = threading.Event()
    self.close_before_finish = False
    self.fresh = True
    self.calls = []

  def read(self, lens):
    self.calls.append(lens)
    with self.source.lock:
      self.source.active_reads += 1
      self.source.max_active_reads = max(self.source.max_active_reads, self.source.active_reads)
    self.entered.set()
    try:
      if self.index == 0 and not self.release.wait(WAIT_SECONDS):
        raise TimeoutError("test did not release blocked native capture")
      return f"frame:{self.index}:{lens}".encode("ascii")
    finally:
      with self.source.lock:
        self.source.active_reads -= 1
      self.finished.set()

  def frame_is_fresh(self, lens):
    return self.fresh

  def close(self):
    self.close_before_finish = not self.finished.is_set()
    self.closed.set()


class SlowSource(Source):
  def __init__(self):
    super().__init__()
    self.lock = threading.Lock()
    self.active_reads = 0
    self.max_active_reads = 0
    self.readers = []
    self.fresh = True
    self.reader_created = threading.Event()

  def make_viewer(self):
    return server.Viewer(status_factory=lambda: self, camera_factory=self.new_reader,
                         renew=self.renew, clear=self.clear, clock=lambda: self.now,
                         connection_allowed=lambda: True)

  def new_reader(self):
    reader = BlockingReader(self, len(self.readers))
    reader.fresh = self.fresh
    self.readers.append(reader)
    self.reader_created.set()
    return reader

  def set_fresh(self, fresh):
    # The Viewer retains one reader across polls, so update both the factory
    # default and every already-created reader used by an active capture job.
    self.fresh = fresh
    for reader in self.readers:
      reader.fresh = fresh


@pytest.fixture
def owner_store(tmp_path):
  owner = config.OwnerStore(tmp_path / "owner-state")
  origin = "https://slow-park.unit.ts.net:8443"
  with owner.locked():
    pairing_key = owner.rotate({"transport": "serve", "origin": origin, "owner": "owner"})
  return owner, origin, pairing_key


async def _open_authenticated_client(owner, origin, pairing_key, source):
  viewer = source.make_viewer()
  http = TestClient(TestServer(server.app_for(owner, viewer)))
  await http.start_server()
  identity = {"Tailscale-User-Login": "owner"}
  headers = {**identity, "Origin": origin}
  paired = await http.post("/api/pair", json={"key": pairing_key}, headers=headers)
  assert paired.status == 200
  headers["Cookie"] = f"{server.COOKIE}={paired.cookies[server.COOKIE].value}"
  return http, viewer, headers


async def _start_view(http, headers, lens):
  response = await http.post("/api/view", json={"camera": lens}, headers=headers)
  assert response.status == 200
  return (await response.json())["view"]


async def _wait_event(event):
  assert await asyncio.wait_for(asyncio.to_thread(event.wait, WAIT_SECONDS), WAIT_SECONDS + 0.25)


async def _wait_for_reader(source, index):
  await _wait_event(source.reader_created)
  assert len(source.readers) > index


def _watch_frame_entry(viewer, watched_view):
  entered = asyncio.Event()
  frame = viewer.frame

  async def tracked(view, owner):
    if view == watched_view:
      entered.set()
    return await frame(view, owner)

  viewer.frame = tracked
  return entered


def test_slow_first_capture_returns_204_and_status_stop_stay_responsive(owner_store):
  async def run():
    owner, origin, pairing_key = owner_store
    source = SlowSource()
    http, viewer, headers = await _open_authenticated_client(owner, origin, pairing_key, source)
    tasks = []
    try:
      view = await _start_view(http, headers, "driver")
      first = asyncio.create_task(http.get("/api/frame", params={"view": view}, headers=headers))
      tasks.append(first)
      await _wait_for_reader(source, 0)
      await _wait_event(source.readers[0].entered)

      # The first native read is still blocked, but the HTTP poll returns promptly.
      response = await asyncio.wait_for(first, 1.0)
      assert response.status == 204
      assert not source.readers[0].finished.is_set()

      status_task = asyncio.create_task(http.get("/api/status", headers=headers))
      stop_task = asyncio.create_task(http.post("/api/stop", json={"view": view}, headers=headers))
      tasks.extend((status_task, stop_task))
      status, stopped = await asyncio.wait_for(asyncio.gather(status_task, stop_task), 1.0)
      assert status.status == 200 and stopped.status == 204
      assert source.cleared == 1
      assert not source.readers[0].closed.is_set()
      assert source.readers[0].close_before_finish is False
      assert source.max_active_reads == 1
    finally:
      for reader in source.readers:
        reader.release.set()
      for task in tasks:
        if not task.done():
          task.cancel()
      if source.readers:
        await _wait_event(source.readers[0].finished)
        await _wait_event(source.readers[0].closed)
        assert not source.readers[0].close_before_finish
      await http.close()
  asyncio.run(run())


def test_low_power_empty_capture_expires_without_poll_extending_deadline(owner_store):
  async def run():
    owner, origin, pairing_key = owner_store
    source = SlowSource()
    http, viewer, headers = await _open_authenticated_client(owner, origin, pairing_key, source)
    try:
      view = await _start_view(http, headers, "road")

      first = asyncio.create_task(http.get("/api/frame", params={"view": view}, headers=headers))
      await _wait_for_reader(source, 0)
      await _wait_event(source.readers[0].entered)
      assert (await asyncio.wait_for(first, 1.0)).status == 204
      source.set_fresh(False)
      source.readers[0].release.set()
      await _wait_event(source.readers[0].finished)

      # Empty/stale polls may renew the short camera lease before the fixed
      # deadline, but they must never move the 12-second no-frame deadline.
      for now in (11.0, 12.0, 14.0, 16.0, 18.0, 20.0, 21.9):
        source.now = now
        empty = await http.get("/api/frame", params={"view": view}, headers=headers)
        assert empty.status == 204
      renewals = source.leases

      source.now = 22.0
      expired = await http.get("/api/frame", params={"view": view}, headers=headers)
      assert expired.status == 409  # Android and web both stop on this existing response.
      assert source.leases == renewals
      assert source.cleared == 1
    finally:
      for reader in source.readers:
        reader.release.set()
      await http.close()
  asyncio.run(run())


def test_low_power_fresh_frames_reset_deadline_and_ordinary_park_transition_arms_it(owner_store):
  async def run():
    owner, origin, pairing_key = owner_store
    source = SlowSource()
    source.mode = "parked"
    http, viewer, headers = await _open_authenticated_client(owner, origin, pairing_key, source)
    try:
      view = await _start_view(http, headers, "wide")

      first = asyncio.create_task(http.get("/api/frame", params={"view": view}, headers=headers))
      await _wait_for_reader(source, 0)
      await _wait_event(source.readers[0].entered)
      assert (await asyncio.wait_for(first, 1.0)).status == 204
      source.readers[0].release.set()
      await _wait_event(source.readers[0].finished)

      # First observed deep-Park state arms the bound for an already open
      # ordinary-Park view. The accepted fresh frame resets it once.
      source.now = 12.0
      assert (await http.get("/api/frame", params={"view": view}, headers=headers)).status == 200
      source.now = 14.9
      assert (await http.get("/api/frame", params={"view": view}, headers=headers)).status == 200
      source.mode = "low_power"
      source.now = 15.0
      fresh = await http.get("/api/frame", params={"view": view}, headers=headers)
      assert fresh.status == 200

      for now in (17.9, 20.8, 23.7, 26.6):
        source.now = now
        another_fresh = await http.get("/api/frame", params={"view": view}, headers=headers)
        assert another_fresh.status == 200

      source.set_fresh(False)
      for now in (29.0, 31.9, 34.8, 37.7, 38.5):
        source.now = now
        empty = await http.get("/api/frame", params={"view": view}, headers=headers)
        assert empty.status == 204

      source.now = 38.7
      expired = await http.get("/api/frame", params={"view": view}, headers=headers)
      assert expired.status == 409
      assert source.cleared == 1
    finally:
      for reader in source.readers:
        reader.release.set()
      await http.close()
  asyncio.run(run())


def test_deep_to_ordinary_park_fresh_frames_preserve_view_and_stale_gap_expires(owner_store):
  async def run():
    owner, origin, pairing_key = owner_store
    source = SlowSource()
    http, viewer, headers = await _open_authenticated_client(owner, origin, pairing_key, source)
    try:
      deep_view = await _start_view(http, headers, "road")
      first = asyncio.create_task(http.get("/api/frame", params={"view": deep_view}, headers=headers))
      await _wait_for_reader(source, 0)
      await _wait_event(source.readers[0].entered)
      assert (await asyncio.wait_for(first, 1.0)).status == 204

      source.readers[0].release.set()
      await _wait_event(source.readers[0].finished)
      source.mode = "parked"
      handed_off = await http.get("/api/frame", params={"view": deep_view}, headers=headers)
      assert handed_off.status == 200
      assert source.cleared == 0

      # Fresh ordinary-Park frames keep the same token and renew the deadline.
      for now in (12.0, 14.0, 16.0, 18.0, 20.0, 21.9):
        source.now = now
        ordinary = await http.get("/api/frame", params={"view": deep_view}, headers=headers)
        assert ordinary.status == 200

      # A stale gap after the healthy handoff is still bounded by the last
      # actual frame; empty polls do not keep normal-profile camera demand alive.
      source.set_fresh(False)
      for now in (24.0, 26.9, 29.8, 32.7, 33.8):
        source.now = now
        empty = await http.get("/api/frame", params={"view": deep_view}, headers=headers)
        assert empty.status == 204
      source.now = 33.9
      expired = await http.get("/api/frame", params={"view": deep_view}, headers=headers)
      assert expired.status == 409 and source.cleared == 1
    finally:
      for reader in source.readers:
        reader.release.set()
      await http.close()
  asyncio.run(run())


def test_late_fresh_capture_cannot_rescue_expired_deep_view(owner_store):
  async def run():
    owner, origin, pairing_key = owner_store
    source = SlowSource()
    http, viewer, headers = await _open_authenticated_client(owner, origin, pairing_key, source)
    try:
      view = await _start_view(http, headers, "driver")
      first = asyncio.create_task(http.get("/api/frame", params={"view": view}, headers=headers))
      await _wait_for_reader(source, 0)
      await _wait_event(source.readers[0].entered)
      assert (await asyncio.wait_for(first, 1.0)).status == 204

      # Keep the session alive with empty polls, then finish a genuinely fresh
      # capture just after the fixed deadline. Its late completion cannot reset
      # the deadline because admission rejects it first.
      for now in (11.0, 12.0, 14.0, 16.0, 18.0, 20.0, 21.9):
        source.now = now
        waiting = await http.get("/api/frame", params={"view": view}, headers=headers)
        assert waiting.status == 204
      renewals = source.leases
      source.readers[0].release.set()
      await _wait_event(source.readers[0].finished)
      source.now = 22.0
      expired = await http.get("/api/frame", params={"view": view}, headers=headers)
      assert expired.status == 409
      assert source.readers[0].fresh
      assert source.leases == renewals
      assert source.cleared == 1
    finally:
      for reader in source.readers:
        reader.release.set()
      await http.close()
  asyncio.run(run())


@pytest.mark.parametrize("revocation", ["gear", "owner"])
def test_inflight_request_is_revoked_on_gear_or_owner_change(owner_store, revocation):
  async def run():
    owner, origin, pairing_key = owner_store
    source = SlowSource()
    http, viewer, headers = await _open_authenticated_client(owner, origin, pairing_key, source)
    pending = None
    try:
      view = await _start_view(http, headers, "driver")
      initial = await http.get("/api/frame", params={"view": view}, headers=headers)
      assert initial.status == 204
      await _wait_event(source.readers[0].entered)

      entered = _watch_frame_entry(viewer, view)
      pending = asyncio.create_task(http.get("/api/frame", params={"view": view}, headers=headers))
      await asyncio.wait_for(entered.wait(), 1.0)
      await asyncio.sleep(0)  # Let Viewer.frame reach its bounded wait.
      if revocation == "gear":
        source.parked = False
        status = await asyncio.wait_for(http.get("/api/status", headers=headers), 1.0)
        assert status.status == 409
      else:
        with owner.locked():
          owner.rotate(owner.read())

      revoked = await asyncio.wait_for(pending, 1.0)
      assert revoked.status == (409 if revocation == "gear" else 401)
      assert viewer.view is None
      assert not source.readers[0].finished.is_set()
      assert not source.readers[0].closed.is_set()
    finally:
      if source.readers:
        source.readers[0].release.set()
      if pending is not None and not pending.done():
        pending.cancel()
      if source.readers:
        await _wait_event(source.readers[0].finished)
        await _wait_event(source.readers[0].closed)
        assert not source.readers[0].close_before_finish
      await http.close()
  asyncio.run(run())


def test_lens_replacement_never_returns_late_old_frame_and_serializes_capture(owner_store):
  async def run():
    owner, origin, pairing_key = owner_store
    source = SlowSource()
    http, viewer, headers = await _open_authenticated_client(owner, origin, pairing_key, source)
    tasks = []
    try:
      old_view = await _start_view(http, headers, "driver")
      first_old = asyncio.create_task(http.get("/api/frame", params={"view": old_view}, headers=headers))
      tasks.append(first_old)
      await _wait_for_reader(source, 0)
      await _wait_event(source.readers[0].entered)
      assert (await asyncio.wait_for(first_old, 1.0)).status == 204

      entered = _watch_frame_entry(viewer, old_view)
      waiting_old = asyncio.create_task(http.get("/api/frame", params={"view": old_view}, headers=headers))
      tasks.append(waiting_old)
      await asyncio.wait_for(entered.wait(), 1.0)
      await asyncio.sleep(0)  # The old request is suspended on the capture job.
      new_view = await _start_view(http, headers, "road")
      old_result = await asyncio.wait_for(waiting_old, 1.0)
      assert old_result.status == 409
      assert viewer.view == new_view and viewer.lens == "road"

      # A replacement request cannot launch a second native read until its
      # predecessor exits; late bytes retain the old view token and stay hidden.
      next_frame = await asyncio.wait_for(http.get("/api/frame", params={"view": new_view}, headers=headers), 1.0)
      assert next_frame.status == 204
      assert len(source.readers) == 2 and source.readers[0].calls == ["driver"]
      assert source.readers[1].calls == []
      assert source.max_active_reads == 1
      assert not source.readers[0].closed.is_set()

      source.readers[0].release.set()
      await _wait_event(source.readers[0].finished)
      await _wait_event(source.readers[0].closed)
      assert not source.readers[0].close_before_finish

      new_frame = await asyncio.wait_for(http.get("/api/frame", params={"view": new_view}, headers=headers), 1.0)
      assert new_frame.status == 200
      assert await new_frame.read() == b"frame:1:road"
      assert source.readers[1].calls == ["road"]
      assert source.max_active_reads == 1
      assert source.readers[1].closed.is_set() is False
    finally:
      for reader in source.readers:
        reader.release.set()
      for task in tasks:
        if not task.done():
          task.cancel()
      if source.readers:
        for reader in source.readers:
          if reader.entered.is_set():
            await _wait_event(reader.finished)
      await http.close()
  asyncio.run(run())


def test_completed_capture_with_stale_source_frame_returns_no_content(owner_store):
  async def run():
    owner, origin, pairing_key = owner_store
    source = SlowSource()
    http, _viewer, headers = await _open_authenticated_client(owner, origin, pairing_key, source)
    try:
      view = await _start_view(http, headers, "road")
      first = await http.get("/api/frame", params={"view": view}, headers=headers)
      assert first.status == 204
      reader = source.readers[0]
      await _wait_event(reader.entered)
      reader.fresh = False  # The executor finishes, but its EOF is beyond source freshness.
      reader.release.set()
      await _wait_event(reader.finished)

      stale = await asyncio.wait_for(http.get("/api/frame", params={"view": view}, headers=headers), 1.0)
      assert stale.status == 204
      assert await stale.read() == b""
      assert reader.calls == ["road"]
      assert source.max_active_reads == 1
    finally:
      for reader in source.readers:
        reader.release.set()
      await http.close()
  asyncio.run(run())
