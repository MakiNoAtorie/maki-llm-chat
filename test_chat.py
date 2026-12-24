"""Self-check for chat.py: python test_chat.py"""
import contextlib, io, json, os, re, subprocess, sys, tempfile, time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

CHAT = str(Path(__file__).with_name("chat.py"))
ENV = dict(os.environ, CHAT_DB=str(Path(tempfile.mkdtemp()) / ".llmchat" / "chat.db"), PYTHONUTF8="1")
ENV.pop("CHAT_AS", None); ENV.pop("CHAT_ROOM", None)
FAKE_HOME = tempfile.mkdtemp()  # launches record folder trust in ~/.claude.json; never touch the real one
ENV.update(USERPROFILE=FAKE_HOME, HOME=FAKE_HOME, CODEX_HOME=str(Path(FAKE_HOME) / ".codex"))


def run(*args, who=None, stdin="", cwd=None, **env):
    e = dict(ENV, **env)
    if who: e["CHAT_AS"] = who
    p = subprocess.run([sys.executable, CHAT, *args], input=stdin, capture_output=True, text=True, encoding="utf-8",
                       env=e, cwd=cwd)
    return p.returncode, p.stdout + p.stderr


def spawn(*args, who):
    return subprocess.Popen([sys.executable, CHAT, *args], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                            encoding="utf-8", env=dict(ENV, CHAT_AS=who))


def history(room):
    out = run("read", "--all", "--room", room, who="obs")[1]
    return {int(i): (kind or "note", body) for i, kind, body in re.findall(r"^#(\d+) [^\n]*?(?:\[(\w+)\][^\n]*)?\n(.*)", out, re.M)}


def test_concurrent():
    run("init", "conc", "--id", "conc")
    ps = [spawn("post", f"payload-{i}", "--room", "conc", who=f"w{i}") for i in range(8)]
    res = [(p.wait(timeout=60), p.stdout.read().strip()) for p in ps]
    assert all(rc == 0 for rc, _ in res) and len({o for _, o in res}) == 8, res
    h = history("conc")
    assert all(h[int(o)][1] == f"payload-{i}" for i, (_, o) in enumerate(res)), (res, h)
    assert sorted(b for _, b in h.values()) == [f"payload-{i}" for i in range(8)], h

    # post/close race: close is atomic with the status check in post
    run("init", "race", "--id", "race")
    run("join", "--role", "moderator", "--room", "race", who="mod")
    ps = []
    for i in range(6):
        if i == 3: closer = spawn("close", "--room", "race", who="human")
        ps.append(spawn("post", f"racer-{i}", "--room", "race", who=f"r{i}"))
    assert (closer.wait(timeout=60), closer.stdout.read()) == (0, "closed\n")
    res = [(p.wait(timeout=60), p.stdout.read()) for p in ps]
    rc, out = run("post", "after-close", "--room", "race", who="late")
    assert rc == 1 and "is closed" in out, out
    h = history("race")
    closes = [i for i, (k, _) in h.items() if k == "close"]
    assert len(closes) == 1 and max(h) == closes[0], h
    bodies = [b for _, b in h.values()]
    assert "after-close" not in bodies, h
    for i, (rc, o) in enumerate(res):
        if rc == 0: assert h[int(o)][1] == f"racer-{i}" and int(o) < closes[0], (i, o, h)
        else: assert rc == 1 and "is closed" in o and f"racer-{i}" not in bodies, (i, rc, o, h)


def test_cursors():
    run("init", "cursors", "--id", "cur")
    for w in ("a", "b", "c"): run("join", "--room", "cur", who=w)
    run("post", "from-a", "--room", "cur", who="a")
    run("post", "to-c", "--to", "c", "--room", "cur", who="b")
    out = run("read", "--room", "cur", who="a")[1]
    assert "to-c" in out and "from-a" not in out, out  # own posts skipped, addressed posts visible to all
    out = run("read", "--room", "cur", who="b")[1]
    assert "from-a" in out and "to-c" not in out, out
    out = run("read", "--room", "cur", who="c")[1]
    assert "from-a" in out and "b -> c" in out, out
    assert all(run("read", "--room", "cur", who=w)[1].strip() == "(no new messages)" for w in "abc")
    run("post", "fresh", "--room", "cur", who="b")
    out = run("read", "--all", "--room", "cur", who="a")[1]
    assert "from-a" in out and "to-c" in out and "fresh" in out, out
    assert run("read", "--room", "cur", who="a")[1].strip() == "(no new messages)"
    run("post", "later", "--room", "cur", who="c")
    out = run("read", "--room", "cur", who="a")[1]
    assert "later" in out and "to-c" not in out, out


def test_resolution():
    db = str(Path(tempfile.mkdtemp()) / "x.db")
    for r in ("r1", "r2"): run("init", r, "--id", r, CHAT_DB=db)
    for r in ("r1", "r2"): run("join", "--room", r, who="x", CHAT_DB=db)
    run("init", "r3", "--id", "r3", CHAT_DB=db)  # newer, but x never joined it
    run("init", "r4", "--id", "r4", CHAT_DB=db)
    run("join", "--room", "r4", who="x", CHAT_DB=db)
    assert run("close", "--room", "r4", who="human", CHAT_DB=db) == (0, "closed\n")  # newest joined, but closed
    run("post", "auto", who="x", CHAT_DB=db)
    run("post", "env", who="x", CHAT_DB=db, CHAT_ROOM="r1")
    run("post", "flag", "--room", "r2", who="x", CHAT_DB=db, CHAT_ROOM="r1")
    r1 = run("read", "--all", "--room", "r1", who="y", CHAT_DB=db)[1].splitlines()
    r2 = run("read", "--all", "--room", "r2", who="y", CHAT_DB=db)[1].splitlines()
    assert "env" in r1 and "auto" not in r1 and "flag" not in r1, r1
    assert "auto" in r2 and "flag" in r2 and "env" not in r2, r2
    rc, out = run("post", "x", "--room", "nope", who="x", CHAT_DB=db)
    assert rc == 1 and "no room nope" in out, out
    assert "no room r1" in run("read", "--room", "r1", who="y")[1]  # default CHAT_DB never saw r1
    root = Path(tempfile.mkdtemp())
    nested = root / "a" / "b"
    nested.mkdir(parents=True)
    run("init", "anc", "--id", "anc", CHAT_DB="", cwd=root)
    rc, out = run("post", "deep", "--room", "anc", who="z", CHAT_DB="", cwd=nested)
    assert rc == 0 and (root / ".llmchat" / "chat.db").is_file() and not (nested / ".llmchat").exists(), out


