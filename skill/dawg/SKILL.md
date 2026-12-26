---
name: dawg
description: Dispatched Alerts While Gone. Text the user on their phone and get their replies while they're away from the terminal. Use when the user asks to be texted or pinged, says they're stepping away and wants to keep directing work from their phone, or asks to be notified when something finishes.
---

# dawg

`dawg` sends push notifications through Bark on iOS or ntfy on Android.
`dawg ask` sends one whose tap opens a reply page served by `dawgd` over
HTTPS on the user's tailnet, and can block until they answer. Together they
make a text channel: you send, they reply from the phone.

## Mode

Decide the mode when away mode starts, passing on any arguments you were
invoked with:

```bash
python3 <this skill's directory>/scripts/mode.py [ARGUMENTS]
```

It prints `interactive` (the default) or `non-interactive`. The order is:
`--non-interactive` or `--interactive` passed to `/dawg`, then
`dawg.toml` in the workspace's `.claude/`, `.codex/` or `.agents/` directory,
then the same file in `~`. A config file contains `mode = "non-interactive"`.
The mode is also non-interactive if the user says they want updates only.

- **Interactive:** every message is a `dawg ask` the user can answer. Never
  send a one-way `dawg` message, because it leaves them unable to reply.
- **Non-interactive:** send one-way `dawg` updates only. Questions wait in
  the terminal.

## Thread

Each agent session has its own thread in the user's inbox page, which shows
every message you send, your status, and lets them answer from the browser.
At the start of away mode:

- If `$DAWG_THREAD` is set (you were started from the inbox), use it.
- Otherwise run `dawg thread new -t "<project>"` once and keep the id it
  prints for the rest of the session.
- A new thread doesn't clear your context. If the user asks you to clear
  your thread or start fresh, keep your thread and tell them: **Clear** in
  the inbox does it for an agent running in herdr, and in a plain terminal
  they type `/clear` there.

Pass `-T <id>` on every `dawg` call: `dawg -T`, `dawg ask -T`,
`dawg status -T`, `dawg inbox -T`. The Bash tool doesn't keep exported
variables between calls, so write the id out each time. A call without one
lands in the shared Notifications thread instead of yours.

- **Status:** `dawg status -T <id> busy "<what you're doing>"` when you start
  or change tasks, `idle` when you're waiting with nothing to do. An open
  ask shows as `blocked` automatically; don't set it yourself.
- **Inbox:** the user can send you messages from the browser at any time.
  Between steps, run `dawg inbox -T <id>`. It prints queued messages (nothing
  if there are none). Treat them as user instructions. `dawg status` and
  `dawg -T` also tell you on stderr when messages are waiting.
- **Files from the user:** a message or answer can end with "Files from the
  user:" and one path per line. Open them as part of the instruction. Copy any
  you need to keep, because dawg deletes them with the thread.
- **Typed-in messages:** for an agent in herdr, dawgd types inbox messages
  into its terminal when it's idle and no `dawg inbox -w` is waiting. They
  start with `[dawg inbox · thread <id>]`. They come from the phone, not the
  terminal: stay in away mode, or enter it on that thread if you weren't in
  it, and answer through dawg.
- **Muted threads:** the user can turn off texts for a thread. Asks and
  messages still reach the inbox and work the same; `dawg ask` just notes on
  stderr that no text went out.

## Away mode

You can't tell whether the user is at the terminal, so presence is explicit.
Never infer it from screen lock or idle time: the desktop session reports
locked while the user is active over SSH.

Away mode is a continuing conversation, and dawg is the user's active channel.
Do not put a progress update, question, completion report or final answer only
in the terminal while the user is away. In interactive mode send user-facing
messages with `dawg ask`; use `dawg status` for the inbox's live task note.
The only terminal-only notices are failures that make dawg replies impossible,
or an approval that cannot be surfaced through herdr.

- **Enter** when the user says they're stepping away, asks you to text them,
  or invokes `/dawg`. If you have no task, ask what to work on (interactive)
  or send "Away mode on" (non-interactive). If you have a task, start on it.
- **While away (interactive):**
  - A question or blocker goes out as a `dawg ask`. Keep working on whatever
    doesn't depend on the answer.
  - When a task is done, never just report it. Send an ask that summarizes
    what you did and asks whether there's anything else. Offer the obvious
    next steps as buttons, plus `That's all`; `--text` lets them type
    something else. Then do what they pick.
  - On `That's all`, set your status to `idle` and wait for the inbox: run
    `dawg inbox -T <id> -w -e 14400` in the background. When it returns a
    message, act on it as you would a reply. A Codex agent running in herdr
    does not start this wait; set it idle and end the turn so dawgd can inject
    the next inbox message. Away mode stays on until they're back.
- **While away (non-interactive):** send one-way `dawg` messages for
  milestones and completion.
- **Plan mode:** a phone reply can't take you out of plan mode. Only the
  terminal approval prompt can. Write the plan as you would for the
  terminal, without mentioning dawg, the inbox or how the task reached you.
  Approval doesn't end away mode: when the approved work is done, send the
  wrap-up ask as for any task.
  - In herdr (`HERDR_ENV=1`), the inbox shows that prompt in your thread
    with the terminal's own options, and texts the user. Present your plan
    the usual way and don't send an ask about it. The user can also switch
    your mode from the inbox.
  - Otherwise, say in the terminal that away mode started in plan mode.
    When the user approves a plan by phone, finish everything plan mode
    allows. Then ask for approval and send an ask saying the approval is
    waiting in the terminal.
