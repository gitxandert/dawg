"""Run with: python3 -m unittest discover tests"""
import contextlib
import io
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import dawgd

TID = "t1"


class Messages(unittest.TestCase):
    """A message from the inbox reaches the agent, whatever became of its earlier asks."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = {k: v for k, v in os.environ.items() if not k.startswith(("HERDR_", "DAWG_"))}
        for patch in (mock.patch.object(dawgd, "STATE_DIR", Path(tmp.name)),
                      mock.patch.object(dawgd, "THREADS_DIR", Path(tmp.name) / "threads"),
                      mock.patch.object(dawgd, "notify", return_value=True),
                      mock.patch.object(dawgd, "load_settings", return_value={"base_url": "http://x", "tap": "none"}),
                      mock.patch.object(dawgd, "load_actions", return_value={}),
                      mock.patch.dict(os.environ, env, clear=True)):
            patch.start()
            self.addCleanup(patch.stop)
        dawgd.new_thread("test", tid=TID)
        self.waiter = subprocess.Popen(["sleep", "60"])
        self.addCleanup(self.stop_waiting)

    def stop_waiting(self):
        self.waiter.kill()
        self.waiter.wait()

    def open_ask(self, **req):
        rid = "a" * 32
        questions = [{"message": "Part 1 is half done", "options": []}]
        dawgd.write_json(dawgd.req_path(rid), {
            "id": rid, "title": "t", "questions": questions, "allow_text": True, "handoff": False,
            "created": time.time(), "expires": time.time() + 60, "thread": TID, **req})
        dawgd.post(TID, {"kind": "ask", "from": "agent", "rid": rid, "questions": questions},
                   lambda m: m["open_asks"].append(rid))
        return rid

    def send(self, text):
        sent = []
        handler = SimpleNamespace(read_json=lambda: {"thread": TID, "text": text},
                                  send_json=lambda data, code=200: sent.append(data),
                                  server=SimpleNamespace(settings={}))
        with mock.patch.object(dawgd, "deliver"):
            dawgd.Handler.api_post(handler, "send")
        return sent[0]

    def ask(self):
        args = SimpleNamespace(cmd="ask", thread=TID, title="t", message="Start part 2?", options=[],
                               questions=None, text=True, wait=False, handoff=False, json=True,
                               expires=60, group=None, file=[])
        err = io.StringIO()
        with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
            return dawgd.ask(args), err.getvalue()

    def test_answers_an_ask_someone_waits_on(self):
        rid = self.open_ask(waiter=dawgd.proc_id(self.waiter.pid))
        self.assertEqual(self.send("go on"), {"answered": rid})
        self.assertEqual(dawgd.queued_count(TID), 0)

    def test_queues_once_the_wait_was_stopped(self):
        rid = self.open_ask(waiter=dawgd.proc_id(self.waiter.pid))
        self.stop_waiting()
        self.assertFalse(dawgd.ask_open(rid))
        self.assertEqual(self.send("go on"), {"queued": True})
        self.assertEqual([m["body"] for m in dawgd.take_queued(TID)], ["go on"])

    def test_answer_to_an_ask_nobody_waits_on_is_queued(self):
        self.open_ask(waiter=None)
        self.send("go on")
        self.assertEqual([dawgd.queued_text(m) for m in dawgd.take_queued(TID)], ["go on"])

    def test_ask_is_held_back_until_messages_are_read(self):
        self.send("go on")
        code, err = self.ask()
        self.assertEqual(code, 5)
        self.assertIn(f"dawg inbox -T {TID}", err)
        dawgd.notify.assert_not_called()
        dawgd.take_queued(TID)
        self.assertEqual(self.ask()[0], 0)


if __name__ == "__main__":
    unittest.main()