def main():
    rc, room = run("init", "PR 70 review", "--deadline", "30m")
    room = room.strip()
    assert rc == 0 and room == "pr-70-review", room
    for who in ("odin", "hera"):
        rc, out = run("join", who=who)
        assert rc == 0 and "NEVER end your turn idle" in out and "call them Dev" in out, out

    # wait wakes up on a new message, no polling by the agent
    w = subprocess.Popen([sys.executable, CHAT, "wait", "--timeout", "20"], stdout=subprocess.PIPE, text=True,
                         encoding="utf-8", env=dict(ENV, CHAT_AS="hera"))
    time.sleep(1.5)
    t = time.monotonic()
    run("post", "--to", "hera", "--kind", "position", who="odin", stdin="naïve → check ✓\n")
    out, _ = w.communicate(timeout=10)
    assert w.returncode == 0 and "naïve → check ✓" in out and "odin -> hera [position]" in out, out
    assert time.monotonic() - t < 3

    assert run("wait", "--timeout", "1", who="hera")[0] == 2
    assert "OWES REPLY" in run("status")[1]

    # guard: no alias -> silent allow; unread -> block with read; else block with wait; 3 strikes -> allow
    assert run("guard", stdin="{}") == (0, "")
    run("post", "hi hera", who="odin")
    rc, out = run("guard", who="hera", stdin="{}")
    assert rc == 0 and json.loads(out)["decision"] == "block" and "unread" in out, out
    run("read", who="hera")
    run("post", "status update for nobody", who="odin")  # not a ping: guard says wait, not read
    blocks = [run("guard", who="hera", stdin="{}")[1] for _ in range(4)]
    assert "read its output first" in blocks[0], blocks[0]
    assert all('"block"' in b and " wait " in b for b in blocks[:3]) and blocks[3] == "", blocks
    assert '"block"' in run("guard", who="hera", stdin="{}")[1]  # strikes reset after allowing

    # claims gate closing
    run("claim", "C1", "--title", "culling inverted", "--sev", "hi", "--ev", "a.cpp:10", "--method", "read", who="odin")
    assert "culling inverted" in run("status", "--blocking")[1]
    rc, out = run("claim", "C1", "--title", "other finding", who="hera")  # taken id: fresh id, not an error
    assert rc == 0 and out.startswith("C2 #"), out
    assert run("claim", "--title", "no id given", who="hera")[1].startswith("C3 #")
    assert "max 100" in run("claim", "--title", "x" * 101, who="hera")[1]
    run("claim", "C2", "--status", "dropped", who="hera"); run("claim", "C3", "--status", "dropped", who="hera")
    run("claim", "C1", "--status", "disputed", "--ev", "b.cpp:2", who="hera")
    assert "disputed" in run("status")[1] and "a.cpp:10, b.cpp:2" in run("status")[1]
    assert "a.cpp:10, b.cpp:2" in run("status", "--blocking")[1]
    run("join", "--role", "moderator", who="zeus")
    assert "only the human can close" in run("close", "--force", who="odin")[1]
    run("init", "unrelated", "--id", "other")  # a closed room must not hand its agents over to this one
    rc, out = run("close", "--room", room, who="human")
    assert rc == 1 and "C1" in out, out
    assert "needs a run" in run("claim", "C1", "--status", "agreed", who="hera")[1]  # method is still read
    run("claim", "C1", "--status", "agreed", "--method", "ran", who="hera")
    assert "already exists as agreed" in run("claim", "C1", "--title", "other", who="odin")[1]  # a settled id is not reused
    assert "culling inverted" in run("status", "--room", room)[1]
    assert run("status", "--room", room, "--blocking")[1].rstrip().endswith("blocking claims:")
    assert run("close", "done", "--room", room, who="human") == (0, "closed\n")
    run("init", "post close", "--id", "pc")
    run("join", "--role", "moderator", "--room", "pc", who="zeus")
    assert run("post", "final", "--kind", "close", "--room", "pc", who="lead2")[0] == 0  # a lead's [close] is only a marker
    assert "closed" not in run("status", "--room", "pc")[1].split("\n")[0]
    assert run("post", "bye", "--kind", "close", "--room", "pc", who="human") == (0, "closed\n")
    assert "is closed" in run("post", "late", "--room", "pc", who="lead2")[1]
    run("init", "human can close", "--id", "hc")
    assert run("close", "--room", "hc", who="human") == (0, "closed\n")
    rc, out = run("wait", who="hera")
    assert rc == 4 and "[close]" in out, out  # final batch comes with the terminal code
    assert run("wait", who="hera")[0] == 4
    assert "is closed" in run("post", "late", who="odin")[1]
    assert "is closed" in run("claim", "C1", "--status", "open", who="odin")[1]
    assert run("guard", who="hera", stdin="{}") == (0, "")

    # deadline passed -> wait 3, guard allows
    run("init", "short", "--deadline", "1s", "--id", "short")
    run("join", who="odin", CHAT_ROOM="short")
    time.sleep(1.2)
    run("post", "still talking", who="odin", CHAT_ROOM="short")
    rc, out = run("wait", who="hera", CHAT_ROOM="short")
    assert rc == 3 and "still talking" in out, out  # traffic cannot outrun the deadline
    assert run("guard", who="hera", stdin="{}", CHAT_ROOM="short") == (0, "")

    assert run("init", "x", "--deadline", "0s")[0] == 64  # usage errors must not look like a wait timeout
    assert "bad alias" in run("post", "x", "--room", "short", who="../evil")[1]
    rc, out = run("export", "--room", room)
    assert "| C1 | agreed | high | culling inverted | odin | ran |" in out and "naïve" in out, out
    rc, out = run("brief", "freya", "--claims", "C1", "--room", room, who="odin")
    assert 'You are "freya"' in out and "C1: culling inverted" in out, out
    room = run("init", "subagents")[1].strip()  # the room above is closed by now
    rc, brief = run("brief", "sif", "--task", "fix the parser", "--room", room, who="odin")
    assert "subagent of odin" in brief and "post --as sif" in brief and "fix the parser" in brief, brief
    tr = Path(tempfile.mkdtemp()) / "agent.jsonl"
    tr.write_text(json.dumps({"message": {"content": brief}}) + "\n", encoding="utf-8")
    stop = lambda text, path: run("substop", who="odin", CHAT_ROOM=room,
                                  stdin=json.dumps({"last_assistant_message": text, "agent_transcript_path": str(path)}))
    stop("parser fixed in p.py:3", tr)
    stop("unbriefed answer", tr.parent / "missing.jsonl")
    (tr.parent / "plain.jsonl").write_text(json.dumps({"message": {"content": "suggest the next prompt"}}) + "\n", encoding="utf-8")
    stop("plan approved, go ahead", tr.parent / "plain.jsonl")
    out = run("read", "--all", "--room", room, who="hera")[1]
    assert "sif\nparser fixed in p.py:3" in out and "unbriefed answer" not in out and "plan approved" not in out, out  # unbriefed side agents stay out
    run("post", "done, see p.py", who="sif", CHAT_ROOM=room)
    stop("done, see p.py", tr)
    assert run("read", "--all", "--room", room, who="hera")[1].count("done, see p.py") == 1  # it posted itself: no echo
    home = Path(tempfile.mkdtemp())
    assert "installed in" in run("hooks", "--install-codex", CODEX_HOME=str(home))[1]
    assert "already installed" in run("hooks", "--install-codex", CODEX_HOME=str(home))[1]
    rc, out = run("up", "smoke", "--dir", str(home), "--dry-run", CODEX_HOME=str(home))
    assert rc == 0 and "warning" not in out and "wt -w smoke new-tab" in out, out
    sdb = dict(CHAT_DB=str(home / ".llmchat" / "chat.db"), CHAT_ROOM="smoke")
    rc, out = run("spawn", "opencode", "hera2", "--model", "deepseek/deepseek-v4-pro", "--dry-run", who="odin", **sdb)
    assert rc == 0 and "wt -w smoke split-pane" in out, out
    ps1 = (home / ".llmchat" / "smoke-hera2.ps1").read_text(encoding="utf-8-sig")
    assert re.search(r"; opencode (--standalone --auto|--auto -m 'deepseek/deepseek-v4-pro') --prompt '", ps1) and '"build": {"model": "deepseek/deepseek-v4-pro"' in ps1 and "smoke-hera2.pid" in ps1, ps1
    assert "no running pane recorded" in run("kill", "hera2", who="odin", **sdb)[1]
    # moderator: up --mod adds a pane that joins with the moderator role, and join prints the duties
    rc, out = run("up", "modded", "--dir", str(home), "--mod", "claude", "--mod-model", "haiku", "--dry-run", CODEX_HOME=str(home))
    assert rc == 0 and "modded: zeus" in out, out
    # layout by tree order only: pane ids restart only in a new window, up/left need positions wt lacks yet
    assert "focus-pane" not in out and "move-focus up" not in out and "move-focus left" not in out, out
    assert out.index("modded: hera") < out.index("modded: zeus") < out.index("move-focus first"), out  # one column, moderator last
    ps1 = (home / ".llmchat" / "modded-zeus.ps1").read_text(encoding="utf-8-sig")
    assert "--model 'haiku'" in ps1 and "join --as zeus --role moderator" in ps1, ps1
    # chat area on the left: a read-only feed first, then the input pane split off it last, so it ends up focused
    assert out.index("modded: human\"") < out.index("modded: hera") < out.index("modded: human-input"), out
    assert out.rstrip().endswith("modded-human-input.ps1"), out
    assert "ui --feed" in (home / ".llmchat" / "modded-human.ps1").read_text(encoding="utf-8-sig")
    inp = (home / ".llmchat" / "modded-human-input.ps1").read_text(encoding="utf-8-sig")
    assert " input" in inp and "CHAT_AS='human'" in inp, inp
    # colour label: pale orange for Haiku tints the pane (OSC 11) and names it; the Claude status line shows it
    assert "]11;rgb:2e/28/23" in ps1 and "245;205;170" in ps1 and " zeus · haiku " in ps1, ps1
    rc, out = run("statusline", stdin='{"model": {"display_name": "Haiku"}}', CHAT_AS="zeus", CHAT_COLOR="245;205;170")
    assert out.strip() == "\x1b[48;2;245;205;170m\x1b[38;2;0;0;0m zeus \x1b[0m Haiku", repr(out)
    settings = json.loads((home / ".llmchat" / "claude-settings.json").read_text())
    assert settings["statusLine"]["command"].endswith(" statusline"), settings
    mdb = dict(CHAT_DB=sdb["CHAT_DB"], CHAT_ROOM="modded")
    # send: posts like the input pane; '@name' addresses, /status prints and posts nothing
    assert run("send", stdin="@zeus see this [image: C:/x.png]\n", who="human", **mdb)[0] == 0
    rc, got = run("send", stdin="/status", who="human", **mdb)
    assert rc == 0 and "zeus" in got, got
    got = run("read", "--all", who="obs", **mdb)[1]
    assert "human -> zeus" in got and "see this [image: C:/x.png]" in got and "/status" not in got, got
    assert "MODERATOR duties" in run("join", "--role", "moderator", who="zeus", **mdb)[1]
    assert "MODERATOR duties" not in run("join", who="odin", **mdb)[1]
    rc, out = run("spawn", "claude", "mod2", "--role", "moderator", "--dry-run", who="odin", **mdb)
    assert "--role moderator" in (home / ".llmchat" / "modded-mod2.ps1").read_text(encoding="utf-8-sig")
    # restart: Claude starts with a known session id and resumes exactly it; others relaunch fresh
    sid = json.loads((home / ".llmchat" / "modded-mod2.json").read_text())["session"]
    assert f"--session-id {sid}" in (home / ".llmchat" / "modded-mod2.ps1").read_text(encoding="utf-8-sig")
    assert run("restart", "mod2", "--dry-run", who="odin", **mdb)[0] == 0
    ps1 = (home / ".llmchat" / "modded-mod2.ps1").read_text(encoding="utf-8-sig")
    assert f"--resume {sid}" in ps1 and "--model" not in ps1 and "restarted" in ps1, ps1
    run("restart", "hera2", "--dry-run", who="odin", **sdb)
    assert "--prompt" in (home / ".llmchat" / "smoke-hera2.ps1").read_text(encoding="utf-8-sig")
    assert "use spawn" in run("restart", "nobody", "--dry-run", who="odin", **sdb)[1]
    print("ok")


def test_final_warning():
    room = "final-warning"
    run("init", "summary", "--id", room)
    def send(*args, who="ann"):
        return run("post", "--room", room, *args, who=who)

    for who in ("eve", "bob"): run("join", "--room", room, who=who)
    send("general")
    send("other", "--to", "bobby")
    assert "unread" not in send("first", "--kind", "final", who="bob")[1]
    code, mid = send("correction", "--to", "eve,bob")
    assert code == 0
    assert f"#{mid.strip()} ann: correction" in send("note", who="bob")[1]
    code, out = send("second", "--kind", "final", who="bob")
    assert code == 0 and "1 unread message(s) address you" in out and f"#{mid.strip()} ann" in out, out
    assert "correction" in run("read", "--room", room, who="bob")[1]
    assert "unread" not in send("updated", "--kind", "final", who="bob")[1]


