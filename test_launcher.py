"""Self-check for launcher.py: python test_launcher.py"""
import contextlib, io, json, os, tempfile
from pathlib import Path
FAKE_HOME = tempfile.mkdtemp()  # launches record folder trust in ~/.claude.json; never touch the real one
os.environ.update(USERPROFILE=FAKE_HOME, HOME=FAKE_HOME, CODEX_HOME=str(Path(FAKE_HOME) / ".codex"))
import launcher


def items():
    return [dict(x) for x in launcher.DEFAULTS]


def test_pick():
    it = items()  # Opus, DeepSeek and the Haiku moderator start ticked
    with contextlib.redirect_stdout(io.StringIO()):
        got = launcher.pick(it, ["down", " ", "up", " ", "up", " ", "\r"])
    assert [x["label"] for x in got] == ["Claude Sonnet", "opencode DeepSeek V4.1 Flash"], got
    with contextlib.redirect_stdout(io.StringIO()):
        assert not launcher.pick(items(), ["\x1b"])


def test_count():
    with contextlib.redirect_stdout(io.StringIO()):
        got = launcher.pick(items(), ["right", "right", "down", "down", "-", "up", "up", "7", "²", "", "\r"])
    assert [x["label"] for x in got] == ["Claude Opus"] * 7 + ["Moderator: Claude Haiku"], got
    with contextlib.redirect_stdout(io.StringIO()):  # at most one moderator: ticking Luna unticks Haiku
        mods = launcher.pick(items(), ["up", "5", "up", " ", "\r"])
    assert [x["label"] for x in mods][-1] == "Moderator: Codex gpt-6-luna" and len(mods) == 3, mods
    out, d = io.StringIO(), tempfile.mkdtemp()
    with contextlib.redirect_stdout(out):
        launcher.launch(got, d, dry_run=True)
    cmd = out.getvalue()  # feed | odin over 6 agents + moderator in columns of 3, 2, 2; input under the feed
    assert cmd.count("split-pane -V") == 3 and cmd.count("split-pane -H") == 6 and "-V -s 0.5 " in cmd, cmd
    # odin, column starts (thor, tyr, baldur), then the last column fills first (zeus), back to column 0 (freya, loki)
    at = [cmd.index(f": {a}") for a in "odin thor tyr baldur zeus frigg freya loki".split()]
    assert at == sorted(at) and "-H -s 0.5 " in cmd, cmd
    assert cmd.rstrip().split(" ; ")[-1].startswith("split-pane -H -s 0.4"), cmd  # the input pane opens last and keeps the focus


def test_command():
    chosen = [x for x in items() if x["runtime"] != "codex"]
    out, d = io.StringIO(), tempfile.mkdtemp()
    with contextlib.redirect_stdout(out):
        launcher.launch(chosen, d, dry_run=True)
    cmd = out.getvalue()
    assert [x["alias"] for x in chosen] == ["odin", "thor", "kitsune", "zeus"]  # Norse for Claude, Japanese for opencode
    rid = d.rsplit("\\", 1)[-1].lower().replace("_", "-").strip("-")
    for a in ("odin", "thor", "kitsune", "zeus", "human"): assert f"{rid}: {a}" in cmd, (a, rid, cmd)
    assert "-V -s 0.500" in cmd and "-H -s 0.500" in cmd and "0.667" not in cmd, cmd  # odin over columns of two and one
    zeus = open(f"{d}/.llmchat/{rid}-zeus.ps1", encoding="utf-8-sig").read()
    assert "--role moderator" in zeus and "--model 'haiku'" in zeus and "--session-id" in zeus, zeus
    assert json.load(open(f"{d}/.llmchat/{rid}-zeus.json"))["session"] in zeus  # restart resumes this session


def test_two_folders():
    ids = []
    for _ in range(2):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            folder = tempfile.mkdtemp()
            launcher.launch(items()[:1], folder, dry_run=True)
        ids.append(out.getvalue().split(" -w ")[1].split()[0])
    assert ids[0] != ids[1], ids
    trusted = json.loads((Path(FAKE_HOME) / ".claude.json").read_text())["projects"]
    assert trusted[Path(folder).resolve().as_posix()]["hasTrustDialogAccepted"], trusted


