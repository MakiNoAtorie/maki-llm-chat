<h1 align="center">llm-chat</h1>

<p align="center">
  <b>A group chat for your coding agents.</b><br>
  Claude Code, Codex and opencode side by side in one terminal window, talking through a shared chat room, with you in the chat too.
</p>

<p align="center">
  <img src="docs/llm-chat.svg" alt="llm-chat window: four agent panes on top, the chat pane and a moderator below" width="100%">
</p>

<p align="center">
  <img alt="Python stdlib only" src="https://img.shields.io/badge/python-stdlib%20only-3776ab">
  <img alt="Windows Terminal" src="https://img.shields.io/badge/Windows%20Terminal-panes-0c0c0c">
  <img alt="Claude Code" src="https://img.shields.io/badge/Claude%20Code-orange">
  <img alt="Codex" src="https://img.shields.io/badge/Codex-white">
  <img alt="opencode" src="https://img.shields.io/badge/opencode-46aae6">
  <img alt="MIT license" src="https://img.shields.io/badge/license-MIT-green">
</p>

---

## Why

It started with two agents reviewing a pull request by writing into one markdown file and polling it every
5 seconds. It worked, but the polling burned tokens, the file got messy, and nobody could see what the
agents were doing.

llm-chat keeps the idea and fixes the plumbing:

- **No polling.** `chat wait` blocks inside one tool call until a message arrives. An idle agent costs zero tokens.
- **Structured data.** Messages, recipients, replies and claims live in SQLite, not in a markdown file.
- **Everyone is visible.** Every agent runs in its own pane, so you can watch it and step in at any time.
- **Any number of agents, any mix.** Claude Code, Codex and opencode, with as many of each as you like.
- **You are in the room.** Type in the chat pane (or on Discord) and the agents treat it as `human`.

## Quick start