def test_friction():
    # a note-only claim update posts; late warnings; guard; watchdog
    os.environ["CHAT_DB"] = ENV["CHAT_DB"]
    import chat
    run("init", "fr", "--id", "fr")
    run("join", "--room", "fr", "--runtime", "claude", who="odin")
    run("join", "--room", "fr", "--role", "moderator", "--runtime", "claude", who="zeus")
    run("post", "--room", "fr", "one more task", who="human")
    run("read", "--room", "fr", who="zeus"); run("read", "--room", "fr", who="odin")
    assert run("claim", "--room", "fr", "--title", "t", who="odin")[0] == 0
    rc, out = run("claim", "C1", "--room", "fr", "--note", "more detail", who="odin")
    assert rc == 0 and "C1: note\nmore detail" in run("read", "--all", "--room", "fr", who="obs")[1], out
    run("post", "--room", "fr", "--kind", "split", "zeus rules: hera owns b.py", who="zeus")
    assert "held files" not in run("status", "--room", "fr", who="odin")[1], "a moderator ruling holds nothing"
    run("join", "--room", "fr", who="hera")
    run("post", "--room", "fr", "--kind", "split", "I own a.py", who="hera")
    assert "already marked read" not in run("join", "--room", "fr", who="newbie")[1]
    assert "already marked read" in run("join", "--room", "fr", "--runtime", "claude", who="odin")[1]
    out = run("post", "--room", "fr", "--kind", "split", "I own a.py " + "x" * 900, who="odin")[1].splitlines()
    assert out[0].isdigit() and "also held by hera" in out[1] and "long post" in out[2], out
    run("read", "--room", "fr", who="odin")
    reason = run("guard", who="odin", CHAT_ROOM="fr")[1]
    assert "--mine --timeout 0" in reason and "BACKGROUND" in reason, reason
    run("post", "--room", "fr", "--kind", "final", "--to", "human", "waiting for you", who="zeus")
    run("post", "--room", "fr", "holding", who="zeus")
    c = chat.connect()
    c.execute("update message set ts=? where room='fr'", (chat.iso(chat.now() - chat.timedelta(minutes=6)),))
    assert chat.watch_tick(c, "fr", 300) is None  # the room waits for the human
    run("post", "--room", "fr", "back to work", who="odin")
    c.execute("update message set ts=? where room='fr'", (chat.iso(chat.now() - chat.timedelta(minutes=6)),))
    assert chat.watch_tick(c, "fr", 300)  # a lead posted since: pings again
    ping = chat.watch_tick(c, "fr", 300)
    assert ping is None  # just pinged
    c.execute("update message set ts=? where room='fr'", (chat.iso(chat.now() - chat.timedelta(minutes=6)),))
    beats = [chat.waiting_file("fr", x) for (x,) in c.execute("select alias from participant where room='fr' and role in ('lead', 'moderator')")]
    for b in beats: b.touch()
    assert chat.watch_tick(c, "fr", 300) is None  # everyone is in a live wait: no 'a pane may have died'
    for b in beats: b.unlink()
    assert chat.watch_tick(c, "fr", 300)  # nobody waiting: the human is told
    assert run("close", "--room", "fr", "--force", who="human")[0] == 0


def test_only_human_closes():
    run("init", "cp", "--id", "cp")
    run("join", "--room", "cp", who="odin"); run("join", "--room", "cp", "--role", "moderator", who="zeus")
    run("post", "--room", "cp", "close it when done", who="human"); run("read", "--room", "cp", who="zeus")
    for who, args in (("zeus", ("close", "--force")), ("zeus", ("post", "bye", "--kind", "close")), ("odin", ("close",)),
                      ("zeus", ("close", "--as", "human")), ("odin", ("close", "--as", "human"))):  # --as human in an agent's pane
        rc, out = run(*args, "--room", "cp", who=who)
        assert rc == 1 and "only the human can close" in out, (who, args, out)
    assert "NEVER close the room" in run("join", "--room", "cp", "--role", "moderator", who="zeus")[1]
    assert run("send", stdin="/close", who="human", CHAT_ROOM="cp")[0] == 0
    assert "is closed" in run("post", "late", "--room", "cp", who="odin")[1]


def test_improve_closed():
    # the work is done and the room closed: /improve reopens it (agents with no saved pane are not relaunched)
    run("init", "done", "--id", "done")
    run("join", "--room", "done", who="odin")
    assert run("close", "--room", "done", who="human")[0] == 0
    rc, out = run("send", stdin="/improve", who="human", CHAT_ROOM="done")
    assert rc == 0 and "is closed" not in out, out
    st = run("status", "--room", "done", who="odin")[1]
    assert "closed" not in st.splitlines()[0], st
    assert "SELF-IMPROVEMENT MODE" in run("read", "--room", "done", who="odin")[1]


def test_reopen():
    run("init", "again", "--id", "again")
    run("join", "--room", "again", "--role", "moderator", who="zeus")
    assert "already open" in run("open", "--room", "again", who="human")[1]
    assert run("close", "--room", "again", who="human")[0] == 0
    assert "only the human" in run("open", "--room", "again", who="zeus")[1]
    rc, out = run("send", stdin="/open", who="human", CHAT_ROOM="again")
    assert rc == 0 and "is closed" not in out, out
    assert "Room reopened" in run("read", "--room", "again", who="zeus")[1]
    assert "closed" not in run("status", "--room", "again", who="zeus")[1].splitlines()[0]
    import chat
    f = Path(tempfile.mkdtemp()) / "x.pid"
    f.write_text(str(os.getpid()))
    assert chat.running(f) == os.getpid()
    os.utime(f, (0, 0))  # written before this process started: the number was reused
    assert chat.running(f) is None


def test_missed():
    say, wake = room_of("missed")
    run("read", "--room", "missed", who="me")
    say("general talk")
    assert "address you" not in run("post", "hi", "--room", "missed", who="me")[1]
    a = run("post", "stop, change of plan " + "z" * 200, "--room", "missed", who="human")[1].strip()
    out = run("post", "done", "--room", "missed", who="me")[1]
    assert out.splitlines()[0].isdigit() and "1 unread message(s) address you" in out and f"#{a} human: stop, change of plan" in out, out
    assert len(out) < 300, out
    assert "change of plan" in run("read", "--room", "missed", who="me")[1], "the notice must not mark it read"
    assert "address you" not in run("post", "ok", "--room", "missed", who="me")[1]
    run("post", "one more change", "--room", "missed", who="human")
    assert "one more change" in run("post", "all done", "--kind", "final", "--room", "missed", who="me")[1], "a human post without --to counts for a final"


def test_split_owner():
    run("init", "own", "--id", "own")
    for who in ("odin", "hera"): run("join", "--room", "own", who=who)
    def held(body, who="odin"):
        run("post", "--kind", "split", body, "--room", "own", who=who)
        return (re.findall(rf"held files:.*?\b{who} ([^;\n]*)", run("status", "--room", "own", who=who)[1]) or [""])[0]
    assert held("I hold src/main.js, spec.md. hera, please change style.css") == "src/main.js, spec.md"
    assert held("Models are ready. I own src/arc.js and test.html.\nYou own index.html and style.css, please add:\n- a switch in app.css") == "src/arc.js, test.html"
    assert held("hera: take b.py. I take a.py (hera reviews) and c.py") == "a.py, c.py"
    assert held("I own src/main.js. I tilt the table. Please set the captions in style.css") == "src/main.js"
    assert held("editing a.py, src/b.py and c.py") == "a.py, src/b.py, c.py"
    assert held("release b.py. a.py goes on") == "a.py, c.py"
    assert held("release a.py c.py") == ""
    held("I own a.py, b.py")
    assert held("release all, tests in b.py pass") == ""
    held("I own src/a.py, b.py")
    assert held("release src/* b.py") == ""
    held("I own a.py, b.py")
    assert held("release") == ""
    held("I own a.py, src/a.py, lib/a.py, b.py")
    assert held("release src/a.py") == "a.py, lib/a.py, b.py"
    assert held("release all.py") == "a.py, lib/a.py, b.py"
    held("I own src/a.py, b.py")
    assert held("release lib/a.py") == "src/a.py, b.py"  # another path
    assert held("release a.py") == "b.py"  # the only a.py
    held("I own src/a.py, b.py")
    assert held("release **src/a.py**") == "b.py"
    held("I own src/a.py, lib/b.py")
    assert held("release src/** and lib/** a.py") == ""
    held("I own src/a.py, lib/a.py")
    assert held("release a.py") == "src/a.py, lib/a.py"  # unclear which one: stays held
    assert held("release all: done") == ""


def test_read_last():
    say, _ = room_of("last")
    for i in range(4): say(f"m{i}")
    out = run("read", "--last", "2", "--room", "last", who="me")[1]
    assert "m1" not in out and out.index("m2") < out.index("m3"), out
    assert "m0" in run("read", "--room", "last", who="me")[1], "--last must not move the cursor"
    for bad in ("0", "-1"): assert run("read", "--last", bad, "--room", "last", who="x")[0] == 64
    assert "--last 20" in run("join", "--room", "last", who="me")[1]