def test_past_sessions():
    folder, other = tempfile.mkdtemp(), tempfile.mkdtemp()
    with contextlib.redirect_stdout(io.StringIO()):
        for _ in range(2): launcher.launch(items()[:1], folder, dry_run=True)
    db = Path(folder).resolve() / ".llmchat" / "chat.db"
    c = launcher.chat.connect(db)
    new, old = [r[0] for r in c.execute("select id from room order by rowid desc")]
    for rid in (old, new): launcher.chat.post(c, rid, "human", f"fix the\n{rid} " + "\u65e5" * 200)
    c.execute("update message set ts='2026-01-02T03:04:05+00:00' where room=?", (old,))
    launcher.chat.create_room(c, "no agents", rid="bare")
    launcher.chat.post(c, "bare", "human", "nothing to relaunch")
    (Path(other) / ".llmchat").mkdir()
    (Path(other) / ".llmchat" / "chat.db").write_text("not a database, and long enough to be read as one" * 20)
    past = launcher.past_sessions(folder)
    assert launcher.past_sessions(other) == launcher.past_sessions(tempfile.mkdtemp()) == []
    assert [x["room"] for x in past] == [new, old] and past[1]["said"].startswith(f"fix the {old}"), past
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        got = launcher.pick(items(), ["up", " ", "5", "\r"], past)
        assert isinstance(launcher.pick(items(), ["\r"], past), list)  # enter on an agent still starts a new room
    assert got["room"] == old and "Past sessions" in out.getvalue() and "2026-01-0" in out.getvalue(), got
    with contextlib.redirect_stdout(io.StringIO()) as none: launcher.pick(items(), ["\r"])
    assert "Past sessions: none" in none.getvalue()
    real_size, launcher.shutil.get_terminal_size = launcher.shutil.get_terminal_size, lambda: os.terminal_size((60, 10))
    try:
        out = io.StringIO()
        with contextlib.redirect_stdout(out): launcher.pick(items(), ["up", "\r"], past)
    finally: launcher.shutil.get_terminal_size = real_size
    frames = out.getvalue().split("\x1b[8A")  # 10 rows: help line, 8 rows of list, cursor
    assert len(frames) == 2 and frames[1].count("\n") == 8 and f"> 2026-01-0" in frames[1], frames
    assert launcher.clip("a\u200bb", 9) == "a b" and launcher.clip("\u200b" * 9, 3) == "   "
    assert launcher.cells("\u65e5") == 2 and launcher.clip("\u65e5" * 9, 5) == "\u65e5" * 2

    calls, real = [], (launcher.chat.rouse, launcher.chat.raise_window, launcher.chat.running)
    launcher.chat.rouse = lambda c, rid: calls.append("rouse")
    launcher.chat.raise_window = lambda m: calls.append("raise")
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            launcher.resume(got)  # still marked open, but its agents are gone
            assert calls == ["rouse", "raise"], calls
            launcher.chat.running = lambda f: 1
            launcher.resume(got)  # running: only its window comes forward
            assert calls == ["rouse", "raise", "raise"], calls
            c.execute("update room set status='closed' where id=?", (old,))
            launcher.resume(got)
            c.execute("update participant set alias='bob' where room=? and alias='human'", (new,))
            launcher.chat.running = lambda f: None
            launcher.resume(past[0])  # a room whose human has another alias
    finally:
        launcher.chat.rouse, launcher.chat.raise_window, launcher.chat.running = real
        os.environ.pop("CHAT_DB", None)
    assert calls[3:] == ["rouse", "raise"] * 2, calls
    r = c.execute("select * from room where id=?", (old,)).fetchone()
    assert r["status"] == "open" and not launcher.chat.deadline_passed(r)
    c.close()


def test_refused():
    mod = dict(launcher.DEFAULTS[-1])
    for chosen in ([mod], [items()[0], mod, dict(mod)]):
        try:
            launcher.launch(chosen, tempfile.mkdtemp(), dry_run=True)
        except SystemExit:
            continue
        raise AssertionError(f"must be refused: {chosen}")


if __name__ == "__main__":
    for n, f in list(globals().items()):
        if n.startswith("test_"): f(); print("ok", n)
