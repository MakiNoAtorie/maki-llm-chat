#!/usr/bin/env python3
"""llm-chatbox: a local message bus for CLI agents. See DESIGN.md."""
import argparse, ctypes, difflib, functools, json, os, re, shutil, signal, sqlite3, subprocess, sys, tempfile, textwrap, threading, time, uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve()
CMD = f"python '{HERE.as_posix()}'"  # single quotes work in both bash and PowerShell
KINDS = ["note", "position", "verify", "split", "draft", "plan", "final", "coverage", "claim", "relay", "close"]
ROLES = ["lead", "helper", "moderator", "human"]
NAMES = {"claude": "odin thor freya loki tyr frigg baldur heimdall njord skadi idun bragi vidar sif".split(),  # Norse
         "codex": "hera athena apollo ares artemis hermes hestia demeter hades poseidon dionysus".split(),  # Greek
         "opencode": "kitsune tengu kappa tanuki oni raijin fujin baku ryujin nue kodama".split()}  # Japanese folklore
HUMAN_NAMES = "Dev"  # how agents address the human, whose alias stays "human"
AT_HUMAN = re.compile(rf"(?<![A-Za-z0-9`])@(?:{HUMAN_NAMES}|human)(?![A-Za-z0-9/`-]|[_.]\w|['’]s)", re.I)
TITLE_MAX = 100
STATUSES = ["open", "agreed", "disputed", "dropped", "conditional", "unverified"]
OPEN = ("open", "disputed")
MAX_STRIKES = 3
RUNTIMES = ["claude", "codex", "opencode"]
EFFORTS = ["low", "medium", "high", "xhigh", "max"]
FILE = re.compile(r"(?<![\w/.\\-])[\w/.\\-]*\w\.(?:[A-Za-z][A-Za-z0-9]{1,9}|[chdmrCHR])(?!\w)")  # one letter: not e.g. or i.e.
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,39}")

SCHEMA = """
create table if not exists room(id text primary key, topic text not null, created text not null,
  deadline text, status text not null default 'open');
create table if not exists participant(room text not null, alias text not null, role text not null,
  runtime text, parent text, cursor integer not null default 0, strikes integer not null default 0,
  primary key(room, alias));
create table if not exists message(id integer primary key, room text not null, ts text not null,
  author text not null, recipients text, kind text not null, re integer, claim text, body text not null);
create table if not exists claim(room text not null, id text not null, title text not null, owner text,
  status text not null, severity text, evidence text not null default '[]', method text,
  primary key(room, id));
"""


def now(): return datetime.now(timezone.utc)
def iso(t): return t.isoformat(timespec="seconds")


def die(msg):
    print(msg, file=sys.stderr)
    sys.exit(1)


def duration(s):
    m = re.fullmatch(r"(\d+)([smh])", s)
    if not m or int(m[1]) == 0: raise argparse.ArgumentTypeError("use e.g. 90s, 30m, 2h")
    return timedelta(**{{"s": "seconds", "m": "minutes", "h": "hours"}[m[2]]: int(m[1])})


def db_path():
    if p := os.environ.get("CHAT_DB"): return Path(p)
    d = Path.cwd()
    for p in (d, *d.parents):
        if (p / ".llmchat").is_dir(): return p / ".llmchat" / "chat.db"
    return d / ".llmchat" / "chat.db"


def connect(path=None):
    p = path or db_path()
    if not p.parent.is_dir():
        p.parent.mkdir(parents=True, exist_ok=True)
        (p.parent / ".gitignore").write_text("*\n")
    c = sqlite3.connect(p, timeout=30, isolation_level=None)
    c.row_factory = sqlite3.Row
    c.execute("pragma journal_mode=wal")
    c.executescript(SCHEMA)
    return c


def name(s, what="alias"):
    if not NAME.fullmatch(s or ""): die(f"bad {what} {s!r}: use letters, digits, _ or -")
    return s


def me(a):
    alias = a.as_ or os.environ.get("CHAT_AS")
    if not alias: die("who are you? pass --as NAME or set CHAT_AS")
    return name(alias)


@contextmanager
def tx(c):
    c.execute("begin immediate")  # takes the write lock before reading, so read-check-write is atomic
    try:
        yield
    except BaseException:
        c.execute("rollback")
        raise
    c.execute("commit")


def get_room(c, a, any_open=False):
    rid = a.room or os.environ.get("CHAT_ROOM")
    if rid:
        r = c.execute("select * from room where id=?", (rid,)).fetchone()
        if not r: die(f"no room {rid}")
        return r
    alias = a.as_ or os.environ.get("CHAT_AS")
    joined = "select r.* from room r join participant p on p.room=r.id where p.alias=? {} order by r.created desc, r.rowid desc limit 1"
    r = (c.execute(joined.format("and r.status='open'"), (alias,)).fetchone()
         or any_open and c.execute("select * from room where status='open' order by created desc, rowid desc limit 1").fetchone()
         or c.execute(joined.format(""), (alias,)).fetchone())
    if not r: die("no room: pass --room ID, set CHAT_ROOM, or join one")
    return r


def deadline_passed(r): return bool(r["deadline"]) and now() >= datetime.fromisoformat(r["deadline"])


def ensure(c, rid, alias, role="lead", runtime=None, parent=None):
    c.execute("insert or ignore into participant(room, alias, role, runtime, parent) values(?,?,?,?,?)",
              (rid, alias, role, runtime, parent))


def reset(c, rid, alias): c.execute("update participant set strikes=0 where room=? and alias=?", (rid, alias))


def recipient(c, rid, t):
    """The alias as it is spelled in the room; whoever has the human role is addressed as human."""
    if t.lower() in (HUMAN_NAMES.lower(), "human"): return "human"
    p = c.execute("select alias, role from participant where room=? and lower(alias)=lower(?) order by alias=? desc", (rid, t, t)).fetchone()
    if not p and t.lower() in ("all", "everyone"): return "@all"  # no alias can hold an @
    return t if not p else "human" if p["role"] == "human" else p["alias"]


def spelled(c, rid, s):
    """The alias as the room spells it: 'Odin' and 'odin' share their files on Windows, so they must be one agent."""
    p = c.execute("select alias from participant where room=? and lower(alias)=lower(?) order by alias=? desc", (rid, name(s), s)).fetchone()
    return p["alias"] if p else s


def unknown(c, rid, to):
    here = [p["alias"] for p in c.execute("select alias from participant where room=?", (rid,))]
    lost = [t for t in (to or "").split(",") if t and recipient(c, rid, t) not in (*here, "human", "@all")]
    return f"warning: nobody here is called {', '.join(lost)}, so this wakes nobody by that name. Here: {', '.join(here)}" if lost else ""


def post(c, rid, author, body, kind="note", to=None, re_=None, claim=None):
    if c.execute("select status from room where id=?", (rid,)).fetchone()[0] == "closed": die(f"room {rid} is closed")
    ensure(c, rid, author)
    if to: to = ",".join(dict.fromkeys(recipient(c, rid, t) for t in to.split(",")))
    if author != "human" and AT_HUMAN.search(body) and "human" not in (to or "").split(","): to = f"{to},human" if to else "human"
    cur = c.execute("insert into message(room, ts, author, recipients, kind, re, claim, body) values(?,?,?,?,?,?,?,?)",
                    (rid, iso(now()), author, to, kind, re_, claim, body))
    reset(c, rid, author)
    return cur.lastrowid


BRIEF = 120
TO_ALL = re.compile(r"(?<![\w@])(?:@(?:all|everyone)\b|everyone:)", re.I)


def fmt(m, brief=False):
    t = datetime.fromisoformat(m["ts"]).astimezone().strftime("%H:%M:%S")
    head = f"#{m['id']} {t} {m['author']}"
    if m["recipients"]: head += f" -> {m['recipients']}"
    if m["kind"] != "note": head += f" [{m['kind']}]"
    if m["re"]: head += f" re #{m['re']}"
    body = m["body"]
    if brief and m["kind"] != "split" and len(body) > BRIEF + 100:  # a small cut costs more in read --id than it saves; --mine: messages not addressed to you are headlines only
        body = f"{body[:BRIEF]}... [+{len(body) - BRIEF} chars: read --id {m['id']}]"
    return f"{head}\n{body}\n"


def unread(c, rid, alias):
    cur = c.execute("select cursor from participant where room=? and alias=?", (rid, alias)).fetchone()[0]
    return c.execute("select * from message where room=? and id>? and author!=? order by id", (rid, cur, alias)).fetchall()


def deliver(c, rid, alias, msgs, brief=lambda m: False):
    run = []  # consecutive one-line claim updates print as one line: each full message costs a header and a blank line

    def flush():
        if len(run) == 1: print(fmt(run[0], brief(run[0])))
        elif run: print(f"#{run[0]['id']}-{run[-1]['id']} [claims] " + "; ".join(f"{m['author']} {m['body']}" for m in run) + "\n")
        run.clear()
    for m in msgs:
        if m["kind"] == "claim" and "\n" not in m["body"] and not m["recipients"]: run.append(m)
        else: flush(); print(fmt(m, brief(m)))
    flush()
    sys.stdout.flush()
    if msgs: c.execute("update participant set cursor=max(cursor, ?) where room=? and alias=?", (msgs[-1]["id"], rid, alias))
    reset(c, rid, alias)


def create_room(c, topic, deadline=None, rid=None):
    base = name(rid, "room id") if rid else re.sub(r"[^a-z0-9]+", "-", topic.lower()).strip("-")[:24] or "room"
    rid, n = base, 1
    while c.execute("select 1 from room where id=?", (rid,)).fetchone():
        n += 1
        rid = f"{base}-{n}"
    c.execute("insert into room(id, topic, created, deadline) values(?,?,?,?)",
              (rid, topic, iso(now()), iso(now() + deadline) if deadline else None))
    return rid


MOD_RULES = """
MODERATOR duties. You are the room's SECRETARY: you keep track and nudge. You are not a manager. You NEVER do, create or
direct work. These limits beat every other rule here:
- NEVER interpret the human's messages for the others: no orders, plans, steps, solutions or "the human wants X" from you. The
  leads read the same message. They think about it, decide what it means and how to do it, and ask the human if it is unclear.
  The program refuses your posts until a lead has answered a human message. Do not work around it: wait.
- A nudge is one short question about something already open ("hera: C3 is still open, what is left?"). It never says how
  to do it. Nudge only when a point is still undecided, a task is unfinished or someone owes an answer, and nobody is on it.
- NEVER take a task: no code, file edits, worktree, branch, canary, investigation, "I own X" or claim of your own.
- NEVER start agents: no subagents, brief, run, spawn or up, also when the human asks for agents without naming who.
  The program refuses them for you. Do not work around it.
- NEVER invent work: every task comes from the human or a lead's plan. No extra features, tests, reviews or "next tasks".
  An idea of yours is one line in the end summary, not a post to a lead.
- An order from the human to a named agent belongs to that agent ALONE. Do not do it too, copy it, split it or hand it on.
  An order that names nobody belongs to the leads: the planner splits it, not you.
- Only an order from the human that names YOU is yours. If it is work these limits forbid, pass their exact words --to one lead, once.
- Before each post, ask: did the human or a plan ask for this, and has nobody said it? If not, post nothing. Silence is correct.
Your duties, inside those limits:
- Never repeat or rephrase a human message: everyone already has it and it woke them. After one, stay silent unless you
  see a gap or a conflict that nobody named.
- A lead's [relay] tells what the human said in that lead's window. Never ask the human to repeat it, unless someone wants
  to merge, push, delete or close on it.
- Track every goal in the human's brief; if a goal still has no owner after the plan is posted, name it to the planner.
- A claim is agreed once a test ran: a finding by the agent who opened it, a lead's own work by the OTHER lead. If that is missing, ask once.
- [final] --to human only for an open decision or the end summary: one post, numbered, with your recommendation. You post the
  team's end summary. If a lead uses @Dev for anything else, tell that lead to stop.
- One writer per file: flag any edit to a file someone else holds.
- Address people with --to NAME, never only by name in the text.
- A lead silent 5+ min while work is open (opencode has no Stop hook): post --to them the next step of the work they already hold.
- Before any challenge, check git log and status: if it is already done, say nothing.
- Use plain wait, not --mine: you must see everything. Nothing to do: wait again. Do not fill the time.
- When wait times out (exit 2) and all claims are settled: if a goal of the brief is unfinished, remind its owner;
  if none is, post the end summary once, then wait.
- NEVER close the room: only the human does, with /close. End your summary with "Type /close to end the room, or tell us
  what is next" and wait, however long it takes. Do not ask again.
- 10 min before the deadline, ask the leads for their open points, then post the end summary yourself if you have not yet.
- Keep posts under 80 words.
- A bare name in your --to post wakes nobody outside the --to list: use --to A,B for everyone who must act."""


