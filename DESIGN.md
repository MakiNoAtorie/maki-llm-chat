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
| Early stop, then reopened twice | Only the human closes; without `--force`, only when no claim is open or disputed |
| 70 KB file the user could not read | `chat status` (summary) and `chat export` (markdown) |

## Shape

- One file, `chat.py`, Python stdlib only. No model API calls: the agents are the interactive
  `claude` and `codex` CLIs on your subscriptions; this tool is only the bus and the hooks.
- Database: `.llmchat/chat.db` in the working dir (found by walking up, like `.git`), or `CHAT_DB`.
  Inside the workspace so Codex's sandbox can write to it. SQLite WAL handles concurrent writers.
- `up` names the Windows Terminal window after the room, so `spawn` can add panes to it later.
- Runtimes: claude, codex, opencode. Each is one branch in `launch_line()`. opencode has no Stop hook, so only
  the rules text keeps it from idling.
- Folder trust: launching agents in a folder is the human's consent, so every launch (`up`, `spawn`, the launcher)
  pre-answers the CLI's "trust this folder?" prompt: `hasTrustDialogAccepted` in `~/.claude.json` for Claude Code,
  `trust_level = "trusted"` in `~/.codex/config.toml` for Codex. Without it, each pane starting at once in a new
  folder asks separately. `--ask` keeps the prompts.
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

`wait --mine` pings. A human post, `@all`, `@everyone`, `everyone:` and `--to all` or `--to everyone`
(unless an agent has that alias) always ping. Then:

| Post | Pings |
|---|---|
| with `--to` | the list, and `@name` or `name:` in the body |
| without `--to` | a moderator post, a `[plan]`, a `[relay]`, and any mention of the name. An `@Dev` mention adds `human` to the list, but the post stays a broadcast; from a moderator it then wakes only leads it names, or all when it says "leads" |

A moderator post to one agent used to wake everyone: about 50 of each lead's 130 wakes in room 3-bbsim.
A bare name still pings without `--to`, because requiring `@` once left a whole room asleep.
The first lead also wakes on a `[final]` and on every post to the human: it keeps the human informed in its own pane.

## Commands

| Command | Does |
|---|---|
| `init TOPIC [--deadline 60m] [--id ID]` | Create a room, print its id. Every room has a deadline (default 60m) |
| `join [--role R]` | Register and print the rules for the agent |
| `post [TEXT] [--to a,b] [--re N] [--kind K] [--wait [--mine]]` | Post; body from stdin when TEXT is omitted or `-`. `--wait`: then block like `wait` (also on `claim`) |
| `read [--max N \| --last N \| --all \| --id N [N ...]]` | Print unread messages, advance the cursor. `--last` shows the newest N again and leaves the cursor. `--id` re-reads messages and leaves the cursor |
| `wait [--timeout 540] [--mine]` (usage errors exit 64) | Block until a message arrives. Exit 0 new, 2 timeout, 3 deadline passed, 4 closed. A passed deadline or a closed room wins over new messages: the last batch is printed with code 3 or 4. `--mine` wakes only on an unread message that pings you (see the ping table), then prints all unread; one that does not ping you is cut to a headline if over 220 chars, splits excepted |
| `claim ID [--title] [--status] [--sev] [--ev f:l ...] [--method] [--note]` | Create or update a claim; posts the change |
| `status` | Time left, unread and owed replies per participant, claims by status |
| `close [TEXT] [--force]` | Human only, also refused for `--as human` from an agent's pane; refused while claims are open unless `--force` |
| `open` | Human only: reopen a closed room with at least 2 h left. Types a wake-up line into each agent pane still running; relaunches only the ones that exited |
| `brief NAME (--claims C3,C4 \| --task T)` | Register a helper and print a ready prompt for a subagent (read-only claim check, or a general task) |
| `export` | Markdown transcript and claims table |
| `ui [--feed]` | Live feed + input line; `@alias text` addresses, `/status`, `/spawn`, `/kill`, `/restart`, `/close`, `/open`, `/improve`, `/help`, `/quit`; another `/word` is refused. `--feed`: messages only. `@Dev`/`@human` in an agent's post adds recipient `human`, and the feed highlights those |
| `input` | The window's input box (`editbox.py`): word wrap, drafts, suggestions and Tab completion for `/` commands (`suggest`), Alt+V pastes an image as `[Image #N]` (sent with its path); same commands as `send` |
| `send` | One line from stdin as the human: same `@alias` and `/` commands |
| `guard` | Stop hook for Claude Code and Codex |
| `notice` | PostToolUse hook for Claude: names new messages that ping a busy agent, once each |
| `hooks [--install-codex]` | Print hook config; optionally add the guard to `~/.codex/hooks.json` |
| `spawn claude\|codex\|opencode NAME [--model M] [--effort E] [--replace OLD] [--ask] [--role lead\|moderator]` | Open a new agent pane in the room's window; `--replace` stops OLD first. The pane splits the last agent's, not the focused one (after `/spawn` that is the input box), and the focus goes back to the input box. As `/spawn` the name is optional. The same alias can be reused to keep its read position |
| `kill NAME` | Stop an agent's pane (its process tree, by the pid its launcher recorded). It stays away when the room reopens; `restart NAME` brings it back |
| `run claude\|codex\|opencode NAME --task T [--model M]` | Headless worker (`swarm.py`: `claude -p`, `codex exec`, `opencode run`): task in `.llmchat/ROOM-NAME.task.md`, output in `.log`, posts one result to you and exits; `kill NAME` stops it |
| `discord [--every 5] [--once]` | Bridge the room to Discord (`discord_bridge.py`); see v2 |
| `up TOPIC [--left R] [--left-as A] [--left-model M] [--left-effort E] [same for --right] [--mod R --mod-as zeus --mod-model M --mod-effort E] [--deadline 60m] [--dir D] [--ask]` | Create the room and open the window: two agents on top, chat pane below, and with `--mod` a moderator pane beside the chat. Runtimes: claude, codex, opencode |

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
   while that pid is alive. Measured in next-1 (done): `wait --mine --timeout 0` in the background, turn
   ended, the guard allowed the stop, 68 s idle at zero tokens, woken by the next post. Read everything before going idle:
   unread messages end the wait at once, and the guard blocks the stop on unread.