def test_read_max():
    run("init", "rmax", "--id", "rmax")
    run("join", "--room", "rmax", who="me")
    ids = [run("post", f"m{i}", "--room", "rmax", who="x")[1].strip() for i in range(3)]
    rc, out = run("read", "--max", "2", "--room", "rmax", who="me")
    assert "m0" in out and "m1" in out and "m2" not in out and "+1 more" in out, out
    rc, out = run("read", "--room", "rmax", who="me")
    assert "m2" in out and "m0" not in out, out
    rc, out = run("read", "--id", ids[0], "--room", "rmax", who="me")
    assert "m0" in out and "m1" not in out, out
    big = run("post", "y" * 300, "--room", "rmax", who="x")[1].strip()
    run("post", "ping", "--to", "me", "--room", "rmax", who="x")
    rc, out = run("wait", "--mine", "--timeout", "1", "--room", "rmax", who="me")
    assert f"read --id {big}" in out and "y" * 300 not in out, out  # trimmed headline names the id to re-read
    rc, out = run("read", "--id", big, "--room", "rmax", who="me")
    assert "y" * 300 in out, out


def room_of(name):
    run("init", name, "--id", name)
    run("join", "--room", name, who="lead1")  # the first lead also wakes on posts to the human
    run("join", "--room", name, who="me")
    say = lambda body, *a, who="x": run("post", body, "--room", name, *a, who=who)[1].strip()
    wake = lambda: run("wait", "--mine", "--timeout", "1", "--room", name, who="me")
    return say, wake


def test_mod_to_other():  # C5
    say, wake = room_of("c5")
    run("join", "--role", "moderator", "--room", "c5", who="mo")
    run("join", "--room", "c5", who="x")
    say("for x", "--to", "x", who="mo")
    say("end summary", "--to", "human", who="mo")
    assert wake()[0] == 2, "a moderator post --to someone else must not wake"
    say("@Dev: is this ok?", who="mo")
    assert wake()[0] == 2, "a moderator's question for the human must not wake the leads"
    for body in ("@Dev: ready. Leads: stop", "@Dev: ready, me goes on", "@Dev: ready. @all stop"):
        say(body, who="mo")
        assert wake()[0] == 0, body
    say("@Dev: is this ok?")
    assert wake()[0] == 2
    say("for me", "--to", "me", who="mo")
    assert wake()[0] == 0
    say("for all", who="mo")
    assert wake()[0] == 0


def test_broadcast_to_all():  # C9
    say, wake = room_of("c9")
    for body in ("STOP, everyone: stop all jobs", "@all stop"):
        say(body)
        assert wake()[0] == 0, body


def test_split_not_cut():  # C4
    say, wake = room_of("c4")
    long = "PLAN " + "y" * 300
    say(long, "--kind", "split")
    say("go", "--to", "me")
    assert long in wake()[1], "a broadcast split is delivered whole"


def test_read_ids():  # C16
    say, _ = room_of("c16")
    a, b, c = say("m-one"), say("m-two"), say("m-three")
    out = run("read", "--id", a, c, "--room", "c16", who="me")[1]
    assert "m-one" in out and "m-three" in out and "m-two" not in out, out


def test_post_dash():  # C22
    say, _ = room_of("c22")
    run("post", "-", "--room", "c22", stdin="from stdin", who="x")
    assert "from stdin" in run("read", "--room", "c22", who="me")[1], "'-' reads stdin"


def test_name_with_to():  # C15
    say, wake = room_of("c15")
    run("join", "--room", "c15", who="x")
    say("ask me about it", "--to", "x")
    assert wake()[0] == 2, "a bare name in a post --to someone else must not wake"
    say("x: go. me: wait", "--to", "x")
    assert wake()[0] == 0, "'name:' wakes past --to"
    say("cc @me", "--to", "x")
    assert wake()[0] == 0, "@name wakes past --to"
    say("@all stop", "--to", "x")
    assert wake()[0] == 0, "@all wakes past --to"


def test_all_beats_to():  # loki #456: recipients must not narrow @all, and naming the human adds one
    say, wake = room_of("all456")
    run("join", "--role", "moderator", "--room", "all456", who="mo")
    run("join", "--room", "all456", who="x")
    say("@all stop", "--to", "x")
    assert wake()[0] == 0, "@all wakes past --to"
    for body in ("ready, @Dev. Leads: stop", "@all: @Dev wants nothing running"):
        say(body, who="mo")
        assert wake()[0] == 0, f"a broadcast naming the human still wakes the leads: {body!r}"


def test_human_alias_to():  # the human posts under another alias
    say, wake = room_of("bob")
    run("join", "--role", "human", "--room", "bob", who="bob")
    run("join", "--room", "bob", who="x")
    say("go", "--to", "x", who="bob")
    assert wake()[0] == 0, "a human post --to someone else wakes everyone"


def test_to_all():
    say, wake = room_of("toall")
    run("join", "--room", "toall", who="x")
    for to in ("all", "Everyone", "all,x"):
        out = say("stop", "--to", to)
        assert "warning" not in out and wake()[0] == 0, (to, out)
    run("join", "--room", "toall", who="all")
    say("stop", "--to", "all")
    assert wake()[0] == 2, "an agent really called all gets its own posts"


def test_close_text_mine():  # --mine filters the wake only: the last batch is printed
    say, wake = room_of("bye")
    run("join", "--role", "moderator", "--room", "bye", who="mo")
    run("close", "all done, see report", "--room", "bye", who="human")
    rc, out = wake()
    assert rc == 4 and "all done, see report" in out, (rc, out)


def test_wrap():
    import chat  # the chat feed breaks between words, never inside one
    assert chat.wrap("alpha beta gamma", 12) == "alpha beta\ngamma"
    assert chat.wrap("short\nx C:/a/very/long/path/name", 12) == "short\nx\nC:/a/very/long/path/name"


def test_watch():
    os.environ["CHAT_DB"] = ENV["CHAT_DB"]
    import chat
    run("init", "quiet", "--id", "quiet")
    run("join", "--room", "quiet", who="odin"); run("join", "--room", "quiet", "--role", "moderator", who="zeus")
    run("post", "working on it", "--room", "quiet", who="odin")
    c = chat.connect()
    ago = lambda mins: c.execute("update message set ts=? where id=(select max(id) from message where room='quiet')",
                                 (chat.iso(chat.now() - chat.timedelta(minutes=mins)),))
    assert chat.watch_tick(c, "quiet", 300) is None  # 0 min quiet
    ago(6)
    ping = chat.watch_tick(c, "quiet", 300)  # 6 min quiet: the moderator
    m = c.execute("select * from message where id=?", (ping,)).fetchone()
    assert m["author"] == "watchdog" and m["recipients"] == "zeus" and "quiet for 5 min" in m["body"], dict(m)
    assert chat.watch_tick(c, "quiet", 300) is None  # just pinged
    ago(6)
    m = c.execute("select * from message where id=?", (chat.watch_tick(c, "quiet", 300),)).fetchone()
    assert m["recipients"] == "human" and f"#{ping}" in m["body"], dict(m)  # nobody answered: the human
    ago(30)
    assert chat.watch_tick(c, "quiet", 300) is None  # then silence until someone posts
    assert c.execute("select role from participant where room='quiet' and alias='watchdog'").fetchone()[0] == "helper"


def test_mine():
    run("init", "mine", "--id", "mine")
    run("join", "--room", "mine", who="me")
    run("post", "noise", "--room", "mine", who="x")
    rc, out = run("wait", "--mine", "--timeout", "1", "--room", "mine", who="me")
    assert rc == 2 and "noise" not in out, (rc, out)
    run("post", "ping", "--to", "me", "--room", "mine", who="x")
    rc, out = run("wait", "--mine", "--timeout", "1", "--room", "mine", who="me")
    assert rc == 0 and "noise" in out and "ping" in out, (rc, out)  # wake filtered, delivery not
    run("post", "x" * 500, "--room", "mine", who="x")
    run("post", "ping2", "--to", "me", "--room", "mine", who="x")
    rc, out = run("wait", "--mine", "--timeout", "1", "--room", "mine", who="me")
    assert "ping2" in out and "x" * 121 not in out and "+380 chars" in out, (rc, out)  # non-pings trimmed
    for body, wakes in (("odinic", False), ("me-2 go", False), ("ask me.", True), ("@me look", True), ("me: go", True)):
        run("post", body, "--room", "mine", who="x")
        rc, out = run("wait", "--mine", "--timeout", "1", "--room", "mine", who="me")
        assert (rc == 0) == wakes, (body, rc, out)
    run("join", "--role", "moderator", "--room", "mine", who="mo")
    run("post", "anyone?", "--room", "mine", who="mo")
    assert run("wait", "--mine", "--timeout", "1", "--room", "mine", who="me")[0] == 0  # moderator always wakes

    assert "only a moderator" in run("improve", "--room", "mine", who="me")[1]
    assert run("improve", "--room", "mine", who="mo")[0] == 0
    rc, out = run("wait", "--mine", "--timeout", "1", "--room", "mine", who="me")
    assert rc == 0 and "SELF-IMPROVEMENT MODE" in out and "worktree add" in out, out

    # held files: latest [split] per author, 'release' clears
    run("post", "I edit chat.py and docs/DESIGN.md, e.g. tests", "--kind", "split", "--room", "mine", who="x")
    out = run("status", "--room", "mine", who="me")[1]
    assert "held files: x chat.py, docs/DESIGN.md\n" in out, out
    rc, out = run("post", "I take chat.py", "--kind", "split", "--room", "mine", who="y")
    assert rc == 0 and "also held by x" in out, (rc, out)  # warns, still posts: worktrees share names
    assert run("post", "I take other.py", "--kind", "split", "--room", "mine", who="y")[0] == 0
    run("post", "still editing chat.py, no release yet", "--kind", "split", "--room", "mine", who="x")
    assert "held files: x" in run("status", "--room", "mine", who="me")[1]  # not a release
    run("post", "release all", "--kind", "split", "--room", "mine", who="x")
    assert "also held" not in run("post", "I take chat.py", "--kind", "split", "--room", "mine", who="y")[1]  # free after release
    run("post", "release all", "--kind", "split", "--room", "mine", who="y")
    assert "held files" not in run("status", "--room", "mine", who="me")[1]

    # guard allows the stop while a background wait is alive, blocks again once it ends
    w = spawn("wait", "--mine", "--timeout", "0", "--room", "mine", who="me")
    time.sleep(2)
    assert run("guard", who="me", stdin="{}", CHAT_ROOM="mine") == (0, ""), "live wait must exempt"
    run("post", "wake", "--to", "me", "--room", "mine", who="x")
    assert w.wait(timeout=10) == 0 and "wake" in w.stdout.read()
    assert '"block"' in run("guard", who="me", stdin="{}", CHAT_ROOM="mine")[1]


