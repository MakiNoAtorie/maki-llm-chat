"""Types real keys into the input pane in its own hidden console (Windows only): python test_input.py"""
import ctypes, os, random, sqlite3, subprocess, sys, tempfile, time
from ctypes import wintypes as w
from pathlib import Path
import chat, editbox

k = ctypes.WinDLL("kernel32", use_last_error=True)
k.CreateFileW.restype = w.HANDLE
VK = {"up": 38, "down": 40, "home": 36, "end": 35, "left": 37, "bs": 8, "enter": 13, "esc": 27}
CTRL, SHIFT = 8, 16
HANDLER = ctypes.WINFUNCTYPE(w.BOOL, w.DWORD)(lambda _: True)  # this test shares the console it breaks


def keys(h, *items):
    """'<up>', '<c-up>' or '<s-enter>' is a key; anything else is typed."""
    for it in items:
        if it.startswith("<"):
            mod, _, name = it[1:-1].rpartition("-")
            evs = [(VK.get(name) or ord(name.upper()), {"enter": "\r", "esc": "\x1b", "c": "\x03", "z": "\x1a", "y": "\x19", "bs": "\b"}.get(name, "\0"), {"c": CTRL, "s": SHIFT}.get(mod, 0))]
        else:
            evs = [(0, u, 0) for ch16 in [it.encode("utf-16-le")]
                   for u in (chr(int.from_bytes(ch16[i:i + 2], "little")) for i in range(0, len(ch16), 2))]
        for vk, ch, st in evs:
            for down in (1, 0):
                n = w.DWORD()
                assert k.WriteConsoleInputW(w.HANDLE(h), ctypes.byref(editbox.KeyEvent(1, down, 1, vk, 0, ch, st)), 1, ctypes.byref(n))
        time.sleep(0.005)


def test_rows():
    rnd = random.Random(1)
    for _ in range(3000):
        text = "".join(rnd.choice("aaab  \n語") for _ in range(rnd.randrange(60)))
        width = rnd.randrange(4, 15)
        rs = editbox.rows(text, width)
        assert rs[0][0] == 0 and rs[-1][1] == len(text)
        for (a, b), (c, _) in zip(rs, rs[1:]):
            assert c == b + (text[b:b + 1] == "\n" and c != b), (text, rs)
            if c == b and text[b - 1] != " ":  # cut inside a word: only if the word fills the whole row
                assert " " not in text[a:b] and editbox.span(text[a:b + 1]) > width, (text, width, rs)
        assert all(editbox.span(text[a:b].rstrip(" ")) <= width for a, b in rs), (text, width, rs)


def test_editor():
    def ed(text="", slots=("",)):
        e = editbox.Editor()
        e.slots, e.at = list(slots), len(slots) - 1
        for ch in text: e.insert(ch, typing=True)
        return e
    e = ed("draft", ["sent", ""])  # a recalled message erased: Enter or Esc goes back to the draft
    e.switch(-1); e.key("a"); e.key("bs")
    assert e.take() == "" and e.text == "draft"
    e = ed("hello"); e.key("a"); e.insert("x", typing=True); e.key("z")
    assert e.text == "hello"
    e.key("a"); e.key("bs"); e.take(); e.key("z")  # Enter on an emptied box keeps undo
    assert e.text == "hello"
    odd = "10\u00a0000\u202fkm\u3000\U0001f468\u200d\U0001f469 e\u0301"
    assert ed(odd).text == odd and ed("a\x07b").text == "ab"


def test_clipboard():
    """In a window station of its own, so the user's clipboard is not touched."""
    u = ctypes.WinDLL("user32", use_last_error=True)
    u.CreateWindowStationW.restype = w.HANDLE
    st = u.CreateWindowStationW(None, 0, 0x37F, None)
    assert st and u.SetProcessWindowStation(w.HANDLE(st)), ctypes.get_last_error()
    editbox.clipboard("héllo\n語😀")
    assert editbox.clipboard() == "héllo\r\n語😀"


