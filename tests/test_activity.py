"""Run with: python3 -m unittest discover tests"""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import dawgd

SID = "00000000-0000-0000-0000-000000000000"


def line(kind, content, sec, mid=None, stop="tool_use", **extra):
    msg = {"content": content, **({"id": mid, "stop_reason": stop} if mid else {})}
    return json.dumps({"type": kind, "uuid": f"u{sec}", "timestamp": f"2026-01-01T00:00:{sec:02}.000Z",
                       "message": msg, **extra}) + "\n"


def call(tid, sec, mid, name="Bash", **args):
    return line("assistant", [{"type": "tool_use", "id": tid, "name": name, "input": args}], sec, mid)


def result(tid, sec, **extra):
    return line("user", [{"type": "tool_result", "tool_use_id": tid, "content": "out"}], sec, **extra)


class Activity(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.log = Path(tmp.name) / "proj" / f"{SID}.jsonl"
        self.subs = self.log.with_suffix("") / "subagents"
        self.subs.mkdir(parents=True)
        self.addCleanup(setattr, dawgd, "CLAUDE_PROJECTS", dawgd.CLAUDE_PROJECTS)
        dawgd.CLAUDE_PROJECTS = Path(tmp.name)
        ticks = Path("/proc/self/stat").read_text().rsplit(")", 1)[1].split()[19]
        self.meta = {"agent": {"kind": "claude", "proc": f"{os.getpid()}:{ticks}"},
                     "usage": {"session_id": SID}}

    def sub(self, name, text, **info):
        (self.subs / f"agent-{name}.jsonl").write_text(text)
        (self.subs / f"agent-{name}.meta.json").write_text(json.dumps({"description": name, **info}))

    def test_running_then_done_with_diff(self):
        self.log.write_text(line("user", "do it", 1) + call("a", 2, "m1", "Edit", file_path="/x/f.py",
                                                            old_string="1", new_string="2"))
        self.assertEqual(dawgd.current_step(self.log)["title"], "Edit f.py")
        self.assertEqual(dawgd.read_steps(self.log)["steps"][-1]["diff"], ["-1", "+2"])
        with open(self.log, "a") as f:
            f.write(result("a", 3, toolUseResult={"filePath": "/x/f.py", "structuredPatch": [
                {"newStart": 7, "lines": [" 0", "-1", "+2"]}]}) + '{"half":')
        step = dawgd.read_steps(self.log)["steps"][-1]
        self.assertEqual((step["state"], step["diff"]), ("done", ["@@ /x/f.py:7", " 0", "-1", "+2"]))
        self.assertEqual(dawgd.current_step(self.log)["title"], "Working…")

    def test_ended_and_interrupted_turns_have_no_step(self):
        self.log.write_text(line("assistant", [{"type": "text", "text": "Done"}], 1, "m1", "end_turn"))
        self.assertIsNone(dawgd.current_step(self.log))
        self.log.write_text(call("a", 1, "m1", command="sleep 9") +
                            line("user", [{"type": "text", "text": "[Request interrupted by user]"}], 2))
        self.assertIsNone(dawgd.current_step(self.log))
        self.assertEqual(dawgd.read_steps(self.log)["steps"][0]["state"], "stopped")

    def test_subagent_states(self):
        self.log.write_text(line("assistant", [{"type": "text", "text": "Waiting"}], 1, "m1", "end_turn"))
        running = call("a", 1, "m1", command="make", description="Build it")
        self.sub("live", running)
        self.sub("done", running, finished=True)
        self.sub("killed", running, stoppedByUser=True)
        self.sub("orphan", running)
        os.utime(self.subs / "agent-orphan.jsonl", (1, 1))  # from before the agent was restarted
        rows = dawgd.subagents(self.meta, self.log, True)
        self.assertEqual({a["title"]: a["state"] for a in rows}, {
            "live": "working", "done": "finished", "killed": "stopped", "orphan": "stopped"})
        self.assertEqual(rows[0]["step"]["title"], "Build it")
        self.assertEqual(dawgd.live_activity(self.meta), {"step": None, "subagents": 1})

    def test_changed_format_does_not_raise(self):
        self.log.write_text('{"type": "assistant", "message": {"content": [1]}}\n')
        self.assertIsNone(dawgd.live_activity(self.meta))

    def test_codex_session_and_subagent(self):
        self.addCleanup(setattr, dawgd, "CODEX_SESSIONS", dawgd.CODEX_SESSIONS)
        dawgd.CODEX_SESSIONS = self.log.parent / "codex"
        day = dawgd.CODEX_SESSIONS / "2026" / "01" / "01"
        day.mkdir(parents=True)
        child = SID.replace("0", "1")

        def write(sid, head, *payloads):
            rows = [{"id": sid, "session_id": SID, **head}, *payloads]
            path = day / f"rollout-x-{sid}.jsonl"
            path.write_text("".join(json.dumps({"timestamp": f"2026-01-01T00:00:{i:02}.000Z", "ordinal": i,
                                                "payload": p}) + "\n" for i, p in enumerate(rows)))
            return path

        start = {"type": "task_started", "turn_id": "t"}
        script = {"type": "custom_tool_call", "name": "exec", "call_id": "c",
                  "input": 'await tools.exec_command({cmd:"echo \\"hi\\"","workdir":"/"})'}
        patch = {"type": "item_completed", "item": {"type": "FileChange", "id": "f", "status": "completed", "changes": {
            "/x/f.py": {"type": "update", "unified_diff": "@@ -1 +1 @@\n-1\n+2\n"}}}}
        ran = {"type": "item_completed", "item": {"type": "CommandExecution", "id": "e", "exit_code": 2}}
        output = {"type": "custom_tool_call_output", "call_id": "c", "output": [{"type": "input_text", "text": "hi"}]}
        log = write(SID, {}, start, script, patch, ran, output, {"type": "task_complete"})
        # The child's log starts with a copy of its parent's, up to ordinal 3.
        sub = write(child, {"parent_thread_id": SID, "agent_path": "/root/look", "subagent_history_start_ordinal": 3},
                    start, {**script, "call_id": "copied"}, start, script)
        self.meta["agent"]["kind"] = "codex"

        self.assertEqual(dawgd.session_log(self.meta), log)
        step, = dawgd.read_steps(log)["steps"]
        self.assertEqual((step["title"], step["input"], step["state"], step["output"]),
                         ('echo "hi"', 'echo "hi"', "failed", "hi"))
        self.assertEqual(step["diff"], ["@@ /x/f.py", "@@ -1 +1 @@", "-1", "+2"])
        self.assertEqual([s["id"] for s in dawgd.read_steps(sub)["steps"]], ["c"])
        row, = dawgd.subagents(self.meta, log, True)
        self.assertEqual((row["id"], row["title"], row["state"], row["step"]["title"]),
                         (child, "look", "working", 'echo "hi"'))
        with open(log), open(sub):  # one process writes both; only the parent's is the session
            self.assertEqual(dawgd.codex_rollout(self.meta["agent"]["proc"]), log)


if __name__ == "__main__":
    unittest.main()
