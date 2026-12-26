#!/usr/bin/env python3
"""dawgd - reply to push notifications from your phone.

Subcommands:
  dawgd.py serve                     run the reply server (Tailscale-only)
  dawgd.py ask [opts] MESSAGE OPT..  send a request with reply options
  dawgd.py ask [opts] --questions F  send several questions behind one link
  dawgd.py send -T ID [opts] MESSAGE post to a thread, and text it unless muted
  dawgd.py status -T ID STATUS [NOTE] set a thread's status: busy, blocked, idle
  dawgd.py inbox -T ID [-w]          print messages queued for a thread
  dawgd.py thread new -t TITLE       start a thread; prints its id
  dawgd.py statusline                Claude Code status line: reports model and usage

A request is a notification whose tap opens a page with one button per
option. A request with several questions shows them one at a time, then
a review step, and returns all the answers together. Options whose name
matches an action in actions.toml run that action's fixed command when
chosen; other options are just recorded so a waiting script can read them.

A thread is one agent's conversation. The inbox page (/m/<token>) lists
every thread with its status, shows its messages and asks, answers asks
inline, queues messages for the agent, mutes a thread's texts, and starts
new agents in herdr. For agents in herdr it also shows and switches their
mode, and mirrors menus in their terminal (such as a plan's approval) into
the thread, where picking an option presses it in the terminal. It also
shows what Claude and Codex agents and their subagents are doing, step by step.

Agents attach files to a message or ask with -f. dawg keeps a copy with the
thread and serves it at /f/<id>/<name>, where the id is an unguessable secret.
Files the user sends from the inbox are kept the same way, and the agent gets
their paths with the message.

Files:
  ~/.config/dawg/actions.toml   documented action keys -> fixed commands
  ~/.config/dawg/dawgd.toml     server settings (bind, port, base_url)
  ~/.config/dawg/token          secret for the standing-actions page
  ~/.local/state/dawg/          pending requests and answers
  ~/.local/state/dawg/threads/  thread metadata, message logs and attached files
"""

import argparse
import codecs
import contextlib
import fcntl
import functools
import hashlib
import hmac
import html
import json
import os
import re
import secrets
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
import tomllib
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlsplit

CONFIG_DIR = Path.home() / ".config" / "dawg"
STATE_DIR = Path.home() / ".local" / "state" / "dawg"
ACTIONS_FILE = CONFIG_DIR / "actions.toml"
SETTINGS_FILE = CONFIG_DIR / "dawgd.toml"
TOKEN_FILE = CONFIG_DIR / "token"
THREADS_DIR = STATE_DIR / "threads"
USAGE_FILE = STATE_DIR / "usage.json"
INBOX_PAGE = Path(__file__).with_name("inbox.html")
ICON = Path(__file__).with_name("icon.png")
DAWG = shutil.which("dawg") or str(Path(__file__).with_name("dawg"))
HERDR = shutil.which("herdr")

STATUSES = ("busy", "blocked", "idle")
# Texts sent without a thread land here.
NOTIFICATIONS = "notifications"
COOKIE = "dawg_inbox"
# Agents the inbox can start in herdr, and the keys it can press for them.
AGENT_KINDS = ("claude", "codex")
HERDR_KEYS = ("enter", "esc", "up", "down", "tab", "ctrl+c", "1", "2", "3", "y", "n")

# Option recorded when the user sends their own message instead of a listed option.
MESSAGE = "message"

DEFAULT_SETTINGS = {
    "bind": "127.0.0.1",
    "port": 8787,
    "base_url": None,  # set in dawgd.toml; install.sh fills it in
    "max_output": 1500,
    "keep_days": 7,
    "thread_keep_days": 30,
    "herdr_session": None,  # run herdr against a named session instead of the default
    # What tapping a text opens. Bark hands every link to the browser as a new
    # tab, so by default a tap does nothing and the inbox stays the one tab.
    "tap": "none",  # or "questions": asks link to the inbox; "all": every text does
    "usage_alerts": [80, 95],  # text when a 5-hour or weekly limit passes these percentages
}

answer_lock = threading.Lock()


def load_settings():
    settings = dict(DEFAULT_SETTINGS)
    if SETTINGS_FILE.exists():
        settings.update(tomllib.loads(SETTINGS_FILE.read_text()))
    return settings


def load_actions():
    """Read actions.toml fresh each time so edits apply without a restart."""
    if not ACTIONS_FILE.exists():
        return {}
    actions = tomllib.loads(ACTIONS_FILE.read_text()).get("action", {})
    for key, a in actions.items():
        if not isinstance(a.get("command"), list) or not a["command"]:
            raise ValueError(f"action {key!r}: command must be a non-empty list")
    return actions


def get_token():
    if not TOKEN_FILE.exists():
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        fd = os.open(TOKEN_FILE, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(secrets.token_urlsafe(24) + "\n")
    return TOKEN_FILE.read_text().strip()


def notify(title, body, url=None, group="dawgd", level=None, sound=None):
    """Send a text; only attach a browser link when a URL is supplied."""
    cmd = [DAWG, "-t", title, "-g", group]
    for flag, value in (("-u", url), ("-a", None if url else "none"), ("-l", level), ("-s", sound)):
        if value:
            cmd += [flag, value]
    # DAWG_DIRECT: dawg sends the text instead of posting it to a thread again.
    env = {**os.environ, "DAWG_DIRECT": "1"}
    try:
        return subprocess.run(cmd + ["--", body], check=False, timeout=20, env=env).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def run_action(key, action, max_output):
    try:
        p = subprocess.run(
            action["command"],
            capture_output=True,
            text=True,
            timeout=action.get("timeout", 30),
            cwd=Path.home(),
        )
        out = (p.stdout + p.stderr).strip() or "(no output)"
        ok = p.returncode == 0
        status = "ok" if ok else f"exit {p.returncode}"
    except subprocess.TimeoutExpired:
        out, ok, status = "", False, "timed out"
    except OSError as e:
        out, ok, status = str(e), False, "failed to start"
    if len(out) > max_output:
        out = out[:max_output] + "\n…(truncated)"
    return {"action": key, "ok": ok, "status": status, "output": out}


# ---------------------------------------------------------------- requests

def req_path(rid):
    return STATE_DIR / f"{rid}.json"


def ans_path(rid):
    return STATE_DIR / f"{rid}.answer.json"


def draft_path(rid):
    return STATE_DIR / f"{rid}.draft.json"


def valid_id(rid):
    return rid.isalnum() and 16 <= len(rid) <= 64


def load_request(rid):
    if not valid_id(rid) or not req_path(rid).exists():
        return None
    req = json.loads(req_path(rid).read_text())
    if "questions" not in req:  # written before multi-question asks
        req["questions"] = [{"message": req.pop("message"), "options": req.pop("options")}]
    return req


def load_answer(rid):
    p = ans_path(rid)
    if not p.exists():
        return None
    ans = json.loads(p.read_text())
    if "answers" not in ans:  # written before multi-question asks
        ans = {"answers": [{"question": "", "option": ans["option"], "text": ans["text"],
                            "result": ans["result"]}], "answered_at": ans["answered_at"]}
    return ans


def load_draft(rid, n):
    """Answers so far and the question being shown; pos == n means review."""
    p = draft_path(rid)
    if p.exists():
        return json.loads(p.read_text())
    return {"pos": 0, "answers": [None] * n}


def write_json(path, data):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2))
    tmp.replace(path)


def purge_old(keep_days, thread_keep_days):
    cutoff = time.time() - keep_days * 86400
    for p in STATE_DIR.glob("*.json"):
        if p.stat().st_mtime < cutoff:
            p.unlink(missing_ok=True)
    cutoff = time.time() - thread_keep_days * 86400
    for p in THREADS_DIR.glob("*.json"):
        if p.stat().st_mtime < cutoff:
            for suffix in (".json", ".log.jsonl", ".lock", ".wait"):
                p.with_name(p.stem + suffix).unlink(missing_ok=True)
            shutil.rmtree(files_dir(p.stem), ignore_errors=True)


def ask_open(rid):
    req = load_request(rid)
    return bool(req) and not ans_path(rid).exists() and time.time() < req["expires"] and not abandoned(req)


def abandoned(req):
    """Whether the `dawg ask -w` waiting on req was stopped, so nobody would read an answer."""
    return bool(req.get("waiter")) and not proc_alive(req["waiter"])


def record_answers(rid, req, answers):
    """Save a request's answers. The caller holds answer_lock and checked it's open."""
    ans = {"answers": answers, "answered_at": time.time()}
    write_json(ans_path(rid), ans)
    draft_path(rid).unlink(missing_ok=True)
    tid = req.get("thread")
    if tid and load_thread(tid):
        def answered(meta):
            meta["open_asks"] = [r for r in meta["open_asks"] if r != rid]
            meta["status"] = "busy"  # the agent has its answer and is back at work
        post(tid, {"kind": "answer", "from": "user", "rid": rid, "answers": answers,
                   # With nobody waiting on the ask, the answer queues like a message.
                   "handoff": bool(req.get("handoff")) or req.get("waiter", "") is None}, answered)
    return ans


def run_answer_actions(rid, req, ans, max_output):
    actions = load_actions()
    for a in ans["answers"]:
        option = a["option"]
        if option != MESSAGE and option in actions:
            a["result"] = run_action(option, actions[option], max_output)
            write_json(ans_path(rid), ans)
            r = a["result"]
            meta = load_thread(req.get("thread", ""))
            if meta:
                post(meta["id"], {"kind": "result", "from": "system", "rid": rid, "result": r})
            notify(f"{'✅' if r['ok'] else '❌'} {option}", r["output"],
                   url=tap_link(load_settings(), meta) if meta else None)


def check_answers(req, answers):
    """Validate inbox answers [{option, text}] against req; return them or an error string."""
    qs = req["questions"]
    if not isinstance(answers, list) or len(answers) != len(qs):
        return "Answer every question."
    out = []
    for q, a in zip(qs, answers):
        option = str(a.get("option") or "")
        said = user_text(req["thread"], a) if req.get("allow_text") else {"text": ""}
        if isinstance(said, str):
            return said
        if option == MESSAGE and req.get("allow_text"):
            if not said["text"]:
                return "Write a message first."
        elif option not in q["options"]:
            return "Pick an option for every question."
        out.append({"question": q["message"], "option": option, "result": None, **said})
    return out


# ---------------------------------------------------------------- threads
#
# A thread is one agent session's conversation: a metadata file and an
# append-only log, written by both dawgd and the CLI, so every change takes
# the thread's file lock. Log entries carry a sequence number; messages the
# user queues are delivered when the agent runs `dawg inbox`.

def thread_path(tid):
    return THREADS_DIR / f"{tid}.json"


def log_path(tid):
    return THREADS_DIR / f"{tid}.log.jsonl"


def files_dir(tid):
    return THREADS_DIR / f"{tid}.files"


# How the inbox shows a file, and the type it's served as. Anything else is
# text if it reads as text, and otherwise only a download.
FILE_TYPES = {
    ".png": ("image", "image/png"), ".jpg": ("image", "image/jpeg"), ".jpeg": ("image", "image/jpeg"),
    ".gif": ("image", "image/gif"), ".webp": ("image", "image/webp"), ".svg": ("image", "image/svg+xml"),
    ".mp3": ("audio", "audio/mpeg"), ".m4a": ("audio", "audio/mp4"), ".aac": ("audio", "audio/aac"),
    ".wav": ("audio", "audio/wav"), ".flac": ("audio", "audio/flac"), ".ogg": ("audio", "audio/ogg"),
    ".oga": ("audio", "audio/ogg"), ".opus": ("audio", "audio/ogg"),
    ".mp4": ("video", "video/mp4"), ".m4v": ("video", "video/mp4"), ".mov": ("video", "video/quicktime"),
    ".webm": ("video", "video/webm"),
    ".pdf": ("pdf", "application/pdf"),
    ".html": ("html", "text/html; charset=utf-8"), ".htm": ("html", "text/html; charset=utf-8"),
}
MAX_UPLOAD = 200_000_000  # bytes, for one file sent from the inbox
MAX_TEXT = 2_000_000  # a longer text file is a download, so opening it can't hang a phone


def file_type(path):
    """Return (kind, content type) for an attached file."""
    if known := FILE_TYPES.get(path.suffix.lower()):
        return known
    if path.stat().st_size <= MAX_TEXT:
        with contextlib.suppress(UnicodeDecodeError), open(path, "rb") as f:
            head = f.read(8192)
            codecs.getincrementaldecoder("utf-8")().decode(head)
            if b"\0" not in head:
                kind = "markdown" if path.suffix.lower() in (".md", ".markdown") else "text"
                return kind, "text/plain; charset=utf-8"
    return "file", "application/octet-stream"


def check_files(args):
    """The files given with -f, or exit if one can't be read."""
    for f in args.file:
        if not os.path.isfile(f) or not os.access(f, os.R_OK):
            sys.exit(f"dawg: can't read {f!r}, so nothing was sent")
    return [Path(f) for f in args.file]


def file_record(path):
    """How a thread's log describes a file kept in it."""
    return {"id": path.parent.name, "name": path.name, "size": path.stat().st_size, "kind": file_type(path)[0]}


def new_file(tid, name):
    """A path in the thread for a file about to be written there."""
    path = files_dir(tid) / secrets.token_hex(16) / name
    path.parent.mkdir(parents=True)
    return path


def safe_name(name):
    """An uploaded file's name, made safe to keep, and to type into an agent's terminal."""
    name = "".join(c if c.isprintable() and c not in "/\\" else "_" for c in name).strip()
    stem, suffix = os.path.splitext(name)
    name = stem.encode()[:150].decode(errors="ignore") + suffix.encode()[:50].decode(errors="ignore")
    return name if name.strip(".") else "file"


def with_files(text, paths):
    """A user's message as its agent gets it: the text, then where the files are."""
    if not paths:
        return text
    return "\n".join([*([text, ""] if text else []), "Files from the user:", *map(str, paths)])


def user_text(tid, data):
    """What the user wrote and attached in the inbox, for the log; or an error string.

    `text` is what the agent gets, with the files' paths. With files, `shown`
    is the text as written, for the inbox.
    """
    shown = str(data.get("text") or "").strip()
    paths = [file_by_id(str(fid)) for fid in data.get("files") or []]
    if not all(p and p.parent.parent == files_dir(tid) for p in paths):
        return "A file is no longer on the server. Attach it again."
    if not paths:
        return {"text": shown}
    return {"text": with_files(shown, paths), "shown": shown, "files": [file_record(p) for p in paths]}


def attach(tid, paths):
    """Copy files into the thread; return their log records."""
    files = []
    for src in paths:
        dest = new_file(tid, src.name)
        shutil.copyfile(src, dest)
        files.append(file_record(dest))
    return files


