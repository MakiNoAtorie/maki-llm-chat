"""Self-check for launcher.py: python test_launcher.py"""
import contextlib, io, json, os, tempfile
from pathlib import Path
FAKE_HOME = tempfile.mkdtemp()  # launches record folder trust in ~/.claude.json; never touch the real one
os.environ.update(USERPROFILE=FAKE_HOME, HOME=FAKE_HOME, CODEX_HOME=str(Path(FAKE_HOME) / ".codex"))
import launcher


def items():
    return [dict(x) for x in launcher.DEFAULTS]


def test_pick():
    it = items()  # Sol starts first and unticked; Opus, DeepSeek and the Haiku moderator start ticked
    with contextlib.redirect_stdout(io.StringIO()):
        got = launcher.pick(it, ["down", " ", "up", " ", "up", " ", "\r"])
    assert [x["label"] for x in got] == ["Codex gpt-6.2-sol", "opencode DeepSeek V4.1 Flash"], got
    with contextlib.redirect_stdout(io.StringIO()):
        assert not launcher.pick(items(), ["\x1b"])


def test_count():
    with contextlib.redirect_stdout(io.StringIO()):
        got = launcher.pick(items(), ["down", "right", "right", "down", "down", "-", "up", "up", "7", "²", "", "\r"])
    assert [x["label"] for x in got] == ["Claude Opus"] * 7 + ["Moderator: Claude Haiku"], got
    with contextlib.redirect_stdout(io.StringIO()):  # at most one moderator: ticking Luna unticks Haiku
        mods = launcher.pick(items(), ["up", "5", "up", " ", "\r"])
    assert [x["label"] for x in mods][-1] == "Moderator: Codex gpt-6-luna" and len(mods) == 3, mods
    out, d = io.StringIO(), tempfile.mkdtemp()
    with contextlib.redirect_stdout(out):
        launcher.launch(got, d, dry_run=True)
    cmd = out.getvalue()  # feed | 7 agents + moderator in columns of 3, 3, 2; input under the feed
    assert cmd.count("split-pane -V") == 3 and cmd.count("split-pane -H") == 6 and "-V -s 0.5 " in cmd, cmd
    # column starts first (odin, loki, baldur), then the last column fills first (zeus), back to column 0 (thor, freya)
    assert cmd.index(": loki") < cmd.index(": baldur") < cmd.index(": zeus") < cmd.index(": tyr") < cmd.index(": thor"), cmd
    assert cmd.rstrip().split(" ; ")[-1].startswith("split-pane -H -s 0.4"), cmd  # the input pane opens last and keeps the focus


def test_command():
    chosen = [x for x in items() if x["runtime"] != "codex"]
    out, d = io.StringIO(), tempfile.mkdtemp()
    with contextlib.redirect_stdout(out):
        launcher.launch(chosen, d, dry_run=True)
    cmd = out.getvalue()
    assert [x["alias"] for x in chosen] == ["odin", "thor", "kitsune", "zeus"]  # Norse for Claude, Japanese for opencode
    rid = d.rsplit("\\", 1)[-1].lower().replace("_", "-")
    for a in ("odin", "thor", "kitsune", "zeus", "human"): assert f"{rid}: {a}" in cmd, (a, rid, cmd)
    assert "-V -s 0.500" in cmd and "-H -s 0.500" in cmd and "0.667" not in cmd, cmd  # two columns of two, equal
    zeus = open(f"{d}/.llmchat/{rid}-zeus.ps1", encoding="utf-8-sig").read()
    assert "--role moderator" in zeus and "--model 'haiku'" in zeus and "--session-id" in zeus, zeus
    assert json.load(open(f"{d}/.llmchat/{rid}-zeus.json"))["session"] in zeus  # restart resumes this session


def test_two_folders():
    ids = []
    for _ in range(2):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            folder = tempfile.mkdtemp()
            launcher.launch(items()[1:2], folder, dry_run=True)
        ids.append(out.getvalue().split(" -w ")[1].split()[0])
    assert ids[0] != ids[1], ids
    trusted = json.loads((Path(FAKE_HOME) / ".claude.json").read_text())["projects"]
    assert trusted[Path(folder).resolve().as_posix()]["hasTrustDialogAccepted"], trusted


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