def test_mouse():
    e = editbox.Editor(); e.width = 10
    e.insert("one two three\nab\u8a9ed")  # rows: "one two ", "three", "ab\u8a9ed"
    for (r, col), want in {(0, 4): 4, (1, 2): 10, (1, 99): 13, (0, 99): 7, (2, 3): 16, (2, 4): 17, (9, 0): 14, (-3, -1): 0}.items():
        e.point(r, col)
        assert e.pos == want and e.sel() == (want, want), ((r, col), e.pos, want)
    e.point(0, 4); e.point(0, 7, drag=True); e.insert("2", typing=True)
    assert e.text.startswith("one 2 three"), e.text


def test_complete():
    for text, words, want in (("/sp", ["/spawn"], "/spawn "), ("/", ["/kill", "/open"], "/kill "), ("/kill h", ["hera", "hermes"], "/kill her"),
                              ("/kill her", ["hera", "hermes"], "/kill hera "), ("/kill @O", ["odin"], "/kill odin "), ("/kill @he", ["hera", "hermes"], "/kill her"), ("/kill ", ["odin"], "/kill odin ")):
        assert editbox.complete(text, words) == want, (text, editbox.complete(text, words))
    assert editbox.clip("abcdef", 6) == "abcdef" and editbox.clip("abcdefg", 6) == "abc..."


def test_images():
    folder = Path(tempfile.mkdtemp())
    (folder / "2.png").touch()
    assert chat.image_paths("a [Image #2] b [Image #3]", folder) == f"a [Image #2: {folder / '2.png'}] b [Image #3]"
    e = editbox.Editor(); e.insert("see [Image #12]"); e.key("bs")
    assert e.text == "see "