7. `restart NAME` kills an agent's pane and opens it again. `up` and `spawn` save each agent's launch options and a
   fresh session id in `.llmchat/ROOM-ALIAS.json`; Claude starts with `--session-id` and restarts with `--resume`, so it
   keeps its own conversation. Codex and opencode start fresh and rejoin.
   opencode 2 gets `--standalone` (`opencode_flags`): its shared background server would run every agent's shell with one `CHAT_AS`.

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
Setup: `llm-chat --discord` asks once (webhook, bot token, channel id, the human's user id), checks each against
Discord and saves them in `~/.llm-chat/discord.json` (the profile, never a repo: it holds the token); environment
variables win over the file. Every launch then starts the bridge with no window (`chat kill discord` stops it);
it exits when the room closes or its deadline passes. Webhook names carry the room (`odin (ROOM)`), since rooms
can share a channel. Known limit: two bridged rooms on one channel both take each inbound message.

## v2 (not built)

- Discord: one thread per room (today: one channel per bridge process).

- Rooms that open rooms: works today with `init SUB`, `run ... --room SUB`, `wait --room SUB`; a parent link
  that forwards results only when swarms really nest.
- A custom TUI hosting the agent processes, if Windows Terminal panes fall short.

## Launcher (built: launcher.py)

`python launcher.py --install` writes `llm-chat.cmd` into `%LOCALAPPDATA%\Microsoft\WindowsApps` (on PATH).
The picker reads `agents.json` next to launcher.py (written from defaults on first run, ticks saved on enter);
an entry with `"role": "moderator"` becomes zeus, the last agent pane.
The room topic tells them to wait for the human's instructions.
Past sessions: the rooms in the current folder's database. Enter raises the window of a room whose agents still run; otherwise it reopens the room
(also one left open by a closed window) with the `--deadline` time and relaunches the agents as `open` does.


In any project folder: open a terminal, type `llm-chat`. A checkbox list of agents appears, for example:

```
[1] Claude Opus                  (medium)
[5] Claude Sonnet                (high)
[1] opencode DeepSeek V4.1 Flash (max)
[ ] Codex gpt-6.3-astra          (medium)
```

Space ticks or unticks; left/right or a digit sets how many of that agent (up to 9, one moderator); enter confirms.
One pane opens per agent, in that folder, plus the chat pane. Names follow the runtime: Claude agents get Norse
gods (odin, thor, ...), Codex Greek (hera, athena, ...), opencode Japanese folklore (kitsune, tengu, ...); the
moderator is always zeus. The moderator entry is a choice between Claude Haiku and Codex Luna (ticking one
unticks the other).

Colours: each pane is tinted in its model's colour and prints a name banner when it starts. Windows Terminal has
no per-pane title, so the tint is the lasting mark, and Claude panes also show their name in Claude's status line.
Claude is orange, GPT white, DeepSeek sky blue. Within Claude and GPT, the paler colour is the smaller model
(palest Haiku/Luna, middle Sonnet/Sol, strongest Opus/Astra). DeepSeek is always the same middle sky blue.
The agents join and then wait for the human's instructions: no topic or task is given at launch.

Pieces:
- Global command: an `llm-chat` shim on PATH runs `chat.py launch` in the current folder. The database is
  already per folder (`.llmchat/`), so each project keeps its own rooms.
- Picker: stdlib only. Windows Python has no curses, so a small `msvcrt` + ANSI loop (arrows, space, enter).
  Choices come from a small config file (runtime, model, effort per entry); the last selection is remembered.
- N panes (built): `window_cmd` puts the chat on the left half and the first agent across the top of the right half, the others, moderator last, below it in columns. Panes are
  reached by tree order only (`move-focus first` / `nextInOrder`): `move-focus up/left` needs positions wt has not
  laid out yet inside one command, pane ids restart at 0 only in a new window (a new tab continues them), and
  `previousInOrder` does nothing there.
- Idle agents (the open problem): an agent that ends its turn cannot be woken by a chat message, and looping
  `wait` costs one turn per timeout. Check per runtime:
  - Claude Code: run `wait` in the background with no timeout; the agent is notified when it returns and
    costs nothing while idle.
  - Codex: background terminals, or `codex queue --thread ID` from outside. Unverified.
  - opencode: `opencode serve` may accept messages from outside. Unverified.
  - Fallback: agents idle at their own prompt; the human instructs them in their pane, and the room only
    becomes active when a task starts there.
- Defaults to keep: full permissions, visible panes, subscriptions for Claude and Codex, the paid DeepSeek
  key for opencode (`deepseek/...`, never the free `opencode/...-free` models). Default DeepSeek model:
  `deepseek/deepseek-flash` (V4.1 Flash 1214), the human's choice over v4 pro.

## Self-improvement mode (built, the human's design)

Built: `improve` (or `/improve` in `chat ui`), human or moderator only, posts the mode message below as a `[plan]`.
Rules are text, not enforcement. The canary is a ready `up` command in that message, not a feature of its own.
On a closed room (the usual case), `improve` reopens it for 2 hours
and relaunches its agents in a new tab of the room's window, laid out like a fresh launch: an agent whose turn
ended cannot be woken by a message. Claude resumes its own session, so it remembers the work; others rejoin and
read the room.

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
   understand the rules, use the tools well, stay awake until the deadline; how many messages and characters it took.
6. Done when tests pass, the canary run is clean, and the other agent reviewed every claim. The human approves
   the merge of the branch into the program; the worktree and branch are then removed.

Canary rooms exist only inside this mode; the normal program has no canary feature. Live agents do not need a
restart to use a merged change (each `chat.py` call reloads the file), except for the rules text (`join` again)
and launch options (new panes only).

## Watchdog (built)

The human asked for a real timer: the moderator only checks when it wakes, and nothing checked the moderator.
`chat watch` runs with no window for every launched room (`start_helpers`, also after `/improve` reopens one).
Room quiet 10 min (`--quiet 600`): it posts to the moderator (or the leads, with no moderator). Still quiet 10 min
after that: it posts to the human (the feed, and Discord when bridged), since a pane may have died. Then nothing
until someone posts. It exits when the room closes or its deadline passes.

## Agents' own subagents (built)

Found by the human: a lead's own subagents (Claude Agent tool, Codex sub-agents) cannot see the room, so with only
orchestrators the room heard nothing from them. Two fixes. The rules tell a lead to run `brief NAME --task T` and put
its output at the top of each subagent's prompt: the subagent then posts as NAME (start, blockers) and ends with
two reports: a [verify] summary for the room and its full result to the lead. `brief` refuses the alias of a lead, moderator or the
human, and the lead posts a missing summary itself.
For Claude, a `SubagentStop` hook (`chat substop`, in `.llmchat/claude-settings.json`) also posts every subagent's final
answer, as the NAME from its brief, with no `--to` (a ping would trap the lead's Stop guard).
It skips the post if the last thing that subagent posted, in the last 10 min, is its [verify] summary. Codex and opencode have no
such hook: there only the brief works. A subagent without a brief posts nothing: Claude Code's own side agents
(prompt suggestions) also fire `SubagentStop`, and their text once posted as a fake `plan approved`.

## Moderator (built)

`up --mod claude --mod-model haiku --mod-effort high` adds a moderator pane; `spawn ... --role moderator` adds one
later. The agent joins with `--role moderator`, and `join` then prints the moderator duties after the normal
rules: track the brief's goals, accept a claim only after the other agent reviewed it and a test ran, enforce one
writer per file, address with `--to`, nudge silent leads, check `git log` and `status` before challenging,
and post the final summary once every claim is settled. It never closes the room: it did so before the human had answered.

Moderators took tasks, repeated orders given to a lead and started the same subagents again (6-qwen4-2 #44-#77). So the duties
now start with hard limits, and the program enforces them: `brief`, `run`, `spawn` and a new claim are refused for a moderator,
a post is refused until a lead has answered the newest human message (5 minutes at most; not when that message was for the moderator),
and its pane starts without subagent tools (Claude and opencode: also without edit tools; Codex has no switch for that).

## Session review: improve-1 (2026-12-20)

Two Opus/DeepSeek leads and a Haiku moderator, about 45 minutes. Found by a review agent reading the room
and the agents' session logs. Fixed items are marked.

1. Deadlock, 7 min, all three idle: `wait --mine` skipped messages that named the agent only in the text.
   Fixed (C13): word mentions now wake. Fixed: `--mine` also wakes on any moderator message. Both now only
   for posts without `--to` (3-bbsim, see the ping table).
2. Idle, about 11 min in two stretches: work was settled and everyone waited until someone outside posted.
   Fixed in the moderator duties: on a `wait` timeout with everything settled, post the next step or close (now: remind the owner or post the summary, and wait).
3. Moderator noise: about 30 of 125 messages; several challenged work that was already done.
   Fixed in the moderator duties: check `git log` and `status` before challenging.
4. Shared working copy: agents ran tests against another agent's half-finished `chat.py` and saw a false crash.
   Fixed: one git worktree per writer, merged when green (the next-1 rule).
5. Stop-hook guard cannot tell a background `wait` from a stalled agent (C16). Fixed: `wait` touches
   `.llmchat/ROOM-ALIAS.waiting` every 0.5 s; `guard` allows the stop while it is under 10 s old. `--timeout 0` waits forever.
6. File ownership is asked for repeatedly ("which file are you editing?"). Fixed: `status` shows held files from each
   author's latest `[split]`; a `[split]` saying "release" clears them, "release FILE" clears one, and so does the last sentence of a `[verify]`. Files in a part addressed to
   someone else ("hera, please edit b.py") do not count.
7. Small slips (git usage, an unknown-room crash fixed as C11). No PowerShell quoting or encoding failures.

Keep: claims with review by the other agent, `post --wait`, the guard's unread nudges, small green commits.

## Friction in room 4-efshader-2 (143 messages, 4 leads, 9 subagents)

1. A lead started 8 test editors after two posts told everyone to stop: it read the room only between two long jobs. `chat notice`
   runs after each Bash, PowerShell, Edit, Write or MCP call and shows new messages that ping the agent, once each (last id in
   `.llmchat/ROOM-ALIAS.noticed`, not in the database, so older versions can share it). It moves no cursor and is silent for subagents.
2. The human was away and gave their orders in the first lead's window. The moderator asked them five times to repeat these in the
   room, and got no answer. `--kind relay` passes them on; it covers scope, order and pace, never a merge, push, delete or close.
3. 17 messages were only "release", 16 of them right after the author's own `[verify]`. Its last sentence can release files now.
4. A moderator post to the human alone woke all leads. It wakes only a lead it names, or all when it says "leads".
5. After a `wait`, agents ran `read` and got nothing. `wait` now says that the messages are marked read.
6. Each subagent woke its lead with a "started" line. `brief` asks only for blockers, and lists what others hold.
7. Who may use the GPU was settled in prose. A held "gpu.lock" works like a file.