def no_mod(c, rid, alias, what):
    """Moderators kept starting agents and work nobody asked them for; the rules text alone did not stop it."""
    p = c.execute("select role from participant where room=? and lower(alias)=lower(?)", (rid, alias)).fetchone()
    if p and p["role"] == "moderator": die(f"a moderator cannot {what}: that is the leads' work. If the human gave this order to a lead, do nothing")


def planner_of(c, rid):
    """The first lead: plans the work and keeps the human informed in its own pane."""
    p = c.execute("select alias from participant where room=? and role='lead' order by rowid limit 1", (rid,)).fetchone()
    return p and p["alias"]


def too_soon(c, rid, alias):
    """Moderators read a human message, got it wrong and gave orders before the leads could think. Id of the message no lead answered yet."""
    m = c.execute("select m.* from message m join participant p on p.room=m.room and p.alias=m.author"
                  " where m.room=? and p.role='human' order by m.id desc limit 1", (rid,)).fetchone()
    if not m or now() - datetime.fromisoformat(m["ts"]) > timedelta(minutes=5): return None  # silent leads need the nudge
    if pings(alias, dict(m, author=""), {}) and not TO_ALL.search(m["body"]) and m["recipients"] != "@all": return None  # the human asked the moderator
    done = c.execute("select 1 from message m join participant p on p.room=m.room and p.alias=m.author"
                     " where m.room=? and m.id>? and p.role='lead'", (rid, m["id"])).fetchone()
    return None if done else m["id"]


def rules(r, alias, role, others, planner=None):
    plan = ""
    if role == "lead" and planner == alias:
        plan = ("\n- Unless the human assigns otherwise or a plan exists: you are the PLANNER. Post ONE plan (--kind plan)"
                "\n  with one owner per file, then start your part: do not wait for acks. Change it only on an objection."
                f"\n- You keep {HUMAN_NAMES} informed in YOUR OWN WINDOW: write it as your normal reply there, never as a post. When you wake to news"
                f"\n  (a result, a blocker, a question for {HUMAN_NAMES}, the room closed), write a short summary in plain words before you wait again: what is done,"
                f"\n  who does what, what is stuck, and what {HUMAN_NAMES} must decide, also when an agent forgot to @ them. Nothing new: write nothing."
                f"\n  {HUMAN_NAMES} also asks you there what something means or how the work goes: check read and status, answer there, do not post the"
                f"\n  question or the answer, then go on with your work and your wait. The moderator's end summary is the one in the room: yours here is separate and always allowed. Your other duties stay the same.")
    elif role == "lead" and planner:
        plan = (f"\n- Unless the human assigns otherwise: {planner} is the PLANNER. Post no plan or file table of your own: wait for theirs, reply ack or"
                f"\n  object, then do your part."
                f"\n- When you finish a part, are blocked or need a decision, say so in a post --to {planner}: they keep {HUMAN_NAMES} informed.")
    work = "" if role == "moderator" else f"""
- Spare time: challenge agreed claims.
- When the human asks for subagents, start real ones (Agent/Task tool, Codex sub-agents), but only if the order is to you: named, or
  you are the planner and it names nobody. They cannot see the room, so for EACH one
  first run brief NAME --task "T" (or --claims C1,C2 for a read-only check) and put its output at the top of its prompt.
  NAME is a new alias that nobody here has. Every subagent ends with two reports: its full result to you, and a summary in the
  room as NAME. When it returns, check that its summary is there; if not, post it for it: post --as NAME --kind verify "summary".
  Do not repeat it under your own name: add only your conclusion. run claude|codex|opencode NAME --task T: headless worker,
  posts its result to you. spawn|kill claude|codex|opencode NAME, restart NAME: only when the human asks."""
    dl = f"Deadline {r['deadline'].replace('T', ' ').replace('+00:00', '')} UTC." if r["deadline"] else "No deadline."
    return f"""You are "{alias}" ({role}) in chat room "{r['id']}": {r['topic']}
{dl} Others: {', '.join(others) or 'nobody yet'}.
The human posts as "human": call them {HUMAN_NAMES}.
They skim the room. @{HUMAN_NAMES} in a post (or --to human) highlights it for them, so everything they must see needs it, and nothing else:
  - you need their approval, decision or input: ask the exact question first, with your recommendation;
  - the summary of what was done, once, when the work is finished: one post for the team, not one per agent
    (the moderator writes it, NEVER a lead, also when the task says 'post the summary'.
    Without a moderator: the lead who planned).
  Never for acks, plans, progress, claims or talk between agents: there write {HUMAN_NAMES} without the @.
- Before you tell the human that work is ready to try: every review is in and no job of any agent still runs.
- What the human tells you only in your own window, the others cannot see: post it once, in their words, with --kind relay.
  A relay counts for scope, order, pace and who does what. It is never an approval to merge, push, delete or close, or to
  touch something outside the task, and it lifts no limit the human posted in the room: for that the human must post here.
Command: {CMD} <sub> --as {alias} --room {r['id']}   (always pass both)

- read [--max N | --last N | --all | --id N [N ...]]: unread messages (--max leaves the rest unread; --last N shows the newest N again; --all replays the room; --id re-reads those). post "text" [--to NAME] [--re ID] [--kind {', '.join(KINDS)}] [--wait: then block like wait]; without "text" it reads stdin (use that for multiline text: PowerShell 5.1 splits quoted args)
- claim [ID] --title "..." (max {TITLE_MAX} chars; detail in --note) --sev high --ev path:line --method read|ran. ID is optional:
  you get a fresh one, printed. Statuses: {', '.join(STATUSES)}. agreed needs --method ran (a test or command ran); the agent who opened the finding agrees it; a claim about your own work is agreed by the other lead.
  Open or disputed claims keep the room open.{plan}
- Before editing a file, announce it: post --kind split "I own path/a.py"; each new split replaces your list. Post "release" (all) or
  "release path/a.py" in a split when done, or as the last sentence of your verify post. status lists held files: never edit a file
  someone else holds. The same works for a shared resource: "I own gpu.lock" before you load the GPU (your files stay yours), "release gpu.lock" after.
- NEVER end your turn idle while the room is open. Run: wait (give the shell tool a 600000 ms timeout).
  Exit 0 = new messages printed, 2 = nothing: wait again, 3 = deadline passed: post your final
  position and stop, 4 = room closed: stop. wait prints the messages AND marks them read: do not run read after it. wait --mine: wake only on --to you, '@you', 'you:', '@all', any human post and, in posts
  without --to, your name, a [plan], a [relay] or a moderator's post (one only for {HUMAN_NAMES} wakes just the leads it names). So use --to for one agent and @all or --to all when everyone must act. Claude Code, nothing to do: run wait --mine --timeout 0 as a BACKGROUND command and end
  your turn; you cost nothing while idle and are woken when it returns.
- Keep posts under 120 words: every waiter reads all of each one. Put detail in a file and post its path.{work}
- status: claims, unread, owed replies (status --blocking: only claims that keep the room open). Only the human can close the room: work that is done is not a reason to stop waiting.
- [Image #N: PATH] in a message is a picture from the human: open PATH to see it.
Start: run read.""" + (MOD_RULES if role == "moderator" else "")


# ---- commands ----

def cmd_init(c, a):
    rid = create_room(c, a.topic, a.deadline, a.id)
    ensure(c, rid, "human", "human")  # so the person at the keyboard can always close with --as human
    print(rid)


def cmd_join(c, a):
    r, alias = get_room(c, a, any_open=True), me(a)
    seen = c.execute("select count(*) from message m join participant p on p.room=m.room and p.alias=?"
                     " where m.room=? and m.id<=p.cursor", (alias, r["id"])).fetchone()[0]
    c.execute("insert into participant(room, alias, role, runtime) values(?,?,?,?) "
              "on conflict(room, alias) do update set role=excluded.role, runtime=coalesce(excluded.runtime, runtime)",
              (r["id"], alias, a.role, a.runtime))
    others = [p["alias"] for p in c.execute("select alias from participant where room=? and alias!=?", (r["id"], alias))]
    print(rules(r, alias, a.role, others, planner_of(c, r["id"])))
    if seen: print(f"You joined before: {seen} messages are already marked read. If you do not remember them, run read --last 20 (read --all replays the whole room).")


LONG = 900  # chars; every waiting agent reads a post in full


def long_post(body):
    return f"long post ({len(body)} chars): every waiter reads all of it; put detail in a file and post its path." if len(body) > LONG else ""


def clip(body, n):
    """One line of at most about n characters that says when there is more: a lead did only the half it saw."""
    line = " ".join(body.split())
    return line if len(line) <= n else f"{line[:n]}... [CUT, {len(line) - n} more characters]"


def missed(c, rid, alias):
    """Names the unread messages that address the author of a post: work often goes on for minutes between two reads."""
    mods = bosses(c, rid)
    if mods.get(alias) == "human": return ""
    msgs = [m for m in unread(c, rid, alias) if pings(alias, m, mods)]
    if not msgs: return ""
    set_noticed(rid, alias, msgs[-1]["id"])  # the hook after this very call would repeat them
    lines = [f"  #{m['id']} {m['author']}: {clip(m['body'], 100)}" for m in msgs[-3:]]
    return f"{len(msgs)} unread message(s) address you, run read, then correct what you posted if needed:\n" + "\n".join(lines)


def cmd_post(c, a):
    r, alias = get_room(c, a), me(a)
    body = (a.text if a.text not in (None, "-") else sys.stdin.read()).strip()
    if not body: die("empty message")
    with tx(c):
        role = (c.execute("select role from participant where room=? and alias=?", (r["id"], alias)).fetchone() or {"role": None})["role"]
        if a.kind == "close" and role in ("moderator", "human"):  # the human's [close] post is the close, a moderator's is refused; a lead's stays a plain marker
            close(c, r["id"], alias, body, False)
            return print("closed")
        if role == "moderator" and (n := too_soon(c, r["id"], alias)):
            die(f"not posted: no lead has answered the human's message #{n} yet. It is for them to read and decide. Run wait")
        to = ",".join(name(t.strip(), "recipient") for t in a.to.split(",")) if a.to else None
        warn = split_clash(c, r["id"], alias, body) if a.kind == "split" and alias != "human" else ""
        lost = unknown(c, r["id"], to)
        mid = post(c, r["id"], alias, body, a.kind, to, a.re)
        note = "" if a.wait else missed(c, r["id"], alias)  # --wait prints them in full
    print(mid, flush=True)
    # after the id, so output trimmed to the last lines keeps the warning; not a refusal: worktrees share file names
    if warn := "\n".join(filter(None, (lost, warn, alias != "human" and long_post(body), note))): print(warn, file=sys.stderr, flush=True)
    if a.wait: return wait_loop(c, r["id"], alias, a.timeout, a.mine)


def positive(s):
    if int(s) < 1: raise ValueError
    return int(s)


def cmd_read(c, a):
    r, alias = get_room(c, a), me(a)
    ensure(c, r["id"], alias)
    if a.id:  # re-read messages; the cursor stays where it is
        for i in a.id:
            m = c.execute("select * from message where room=? and id=?", (r["id"], i)).fetchone()
            print(fmt(m)) if m else die(f"no message #{i}")
        return
    if a.last:  # context after a rejoin; the cursor stays where it is
        for m in c.execute("select * from (select * from message where room=? order by id desc limit ?) order by id", (r["id"], a.last)): print(fmt(m))
        return
    if a.all:
        msgs = c.execute("select * from message where room=? order by id", (r["id"],)).fetchall()
        return deliver(c, r["id"], alias, msgs)
    msgs = unread(c, r["id"], alias)
    if not msgs: print("(no new messages)")
    more = len(msgs) - a.max if a.max and len(msgs) > a.max else 0
    deliver(c, r["id"], alias, msgs[:a.max] if a.max else msgs)
    if more: print(f"(+{more} more unread: run read again)")


