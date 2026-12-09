import multiprocessing
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

import openpilot.cereal.messaging as messaging
from openpilot.selfdrive.ui.feedback import feedbackd


def test_bookmark(monkeypatch):
  shm = "/tmp" if sys.platform == "darwin" else "/dev/shm"
  with TemporaryDirectory(prefix="msgq_", dir=shm) as queue_dir:
    monkeypatch.setenv("OPENPILOT_PREFIX", Path(queue_dir).name.removeprefix("msgq_"))
    pm = messaging.PubMaster(['bookmarkButton'])
    sm = messaging.SubMaster(['userBookmark'])
    process = multiprocessing.get_context('spawn').Process(target=feedbackd.main)
    process.start()

    try:
      assert pm.wait_for_readers_to_update('bookmarkButton', timeout=5)
      sm.update(timeout=200)
      assert not sm.updated['userBookmark']

      # The relay accepts a button event regardless of its valid bit.
      for valid in (True, False):
        button = messaging.new_message('bookmarkButton', valid=valid, logMonoTime=1)
        pm.send('bookmarkButton', button)
        sm.update(timeout=1000)
        assert sm.updated['userBookmark']
        assert sm.valid['userBookmark']
        assert sm.logMonoTime['userBookmark'] > button.logMonoTime
        sm.update(timeout=200)
        assert not sm.updated['userBookmark']
    finally:
      process.terminate()
      process.join(timeout=5)
      if process.is_alive():
        process.kill()
        process.join()
      process.close()