def detach(tid, files):
    for f in files:
        shutil.rmtree(files_dir(tid) / f["id"], ignore_errors=True)


def file_by_id(fid):
    if not valid_id(fid):
        return None
    return next(THREADS_DIR.glob(f"*.files/{fid}/*"), None)


def files_note(files):
    """What a text says about its files; names stay out of the push server."""
    return f"📎 {len(files)} file{'s' if len(files) > 1 else ''} in the inbox" if files else ""


def valid_thread(tid):
    return bool(tid) and re.fullmatch(r"[a-z0-9][a-z0-9-]{0,63}", tid) is not None


@contextlib.contextmanager
def thread_lock(tid):
    THREADS_DIR.mkdir(parents=True, exist_ok=True)
    with open(THREADS_DIR / f"{tid}.lock", "a") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        yield


def load_thread(tid):
    if not valid_thread(tid) or not thread_path(tid).exists():
        return None
    return json.loads(thread_path(tid).read_text())


def new_thread(title, cwd=None, tid=None, herdr=None):
    tid = tid or secrets.token_hex(6)
    now = time.time()
    meta = {"id": tid, "title": title, "cwd": cwd, "created": now, "updated": now,
            "status": "idle", "status_note": "", "muted": False, "archived": False,
            "seq": 0, "delivered": 0, "unread": 0, "preview": "", "open_asks": [],
            "herdr": herdr, "key": secrets.token_urlsafe(18)}
    with thread_lock(tid):
        if not thread_path(tid).exists():
            write_json(thread_path(tid), meta)
    return load_thread(tid)


def thread_link(settings, meta, rid=None):
    """The link a text opens: this thread in the inbox, at question rid if given.

    It carries the thread's own key, never the inbox token: a browser that
    has opened the inbox bookmark is sent on to the full inbox, any other
    sees just this thread.
    """
    if not settings["base_url"]:
        return None
    if "key" not in meta:  # threads from before thread links
        meta = update_thread(meta["id"], lambda m: m.setdefault("key", secrets.token_urlsafe(18)))
    return f"{settings['base_url']}/i/{meta['key']}#t={meta['id']}" + (f"&r={rid}" if rid else "")


def tap_link(settings, meta, rid=None):
    """The link for a text, if the tap setting gives this kind of text one."""
    if settings["tap"] == "all" or (settings["tap"] == "questions" and rid):
        return thread_link(settings, meta, rid)
    return None


def thread_by_key(key):
    if not re.fullmatch(r"[A-Za-z0-9_-]{16,64}", key):
        return None
    for p in THREADS_DIR.glob("*.json"):
        meta = json.loads(p.read_text())
        if secrets.compare_digest(meta.get("key", ""), key):
            return meta
    return None


def update_thread(tid, change):
    """Apply change(meta) to the thread's metadata under its lock."""
    with thread_lock(tid):
        meta = json.loads(thread_path(tid).read_text())
        change(meta)
        write_json(thread_path(tid), meta)
    return meta


def preview(entry):
    kind, files = entry["kind"], entry.get("files")
    if kind == "text":
        text = entry.get("shown", entry["body"])
    elif kind == "ask":
        text = entry["questions"][0]["message"]
    elif kind == "prompt":
        text = entry["question"]
    elif kind == "answer":
        a = entry["answers"][0]
        text = a.get("shown", a["text"]) if a["option"] == MESSAGE else a["option"]
        files = a.get("files")
    else:
        text = entry.get("body", "")
    if files:
        text = f"📎 {text or ', '.join(f['name'] for f in files)}"
    who = "You: " if entry["from"] == "user" else ""
    return (who + " ".join(text.split()))[:140]


def post(tid, entry, change=None):
    """Append entry to the thread's log, applying change(meta) in the same step."""
    with thread_lock(tid):
        meta = json.loads(thread_path(tid).read_text())
        meta["seq"] += 1
        entry = {"seq": meta["seq"], "ts": time.time(), **entry}
        meta["updated"] = entry["ts"]
        if entry["kind"] not in ("result", "status"):  # the list shows the status already
            meta["preview"] = preview(entry)
        if entry["from"] == "agent":
            meta["archived"] = False
            if entry["kind"] in ("text", "ask", "prompt"):
                meta["unread"] += 1
        if change:
            change(meta)
        with open(log_path(tid), "a") as f:
            f.write(json.dumps(entry) + "\n")
        write_json(thread_path(tid), meta)
    return entry


def read_log(tid, after=0):
    if not log_path(tid).exists():
        return []
    entries = (json.loads(line) for line in log_path(tid).read_text().splitlines() if line)
    return [x for x in entries if x["seq"] > after]


def thread_status(meta):
    if meta.get("prompt") or any(ask_open(rid) for rid in meta["open_asks"]):
        return "blocked"
    return meta["status"]


def queued(entry):
    """Whether a log entry is the user's, waiting for the agent: a message or a handoff answer."""
    return entry["from"] == "user" and (
        entry["kind"] == "text" or (entry["kind"] == "answer" and entry.get("handoff")))


def queued_text(entry):
    return entry["body"] if entry["kind"] == "text" else answer_prompt(entry)


def take_queued(tid):
    """Return the user's messages the agent hasn't seen, and mark them delivered."""
    with thread_lock(tid):
        meta = json.loads(thread_path(tid).read_text())
        msgs = [x for x in read_log(tid, meta["delivered"]) if queued(x)]
        meta["delivered"] = meta["seq"]
        write_json(thread_path(tid), meta)
    return msgs


def queued_count(tid):
    meta = load_thread(tid)
    return sum(1 for x in read_log(tid, meta["delivered"]) if queued(x))



# ---------------------------------------------------------------- usage
#
# Usage is grouped by service, the provider an agent's model comes from.
# Claude Code reports through `dawg statusline`; Codex writes the same facts
# to its session log, which dawgd reads. A service's limits are account-wide,
# so the inbox shows one set per service. Each report lands on the thread of
# the agent it came from: the one named by DAWG_THREAD, or the thread whose
# dawg commands ran under the same agent process.

CODEX_SESSIONS = Path.home() / ".codex" / "sessions"
# Model and effort choices per agent kind; "" keeps the user's default.
# Codex takes any model name; the inbox suggests ones it has seen.
CHOICES = {
    "claude": {"models": ["fable", "opus", "sonnet", "haiku"],
               "efforts": ["low", "medium", "high", "xhigh", "max"]},
    "codex": {"models": [], "efforts": ["minimal", "low", "medium", "high", "xhigh"]},
}
SERVICE_NAMES = {"claude": "Claude", "codex": "Codex", "ollama": "Ollama (local)",
                 "lmstudio": "LM Studio (local)", "other": "Other"}


def agent_process():
    """(kind, 'pid:starttime') of the nearest Claude Code or Codex ancestor, or (None, None)."""
    pid = os.getppid()
    for _ in range(16):
        if pid <= 1:
            break
        try:
            comm = Path(f"/proc/{pid}/comm").read_text().strip()
            fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
        except OSError:
            break
        if comm in AGENT_KINDS:
            return comm, f"{pid}:{fields[19]}"
        pid = int(fields[1])
    return None, None


def proc_id(pid):
    """'pid:starttime', which stays unique when the pid is reused."""
    return f"{pid}:" + Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[19]


def proc_alive(proc):
    try:
        return proc_id(proc.split(":")[0]) == proc
    except (OSError, IndexError):
        return False


def thread_agent(meta):
    """{"kind", "proc"} for the agent behind a thread, as far as it's known."""
    agent = dict(meta.get("agent") or {})
    if meta.get("claude") and not agent:  # threads from before Codex support
        agent = {"kind": "claude", "proc": meta["claude"]}
    agent.setdefault("kind", (meta.get("herdr") or {}).get("kind"))
    return agent


def thread_service(meta):
    return (meta.get("usage") or {}).get("service") or thread_agent(meta).get("kind") or "other"


def thread_for_process(proc):
    if not proc:
        return None
    for p in THREADS_DIR.glob("*.json"):
        meta = json.loads(p.read_text())
        if thread_agent(meta).get("proc") == proc:
            return meta
    return None


def load_usage():
    try:
        return json.loads(USAGE_FILE.read_text())
    except (OSError, ValueError):
        return {}


def window_label(minutes):
    return {300: "5 hours", 10080: "Week"}.get(minutes) or (
        f"{minutes // 1440} days" if minutes % 1440 == 0 else f"{minutes / 60:g} hours")


CLAUDE_WINDOWS = {"five_hour": "5 hours", "seven_day": "Week", "spend_limit": "Spend"}


def claude_windows(limits):
    out = []
    for key, label in CLAUDE_WINDOWS.items():
        w = limits.get(key)
        if isinstance(w, dict) and w.get("used_percentage") is not None:
            out.append({"key": key, "label": label, "used": w["used_percentage"],
                        "resets_at": w.get("resets_at")})
    return out


def merge_claude_windows(old, new):
    """Update the stored windows with one session's report.

    Each session reports its own copy of the limits, and leaves a window out once that copy
    has reset, so a missing or expired window says nothing about the account's current one.
    """
    now = time.time()
    merged = {w["key"]: w for w in old}
    merged.update((w["key"], w) for w in new if not w["resets_at"] or w["resets_at"] > now)
    return [merged[key] for key in CLAUDE_WINDOWS if key in merged]


def codex_windows(limits):
    out = []
    for key in ("primary", "secondary"):
        w = limits.get(key)
        if isinstance(w, dict) and w.get("used_percent") is not None:
            out.append({"key": key, "label": window_label(w.get("window_minutes") or 0),
                        "used": w["used_percent"], "resets_at": w.get("resets_at")})
    return out


def check_alerts(usage, service, windows, settings):
    """Alert texts for windows that passed their next level, once per window period."""
    alerts = []
    alerted = usage.setdefault("alerted", {})
    name = SERVICE_NAMES.get(service, service)
    for w in windows:
        key = f"{service}:{w['key']}"
        prev = alerted.get(key, {})
        level = prev.get("level", 0) if prev.get("resets_at") == w["resets_at"] else 0
        passed = max((t for t in settings["usage_alerts"] if w["used"] >= t), default=0)
        if passed > level:
            when = (time.strftime("%a %H:%M", time.localtime(w["resets_at"]))
                    if w["resets_at"] else "later")
            span = {"5 hours": "5-hour", "Week": "weekly"}.get(w["label"], w["label"].lower())
            alerts.append(f"{name} {span} limit at {w['used']:.0f}% (resets {when})")
        alerted[key] = {"resets_at": w["resets_at"], "level": max(passed, level)}
    return alerts