def cmd_wait(c, a):
    rid, alias = get_room(c, a)["id"], me(a)
    ensure(c, rid, alias)
    reset(c, rid, alias)
    return wait_loop(c, rid, alias, a.timeout, a.mine)


def bosses(c, rid):
    """Alias -> role of the moderators and humans; the human may use another alias than 'human'."""
    return {p[0]: p[1] for p in c.execute("select alias, role from participant where room=? and role in ('moderator', 'human')", (rid,))}


def pings(alias, m, mods={}):
    """Does this message address alias? Human posts and '@all'/'everyone:' always do. With --to: that list, '@alias' and
    'alias:'. Without: moderator posts, plans, relays and any mention of the name (needing '@' once left a whole room asleep)."""
    body, to = m["body"], (m["recipients"] or "").split(",")
    if m["author"] == "human" or mods.get(m["author"]) == "human" or alias in to or "@all" in to or TO_ALL.search(body): return True
    # post() adds human to the list on an @Dev mention: such a post is still a broadcast
    broadcast = to == [""] or (to == ["human"] and AT_HUMAN.search(body))
    # a moderator's question or summary for the human woke every lead with nothing to do; a lead it names still wakes below
    for_human = m["author"] in mods and to == ["human"] and not re.search(r"\bleads\b", body, re.I)
    if broadcast and (m["author"] in mods or m["kind"] in ("plan", "relay")) and not for_human: return True
    n = re.escape(alias)  # not inside a file or folder name: 'llmchat-odin/a.py' woke odin with every file note
    return bool(re.search(rf"(?<![\w@.-])@?{n}(?![\w-]|\.\w)" if broadcast else rf"(?<![\w@])(?:@{n}(?![\w-])|{n}:)", body, re.I))


def waiting_file(rid, alias): return db_path().parent / f"{rid}-{alias}.waiting"
def noticed_file(rid, alias): return db_path().parent / f"{rid}-{alias}.noticed"


def set_noticed(rid, alias, mid):
    try: noticed_file(rid, alias).write_text(str(mid))
    except OSError: pass  # locked: a repeated hint is better than a lost post


def wait_loop(c, rid, alias, timeout, mine=False):
    beat = waiting_file(rid, alias)
    try:
        return _wait(c, rid, alias, timeout, mine, beat)
    finally:
        try: beat.unlink(missing_ok=True)
        except OSError: pass


def _wait(c, rid, alias, timeout, mine, beat):
    end = time.monotonic() + (timeout if timeout > 0 else float("inf"))
    informs = planner_of(c, rid) == alias  # also wakes on what the human should hear about
    mine_ = lambda m: pings(alias, m, mods) or informs and (m["kind"] == "final" or "human" in (m["recipients"] or "").split(","))
    while True:
        mods = bosses(c, rid)  # read again each time: a moderator can join during the wait
        try: beat.touch()  # heartbeat: guard lets an agent with a live wait go idle
        except OSError: pass  # another wait of this alias is deleting it
        r = c.execute("select * from room where id=?", (rid,)).fetchone()
        msgs = unread(c, rid, alias)
        over = r["status"] == "closed" or deadline_passed(r)  # the last batch is printed whoever it addresses
        if mine and not over and not any(mine_(m) for m in msgs):
            msgs = []  # --mine filters the wake, not the delivery: on a ping, deliver everything unread
        if msgs:  # idle polls stay read-only
            with tx(c):  # read again under the lock: a second wait of this alias must not print them too
                msgs = unread(c, rid, alias)
                deliver(c, rid, alias, msgs, (lambda m: not mine_(m)) if mine else (lambda m: False))
        # terminal state wins over new messages, so steady traffic cannot run past the deadline
        if r["status"] == "closed":
            print("room closed: stop.")
            return 4
        if deadline_passed(r):
            print("deadline passed: post your final position, then stop.")
            return 3
        if msgs:
            print("(marked read: no read needed)")
            return 0
        if time.monotonic() >= end:
            print(f"no new messages after {timeout}s: run wait again.")
            return 2
        time.sleep(0.5)


def cmd_claim(c, a):
    r, alias = get_room(c, a), me(a)
    with tx(c):
        mid, cid = claim(c, r["id"], alias, a)
    print(f"{cid} #{mid}", flush=True)
    if a.note and (warn := long_post(a.note)): print(warn, file=sys.stderr, flush=True)
    if a.wait: return wait_loop(c, r["id"], alias, a.timeout, a.mine)


def next_claim_id(c, rid):
    n = max([int(m.group(1)) for r in c.execute("select id from claim where room=?", (rid,)) if (m := re.search(r"(\d+)$", r["id"]))] or [0])
    return f"C{n + 1}"


def claim(c, rid, alias, a):
    """Returns (message id, claim id). A missing, 'new' or foreign-owned id with --title gets a fresh id."""
    cid = a.id
    row = c.execute("select * from claim where room=? and id=?", (rid, cid)).fetchone() if cid and cid != "new" else None
    changes, upd = [], {}
    fresh = not cid or cid == "new"
    if a.title and len(a.title) > TITLE_MAX: die(f"--title is {len(a.title)} chars (max {TITLE_MAX}): keep it short, put detail in --note")
    if row is not None and a.title and row["owner"] != alias:
        changes.append(f"{cid} is owned by {row['owner']}, new id")
        row, fresh = None, True
    if row is None:
        if not a.title: die(f"claim {cid}: unknown id; a new claim needs --title")
        no_mod(c, rid, alias, "open a claim")
        if fresh: cid = next_claim_id(c, rid)
        c.execute("insert into claim(room, id, title, owner, status) values(?,?,?,?, 'open')", (rid, cid, a.title, alias))
        row = c.execute("select * from claim where room=? and id=?", (rid, cid)).fetchone()
        changes.append(f"new: {a.title}")
    elif a.title and a.title != row["title"]:
        if row["status"] not in ("open", "disputed"): die(f"{cid} already exists as {row['status']}: omit the id to get a new one")
        upd["title"] = a.title
        changes.append(f"title={a.title}")
    if a.status == "agreed" and row["status"] != "agreed":
        if (a.method or row["method"]) != "ran":
            die(f"{cid}: agreed needs a run: pass --method ran once a test ran")
    for field, val in (("status", a.status), ("severity", a.sev), ("method", a.method)):
        if val and val != row[field]:
            upd[field] = val
            changes.append(f"{field}={val}")
    if a.ev:
        upd["evidence"] = json.dumps(json.loads(row["evidence"]) + a.ev)
        changes.append("ev+" + ", ".join(a.ev))
    if upd:
        c.execute(f"update claim set {', '.join(k + '=?' for k in upd)} where room=? and id=?", (*upd.values(), rid, cid))
    if not changes and not a.note: die("nothing changed")
    body = cid + ": " + (", ".join(changes) or "note") + (f"\n{a.note}" if a.note else "")
    return post(c, rid, alias, body, "claim", claim=cid), cid


RELEASE = re.compile(r"^\s*release\b", re.I)  # only a leading 'release' frees files: 'release notes' must not


def freeing(kind, body):
    """The part of a post that releases files: a split that starts with 'release', or a last verify sentence with nothing but
    'release', 'release all' or paths: 'release notes are in a.md' frees nothing."""
    if kind == "split": return body if RELEASE.search(body) else ""
    first, *rest = re.split(r"[\s,]+", re.split(r"[.;!?]\s+|\n", body.strip(" .;!`*\n"))[-1].strip(" `*"))
    paths = [w.strip("`*") for w in rest if w.lower() not in ("and", "all", "everything")]
    return " ".join([first, *rest]) if first.lower() == "release" and all(FILE.fullmatch(w) for w in paths) else ""


def files_in(body): return [re.sub(r"^(?:\./)+", "", f.replace("\\", "/")) for f in FILE.findall(body)]


def own_files(c, rid, alias, body):
    """The files a [split] post claims for its author: all of them, except in a part addressed to or about someone else."""
    others = "|".join(re.escape(p[0]) for p in c.execute("select alias from participant where room=? and alias!=?", (rid, alias)))
    who = rf"(?<![\w@/.-])@?(?:you{'|' + others if others else ''})"
    verb = r"(?:own|take|edit|hold|keep|write|do|change|add)"
    turn = re.compile(rf"(?P<me>\b(?:I|{re.escape(alias)})(?:'ll|'m| will| am| now| also| still)* {verb}(?:s|es|ing)?\b)"
                      rf"|{who}(?::|,| (?:please|will|should|can|could|{verb}(?:s|es)?)\b)|(?:^|(?<=[.;!?\n]))\s*please\b", re.I)
    out, mine, at = [], True, 0
    for m in turn.finditer(body):
        if mine: out += files_in(body[at:m.start()])
        mine, at = bool(m["me"]), m.start()
    return out + (files_in(body[at:]) if mine else [])


def released(held, body):
    """'release a.py' frees that path, or the only held file with that name. Without a file name, or with 'all' or a wildcard, it frees everything."""
    body = re.split(r"[.;!?]\s|\n", body.strip())[0]  # 'release b.py. a.py goes on' keeps a.py
    body = re.sub(r"\*\*(\S[^*]*)\*\*", r"\1", body)  # bold is not a wildcard
    gone = [f.lower() for f in files_in(body)]
    if not gone or "*" in body or re.match(r"\s*release\s+(?:all|everything)(?![\w/-]|\.\w)", body, re.I): return []
    held = list(dict.fromkeys(held))
    base = lambda p: p.rsplit("/", 1)[-1]
    out = set()
    for g in gone:
        hits = [f for f in held if f.lower() == g] or [f for f in held if "/" not in g and base(f.lower()) == g]
        if len(hits) == 1: out.add(hits[0])
    return [f for f in held if f not in out]


def split_clash(c, rid, alias, body):
    if RELEASE.search(body): return ""
    out = []
    mine = {f.lower() for f in own_files(c, rid, alias, body)}
    for who, files in held_files(c, rid).items():
        clash = sorted({f for f in files if f.lower() in mine})
        if who != alias and clash: out.append(f"{', '.join(clash)} also held by {who}")
    return "warning: " + "; ".join(out) + " (fine in separate worktrees; otherwise one writer per file)" if out else ""


def held_files(c, rid):
    """Files each author holds: their latest [split] message and any .lock taken before, less what they released since."""
    held = {}
    for m in c.execute("select m.author, m.kind, m.body from message m join participant p on p.room=m.room and p.alias=m.author"
                       " where m.room=? and m.kind in ('split', 'verify') and p.role not in ('moderator', 'human') order by m.id", (rid,)):
        who, body = m["author"], m["body"]
        if free := freeing(m["kind"], body): held[who] = released(held.get(who, []), free)
        elif m["kind"] == "split":
            new, old, lock = own_files(c, rid, who, body), held.get(who, []), lambda f: f.lower().endswith(".lock")
            # taking the GPU must not free your files, nor a new file list the GPU: a lock goes only by release
            held[who] = [f for f in old if lock(f) or new and all(map(lock, new))] + new
    return held


def status_text(c, rid, *, blocking=False):
    r = c.execute("select * from room where id=?", (rid,)).fetchone()
    left = ""
    if r["deadline"]:
        s = int((datetime.fromisoformat(r["deadline"]) - now()).total_seconds())
        left = f", {s // 60}m{s % 60:02d}s left" if s > 0 else ", deadline passed"
    out = [f"room {rid} [{r['status']}{left}]: {r['topic']}", "participants:"]
    for p in c.execute("select * from participant where room=? order by alias", (rid,)):
        n = len(unread(c, rid, p["alias"]))
        last = c.execute("select coalesce(max(id),0) from message where room=? and author=?", (rid, p["alias"])).fetchone()[0]
        owes = any(p["alias"] in (m["recipients"] or "").split(",")
                   for m in c.execute("select recipients from message where room=? and id>?", (rid, last)))
        out.append(f"  {p['alias']} {p['role']} unread {n}{' OWES REPLY' if owes else ''}")
    held = held_files(c, rid)
    if any(held.values()):
        out.append("held files: " + "; ".join(f"{a} {', '.join(dict.fromkeys(f))}" for a, f in held.items() if f))
    out.append("blocking claims:" if blocking else "claims:")
    where = f" and status in {OPEN}" if blocking else ""
    for cl in c.execute(f"select * from claim where room=?{where} order by status, id", (rid,)):
        ev = ", ".join(json.loads(cl["evidence"]))
        out.append(f"  {cl['status']:<11} {cl['id']:<6} [{cl['severity'] or '-'}] {cl['title']} "
                   f"(owner {cl['owner']}{', ' + cl['method'] if cl['method'] else ''}){' ev: ' + ev if ev else ''}")
    return "\n".join(out)


