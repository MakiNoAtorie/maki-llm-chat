"""Self-check for launcher.py: python test_launcher.py"""
import contextlib, io, tempfile
import launcher


def items():
    return [dict(x) for x in launcher.DEFAULTS]


def test_pick():
    it = items()  # Opus and DeepSeek start ticked
    with contextlib.redirect_stdout(io.StringIO()):
        got = launcher.pick(it, ["down", " ", "up", " ", "up", " ", "\r"])
    assert [x["label"] for x in got] == ["Claude Sonnet", "opencode DeepSeek v4 pro", "Moderator: Claude Haiku"], got
    with contextlib.redirect_stdout(io.StringIO()):
        assert not launcher.pick(items(), ["\x1b"])


def test_command():
    chosen = [x for x in items() if x["runtime"] != "codex"]
    out, d = io.StringIO(), tempfile.mkdtemp()
    with contextlib.redirect_stdout(out):
        launcher.launch(chosen, d, dry_run=True)
    cmd = out.getvalue()
    assert [x["alias"] for x in chosen] == ["odin", "hera", "thor", "zeus"]
    for a in ("odin", "hera", "thor", "zeus", "human"): assert f"chat: {a}" in cmd, a
    assert "-s 0.667" in cmd and "-s 0.500" in cmd, cmd  # three agents, equal widths
    zeus = open(f"{d}/.llmchat/chat-zeus.ps1", encoding="utf-8-sig").read()
    assert "--role moderator" in zeus and "--model 'haiku'" in zeus, zeus


def test_no_agent():
    try:
        launcher.launch([dict(launcher.DEFAULTS[-1])], tempfile.mkdtemp(), dry_run=True)
    except SystemExit:
        return
    raise AssertionError("a moderator alone must be refused")


if __name__ == "__main__":
    for n, f in list(globals().items()):
        if n.startswith("test_"): f(); print("ok", n)
