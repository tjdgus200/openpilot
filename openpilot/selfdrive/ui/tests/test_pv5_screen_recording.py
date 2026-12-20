"""Exercise parked recording ownership with an isolated writer and no vehicle."""
import ast
import queue
import subprocess
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace


OPENPILOT = Path(__file__).resolve().parents[3]
UI = OPENPILOT / 'selfdrive/ui'


def load_methods(source, class_name, names, scope):
  tree = ast.parse(source.read_text(encoding='utf-8'))
  cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == class_name)
  cls.bases = []
  cls.body = [n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name in names]
  exec(compile(ast.Module(body=[cls], type_ignores=[]), str(source), 'exec'), scope)
  return scope[class_name]()


class TestPv5ScreenRecording(unittest.TestCase):
  def test_inhibit_detaches_writer_and_waits_for_old_segment_before_restart(self):
    app = load_methods(OPENPILOT / 'system/ui/lib/application.py', 'GuiApplication',
                       {'set_recording_inhibited', 'screen_recording_available', '_detach_ffmpeg',
                        '_finish_parked_recording', '_ffmpeg_writer_thread', 'start_recording'},
                       {'threading': threading, 'queue': queue, 'subprocess': subprocess})
    allow_write = threading.Event()
    entered_write = threading.Event()
    calls = []

    def write(data):
      entered_write.set()
      allow_write.wait(timeout=1)
      calls.append(data)

    proc = SimpleNamespace(stdin=SimpleNamespace(write=write, close=lambda: calls.append('close')),
                           wait=lambda *, timeout: calls.append('wait'), kill=lambda: calls.append('kill'))
    frames = queue.Queue(maxsize=1)
    frames.put_nowait(b'previous frame')
    stop = threading.Event()
    writer = threading.Thread(target=app._ffmpeg_writer_thread, args=(proc, frames, stop), daemon=True)
    app._ffmpeg_thread, app._ffmpeg_queue, app._ffmpeg_stop_event, app._ffmpeg_proc = writer, frames, stop, proc
    app._record_enabled, app._recording_inhibited, app._parked_recording_close = True, False, None
    app._ensure_render_texture_for_recording = lambda: self.fail('recording restarted while blocked')
    writer.start()
    self.assertTrue(entered_write.wait(timeout=1))
    frames.put_nowait(b'already queued')  # A full queue leaves no room for a sentinel.
    try:
      app.set_recording_inhibited(True)
      self.assertFalse(app._record_enabled)
      self.assertIsNone(app._ffmpeg_queue)
      self.assertFalse(app.screen_recording_available())
      self.assertTrue(writer.is_alive())  # The GUI call did not wait on the writer.
      app.start_recording()
      app.set_recording_inhibited(False)
      self.assertFalse(app.screen_recording_available())
      app.start_recording()
    finally:
      allow_write.set()
      app._parked_recording_close.join(timeout=3)
    self.assertTrue(app.screen_recording_available())
    self.assertEqual(calls, [b'previous frame', b'already queued', 'close', 'wait'])

  def test_unresponsive_muxer_is_killed_and_reaped(self):
    app = load_methods(OPENPILOT / 'system/ui/lib/application.py', 'GuiApplication',
                       {'_finish_parked_recording'}, {'queue': queue, 'subprocess': subprocess})
    calls = []

    def wait(timeout=None):
      calls.append(('wait', timeout))
      if timeout is not None:
        raise subprocess.TimeoutExpired('ffmpeg', timeout)

    writer = SimpleNamespace(join=lambda *, timeout: calls.append(('join', timeout)), is_alive=lambda: False)
    proc = SimpleNamespace(wait=wait, kill=lambda: calls.append(('kill', None)))
    app._finish_parked_recording(writer, queue.Queue(), threading.Event(), proc)
    self.assertEqual(calls, [('join', 2), ('wait', 2), ('kill', None), ('wait', None)])

  def test_dark_and_touch_commands_are_consumed_and_saved_preference_resumes(self):
    layouts = [('layouts/main.py', 'MainLayout'), ('mici/layouts/main.py', 'MiciMainLayout')]
    for filename, cls in layouts:
      with self.subTest(layout=cls):
        gui = SimpleNamespace(available=False, recording=False, calls=[])
        gui.screen_recording_available = lambda: gui.available
        gui.is_recording = lambda: gui.recording

        def start():
          gui.calls.append('start')
          gui.recording = True

        gui.start_recording = start
        gui.stop_recording = lambda: self.fail('a parked RECORD STOP command replayed')
        params = SimpleNamespace(get_bool=lambda key: True, put_bool_nonblocking=lambda *_: self.fail('saved preference changed'))
        ui = SimpleNamespace(started=True, params=params)
        layout = load_methods(UI / filename, cls, {'discard_record_command', '_handle_carrot_record_cmd', '_sync_screen_record_state'},
                              {'gui_app': gui, 'ui_state': ui, 'time': time})
        layout._last_carrot_cmd_idx = 0
        layout._screen_record_param = SimpleNamespace(refresh=lambda now: True)
        msg = SimpleNamespace(carrotCmd='RECORD', carrotArg='STOP', carrotCmdIndex=1)
        sm = {'carrotMan': msg}
        layout.discard_record_command(sm)  # Dark screen update on standby entry.
        msg.carrotCmdIndex = 2
        self.assertFalse(layout._handle_carrot_record_cmd(sm))  # Rendering after touch.
        self.assertEqual(gui.calls, [])
        self.assertEqual(layout._last_carrot_cmd_idx, 2)
        msg.carrotCmdIndex = 3
        layout.discard_record_command(sm)  # Consume a final message before wake renders.
        gui.available = True
        self.assertTrue(layout._handle_carrot_record_cmd(sm))
        self.assertEqual(gui.calls, ['start'])