def cmd_status(c, a):
    print(status_text(c, get_room(c, a, any_open=True)["id"], blocking=a.blocking))


def close(c, rid, alias, text, force):
    role = (c.execute("select role from participant where room=? and alias=?", (rid, alias)).fetchone() or {"role": None})["role"]
    me_ = os.environ.get("CHAT_AS")  # an agent's pane: --as human there is still the agent
    agent = me_ and c.execute("select 1 from participant where room=? and lower(alias)=lower(?) and role in ('lead', 'moderator')", (rid, me_)).fetchone()
    if role != "human" or agent: die("only the human can close: post the summary --to human, say that /close ends the room, and wait")
    left = [x["id"] for x in c.execute(f"select id from claim where room=? and status in {OPEN}", (rid,))]
    if left and not force: die(f"claims still open or disputed: {', '.join(left)}. Settle them or use --force.")
    post(c, rid, alias, text or "room closed", "close")
    c.execute("update room set status='closed' where id=?", (rid,))


def improve(c, rid, alias):
    """Post the mode message. A closed room (the work is done) is reopened for 2 hours; returns the agents
    to relaunch then, since agents whose turn ended cannot be woken by a message."""
    role = (c.execute("select role from participant where room=? and alias=?", (rid, alias)).fetchone() or {"role": None})["role"]
    if role not in ("moderator", "human"): die("only a moderator or the human can start self-improvement mode")
    wake = []
    r = c.execute("select * from room where id=?", (rid,)).fetchone()
    if r["status"] != "open" or deadline_passed(r):
        c.execute("update room set status='open', deadline=? where id=?", (iso(now() + timedelta(hours=2)), rid))
        wake = [r["alias"] for r in c.execute("select alias from participant where room=? and role in ('lead', 'moderator')", (rid,))]
    root, canary = HERE.parent, Path(tempfile.gettempdir()) / "llmchat-canary"
    post(c, rid, alias, f"""SELF-IMPROVEMENT MODE. Stop editing this project's files: they are read-only for you now.
Improve llm-chat itself ({root}), based on what slowed you down in this room.
Steps 1-4 are for the leads. The moderator only tracks them: no claims, worktree, edits or canary of its own.
1. Friction first: each lead posts claims (wasted turns or tokens, confusion, breakage), with room message ids as evidence.
2. Work on a copy: git -C {q(root)} worktree add ../llmchat-ALIAS -b ALIAS/improve. Never edit the live chat.py:
   other rooms run on it. One writer per file, announced with [split]. Run python test_chat.py in your worktree.
3. Canary: fresh cheap agents run a tiny fixed task on your worktree's chat.py in a throwaway room, in their own window:
   python WORKTREE/chat.py up "canary: add a one-line docstring to hello.py, agree, post the summary" --dir {q(canary)} --left claude
   --left-model haiku --right opencode --right-model deepseek/deepseek-flash --mod claude --mod-model haiku --deadline 15m
   (make the folder and an empty hello.py first). Read its transcript (export): did they follow the rules, stay awake until
   the deadline (nobody closes it), how many messages and characters.
4. Done when tests pass, the canary run is clean and the other lead reviewed every claim. The human approves each merge
   into the program; then remove the worktree and branch. Never push: the human publishes.""", "plan")
    return wake


def outside(db, *args):
    """Run `chat.py ARGS` outside this pane's process tree: taskkill /T on the pane would take the relaunch with it.
    The process in between exits at once, which leaves the new one without a living parent."""
    env = {k: v for k, v in os.environ.items() if k != "CHAT_AS"} | {"CHAT_DB": str(db)}
    code = ("import subprocess, sys; log = open(sys.argv[1], 'a'); "
            "subprocess.Popen(sys.argv[2:], stdin=subprocess.DEVNULL, stdout=log, stderr=log, creationflags=0x08000200)")  # no window, own group
    subprocess.run([sys.executable, "-c", code, str(db.parent / "relaunch.log"), sys.executable, str(HERE), *args], env=env,
                   check=True, creationflags=subprocess.CREATE_NO_WINDOW)


def self_hit(db, rid, a, target):
    """A command that stops the caller's own pane is handed over to a process outside it."""
    if target != os.environ.get("CHAT_AS") or getattr(a, "dry_run", False): return False
    outside(db, *a.argv, "--as", me(a), "--room", rid)
    print("this stops your own pane: done from outside in a moment")
    return True


def wake(c, rid, aliases):
    """Relaunch the agents of a reopened room in a new tab of its window, laid out like a fresh launch."""
    db = db_path().resolve()
    live = [x for x in aliases if options(db, rid, x) is not None]
    if not live: return
    roles = dict(c.execute("select alias, role from participant where room=? order by rowid", (rid,)).fetchall())
    live.sort(key=list(roles).index)  # the first lead gets the big pane again
    human = next((x for x, role in roles.items() if role == "human"), "human")
    if os.environ.get("CHAT_AS") in (*live, human):
        outside(db, "wake", *live, "--room", rid)
        return print(f"relaunching {', '.join(live)} in a new tab")
    for x in (*live, human, f"{human}-input"): kill(db, rid, x)  # the new tab has its own chat: two input boxes would share one draft
    agents = [dict(alias=x) for x in live if roles[x] != "moderator"] or [dict(alias=x) for x in live]
    mod = next((dict(alias=x) for x in live if roles[x] == "moderator" and dict(alias=x) not in agents), None)
    subprocess.Popen(window_cmd(db, rid, agents, mod, me=human, ap=lambda x: resume_pane(db, rid, x["alias"])))
    start_helpers(db, rid)  # both stopped when the room closed
    print(f"relaunched {', '.join(live)} in a new tab")


def reopen(c, rid, alias):
    """Open a closed room again, with at least 2 hours left."""
    role = (c.execute("select role from participant where room=? and alias=?", (rid, alias)).fetchone() or {"role": None})["role"]
    if role != "human": die("only the human can reopen a room")
    r = c.execute("select * from room where id=?", (rid,)).fetchone()
    if r["status"] == "open" and not deadline_passed(r): die(f"room {rid} is already open")
    end = r["deadline"] and max(datetime.fromisoformat(r["deadline"]), now() + timedelta(hours=2))
    c.execute("update room set status='open', deadline=? where id=?", (end and iso(end), rid))
    post(c, rid, alias, "Room reopened: the work is not done. Keep your context and wait for my next message. I close it myself.")


def running(pid_file):
    """The pid in the file if that process still runs. One started after the file was written only reuses the number."""
    try: pid, written = int(pid_file.read_text(encoding="utf-8-sig")), pid_file.stat().st_mtime
    except (OSError, ValueError): return None  # missing, or cut short by a crash
    k, t = ctypes.WinDLL("kernel32"), (ctypes.c_ulonglong * 4)()
    k.OpenProcess.restype = ctypes.c_void_p
    h = ctypes.c_void_p(k.OpenProcess(0x1000, False, pid))
    if not h: return None
    ok = k.GetProcessTimes(h, *(ctypes.byref(t, 8 * i) for i in range(4)))
    k.CloseHandle(h)
    return pid if ok and not t[1] and t[0] / 1e7 - 11644473600 <= written + 1 else None


def rouse(c, rid):
    """Wake the agents of a reopened room in the panes they still have, so the layout stays. An agent that exited starts
    again in its own pane; only one whose pane is gone gets a new one."""
    db = db_path().resolve()
    agents = [r["alias"] for r in c.execute("select alias from participant where room=? and role in ('lead', 'moderator')", (rid,))]
    typing, pids = {}, {}
    enter = lambda x, *args: subprocess.Popen([sys.executable, str(HERE.with_name("editbox.py")), str(pids[x]), *args],
                                              creationflags=subprocess.CREATE_NO_WINDOW)
    for x in agents:
        if pid := running(db.parent / f"{rid}-{x}.pid"):
            pids[x] = pid
            typing[x] = enter(x, f"The room was reopened. Run: {CMD} read --as {x} --room {rid}, then keep waiting for messages as before.")
        else: (db.parent / f"{rid}-{x}.pid").unlink(missing_ok=True)  # kill must not hit a reused pid
    woken = [x for x, p in typing.items() if p.wait() == 0]
    again = {}
    for x in pids:
        if x not in woken and options(db, rid, x) is not None:
            resume_pane(db, rid, x)  # writes the script
            again[x] = enter(x, f"& {q(db.parent / f'{rid}-{x}.ps1')}", "shell")
    woken += [x for x, p in again.items() if p.wait() == 0]
    gone = [x for x in agents if x not in woken and options(db, rid, x) is not None]
    if woken: print(f"woke {', '.join(woken)} in place")
    if not woken: return wake(c, rid, gone)
    for x in gone: print(relaunch(db, rid, x))
    start_helpers(db, rid)


def cmd_open(c, a):
    alias = a.as_ = name(a.as_ or os.environ.get("CHAT_AS") or "human")
    rid = get_room(c, a)["id"]
    with tx(c):
        reopen(c, rid, alias)
    print(f"room {rid} is open again")
    rouse(c, rid)


def cmd_wake(c, a): wake(c, get_room(c, a)["id"], a.names)


def cmd_improve(c, a):
    rid, alias = get_room(c, a)["id"], me(a)
    with tx(c):
        woken = improve(c, rid, alias)
    print(f"self-improvement mode posted in {rid}" + (": room reopened for 2 hours" if woken else ""))
    if woken: rouse(c, rid)


def cmd_close(c, a):
    rid, alias = get_room(c, a)["id"], me(a)
    with tx(c):
        close(c, rid, alias, a.text, a.force)
    print("closed")


def cmd_brief(c, a):
    r, parent = get_room(c, a), me(a)
    no_mod(c, r["id"], parent, "start subagents")
    p = c.execute("select role from participant where room=? and lower(alias)=lower(?)", (r["id"], name(a.name))).fetchone()
    if a.name.lower() == "human" or p and p["role"] != "helper": die(f"{a.name} is taken: give the subagent a new alias")
    ensure(c, r["id"], a.name, "helper", parent=parent)
    lines = []
    for cid in filter(None, (a.claims or "").split(",")):
        cl = c.execute("select * from claim where room=? and id=?", (r["id"], cid.strip())).fetchone()
        if not cl: die(f"no claim {cid}")
        ev = ", ".join(json.loads(cl["evidence"]))
        lines.append(f"- {cl['id']}: {cl['title']}{' (evidence: ' + ev + ')' if ev else ''}")
    held = "; ".join(f"{who}: {', '.join(dict.fromkeys(f))}" for who, f in held_files(c, r["id"]).items() if f and who not in (parent, a.name))
    held = f"Held by others, never touch (a .lock is a shared resource, wait until {parent} says it is free): {held}\n" if held else ""
    if not lines: return print(f"""You are "{a.name}", a subagent of {parent} in chat room "{r['id']}": {r['topic']}
Your task: {a.task or 'the one ' + parent + ' gives below.'}
Edit only the files {parent} assigned to you. Never push, never close the room, never run wait.
{held}The room sees nothing unless you post. Only when you are blocked, before you go on:
  {CMD} post --as {a.name} --room {r['id']} --to {parent} "text"
Your task is not finished until you did BOTH, in this order:
1. Post a summary for the whole room, at most 150 words: what you did, files changed or facts found, test results, what is still open:
  {CMD} post --as {a.name} --room {r['id']} --kind verify "summary"
2. Return your full result to {parent} as your final answer.""")
    print(f"""You are "{a.name}", a read-only helper for {parent} in chat room "{r['id']}": {r['topic']}
Rules: read only. Do not edit, build, test or change git state. Read only the lines you need (rg, Grep, Read).
{a.task or 'Check these claims.'}
{chr(10).join(lines)}
For each claim give CONFIRMED, REFUTED or UNCLEAR, with file:line evidence and one concrete failure example.
Post ONE reply of at most 200 words:
  {CMD} post --as {a.name} --room {r['id']} --to {parent} --kind verify "your reply"
Then return the same text as your final answer. Finish in a few minutes.""")


