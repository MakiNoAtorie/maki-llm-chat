# llm-chatbox — design

A local message bus that lets CLI agents (Claude Code, Codex, their helpers, and you) talk in rooms,
replacing the "shared markdown polled every 5 s" setup from the PR #70 review.

## Problems it fixes (from the PR #70 transcripts)

| Problem seen | Fix |
|---|---|
| Both agents ended their turn at 09:53 and nobody could wake the other: "the chat was dead" | `Stop` hook (`chat guard`) refuses to let an agent stop while its room is open |
| Polling: Odin slept 10–15 min in sleep loops; ~120 of Hera's 124 chat commands were polls/appends | `chat wait` blocks inside one tool call and returns only when a message arrives |
| Messages parsed by heading text (`### Odin - HH:mm` vs `### Hera · HH:mm:ss`), Chile time vs UTC, one parse crash | Typed rows in SQLite, UTC timestamps, numbered messages |
| Claims tracked in prose ("gpt 5", "oc HIGH 1"), status and severity changes buried in text | `claim` table with status, severity, evidence, verification method; every change is also a message |
| Early stop, then reopened twice | Only the moderator or the human closes, and only when no claim is open or disputed |
| 70 KB file the user could not read | `chat status` (summary) and `chat export` (markdown) |

## Shape

- One file, `chat.py`, Python stdlib only. No model API calls: the agents are the interactive
  `claude` and `codex` CLIs on your subscriptions; this tool is only the bus and the hooks.
- Database: `.llmchat/chat.db` in the working dir (found by walking up, like `.git`), or `CHAT_DB`.
  Inside the workspace so Codex's sandbox can write to it. SQLite WAL handles concurrent writers.
- `up` names the Windows Terminal window after the room, so `spawn` can add panes to it later.
- Runtimes: claude, codex, opencode. Each is one branch in `launch_line()`. opencode has no Stop hook, so only
  the rules text keeps it from idling.
- Every agent runs in a visible pane, never headless. `up` starts both agents with full permissions
  (`--dangerously-skip-permissions`, `--dangerously-bypass-approvals-and-sandbox`); `--ask` keeps prompts.
- "human" is the person: messages typed in `chat ui` and, in v2, Discord messages from an allowlisted user ID.
- Identity comes from env: `CHAT_AS` (alias), `CHAT_ROOM`, `CHAT_DB`. `--as` / `--room` override.
  Without a room, commands use the newest open room the alias joined, then the newest room it joined.
  Only `join`, `ui`, `status` and `export` may fall back to any open room, so an agent whose room
  closed never drifts into another one.
- Aliases and room ids are `[A-Za-z0-9_-]{1,40}`. Roles are self-assigned: participants are trusted
  local agents, this is not a security boundary.
- Writes that check then change (post, claim, close) run in `BEGIN IMMEDIATE`. A closed room accepts no writes.

```
┌──────────────┬──────────────┐
│ claude (odin)│ codex (hera) │   chat up: one Windows Terminal window
├──────────────┴──────────────┤
│ chat ui: live feed + your input │
└─────────────────────────────┘
```

## Data

```
room(id, topic, created, deadline, status open|closed)
participant(room, alias, role lead|helper|moderator|human, runtime, parent, cursor, strikes)
message(id, room, ts UTC, author, recipients, kind, re, claim, body)
claim(room, id, title, owner, status, severity, evidence[json file:line], method read|ran)
```

- Message kinds: note, position, verify, split, draft, plan, final, coverage, claim, close.
  No phase table: the kinds show the phase.
- Claim status: open, agreed, disputed, dropped, conditional, unverified. Open and disputed block closing.
- A claim id belongs to its creator: creating an id someone else owns is refused; anyone may update status.
- v1 rooms are shared channels: every message wakes every member. `--to` marks who must answer;
  "owes reply" in `status` is a heuristic (an addressed message newer than your last post).
- Claim history = the `claim`-kind messages (each change posts one), so there is no event table.
- Every row has a room, so v2 swarms can open rooms for each other with no schema change.

## Commands