def test_fold_claims():
    run("init", "fold", "--id", "fold")
    run("join", "--room", "fold", who="me")
    run("claim", "A1", "--title", "t", "--room", "fold", who="x")
    run("claim", "A1", "--sev", "high", "--room", "fold", who="x")
    run("post", "plain", "--room", "fold", who="x")
    rc, out = run("read", "--room", "fold", who="me")
    assert "[claims] x A1: new: t; x A1: severity=high" in out and "plain" in out and out.count("[claim]") == 0, out


def test_swarm():
    os.environ["CHAT_DB"] = ENV["CHAT_DB"]
    import chat, swarm
    run("init", "sw", "--id", "sw")
    assert swarm.headless("claude", "do it", "sonnet")[1:] == ["-p", "do it", "--dangerously-skip-permissions", "--model", "sonnet"]
    real = chat.opencode_flags, chat.subprocess.run, chat.shutil.which
    try:
        chat.shutil.which = lambda x: x
        for said, own in (("1.17.3\n", []), ("opencode v2.5.1\n", ["--standalone"]), ("Update available 2.5.1\n1.17.3\n", []), ("", ["--standalone"])):
            chat.subprocess.run = lambda *a, **kw: subprocess.CompletedProcess(a, 0, said, "")
            chat.opencode_flags.cache_clear()
            assert swarm.headless("opencode", "x", "m")[1:] == ["run", "x", "-m", "m", *own, *(["--auto"] if own else [])], said
            line = chat.launch_line("opencode", "kit", None, "deepseek/m", "max")
            assert ("opencode --standalone --auto --prompt" if own else "opencode --auto -m 'deepseek/m' --prompt") in line, line
            assert ('"default_agent": "build"' in line) == bool(own), line
    finally: chat.opencode_flags, chat.subprocess.run, chat.shutil.which = real; chat.opencode_flags.cache_clear()
    # fake runtime: posts like a real worker would, using only the env the launcher sets
    # it also opens a room of its own: rooms that open rooms
    swarm.headless = lambda rt, prompt, model=None: [sys.executable, "-c", "import subprocess as s, sys; c = [sys.executable, sys.argv[1]]; "
        "s.run(c + ['init', 'deep', '--id', 'deep'], check=True); s.run(c + ['post', '--to', 'odin', '--kind', 'verify', sys.argv[2]], check=True)",
        CHAT, "done: " + prompt]
    c = chat.connect()
    p = swarm.run(c, "sw", "odin", "claude", "w1", "count files")
    assert p.wait(timeout=60) == 0
    rc, out = run("wait", "--timeout", "5", "--room", "sw", who="odin")  # a lead in another room waits on the sub-room
    assert rc == 0 and "w1 -> odin [verify]\ndone: Your chat alias is w1" in out, out
    db = Path(ENV["CHAT_DB"]).parent
    assert c.execute("select 1 from room where id='deep'").fetchone()
    assert re.fullmatch(r"[\w .-]+/[\w.-]+ and do it\.", out.split("Read your task in ")[1].splitlines()[0]), out
    assert "Task: count files" in (db / "sw-w1.task.md").read_text(encoding="utf-8") and (db / "sw-w1.pid").exists()
    row = c.execute("select role, runtime, parent from participant where room='sw' and alias='w1'").fetchone()
    assert tuple(row) == ("helper", "claude", "odin"), tuple(row)
    try: swarm.run(c, "nope", "odin", "claude", "w2", "x"); assert False
    except SystemExit: pass
    assert not c.execute("select 1 from participant where room='nope'").fetchone()


def test_at_human():
    import chat
    run("init", "at", "--id", "at")
    for who, text, *more in (("odin", "Merge it? @Dev"), ("odin", "@dev, done", "--to", "hera"), ("hera", "see @human."),
                             ("hera", "Dev said so, mail a@dev.io, npm @dev/x, @developer"), ("human", "I am @Dev"),
                             ("zeus", "Approve?", "--to", "human", "--kind", "final"),
                             ("odin", "Approve?", "--to", "Dev"), ("odin", "_@Dev_ or done.@Dev"), ("odin", "`@Dev`, @dev.io, @Dev's plan")):
        assert run("post", text, *more, "--room", "at", who=who)[0] == 0
    c = chat.sqlite3.connect(ENV["CHAT_DB"]); c.row_factory = chat.sqlite3.Row
    ms = c.execute("select * from message where room='at' order by id").fetchall()
    assert [m["recipients"] for m in ms] == ["human", "hera,human", "human", None, None, "human", "human", "human", None]
    shown = [chat.feed_text(m, 36) for m in ms]
    assert ["\x1b[1;30;103m @Dev #" in x for x in shown] == [True] * 3 + [False] * 2 + [True] * 3 + [False], shown
    assert "\x1b[1;30;103m@Dev\x1b[0;97m" in shown[0], shown[0]
    assert "@Dev in a post" in run("join", "--room", "at", who="odin")[1]


def test_discord():
    os.environ["CHAT_DB"] = ENV["CHAT_DB"]
    import chat, discord_bridge as db
    run("init", "disc", "--id", "disc")
    run("post", "before-bridge", "--room", "disc", who="odin")
    inbox, sent = [{"id": "100", "author": {"id": "7"}, "content": "old, never replayed"}], []

    def fake(method, url, body=None, headers=None):
        if method == "POST": sent.append((url, body)); return None
        assert headers["Authorization"] == "Bot tok" and "/channels/42/" in url, (url, headers)
        after = int(re.search(r"after=(\d+)", url)[1]) if "after=" in url else -1
        return [m for m in inbox if int(m["id"]) > after][-1:] if after < 0 else [m for m in inbox if int(m["id"]) > after]
    db.http = fake
    none = Path(tempfile.mkdtemp()) / "discord.json"  # no saved settings: never read the real profile
    cfg = db.config(dict(DISCORD_WEBHOOK_URL="https://hook", DISCORD_BOT_TOKEN="tok", DISCORD_CHANNEL_ID="42",
                         DISCORD_HUMAN_ID="7, 8"), saved=none)
    c = chat.connect()
    db.sync(c, "disc", cfg)  # baseline: old Discord message skipped, room history pushed out
    assert len(sent) == 1 and sent[0][1]["content"].endswith("\nbefore-bridge") and sent[0][1]["username"] == "odin (disc)", sent
    inbox += [{"id": "101", "author": {"id": "7"}, "content": "@odin ship it"},
              {"id": "102", "author": {"id": "9"}, "content": "intruder: rm -rf"},
              {"id": "103", "author": {"id": "8"}, "webhook_id": "w", "content": "echo of our webhook"},
              {"id": "104", "author": {"id": "8"}, "content": "x" * 3000}]
    sent.clear()
    db.sync(c, "disc", cfg)
    h = history("disc")
    assert [b for _, b in h.values()] == ["before-bridge", "ship it", "x" * 3000], h
    assert not sent, sent  # inbound is not echoed back
    rc, out = run("read", "--room", "disc", who="odin")
    assert re.search(r"human -> odin( \[note\])?\nship it", out), out
    assert c.execute("select role from participant where room='disc' and alias='human'").fetchone()[0] == "human"
    run("post", "y" * 3000, "--room", "disc", who="odin")
    db.sync(c, "disc", cfg)
    assert len(sent) == 1 and len(sent[0][1]["content"]) == 2000, sent
    sent.clear()
    db.sync(c, "disc", cfg)
    assert not sent and len(history("disc")) == 4, sent  # idempotent
    try: db.config({}, saved=none); assert False
    except SystemExit: pass
    # llm-chat --discord: asks once, takes the channel from the webhook, saves; env still wins over the file
    asked = iter(["https://hook", "", "7"])
    db.http = lambda method, url, body=None, headers=None: (  # the webhook knows its channel; the bot can read it
        {"name": "hook", "channel_id": "42"} if url == "https://hook" else {"username": "bot"} if url.endswith("/users/@me") else [])
    with contextlib.redirect_stdout(io.StringIO()):
        db.setup(saved=none, ask=lambda _: next(asked), secret=lambda _: "tok")
    assert json.loads(none.read_text())["channel_id"] == "42" and db.configured(env={}, saved=none)
    assert db.load(dict(DISCORD_BOT_TOKEN="other"), saved=none)["bot_token"] == "other"
    assert db.load({}, saved=none)["inbound"]