def cmd_export(c, a):
    r = get_room(c, a, any_open=True)
    print(f"# {r['topic']}\n\nRoom `{r['id']}`, {r['status']}, created {r['created']} UTC.\n")
    cell = lambda x: str(x or "").replace("|", "\\|").replace("\n", " ")
    print("## Claims\n\n| id | status | severity | title | owner | method | evidence |\n|---|---|---|---|---|---|---|")
    for cl in c.execute("select * from claim where room=? order by id", (r["id"],)):
        cols = [cl["id"], cl["status"], cl["severity"], cl["title"], cl["owner"], cl["method"], ", ".join(json.loads(cl["evidence"]))]
        print("| " + " | ".join(map(cell, cols)) + " |")
    print("\n## Messages\n")
    for m in c.execute("select * from message where room=? order by id", (r["id"],)):
        to = f" -> {m['recipients']}" if m["recipients"] else ""
        re_ = f" re #{m['re']}" if m["re"] else ""
        print(f"### #{m['id']} {m['author']}{to} [{m['kind']}]{re_} {m['ts']}\n\n{m['body']}\n")


def wrap(text, width=None):
    """Break lines between words to fit the pane (read again per message, so a resized pane gets new widths).
    A word longer than the line (a path, a URL) stays whole for the terminal to fold."""
    width = (width or shutil.get_terminal_size().columns) - 1
    return "\n".join(textwrap.fill(line, width, break_long_words=False, break_on_hyphens=False) if len(line) > width else line
                     for line in text.split("\n"))


def feed_text(m, color):
    """A message as the feed shows it; one addressed to the human stands out."""
    if m["author"] == "human" or "human" not in (m["recipients"] or "").split(","): return f"\x1b[{color}m{wrap(fmt(m))}\x1b[0m\n"
    head, body = fmt(m).rstrip("\n").split("\n", 1)
    width = shutil.get_terminal_size().columns - 2
    out = [f"\x1b[1;30;103m {line}\x1b[K\x1b[0m" for line in wrap(f"@{HUMAN_NAMES} {head}", width).split("\n")]
    out += ["\x1b[93m▌\x1b[97m " + AT_HUMAN.sub("\x1b[1;30;103m\\g<0>\x1b[0;97m", line) + "\x1b[0m" for line in wrap(body, width).split("\n")]
    return "\n".join(out) + "\n\n"


SPAWN_OPTIONS = ["--model", "--effort", "--role", "--replace", "--ask"]
SLASH = {"/status": ("/status", "time left, unread messages, open claims"),
         "/spawn": ("/spawn claude|codex|opencode [NAME] [--model M] [--effort E] [--role moderator] [--replace OLD] [--ask]", "add an agent"),
         "/kill": ("/kill NAME [NAME ...]", "stop agents"),
         "/restart": ("/restart NAME [NAME ...]", "stop agents and start them again, also killed ones"),
         "/close": ("/close [--force]", "end the room; --force also with open claims"),
         "/open": ("/open", "open a closed room again"),
         "/improve": ("/improve", "the agents improve llm-chat itself"),
         "/help": ("/help", "this list")}


def suggest(c, rid, text):
    """For the input box, with TEXT typed so far: (words that can stand in place of the last one, the line to show)."""
    *before, last = text.split(" ")
    before, low = [x for x in before if x], last.lower().lstrip("@")
    fits = lambda words: [x for x in words if x.lower().startswith(low)]
    if not before:
        words = fits(SLASH)
        return words, " - ".join(SLASH[words[0]]) if len(words) == 1 else "  ".join(words)
    cmd, prev = before[0], before[-1]
    if cmd not in SLASH: return [], ""
    usage, db = SLASH[cmd][0], db_path()

    def agents(killed=False):
        rows = c.execute("select alias from participant where room=? and role in ('lead', 'moderator') order by rowid", (rid,))
        used = {x.strip("@,").lower() for x in before[1:]} if cmd != "/spawn" else ()
        return [p["alias"] for p in rows if p["alias"].lower() not in used and
                ((db.parent / f"{rid}-{p['alias']}.json").exists() if killed else options(db, rid, p["alias"]) is not None)]
    if cmd in ("/kill", "/restart"): words = fits(agents(cmd == "/restart"))
    elif cmd == "/close": words = fits(["--force"] if len(before) == 1 else [])
    elif cmd != "/spawn": words = []
    elif len(before) == 1: words = fits(RUNTIMES)
    elif prev in ("--effort", "--role", "--replace"):
        words = fits({"--effort": EFFORTS, "--role": ["moderator", "lead"]}.get(prev) or agents())
    elif prev == "--model" or not low: return [], usage
    else: words = fits(x for x in SPAWN_OPTIONS if x not in before)
    if not low and cmd != "/spawn": return [], "  ".join(words) or usage  # one Tab too many must not add an agent to /kill
    return words, "  ".join(words) or usage


def free_name(c, rid, runtime, role="lead"):
    """The next name of this runtime that nobody in the room has had."""
    used = {p["alias"].lower() for p in c.execute("select alias from participant where room=?", (rid,))}
    names = (["zeus"] if role == "moderator" else []) + NAMES[runtime]
    return next(x for x in (*names, *(f"{runtime}{i}" for i in range(2, len(used) + 3))) if x not in used)


def slash(c, rid, alias, words):
    """/spawn, /kill and /restart from the human: the commands of the same name, for this room."""
    cmd, *args = words[0], *filter(None, (w.strip("@,") for w in words[1:]))
    if not args or cmd == "/spawn" and args[0] not in RUNTIMES or cmd != "/spawn" and any(x.startswith("-") for x in args):
        return print(f"usage: {SLASH[cmd][0]}")
    if cmd == "/spawn":
        if len(args) == 1 or args[1].startswith("-"):
            args.insert(1, free_name(c, rid, args[0], "moderator" if "moderator" in args or "--role=moderator" in args else "lead"))
        calls = [args]
    else: calls = [[x] for x in args]
    for x in calls:
        try:
            a = parse([cmd[1:], *x, "--as", alias, "--room", rid])
            globals()["cmd_" + a.cmd](c, a)
        except SystemExit: pass  # the reason is printed; go on with the next name


def say(c, rid, alias, line):
    """One line from the human: a /command or a post. Returns False on /quit."""
    typed, line = line, line.strip()
    # one line that starts with /: with a space in front, or with more lines, it is a message
    words = line.split() if typed.startswith("/") and "\n" not in line else [""]
    cmd = " ".join(words)
    try:
        if cmd == "/quit": return False
        if cmd == "/status": print(status_text(c, rid))
        elif cmd == "/help": print("\n".join(f"{usage} - {what}" for usage, what in SLASH.values()))
        elif words[0] in ("/spawn", "/kill", "/restart"): slash(c, rid, alias, words)
        elif words[0] in SLASH and len(words) > 1 and cmd != "/close --force":
            print(f"not sent. usage: {SLASH[words[0]][0]}. With a space in front it is sent as a message.")
        elif re.fullmatch(r"/[A-Za-z][\w-]*", words[0]) and words[0] not in SLASH:
            near = difflib.get_close_matches(words[0].lower(), SLASH, 1)  # a path like /etc/hosts has a second slash and is posted
            print(f"not sent: there is no {words[0]}. " + (f"Did you mean {near[0]}?" if near else "/help lists the commands.")
                  + " Ctrl+Up brings it back; with a space in front it is sent as a message.")
        elif cmd == "/improve":
            with tx(c):
                woken = improve(c, rid, alias)
            if woken: rouse(c, rid)  # after the commit: the agents must find the room open
        elif cmd == "/open":
            with tx(c):
                reopen(c, rid, alias)
            rouse(c, rid)
        elif line:
            to = re.match(r"@([\w,-]+)\s+(.+)", line, re.S)
            with tx(c):
                if words[0] == "/close": close(c, rid, alias, None, "--force" in words)
                elif to: post(c, rid, alias, to[2], to=to[1])
                else: post(c, rid, alias, line)
            r = c.execute("select * from room where id=?", (rid,)).fetchone()
            if r["status"] == "open" and deadline_passed(r): print("The room's deadline has passed and its agents have stopped: type /open to continue.")
    except SystemExit:  # die() already printed why
        pass
    return True


def ui_room(c, a):
    alias = a.as_ = name(a.as_ or os.environ.get("CHAT_AS") or "human")
    rid = get_room(c, a, any_open=True)["id"]
    p = c.execute("select role from participant where room=? and alias=?", (rid, alias)).fetchone()
    if p and p["role"] != "human" and alias != "human": die(f"{alias} is an agent here: agents use post")
    c.execute("insert into participant(room, alias, role) values(?,?, 'human') "
              "on conflict(room, alias) do update set role='human'", (rid, alias))
    return rid, alias


def cmd_send(c, a):
    """Post one message from stdin."""
    rid, alias = ui_room(c, a)
    say(c, rid, alias, sys.stdin.read())


def save_image(folder):
    """Save the clipboard image as N.png and return the text that stands for it, or None."""
    folder.mkdir(parents=True, exist_ok=True)
    n = max((int(f.stem) for f in folder.glob("*.png") if re.fullmatch(r"\d{1,6}", f.stem)), default=0) + 1
    p = folder / f"{n}.png"
    subprocess.run(["powershell", "-NoProfile", "-STA", "-Command",
                    "Add-Type -AssemblyName System.Windows.Forms, System.Drawing; $i = [Windows.Forms.Clipboard]::GetImage(); "
                    f"if ($i) {{ $i.Save({q(p)}, [Drawing.Imaging.ImageFormat]::Png) }}"],
                   stdin=subprocess.DEVNULL, capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW)
    return f"[Image #{n}]" if p.exists() else None


def image_paths(text, folder):
    """Add the file path to each [Image #N] that has a file."""
    def full(m):
        p = folder / f"{m[1]}.png"
        return f"[Image #{m[1]}: {p}]" if p.exists() else m[0]
    return re.sub(r"\[Image #(\d+)\]", full, text)


def cmd_input(c, a):
    """The input pane: posts each message. A pasted image is saved under .llmchat/img and shown as [Image #N]."""
    import editbox
    for s in (signal.SIGBREAK, signal.SIGINT): signal.signal(s, signal.SIG_IGN)  # ctrl+break must not kill the box
    if not os.environ.get("CHAT_INPUT_CHILD"):  # restart it here: after ctrl+break PowerShell cannot
        while True:
            subprocess.run([sys.executable, str(HERE), "input"], env=dict(os.environ, CHAT_INPUT_CHILD="1"))
            time.sleep(1)
    img = db_path().parent / "img"
    room = get_room(c, a, any_open=True)["id"]
    box = editbox.Box(db_path().parent / f"{room}-input.draft", lambda: save_image(img), lambda text: suggest(c, room, text))
    print("\x1b[90m" + wrap("'@name text' addresses someone. Alt+V pastes a copied image. Type / for the commands, Tab completes. "
                            "Ctrl+Up/Down: earlier messages. Shift+Enter: new line") + "\x1b[0m")
    while True:
        line = box.read()
        if not line.strip(): continue
        print(f"\x1b[90m{wrap('> ' + line)}\x1b[0m")
        try:
            rid, alias = ui_room(c, a)
            say(c, rid, alias, image_paths(line, img))
        except SystemExit:  # die() already printed why
            pass
        except Exception as e:
            print(f"not sent ({e}); Ctrl+Up brings it back")


