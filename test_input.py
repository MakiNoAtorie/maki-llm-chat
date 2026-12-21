"""Types real keys into the input pane in its own hidden console (Windows only): python test_input.py"""
import ctypes, os, subprocess, sys, tempfile, time
from ctypes import wintypes as w
from pathlib import Path
import chat

k = ctypes.WinDLL("kernel32", use_last_error=True)
k.CreateFileW.restype = w.HANDLE
VK = {"up": 38, "down": 40, "home": 36, "end": 35, "left": 37, "bs": 8, "enter": 13, "esc": 27}
CTRL, SHIFT = 8, 16


class Key(ctypes.Structure):
    _fields_ = [("type", w.WORD), ("down", w.BOOL), ("repeat", w.WORD), ("vk", w.WORD), ("scan", w.WORD),
                ("ch", w.WCHAR), ("state", w.DWORD)]


def keys(h, *items):
    """'<up>', '<c-up>' or '<s-enter>' is a key; anything else is typed."""
    for it in items:
        if it.startswith("<"):
            mod, _, name = it[1:-1].rpartition("-")
            evs = [(VK.get(name) or ord(name.upper()), {"enter": "\r", "esc": "\x1b", "c": "\x03", "z": "\x1a", "bs": "\b"}.get(name, "\0"), {"c": CTRL, "s": SHIFT}.get(mod, 0))]
        else:
            evs = [(0, ch, 0) for ch in it]
        for vk, ch, st in evs:
            for down in (1, 0):
                n = w.DWORD()
                assert k.WriteConsoleInputW(w.HANDLE(h), ctypes.byref(Key(1, down, 1, vk, 0, ch, st)), 1, ctypes.byref(n))
        time.sleep(0.03)


def main(part):
    home = Path(tempfile.mkdtemp())
    out = home / "sent.txt"
    # stand-in for `python chat.py send`: one repr per sent message
    (home / "chat.py").write_text(f"import sys\nopen({str(out)!r}, 'a').write(repr(sys.stdin.buffer.read().decode('utf-8-sig').strip()) + '\\n')")
    chat.HERE = home / "chat.py"
    ps = home / "in.ps1"
    ps.write_text("[Console]::SetWindowSize(40, 12); [Console]::SetBufferSize(40, 12)\n"  # like Windows Terminal: no scrollback
                  + chat.input_pane(home / "chat.db"), encoding="utf-8-sig")
    si = subprocess.STARTUPINFO(dwFlags=subprocess.STARTF_USESHOWWINDOW, wShowWindow=0)
    p = subprocess.Popen(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(ps)],
                         creationflags=subprocess.CREATE_NEW_CONSOLE, startupinfo=si)
    try:
        time.sleep(4)
        k.FreeConsole()
        assert k.AttachConsole(p.pid), ctypes.get_last_error()
        h = k.CreateFileW("CONIN$", 0xC0000000, 3, None, 3, 0, None)

        def sent(*items):
            n = len(out.read_text().splitlines()) if out.exists() else 0
            keys(h, *items, "<enter>")
            for _ in range(50):
                got = out.read_text().splitlines() if out.exists() else []
                if len(got) > n: return eval(got[-1])
                time.sleep(0.2)
            raise AssertionError(f"nothing sent for {items}")

        sent("first")
        sent("second")
        res = {}
        long = "a" * 100
        if part == "short":
            res["up moves one row"] = (sent(long, "<up>", "X"), "a" * 59 + "X" + "a" * 41)
            res["up then down"] = (sent(long, "<up>", "<up>", "<down>", "X"), "a" * 59 + "X" + "a" * 41)
            res["up on one row"] = (sent("draft", "<up>", "<up>", "!"), "draft!")
            res["up over line breaks"] = (sent("one", "<s-enter>", "two", "<up>", "X"), "oneX\ntwo")  # same screen column: ">> " is wider than "> "
            sent("other"); sent("draft!")
            res["recall"] = (sent("<c-up>", "<c-up>", "?"), "other?")
            res["draft survives recall + edit"] = (sent("draft", "<c-up>", "<up>", "z", "<c-down>", "2"), "draft2")
            res["sending a recalled one"] = (sent("keep me", "<c-up>", "+"), "draft2+")
            res["  keeps the draft"] = (sent("<c-up>"), "keep me")
            res["esc"] = (sent("oops", "<esc>", "<c-up>"), "oops")
            res["ctrl+c"] = (sent("oops2", "<c-c>", "<c-up>"), "oops2")
        else:
            huge = "".join(chr(97 + i % 26) for i in range(700))  # taller than the pane
            at = lambda i, x="X": huge[:i] + x + huge[i:]
            res["tall: up to the top"] = (sent(huge, *["<up>"] * 20, "X"), at(19))
            res["tall: and back down"] = (sent(huge, *["<up>"] * 20, *["<down>"] * 5, "X"), at(219))
            res["tall: down to the end"] = (sent(huge, *["<up>"] * 20, *["<down>"] * 30, "<end>", "X"), huge + "X")
            res["tall: home"] = (sent(huge, "<home>", "X"), at(0))
            res["tall: home, end"] = (sent(huge, "<home>", "<end>", "X"), huge + "X")
            res["tall: left"] = (sent(huge, *["<left>"] * 500, "X"), at(200))
            res["tall: backspace over the edge"] = (sent(huge, *["<up>"] * 11, *["<bs>"] * 45, "X"), huge[:214] + "X" + huge[259:])
            res["tall: undo after scrolling"] = (sent(huge, "<home>", "X", "<c-z>", "<c-z>"), huge)
            res["tall: draft survives recall"] = (sent(huge, "<home>", "<c-up>", "<c-down>", "X"), huge + "X")
            res["tall: esc"] = (sent(huge, "<home>", "<esc>", "<c-up>"), huge)
            keys(h, huge, "<home>"); time.sleep(1)
            o = k.CreateFileW("CONOUT$", 0xC0000000, 3, None, 3, 0, None); buf = ctypes.create_unicode_buffer(41)
            k.ReadConsoleOutputCharacterW(w.HANDLE(o), buf, 40, w.DWORD(0), ctypes.byref(w.DWORD()))
            res["tall: the top is on screen"] = (buf.value, "> " + huge[:38])
        return res
    finally:
        k.FreeConsole(); k.AttachConsole(-1)
        p.kill()


if __name__ == "__main__":
    if len(sys.argv) == 1:  # one console per part, at the same time
        ps = [subprocess.Popen([sys.executable, __file__, part]) for part in ("short", "tall")]
        sys.exit(any([p.wait() for p in ps]))
    res = main(sys.argv[1])
    bad = {n: v for n, v in res.items() if v[0] != v[1]}
    print(f"FAIL {bad}" if bad else f"ok {sys.argv[1]}: {len(res)} checks", flush=True)
    sys.exit(bool(bad))