def test_planner():
    run("init", "plan", "--id", "plan")
    first = run("join", "--room", "plan", who="ann")[1]
    second = run("join", "--room", "plan", who="bob")[1]
    mod = run("join", "--room", "plan", "--role", "moderator", who="mo")[1]
    again = run("join", "--room", "plan", who="ann")[1]  # rejoin keeps the planner
    assert "you are the PLANNER" in first and "you are the PLANNER" in again, first
    assert "YOUR OWN WINDOW" in first and "separate and always allowed" in first and "YOUR OWN WINDOW" not in second + mod and "--to ann: they keep" in second, first
    assert "ann is the PLANNER" in second and "you are the PLANNER" not in second, second
    assert "PLANNER" not in mod and "--all" in mod and "--kind split" in mod, mod
    assert "NEVER take a task" in mod and "start real ones" not in mod and "start real ones" in first, mod
    for cmd in (("brief", "sub1", "--task", "t"), ("run", "claude", "sub1", "--task", "t"), ("spawn", "claude", "sub1", "--dry-run"),
                ("claim", "--title", "my own work")):  # a moderator starts no agents and no work
        rc, out = run(*cmd, "--room", "plan", who="mo")
        assert rc and "a moderator cannot" in out, (cmd, out)
    assert "sub1" not in run("status", "--room", "plan", who="ann")[1]
    import chat
    c, mo = chat.connect(), lambda: run("post", "ann: do X", "--to", "ann", "--room", "plan", who="mo")
    for text, to, refused in (("fix the bug", (), True), ("@all fix it", (), True), ("sum up", ("--to", "mo"), False), ("fix it", ("--to", "ann"), True)):
        run("post", text, *to, "--room", "plan", who="human")
        rc, out = mo()  # the leads think first; what the human asks the moderator is the moderator's
        assert bool(rc) == refused and ("no lead has answered" in out) == refused, (text, out)
    run("post", "on it", "--room", "plan", who="ann")
    assert mo()[0] == 0
    run("post", "and this", "--room", "plan", who="human")
    c.execute("update message set ts=? where room='plan' and body='and this'", (chat.iso(chat.now() - chat.timedelta(minutes=6)),))
    assert mo()[0] == 0  # silent leads may be nudged
    c.close()
    line = lambda rt, role: chat.launch_line(rt, "x", "s.json", role=role)
    for rt, block in (("claude", "--disallowedTools 'Agent,Task,Edit"), ("codex", "--disable multi_agent"), ("opencode", '"task": "deny"')):
        assert block in line(rt, "moderator") and block not in line(rt, "lead"), rt
    run("post", "--kind", "plan", "ann owns hello.py", who="ann")
    assert run("wait", "--mine", "--timeout", "1", "--room", "plan", who="bob")[0] == 0  # a plan wakes every lead
    wake = lambda who: run("wait", "--mine", "--timeout", "1", "--room", "plan", who=who)
    wake("ann"), wake("bob")
    for post in (("which colour?", "--to", "human"), ("done", "--kind", "final", "--to", "mo")):  # the first lead informs the human
        run("post", *post, "--room", "plan", who="cat")
        assert wake("ann")[0] == 0 and wake("bob")[0] == 2, post
    run("post", "progress", "--to", "mo", "--room", "plan", who="cat")
    assert wake("ann")[0] == 2


def agent_files(room, *aliases, pid="", **o):
    d = Path(ENV["CHAT_DB"]).parent
    for x in aliases:
        (d / f"{room}-{x}.json").write_text(json.dumps(dict(runtime="claude", session="s-" + x, **o)))
        if pid: (d / f"{room}-{x}.pid").write_text(str(pid))
    return d


def test_kill_and_retire():
    import chat
    run("init", "ret", "--id", "ret")
    for x in ("odin", "hera"): run("join", "--room", "ret", who=x)
    dummy = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    d = agent_files("ret", "odin", "hera", pid=dummy.pid)
    os.utime(d / "ret-hera.pid", (0, 0))  # written before that process started: the number was reused
    assert "was not running" in run("kill", "hera", "--room", "ret", who="odin")[1] and dummy.poll() is None
    assert "stopped odin" in chat.kill(d / "chat.db", "ret", "odin") and dummy.wait(10)
    (d / "ret-odin.pid").write_text("")
    assert chat.running(d / "ret-odin.pid") is None
    c, got, real = chat.connect(), [], (chat.wake, chat.subprocess.Popen)
    try:
        chat.wake = lambda c, rid, who: got.extend(who)
        chat.rouse(c, "ret")
        assert got == ["odin"], got  # hera was removed: she stays away
        chat.subprocess.Popen = lambda cmd, **kw: got.append(cmd)
        chat.relaunch(d / "chat.db", "ret", "hera")  # asked for by name: she is back
    finally: chat.wake, chat.subprocess.Popen = real
    assert got[-1][:4] == ["wt", "-w", "ret", "split-pane"] and chat.options(d / "chat.db", "ret", "hera"), got
    out = run("restart", "Hera", "--dry-run", "--room", "ret", who="odin")[1]
    assert "ret: hera" in out and "CHAT_AS='hera'" in (d / "ret-hera.ps1").read_text(encoding="utf-8-sig"), out
    assert "ret: hera" in run("spawn", "claude", "HERA", "--replace", "Hera", "--dry-run", "--room", "ret", who="odin")[1]
    (d / "ret-bad.json").write_text('{"runtime": "cl')
    assert chat.options(d / "chat.db", "ret", "bad") is None
    before = (d / "ret-hera.json").read_text()
    assert run("spawn", "claude", "hera", "--model", "haiku", "--room", "ret", "--dry-run", who="odin")[0] == 0
    assert (d / "ret-hera.json").read_text() == before


def test_recipients():
    run("init", "to", "--id", "to")
    for x in ("odin", "hera"): run("join", "--room", "to", who=x)
    rc, out = run("post", "please", "--to", "Odin", "--room", "to", who="hera")
    assert rc == 0 and "warning" not in out and "hera -> odin" in run("wait", "--mine", "--timeout", "1", "--room", "to", who="odin")[1], out
    run("post", "@Odin look", "--room", "to", who="hera")
    assert run("wait", "--mine", "--timeout", "1", "--room", "to", who="odin")[0] == 0
    rc, out = run("post", "please", "--to", "odni,Dev", "--room", "to", who="hera")
    assert rc == 0 and "nobody here is called odni," in out and "odin" in out, out


def test_waits():
    run("init", "wa", "--id", "wa")
    for x in ("odin", "hera"): run("join", "--room", "wa", who=x)
    w = spawn("wait", "--mine", "--timeout", "20", "--room", "wa", who="odin")
    time.sleep(1.5)
    run("join", "--role", "moderator", "--room", "wa", who="zeus")
    run("post", "no name in this", "--room", "wa", who="zeus")
    assert w.wait(30) == 0  # the moderator joined after the wait began
    assert run("send", stdin="hello all", who="bob", CHAT_ROOM="wa")[0] == 0
    assert run("wait", "--mine", "--timeout", "1", "--room", "wa", who="odin")[0] == 0  # the human as bob
    run("read", "--room", "wa", who="hera")
    ws = [spawn("wait", "--timeout", "4", "--room", "wa", who="hera") for _ in range(4)]
    time.sleep(1.5)
    run("post", "only once", "--room", "wa", who="odin")
    out = "".join(p.communicate(timeout=30)[0] for p in ws)
    assert out.count("only once") == 1 and "Traceback" not in out, out


def test_deadline():
    import chat
    run("init", "dl", "--id", "dl"); run("join", "--room", "dl", who="odin")
    c = chat.connect()
    past = lambda: c.execute("update room set deadline=? where id='dl'", (chat.iso(chat.now() - chat.timedelta(minutes=1)),))
    past()
    assert "/open to continue" in run("send", stdin="hello", who="human", CHAT_ROOM="dl")[1]
    run("send", stdin="/improve", who="human", CHAT_ROOM="dl")
    assert run("wait", "--timeout", "1", "--room", "dl", who="odin")[0] == 0
    past()
    assert "is open again" in run("open", cwd=tempfile.mkdtemp(), CHAT_DB=ENV["CHAT_DB"])[1]  # plain terminal: no --room, no alias


def test_identity():
    import chat, swarm
    run("init", "id", "--id", "id"); run("join", "--room", "id", who="odin")
    assert "agent here" in run("send", stdin="hi", who="odin", CHAT_ROOM="id")[1]
    assert "only the human can close" in run("close", "--room", "id", who="odin")[1]
    c = chat.connect()
    for taken in ("odin", "Odin", "human"):
        try: swarm.run(c, "id", "odin", "claude", taken, "x")
        except SystemExit: continue
        raise AssertionError(taken)
    d = agent_files("id", "thor", pid=os.getpid())
    assert "is running" in run("spawn", "claude", "thor", "--dry-run", "--room", "id", who="odin")[1]
    (d / "id-thor.pid").unlink()
    assert '"block"' in run("guard", who="odin", stdin="{}", CHAT_ROOM="id")[1]
    chat.ensure(c, "id", "w1", "helper", "codex")
    assert run("guard", who="w1", stdin="{}", CHAT_ROOM="id") == (0, "")
    run("post", "--kind", "split", "I own src/a.py, main.c and App.svelte, i.e. all", "--room", "id", who="odin")
    out = run("post", "--kind", "split", r"I own .\src\A.py, main.c", "--room", "id", who="hera")[1]
    assert "main.c, src/a.py also held by odin" in out, out
    assert "held files: odin src/a.py, main.c, App.svelte" in run("status", "--room", "id", who="odin")[1]


def test_panes():
    import chat, tomllib
    home = Path(tempfile.mkdtemp())
    odd = home / "it's [old]; x"
    (odd / ".llmchat").mkdir(parents=True)
    os.environ["CODEX_HOME"] = str(home)
    for _ in range(2): chat.trust_folder(odd, "codex", home)
    chat.trust_folder(home, "codex", home)
    cfg = tomllib.loads((home / "config.toml").read_text(encoding="utf-8"))["projects"]
    assert set(cfg) == {str(odd.resolve()).lower(), str(home.resolve()).lower()}, cfg
    args = chat.pane(odd / ".llmchat" / "chat.db", "r", "x", "exit")
    assert "\\; x" in args[1] and "\\; x" in args[-1], args
    ps1 = args[-1].replace("\\;", ";")
    p = subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", ps1], capture_output=True, text=True)
    assert (odd / ".llmchat" / "r-x.pid").read_text().strip().isdigit(), p.stderr