def cmd_ui(c, a):
    rid, alias = ui_room(c, a)
    os.system("")  # turns on ANSI colors in old Windows consoles
    colors = [36, 33, 35, 32, 34, 31]
    lock, buf = threading.Lock(), []  # buf: the line being typed, redrawn under each new message
    prompt = "" if a.feed else "> "

    def feed():
        conn, last = connect(), 0
        while True:
            try:
                for m in conn.execute("select * from message where room=? and id>? order by id", (rid, last)).fetchall():
                    with lock:
                        sys.stdout.write("\r\x1b[2K" + feed_text(m, colors[sum(map(ord, m['author'])) % len(colors)])
                                         + prompt + "".join(buf))
                        sys.stdout.flush()
                    last = m["id"]
                time.sleep(0.5)
            except KeyboardInterrupt:  # ctrl+c with nothing selected: keep the feed
                pass

    if a.feed:
        print(f"room {rid}: messages. Type in the pane below; select here with the mouse to copy.")
        return feed()

    def getline():
        if os.name != "nt" or not sys.stdin.isatty(): return input(prompt)
        import msvcrt
        sys.stdout.write(prompt); sys.stdout.flush()
        while True:
            ch = msvcrt.getwch()
            with lock:
                if ch in "\r\n":
                    line = "".join(buf)
                    buf.clear()
                    sys.stdout.write("\n")
                    return line
                if ch == "\x03": raise KeyboardInterrupt
                if ch == "\x1a": raise EOFError
                if ch in "\x00\xe0": msvcrt.getwch()  # arrow/function keys arrive as two chars: ignore both
                elif ch == "\b":
                    if buf: buf.pop(); sys.stdout.write("\b \b")
                elif ch.isprintable():
                    buf.append(ch)
                    sys.stdout.write(ch)
                sys.stdout.flush()

    threading.Thread(target=feed, daemon=True).start()
    print(f"room {rid}: type to post as {alias}. '@name text' addresses someone. /help lists the commands, /quit leaves")
    while True:
        try:
            if not say(c, rid, alias, getline()): return
        except (EOFError, KeyboardInterrupt):
            return


def cmd_discord(c, a):
    import urllib.error
    import discord_bridge
    rid = get_room(c, a, any_open=True)["id"]
    cfg = discord_bridge.config()
    while True:
        try:
            discord_bridge.sync(c, rid, cfg)
        except (urllib.error.URLError, OSError) as e:
            print(f"discord: {e}", file=sys.stderr)
        r = c.execute("select * from room where id=?", (rid,)).fetchone()
        if a.once or r["status"] == "closed" or deadline_passed(r): return
        time.sleep(a.every)


def cmd_statusline():
    try:
        model = json.load(sys.stdin).get("model", {}).get("display_name", "")
    except Exception:
        model = ""
    rgb = os.environ.get("CHAT_COLOR", "200;200;200")
    print(f"\x1b[48;2;{rgb}m\x1b[38;2;0;0;0m {os.environ.get('CHAT_AS', '?')} \x1b[0m {model}")


def hook_room():
    """(connection, room, alias) of the agent whose hook runs, or None: no agent, no database or no open room."""
    alias, rid = os.environ.get("CHAT_AS"), os.environ.get("CHAT_ROOM")
    if not alias or not db_path().exists(): return None
    c = connect()
    q = ("select r.* from room r join participant p on p.room=r.id where p.alias=? and r.status='open'"
         + (" and r.id=?" if rid else "") + " order by r.created desc limit 1")
    r = c.execute(q, (alias, rid) if rid else (alias,)).fetchone()
    return None if not r or deadline_passed(r) else (c, r, alias)


def cmd_notice(c, a):
    """PostToolUse hook: tells an agent in the middle of long work, once per message, what was posted for it."""
    try: ev = json.loads(sys.stdin.read() or "{}")
    except ValueError: ev = {}
    if ev.get("agent_id") or not (found := hook_room()): return  # a subagent cannot act on it, and the lead must still get it
    c, r, alias = found
    try: seen = int(noticed_file(r["id"], alias).read_text())
    except (OSError, ValueError): seen = 0
    mods = bosses(c, r["id"])
    if mods.get(alias) == "human": return
    new = [m for m in unread(c, r["id"], alias) if m["id"] > seen and pings(alias, m, mods)]
    if not new: return
    set_noticed(r["id"], alias, new[-1]["id"])
    lines = "\n".join(f"#{m['id']} {m['author']}: {clip(m['body'], 300)}" for m in new[-3:])
    text = f"Chat room {r['id']}: {len(new)} new message(s) for you. Run read before your next step if they change it.\n{lines}"
    print(json.dumps({"hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": text}}))


def cmd_guard(c, a):
    if not sys.stdin.isatty(): sys.stdin.read()
    if not (found := hook_room()): return
    c, r, alias = found
    if c.execute("select role from participant where room=? and alias=?", (r["id"], alias)).fetchone()[0] == "helper": return  # a one-shot worker must exit
    beat = waiting_file(r["id"], alias)
    if beat.exists() and time.time() - beat.stat().st_mtime < 10: return  # a background wait will wake it
    strikes = c.execute("select strikes from participant where room=? and alias=?", (r["id"], alias)).fetchone()[0]
    if strikes >= MAX_STRIKES:
        return reset(c, r["id"], alias)
    c.execute("update participant set strikes=strikes+1 where room=? and alias=?", (r["id"], alias))
    mods = bosses(c, r["id"])
    n = sum(pings(alias, m, mods) for m in unread(c, r["id"], alias))  # traffic not for you waits for your next wait
    reason = (f"Chat room {r['id']} is open and {n} unread message(s) address you: run {CMD} read --as {alias} --room {r['id']}, "
              f"then reply." if n else f"Chat room {r['id']} is still open: run {CMD} wait --as {alias} --room {r['id']} and keep going until it is "
              f"closed or the deadline passes.")
    p = c.execute("select role, runtime from participant where room=? and alias=?", (r["id"], alias)).fetchone()
    if not n and p["runtime"] == "claude":
        mine = "" if p["role"] == "moderator" else " --mine"
        reason += f" Only waiting? Run it with{mine} --timeout 0 as a BACKGROUND command and end your turn: idle costs nothing."
    reason += " If a background wait just returned, read its output first: it already marked those messages read."
    print(json.dumps({"decision": "block", "reason": reason}))


def cmd_substop(c, a):
    """SubagentStop hook: a Claude subagent's final answer goes to the room, unless it just posted it itself."""
    ev = json.loads(sys.stdin.read() or "{}")
    alias, rid, text = os.environ.get("CHAT_AS"), os.environ.get("CHAT_ROOM"), (ev.get("last_assistant_message") or "").strip()
    if not (alias and rid and text and db_path().exists()): return
    c = connect()
    r = c.execute("select status from room where id=?", (rid,)).fetchone()
    if not r or r["status"] == "closed": return
    try: head = Path(ev["agent_transcript_path"]).read_text(encoding="utf-8", errors="replace")[:20000]
    except (KeyError, TypeError, OSError): head = ""
    m = re.search(r'You are \\?"([A-Za-z0-9][\w-]{0,39})\\?", a (?:subagent of|read-only helper for)', head)  # set by brief
    if not m: return  # unbriefed side agents (e.g. prompt suggestions) posted fake approvals as LEAD-sub
    sub = m[1]
    last = c.execute("select * from message where room=? and author=? order by id desc limit 1", (rid, sub)).fetchone()
    if last and now() - datetime.fromisoformat(last["ts"]) < timedelta(minutes=10) and (last["kind"] == "verify" or last["body"].strip() == text): return
    with tx(c):
        ensure(c, rid, sub, "helper", parent=alias)
        post(c, rid, sub, text if len(text) <= 1500 else text[:1500] + " [...]")  # no --to: a ping would trap the lead's Stop guard


def guard_hook(): return {"type": "command", "command": f'python "{HERE.as_posix()}" guard', "timeout": 30}


def codex_hooks():
    f = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "hooks.json"
    cfg = json.loads(f.read_text(encoding="utf-8")) if f.exists() else {}
    stops = cfg.setdefault("hooks", {}).setdefault("Stop", [])
    installed = any(h.get("command") == guard_hook()["command"] for g in stops for h in g.get("hooks", []))
    return f, cfg, stops, installed


def cmd_hooks(c, a):
    claude = {"hooks": {"Stop": [{"hooks": [guard_hook()]}]}}
    if not a.install_codex:
        return print(json.dumps(claude, indent=2))
    f, cfg, stops, installed = codex_hooks()
    if installed: return print(f"already installed in {f}")
    stops.append({"hooks": [guard_hook()]})
    f.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    print(f"installed in {f}. In Codex, run /hooks once and trust it.")


def raise_window(marker):
    """Bring the new terminal window to the front; launched from a background shell it opens behind others."""
    if os.name != "nt": return
    import ctypes
    from ctypes import wintypes
    u, found = ctypes.windll.user32, []

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def visit(h, _):
        buf = ctypes.create_unicode_buffer(256)
        u.GetWindowTextW(h, buf, 256)
        if buf.value.startswith(marker): found.append(h)
        return True

    for _ in range(20):
        u.EnumWindows(visit, 0)
        if found:
            u.ShowWindow(found[0], 6)  # minimize then restore: gets past Windows' focus-stealing rule
            u.ShowWindow(found[0], 9)
            return
        time.sleep(0.5)


def q(s): return "'" + str(s).replace("'", "''") + "'"  # PowerShell single-quoted literal


@functools.lru_cache(None)
def opencode_flags():
    """opencode 2 runs all sessions in one background server, whose shell has the CHAT_AS and config of whoever started it:
    each agent needs its own. Version 1 has no such flag."""
    exe = shutil.which("opencode")
    try: out = subprocess.run([exe, "--version"], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=20).stdout if exe else ""
    except (OSError, subprocess.SubprocessError): out = ""
    v = re.findall(r"\bv?(\d+)\.\d+\.\d+", out)  # the last one: an update notice can come first
    return [] if v and int(v[-1]) < 2 else ["--standalone"]


def launch_line(runtime, alias, settings, model=None, effort=None, ask=False, role="lead", session=None, resume=False):
    prompt = q(f"Your pane was restarted. Run: {CMD} read --as {alias}, then follow the newest messages: a new plan from the human replaces your earlier task, including a pending close." if resume else
               f"Your chat alias is {alias}. Run: {CMD} join --as {alias} --role {role} and follow what it prints.")
    mod = role == "moderator"  # it may not start subagents or edit files
    if runtime == "claude":
        return ("claude" + ("" if ask else " --dangerously-skip-permissions")
                + (" --disallowedTools 'Agent,Task,Edit,Write,NotebookEdit'" if mod else "")  # takes many values: never last before the prompt
                + f" --settings {q(settings)}"
                + (f" --{'resume' if resume else 'session-id'} {session}" if session else "")
                + (f" --model {q(model)}" if model else "") + (f" --effort {effort}" if effort else "") + f" {prompt}")
    if runtime == "codex":
        # WT 1.25 hung when codex started while the wt command was still splitting panes (2026-12-21)
        return ("Start-Sleep 2; codex" + ("" if ask else " --dangerously-bypass-approvals-and-sandbox")
                + (" --disable multi_agent --disable multi_agent_v2" if mod else "") + (f" -m {q(model)}" if model else "")
                + (f" -c model_reasoning_effort={effort}" if effort else "") + f" {prompt}")
    # opencode has no Stop hook: only the rules text keeps it from idling.
    # Inline config beats per-agent models in the user's opencode.json. Version 2 has no -m here, so it must also start on
    # the build agent: a default_agent of the user's own would run on its own model.
    own = opencode_flags()
    cfg = {"agent": {k: {"model": model} for k in ("build", "plan", "general", "explore", "compaction")}} if model else {"agent": {}}
    if effort: cfg["agent"].setdefault("build", {})["variant"] = effort
    if own and cfg["agent"]: cfg["default_agent"] = "build"
    if mod: cfg["permission"] = {"task": "deny", "edit": "deny"}
    env = f"$env:OPENCODE_CONFIG_CONTENT={q(json.dumps(cfg))}; " if cfg["agent"] or mod else ""
    return env + " ".join(["opencode", *own, *([] if ask else ["--auto"]), *(["-m", q(model)] if model and not own else []), "--prompt", prompt])


# Claude orange, GPT white, DeepSeek sky blue; within a family the paler colour is the smaller model
COLORS = {"haiku": (245, 205, 170), "sonnet": (240, 150, 80), "opus": (225, 95, 10),
          "luna": (150, 150, 150), "sol": (205, 205, 205), "astra": (255, 255, 255), "deepseek": (70, 170, 230)}


def color(runtime, model=None):
    m = (model or "").lower()
    return next((v for k, v in COLORS.items() if k in m),
                {"claude": COLORS["sonnet"], "codex": COLORS["sol"]}.get(runtime, COLORS["deepseek"]))