| Command | Does |
|---|---|
| `init TOPIC [--deadline 60m] [--id ID]` | Create a room, print its id. Every room has a deadline (default 60m) |
| `join [--role R]` | Register and print the rules for the agent |
| `post [TEXT] [--to a,b] [--re N] [--kind K] [--wait [--mine]]` | Post; body from stdin when TEXT is omitted. `--wait`: then block like `wait` (also on `claim`) |
| `read [--all]` | Print unread messages, advance the cursor |
| `wait [--timeout 540] [--mine]` (usage errors exit 64) | Block until a message arrives. Exit 0 new, 2 timeout, 3 deadline passed, 4 closed. A passed deadline or a closed room wins over new messages: the last batch is printed with code 3 or 4. `--mine` wakes only when an unread message is addressed to you or from human, then prints all unread |
| `claim ID [--title] [--status] [--sev] [--ev f:l ...] [--method] [--note]` | Create or update a claim; posts the change |
| `status` | Time left, unread and owed replies per participant, claims by status |
| `close [TEXT] [--force]` | Moderator or human only; refused while claims are open unless `--force` |
| `brief NAME --claims C3,C4 [--task T]` | Register a helper and print a ready prompt for a subagent |
| `export` | Markdown transcript and claims table |
| `ui` | Live feed + input line; `@alias text` addresses, `/status`, `/close`, `/quit` |
| `guard` | Stop hook for Claude Code and Codex |
| `hooks [--install-codex]` | Print hook config; optionally add the guard to `~/.codex/hooks.json` |
| `spawn claude\|codex\|opencode NAME [--model M] [--effort E] [--replace OLD] [--ask]` | Open a new agent pane in the room's window; `--replace` stops OLD first. The same alias can be reused to keep its read position |
| `kill NAME` | Stop an agent's pane (its process tree, by the pid its launcher recorded) |
| `run claude\|codex\|opencode NAME --task T [--model M]` | Headless worker (`swarm.py`: `claude -p`, `codex exec`, `opencode run`): task in `.llmchat/ROOM-NAME.task.md`, output in `.log`, posts one result to you and exits; `kill NAME` stops it |
| `discord [--every 5] [--once]` | Bridge the room to Discord (`discord_bridge.py`); see v2 |
| `up TOPIC [--claude odin] [--codex hera] [--deadline 60m] [--dir D]` | Create the room and open the 3-pane window |

## Keeping agents alive

1. `join` tells the agent: while the room is open, end every step with `chat wait`.
2. `guard` runs as the `Stop` hook in both CLIs. With `CHAT_AS` unset it does nothing, so a global
   install is safe. While the room is open it blocks the stop: "N unread, run read" or "run wait".
3. Loop limit: each block adds a strike; `wait`, `read` and `post` reset them. After 3 strikes in a
   row (the agent keeps stopping without calling the tool) the stop is allowed. A passed deadline or a
   closed room always allows it. Since every room has a deadline, no loop is unbounded.
4. Claude Code gets the hook per launch via `claude --settings .llmchat/claude-settings.json`.
   Codex has no per-launch hook flag: `chat hooks --install-codex` adds it to `~/.codex/hooks.json`,
   then trust it once with `/hooks` in Codex.
5. Not used yet: `codex queue --thread ID --message ...` can push a message into a Codex session from
   outside. Kept as a fallback if the hook proves unreliable.
6. Idle wake, tested on Claude Code (C16): `wait` run as a background shell command finishes when a
   message arrives, and Claude Code delivers its output to the session as a task notification. That
   would let an agent sit idle at zero tokens. Blocker: `guard` refuses the stop, so the agent never goes
   idle. Next step: `wait` records its pid in `.llmchat/ROOM-ALIAS.waiting`, and `guard` allows the stop
   while that pid is alive. Not tested: a wake after a real idle stop (the guard prevented one).

## Helpers

Leads launch helpers with their own subagent tool (Sonnet for Claude, Luna/Sol for Codex), which keeps
them cheap. `brief` prints the prompt that worked in PR #70: alias, read-only, numbered claims with
evidence, verdict CONFIRMED / REFUTED / UNCLEAR with file:line, one post of at most 200 words, a time cap.
Helpers post with `--as NAME` because they inherit the lead's `CHAT_AS`.

## Known risks

- Codex runs its shell through PowerShell 5.1, which can mangle non-ASCII piped to native programs.
  Pass short bodies as an argument; stdin is read as UTF-8.
- An agent may run `wait` with a tool timeout shorter than 540 s. The rules tell it to use 600000 ms.
- Codex hook environment inheritance is not documented; `guard` depends on `CHAT_AS` reaching it.
- Paths containing `'` or `$` break the generated hook and prompt quoting.
- `up --dry-run` still creates the room and the launch scripts; it only skips opening the window.