def save_service_usage(service, windows, settings):
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    with open(STATE_DIR / "usage.lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        usage = load_usage()
        usage.pop("limits", None)  # the single-service layout from before
        if service == "claude":
            old = usage.get("services", {}).get(service, {}).get("windows", [])
            windows = merge_claude_windows(old, windows)
        alerts = check_alerts(usage, service, windows, settings)
        usage.setdefault("services", {})[service] = {"windows": windows, "at": time.time()}
        write_json(USAGE_FILE, usage)
    for text in alerts:
        # In the background: the status line shouldn't wait on the push server.
        subprocess.Popen([sys.executable, __file__, "send", "-T", NOTIFICATIONS, "-t", "dawg usage",
                          "-l", "timeSensitive", text], start_new_session=True,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def set_thread_usage(meta, report):
    old = {k: v for k, v in (meta.get("usage") or {}).items() if k != "at"}
    if old != report or time.time() - (meta.get("usage") or {}).get("at", 0) > 60:
        update_thread(meta["id"], lambda m: m.update(usage={**report, "at": time.time()}))


def report_usage(data, settings):
    """Record a Claude Code status line report."""
    tid = os.environ.get("DAWG_THREAD")
    meta = load_thread(tid) if tid else thread_for_process(agent_process()[1])
    if meta:
        model = data.get("model") or {}
        set_thread_usage(meta, {
            "service": "claude", "kind": "claude",
            "model": model.get("display_name"), "model_id": model.get("id"),
            "effort": (data.get("effort") or {}).get("level"),
            "context_pct": (data.get("context_window") or {}).get("used_percentage"),
            "cost_usd": (data.get("cost") or {}).get("total_cost_usd"),
            "session_id": data.get("session_id")})
    windows = claude_windows(data.get("rate_limits") or {})
    if windows:
        save_service_usage("claude", windows, settings)


def status_text(data):
    parts = [(data.get("model") or {}).get("display_name"), (data.get("effort") or {}).get("level")]
    ctx = (data.get("context_window") or {}).get("used_percentage")
    if ctx is not None:
        parts.append(f"ctx {ctx:.0f}%")
    for w in claude_windows(data.get("rate_limits") or {}):
        if w["key"] != "spend_limit":
            parts.append(f"{'5h' if w['key'] == 'five_hour' else '7d'} {w['used']:.0f}%")
    return " · ".join(p for p in parts if p)


@functools.lru_cache(maxsize=1024)
def codex_head(path):
    """The first record of a Codex session log: its id, and for a subagent's log its parent."""
    with open(path, "rb") as f:
        return json.loads(f.readline()).get("payload") or {}


def codex_rollout(proc):
    """The session log a running Codex process is writing, not counting its subagents' logs."""
    found = []
    try:
        for fd in Path(f"/proc/{proc.split(':')[0]}/fd").iterdir():
            target = os.readlink(fd)
            if target.startswith(str(CODEX_SESSIONS.resolve())) and Path(target).name.startswith("rollout-"):
                if not codex_head(Path(target)).get("parent_thread_id"):
                    found.append(Path(target))
    except (OSError, ValueError):  # ValueError: the log's first line isn't written yet
        pass
    return max(found, key=lambda f: f.stat().st_mtime, default=None)


def read_codex(path):
    """Session id, provider, model, effort, context and limits from a Codex session log."""
    out = {}
    with open(path, "rb") as f:
        head = json.loads(f.readline() or b"{}").get("payload") or {}
        out.update(session_id=head.get("id"), provider=head.get("model_provider"))
        f.seek(0, 2)
        f.seek(max(0, f.tell() - 512 * 1024))
        lines = f.read().decode(errors="replace").splitlines()
    for line in reversed(lines):
        try:
            e = json.loads(line)
        except ValueError:
            continue
        p = e.get("payload") or {}
        if e.get("type") == "turn_context" and "model" not in out:
            mode = (p.get("collaboration_mode") or {}).get("settings") or {}
            out["model"] = p.get("model") or mode.get("model")
            out["effort"] = p.get("effort") or mode.get("reasoning_effort")
        if p.get("type") == "token_count" and "tokens" not in out:
            info = p.get("info") or {}
            last, window = info.get("last_token_usage") or {}, info.get("model_context_window")
            out["tokens"] = True
            if window and last.get("input_tokens") is not None:
                out["context_pct"] = round(100 * last["input_tokens"] / window)
            if isinstance(p.get("rate_limits"), dict):
                out["limits"] = p["rate_limits"]
        if "model" in out and "tokens" in out:
            break
    return out


codex_seen = {}


def poll_codex(settings):
    """Read the session logs of running Codex agents into their threads."""
    for p in THREADS_DIR.glob("*.json"):
        meta = json.loads(p.read_text())
        agent = thread_agent(meta)
        if agent.get("kind") != "codex" or not agent.get("proc") or not proc_alive(agent["proc"]):
            continue
        path = codex_rollout(agent["proc"])
        if not path or codex_seen.get(meta["id"]) == (path, path.stat().st_mtime):
            continue
        codex_seen[meta["id"]] = (path, path.stat().st_mtime)
        info = read_codex(path)
        provider = info.get("provider") or "openai"
        service = "codex" if provider == "openai" else provider
        set_thread_usage(meta, {"service": service, "kind": "codex", "provider": provider,
                                "model": info.get("model"), "model_id": info.get("model"),
                                "effort": info.get("effort"), "context_pct": info.get("context_pct"),
                                "cost_usd": None, "session_id": info.get("session_id")})
        windows = codex_windows(info.get("limits") or {})
        if windows and service == "codex":
            save_service_usage("codex", windows, settings)


def poll_loop(settings):
    while True:
        try:
            poll_codex(settings)
        except Exception as err:  # keep polling; a log can be mid-write
            print(f"dawgd: reading Codex usage: {err}", file=sys.stderr, flush=True)
        time.sleep(10)


def deliver_loop(settings):
    while True:
        try:
            deliver_all(settings)
        except Exception as err:  # keep going; a thread file can be mid-write
            print(f"dawgd: delivering messages: {err}", file=sys.stderr, flush=True)
        time.sleep(3)


def model_suggestions():
    """Models the inbox offers per agent kind: the fixed Claude aliases, and Codex models seen."""
    seen = {m for p in THREADS_DIR.glob("*.json")
            if (u := json.loads(p.read_text()).get("usage") or {}).get("kind") == "codex"
            and (m := u.get("model"))}
    try:
        seen.add(tomllib.loads((Path.home() / ".codex" / "config.toml").read_text())["model"])
    except (OSError, KeyError, tomllib.TOMLDecodeError):
        pass
    return {"claude": CHOICES["claude"],
            "codex": {"models": sorted(seen), "efforts": CHOICES["codex"]["efforts"]}}


def check_choice(kind, model, effort):
    """An error message if model or effort doesn't suit the agent kind."""
    if kind not in CHOICES:
        return "Only Claude and Codex agents have model settings."
    if effort and effort not in CHOICES[kind]["efforts"]:
        return "Unknown effort."
    if model and (model not in CHOICES[kind]["models"] if kind == "claude"
                  else not re.fullmatch(r"[A-Za-z0-9._:/-]{1,64}", model)):
        return "Unknown model."
    return None


def agent_flags(kind, model, effort):
    if kind == "claude":
        return (["--model", model] if model else []) + (["--effort", effort] if effort else [])
    return (["-m", model] if model else []) + \
           (["-c", f'model_reasoning_effort="{effort}"'] if effort else [])


# ---------------------------------------------------------------- activity
#
# What an agent and its subagents are doing, step by step, read from the logs
# Claude Code and Codex keep: one per session, and one per subagent. Neither
# format is documented, so callers must survive them changing.

CLAUDE_PROJECTS = Path.home() / ".claude" / "projects"
LOG_TAIL = 16 * 1024 * 1024  # shortcut: only the end of a long log is read; page back if older steps matter
MAX_STEPS = 150


def session_log(meta):
    """The log of the session behind a thread, if there is one."""
    sid = (meta.get("usage") or {}).get("session_id") or ""
    if not re.fullmatch(r"[0-9a-f-]{36}", sid):
        return None
    logs = {"claude": lambda: CLAUDE_PROJECTS.glob(f"*/{sid}.jsonl"),
            "codex": lambda: CODEX_SESSIONS.glob(f"*/*/*/rollout-*-{sid}.jsonl")}
    return next(logs.get(thread_agent(meta).get("kind"), lambda: iter(()))(), None)


def is_codex(log):
    return log.is_relative_to(CODEX_SESSIONS)


def clip(text, limit=8000):
    half = limit // 2
    return text if len(text) <= limit else \
        f"{text[:half]}\n… {len(text) - limit} characters left out …\n{text[-half:]}"


def step_title(name, args):
    file = Path(str(args.get("file_path") or "")).name
    if name == "Bash":
        return args.get("description") or " ".join(str(args.get("command", "")).split())[:120]
    if name == "Agent":
        return f"Start subagent: {args.get('description', '')}"
    if name == "SubagentHandback":
        return "Hand back the result"
    about = file or next((str(args[k]) for k in ("description", "query", "skill", "summary", "url", "pattern")
                          if args.get(k)), "")
    return f"{name.split('__')[-1]} {about}".strip()[:120]


def step_input(args):
    for key in ("command", "file_path", "prompt", "message"):
        if isinstance(args.get(key), str):
            return clip(args[key])
    return clip(json.dumps(args, indent=2)) if args else ""


def step_diff(args, result):
    """Changed lines, from a tool's result once it has one, else from what it was asked to write."""
    result = result if isinstance(result, dict) else {}
    files = (result.get("bashEditDiff") or {}).get("files") or \
        [{"filePath": result.get("filePath"), "hunks": result.get("structuredPatch") or []}]
    out = [line for f in files for h in f.get("hunks") or []
           for line in (f"@@ {f['filePath']}:{h['newStart']}", *h["lines"])]
    if not out and "file_path" in args:
        out = [f"-{x}" for x in str(args.get("old_string") or "").splitlines()] + \
              [f"+{x}" for x in str(args.get("new_string") or args.get("content") or "").splitlines()]
    return out[:400] + ([f"@@ {len(out) - 400} more lines"] if len(out) > 400 else [])


def step_output(content):
    if isinstance(content, str):
        return clip(content)
    return clip("\n".join(b.get("text") or f"[{b.get('type')}]" for b in content or []))


def log_records(path):
    """The records in the end of a log, and whether that leaves out its start."""
    with open(path, "rb") as f:
        start = max(0, f.seek(0, 2) - LOG_TAIL)
        f.seek(start)
        lines = f.read().splitlines()[1 if start else 0:]
    out = []
    for line in lines:
        with contextlib.suppress(ValueError):  # the last line can be half-written
            out.append(json.loads(line))
    return out, bool(start)


def log_summary(steps, tools, turn, is_open, last, cut):
    """What's shown of a log. tools are the calls without a result: running only if in the open turn."""
    for step in tools.values():
        step.pop("args", None)
        if step["turn"] != turn or not is_open:
            step["state"] = "stopped"
    return {"steps": steps[-MAX_STEPS:], "open": is_open, "last": last,
            "cut": cut or len(steps) > MAX_STEPS}


def parse_claude(path):
    records, cut = log_records(path)
    steps, tools, turn, is_open, ts = [], {}, None, False, 0
    for x in records:
        role, msg = x.get("type"), x.get("message")
        if role not in ("user", "assistant") or not isinstance(msg, dict):
            continue
        ts = datetime.fromisoformat(x["timestamp"]).timestamp()
        content = msg.get("content") or []
        if isinstance(content, str):
            content = [{"type": "text", "text": content}]
        if role == "assistant":
            turn, is_open = msg.get("id"), msg.get("stop_reason") != "end_turn"
        else:
            is_open = not x.get("toolEndsTurn")
        for i, b in enumerate(content):
            kind, step = b.get("type"), {"id": f"{x.get('uuid')}-{i}", "ts": ts}
            if kind == "tool_use":
                args = b.get("input") or {}
                tools[b["id"]] = step
                step.update(id=b["id"], kind="tool", title=step_title(b["name"], args), state="running",
                            turn=turn, args=args, input=step_input(args), diff=step_diff(args, None), output="")
            elif kind == "tool_result":
                if done := tools.pop(b.get("tool_use_id"), None):
                    done.update(state="failed" if b.get("is_error") else "done", end=ts,
                                output=step_output(b.get("content")),
                                diff=step_diff(done.pop("args"), x.get("toolUseResult")))
                continue
            elif kind == "thinking" and b.get("thinking"):  # usually withheld, so empty
                step.update(kind="thinking", text=clip(b["thinking"]))
            elif kind == "text" and role == "assistant":
                step.update(kind="text", text=clip(b["text"]))
            elif kind == "text" and b["text"].startswith("[Request interrupted"):
                turn, is_open = None, False
                step.update(kind="note", text="Interrupted")
            elif kind == "text" and not x.get("isMeta") and \
                    (x.get("origin") or {}).get("kind") in (None, "human"):
                step.update(kind="prompt", text=clip(b["text"]))
            else:
                continue
            steps.append(step)
    return log_summary(steps, tools, turn, is_open, ts, cut)


def codex_call(name, text):
    """(title, input) of a Codex tool call. Most are a script that runs commands or edits files."""
    try:
        args = json.loads(text)
    except ValueError:
        args = None
    if isinstance(args, dict) and "cmd" not in args:
        if str(args.get("message", "")).startswith("gAAAA"):  # a subagent's task is logged encrypted
            del args["message"]
        title = {"spawn_agent": f"Start subagent: {args.get('task_name', '')}", "wait_agent": "Wait for subagents",
                 "wait": "Wait for a running command"}.get(name) or step_title(name, args)
        return title, step_input(args)
    commands = [re.sub(r"\\(.)", lambda m: {"n": "\n", "t": "\t"}.get(m[1], m[1]), m[2]) for m in
                re.finditer(r"""\bcmd["']?\s*:\s*(["'`])((?:\\.|(?!\1).)*)\1""", text, re.S)]
    files = [Path(f.strip()).name for f in re.findall(r"\*\*\* (?:Update|Add|Delete) File: ([^\n\\]+)", text)]
    did = [" ".join(c.split())[:120] for c in commands] + [f"Edit {f}" for f in files]
    title = did[0] + (f" (+{len(did) - 1} more)" if len(did) > 1 else "") if did else "Run a script"
    return title, clip("\n".join(commands) if commands and not files else text)


def parse_codex(path):
    records, cut = log_records(path)
    # A subagent's log can open with a copy of its parent's.
    own = codex_head(path).get("subagent_history_start_ordinal") or 0
    steps, tools, turn, is_open, ts = [], {}, None, False, 0
    for x in records:
        p = x.get("payload") or {}
        kind, item = p.get("type"), p.get("item") or {}
        if x.get("ordinal", own) < own or not x.get("timestamp"):
            continue
        ts = datetime.fromisoformat(x["timestamp"]).timestamp()
        step = {"id": item.get("id") or p.get("call_id") or f"{kind}-{ts}", "ts": ts}
        if kind == "task_started":
            turn, is_open = p.get("turn_id"), True
            continue
        if kind in ("task_complete", "turn_aborted"):
            is_open = False
            if kind == "task_complete":
                continue
            step.update(kind="note", text="Interrupted")
        elif kind in ("custom_tool_call", "function_call"):
            title, given = codex_call(p.get("name"), p.get("input") or p.get("arguments") or "")
            step.update(kind="tool", title=title, state="running", turn=turn, input=given, diff=[], output="")
            tools[step["id"]] = step
        elif kind in ("custom_tool_call_output", "function_call_output"):
            if done := tools.pop(p.get("call_id"), None):
                done.update(state="failed" if done.pop("failed", False) else "done", end=ts,
                            output=step_output(p.get("output")))
            continue
        elif item.get("type") in ("CommandExecution", "FileChange"):
            # What a script did is logged while its call is still open.
            if tools:
                call = next(reversed(tools.values()))
                call["failed"] = call.get("failed") or bool(item.get("exit_code")) or item.get("status") == "failed"
                for name, change in (item.get("changes") or {}).items():
                    diff = change.get("unified_diff")
                    mark = "-" if change.get("type") == "delete" else "+"
                    call["diff"] = [*call["diff"], f"@@ {name}", *(
                        diff.splitlines() if diff else [mark + y for y in (change.get("content") or "").splitlines()])][:400]
            continue
        elif item.get("type") in ("AgentMessage", "UserMessage", "Plan", "Reasoning"):
            text = item.get("text") or "\n".join(
                item.get("summary_text") or [b["text"] for b in item.get("content") or [] if b.get("text")])
            if not text:  # reasoning usually has none
                continue
            step.update(kind={"UserMessage": "prompt", "Reasoning": "thinking"}.get(item["type"], "text"), text=clip(text))
        else:
            continue
        steps.append(step)
    return log_summary(steps, tools, turn, is_open, ts, cut)


@functools.lru_cache(maxsize=64)
def parse_log(path, _mtime, _size):
    """{"steps", "open", "last", "cut"} from a log; open means its last turn hasn't ended."""
    return parse_codex(path) if is_codex(path) else parse_claude(path)


def read_steps(path):
    st = path.stat()
    return parse_log(path, st.st_mtime_ns, st.st_size)


def current_step(path):
    """{"title", "ts"} of what an agent that's working is on, or None between turns."""
    log = read_steps(path)
    running = next((s for s in log["steps"] if s.get("state") == "running"), None)
    if running:
        return {"title": running["title"], "ts": running["ts"]}
    # Not "Thinking…": Claude Code logs a step a few seconds after it starts.
    return {"title": "Working…", "ts": log["last"]} if log["open"] else None


def log_started(path):
    with open(path, "rb") as f:
        for line in f:
            if ts := json.loads(line).get("timestamp"):
                return datetime.fromisoformat(ts).timestamp()


def proc_started(proc):
    uptime = float(Path("/proc/uptime").read_text().split()[0])
    return time.time() - uptime + int(proc.split(":")[1]) / os.sysconf("SC_CLK_TCK")


def codex_subagents(log):
    """Logs of a Codex session's subagents, by id. They share its session_id, at any depth."""
    sid, out = codex_head(log).get("id"), {}
    for path in CODEX_SESSIONS.glob("*/*/*/rollout-*.jsonl"):
        with contextlib.suppress(OSError, ValueError):
            head = codex_head(path)
            if head.get("parent_thread_id") and head.get("session_id") == sid:
                out[head["id"]] = path
    return out


def subagent_log(log, agent):
    if is_codex(log):
        return codex_subagents(log).get(agent)
    path = log.with_suffix("") / "subagents" / f"agent-{agent}.jsonl"
    return path if re.fullmatch(r"[A-Za-z0-9_-]+", agent) and path.exists() else None


def subagents(meta, log, working):
    """The session's subagents, running ones first, then the latest."""
    proc, out = thread_agent(meta).get("proc"), []
    alive = proc_alive(proc) if proc else working
    since = proc_started(proc) if proc and alive else 0
    paths = codex_subagents(log) if is_codex(log) else {
        p.stem.removeprefix("agent-"): p for p in log.with_suffix("").glob("subagents/agent-*.jsonl")}
    for sid, path in paths.items():
        written = path.stat().st_mtime
        if is_codex(log):
            info, parsed = {"description": (codex_head(path).get("agent_path") or "").split("/")[-1]}, read_steps(path)
            stopped = parsed["steps"] and parsed["steps"][-1]["kind"] == "note"
            over = None if parsed["open"] or not parsed["last"] else "stopped" if stopped else "finished"
        else:
            info_path = path.with_suffix(".meta.json")
            try:
                info, ended = json.loads(info_path.read_text()), info_path.stat().st_mtime
            except (OSError, ValueError):
                info, ended = {}, 0
            over = "stopped" if info.get("stoppedByUser") else "finished" if info.get("finished") else None
            if written >= ended + 5:  # sent another message, it goes on writing after it was marked
                over = None
        # One from before the agent was restarted never got marked as over.
        state = over or ("working" if alive and written > since else "stopped")
        out.append({"id": sid, "state": state,
                    "title": info.get("description") or "Subagent", "model": info.get("model"),
                    "started": log_started(path), "ended": None if state == "working" else written,
                    "step": current_step(path) if state == "working" else None})
    return sorted(out, key=lambda a: (a["state"] != "working", -(a["started"] or 0)))


def live_activity(meta):
    """What a working agent is on now, for its thread's live line; None if that can't be told."""
    try:
        log = session_log(meta)
        if not log:
            return None
        step = current_step(log)
        count = sum(a["state"] == "working" for a in subagents(meta, log, True))
        return {"step": step, "subagents": count} if step or count else None
    except Exception as err:  # the inbox must load even if the log format changes
        print(f"dawgd: reading activity: {err!r}", file=sys.stderr, flush=True)
        return None


# ---------------------------------------------------------------- herdr

class HerdrError(Exception):
    def __init__(self, message, code=None):
        super().__init__(message)
        self.code = code


herdr_cache = {"at": 0.0, "agents": {}}
herdr_cache_lock = threading.Lock()


def herdr(settings, *args, timeout=30):
    """Run a herdr command and return its parsed JSON, or plain text output."""
    if not HERDR:
        raise HerdrError("herdr is not installed")
    session = ["--session", settings["herdr_session"]] if settings["herdr_session"] else []
    try:
        p = subprocess.run([HERDR, *session, *args], capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise HerdrError(f"herdr {args[0]} {args[1]} timed out")
    if p.returncode != 0:
        try:
            error = json.loads(p.stderr or p.stdout)["error"]
            raise HerdrError(error["message"], error.get("code"))
        except (ValueError, KeyError, TypeError):
            raise HerdrError((p.stderr or p.stdout).strip() or f"exit {p.returncode}")
    try:
        return json.loads(p.stdout)
    except ValueError:
        return p.stdout


def submit_prompt(settings, target, text):
    """Type text into the agent and submit it.

    The agent can take the Enter after a long paste as part of the paste,
    leaving the text sitting in its prompt; press Enter again if it doesn't start.
    """
    try:
        herdr(settings, "agent", "prompt", target, text, "--wait", "--until", "working",
              "--until", "blocked", "--timeout", "8000", timeout=20)
    except HerdrError as err:
        if err.code not in ("agent_prompt_stalled", "timeout"):
            raise
        herdr(settings, "agent", "send-keys", target, "enter", timeout=10)


def herdr_agents(settings):
    """Live herdr agents by name, refreshed at most every few seconds."""
    with herdr_cache_lock:
        if time.time() - herdr_cache["at"] > 3:
            try:
                out = herdr(settings, "agent", "list", timeout=5)
                agents = out["result"]["agents"]
                herdr_cache["agents"] = {**{a["pane_id"]: a for a in agents if a.get("pane_id")},
                                         **{a["name"]: a for a in agents if a.get("name")}}
            except (HerdrError, KeyError, TypeError):
                herdr_cache["agents"] = {}
            herdr_cache["at"] = time.time()
        return herdr_cache["agents"]


def wait_ready(settings, pane, seconds, what):
    """Wait until the agent in pane sits idle at its prompt."""
    deadline = time.time() + seconds
    while not any(a.get("pane_id") == pane and a.get("agent_status") in ("idle", "done")
                  for a in herdr(settings, "agent", "list", timeout=5)["result"]["agents"]):
        if time.time() > deadline:
            raise HerdrError(f"{what} didn't become ready; check the terminal")
        time.sleep(1)


def herdr_target(meta):
    """How herdr commands address this thread's agent: its pane, which outlives restarts."""
    h = meta["herdr"]
    return h.get("pane") or h["agent"]


def stop_agent(settings, meta):
    """Exit the thread's herdr agent and close its open asks."""
    stopping.add(meta["id"])  # its exit dialog is dawgd's to answer, not the user's
    try:
        exit_agent(settings, meta)
    finally:
        stopping.discard(meta["id"])
    # Its background commands died with it, so nobody would read answers to open asks.
    with answer_lock:
        for rid in meta["open_asks"]:
            if (req := load_request(rid)) and ask_open(rid):
                write_json(req_path(rid), {**req, "expires": time.time()})
    update_thread(meta["id"], lambda m: m.update(open_asks=[], prompt=None))


def exit_agent(settings, meta):
    kind, pane = thread_agent(meta)["kind"], meta["herdr"]["pane"]
    herdr(settings, "agent", "prompt", herdr_target(meta),
          "/exit" if kind == "claude" else "/quit", timeout=15)
    deadline = time.time() + 30
    while live := [a for a in herdr(settings, "agent", "list", timeout=5)["result"]["agents"]
                   if a.get("pane_id") == pane]:
        if time.time() > deadline:
            raise HerdrError("the agent didn't exit")
        # Claude Code asks before stopping background work, with "Exit and stop tasks" first.
        if live[0]["agent_status"] == "blocked" and "Exit and stop tasks" in str(
                herdr(settings, "agent", "read", pane, "--source", "visible", timeout=10)):
            herdr(settings, "agent", "send-keys", pane, "enter", timeout=10)
        time.sleep(1)


def agent_shells(proc):
    """Pids of the shells a Claude Code agent is running commands in, by background or not.

    A pending `dawg ask -w` or `dawg inbox -w` isn't work, so it's left out.
    """
    shells = set()
    for pid, (parent, _) in processes().items():
        if parent != int(proc.split(":")[0]):
            continue
        try:
            cmd = Path(f"/proc/{pid}/cmdline").read_bytes().decode(errors="replace")
        except OSError:
            continue
        # Its other children, such as MCP servers, don't load a shell snapshot.
        if "/shell-snapshots/" in cmd and not re.search(r"\bdawg (ask|inbox)\b.*\s-w\b", cmd, re.S):
            shells.add(pid)
    return shells


def processes():
    """{pid: (parent pid, session id)} of every live process."""
    found = {}
    for d in Path("/proc").glob("[0-9]*"):
        try:
            state, parent, _, session = (d / "stat").read_text().rsplit(")", 1)[1].split()[:4]
        except (OSError, ValueError):
            continue
        if state != "Z":
            found[int(d.name)] = (int(parent), int(session))
    return found


def kill_shells(proc):
    """End an agent's shells and what they're running; returns how many shells there were."""
    shells = agent_shells(proc)

    def left():
        # Each shell leads a session. Its commands have process groups of their own, and
        # can outlive it, but stay in that session.
        return [pid for pid, (_, session) in processes().items() if pid in shells or session in shells]

    for sig in (signal.SIGTERM, signal.SIGKILL):
        for pid in left():
            with contextlib.suppress(OSError):
                os.kill(pid, sig)
        deadline = time.time() + 2
        while left() and time.time() < deadline:
            time.sleep(0.2)
    if left():
        raise HerdrError("Some of the agent's background commands didn't stop; check its terminal.")
    return len(shells)


def halt_agent(settings, meta):
    """Stop the agent's turn and its background work, keeping the session and its context.

    Esc interrupts the turn in both Claude Code and Codex, but neither one's
    background work. herdr reports Claude as working while a background agent
    is, even when its own turn is over.
    """
    kind, proc, target = thread_agent(meta)["kind"], thread_agent(meta).get("proc"), herdr_target(meta)

    def keys(*names):
        herdr(settings, "agent", "send-keys", target, *names, timeout=10)

    def still_working(seconds):
        deadline = time.time() + seconds
        while True:
            live = herdr(settings, "agent", "get", target, timeout=5)["result"]["agent"]
            if live["agent_status"] != "working":
                return False
            if time.time() > deadline:
                return True
            time.sleep(0.3)

    launching.add(meta["id"])  # holds queued messages back until it has stopped
    try:
        keys("esc")
        working, background = still_working(2), False
        if kind == "codex":
            if not working:
                herdr(settings, "pane", "send-text", meta["herdr"]["pane"], "/stop", timeout=10)
                time.sleep(0.3)
                keys("enter")
        elif kind == "claude":
            if working:
                background = True
                # Claude Code's shortcut for stopping background agents, pressed again to confirm.
                keys("ctrl+x", "ctrl+k")
                time.sleep(0.5)
                keys("ctrl+x", "ctrl+k")
                time.sleep(1)
            if proc and proc_alive(proc) and kill_shells(proc):
                background = True
                time.sleep(1)
            # Claude Code starts a turn to report what ended.
            if background and still_working(0):
                keys("esc")
            working = still_working(4)
        if working:
            raise HerdrError("The agent is still working; check its terminal.")
        if background:
            submit_prompt(settings, target, inbox_prompt(
                kind, meta["id"], "I pressed Stop. Your background agents and commands were stopped "
                "too, on purpose. Don't restart or resume any of that work until I ask. Set your "
                "status to idle and wait for my next message."))
        return background
    finally:
        herdr_cache["at"] = 0
        launching.discard(meta["id"])


def launch_agent(settings, meta, cmd, prompt):
    """Run cmd in the thread's pane once its agent has exited, then give it prompt.

    The new session starts in the user's default mode, so it's put back in
    the one the old session was in.
    """
    tid, kind = meta["id"], thread_agent(meta)["kind"]
    pane, name = meta["herdr"]["pane"], meta["herdr"].get("agent") or f"dawg-{tid}"
    usage = meta.get("usage") or {}
    if kind == "codex" and usage.get("provider") not in (None, "openai"):
        cmd = [*cmd, "-c", f'model_provider="{usage["provider"]}"']
    launching.add(tid)
    try:
        herdr(settings, "pane", "run", pane, f"DAWG_THREAD={tid} " + shlex.join(cmd))
        wait_ready(settings, pane, 60, kind)
        herdr(settings, "agent", "rename", pane, name, timeout=10)
        update_thread(tid, lambda m: m["herdr"].update(agent=name))
        if meta.get("mode") in MODES[kind]:
            try:
                switch_mode(settings, meta, meta["mode"])
            except HerdrError as err:
                post(tid, {"kind": "system", "from": "system",
                           "body": f"Couldn't put it back in {MODES[kind][meta['mode']]} mode: {err}"})
        submit_prompt(settings, pane, prompt)
    finally:
        launching.discard(tid)


def restart_agent(settings, tid, model, effort):
    """Restart an agent on the same conversation with new model settings.

    Claude Code's /model and /effort would also change the user's defaults
    for new sessions; flags on a resumed session change only this one.
    """
    meta = load_thread(tid)
    kind, sid = thread_agent(meta)["kind"], meta["usage"]["session_id"]

    def note(body):
        post(tid, {"kind": "system", "from": "system", "body": body})

    label = " · ".join(x for x in (model or "default model", effort and f"{effort} effort") if x)
    note(f"Restarting on {label}…")
    launching.add(tid)
    try:
        stop_agent(settings, meta)
        cmd = ["claude", "--resume", sid] if kind == "claude" else ["codex", "resume", sid]
        launch_agent(settings, meta, cmd + agent_flags(kind, model, effort),
                     f"dawg inbox: this session was restarted to switch to {label}. Background "
                     f"commands such as a pending dawg ask or dawg inbox -w were stopped, and open "
                     f"questions in your thread ({tid}) were closed. Carry on with your task, and "
                     f"re-send anything you still need answered.")
        note(f"Restarted on {label}.")
    except (HerdrError, KeyError, TypeError) as err:
        note(f"Couldn't restart the agent: {err}")
    finally:
        launching.discard(tid)


def clear_agent(settings, tid):
    """Start the thread's agent over with an empty context, as /clear would.

    It exits and starts a new session instead of typing /clear, because
    exiting also stops its background commands (a pending dawg ask or
    dawg inbox -w), which would otherwise report into the new conversation.
    The thread keeps its messages, its id and the agent's model settings.
    """
    meta = load_thread(tid)
    kind, usage = thread_agent(meta)["kind"], meta.get("usage") or {}
    model = usage.get("model_id") if kind == "claude" else usage.get("model")
    effort = usage.get("effort") or ""

    post(tid, {"kind": "system", "from": "system", "body": "Clearing the agent's context…"})
    launching.add(tid)
    try:
        stop_agent(settings, meta)
        # Messages queued for the old conversation aren't the new one's to act on.
        kept = {k: usage[k] for k in ("service", "kind", "model", "model_id", "effort", "provider")
                if k in usage}
        post(tid, {"kind": "clear", "from": "system", "body": "Context cleared"},
             lambda m: m.update(delivered=m["seq"], status="idle",
                                usage={**kept, "context_pct": 0, "at": time.time()}))
        launch_agent(settings, meta, [kind, *agent_flags(kind, model or "", effort)],
                     agent_prompt(kind, tid))
    except (HerdrError, KeyError, TypeError) as err:
        post(tid, {"kind": "system", "from": "system", "body": f"Couldn't clear the agent: {err}"})
    finally:
        launching.discard(tid)


# ---------------------------------------------------------------- terminal prompts and modes
#
# dawgd reads the screen of each herdr agent with a thread. A numbered menu
# at the bottom (a plan approval, a permission prompt, Codex's /permissions)
# becomes a prompt in the thread with the terminal's own options; picking one
# presses its number, so any mode change the option entails happens in the
# agent itself. The footer gives the agent's mode, which shift+tab cycles.

MODES = {
    "claude": {"auto": "Auto", "default": "Manual", "acceptEdits": "Accept edits", "plan": "Plan",
               "bypassPermissions": "Bypass permissions"},
    "codex": {"default": "Default", "plan": "Plan"},
}
# Modes the inbox offers; Claude has bypass only when started with it.
MODE_CHOICES = {"claude": ["auto", "default", "acceptEdits", "plan"], "codex": ["default", "plan"]}
CLAUDE_FOOTER = {"auto mode": "auto", "manual mode": "default", "accept edits": "acceptEdits",
                 "plan mode": "plan", "bypass permissions": "bypassPermissions"}
MENU_ITEM = re.compile(r"^\s*([❯›]\s*)?(\d)\.\s+(\S.*?)\s*$")
# Options that take typed text, like "Tell Claude what to change".
TEXT_OPTION = re.compile(r"\btell \w+ (what|how)\b|^type something", re.I)
PLAN_FILE = re.compile(r"~/\.claude/plans/[\w.-]+\.md")


def read_screen(settings, meta, history=False):
    """The agent's screen as lines, without trailing blanks.

    history adds what's scrolled off, with soft wraps joined. It's for when a
    menu comes up: reading history from an idle agent can move its viewport.
    """
    source = ["recent-unwrapped", "--lines", "200"] if history else ["visible"]
    out = herdr(settings, "agent", "read", herdr_target(meta), "--source", *source, timeout=10)
    lines = (out if isinstance(out, str) else json.dumps(out)).splitlines()
    while lines and not lines[-1].strip():
        lines.pop()
    return lines


def parse_menu(lines):
    """The numbered menu at the bottom of the screen, if one is up.

    Returns {question, options: [{n, label, desc, text}], cursor, start}, where
    start is the first line of the question, so lines[:start] is what the
    menu is about.
    """
    cur = next((i for i in range(len(lines) - 1, max(len(lines) - 30, 0) - 1, -1)
                if (m := MENU_ITEM.match(lines[i])) and m.group(1)), None)
    if cur is None:
        return None
    col = MENU_ITEM.match(lines[cur]).start(2)

    def part(line):  # an item at the menu's column, or a line continuing one
        m = MENU_ITEM.match(line)
        if m and m.start(2) == col:
            return "item"
        return "more" if line.strip() and len(line) - len(line.lstrip()) > col else None

    start = cur
    while start > 0 and part(lines[start - 1]):
        start -= 1
    while part(lines[start]) != "item":
        start += 1
    end = cur
    while end + 1 < len(lines) and part(lines[end + 1]):
        end += 1
    # A live menu is the bottom of the screen, under at most a hint line or two;
    # one shown in the transcript has the agent's input box below it.
    if sum(1 for x in lines[end + 1:] if x.strip()) > 2:
        return None
    # A line continues the label above it if its first word wouldn't have fit up
    # there, so the label wrapped; otherwise it's a hint under the option.
    width = max(len(x.rstrip()) for x in lines[-60:])
    options = []
    for i in range(start, end + 1):
        if part(lines[i]) == "item":
            m = MENU_ITEM.match(lines[i])
            label, *desc = re.split(r"\s{2,}", m.group(3), maxsplit=1)  # Codex puts a description beside it
            options.append({"n": int(m.group(2)), "label": label, "desc": "".join(desc)})
            if i == cur:
                cursor = int(m.group(2))
        else:
            o = options[-1]
            wrapped = len(lines[i - 1].rstrip()) + 1 + len(lines[i].split()[0]) > width
            key = "label" if not o["desc"] and wrapped else "desc"
            o[key] = " ".join(x for x in (o[key], lines[i].strip()) if x)
    for o in options:
        o["text"] = bool(TEXT_OPTION.search(o["label"]))
    if len(options) < 2 or [o["n"] for o in options] != list(range(1, len(options) + 1)):
        return None
    q = start - 1
    while q >= 0 and not lines[q].strip():
        q -= 1
    question = lines[q].strip() if q >= 0 and start - q <= 3 else ""
    if question and not re.search(r"\w", question):  # a rule, not a question
        question, q = "", start
    return {"question": question, "options": options, "cursor": cursor, "start": max(q, 0)}


def menu_sig(menu):
    """What identifies a menu; a text option's label changes as it's typed into."""
    return [menu["question"]] + [o["label"] if not o["text"] else "" for o in menu["options"]]


def parse_mode(kind, lines):
    """The agent's mode from its footer, or None if the screen doesn't show it."""
    tail = [x for x in lines[-6:] if x.strip()]
    if kind == "claude":
        for line in reversed(tail):
            if m := re.search(r"(auto mode|manual mode|accept edits|plan mode|bypass permissions) on\b", line):
                return CLAUDE_FOOTER[m.group(1)]
        return None
    footer = tail[-1].rstrip() if tail else ""
    if " · " not in footer:
        return None
    return "plan" if footer.endswith("Plan mode") else "default"


def prompt_context(lines, menu):
    """What a menu is about: the plan file if it names one, else the screen above it."""
    for line in lines[menu["start"]:]:
        if m := PLAN_FILE.search(line):
            path = Path(m.group(0)).expanduser()
            with contextlib.suppress(OSError):
                return "Plan", path.read_text()[:20000]
    above = lines[max(menu["start"] - 60, 0):menu["start"]]
    while above and not above[0].strip():
        above.pop(0)
    return "Terminal", "\n".join(above).rstrip()


def switch_mode(settings, meta, mode):
    """Press shift+tab until the agent's footer shows mode.

    If the cycle comes back around without it, the agent stays in the mode it started in.
    """
    kind = thread_agent(meta)["kind"]

    def current():
        lines = read_screen(settings, meta)
        if parse_menu(lines):
            raise HerdrError("the agent is at a prompt in its terminal", "agent_blocked")
        return parse_mode(kind, lines)

    start = now = current()
    for _ in range(len(MODES[kind]) + 1):
        if not now:
            raise HerdrError("its terminal doesn't show its mode")
        update_thread(meta["id"], lambda m: m.update(mode=now))
        if now == mode:
            return
        herdr(settings, "agent", "send-keys", herdr_target(meta), "shift+tab", timeout=10)
        before, deadline = now, time.time() + 3
        while (now := current()) == before and time.time() < deadline:
            time.sleep(0.3)
        if now == start:
            break
    raise HerdrError(f"{MODES[kind][mode]} mode isn't one this agent's shift+tab reaches")


# Threads whose terminal dawgd is answering or exiting, which the watcher leaves alone meanwhile.
choosing, stopping = set(), set()
prompt_misses = {}


def open_prompt(settings, meta, menu):
    """Post the menu on the agent's screen to its thread; menu is as the visible screen shows it."""
    pid, sig = secrets.token_hex(8), menu_sig(menu)
    lines = read_screen(settings, meta, history=True)
    menu = parse_menu(lines) or menu  # unwrapped, long options read whole
    label, context = prompt_context(lines, menu)
    question = menu["question"] or "The agent is waiting in its terminal"
    post(meta["id"], {"kind": "prompt", "from": "agent", "pid": pid, "question": question,
                      "options": menu["options"], "context": context, "context_label": label},
         lambda m: m.update(prompt={"pid": pid, "sig": sig, "question": question,
                                    "options": menu["options"]}))
    if not meta["muted"]:
        notify(meta["title"], f"{question}\n" + " / ".join(o["label"] for o in menu["options"]),
               url=tap_link(settings, meta, pid))


def watch(settings):
    """Mirror each herdr agent's mode and terminal menus into its thread."""
    agents = herdr_agents(settings)
    for p in THREADS_DIR.glob("*.json"):
        meta = json.loads(p.read_text())
        tid, kind, h = meta["id"], thread_agent(meta).get("kind"), meta.get("herdr") or {}
        # An archived thread is still watched until its open prompt closes.
        if ((meta.get("archived") and not meta.get("prompt")) or kind not in AGENT_KINDS
                or not h.get("pane") or tid in stopping or tid in choosing):
            continue
        menu = None
        if agents.get(herdr_target(meta)):
            try:
                lines = read_screen(settings, meta)
            except HerdrError:
                continue
            menu = parse_menu(lines)
            mode = None if menu else parse_mode(kind, lines)
            if mode and mode != meta.get("mode"):
                update_thread(tid, lambda m: m.update(mode=mode))
        shown = meta.get("prompt")
        if menu and shown and shown["sig"] == menu_sig(menu):
            prompt_misses.pop(tid, None)
        elif menu:
            try:
                open_prompt(settings, meta, menu)
            except HerdrError:
                continue
        elif shown:
            # Two misses in a row, so a screen caught mid-redraw doesn't close it.
            prompt_misses[tid] = prompt_misses.get(tid, 0) + 1
            if prompt_misses[tid] >= 2:
                prompt_misses.pop(tid)
                update_thread(tid, lambda m: m.update(prompt=None))


def watch_loop(settings):
    while True:
        try:
            watch(settings)
        except Exception as err:  # keep watching; a thread file can be mid-write
            print(f"dawgd: watching terminals: {err}", file=sys.stderr, flush=True)
        time.sleep(2)


def choose(settings, meta, pid, n, text):
    """Pick option n of the terminal prompt pid, typing text into it if it takes text."""
    tid, target = meta["id"], herdr_target(meta)
    shown = meta.get("prompt")
    if not shown or shown["pid"] != pid:
        raise HerdrError("That prompt isn't open in the terminal anymore.", "gone")
    opt = next((o for o in shown["options"] if o["n"] == n), None)
    if not opt:
        raise HerdrError("Unknown option.", "bad")
    if text and not opt["text"]:
        raise HerdrError("That option doesn't take a message.", "bad")
    choosing.add(tid)
    try:
        menu = parse_menu(read_screen(settings, meta))
        if not menu or menu_sig(menu) != shown["sig"]:
            raise HerdrError("The terminal has moved on; check it from Terminal.", "gone")
        herdr(settings, "agent", "send-keys", target, str(n), timeout=10)
        time.sleep(0.5)
        if text:
            herdr(settings, "pane", "send-text", meta["herdr"]["pane"], text, timeout=10)
            time.sleep(0.3)
            herdr(settings, "agent", "send-keys", target, "enter", timeout=10)
        else:
            # Some menus only move to the number and wait for Enter to confirm.
            menu = parse_menu(read_screen(settings, meta))
            if menu and menu_sig(menu) == shown["sig"] and menu["cursor"] == n:
                herdr(settings, "agent", "send-keys", target, "enter", timeout=10)
        post(tid, {"kind": "answer", "from": "user", "rid": pid,
                   "answers": [{"question": shown["question"], "option": opt["label"], "text": text,
                                "result": None}]},
             lambda m: m.update(prompt=None, status="busy"))
        time.sleep(1)  # let the screen settle before the watcher looks again
    finally:
        choosing.discard(tid)


def trust_folder(kind, cwd):
    """Mark cwd trusted for the agent kind, so it starts without asking in its terminal."""
    cwd = str(Path(cwd).resolve())
    if kind == "claude":
        path = Path.home() / ".claude.json"
        data = json.loads(path.read_text()) if path.exists() else {}
        project = data.setdefault("projects", {}).setdefault(cwd, {
            "allowedTools": [], "mcpContextUris": [], "mcpServers": {},
            "enabledMcpjsonServers": [], "disabledMcpjsonServers": []})
        if project.get("hasTrustDialogAccepted"):
            return
        project["hasTrustDialogAccepted"] = True
        text = json.dumps(data, indent=2)
    else:
        path = Path.home() / ".codex" / "config.toml"
        text = path.read_text() if path.exists() else ""
        if cwd in tomllib.loads(text).get("projects", {}):  # leave a level the user chose alone
            return
        text += ("\n" if text and not text.endswith("\n") else "") + \
                f'\n[projects.{json.dumps(cwd)}]\ntrust_level = "trusted"\n'
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".dawg-tmp")
    tmp.write_text(text)
    tmp.chmod(0o600)
    tmp.replace(path)


# Threads whose agent dawgd is starting, which mustn't be typed into until it has its first prompt.
launching = set()
deliver_lock = threading.Lock()


def inbox_wait_path(tid):
    return THREADS_DIR / f"{tid}.wait"


def inbox_waiting(tid):
    """Whether a `dawg inbox -w` is waiting for this thread's messages."""
    try:
        os.kill(int(inbox_wait_path(tid).read_text()), 0)
        return True
    except (OSError, ValueError):
        return False


def inbox_prompt(kind, tid, text):
    """A message from the inbox, typed into the agent's terminal."""
    skill = "/dawg" if kind == "claude" else "the dawg skill ($dawg)"
    return (f"[dawg inbox · thread {tid}] The user sent this from the dawg inbox, not the "
            f"terminal: stay in away mode (enter it with {skill} if you aren't in it) and reply "
            f"through dawg.\n\n{text}")


def answer_prompt(entry):
    """Turn an async ask's answer log entry into a prompt for its agent."""
    answers = entry["answers"]
    parts = []
    for answer in answers:
        choice = answer["text"] if answer["option"] == MESSAGE else answer["option"]
        if answer["option"] != MESSAGE and answer.get("text"):
            choice += f"\n{answer['text']}"
        parts.append(f"{answer['question']}\n{choice}" if len(answers) > 1 else choice)
    return "\n\n".join(parts)


def deliver(settings, tid):
    """Type the user's queued messages into the thread's herdr agent.

    Only when the agent sits idle and nothing is waiting on `dawg inbox -w`,
    which would pick them up itself. An agent that's working gets them once
    it's idle again, unless it read them with `dawg inbox` first.
    """
    with deliver_lock:
        meta = load_thread(tid)
        # A menu open in its terminal would take the typing as its answer.
        if not meta or tid in launching or meta.get("prompt") or inbox_waiting(tid):
            return False
        kind, h = thread_agent(meta).get("kind"), meta.get("herdr") or {}
        msgs = [x for x in read_log(tid, meta["delivered"]) if queued(x)]
        if not msgs or kind not in AGENT_KINDS or not h.get("pane"):
            return False
        live = herdr_agents(settings).get(herdr_target(meta))
        if not live or live.get("agent_status") not in ("idle", "done"):
            return False
        try:
            text = "\n\n".join(queued_text(m) for m in msgs)
            submit_prompt(settings, herdr_target(meta), inbox_prompt(kind, tid, text))
        except HerdrError:
            return False
        seq = msgs[-1]["seq"]
        update_thread(tid, lambda m: m.update(delivered=max(m["delivered"], seq)))
        herdr_cache["at"] = 0  # it's working now; don't type the next message in on stale state
        return True


def deliver_all(settings):
    for p in THREADS_DIR.glob("*.json"):
        if (meta := json.loads(p.read_text())).get("herdr") and not meta.get("archived"):
            deliver(settings, meta["id"])


def agent_prompt(kind, tid, task=None):
    """The first prompt for an agent started from the inbox; no task means it was cleared."""
    if task:
        intro = (f"You were started from the dawg inbox. Your dawg thread is {tid} "
                 f"(DAWG_THREAD is set). Go straight into away mode.\n\nTask: {task}")
    else:
        intro = (f"Your context was cleared from the dawg inbox. Your dawg thread is {tid} "
                 f"(DAWG_THREAD is set); its earlier messages belong to the old conversation. "
                 f"Go straight into away mode and ask what to work on.")
    if kind == "claude":
        return f"/dawg {intro}"
    return f"Use the dawg skill ($dawg). {intro}"


def prompt_when_ready(settings, pane, kind, prompt, note, prepare=None):
    """Give a starting agent its first prompt once it's past any dialogs in its terminal.

    prepare() runs first, once it's ready.
    """
    deadline, noted = time.time() + 3600, False
    while True:
        try:
            wait_ready(settings, pane, max(deadline - time.time(), 0), kind)
            if prepare:
                prepare()
                prepare = None
            return submit_prompt(settings, pane, prompt)
        except HerdrError as err:
            # It went idle, then showed another dialog before the prompt went in.
            if err.code != "agent_blocked":
                raise
        if not noted:
            note("The agent is waiting at a prompt in its terminal. Answer it here or from "
                 "Terminal; the task goes in once it's ready.")
            noted = True
        time.sleep(1)


def start_agent(settings, tid, cwd, kind, task, model="", effort="", trust=False, mode=""):
    """Open a herdr workspace for the thread and start the agent in it."""
    meta = load_thread(tid)
    name = meta["herdr"]["agent"]

    def note(body):
        post(tid, {"kind": "system", "from": "system", "body": body})

    if trust:
        try:
            trust_folder(kind, cwd)
        except (OSError, ValueError, tomllib.TOMLDecodeError) as err:
            note(f"Couldn't mark the folder trusted, so the agent may ask in its terminal: {err}")
    launching.add(tid)
    try:
        out = herdr(settings, "workspace", "create", "--cwd", cwd, "--label", meta["title"],
                    "--env", f"DAWG_THREAD={tid}", "--no-focus")["result"]
        wid, pane = out["workspace"]["workspace_id"], out["root_pane"]["pane_id"]

        def placed(m):
            m["herdr"].update(workspace=wid, pane=pane)
        update_thread(tid, placed)
        flags = agent_flags(kind, model, effort)
        try:
            herdr(settings, "agent", "start", name, "--kind", kind, "--pane", pane,
                  "--timeout", "120000", *(["--", *flags] if flags else []), timeout=150)
        except HerdrError as err:
            if err.code != "agent_not_ready":
                raise
            note("The agent is waiting at a prompt in its terminal, such as whether to trust "
                 "this folder. Answer it here or from Terminal; the task goes in once it's ready.")

        def set_mode():
            try:
                switch_mode(settings, load_thread(tid), mode)
            except HerdrError as err:
                if err.code == "agent_blocked":
                    raise
                note(f"Couldn't start it in {MODES[kind][mode]} mode: {err}")
        prompt_when_ready(settings, pane, kind, agent_prompt(kind, tid, task), note,
                          set_mode if mode else None)
        note(f"Started {kind} as {name} in herdr workspace {wid}.")
    except (HerdrError, KeyError, TypeError) as err:
        note(f"Couldn't start the agent: {err}")
        update_thread(tid, lambda m: m.update(status="idle"))
    finally:
        launching.discard(tid)

# ---------------------------------------------------------------- web

PAGE = """<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,minimum-scale=1,maximum-scale=1,user-scalable=no">
<title>{title}</title><style>
:root{{--bg:#f5f5f7;--card:#fff;--fg:#1d1d1f;--muted:#6e6e73;--accent:#0a66d8;--ok:#1a7f37;--bad:#c62828}}
@media (prefers-color-scheme:dark){{:root{{--bg:#000;--card:#1c1c1e;--fg:#f5f5f7;--muted:#98989d;--accent:#3d8bfd;--ok:#3fb950;--bad:#f85149}}}}
body{{margin:0;padding:16px;background:var(--bg);color:var(--fg);font:16px -apple-system,system-ui,sans-serif}}
.card{{background:var(--card);border-radius:14px;padding:16px;margin:0 auto 12px;max-width:520px}}
h1{{font-size:20px;margin:0 0 8px}} .muted{{color:var(--muted);font-size:14px}}
.msg{{white-space:pre-wrap;margin:8px 0 4px}}
button{{display:block;width:100%;margin:10px 0 0;padding:14px;border:0;border-radius:10px;
background:var(--accent);color:#fff;font-size:17px;font-weight:600}}
button small{{display:block;font-weight:400;opacity:.85;font-size:13px}}
button.alt{{background:var(--bg);color:var(--fg)}}
hr{{border:0;border-top:1px solid var(--bg);margin:12px 0}}
textarea{{width:100%;box-sizing:border-box;min-height:70px;margin-top:10px;padding:10px;border-radius:10px;
border:1px solid var(--muted);background:var(--bg);color:var(--fg);font:inherit}}
pre{{white-space:pre-wrap;word-break:break-word;background:var(--bg);padding:10px;border-radius:8px;font-size:13px}}
.ok{{color:var(--ok)}} .bad{{color:var(--bad)}}
</style></head><body>{body}</body></html>"""

e = html.escape


def fmt_time(ts):
    return time.strftime("%H:%M:%S", time.localtime(ts))


def option_buttons(options, actions, chosen=None):
    parts = []
    for opt in options:
        hint = ""
        if opt in actions:
            hint = f"<small>runs: {e(actions[opt].get('description') or ' '.join(actions[opt]['command']))}</small>"
        if opt == chosen:
            hint += "<small>your earlier answer</small>"
        parts.append(f'<button name="option" value="{e(opt)}">{e(opt)}{hint}</button>')
    return "".join(parts)


def result_block(result):
    if not result:
        return ""
    cls = "ok" if result["ok"] else "bad"
    return (f'<p class="{cls}">Action <b>{e(result["action"])}</b>: {e(result["status"])}</p>'
            f'<pre>{e(result["output"])}</pre>')


class Handler(BaseHTTPRequestHandler):
    server_version = "dawgd"

    def log_message(self, fmt, *args):
        # Don't log full paths: they contain request ids and the token.
        sys.stderr.write(f"{self.address_string()} {self.command} {self.path.split('/')[1:2]}\n")

    def send_page(self, title, body, code=200):
        data = PAGE.format(title=e(title), body=body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def not_found(self):
        self.send_page("Not found", '<div class="card"><h1>Not found</h1></div>', 404)

    def read_form(self):
        n = min(int(self.headers.get("Content-Length") or 0), 16384)
        form = parse_qs(self.rfile.read(n).decode(errors="replace"))
        return {k: v[0] for k, v in form.items()}

    def route(self):
        """Return (kind, arg, scope); scope is the one thread a thread link may see."""
        parts = [p for p in urlsplit(self.path).path.split("/") if p]
        if len(parts) == 2 and parts[0] == "r":
            return "request", parts[1], None
        if len(parts) == 3 and parts[0] == "f":
            return "file", parts[1], None
        if parts == ["icon.png"]:  # the home-screen icon; nothing secret
            return "icon", None, None
        if parts[:1] == ["i"] and len(parts) in (2, 4) and (meta := thread_by_key(parts[1])):
            if len(parts) == 2:
                return "link", None, meta["id"]
            if parts[2] == "api":
                return "api", parts[3], meta["id"]
        authed = len(parts) >= 2 and secrets.compare_digest(parts[1], self.server.token)
        if len(parts) == 2 and parts[0] == "a" and authed:
            return "standing", None, None
        if parts[:1] == ["m"] and authed:
            if len(parts) == 2:
                return "inbox", None, None
            if len(parts) == 4 and parts[2] == "api":
                return "api", parts[3], None
        return None, None, None

    def session_cookie(self):
        return hmac.new(self.server.token.encode(), b"inbox session", hashlib.sha256).hexdigest()

    def signed_in(self):
        for part in (self.headers.get("Cookie") or "").split(";"):
            name, _, value = part.strip().partition("=")
            if name == COOKIE and secrets.compare_digest(value, self.session_cookie()):
                return True
        return False

    def do_GET(self):
        kind, arg, scope = self.route()
        if kind == "request":
            self.show_request(arg)
        elif kind == "file":
            self.send_attachment(arg, "dl=1" in urlsplit(self.path).query)
        elif kind == "icon":
            self.send_file(ICON, "image/png")
        elif kind == "standing":
            self.show_standing()
        elif kind == "inbox":
            # Opening the bookmark signs this browser in, so thread links open the full inbox.
            secure = "; Secure" if (self.server.settings["base_url"] or "").startswith("https:") else ""
            self.send_file(INBOX_PAGE, "text/html; charset=utf-8", {
                "Set-Cookie": f"{COOKIE}={self.session_cookie()}; Path=/; Max-Age=31536000; "
                              f"HttpOnly; SameSite=Lax{secure}"})
        elif kind == "link" and self.signed_in():
            # The browser keeps the link's #t=…&r=… fragment across the redirect.
            self.send_response(302)
            self.send_header("Location", f"/m/{self.server.token}")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", "0")
            self.end_headers()
        elif kind == "link":
            self.send_file(INBOX_PAGE, "text/html; charset=utf-8")
        elif kind == "api" and arg == "state":
            self.api_state(parse_qs(urlsplit(self.path).query), scope)
        elif kind == "api" and arg == "activity":
            self.api_activity(parse_qs(urlsplit(self.path).query), scope)
        else:
            self.not_found()

    def do_POST(self):
        kind, arg, scope = self.route()
        if kind == "api" and arg == "upload":
            return self.api_upload(parse_qs(urlsplit(self.path).query), scope)
        if kind == "api":
            return self.api_post(arg, scope)
        form = self.read_form()
        if kind == "request":
            self.answer_request(arg, form)
        elif kind == "standing":
            self.run_standing(form)
        else:
            self.not_found()

    def send_file(self, path, ctype, headers=None):
        data = path.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def send_attachment(self, fid, download):
        """Serve an attached file, or the part asked for: iPhones only play media served in parts."""
        path = file_by_id(fid)
        if not path:
            return self.not_found()
        kind, ctype = file_type(path)
        size = path.stat().st_size
        start, end, code = 0, size - 1, 200
        if m := re.fullmatch(r"bytes=(\d*)-(\d*)", self.headers.get("Range") or ""):
            first, last = m.groups()
            if first:
                start, end, code = int(first), min(int(last or end), end), 206
            elif last:
                start, code = max(0, size - int(last)), 206
            if code == 206 and start > end:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        if code == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        show = "attachment" if download or kind == "file" else "inline"
        self.send_header("Content-Disposition", f"{show}; filename*=UTF-8''{quote(path.name, safe='')}")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        if ctype.startswith(("text/html", "image/svg")):
            # Its scripts run in an origin of their own, so they can't act as the inbox.
            self.send_header("Content-Security-Policy", "sandbox allow-scripts allow-popups")
        self.send_header("Cache-Control", "private, max-age=86400")
        self.send_header("Content-Length", str(end - start + 1))
        self.end_headers()
        with contextlib.suppress(ConnectionError), open(path, "rb") as f:  # players hang up early
            f.seek(start)
            left = end - start + 1
            while left and (chunk := f.read(min(left, 262144))):
                self.wfile.write(chunk)
                left -= len(chunk)

    def send_json(self, data, code=200):
        body = json.dumps(data).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    # -- inbox (bookmarkable): every thread, its messages, and controls

    def api_state(self, query, scope=None):
        settings = self.server.settings
        agents = herdr_agents(settings) if not scope else {}
        threads = []
        for p in sorted(THREADS_DIR.glob("*.json")):
            meta = json.loads(p.read_text())
            if scope and meta["id"] != scope:
                continue
            meta["state"] = thread_status(meta)
            h = meta.get("herdr")
            if h:
                live = agents.get(h.get("pane") or h.get("agent"))
                h["live"] = live["agent_status"] if live else None
                # herdr sees the agent sitting at its prompt even when its last status was busy.
                if meta["state"] == "busy" and h["live"] in ("idle", "done"):
                    meta["state"] = "idle"
            if not scope:
                working = h["live"] == "working" if h and h["live"] else \
                    meta["state"] == "busy" and proc_alive(thread_agent(meta).get("proc") or "0:0")
                meta["live"] = live_activity(meta) if working else None
                meta["activity"] = thread_agent(meta).get("kind") in AGENT_KINDS and \
                    bool((meta.get("usage") or {}).get("session_id"))
            meta["service"] = thread_service(meta)
            meta["agent_kind"] = thread_agent(meta).get("kind")
            meta["mode_label"] = MODES.get(meta["agent_kind"], {}).get(meta.get("mode"))
            threads.append(meta)
        threads.sort(key=lambda m: m["updated"], reverse=True)
        out = {"threads": threads, "now": time.time(), "kinds": list(AGENT_KINDS),
               "keys": list(HERDR_KEYS), "choices": model_suggestions(),
               "modes": {k: [{"id": m, "label": MODES[k][m]} for m in ms] for k, ms in MODE_CHOICES.items()},
               "herdr": bool(HERDR) and not scope, "scope": scope,
               "services": load_usage().get("services") if not scope else None,
               "service_names": SERVICE_NAMES, "alert_levels": settings["usage_alerts"],
               "page": INBOX_PAGE.stat().st_mtime, "max_upload": MAX_UPLOAD}
        tid = scope or query.get("thread", [""])[0]
        if shown := load_thread(tid):
            actions, prompt = load_actions(), shown.get("prompt") or {}
            entries = read_log(tid)[-500:]
            for x in entries:
                if x["kind"] == "ask":
                    rid = x["rid"]
                    x["open"] = ask_open(rid)
                    ans = load_answer(rid)
                    x["answers"] = ans["answers"] if ans else None
                    x["runs"] = {o: actions[o].get("description") or " ".join(actions[o]["command"])
                                 for q in x["questions"] for o in q["options"] if o in actions}
                elif x["kind"] == "prompt":
                    x["open"] = prompt.get("pid") == x["pid"]
            out["entries"] = entries
        self.send_json(out)

    def api_activity(self, query, scope):
        """An agent's steps and its subagents; or, given a step, its input, output and diff."""
        if scope:
            return self.send_json({"error": "Open your inbox bookmark to do that."}, 403)
        tid, agent, step = (query.get(k, [""])[0] for k in ("thread", "agent", "step"))
        meta = load_thread(tid)
        log = path = session_log(meta) if meta else None
        if log and agent:
            path = subagent_log(log, agent)
        if not path:
            return self.send_json({"error": "There's no log of this agent's work."}, 404)
        try:
            live = herdr_agents(self.server.settings).get(herdr_target(meta)) if meta.get("herdr") else None
            # At a permission prompt the step is still pending, so it counts as working here.
            working = live["agent_status"] in ("working", "blocked") if live else \
                meta["status"] == "busy" and proc_alive(thread_agent(meta).get("proc") or "0:0")
            parsed = read_steps(path)
            if step:
                found = next((s for s in parsed["steps"] if s["id"] == step and s["kind"] == "tool"), None)
                return self.send_json({k: found[k] for k in ("input", "output", "diff")} if found else
                                      {"error": "That step is no longer in the log's recent part."},
                                      200 if found else 404)
            subs = subagents(meta, log, working)
            main = {"id": "", "title": "Main agent", "state": "working" if working else "idle",
                    "step": current_step(log) if working else None}
            active = next((a["state"] == "working" for a in [main, *subs] if a["id"] == agent), False)
            steps = [{k: s[k] for k in ("id", "ts", "end", "kind", "title", "state", "text") if k in s}
                     for s in parsed["steps"]]
            for s in steps:
                if s.get("state") == "running" and not active:
                    s["state"] = "stopped"
        except Exception as err:  # the log format isn't ours
            print(f"dawgd: reading activity: {err!r}", file=sys.stderr, flush=True)
            return self.send_json({"error": "Couldn't read this agent's log."}, 500)
        self.send_json({"agents": [main, *subs], "steps": steps, "cut": parsed["cut"], "now": time.time()})

    def read_json(self):
        n = min(int(self.headers.get("Content-Length") or 0), 65536)
        try:
            data = json.loads(self.rfile.read(n) or b"{}")
        except ValueError:
            return {}
        return data if isinstance(data, dict) else {}

    def api_upload(self, query, scope):
        """Keep a file the user is about to send; the message that sends it names its id."""
        tid, name = (query.get(k, [""])[0] for k in ("thread", "name"))
        if scope and tid != scope:
            return self.send_json({"error": "Open your inbox bookmark to do that."}, 403)
        if not load_thread(tid):
            return self.send_json({"error": "No such thread."}, 404)
        left = int(self.headers.get("Content-Length") or 0)
        if left > MAX_UPLOAD:
            return self.send_json({"error": f"That file is over {MAX_UPLOAD // 1_000_000} MB."}, 413)
        path = new_file(tid, safe_name(name))
        try:
            with open(path, "wb") as f:
                while left:
                    chunk = self.rfile.read(min(left, 262144))
                    if not chunk:
                        raise ConnectionError("the upload was cut off")
                    f.write(chunk)
                    left -= len(chunk)
        except OSError as err:  # includes a lost connection
            shutil.rmtree(path.parent, ignore_errors=True)
            print(f"dawgd: upload: {err}", file=sys.stderr, flush=True)
            with contextlib.suppress(OSError):
                self.send_json({"error": "Couldn't save the file."}, 500)
            return
        self.send_json(file_record(path))

    def api_post(self, name, scope=None):
        data = self.read_json()
        settings = self.server.settings
        if scope and (name in ("start", "herdr") or data.get("thread") != scope):
            return self.send_json({"error": "Open your inbox bookmark to do that."}, 403)
        if name == "start":
            return self.api_start(data)
        tid = str(data.get("thread", ""))
        meta = load_thread(tid)
        if not meta:
            return self.send_json({"error": "No such thread."}, 404)
        if name == "send":
            said = user_text(tid, data)
            if isinstance(said, str):
                return self.send_json({"error": said}, 400)
            if not said["text"]:
                return self.send_json({"error": "Write a message first."}, 400)
            # An agent waiting on a single open question gets the message as its answer.
            for rid in reversed(meta["open_asks"]):
                req = load_request(rid)
                if req and len(req["questions"]) == 1 and req.get("allow_text"):
                    with answer_lock:
                        if ask_open(rid):
                            q = req["questions"][0]["message"]
                            record_answers(rid, req, [{"question": q, "option": MESSAGE, "result": None, **said}])
                            return self.send_json({"answered": rid})
            post(tid, {"kind": "text", "from": "user", "body": said.pop("text"), **said})
            threading.Thread(target=deliver, args=(settings, tid), daemon=True).start()
            return self.send_json({"queued": True})
        if name == "answer":
            rid = str(data.get("rid", ""))
            req = load_request(rid)
            if not req or req.get("thread") != tid:
                return self.send_json({"error": "No such question."}, 404)
            answers = check_answers(req, data.get("answers"))
            if isinstance(answers, str):
                return self.send_json({"error": answers}, 400)
            with answer_lock:
                if not ask_open(rid):
                    return self.send_json({"error": "Already answered, or the agent stopped waiting on it."}, 409)
                ans = record_answers(rid, req, answers)
            run_answer_actions(rid, req, ans, settings["max_output"])
            return self.send_json({"answered": rid})
        if name == "thread":
            def change(m):
                for key in ("muted", "archived"):
                    if key in data:
                        m[key] = bool(data[key])
                if data.get("read"):
                    m["unread"] = 0
            update_thread(tid, change)
            return self.send_json({"ok": True})
        if name == "herdr":
            return self.api_herdr(meta, data)
        if name == "choose":
            if not (meta.get("herdr") or {}).get("pane"):
                return self.send_json({"error": "This agent isn't running in herdr."}, 400)
            try:
                choose(settings, meta, str(data.get("pid", "")), int(data.get("n") or 0),
                       str(data.get("text") or "").strip())
            except HerdrError as err:
                code = {"gone": 409, "bad": 400}.get(err.code, 502)
                return self.send_json({"error": str(err)}, code)
            return self.send_json({"ok": True})
        self.send_json({"error": "Unknown call."}, 404)

    def api_start(self, data):
        cwd = Path(str(data.get("cwd", "")).strip() or "~").expanduser()
        kind = data.get("kind", "claude")
        task = str(data.get("task", "")).strip()
        if not HERDR:
            return self.send_json({"error": "herdr is not installed."}, 400)
        if not cwd.is_dir():
            return self.send_json({"error": f"No such directory: {cwd}"}, 400)
        if kind not in AGENT_KINDS:
            return self.send_json({"error": "Unknown agent kind."}, 400)
        if not task:
            return self.send_json({"error": "Say what the agent should do."}, 400)
        model, effort = str(data.get("model") or "").strip(), data.get("effort") or ""
        if err := check_choice(kind, model, effort):
            return self.send_json({"error": err}, 400)
        mode = data.get("mode") or ""
        if mode and mode not in MODE_CHOICES[kind]:
            return self.send_json({"error": "Unknown mode."}, 400)
        title = str(data.get("title", "")).strip()[:60] or cwd.name or str(cwd)
        tid = secrets.token_hex(6)
        new_thread(title, cwd=str(cwd), tid=tid, herdr={"agent": f"dawg-{tid}", "kind": kind})
        update_thread(tid, lambda m: m.update(agent={"kind": kind}))
        post(tid, {"kind": "text", "from": "user", "body": task}, lambda m: m.update(
            status="busy", delivered=m["seq"]))
        threading.Thread(target=start_agent, args=(self.server.settings, tid, str(cwd), kind, task,
                                                   model, effort, bool(data.get("trust")), mode),
                         daemon=True).start()
        self.send_json({"thread": tid})

    def api_herdr(self, meta, data):
        settings, h, op = self.server.settings, meta.get("herdr"), data.get("op")
        if not h:
            return self.send_json({"error": "This agent isn't running in herdr."}, 400)
        try:
            if op == "read":
                # Reading history can move an idle agent's viewport, so only when it's asked for.
                source = ["recent-unwrapped", "--lines", "200"] if data.get("history") else ["visible"]
                out = herdr(settings, "agent", "read", herdr_target(meta), "--ansi", "--source", *source,
                            timeout=10)
                return self.send_json({"output": out if isinstance(out, str) else json.dumps(out)})
            if op == "keys":
                key = data.get("key")
                if key not in HERDR_KEYS:
                    return self.send_json({"error": "That key isn't allowed."}, 400)
                herdr(settings, "agent", "send-keys", herdr_target(meta), key, timeout=10)
                return self.send_json({"ok": True})
            if op == "prompt":
                text = str(data.get("text", "")).strip()
                if not text:
                    return self.send_json({"error": "Write a prompt first."}, 400)
                submit_prompt(settings, herdr_target(meta), text)
                post(meta["id"], {"kind": "system", "from": "system",
                                  "body": f"Typed into the terminal: {text}"})
                return self.send_json({"ok": True})
            if op == "settings":
                model, effort = str(data.get("model") or "").strip(), data.get("effort") or ""
                kind = thread_agent(meta).get("kind")
                if err := check_choice(kind, model, effort):
                    return self.send_json({"error": err}, 400)
                if not (meta.get("usage") or {}).get("session_id"):
                    return self.send_json({"error": "Its session isn't known yet: Claude agents "
                                                    "report it through `dawg statusline` (install.sh "
                                                    "sets it up), Codex agents once they've run a dawg "
                                                    "command."}, 400)
                live = herdr_agents(settings).get(herdr_target(meta))
                if not live or live["agent_status"] not in ("idle", "done"):
                    return self.send_json({"error": "Wait until the agent is idle in herdr."}, 409)
                threading.Thread(target=restart_agent, args=(settings, meta["id"], model, effort),
                                 daemon=True).start()
                return self.send_json({"ok": True})
            if op == "mode":
                kind, mode = thread_agent(meta).get("kind"), data.get("mode")
                if kind not in AGENT_KINDS:
                    return self.send_json({"error": "Only Claude and Codex agents have modes."}, 400)
                if meta.get("prompt"):
                    return self.send_json({"error": "Answer the prompt in its terminal first."}, 409)
                live = herdr_agents(settings).get(herdr_target(meta))
                if mode == "permissions" and kind == "codex":
                    # Its approval presets are a menu, which then shows up here as a prompt.
                    if not live or live["agent_status"] not in ("idle", "done"):
                        return self.send_json({"error": "Wait until the agent is idle in herdr."}, 409)
                    herdr(settings, "pane", "send-text", h["pane"], "/permissions", timeout=10)
                    time.sleep(0.3)
                    herdr(settings, "agent", "send-keys", herdr_target(meta), "enter", timeout=10)
                    return self.send_json({"ok": True})
                if mode not in MODES[kind]:
                    return self.send_json({"error": "Unknown mode."}, 400)
                if not live:
                    return self.send_json({"error": "The agent isn't running."}, 409)
                switch_mode(settings, meta, mode)
                post(meta["id"], {"kind": "system", "from": "system",
                                  "body": f"Switched to {MODES[kind][mode]} mode."})
                return self.send_json({"ok": True})
            if op == "stop":
                live = herdr_agents(settings).get(herdr_target(meta))
                if not live or live["agent_status"] != "working":
                    return self.send_json({"error": "The agent isn't working on anything."}, 409)
                if meta["id"] in launching:
                    return self.send_json({"error": "The agent is already being stopped or started."}, 409)
                background = halt_agent(settings, meta)
                post(meta["id"], {"kind": "system", "from": "system",
                                  "body": "Stopped the agent's current task"
                                          + (" and its background work." if background else ".")},
                     lambda m: m.update(status="idle"))
                return self.send_json({"ok": True})
            if op == "clear":
                if thread_agent(meta).get("kind") not in AGENT_KINDS:
                    return self.send_json({"error": "Only Claude and Codex agents can be cleared."}, 400)
                live = herdr_agents(settings).get(herdr_target(meta))
                if not live or live["agent_status"] not in ("idle", "done"):
                    return self.send_json({"error": "Wait until the agent is idle in herdr."}, 409)
                threading.Thread(target=clear_agent, args=(settings, meta["id"]),
                                 daemon=True).start()
                return self.send_json({"ok": True})
            if op == "close":
                if h.get("adopted"):
                    return self.send_json({"error": "This agent's workspace isn't dawg's to close."}, 400)
                herdr(settings, "workspace", "close", h["workspace"], timeout=15)
                post(meta["id"], {"kind": "system", "from": "system",
                                  "body": "Closed the herdr workspace."},
                     lambda m: m.update(status="idle", prompt=None))
                return self.send_json({"ok": True})
        except (HerdrError, KeyError) as err:
            return self.send_json({"error": str(err)}, 502)
        self.send_json({"error": "Unknown herdr call."}, 400)

    # -- one-off requests

    def show_request(self, rid, flash=""):
        req = load_request(rid)
        if not req:
            return self.not_found()
        actions = load_actions()
        ans = load_answer(rid)
        qs = req["questions"]
        multi = len(qs) > 1
        head = f'<h1>{e(req["title"])}</h1><div class="muted">sent {fmt_time(req["created"])}</div>'
        if ans:
            parts = []
            for q, a in zip(qs, ans["answers"]):
                parts.append(f'<div class="msg">{e(q["message"])}</div><p>Answered <b>{e(a["option"])}</b></p>'
                             + (f'<pre>{e(a["text"])}</pre>' if a.get("text") else "")
                             + result_block(a.get("result")))
            body = f'{head}{"<hr>".join(parts)}<p class="muted">Answered at {fmt_time(ans["answered_at"])}</p>'
        elif time.time() > req["expires"]:
            body = f'{head}<div class="msg">{e(qs[0]["message"])}</div><p class="bad">Expired at {fmt_time(req["expires"])}.</p>'
        elif abandoned(req):
            body = (f'{head}<div class="msg">{e(qs[0]["message"])}</div><p class="bad">The agent stopped '
                    f'waiting on this question. Send it a message from the inbox instead.</p>')
        else:
            draft = load_draft(rid, len(qs))
            pos = draft["pos"]
            back = '<button class="alt" name="back" value="1">Back</button>' if pos > 0 else ""
            if pos == len(qs):
                rows = "".join(f'<div class="msg">{e(q["message"])}</div><p><b>{e(a["option"])}</b></p>'
                               + (f'<pre>{e(a["text"])}</pre>' if a.get("text") else "")
                               for q, a in zip(qs, draft["answers"]))
                form = f'<button name="submit" value="1">Submit</button>{back}'
                body = f'{head}<p class="muted">Review your answers</p>{rows}<form method="post">{form}</form>'
            else:
                q, prev = qs[pos], draft["answers"][pos]
                text = send = ""
                if req.get("allow_text"):
                    hint = "Add a note, or write your own instruction" if q["options"] else "Message"
                    label = "Do this instead" if q["options"] else "Send"
                    text = (f'<textarea name="text" placeholder="{hint}">'
                            f'{e(prev["text"]) if prev else ""}</textarea>')
                    send = f'<button name="option" value="{MESSAGE}">{label}</button>'
                chosen = prev["option"] if prev else None
                step = f'<p class="muted">Question {pos + 1} of {len(qs)}</p>' if multi else ""
                form = (f'<input type="hidden" name="q" value="{pos}">{text}'
                        f'{option_buttons(q["options"], actions, chosen)}{send}{back}')
                body = f'{head}{step}<div class="msg">{e(q["message"])}</div><form method="post">{form}</form>'
            body += f'<p class="muted">Expires {fmt_time(req["expires"])}</p>'
        self.send_page(req["title"], flash + f'<div class="card">{body}</div>')

    def answer_request(self, rid, form):
        req = load_request(rid)
        if not req:
            return self.not_found()
        qs = req["questions"]
        with answer_lock:
            if load_answer(rid):
                return self.show_request(rid, '<div class="card bad">Already answered.</div>')
            if not ask_open(rid):
                return self.show_request(rid)
            draft = load_draft(rid, len(qs))
            if form.get("back"):
                draft["pos"] = max(draft["pos"] - 1, 0)
                write_json(draft_path(rid), draft)
                return self.show_request(rid)
            if not form.get("submit"):
                if form.get("q") != str(draft["pos"]) or draft["pos"] >= len(qs):
                    return self.show_request(rid, '<div class="card bad">That page was out of date.</div>')
                q = qs[draft["pos"]]
                option = form.get("option", "")
                text = form.get("text", "").strip()
                if option == MESSAGE and req.get("allow_text"):
                    if not text:
                        return self.show_request(rid, '<div class="card bad">Write a message first.</div>')
                elif option not in q["options"]:
                    return self.show_request(rid, '<div class="card bad">Unknown option.</div>')
                draft["answers"][draft["pos"]] = {"question": q["message"], "option": option,
                                                  "text": text, "result": None}
                draft["pos"] += 1
                write_json(draft_path(rid), draft)
                # A single question needs no review step.
                if len(qs) > 1:
                    return self.show_request(rid)
            elif draft["pos"] != len(qs):
                return self.show_request(rid, '<div class="card bad">That page was out of date.</div>')
            ans = record_answers(rid, req, draft["answers"])
        run_answer_actions(rid, req, ans, self.server.settings["max_output"])
        self.show_request(rid)

    # -- standing actions (bookmarkable)

    def show_standing(self, flash=""):
        actions = {k: a for k, a in load_actions().items() if a.get("standing")}
        if actions:
            form = f'<form method="post">{option_buttons(list(actions), actions)}</form>'
        else:
            form = '<p class="muted">No standing actions in actions.toml.</p>'
        self.send_page("Actions", flash + f'<div class="card"><h1>Actions</h1>{form}</div>')

    def run_standing(self, form):
        actions = load_actions()
        key = form.get("option", "")
        if key not in actions or not actions[key].get("standing"):
            return self.show_standing('<div class="card bad">Unknown action.</div>')
        r = run_action(key, actions[key], self.server.settings["max_output"])
        self.show_standing(f'<div class="card">{result_block(r)}</div>')


def serve(_args):
    settings = load_settings()
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    load_actions()  # fail fast on a bad config
    THREADS_DIR.mkdir(parents=True, exist_ok=True)
    purge_old(settings["keep_days"], settings["thread_keep_days"])
    srv = ThreadingHTTPServer((settings["bind"], settings["port"]), Handler)
    srv.settings = settings
    srv.token = get_token()
    threading.Thread(target=poll_loop, args=(settings,), daemon=True).start()
    threading.Thread(target=deliver_loop, args=(settings,), daemon=True).start()
    threading.Thread(target=watch_loop, args=(settings,), daemon=True).start()
    print(f"dawgd listening on {settings['bind']}:{settings['port']}", file=sys.stderr, flush=True)
    if settings["base_url"]:
        print(f"inbox: {settings['base_url']}/m/<token>  (token in {TOKEN_FILE})", file=sys.stderr, flush=True)
    srv.serve_forever()


# ---------------------------------------------------------------- ask

def read_questions(args):
    if args.questions is None:
        if args.message is None:
            sys.exit("dawg ask: give a message, or --questions")
        return [{"message": args.message, "options": args.options}]
    if args.message is not None:
        sys.exit("dawg ask: give a message or --questions, not both")
    src = sys.stdin.read() if args.questions == "-" else Path(args.questions).read_text()
    try:
        qs = json.loads(src)
    except json.JSONDecodeError as err:
        sys.exit(f"dawg ask: --questions is not valid JSON: {err}")
    if not isinstance(qs, list) or not qs:
        sys.exit("dawg ask: --questions must be a non-empty JSON list")
    for q in qs:
        if (not isinstance(q, dict) or not isinstance(q.get("message"), str)
                or not all(isinstance(o, str) for o in q.setdefault("options", []))):
            sys.exit('dawg ask: each question needs "message" (string) and optional "options" (strings)')
    return [{"message": q["message"], "options": q["options"]} for q in qs]


def ask(args):
    settings = load_settings()
    if not settings["base_url"]:
        sys.exit(f"dawg ask: set base_url in {SETTINGS_FILE} (run install.sh)")
    actions = load_actions()
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    if args.handoff and args.wait:
        sys.exit("dawg ask: use --handoff or --wait, not both")
    qs = read_questions(args)
    for q in qs:
        if not q["options"] and not args.text:
            sys.exit("dawg ask: give each question at least one option, or --text")
        if len(set(q["options"])) != len(q["options"]):
            sys.exit("dawg ask: duplicate options")
        if MESSAGE in q["options"]:
            sys.exit(f"dawg ask: {MESSAGE!r} is reserved for free-text replies")
    paths = check_files(args)
    meta = thread_for(args)
    if args.handoff and (thread_agent(meta).get("kind") != "codex"
                         or not (meta.get("herdr") or {}).get("pane")):
        sys.exit("dawg ask: --handoff needs a Codex agent running in herdr")
    # The user may already have said what this asks.
    if meta["id"] != NOTIFICATIONS and queued_count(meta["id"]):
        print("dawg ask: not sent, because the user has messages waiting for you. Read them first, "
              "then ask again if you still need to.", file=sys.stderr)
        queued_hint(meta["id"])
        return 5
    files = attach(meta["id"], paths)
    rid = secrets.token_hex(16)
    now = time.time()
    req = {"id": rid, "title": args.title, "questions": qs,
           "allow_text": args.text, "handoff": args.handoff,
           "waiter": proc_id(os.getpid()) if args.wait else None,
           "created": now, "expires": now + args.expires}
    req["thread"] = meta["id"]
    write_json(req_path(rid), req)
    first = qs[0]
    if len(qs) > 1:
        body = f"{len(qs)} questions. 1: {first['message']}\nTap to answer them one at a time"
    else:
        body = f"{first['message']}\nTap to reply" + (": " + " / ".join(first["options"]) if first["options"] else "")
    runs = sorted({o for q in qs for o in q["options"] if o in actions})
    if files:
        body += "\n" + files_note(files)
    if runs:
        body += f"  (runs: {', '.join(runs)})"
    if meta["muted"]:
        print("dawg ask: texts are muted for this thread; the question is in the inbox",
              file=sys.stderr)
    elif not notify(args.title, body, url=tap_link(settings, meta, rid), group=args.group):
        req_path(rid).unlink(missing_ok=True)
        detach(meta["id"], files)
        print("dawg ask: notification not sent; nothing to wait for", file=sys.stderr)
        return 4
    post(meta["id"], {"kind": "ask", "from": "agent", "rid": rid, "questions": qs,
                      "allow_text": args.text, "expires": req["expires"], "files": files},
         lambda m: m["open_asks"].append(rid))
    if not args.wait:
        print(rid)
        return 0
    deadline = req["expires"]
    while time.time() < deadline:
        ans = load_answer(rid)
        if ans:
            # Give actions a moment to finish so --json can include their results.
            if any(a["option"] != MESSAGE and a["option"] in actions and a["result"] is None
                   for a in ans["answers"]):
                time.sleep(1)
                continue
            if len(qs) == 1:
                a = ans["answers"][0]
                if args.json:
                    print(json.dumps({"option": a["option"], "text": a["text"],
                                      "answered_at": ans["answered_at"], "result": a["result"]}))
                else:
                    print(a["option"])
                    if a.get("text"):
                        print(a["text"])
            elif args.json:
                print(json.dumps(ans))
            else:
                print("\n\n".join(a["option"] + (f"\n{a['text']}" if a.get("text") else "")
                                   for a in ans["answers"]))
            return 0
        time.sleep(1)
    print("dawg ask: expired without an answer", file=sys.stderr)
    return 3


# ---------------------------------------------------------------- thread commands

def thread_for(args):
    """The thread named by -T or DAWG_THREAD, else Notifications; created on first use."""
    tid = args.thread or NOTIFICATIONS
    if not valid_thread(tid):
        sys.exit(f"dawg {args.cmd}: bad thread id {tid!r}")
    meta = load_thread(tid)
    if not meta:
        meta = (new_thread("Notifications", tid=tid) if tid == NOTIFICATIONS
                else new_thread(args.title, cwd=os.getcwd(), tid=tid))
    # Remember which Claude Code or Codex process this agent runs in, so its
    # usage reports reach this thread.
    kind, proc = agent_process()
    if proc and tid != NOTIFICATIONS and thread_agent(meta).get("proc") != proc:
        meta = update_thread(tid, lambda m: m.update(agent={"kind": kind, "proc": proc}))
    # An agent running in herdr can be managed from the inbox through its pane.
    pane = os.environ.get("HERDR_PANE_ID") if os.environ.get("HERDR_ENV") == "1" else None
    if pane and tid != NOTIFICATIONS and (meta.get("herdr") or {}).get("pane") != pane:
        def adopt(m):
            h = m.get("herdr") or {"kind": kind or "claude", "adopted": True}
            h.update(pane=pane, workspace=os.environ.get("HERDR_WORKSPACE_ID"))
            if h.get("adopted"):
                h["agent"] = None  # addressed by pane until a restart names it
            m["herdr"] = h
        meta = update_thread(tid, adopt)
    return meta


def queued_hint(tid):
    if n := queued_count(tid):
        print(f"dawg: {n} message{'s' if n > 1 else ''} queued for you; run: dawg inbox -T {tid}",
              file=sys.stderr)


def send_cmd(args):
    paths = check_files(args)
    if not args.message and not paths:
        sys.exit("dawg: no message (try -h)")
    meta = thread_for(args)
    files = attach(meta["id"], paths)
    post(meta["id"], {"kind": "text", "from": "agent", "body": args.message, "files": files})
    if not meta["muted"]:
        url = args.url or tap_link(load_settings(), meta)
        body = "\n".join(filter(None, (args.message, files_note(files))))
        if not notify(args.title, body, url=url, group=args.group,
                      level=args.level, sound=args.sound):
            print("dawg: posted to the inbox, but the text wasn't sent", file=sys.stderr)
            return 1
    queued_hint(meta["id"])
    return 0


def status_cmd(args):
    meta = thread_for(args)
    note = " ".join(args.note)
    if (meta["status"], meta["status_note"]) != (args.status, note):
        post(meta["id"], {"kind": "status", "from": "agent", "status": args.status, "note": note},
             lambda m: m.update(status=args.status, status_note=note))
    queued_hint(meta["id"])
    return 0


def inbox_cmd(args):
    meta = thread_for(args)
    deadline = time.time() + args.expires
    if args.wait:  # so dawgd leaves messages for it instead of typing them into the agent
        inbox_wait_path(meta["id"]).write_text(str(os.getpid()))
    try:
        while True:
            msgs = take_queued(meta["id"])
            if msgs or not args.wait:
                break
            if time.time() > deadline:
                print("dawg inbox: nothing arrived before the wait expired", file=sys.stderr)
                return 3
            time.sleep(1)
    finally:
        with contextlib.suppress(OSError):
            if args.wait and inbox_wait_path(meta["id"]).read_text() == str(os.getpid()):
                inbox_wait_path(meta["id"]).unlink()
    if args.json:
        print(json.dumps({"messages": [{"text": queued_text(m), "sent_at": m["ts"]} for m in msgs]}))
    else:
        print("\n\n".join(queued_text(m) for m in msgs))
    return 0


def statusline_cmd(args):
    raw = sys.stdin.read()
    try:
        data = json.loads(raw or "{}")
    except ValueError:
        data = {}
    try:
        report_usage(data, load_settings())
    except Exception as err:  # never break the status line
        print(f"dawg statusline: {err}", file=sys.stderr)
    print(status_text(data))
    return 0


def thread_cmd(args):
    if args.action == "new":
        print(new_thread(args.title, cwd=os.getcwd())["id"])
    else:
        for p in sorted(THREADS_DIR.glob("*.json")):
            m = json.loads(p.read_text())
            print(f"{m['id']}  {thread_status(m):7}  {m['title']}  {m.get('cwd') or ''}")
    return 0


def main():
    env_thread = os.environ.get("DAWG_THREAD")
    p = argparse.ArgumentParser(prog="dawgd")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("serve").set_defaults(func=serve)

    def threaded(name, **kw):
        c = sub.add_parser(name, prog=f"dawg {name}", **kw)
        c.add_argument("-T", "--thread", default=env_thread,
                       help="inbox thread id (default: $DAWG_THREAD, else Notifications)")
        c.add_argument("-t", "--title", default=os.uname().nodename,
                       help="title; also names a thread it creates")
        return c

    s = threaded("send", description="Post a message to a thread and text it unless muted.")
    s.add_argument("-g", "--group", default="dawgd")
    s.add_argument("-l", "--level")
    s.add_argument("-s", "--sound")
    s.add_argument("-u", "--url")
    s.add_argument("-f", "--file", action="append", default=[], help="attach a file; repeat for more")
    s.add_argument("message")
    s.set_defaults(func=send_cmd)
    s = threaded("status", description="Set a thread's status, shown in the inbox.")
    s.add_argument("status", choices=STATUSES)
    s.add_argument("note", nargs="*", help="short note shown with the status")
    s.set_defaults(func=status_cmd)
    s = threaded("inbox", description="Print messages the user queued for this thread.")
    s.add_argument("-w", "--wait", action="store_true", help="block until a message arrives")
    s.add_argument("-e", "--expires", type=int, default=3600, help="with -w, seconds (default 3600)")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=inbox_cmd)
    s = sub.add_parser("statusline", prog="dawg statusline",
                       description="Claude Code status line command: reports model, effort and "
                                   "usage to the inbox, and prints a short status line.")
    s.set_defaults(func=statusline_cmd)
    s = sub.add_parser("thread", prog="dawg thread", description="Start or list inbox threads.")
    s.add_argument("action", choices=("new", "list"))
    s.add_argument("-t", "--title", default=os.uname().nodename)
    s.set_defaults(func=thread_cmd)

    a = threaded("ask", description="Send a notification with reply options.")
    a.add_argument("-g", "--group", default="dawgd")
    a.add_argument("-e", "--expires", type=int, default=3600, help="seconds (default 3600)")
    a.add_argument("-w", "--wait", action="store_true", help="block until answered; print the option")
    a.add_argument("--handoff", action="store_true",
                   help="deliver the answer as a new turn to this Codex agent in herdr")
    a.add_argument("--json", action="store_true", help="with --wait, print the full answer as JSON")
    a.add_argument("--text", action="store_true",
                   help=f"allow a typed reply: a note with an option, or option {MESSAGE!r} on its own")
    a.add_argument("--questions", metavar="FILE",
                   help='several questions in one ask, answered one at a time: a JSON list of '
                        '{"message": ..., "options": [...]} ("-" reads stdin)')
    a.add_argument("-f", "--file", action="append", default=[], help="attach a file; repeat for more")
    a.add_argument("message", nargs="?")
    a.add_argument("options", nargs="*")
    a.set_defaults(func=ask)
    args = p.parse_args()
    sys.exit(args.func(args) or 0)


if __name__ == "__main__":
    main()