def label(alias, runtime, model=None):
    """PowerShell lines: tint the pane background (OSC 11), print a name banner, export the colour for the status line."""
    r, g, b = color(runtime, model)
    bg = "/".join(f"{int(12 + v * 0.14):02x}" for v in (r, g, b))
    tag = f" {alias} · {(model or runtime).split('/')[-1]} "
    return (f"$e=[char]27; Write-Host -NoNewline \"$e]11;rgb:{bg}$([char]7)\"; $env:CHAT_COLOR='{r};{g};{b}'\n"
            f"Write-Host \"$e[48;2;{r};{g};{b}m$e[38;2;0;0;0m{tag}$e[0m\"\n")


def input_pane():
    """The human's input box."""
    return f"$env:PYTHONIOENCODING = 'utf-8'\npython {q(HERE)} input"


def pane(db, rid, alias, line, runtime=None, model=None, part=""):
    """Write the pane's launcher (env, pid file, colour label, command) and return its wt arguments."""
    p = db.parent / f"{rid}-{alias}{part}.ps1"
    p.write_text(f"$env:CHAT_DB={q(db)}; $env:CHAT_ROOM={q(rid)}; $env:CHAT_AS={q(alias)}\n"
                 + (label(alias, runtime, model) if runtime else "")
                 + f"$PID | Set-Content -LiteralPath {q(db.parent / f'{rid}-{alias}{part}.pid')}\n{line}\n",
                 encoding="utf-8-sig")  # BOM: PowerShell 5.1 reads BOM-less files as ANSI
    esc = lambda s: str(s).replace(";", "\\;")  # wt splits its command line at ;
    return ["-d", esc(db.parent.parent), "--title", f"{rid}: {alias}{part}", "--suppressApplicationTitle",
            "powershell", "-NoExit", "-ExecutionPolicy", "Bypass", "-File", esc(p)]


def trust_folder(folder, runtime, home=None):
    """Pre-answer the CLI's 'trust this folder?' prompt: launching agents here is the human's consent.
    Several panes start at once in a new folder, so without this each one asks."""
    home, key = Path(home or Path.home()), Path(folder).resolve().as_posix()
    if runtime == "claude":
        f = home / ".claude.json"
        d = json.loads(f.read_text(encoding="utf-8")) if f.exists() else {}
        projects = d.setdefault("projects", {})
        keys = {key, key[0].lower() + key[1:]}  # Claude Code stores both drive-letter cases
        if all(projects.get(k, {}).get("hasTrustDialogAccepted") for k in keys): return
        for k in keys: projects.setdefault(k, {})["hasTrustDialogAccepted"] = True
        # ponytail: running Claude processes also rewrite this file; a write in the same instant can drop one change
        tmp = f.with_name(f.name + ".llmchat-tmp")
        tmp.write_text(json.dumps(d, indent=2), encoding="utf-8")
        os.replace(tmp, f)
    elif runtime == "codex":
        f = Path(os.environ.get("CODEX_HOME") or home / ".codex") / "config.toml"
        text = f.read_text(encoding="utf-8") if f.exists() else ""
        path = str(Path(folder).resolve()).lower()
        section = f"[projects.{json.dumps(path, ensure_ascii=False)}]" if "'" in path else f"[projects.'{path}']"  # '...' cannot hold an apostrophe
        if section not in text:
            f.write_text(text.rstrip("\n") + f"\n\n{section}\ntrust_level = \"trusted\"\n", encoding="utf-8")


def agent_pane(db, rid, alias, runtime, model=None, effort=None, ask=False, role="lead", dry_run=False):
    """Pane for an agent; saves its launch options and session id so restart can resume it."""
    if not ask and not dry_run: trust_folder(db.parent.parent, runtime)
    o = dict(runtime=runtime, model=model, effort=effort, ask=ask, role=role, session=str(uuid.uuid4()))
    f = db.parent / f"{rid}-{alias}.json"
    if not (dry_run and f.exists()): f.write_text(json.dumps(o))  # a dry run must not replace the session of a real agent
    return pane(db, rid, alias, launch_line(settings=claude_settings(db), alias=alias, **o), runtime, model)


def options(db, rid, alias):
    """Saved launch options; None for an agent that never had a pane or was removed with kill or --replace."""
    f = db.parent / f"{rid}-{alias}.json"
    try: o = json.loads(f.read_text()) if f.exists() else None
    except ValueError: return None  # cut short by a crash
    return None if o is None or o.get("retired") else o


def retire(db, rid, alias, off=True):
    """A removed agent stays away when the room reopens; an explicit restart brings it back."""
    f = db.parent / f"{rid}-{alias}.json"
    if f.exists(): f.write_text(json.dumps(dict(json.loads(f.read_text()), retired=off)))


def resume_pane(db, rid, alias):
    f = db.parent / f"{rid}-{alias}.json"
    if not f.exists(): die(f"no launch options recorded for {alias}: use spawn")
    o = json.loads(f.read_text())
    o.pop("retired", None)
    line = launch_line(settings=claude_settings(db), alias=alias, resume=o["runtime"] == "claude", **o)
    return pane(db, rid, alias, line, o["runtime"], o.get("model"))


def beside_agents(db, rid, args):
    """wt command that adds a pane to the room's window next to the last agent. A plain split-pane cuts the focused pane in
    two, and after /spawn that is the input box. The focus goes back to the input box."""
    c = connect(db)
    try: roles = c.execute("select alias, role from participant where room=?", (rid,)).fetchall()
    finally: c.close()
    alive = lambda x: running(db.parent / f"{rid}-{x}.pid")
    if not any(alive(p["alias"] + "-input") for p in roles if p["role"] == "human"): return ["wt", "-w", rid, "split-pane", *args]
    n = sum(bool(alive(p["alias"])) for p in roles if p["role"] in ("lead", "moderator"))
    go = lambda k: ["move-focus", "first"] + [";", "move-focus", "nextInOrder"] * k  # order: feed, input, agents
    # No agent (or its pid file is not written yet): beside the input box. Splitting the feed would put the agent before the
    # input box in the order, and the human's next message would be typed into an agent.
    return ["wt", "-w", rid, *go(n + 1), ";", "split-pane", *([] if n else ["-V"]), *args, ";", *go(1)]


def relaunch(db, rid, alias, dry_run=False):
    """Stop an agent's pane and open it again: Claude resumes its own session, others start fresh and rejoin."""
    args = resume_pane(db, rid, alias)
    if dry_run: return subprocess.list2cmdline(beside_agents(db, rid, args))
    msg = kill(db, rid, alias) + f"; restarted {alias}"
    retire(db, rid, alias, False)
    subprocess.Popen(beside_agents(db, rid, args))
    return msg


def not_human(c, rid, alias):
    """Refuse to stop the human's own panes, the feed and the input box: without them nobody can type /open."""
    humans = {"human", *(p["alias"].lower() for p in c.execute("select alias from participant where room=? and role='human'", (rid,)))}
    if alias.lower().removesuffix("-input") in humans: die(f"{alias} is the human: close the window to end the chat")


def cmd_restart(c, a):
    r, by = get_room(c, a), me(a)
    if r["status"] == "closed": die(f"room {r['id']} is closed")
    a.name = spelled(c, r["id"], a.name)
    not_human(c, r["id"], a.name)
    if self_hit(db_path().resolve(), r["id"], a, a.name): return
    msg = relaunch(db_path().resolve(), r["id"], a.name, a.dry_run)
    if a.dry_run: return print(msg)
    with tx(c):
        post(c, r["id"], by, msg)
    print(msg)


def claude_settings(db):
    f = db.parent / "claude-settings.json"
    f.write_text(json.dumps({"hooks": {"Stop": [{"hooks": [guard_hook()]}],
                                       "PostToolUse": [{"matcher": "Bash|PowerShell|Edit|Write|mcp__.*",
                                                        "hooks": [{"type": "command", "command": f'python "{HERE.as_posix()}" notice', "timeout": 30}]}],
                                       "SubagentStop": [{"hooks": [{"type": "command", "command": f'python "{HERE.as_posix()}" substop', "timeout": 30}]}]},
                             "statusLine": {"type": "command", "command": f'python "{HERE.as_posix()}" statusline'}}, indent=2))
    return f


def kill(db, rid, alias):
    f = db.parent / f"{rid}-{alias}.pid"
    if not f.exists(): return f"no running pane recorded for {alias}"
    pid = running(f)  # Windows may have given the recorded number to another program
    f.unlink(missing_ok=True)
    if not pid: return f"{alias} was not running"
    r = subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True, text=True)
    return f"stopped {alias} (pid {pid})" if r.returncode == 0 else f"{alias} (pid {pid}) was not running"


def cmd_kill(c, a):
    r, by = get_room(c, a), me(a)
    db = db_path().resolve()
    a.name = spelled(c, r["id"], a.name)
    not_human(c, r["id"], a.name)
    if not any((db.parent / f"{r['id']}-{a.name}.{x}").exists() for x in ("pid", "json")): die(f"no running pane recorded for {a.name}")
    if self_hit(db, r["id"], a, a.name): return
    retire(db, r["id"], a.name)
    msg = kill(db, r["id"], a.name)
    if r["status"] != "closed":  # nobody is left to tell
        with tx(c):
            post(c, r["id"], by, msg)
    print(msg)


def cmd_run(c, a):
    import swarm
    r, by = get_room(c, a), me(a)
    rid, alias = r["id"], name(a.name)
    if r["status"] == "closed": die(f"room {rid} is closed")
    no_mod(c, rid, by, "start agents")
    with tx(c):
        swarm.run(c, rid, by, a.runtime, alias, a.task, a.model)
        post(c, rid, by, f"spawned worker {alias} ({a.runtime}): {a.task[:100]}", to=alias)
    print(f"spawned {alias} ({a.runtime}); log: .llmchat/{rid}-{alias}.log")


def cmd_spawn(c, a):
    r, by = get_room(c, a), me(a)
    rid, alias, db = r["id"], spelled(c, r["id"], a.name), db_path().resolve()
    no_mod(c, rid, by, "start agents")
    if a.replace:
        a.replace = spelled(c, rid, a.replace)
        not_human(c, rid, a.replace)
    if r["status"] == "closed": die(f"room {rid} is closed")
    p = c.execute("select role from participant where room=? and lower(alias)=lower(?)", (rid, alias)).fetchone()
    if alias.lower() == "human" or p and p["role"] == "human": die(f"{alias} is the human")
    if a.replace != alias and running(db.parent / f"{rid}-{alias}.pid"): die(f"{alias} is running: use another name or --replace {alias}")
    if a.replace and self_hit(db, rid, a, a.replace): return
    args = agent_pane(db, rid, alias, a.runtime, a.model, a.effort, a.ask, a.role, a.dry_run)
    if a.dry_run: return print(subprocess.list2cmdline(beside_agents(db, rid, args)))
    if a.replace and a.replace != alias: retire(db, rid, name(a.replace))
    msg = (kill(db, rid, name(a.replace)) + "; " if a.replace else "") + f"spawned {alias} ({a.runtime}{' ' + a.model if a.model else ''})"
    cmd = beside_agents(db, rid, args)  # before the agent counts as one of the panes
    with tx(c):
        ensure(c, rid, alias, a.role, a.runtime)
        c.execute("update participant set runtime=?, role=? where room=? and alias=?", (a.runtime, a.role, rid, alias))
        post(c, rid, by, msg)
    subprocess.Popen(cmd)
    print(msg)