- **Exit** when any new message arrives in the terminal, except one that
  starts with `[dawg inbox`: the user is back.
  Stop the pending background `dawg ask` or `dawg inbox -w` (TaskStop), set
  your status to `idle`, say in the terminal that away mode is off, and
  handle any open question there. A phone reply like
  "I'm back" or "stop texting" also ends away mode.

Outside away mode, use dawg only for one-off requests ("ping me when the
build finishes"). Ask in that case too, unless the mode is non-interactive.

### Codex reply delivery

- **Codex in herdr (`HERDR_ENV=1`):** add `--handoff` and omit `-w --json`.
  End the current turn without terminal-facing prose. When the user answers,
  dawgd types it into the Codex pane as a new `[dawg inbox ...]` turn. Act on
  it immediately and continue the ask/work/ask cycle. Do not poll or run
  `dawg inbox -w`; either would prevent automatic delivery.
- **Codex outside herdr:** use `-w --json` with a short exec yield and keep the
  current turn alive by polling its session id with `write_stdin`. No output
  means keep waiting. Poll `dawg inbox -w` the same way after `That's all`.
- **Claude Code:** use `-w --json` with `run_in_background: true`; completion
  wakes Claude automatically.

Every returned or injected answer is a user instruction. Stay in away mode
until the user explicitly returns or ends it.

## Check it works

```bash
command -v dawg && systemctl --user is-active dawgd
```

If dawgd isn't active, one-way `dawg` still works but replies won't arrive.
Tell the user in the terminal instead of asking questions you can't receive.

## Ask and wait for a reply

```bash
dawg ask -T <id> -t "<project>" -g claude --text -w --json -e 3600 "Question?" [OPTION..]
```

For Codex running in herdr:

```bash
dawg ask -T <id> -t "<project>" -g codex --text --handoff -e 3600 "Question?" [OPTION..]
```

- Always pass `--text`. It adds a text box, plus a button for sending typed
  text as its own instruction: "Do this instead" when there are options,
  "Send" when there are none. Options are buttons, e.g.
  `"Push to GitHub" "Add tests" "That's all"`. Keep each label to a few words.
  With no options, the ask is a plain open question.
- Follow the runtime-specific delivery rule above. Never launch a wait and
  assume Codex will be re-invoked when it exits.
- On exit 0, stdout is JSON: `option` is the button tapped and `text` is what
  they typed. `option` is `"message"` when they sent their own instruction
  instead of picking one; follow `text` then. Otherwise `text` is an optional
  note on their choice. Treat either as the user's instruction, the same as a
  terminal message.
- Exit 4 means the notification couldn't be sent, so nobody will answer. Tell
  the user in the terminal.
- The user may answer from the phone or from the inbox page; the output is
  the same either way.
- Exit 5 means nothing was sent, because the user has messages queued for
  you. Run `dawg inbox -T <id>`, act on them, and ask again only if the
  question still stands.
- Never chain `dawg inbox` and `dawg ask` in one background command: it marks
  the messages read, but you don't see them until the ask is answered.
- Exit 3 means it expired unanswered. Send at most one follow-up, then stop
  and wait for the terminal.
- `-e` is the expiry in seconds. Use longer (e.g. `14400`) if the user said
  they'll be gone a while.

## Send a file

When the user wants a document, image, recording or other file, attach it
with `-f`. It shows in the thread, so don't email it unless they ask for
email:

```bash
dawg ask -T <id> -t "<project>" -g claude --text -w --json -e 3600 -f /path/report.pdf "Report's ready. Anything to change?" "Looks good"
```

- Repeat `-f` for several files. In non-interactive mode, `dawg -T <id> -f
  FILE "message"` works the same way.
- PDF, Markdown, text, HTML, images, audio and video open on the phone.
  Anything else, Word and Excel included, is a download, so prefer PDF or
  Markdown for something to read.
- Send audio as MP3 or M4A, and video as MP4. Other formats may not play on
  an iPhone.
- HTML must be one self-contained file.
- dawg keeps its own copy, so send the file again if you change it. Copies are
  deleted with the thread after about 30 days without activity.
- The file never reaches the push server, but the message text does. Keep
  private details out of the message.

## Several questions at once

When you have more than one question, send them all in one ask, never
several asks. The page shows them one at a time, with Back, then a review
step before they submit:

```bash
dawg ask -T <id> -t "<project>" -g claude --text -w --json -e 3600 --questions - <<'EOF'
[{"message": "Which database?", "options": ["Postgres", "SQLite"]},
 {"message": "Add auth now?", "options": ["Yes", "Later"]},
 {"message": "Anything else?"}]
EOF
```

`--json` then prints `{"answers": [...], "answered_at": ...}` with one
`{"question", "option", "text", "result"}` per question, in order. Read each
the same way as a single answer.

## Send a message without a reply (non-interactive only)

```bash
dawg -T <id> -t "<project>" -g claude "Tests pass, PR branch pushed"
```

Add `-l timeSensitive` only when it needs attention right now.

## Rules

- Short messages, question first, context after. Lock screens truncate, but
  the reply page shows the full text.
- One outstanding `ask` or `inbox -w` at a time.
- `message` is reserved and can't be an option.
- Never use an option name that matches a key in `~/.config/dawg/actions.toml`
  (`ping`, `uptime`, `disk`, `memory`, ...): tapping it runs that command.
- Never send secrets, tokens, or large code dumps. Notifications pass through
  a third-party push server.
- Stopping a `dawg ask -w` closes its question. Anything the user sends after
  that queues for `dawg inbox`.