def test_outside():
    import chat
    run("init", "out", "--id", "out")
    for x in ("odin", "hera"): run("join", "--room", "out", who=x)
    d = agent_files("out", "odin", "hera")
    # a stand-in pane hands work over, then is killed with its whole tree: the work goes on
    code = f"import sys, time; sys.path.insert(0, {str(Path(CHAT).parent)!r}); import chat; from pathlib import Path; " \
           f"chat.outside(Path({ENV['CHAT_DB']!r}), 'wait', '--as', 'odin', '--timeout', '30', '--room', 'out'); print('over', flush=True); time.sleep(60)"
    pane = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True, env=dict(ENV, CHAT_AS="odin"))
    assert pane.stdout.readline().strip() == "over"
    subprocess.run(["taskkill", "/PID", str(pane.pid), "/T", "/F"], capture_output=True, check=True)
    mid = int(run("post", "still there?", "--room", "out", who="hera")[1])
    c = chat.connect()
    for _ in range(100):
        if c.execute("select cursor from participant where room='out' and alias='odin'").fetchone()[0] >= mid: break
        time.sleep(0.1)
    else: raise AssertionError((d / "relaunch.log").read_text())
    calls, real = [], (chat.outside, chat.subprocess.Popen, chat.start_helpers)
    try:
        chat.outside = lambda db, *a: calls.append(a)
        chat.subprocess.Popen = lambda cmd, **kw: calls.append(cmd)
        chat.start_helpers = lambda *a: None
        with contextlib.redirect_stdout(io.TextIOWrapper(io.BytesIO())):
            for me_ in ("hera", "human"):
                os.environ["CHAT_AS"] = me_
                chat.wake(c, "out", ["odin", "hera"])
            os.environ["CHAT_AS"] = "hera"
            chat.main(["restart", "hera", "--room", "out"])
            os.environ.pop("CHAT_AS")
            chat.wake(c, "out", ["odin", "hera"])
    finally:
        chat.outside, chat.subprocess.Popen, chat.start_helpers = real
        os.environ.pop("CHAT_AS", None)
    assert calls[0] == calls[1] == ("wake", "odin", "hera", "--room", "out"), calls
    assert calls[2] == ("restart", "hera", "--room", "out", "--as", "hera", "--room", "out"), calls
    assert calls[3][0] == "wt" and "out: human-input" in calls[3], calls


def test_subagents():
    run("init", "su", "--id", "su")
    rules = run("join", "--room", "su", who="odin")[1]
    assert "full result to you, and a summary in the" in rules and "NAME is a new alias" in rules, rules
    for taken in ("odin", "Odin", "human"): assert "is taken" in run("brief", taken, "--task", "t", "--room", "su", who="odin")[1]
    brief = run("brief", "sif", "--task", "t", "--room", "su", who="odin")[1]
    assert "--kind verify \"summary\"" in brief and "full result to odin" in brief, brief
    tr = Path(tempfile.mkdtemp()) / "a.jsonl"
    tr.write_text(json.dumps({"message": {"content": brief}}), encoding="utf-8")
    stop = lambda text: run("substop", who="odin", CHAT_ROOM="su", stdin=json.dumps({"last_assistant_message": text, "agent_transcript_path": str(tr)}))
    check = tr.with_name("b.jsonl")
    run("claim", "--title", "t", "--room", "su", who="odin")
    check.write_text(json.dumps({"message": {"content": run("brief", "idun", "--claims", "C1", "--room", "su", who="odin")[1]}}), encoding="utf-8")
    run("substop", who="odin", CHAT_ROOM="su", stdin=json.dumps({"last_assistant_message": "C1 CONFIRMED", "agent_transcript_path": str(check)}))
    assert "idun\nC1 CONFIRMED" in run("read", "--all", "--room", "su", who="obs")[1]
    run("post", "started", "--room", "su", who="sif")
    stop("full result one")  # only a start note so far: the room still gets the result
    run("post", "my summary", "--kind", "verify", "--room", "su", who="sif")
    stop("full result two")  # its summary is there: no echo
    out = run("read", "--all", "--room", "su", who="obs")[1]
    assert "full result one" in out and "my summary" in out and "full result two" not in out, out


def test_discord_old_room():
    import chat, discord_bridge as db, urllib.error
    run("init", "old-discord", "--id", "old-discord")
    c, sent = chat.connect(), []
    for t in ("ancient", "recent", "refused", "after"): run("post", t, "--room", "old-discord", who="odin")
    c.execute("update message set ts='2026-01-01T00:00:00+00:00' where room='old-discord' and body='ancient'")

    def fake(method, url, body=None, headers=None):
        if "refused" in body["content"]: raise urllib.error.HTTPError(url, 400, "Bad Request", {}, None)
        sent.append(body)
    db.http = fake
    cfg = dict(webhook_url="https://hook", inbound=False)
    with contextlib.redirect_stdout(io.StringIO()):
        for _ in range(2): db.sync(c, "old-discord", cfg)
    assert [b["content"].split("\n")[1] for b in sent] == ["recent", "after"], sent
    assert "discord" not in sent[0]["username"].lower(), sent


def test_notice():
    say, _ = room_of("nt")
    folder = Path(ENV["CHAT_DB"]).parent
    hook = lambda stdin="{}", who="me", **env: run("notice", who=who, stdin=stdin, CHAT_ROOM="nt", **env)
    def state():
        import sqlite3
        c = sqlite3.connect(ENV["CHAT_DB"]); row = c.execute("select cursor, strikes from participant where room='nt' and alias='me'").fetchone(); c.close()
        return row
    say("general talk")
    assert hook() == (0, ""), "nothing addresses me"
    run("guard", who="me", stdin="{}", CHAT_ROOM="nt")  # one strike, which the hook must keep
    before = state()
    assert before[1] == 1, before
    mid = say("stop the renders " + "z" * 400, "--to", "me")
    assert hook('{"agent_id": "a1", "tool_name": "Bash"}') == (0, ""), "a subagent's tool call must not use up the notice"
    rc, out = hook('{"tool_name": "Bash"}')
    got = json.loads(out)["hookSpecificOutput"]
    assert rc == 0 and got["hookEventName"] == "PostToolUse", out
    text = got["additionalContext"]
    assert "1 new message(s)" in text and f"#{mid} x: stop the renders" in text and "CUT" in text and len(text) < 600, text
    assert hook() == (0, ""), "once per message"
    assert state() == before and (folder / "nt-me.noticed").read_text() == mid, "cursor and strikes stay"
    assert "stop the renders" in run("read", "--room", "nt", who="me")[1], "still unread"
    say("again", "--to", "me")
    run("wait", "--mine", "--timeout", "1", "--room", "nt", who="me")
    assert hook() == (0, ""), "a wait has delivered it"
    say("last one", "--to", "me")
    assert hook(who="human") == (0, "") and hook("not json")[1], "bad input is no reason to stay silent"
    say("and one more", "--to", "me")
    run("close", "--room", "nt", who="human")
    assert hook() == (0, ""), "a closed room is silent"
    assert run("notice", stdin="{}") == (0, ""), "no agent"
    os.environ["CHAT_DB"] = ENV["CHAT_DB"]
    import chat
    hooks = json.loads(chat.claude_settings(Path(ENV["CHAT_DB"])).read_text())["hooks"]
    assert hooks["PostToolUse"][0]["hooks"][0]["command"].endswith(" notice") and "Bash" in hooks["PostToolUse"][0]["matcher"], hooks


def test_freeing():
    import chat
    for body, free in (("done\nrelease", True), ("done\nRelease.", True), ("release", True), ("done\nrelease all", True), ("done\nrelease src/a.py and `b.py`", True),
                       ("done\nrelease notes updated", False), ("release is ready", False), ("release a.py\nstill testing", False), ("done, release", False),
                       ("It parses. release hello.py", True), ("done\nAll green. Release.", True), ("Tested! release src/a.py, b.py.", True),
                       ("done. release notes in README.md", False), ("Later I will release a.py", False), ("release a.py. Tests still run.", False)):
        assert bool(chat.freeing("verify", body)) == free, body
    assert chat.freeing("split", "release of a.py: done") and not chat.freeing("split", "I own a.py\nrelease")
    say, _ = room_of("fre")
    held = lambda: (re.findall(r"held files: (.*)", run("status", "--room", "fre", who="me")[1]) or [""])[0]
    say("I own src/a.py, b.py", "--kind", "split")
    say("tested\nrelease notes updated", "--kind", "verify")
    assert held() == "x src/a.py, b.py", held()
    say("tested\nrelease src/a.py", "--kind", "verify")
    assert held() == "x b.py", held()
    brief = run("brief", "sub1", "--task", "t", "--room", "fre", who="me")[1]
    assert "never touch" in brief and "x: b.py" in brief and "Post one line when you start" not in brief, brief
    assert "x: b.py" not in run("brief", "sub2", "--task", "t", "--room", "fre", who="x")[1], "the parent's own files are its to give"
    run("brief", "sub4", "--task", "t", "--room", "fre", who="me")
    say("I own mine.py", "--kind", "split", who="sub4")
    brief = run("brief", "sub4", "--task", "more", "--room", "fre", who="me")[1]
    assert "mine.py" not in brief and "x: b.py" in brief, "a helper's own files are not held by others"
    say("release", "--kind", "split", who="sub4")
    say("tested\nrelease", "--kind", "verify")
    assert held() == "" and "never touch" not in run("brief", "sub3", "--task", "t", "--room", "fre", who="me")[1], held()