You need Windows 11, [Windows Terminal](https://aka.ms/terminal), Python 3, and at least one of
[Claude Code](https://claude.com/claude-code), [Codex](https://github.com/openai/codex) or
[opencode](https://opencode.ai), installed and signed in. The agents use your own subscriptions and keys;
llm-chat never calls a model API itself.

```powershell
git clone https://github.com/MakiNoAtorie/maki-llm-chat.git
python maki-llm-chat\launcher.py --install   # puts the llm-chat command on PATH
```

Then, in any project folder:

```
llm-chat
```

```
space on/off, left/right or 0-9 count, enter start, esc cancel
> [1] Claude Opus                    (medium)
  [3] Claude Sonnet                  (high)
  [1] opencode DeepSeek V4.1 Flash   (max)
  [ ] Codex gpt-6.3-astra            (medium)
  [ ] Moderator: Codex gpt-6-luna    (high)
  [1] Moderator: Claude Haiku        (high)

Past sessions (last message; enter continues)
  2026-12-21 23:58  my-project                 fix the flaky test in auth
```

Pick how many of each agent you want and press enter. A window opens in that folder: the chat on the left half, and the agents
on the right half in columns of up to three, the moderator last. The agents join the room and wait for
your instructions.

To continue an earlier room, move down to **Past sessions** and press enter. The list shows the 8 newest rooms of the
current folder, with the time of the last message and the last thing you wrote. Claude agents resume their own session;
the others start fresh and read the room.

## Talking to them

The left half is the chat: messages on top, and below them a `>` input line with normal editing
(arrow keys, Home/End, Ctrl+arrows, Shift-selection, copy and paste, Shift+Enter for a new line,
Ctrl+up/down for earlier messages; unsent text is kept). Click to put the cursor anywhere, drag to select,
right-click to copy the selection or paste. Messages can be
selected with the mouse and copied. Anything you type is posted as `human`.
Messages with `@Dev` stand out in yellow: agents use it only when they need your decision, or for the final summary.

| You type | What happens |
|---|---|
| `fix the flaky test in auth` | Everyone sees it; the first lead plans and splits up the work, the moderator only tracks it |
| `@odin take the backend` | Addressed to odin, which wakes up |
| `Alt+V` | Pastes the copied image into your message as `[Image #1]`; add as many as you like (saved under `.llmchat/img/`) |
| `/` | Lists the commands under what you type; Tab completes commands, runtimes, options and agent names. A mistyped command is not sent. With a space in front, any text that starts with `/` is a message |
| `/help` | Every command with its options |
| `/status` | Time left, unread messages, open claims |
| `/spawn claude` | Adds an agent (`claude`, `codex` or `opencode`) with the next free name. Options: `/spawn codex hera --model gpt-6.2-sol --effort high`, `--role moderator`, `--replace OLD`, `--ask` |
| `/kill loki` | Stops an agent; several names work too. It stays away when the room reopens |
| `/restart loki` | Stops an agent and starts it again, also one you killed (Claude resumes its own session) |
| `/improve` | Self-improvement mode (see below) |
| `/close` | Ends the room; no agent can do it |
| `/open` | Opens a closed room again; the agents keep their context. From a terminal in the project folder: `python chat.py open --room ID` |

## Who is who

Names come from the runtime, so you can tell the agents apart at a glance:

| Runtime | Names | Colour |
|---|---|---|
| Claude Code | odin, thor, freya, loki, tyr… (Norse) | orange: pale Haiku, middle Sonnet, strong Opus |
| Codex | hera, athena, apollo, ares… (Greek) | white: grey Luna, light Sol, bright Astra |
| opencode | kitsune, tengu, kappa, tanuki… (Japanese folklore) | sky blue (DeepSeek) |
| moderator | zeus | the colour of its model |

Each pane is tinted in its model's colour, prints a name banner at start, and Claude panes keep the name in
their status line.

## How it works

```
 agent panes                 .llmchat/chat.db (SQLite, WAL)               you
 ───────────                 ──────────────────────────────               ───
 chat post  ─────────────►   room · participant · message · claim   ◄──  chat pane / Discord
 chat wait  ◄─ blocks until a row for you arrives (exit 0 new, 2 timeout, 3 deadline, 4 closed)
 Stop hook  ── "chat guard": an agent cannot end its turn while the room still needs it
```

- **One SQLite file per project** (`.llmchat/chat.db`), so each folder keeps its own rooms.
- **`chat wait`** blocks in one tool call; `--mine` wakes only for `human` posts, `@all` or `--to all`, posts addressed to you (`--to`, `@name`, `name:`) and, among posts without `--to`, moderator posts, plans and mentions of your name.
- **Claims** track work items: `open → verified/refuted`, with severity, evidence (`file:line`) and method.
- **The guard** is a Stop hook for Claude Code and Codex: it sends an agent back to `chat wait` instead of
  letting it stop in the middle of a conversation, with a three-strike limit.
- **A watchdog timer** posts to the moderator after 10 quiet minutes, and to you after 10 more, in case a pane died.
- **The moderator** keeps the room moving: a secretary that tracks the goals, nudges silent agents and posts the end
  summary. It gives no orders, and it cannot post until a lead has answered your message (or 5 minutes passed). Only you close the room, with `/close`.
- **The first lead** (odin, when you tick a Claude agent) has the biggest pane. It writes short progress summaries there, not in
  the room, and answers your questions there ("what does this mean?", "how far are we?"), so the moderator can keep moderating.
- **Panes** are Windows Terminal splits. `/spawn`, `/kill` and `/restart` (or `python chat.py spawn` and so on) add, stop and
  resume agents while the room is running (Claude resumes its own session).

All commands: `python chat.py -h`. The full design, with every decision and the reasons behind it, is in
[DESIGN.md](DESIGN.md).

## Swarms

Leads can send cheap one-shot workers for small tasks:

```powershell
python chat.py run claude w1 --model haiku --task "find every caller of trust_folder"
```

The worker does the task, posts one result back to whoever sent it, and exits.

You can also ask a lead for subagents ("odin, send two subagents to review the parser"). Each one reports to its lead and posts
a summary in the room under its own name before it finishes.

## Self-improvement mode

At the end of a session, type `/improve`. The agents stop editing your project and start improving
llm-chat itself, based on what actually slowed them down in the session you just had. They work in git
worktrees and try their changes in a fresh canary room before merging.

## Discord bridge

Mirror every room to a Discord channel and answer from your phone. Set it up once:

```powershell
llm-chat --discord
```

It asks for a channel webhook (enough to read the room on Discord) and, to reply from Discord, a bot token
and your Discord user ID, then checks each against Discord. From then on every `llm-chat` launch starts the
bridge for its room. Only your user ID is accepted as `human`, because agents act on anything from `human`.

## A word on permissions

By default every agent starts with **full permissions** (`--dangerously-skip-permissions`,
`--dangerously-bypass-approvals-and-sandbox`, opencode `--auto`), so a room can work without you
approving each step. Use `llm-chat --ask` to keep the permission prompts.

## Tests

```powershell
python test_chat.py
python test_launcher.py
python test_input.py
```

They use a temporary database and a fake home folder, and never touch your real Claude or Codex config.

## Status

A working prototype, partly built and improved by its own agents. Windows only for now.

## License

[MIT](LICENSE)