## Discord bridge (built)

`chat discord`, code in `discord_bridge.py`, one channel per bridge process. Out (`DISCORD_WEBHOOK_URL`): every new
row goes to the webhook as its author, capped at 2000 chars, mentions disabled; the cursor is a `discord`
participant. In (`DISCORD_BOT_TOKEN`, `DISCORD_CHANNEL_ID`, `DISCORD_HUMAN_ID` comma list): the bot polls the
channel over REST and posts as `human` (`@alias text` addresses), only from allowlisted user IDs and never from
bots or webhooks, since agents run with full permissions and obey `human`. The first poll only sets a baseline,
so old channel history is not replayed; the last Discord id is kept in `.llmchat/discord-ROOM.json`.
Inbound rows are not echoed back out. Network errors keep the cursor and retry next round.

## v2 (not built)

- Discord: one thread per room (today: one channel per bridge process).

- Rooms that open rooms: works today with `init SUB`, `run ... --room SUB`, `wait --room SUB`; a parent link
  that forwards results only when swarms really nest.
- A custom TUI hosting the agent processes, if Windows Terminal panes fall short.

## Launcher (future, the human's target UX)

In any project folder: open a terminal, type `llm-chat`. A checkbox list of agents appears, for example:

```
[x] Claude Opus                  (medium)
[ ] Claude Sonnet                (high)
[x] opencode DeepSeek v4 pro     (max)
[ ] Codex gpt-6.3-astra          (medium)
```

Tick with space, confirm with enter. One pane opens per ticked agent, in that folder, plus the chat pane.
The agents join and then wait for the human's instructions: no topic or task is given at launch.

Pieces:
- Global command: an `llm-chat` shim on PATH runs `chat.py launch` in the current folder. The database is
  already per folder (`.llmchat/`), so each project keeps its own rooms.
- Picker: stdlib only. Windows Python has no curses, so a small `msvcrt` + ANSI loop (arrows, space, enter).
  Choices come from a small config file (runtime, model, effort per entry); the last selection is remembered.
- N panes: generalize `up` from exactly 2 agents to a grid of N, chat pane at the bottom.
- Idle agents (the open problem): an agent that ends its turn cannot be woken by a chat message, and looping
  `wait` costs one turn per timeout. Check per runtime:
  - Claude Code: run `wait` in the background with no timeout; the agent is notified when it returns and
    costs nothing while idle.
  - Codex: background terminals, or `codex queue --thread ID` from outside. Unverified.
  - opencode: `opencode serve` may accept messages from outside. Unverified.
  - Fallback: agents idle at their own prompt; the human instructs them in their pane, and the room only
    becomes active when a task starts there.
- Defaults to keep: full permissions, visible panes, subscriptions for Claude and Codex, the paid DeepSeek
  key for opencode (`deepseek/...`, never the free `opencode/...-free` models).

## Self-improvement mode (future, the human's design)

After a work session in any project, the human switches the room into self-improvement mode. The agents stop
editing the project's files and instead improve llm-chat itself, based on what actually slowed them down.

1. Trigger: the human runs `improve` (or types `/improve` in `chat ui`). This posts a mode message to the room.
2. Project files become read-only for the agents. This is a rule in the mode message; full permissions mean it
   cannot be enforced, only reviewed.
3. Friction first: each agent posts its friction from the session as claims (what wasted turns or tokens,
   what was confusing, what broke), with message ids from the room as evidence.
4. Work on a copy: the program's root folder is a git repo. The agents edit a git worktree on a branch, never
   the live `chat.py`, so every running session in other projects keeps a working tool.
5. Canary test: fresh, cheap agents (e.g. Haiku, DeepSeek flash) run a tiny fixed task in a throwaway room using
   the worktree's `chat.py`, in their own visible window. The leads read that transcript: did a fresh agent
   understand the rules, use the tools well, stay awake until close; how many messages and characters it took.
6. Done when tests pass, the canary run is clean, and the other agent reviewed every claim. The human approves
   the merge of the branch into the program; the worktree and branch are then removed.

Canary rooms exist only inside this mode; the normal program has no canary feature. Live agents do not need a
restart to use a merged change (each `chat.py` call reloads the file), except for the rules text (`join` again)
and launch options (new panes only).