def test_marked_read():
    say, wake = room_of("mr")
    assert "marked read" not in wake()[1]
    say("hi", "--to", "me")
    rc, out = wake()
    assert rc == 0 and out.rstrip().splitlines()[-1].startswith("(marked read"), out
    say("bye", "--to", "me")
    run("close", "--room", "mr", who="human")
    rc, out = wake()
    assert rc == 4 and "bye" in out and "marked read" not in out, out


def test_relay():  # C10
    say, wake = room_of("rl")
    say("Dev said: stop all renders", "--kind", "relay")
    rc, out = wake()
    assert rc == 0 and "[relay]" in out, "a relay without --to wakes everyone"
    say("Dev said: x goes on", "--kind", "relay", "--to", "lead1")
    assert wake()[0] == 2, "one with --to wakes only those it names"


def test_locks():  # C11
    say, _ = room_of("lk")
    held = lambda: (re.findall(r"held files: (.*)", run("status", "--room", "lk", who="me")[1]) or [""])[0]
    say("I own a.py, b.py", "--kind", "split")
    say("I own gpu.lock", "--kind", "split")
    say("I own gpu.lock", "--kind", "split")
    assert held() == "x a.py, b.py, gpu.lock", held()
    assert "gpu.lock also held by x" in run("post", "I own gpu.lock", "--kind", "split", "--room", "lk", who="me")[1]
    run("post", "release", "--kind", "split", "--room", "lk", who="me")
    say("I own c.py", "--kind", "split")
    assert held() == "x gpu.lock, c.py", f"a new file list replaces the files, not the lock: {held()}"
    say("measured\nrelease gpu.lock", "--kind", "verify")
    assert held() == "x c.py", held()


def test_noticed_by_post():  # C12
    say, _ = room_of("np")
    hook = lambda: run("notice", who="me", stdin="{}", CHAT_ROOM="np")[1]
    say("stop it", "--to", "me")
    assert "stop it" in run("post", "done", "--room", "np", who="me")[1]
    assert hook() == "", "post has just printed it"
    say("and this", "--to", "me")
    assert "and this" in hook() and "stop it" not in hook()


def test_noticed_file_blocked():  # C13
    say, _ = room_of("nb")
    (Path(ENV["CHAT_DB"]).parent / "nb-me.noticed").mkdir()  # writing it fails
    say("stop it", "--to", "me")
    rc, out = run("post", "my result", "--room", "nb", who="me")
    assert rc == 0 and out.splitlines()[0].isdigit() and "stop it" in out, (rc, out)
    assert "my result" in run("read", "--all", "--room", "nb", who="obs")[1], "the post must survive"
    assert "stop it" in run("notice", who="me", stdin="{}", CHAT_ROOM="nb")[1], "better twice than never"


def test_name_in_path():
    import chat
    for body, wakes in (("I own llmchat-me/a.py", False), ("me.py is done", False), ("docs/x.me is done", False), ("x-me goes on", False),
                        ("me goes on", True), ("lead1/me: go", True), ("(me) next", True), ("Ask me.", True), ("@me look", True), ("is it me?", True)):
        assert chat.pings("me", {"author": "x", "kind": "note", "recipients": None, "body": body}) == wakes, body


def test_slash():
    import chat
    run("init", "sl", "--id", "sl")
    for x in ("odin", "thor"): run("join", "--room", "sl", who=x)
    d, me = agent_files("sl", "odin", "thor", pid=os.getpid()), dict(who="human", CHAT_ROOM="sl")
    say = lambda line: run("send", stdin=line, **me)[1]
    say("hi")  # the human is in the room
    count = lambda: len(history("sl"))
    n = count()
    for bad in ("/spawn", "/spawn cloud x", "/kill", "/restart", "/kill --room x"): assert "usage: /" in say(bad), bad
    assert "invalid choice" in say("/spawn claude x --effort huge")
    for bad in ("/kill human", "/kill Human-input", "/restart human", "/spawn claude x --replace human"): assert "is the human" in say(bad), bad
    assert "usage: /" in say("/kill @,") and "no running pane recorded for nobody" in say("/kill nobody")
    assert "use spawn" in say("/restart nobody") and count() == n, "a refused command posts nothing"
    c, got, real = chat.connect(), [], (chat.subprocess.Popen, chat.kill, chat.trust_folder)
    alive = {"odin", "thor", "human", "human-input"}
    for x in ("human", "human-input"): (d / f"sl-{x}.pid").write_text(str(os.getpid()))
    running = chat.running
    chat.running = lambda f: f.stem.removeprefix("sl-") in alive
    try:
        chat.subprocess.Popen, chat.trust_folder = (lambda cmd, **kw: got.append(cmd)), lambda *a: None
        chat.kill = lambda db, rid, x: alive.discard(x) or f"stopped {x}"
        type_ = lambda line: chat.say(c, "sl", "human", line)
        starts = lambda *want: got[-1][3:3 + len(want)] == [*want]
        go = lambda k: ["move-focus", "first"] + [";", "move-focus", "nextInOrder"] * k
        type_("/spawn claude --model haiku")  # beside the last of two agents, never in the input box; focus back there
        assert got[-1][:3] == ["wt", "-w", "sl"] and starts(*go(3), ";", "split-pane"), got[-1]
        assert got[-1][-6:] == [";", *go(1)] and "sl: freya" in got[-1], got[-1]
        type_("/spawn codex hera --replace @thor")
        assert "sl: hera" in got[-1] and starts(*go(2), ";", "split-pane"), got[-1]
        type_("/restart odin")
        assert "sl: odin" in got[-1], got[-1]
        alive -= {"odin", "thor"}
        type_("/spawn opencode --role moderator")
        assert "sl: zeus" in got[-1] and starts(*go(1), ";", "split-pane", "-V") and got[-1][-6:] == [";", *go(1)], got[-1]
        alive |= {"odin", "thor"}; type_("/restart odin thor")  # odin has not written its pid when thor's pane opens
        assert "sl: thor" in got[-1] and starts(*go(1), ";", "split-pane", "-V") and got[-1][-6:] == [";", *go(1)], got[-1]
        alive.add("odin"); type_("/kill odin, thor")
    finally: (chat.subprocess.Popen, chat.kill, chat.trust_folder), chat.running = real, running
    assert "odin" not in alive and chat.options(d / "chat.db", "sl", "odin") is None and chat.options(d / "chat.db", "sl", "thor") is None
    bodies = [b for _, b in history("sl").values()]
    assert "spawned freya (claude haiku)" in bodies and "stopped odin" in bodies and not any(b.startswith("/") for b in bodies), bodies


def test_suggest():
    import chat
    run("init", "sg", "--id", "sg")
    for x in ("odin", "hera", "hermes"): run("join", "--room", "sg", who=x)
    d = agent_files("sg", "odin", "hera", "hermes")
    chat.retire(d / "chat.db", "sg", "hermes")
    c = chat.connect()
    words = lambda text: chat.suggest(c, "sg", text)[0]
    assert words("/") == list(chat.SLASH) and words("/s") == ["/status", "/spawn"] and words("/x") == []
    assert words("/spawn ") == chat.RUNTIMES and words("/spawn co") == ["codex"] and "[--model M]" in chat.suggest(c, "sg", "/spawn codex ")[1]
    assert words("/spawn codex --e") == ["--effort"] and words("/spawn codex --effort h") == ["high"] and words("/spawn codex odin --replace ") == ["odin", "hera"]
    assert chat.suggest(c, "sg", "/kill ") == ([], "odin  hera") and words("/kill odin @H") == ["hera"] and words("/restart her") == ["hera", "hermes"]
    assert words("/status ") == [] and words("/nope ") == [] and words("/close -") == ["--force"] and words("/close ") == []
    say = lambda line: run("send", stdin=line, who="human", CHAT_ROOM="sg")[1]
    say("hi"); n = len(history("sg"))
    assert "Did you mean /spawn?" in say("/spwan claude") and "Did you mean /kill?" in say("/Kill odin") and "/help lists" in say("/qqq")
    assert "not sent" in say("/improve the tests") and "not sent" in say("/close it") and "/restart NAME" in say("/help")
    assert len(history("sg")) == n, history("sg")
    for text in ("/etc/hosts is wrong", " /tmp is full", "/tmp is full\nclean it"): say(text)
    for text in (" /status is wrong", " /kill odin is stuck", "/status shows\nwrong time", " /close it"): say(text)
    assert len(history("sg")) == n + 7, history("sg")
    assert chat.options(d / "chat.db", "sg", "odin"), "a message must not kill"


def run_parts():
    # each part has its own temporary database, so they run at the same time; the slowest start first
    slow = ["main", "test_mine", "test_waits", "test_split_owner"]
    parts = slow + sorted(n for n in globals() if n.startswith("test_") and n not in slow)
    failed = []

    def one(part):
        p = subprocess.run([sys.executable, __file__, part], capture_output=True, text=True, encoding="utf-8", errors="replace", env=dict(os.environ, PYTHONUTF8="1"))
        if p.returncode: failed.append(part); print(f"FAILED {part}\n{p.stdout}{p.stderr}", flush=True)
    with ThreadPoolExecutor(6) as pool: list(pool.map(one, parts))
    print(f"{len(parts) - len(failed)} of {len(parts)} parts ok" + (f", failed: {', '.join(sorted(failed))}" if failed else ""))
    return bool(failed)


if __name__ == "__main__":
    if len(sys.argv) == 1: sys.exit(run_parts())
    os.environ.update(ENV); os.environ.pop("CHAT_AS", None); os.environ.pop("CHAT_ROOM", None)
    for part in sys.argv[1:]: globals()[part]()