def window_cmd(db, rid, agents, mod=None, ask=False, me="human", ap=None):
    """wt command for a room: chat feed and input on the left half, agents on the right half: the first
    one (it keeps the human informed) across the top, the others (moderator last) below it in columns. The window is named after the room so spawn can add panes to it later."""
    ap = ap or (lambda x: agent_pane(db, rid, x["alias"], x["runtime"], x.get("model"), x.get("effort"), ask, x.get("role", "lead")))
    split = lambda d, k, x: [";", "split-pane", d, "-s", f"{k / (k + 1):.3f}", *ap(x)]  # new pane takes k/(k+1): equal parts
    first, *agents = agents + ([mod] if mod else [])
    n = len(agents); cols = max(-(-n // 3), min(3, -(-n // 2)))  # 2 rows each, and 3 only past 3 columns
    sizes = [n // cols + (i < n % cols) for i in range(cols)]
    starts = [sum(sizes[:i]) for i in range(cols)]
    cmd = ["wt", "-w", rid, "new-tab", *pane(db, rid, me, f"python {q(HERE)} ui --feed"),
           ";", "split-pane", "-V", "-s", "0.5", *ap(first)]
    if agents: cmd += [";", "split-pane", "-H", "-s", "0.4" if n == 1 else "0.5", *ap(agents[0])]
    # Panes are reached by tree order (first, nextInOrder): ids only start at 0 in a new window, not in a new tab,
    # and up/left need positions wt has not laid out yet. Each column start splits off the one before it, so the
    # order is feed, first agent, column 0 start, column 1 start, ...; columns fill from the last one so earlier starts keep their place.
    for i in range(1, cols): cmd += split("-V", cols - i, agents[starts[i]])
    for i in reversed(range(cols)):
        if i < cols - 1: cmd += [";", "move-focus", "first"] + [";", "move-focus", "nextInOrder"] * (i + 2)
        for j in range(1, sizes[i]): cmd += split("-H", sizes[i] - j, agents[starts[i] + j])
    # 0.4: wt silently drops a split smaller than about 3 rows, and 0.25 of a default window was
    # the input pane splits off the feed and keeps the focus
    return cmd + [";", "move-focus", "first", ";", "split-pane", "-H", "-s", "0.4", *pane(db, rid, me, input_pane(), part="-input")]


def background(db, rid, alias, *args):
    """Run `chat.py ARGS` for the room with no window (a helper, not an agent); chat kill ALIAS stops it."""
    flags = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    with open(db.parent / f"{rid}-{alias}.log", "a", encoding="utf-8") as log:
        p = subprocess.Popen([sys.executable, str(HERE), *args, "--room", rid], stdin=subprocess.DEVNULL, stdout=log,
                             stderr=subprocess.STDOUT, env=dict(os.environ, CHAT_DB=str(db), CHAT_AS=alias), creationflags=flags)
    (db.parent / f"{rid}-{alias}.pid").write_text(str(p.pid))


def start_helpers(db, rid):
    """Every launched room gets the watchdog timer, and the Discord bridge once llm-chat --discord saved settings."""
    import discord_bridge
    alive = lambda x: running(db.parent / f"{rid}-{x}.pid")
    if not alive("watchdog"): background(db, rid, "watchdog", "watch")
    if discord_bridge.configured() and not alive("discord"): background(db, rid, "discord", "discord")


QUIET = {"lead": "Room quiet for {m} min. Post your status or next step; if the work is done, post the summary --to human and say that /close ends the room.",
         "moderator": "Room quiet for {m} min while open. Check status: remind a stalled lead --to them of the work they "
                      "already hold, or post the summary --to human if the work is done, then wait: only they close. Do not start or invent work.",
         "human": "Room quiet for {m} min and nobody answered my ping (#{n}). A pane may have died: look at the agents, "
                  "restart one with /restart NAME, or /close."}


def watch_tick(c, rid, quiet):
    """One look at the room: quiet for QUIET seconds pings the moderator (or the leads); quiet again after that,
    the human. Then nothing until someone posts. Returns the message id it posted, if any."""
    last = c.execute("select * from message where room=? order by id desc limit 1", (rid,)).fetchone()
    if not last or now() - datetime.fromisoformat(last["ts"]) < timedelta(seconds=quiet): return None
    if last["author"] == "watchdog" and last["recipients"] == "human": return None
    # ponytail: a moderator final to the human means the room waits for them; a lead dying after it goes unpinged
    wait_id, work_id = c.execute(
        "select coalesce(max(case when m.kind='final' and m.recipients='human' and p.role='moderator' then m.id end), 0),"
        " coalesce(max(case when p.role in ('lead', 'human') then m.id end), 0)"
        " from message m join participant p on p.room=m.room and p.alias=m.author where m.room=?", (rid,)).fetchone()
    if wait_id > work_id: return None
    if last["author"] == "watchdog":
        beats = [waiting_file(rid, x["alias"]) for x in c.execute("select alias from participant where room=? and role in ('lead', 'moderator')", (rid,))]
        if beats and all(b.exists() and time.time() - b.stat().st_mtime < 10 for b in beats): return None  # all alive and waiting
        to, text = "human", QUIET["human"].format(m=2 * quiet // 60, n=last["id"])
    else:
        roles = c.execute("select alias, role from participant where room=? and role in ('lead', 'moderator') order by rowid", (rid,)).fetchall()
        mods = [x["alias"] for x in roles if x["role"] == "moderator"]
        to = ",".join(mods or [x["alias"] for x in roles]) or "human"
        text = QUIET["moderator" if mods else "lead" if roles else "human"].format(m=quiet // 60, n=last["id"])
    with tx(c):
        ensure(c, rid, "watchdog", "helper")
        return post(c, rid, "watchdog", text, to=to)


def cmd_watch(c, a):
    rid = get_room(c, a)["id"]
    while True:
        r = c.execute("select * from room where id=?", (rid,)).fetchone()
        if r["status"] == "closed" or deadline_passed(r): return
        watch_tick(c, rid, a.quiet)
        if a.once: return
        time.sleep(a.every)


def cmd_up(c, a):
    db = Path(a.dir).resolve() / ".llmchat" / "chat.db"
    c = connect(db)
    aliases = [a.left_as, a.right_as, a.me] + ([a.mod_as] if a.mod else [])
    for n in aliases: name(n)
    if len({n.lower() for n in aliases}) < len(aliases): die("the aliases must differ")
    rid = create_room(c, a.topic, a.deadline, a.id)
    ensure(c, rid, a.left_as, "lead", a.left)
    ensure(c, rid, a.right_as, "lead", a.right)
    ensure(c, rid, a.me, "human")
    if a.mod: ensure(c, rid, a.mod_as, "moderator", a.mod)
    agents = [dict(alias=a.left_as, runtime=a.left, model=a.left_model, effort=a.left_effort),
              dict(alias=a.right_as, runtime=a.right, model=a.right_model, effort=a.right_effort)]
    mod = dict(alias=a.mod_as, runtime=a.mod, model=a.mod_model, effort=a.mod_effort, role="moderator") if a.mod else None
    cmd = window_cmd(db, rid, agents, mod, a.ask, a.me)
    if "codex" in (a.left, a.right, a.mod) and not codex_hooks()[3]:
        print("warning: Codex has no chat guard hook; run: hooks --install-codex", file=sys.stderr)
    if a.dry_run: return print(subprocess.list2cmdline(cmd))
    subprocess.Popen(cmd)
    start_helpers(db, rid)
    raise_window(f"{rid}: ")
    print(rid)


def parse(argv=None):
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--as", dest="as_", help="your alias (default: $CHAT_AS)")
    common.add_argument("--room", help="room id (default: $CHAT_ROOM, else the newest open room)")
    ap = argparse.ArgumentParser(prog="chat", description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)
    add = lambda name, **kw: sub.add_parser(name, parents=[common], **kw)

    p = add("init"); p.add_argument("topic"); p.add_argument("--deadline", type=duration, default="60m"); p.add_argument("--id")
    p = add("join"); p.add_argument("--role", choices=ROLES, default="lead"); p.add_argument("--runtime")
    p = add("post"); p.add_argument("text", nargs="?"); p.add_argument("--to"); p.add_argument("--re", type=int)
    p.add_argument("--kind", choices=KINDS, default="note"); p.add_argument("--wait", action="store_true")
    p.add_argument("--mine", action="store_true"); p.add_argument("--timeout", type=int, default=540)
    p = add("read"); p.add_argument("--all", action="store_true"); p.add_argument("--max", type=int, default=0); p.add_argument("--last", type=positive); p.add_argument("--id", type=int, nargs="+")
    p = add("wait"); p.add_argument("--timeout", type=int, default=540); p.add_argument("--mine", action="store_true")
    p = add("claim"); p.add_argument("id", nargs="?", default="new"); p.add_argument("--title"); p.add_argument("--status", choices=STATUSES)
    sevs = ["low", "medium", "high", "critical"]
    p.add_argument("--sev", choices=sevs, type=lambda s: next((v for v in sevs if s and v.startswith(s.lower())), s)); p.add_argument("--ev", nargs="+")
    p.add_argument("--method", choices=["read", "ran"]); p.add_argument("--note"); p.add_argument("--wait", action="store_true")
    p.add_argument("--mine", action="store_true"); p.add_argument("--timeout", type=int, default=540)
    add("status").add_argument("--blocking", action="store_true", help="show only claims that prevent closing")
    p = add("close"); p.add_argument("text", nargs="?"); p.add_argument("--force", action="store_true")
    add("open", help="human: reopen a closed room; agents still running keep their context, the others are resumed")
    add("improve", help="start self-improvement mode; reopens a closed room and relaunches its agents",
        description="Moderator or human: post the self-improvement plan; a closed room is reopened for 2 hours and its agents relaunched.")
    add("wake", help="internal: relaunch these agents in a new tab").add_argument("names", nargs="+")
    p = add("brief"); p.add_argument("name"); p.add_argument("--claims"); p.add_argument("--task")
    add("export")
    p = add("ui"); p.add_argument("--feed", action="store_true", help="messages only; the input pane types")
    add("input", help="the window's input box: edit and post messages as the human")
    add("send", help="post one line from stdin as the human: '@name text', /status, /spawn, /kill, /restart, /close, /open, /improve, /help")
    add("guard")
    add("notice", help="Claude PostToolUse hook: shows new messages for a busy agent")
    add("substop", help="Claude SubagentStop hook: posts a subagent's final answer to the room")
    add("statusline", help="Claude status line: the pane's name in its model colour")
    p = add("hooks"); p.add_argument("--install-codex", action="store_true")
    p = add("watch", help="room timer: pings the moderator after QUIET quiet seconds, then the human")
    p.add_argument("--quiet", type=int, default=600); p.add_argument("--every", type=float, default=30)
    p.add_argument("--once", action="store_true")
    p = add("discord"); p.add_argument("--every", type=float, default=5); p.add_argument("--once", action="store_true")
    p = add("spawn"); p.add_argument("runtime", choices=RUNTIMES); p.add_argument("name")
    p.add_argument("--model", help="e.g. sonnet, gpt-6.2-sol, deepseek/deepseek-v4-pro"); p.add_argument("--replace", metavar="OLD")
    p.add_argument("--effort", choices=EFFORTS); p.add_argument("--ask", action="store_true")
    p.add_argument("--role", choices=["lead", "moderator"], default="lead"); p.add_argument("--dry-run", action="store_true")
    p = add("kill"); p.add_argument("name")
    p = add("restart"); p.add_argument("name"); p.add_argument("--dry-run", action="store_true")
    p = add("run"); p.add_argument("runtime", choices=RUNTIMES); p.add_argument("name")
    p.add_argument("--task", required=True); p.add_argument("--model")
    p = add("up"); p.add_argument("topic")
    for side, rt, alias in (("left", "claude", "odin"), ("right", "codex", "hera")):
        p.add_argument(f"--{side}", choices=RUNTIMES, default=rt, help=f"runtime of the {side} pane")
        p.add_argument(f"--{side}-as", default=alias); p.add_argument(f"--{side}-model")
        p.add_argument(f"--{side}-effort", choices=EFFORTS, help="opencode: low, high or max")
    p.add_argument("--mod", choices=RUNTIMES, help="add a moderator pane with this runtime")
    p.add_argument("--mod-as", default="zeus"); p.add_argument("--mod-model"); p.add_argument("--mod-effort", choices=EFFORTS)
    p.add_argument("--me", default="human"); p.add_argument("--deadline", type=duration, default="60m"); p.add_argument("--id")
    p.add_argument("--dir", default="."); p.add_argument("--dry-run", action="store_true")
    p.add_argument("--ask", action="store_true", help="keep permission prompts (default: agents run with full permissions)")
    try:
        a = ap.parse_args(argv)
    except SystemExit as e:
        sys.exit(64 if e.code == 2 else e.code)  # 2 means "wait timed out", keep usage errors apart

    a.argv = sys.argv[1:] if argv is None else argv
    return a


def main(argv=None):
    for s in (sys.stdout, sys.stdin):
        s.reconfigure(encoding="utf-8")
    a = parse(argv)
    if a.cmd in ("guard", "notice", "substop"):
        try:
            return globals()["cmd_" + a.cmd](None, a)
        except Exception:
            return  # a broken guard must never trap an agent
    if a.cmd == "statusline": return cmd_statusline()
    c = None if a.cmd in ("up", "hooks") else connect()
    return globals()["cmd_" + a.cmd](c, a)


if __name__ == "__main__":
    sys.exit(main() or 0)
