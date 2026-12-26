"""Run with: python3 -m unittest discover tests"""
import contextlib
import io
import json
import os
import socket
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib.parse import quote
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import dawgd

TID = "t1"


class Files(unittest.TestCase):
    """Files an agent attaches are copied into its thread and served from there."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        env = {k: v for k, v in os.environ.items() if not k.startswith(("HERDR_", "DAWG_"))}
        for patch in (mock.patch.object(dawgd, "STATE_DIR", self.dir / "state"),
                      mock.patch.object(dawgd, "THREADS_DIR", self.dir / "state" / "threads"),
                      mock.patch.object(dawgd, "notify", return_value=True),
                      mock.patch.object(dawgd, "load_settings", return_value={"base_url": "http://x", "tap": "none"}),
                      mock.patch.object(dawgd, "load_actions", return_value={}),
                      mock.patch.object(dawgd.Handler, "log_message"),
                      mock.patch.dict(os.environ, env, clear=True)):
            patch.start()
            self.addCleanup(patch.stop)
        dawgd.new_thread("test", tid=TID)
        srv = ThreadingHTTPServer(("127.0.0.1", 0), dawgd.Handler)
        srv.token, srv.settings = "token", {"max_output": 100}
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        self.base = f"http://127.0.0.1:{srv.server_port}"

    def make(self, name, data=b"hello"):
        path = self.dir / name
        path.write_bytes(data)
        return path

    def attach(self, name, data=b"hello"):
        return dawgd.attach(TID, [self.make(name, data)])[0]

    def get(self, f, query="", **headers):
        req = urllib.request.Request(f"{self.base}/f/{f['id']}/x{query}", headers=headers)
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, r.headers, r.read()
        except urllib.error.HTTPError as err:
            with err:
                return err.code, err.headers, err.read()

    def send(self, message, *files):
        args = SimpleNamespace(cmd="send", thread=TID, title="t", message=message, file=[str(f) for f in files],
                               url=None, group=None, level=None, sound=None)
        with contextlib.redirect_stderr(io.StringIO()):
            return dawgd.send_cmd(args)

    def test_keeps_its_own_copy(self):
        src = self.make("a report.md", b"# Hi")
        self.send("Here", src)
        src.unlink()
        entry = dawgd.read_log(TID)[-1]
        self.assertEqual([(f["name"], f["size"], f["kind"]) for f in entry["files"]], [("a report.md", 4, "markdown")])
        self.assertEqual(self.get(entry["files"][0])[2], b"# Hi")

    def test_push_text_leaves_out_the_name(self):
        self.send("", self.make("secret-plan.pdf"))
        self.assertEqual(dawgd.notify.call_args.args[1], "📎 1 file in the inbox")
        self.assertEqual(dawgd.load_thread(TID)["preview"], "📎 secret-plan.pdf")

    def test_unreadable_file_sends_nothing(self):
        with self.assertRaises(SystemExit):
            self.send("Here", self.make("ok.txt"), self.dir / "missing.txt")
        self.assertEqual(dawgd.read_log(TID), [])
        dawgd.notify.assert_not_called()

    def test_ask_that_fails_to_send_leaves_no_copy(self):
        dawgd.notify.return_value = False
        args = SimpleNamespace(cmd="ask", thread=TID, title="t", message="OK?", options=[], questions=None, text=True,
                               wait=False, handoff=False, json=True, expires=60, group=None,
                               file=[str(self.make("a.txt"))])
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(dawgd.ask(args), 4)
        self.assertEqual(list(dawgd.files_dir(TID).iterdir()), [])

    def test_kinds(self):
        for name, data, kind in (("a.MP3", b"\0", "audio"), ("a.py", b"x = 1", "text"), ("a.docx", b"PK\0\xff", "file"),
                                 ("notes", "é".encode() * 5000, "text"), ("big.log", b"x" * (dawgd.MAX_TEXT + 1), "file")):
            self.assertEqual(self.attach(name, data)["kind"], kind, name)

    def test_ranges(self):
        f = self.attach("a.mp3", b"0123456789")
        for ask, code, body, part in (("bytes=0-1", 206, b"01", "bytes 0-1/10"), ("bytes=7-", 206, b"789", "bytes 7-9/10"),
                                      ("bytes=-3", 206, b"789", "bytes 7-9/10"), ("bytes=8-99", 206, b"89", "bytes 8-9/10"),
                                      ("bytes=10-", 416, b"", "bytes */10"), ("items=1", 200, b"0123456789", None)):
            status, headers, data = self.get(f, Range=ask)
            self.assertEqual((status, data, headers["Content-Range"]), (code, body, part), ask)
            self.assertEqual(headers["Content-Length"], str(len(body)))

    def test_headers(self):
        html = self.get(self.attach("a.html", b"<script>1</script>"))[1]
        self.assertIn("sandbox", html["Content-Security-Policy"])
        self.assertNotIn("allow-same-origin", html["Content-Security-Policy"])
        pdf = self.attach("naïve\r\nX: 1.pdf")
        self.assertEqual(self.get(pdf)[1]["Content-Disposition"], "inline; filename*=UTF-8''na%C3%AFve%0D%0AX%3A%201.pdf")
        self.assertTrue(self.get(pdf, "?dl=1")[1]["Content-Disposition"].startswith("attachment"))

    def test_unknown_ids(self):
        self.attach("a.txt")
        for fid in ("0" * 32, "*", "..", "%2e%2e"):
            self.assertEqual(self.get({"id": fid})[0], 404, fid)

    def api(self, call, body, prefix="m/token"):
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        try:
            with urllib.request.urlopen(f"{self.base}/{prefix}/api/{call}", data) as r:
                return r.status, json.load(r)
        except urllib.error.HTTPError as err:
            with err:
                return err.code, json.load(err)

    def upload(self, name, data=b"hello", thread=TID):
        return self.api(f"upload?thread={thread}&name={quote(name)}", data)

    def test_user_files_reach_the_agent_as_paths(self):
        code, f = self.upload("my photo.png", b"\x89PNG")
        self.assertEqual((code, f["name"], f["kind"], f["size"]), (200, "my photo.png", "image", 4))
        with mock.patch.object(dawgd, "deliver"):
            self.assertEqual(self.api("send", {"thread": TID, "text": "See this", "files": [f["id"]]}), (200, {"queued": True}))
        self.assertEqual(dawgd.load_thread(TID)["preview"], "You: 📎 See this")
        entry = dawgd.take_queued(TID)[0]
        self.assertEqual((entry["shown"], entry["files"]), ("See this", [f]))
        text, path = dawgd.queued_text(entry).rsplit("\n", 1)
        self.assertEqual(text, "See this\n\nFiles from the user:")
        self.assertEqual(Path(path).read_bytes(), b"\x89PNG")

    def test_a_file_alone_answers_an_open_ask(self):
        rid = "a" * 32
        qs = [{"message": "Got a screenshot?", "options": []}]
        dawgd.write_json(dawgd.req_path(rid), {"id": rid, "title": "t", "questions": qs, "allow_text": True, "handoff": True,
                                               "created": time.time(), "expires": time.time() + 60, "thread": TID})
        dawgd.post(TID, {"kind": "ask", "from": "agent", "rid": rid, "questions": qs}, lambda m: m["open_asks"].append(rid))
        f = self.upload("s.png")[1]
        self.assertEqual(self.api("send", {"thread": TID, "text": "", "files": [f["id"]]})[1], {"answered": rid})
        path = str(dawgd.file_by_id(f["id"]))
        self.assertEqual(dawgd.load_answer(rid)["answers"][0]["text"], f"Files from the user:\n{path}")
        self.assertEqual(dawgd.queued_text(dawgd.take_queued(TID)[0]), f"Files from the user:\n{path}")
        self.assertEqual(dawgd.load_thread(TID)["preview"], "You: 📎 s.png")

    def test_files_with_a_question_card_reply(self):
        rid = "b" * 32
        qs = [{"message": "Ship it?", "options": ["Yes", "No"]}, {"message": "Any reference?", "options": []},
              {"message": "Anything else?", "options": ["Nope"]}]
        dawgd.write_json(dawgd.req_path(rid), {"id": rid, "title": "t", "questions": qs, "allow_text": True, "handoff": True,
                                               "created": time.time(), "expires": time.time() + 60, "thread": TID})
        dawgd.post(TID, {"kind": "ask", "from": "agent", "rid": rid, "questions": qs}, lambda m: m["open_asks"].append(rid))
        a, b = self.upload("a.png")[1], self.upload("b.pdf")[1]
        answers = [{"option": "Yes", "text": "like this", "files": [a["id"]]},
                   {"option": "message", "text": "", "files": [b["id"]]}, {"option": "Nope", "text": ""}]
        body = {"thread": TID, "rid": rid, "answers": answers}
        bad = [answers[0], {**answers[1], "files": ["0" * 32]}, answers[2]]
        self.assertEqual(self.api("answer", {**body, "answers": bad})[0], 400)
        self.assertEqual(self.api("answer", {**body, "answers": [answers[0], {"option": "message"}, answers[2]]})[0], 400)
        self.assertEqual(self.api("answer", body), (200, {"answered": rid}))
        one, two, three = dawgd.load_answer(rid)["answers"]
        where = {f["id"]: dawgd.file_by_id(f["id"]) for f in (a, b)}
        self.assertEqual((one["option"], one["shown"], one["files"]), ("Yes", "like this", [a]))
        self.assertEqual(one["text"], f"like this\n\nFiles from the user:\n{where[a['id']]}")
        self.assertEqual(two["text"], f"Files from the user:\n{where[b['id']]}")
        self.assertEqual((three["option"], three["text"], "files" in three), ("Nope", "", False))
        prompt = dawgd.queued_text(dawgd.take_queued(TID)[0])
        self.assertIn(str(where[a["id"]]), prompt)
        self.assertIn(str(where[b["id"]]), prompt)

    def test_upload_names_stay_in_the_thread(self):
        for name, kept in (("../../x.txt", ".._.._x.txt"), ("a\nrm -rf.txt", "a_rm -rf.txt"), ("..", "file"), ("", "file"),
                           ("é" * 300 + ".jpg", "é" * 75 + ".jpg")):
            f = self.upload(name)[1]
            self.assertEqual(f["name"], kept)
            self.assertEqual(dawgd.file_by_id(f["id"]).parent.parent, dawgd.files_dir(TID))

    def test_upload_limits(self):
        with mock.patch.object(dawgd, "MAX_UPLOAD", 3):
            self.assertEqual(self.upload("a.txt")[0], 413)
        self.assertEqual(self.upload("a.txt", thread="nope")[0], 404)
        dawgd.new_thread("other", tid="t2")
        key = dawgd.load_thread(TID)["key"]
        self.assertEqual(self.api("upload?thread=t2&name=a", b"x", prefix=f"i/{key}")[0], 403)
        other = self.upload("a.txt", thread="t2")[1]
        self.assertEqual(self.api("send", {"thread": TID, "text": "x", "files": [other["id"]]})[0], 400)
        self.assertEqual(dawgd.read_log(TID), [])

    def test_a_cut_off_upload_leaves_nothing(self):
        with socket.create_connection(self.base[7:].split(":")) as s:
            s.sendall(f"POST /m/token/api/upload?thread={TID}&name=a.txt HTTP/1.0\r\nContent-Length: 10\r\n\r\nabc".encode())
            s.shutdown(socket.SHUT_WR)
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertIn(b" 500 ", s.makefile("rb").readline())
        self.assertEqual(list(dawgd.files_dir(TID).iterdir()), [])

    def test_deleted_with_the_thread(self):
        f = self.attach("a.txt")
        old = time.time() - 40 * 86400
        os.utime(dawgd.thread_path(TID), (old, old))
        dawgd.purge_old(7, 30)
        self.assertFalse(dawgd.files_dir(TID).exists())
        self.assertEqual(self.get(f)[0], 404)


if __name__ == "__main__":
    unittest.main()