def main(part):
    home = Path(tempfile.mkdtemp())
    db = home / "chat.db"
    env = dict(os.environ, CHAT_DB=str(db), CHAT_ROOM="r", CHAT_AS="human")
    subprocess.run([sys.executable, str(chat.HERE), "init", "t", "--id", "r"], env=env, check=True, stdout=subprocess.DEVNULL)
    ps = home / "in.ps1"
    ps.write_text("[Console]::SetWindowSize(40, 12); [Console]::SetBufferSize(40, 12)\n"  # like Windows Terminal: no scrollback
                  + chat.input_pane(), encoding="utf-8-sig")
    si = subprocess.STARTUPINFO(dwFlags=subprocess.STARTF_USESHOWWINDOW, wShowWindow=0)
    p = subprocess.Popen(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(ps)], env=env,
                         creationflags=subprocess.CREATE_NEW_CONSOLE, startupinfo=si)
    conn = sqlite3.connect(db)
    posts = lambda: [r[0] for r in conn.execute("select body from message where author='human' order by id")]
    try:
        time.sleep(1)
        k.FreeConsole()
        assert k.AttachConsole(p.pid), ctypes.get_last_error()
        h = k.CreateFileW("CONIN$", 0xC0000000, 3, None, 3, 0, None)

        def screen():
            o = k.CreateFileW("CONOUT$", 0xC0000000, 3, None, 3, 0, None)
            out = []
            for y in range(12):
                buf = ctypes.create_unicode_buffer(41)
                k.ReadConsoleOutputCharacterW(w.HANDLE(o), buf, 40, w.DWORD(y << 16), ctypes.byref(w.DWORD()))
                out.append(buf.value.rstrip())
            k.CloseHandle(w.HANDLE(o))
            return out

        def shows(want):
            """The screen once it contains these rows, else as it is after 5 s."""
            for _ in range(50):
                got = [r for r in screen() if r]
                if got[-len(want):] == want: break
                time.sleep(0.1)
            return got[-len(want):]

        for _ in range(100):
            if ">" in screen(): break
            time.sleep(0.1)
        else: raise AssertionError(f"no input box: {screen()}")

        def sent(*items):
            n = len(posts())
            keys(h, *items)
            left = w.DWORD(1)
            for _ in range(600):  # an Enter right behind typed text counts as pasted: let the box read it all first
                assert k.GetNumberOfConsoleInputEvents(w.HANDLE(h), ctypes.byref(left))
                if not left.value: break
                time.sleep(0.05)
            time.sleep(0.4)
            keys(h, "<enter>")
            for _ in range(400):
                if len(posts()) > n: return posts()[-1]
                time.sleep(0.05)
            raise AssertionError(f"nothing sent for {items}")

        sent("first")
        sent("second")
        res = {}
        long = "a" * 100
        if part == "short":
            res["up moves one row"] = (sent(long, "<up>", "X"), "a" * 63 + "X" + "a" * 37)
            res["up then down"] = (sent(long, "<up>", "<up>", "<down>", "X"), "a" * 63 + "X" + "a" * 37)
            res["up on one row"] = (sent("draft", "<up>", "<up>", "!"), "draft!")
            res["up over line breaks"] = (sent("one", "<s-enter>", "two", "<up>", "X"), "oneX\ntwo")
            keys(h, "ends in a line break\r"); time.sleep(0.5)
            res["a pasted last line break does not send"] = (sent("!"), "ends in a line break\n!")
            lock = sqlite3.connect(db, isolation_level=None)
            keys(h, "slow"); time.sleep(0.5)
            n = len(posts())
            lock.execute("begin immediate"); keys(h, "<enter>"); time.sleep(0.5)  # the box waits for the database
            keys(h, "one\rtwo\rthree"); time.sleep(0.3)
            lock.execute("commit"); lock.close(); time.sleep(1.5)
            res["a paste while sending is not split"] = (posts()[n:], ["slow"])
            res["  and stays in the box"] = (sent("!"), "one\ntwo\nthree!")
            words = "the quick brown fox jumps over the lazy sleeping dog"
            keys(h, words)
            want = ["> the quick brown fox jumps over the", "  lazy sleeping dog"]
            res["wraps between words"] = (shows(want), want)
            res["wrap adds nothing to the text"] = (sent(), words)
            res["type over a selection"] = (sent("one two", *["<s-left>"] * 3, "2"), "one 2")
            res["delete a word, undo"] = (sent("one two", "<c-bs>", "X", "<c-z>", "<c-z>", "!"), "one two!")
            res["paste of several lines"] = (sent("one\rtwo\rthree é 語😀"), "one\ntwo\nthree é 語😀")
            sent("other"); sent("draft!")
            res["recall"] = (sent("<c-up>", "<c-up>", "?"), "other?")
            res["draft survives recall + edit"] = (sent("draft", "<c-up>", "<up>", "z", "<c-down>", "2"), "draft2")
            res["sending a recalled one"] = (sent("keep me", "<c-up>", "+"), "draft2+")
            res["  keeps the draft"] = (sent("<c-up>"), "keep me")
            def mouse(x, y, buttons, flags=0):
                ev = editbox.MouseEvent(2, 0, x, y, buttons, 0, flags)
                assert k.WriteConsoleInputW(w.HANDLE(h), ctypes.byref(ev), 1, ctypes.byref(w.DWORD()))
            keys(h, "click here"); shows(["> click here"])
            y = screen().index("> click here")
            mouse(8, y, 1); mouse(8, y, 0); mouse(3, y, 0, 1); time.sleep(0.3)  # moving without a button changes nothing
            res["a click moves the cursor"] = (sent("X"), "click Xhere")
            keys(h, "drag this word"); shows(["> drag this word"])
            y = screen().index("> drag this word")
            mouse(7, y, 1); mouse(9, y, 1, 1); mouse(11, y, 1, 1); mouse(11, y, 0); time.sleep(0.3)
            res["a drag selects"] = (sent("a"), "drag a word")
            keys(h, "/res"); want = ["> /res", "  /restart NAME [NAME ...] - stop ag..."]
            res["a command shows its usage"] = (shows(want), want)
            keys(h, "<esc>")
            keys(h, "/sp"); time.sleep(0.3); keys(h, "\t"); time.sleep(0.3); keys(h, "co"); time.sleep(0.3); keys(h, "\t"); time.sleep(0.3)
            want = ["> /spawn codex"]
            res["tab completes"] = ([r for r in screen() if r][-2:-1], want)
            n = len(posts()); keys(h, "<esc>", "/spwan x"); time.sleep(0.3); keys(h, "<enter>")
            res["a typo is not sent"] = ("Didyoumean/spawn?" in "".join(shows([">"]) and screen()).replace(" ", "") and len(posts()) == n, True)
            res["a tab in a message"] = (sent("a", "\t", "b"), "a    b")
            res["esc"] = (sent("oops", "<esc>", "<c-up>"), "oops")
            res["ctrl+c"] = (sent("oops2", "<c-c>", "<c-up>"), "oops2")
        else:
            huge = "".join(chr(97 + i % 26) for i in range(700))  # taller than the pane
            at = lambda i, x="X": huge[:i] + x + huge[i:]
            res["tall: up to the top"] = (sent(huge, *["<up>"] * 20, "X"), at(34))
            res["tall: and back down"] = (sent(huge, *["<up>"] * 20, *["<down>"] * 5, "X"), at(219))
            res["tall: down to the end"] = (sent(huge, *["<up>"] * 20, *["<down>"] * 30, "<end>", "X"), huge + "X")
            res["tall: home"] = (sent(huge, "<home>", "X"), at(0))
            res["tall: home, end"] = (sent(huge, "<home>", "<end>", "X"), huge + "X")
            res["tall: left"] = (sent(huge, *["<left>"] * 500, "X"), at(200))
            res["tall: backspace over the edge"] = (sent(huge, *["<up>"] * 11, *["<bs>"] * 45, "X"), huge[:248] + "X" + huge[293:])
            res["tall: undo after scrolling"] = (sent(huge, "<home>", "X", "<c-z>", "<c-y>", "<c-z>", "<end>", "X"), huge + "X")
            res["tall: draft survives recall"] = (sent(huge, "<home>", "<c-up>", "<c-down>", "X"), huge + "X")
            res["tall: esc"] = (sent(huge, "<home>", "<esc>", "<c-up>"), huge)
            keys(h, huge, "<home>")
            res["tall: the top is on screen"] = (shows(["> " + huge[:37]] + ["  " + huge[i:i + 37] for i in range(37, 444, 37)]),
                                                 ["> " + huge[:37]] + ["  " + huge[i:i + 37] for i in range(37, 444, 37)])
        if part == "short":
            n = len(posts())
            subprocess.run([sys.executable, editbox.__file__, str(p.pid), "wake up"], creationflags=subprocess.CREATE_NO_WINDOW)
            time.sleep(1)
            res["type_into types and sends"] = (posts()[n:], ["wake up"])
            box = lambda: int(subprocess.run(["powershell", "-NoProfile", "-Command",
                f"$a = Get-CimInstance Win32_Process -Filter \"Name like 'python%'\"; $b = ($a | ? ParentProcessId -eq {p.pid}).ProcessId; "
                "($a | ? ParentProcessId -eq $b).ProcessId"],
                capture_output=True, text=True).stdout.split()[0])
            keys(h, "precious"); time.sleep(0.8)
            first = box()
            k.SetConsoleCtrlHandler(HANDLER, True)
            k.GenerateConsoleCtrlEvent(1, 0); time.sleep(0.5)
            res["ctrl+break does not kill the box"] = (box(), first)
            os.kill(first, 9)
            res["the draft survives a crash"] = (shows(["> precious"]), ["> precious"])
            res["  and can be sent"] = (sent("!"), "precious!")
        return res
    finally:
        k.FreeConsole(); k.AttachConsole(-1)
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(p.pid)], capture_output=True)  # the pane and its input box


if __name__ == "__main__":
    if len(sys.argv) == 1:  # one console per part, at the same time
        ps = [subprocess.Popen([sys.executable, __file__, part]) for part in ("short", "tall", "units")]
        sys.exit(any([p.wait() for p in ps]))
    if sys.argv[1] == "units":
        test_rows(); test_editor(); test_mouse(); test_complete(); test_images(); test_clipboard()
        sys.exit(print("ok units"))
    res = main(sys.argv[1])
    bad = {n: v for n, v in res.items() if v[0] != v[1]}
    print(f"FAIL {bad}" if bad else f"ok {sys.argv[1]}: {len(res)} checks", flush=True)
    sys.exit(bool(bad))
