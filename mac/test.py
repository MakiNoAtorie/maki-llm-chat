#!/usr/bin/env python3
"""Runs the Windows tests (../test_*.py) against the macOS port, plus one of the real tmux panes: python3 mac/test.py
Nothing touches the real clipboard, home folder or llm-chat's own tmux server; no window opens."""
import contextlib, ctypes, fcntl, io, json, os, re, shutil, subprocess, sys, tempfile, termios, time, types
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

MAC = Path(__file__).resolve().parent
sys.path[0] = str(MAC.parent)
os.environ["LLMCHAT_NO_WINDOW"] = "1"
os.environ["LLMCHAT_TMUX"] = SOCKET = f"llmchat-test-{os.getpid()}"
for v in ("CHAT_DB", "CHAT_ROOM", "CHAT_AS"): os.environ.pop(v, None)
from mac import port


def chat_tests(part):
    import test_chat
    test_chat.CHAT = str(MAC / "chat.py")

    class Sub(port.Subprocess):
        def Popen(self, cmd, **kw):  # the stand-in pane of test_outside imports chat: give it the ported one
            if cmd[1:2] == ["-c"]:
                cmd = [*cmd[:2], cmd[2].replace(repr(str(MAC)), repr(str(MAC.parent))).replace("import chat;", "from mac import port; chat = port.chat;"), *cmd[3:]]
            return super().Popen(cmd, **kw)

        def run(self, cmd, **kw):
            return super().run(port.pane_script(cmd) if cmd[0] == "powershell" and "-File" in cmd else cmd, **kw)
    test_chat.subprocess = Sub("subprocess")
    os.environ.update(test_chat.ENV)
    if part == "test_panes": port.chat.trust_folder = port._trust  # it checks the lowercased Windows path; units_mac checks ours
    return getattr(test_chat, part)()


def launcher_tests():
    port.launcher()
    real = tempfile.mkdtemp

    class Folder(str):  # the test takes the folder's name with rsplit("\\")
        def rsplit(self, sep=None, n=-1): return str.rsplit(self, "/" if sep == "\\" else sep, n)
    tempfile.mkdtemp = lambda *a, **kw: Folder(real(*a, **kw))
    import test_launcher
    for n, f in list(vars(test_launcher).items()):
        if n.startswith("test_"): f(); print("ok", n)


class Console:
    """The kernel32 console calls of test_input.py, on a 40x12 tmux pane."""
    def __init__(self):
        self.pane, self.pid, self.out, self.CreateFileW = None, None, "", lambda *a: 1

    def __getattr__(self, name): return lambda *a: 1  # FreeConsole, AttachConsole, CloseHandle, ...

    def start(self, cmd, env):
        script = Path(cmd[-1])
        script.write_text(re.sub(r"\[Console\].*\n", "", script.read_text(encoding="utf-8-sig")), encoding="utf-8")
        passed = [x for k, v in env.items() if k.startswith("CHAT_") for x in ("-e", f"{k}={v}")]
        got = port.tmux("new-session", "-d", "-s", "in", "-x", "40", "-y", "12", "-P", "-F", "#{pane_id} #{pane_pid}", *passed,
                        *port.pane_script(cmd), ";", "set", "-g", "status", "off", ";", "set", "-g", "pane-border-status", "off")
        self.pane, pid = got.split()
        self.pid = int(pid)
        return types.SimpleNamespace(pid=self.pid)

    def flush(self):
        for s in re.split(r"([\x01-\x08\x16-\x1a])", self.out):  # send-keys -l drops control characters
            if s: port.tmux("send-keys", "-t", self.pane, *([f"C-{chr(ord(s) + 96)}"] if s < "\x1b" and s != "\r" and len(s) == 1 else ["-l", "--", s]))
        self.out = ""

    def WriteConsoleInputW(self, h, ev, n, got):
        e = ev._obj
        if e.type == 2: return self.mouse(e)
        if not e.down: return 1
        arrow = {38: "A", 40: "B", 39: "C", 37: "D", 36: "H", 35: "F"}.get(e.vk)
        mod = 1 + (1 if e.state & 16 else 0) + (4 if e.state & 8 else 0)
        if arrow: self.out += f"\x1b[1;{mod}{arrow}" if mod > 1 else f"\x1b[{arrow}"
        elif e.vk == 13: self.out += "\x1b[13;2u" if mod > 1 else "\r"
        elif e.vk == 8: self.out += "\x08" if mod > 1 else "\x7f"
        elif e.vk == 27: self.out += "\x1b"; self.flush(); time.sleep(0.1)
        elif e.vk: self.out += chr(e.vk & 31)
        elif "\ud800" <= e.ch < "\udc00": self.high = e.ch
        elif "\udc00" <= e.ch < "\ue000": self.out += (self.high + e.ch).encode("utf-16", "surrogatepass").decode("utf-16")
        else: self.out += e.ch
        return 1

    def mouse(self, e):
        b = 32 * (e.flags & 1) + {1: 0, 2: 2}.get(e.buttons, 3 if e.flags & 1 else 0)
        self.out += f"\x1b[<{b};{e.x + 1};{e.y + 1}{'M' if e.buttons or e.flags & 1 else 'm'}"
        return 1

    def GetNumberOfConsoleInputEvents(self, h, left):
        self.flush()
        fd = os.open(port.tmux("display", "-p", "-t", self.pane, "#{pane_tty}"), os.O_RDONLY | os.O_NOCTTY | os.O_NONBLOCK)
        try: left._obj.value = int.from_bytes(fcntl.ioctl(fd, termios.FIONREAD, bytes(4)), sys.byteorder)  # not read by the box yet
        finally: os.close(fd)
        return 1

    def ReadConsoleOutputCharacterW(self, h, buf, n, at, got):
        self.flush()
        if at.value == 0: self.rows = port.tmux("capture-pane", "-p", "-t", self.pane).split("\n")
        y = at.value >> 16
        buf.value = self.rows[y][:40] if y < len(self.rows) else ""
        return 1

    def boxes(self):
        """The input pane's two Python processes: the one that restarts the box, and the box."""
        table = port.ps("ppid")
        kid = lambda pid: next(p for p, (parent,) in table.items() if int(parent) == pid)
        return kid(self.pid), kid(kid(self.pid))

    def GenerateConsoleCtrlEvent(self, *a):
        for p in self.boxes(): os.kill(p, port.signal.SIGQUIT)


def input_tests(part):
    con, real = Console(), ctypes.WinDLL
    ctypes.WinDLL, ctypes.WINFUNCTYPE = lambda *a, **kw: con, ctypes.CFUNCTYPE
    import test_input as t
    ctypes.WinDLL = real

    class Sub(port.Subprocess):
        STARTUPINFO, STARTF_USESHOWWINDOW, CREATE_NEW_CONSOLE = staticmethod(lambda **kw: None), 0, 0

        def Popen(self, cmd, env=None, **kw): return con.start(cmd, env)

        def run(self, cmd, **kw):
            if cmd[0] == "powershell": return types.SimpleNamespace(stdout=str(con.boxes()[1]))
            if cmd[1:2] == [port.editbox.__file__]: cmd = [cmd[0], str(MAC / "editbox.py"), *cmd[2:]]
            return super().run(cmd, **kw)

    def sleep(s):
        if s >= 0.05: con.flush()
        time.sleep(s)
    t.subprocess = Sub("subprocess")
    t.time = types.SimpleNamespace(sleep=sleep)
    if part == "units":
        for n, f in list(vars(t).items()):  # the clipboard test would overwrite the user's clipboard
            if n.startswith("test_") and n != "test_clipboard": f(); print("ok", n)
        return
    res = t.main(part)
    bad = {n: v for n, v in res.items() if v[0] != v[1]}
    print(f"FAIL {bad}" if bad else f"ok {part}: {len(res)} checks")
    return bool(bad)


def units_mac():
    def keys(*chunks):
        k = port.Keys()
        for c in chunks: k.feed(c)
        k.feed("", final=True)
        return list(k.queue)
    S, C, A = port.SHIFT, port.CTRL, port.ALT
    assert keys("\x1b[200~a\r\nb\rc\x1b[20", "1~\r") == [(0, "a", 0), (13, "\r", S), (0, "b", 0), (13, "\r", S), (0, "c", 0), (13, "\r", 0)]
    assert keys("\x1b[13;2u\x1b[27;2;13~\x1b\r\n") == [(13, "\r", S)] * 4  # every way to say "new line"
    assert keys("\x1bb\x1b[1;3C\x1b[1;5D") == [(37, "\0", C), (39, "\0", C), (37, "\0", C)]  # by word
    assert keys("√") == keys("\x1bv") == [(86, "v", A)] and keys("\x16") == [(86, "\x16", C)]
    assert keys("\x1b") == [(27, "\x1b", 0)] and keys("\x1b", "[A") == [(38, "\0", 0)]
    assert keys("\x1b[<0;5;", "3M\x1b[<32;6;3Mx\x1b[<0;6;3m") == [("mouse", 4, 2, 1, 0), ("mouse", 5, 2, 1, 1), (0, "x", 0), ("mouse", 5, 2, 0, 0)]
    assert keys("\x1b[<2;1;1M\x1b[<64;1;1M\x1b[<35;1;1M") == [("mouse", 0, 0, 2, 0), ("mouse", 0, 0, 0, 4), ("mouse", 0, 0, 0, 1)]
    assert keys("a\x1b[4;9Rb") == [(0, "a", 0), (0, "b", 0)]  # the cursor's place is not a key
    assert keys("\x10\x7f\x1b\x7f") == [(38, "\0", C), (8, "\b", 0), (8, "\b", C)]

    def sh(ps1): return subprocess.run(["bash", "-c", port.to_bash(ps1)], capture_output=True, text=True).stdout
    odd = "it's $HOME; \"x\" & `y` | 100% \\ é"
    assert sh(f"$env:X={port.quote(odd)}; printenv X") == odd + "\n"
    r = 'odin'
    assert sh(port.chat.label(r, "claude", "opus")).endswith(" odin · opus \x1b[0m\n")
    for bad in ("$x = Get-Item y", "Get-ChildItem", "& foo", 'Write-Host "$unknown"'):
        try: port.to_bash(bad)
        except ValueError: continue
        raise AssertionError(f"must be refused: {bad}")
    home = Path(tempfile.mkdtemp()); d = home / "It's My Proj"; d.mkdir(); os.environ["CODEX_HOME"] = str(home / ".codex")
    for _ in range(2): port.trust_folder(d, "codex")
    cfg = (home / ".codex" / "config.toml").read_text()
    assert cfg.count(f'[projects."{d.resolve()}"]') == 1, cfg
    m = port.launcher(); m.CONFIG = home / "agents.json"
    path, os.environ["PATH"] = os.environ["PATH"], "/usr/bin:/bin"
    with contextlib.redirect_stdout(io.StringIO()): assert not any(x["n"] for x in m.load())  # nothing installed, nothing ticked
    os.environ["PATH"] = path
    print("ok units_mac")


def panes():
    """A real launch with stand-in agents: layout, environment, wake, kill, restart, spawn, close."""
    home = Path(tempfile.mkdtemp()).resolve(); proj = home / "it's [a]; proj"; bin = home / "bin"
    proj.mkdir(); bin.mkdir()
    for n in ("claude", "codex", "opencode"):
        (bin / n).write_text('#!/bin/bash\n[ "$1" = --version ] && { echo 2.5.1; exit; }\nprintf "%s\\n" "$@" > "$CHAT_AS.args"; echo "$CHAT_ROOM" >> "$CHAT_AS.args"\n'
                             'while read -r l; do [ "$l" = quit ] && exit; echo "$l" >> "$CHAT_AS.in"; done\n')
        (bin / n).chmod(0o755)
    os.environ.update(HOME=str(home), CODEX_HOME=str(home / ".codex"), PATH=f"{bin}:{os.environ['PATH']}", SHELL="/bin/bash")
    chat, m = port.chat, port.launcher()

    def until(f, what):
        for _ in range(100):
            if v := f(): return v
            time.sleep(0.1)
        raise AssertionError(what() if callable(what) else what)
    chosen = [dict(x, n=1) for x in m.DEFAULTS if x.get("role") != "moderator"] + [dict(m.DEFAULTS[-1])]
    out = io.StringIO()
    with contextlib.redirect_stdout(out): m.launch(chosen, proj)
    rid = out.getvalue().strip(); db = proj / ".llmchat" / "chat.db"
    os.environ.update(CHAT_DB=str(db), CHAT_ROOM=rid, CHAT_AS="human")
    names = lambda: port.tmux("list-panes", "-t", f"={rid}:", "-F", "#{@name}").split()
    assert names() == ["human", "human-input", "odin", "thor", "kitsune", "hera", "athena", "zeus"], names()
    at = {n: (int(x), int(w)) for n, x, w in (r.split() for r in port.tmux(
        "list-panes", "-t", f"={rid}:", "-F", "#{@name} #{pane_left} #{pane_width}").splitlines())}
    assert at["human"][0] == at["human-input"][0] == 0 and 110 < at["odin"][0] < 130 and at["odin"][1] > 100, at  # the first lead has the full width
    assert at["thor"][0] == at["kitsune"][0] == at["odin"][0] < at["hera"][0] == at["athena"][0] < at["zeus"][0], at
    assert port.tmux("display", "-p", "-t", f"={rid}:", "#{@name}") == "human-input"  # it keeps the focus
    args = until(lambda: (p := proj / "odin.args").exists() and p.read_text().count("\n") > 5 and p.read_text(), "claude did not start")
    assert "--dangerously-skip-permissions" in args and "join --as odin" in args and args.endswith(rid + "\n"), args
    until(lambda: (proj / "hera.args").exists() and (proj / "kitsune.args").exists(), "codex or opencode did not start")
    settings = json.loads((db.parent / "claude-settings.json").read_text())
    hook = settings["hooks"]["SubagentStop"][0]["hooks"][0]["command"]
    for cmd in (hook, settings["hooks"]["Stop"][0]["hooks"][0]["command"], settings["statusLine"]["command"]):
        assert subprocess.run(cmd, shell=True, input="{}", capture_output=True, text=True).returncode == 0, cmd
    import atexit
    atexit.register(chat.kill, db, rid, "watchdog")
    pid = lambda n: chat.running(db.parent / f"{rid}-{n}.pid")
    assert pid("watchdog") and until(lambda: pid("odin"), "no pid")

    chat_py = lambda *a: subprocess.run([sys.executable, str(MAC / "chat.py"), *a], capture_output=True, text=True)
    first = pid("thor")
    port.tmux("send-keys", "-t", [r.split()[0] for r in port.tmux("list-panes", "-t", f"={rid}:", "-F", "#{pane_id} #{@name}").splitlines()
                                  if r.endswith(" kitsune")][0], "quit", "Enter")  # this agent exits; its pane becomes a shell
    until(lambda: not port.ps("command")[pid("kitsune")][0].startswith("/bin/bash /"), "no shell after the agent exited")
    before, kit = names(), pid("kitsune")
    chat_py("close", "--force"); r = chat_py("open")
    assert "in place" in r.stdout and "kitsune" in r.stdout and "restarted" not in r.stdout, r
    assert names() == before and pid("kitsune") == kit, names()  # started again in its own pane
    until(lambda: port.ps("command")[pid("kitsune")][0].startswith("/bin/bash /"), "kitsune did not start again")
    until(lambda: (p := proj / "thor.in").exists() and "read --as thor" in p.read_text(), "thor was not woken")
    assert pid("thor") == first
    r = chat_py("restart", "thor"); assert "stopped thor" in r.stdout, r
    until(lambda: pid("thor") not in (None, first), "thor did not come back")
    assert "--resume" in until(lambda: "--resume" in (t := (proj / "thor.args").read_text()) and t, "not resumed")
    r = chat_py("spawn", "claude", "loki", "--model", "haiku"); assert r.returncode == 0, r
    until(lambda: pid("loki"), "loki did not start")
    r = chat_py("kill", "loki"); assert "stopped loki" in r.stdout and "loki" not in names(), (r, names())
    box = lambda line: port.tmux("send-keys", "-t", f"={rid}:.1", "-l", line) or time.sleep(0.5) or port.tmux("send-keys", "-t", f"={rid}:.1", "Enter")
    focus = lambda: port.tmux("display", "-p", "-t", f"={rid}:", "#{@name}")
    size = lambda n: next(r.split()[1:] for r in port.tmux("list-panes", "-t", f"={rid}:", "-F", "#{@name} #{pane_width} #{pane_height}").splitlines() if r.split()[0] == n)
    was = size("human-input"), size("odin")
    box("/spawn claude --model haiku")  # typed in the real input box; the name is chosen
    until(lambda: pid("freya") and "freya" in names(), names)
    assert (size("human-input"), size("odin")) == was and focus() == "human-input", (was, focus())
    old = pid("freya"); box("/restart Freya"); until(lambda: pid("freya") not in (None, old), "freya did not restart")
    until(lambda: focus() == "human-input", focus)
    box("/kill @freya"); until(lambda: "freya" not in names() and not pid("freya"), names)
    os.environ["CHAT_AS"], first = "thor", pid("thor")  # an agent that restarts its own pane survives it
    r = chat_py("restart", "thor"); assert "done from outside" in r.stdout, r
    log = lambda: (db.parent / "relaunch.log").read_text()
    until(lambda: pid("thor") not in (None, first) and "thor" in names(), log)
    os.environ["CHAT_AS"], first = "human", {n: pid(n) for n in ("human", "human-input", "thor", "odin")}
    r = chat_py("wake", "thor", "odin"); assert "relaunching odin, thor" in r.stdout, r  # as /open from the input pane
    until(lambda: all(pid(n) not in (None, p) for n, p in first.items()), log)
    until(lambda: sorted(names()) == ["human", "human-input", "odin", "thor"], names)
    os.environ["CHAT_AS"] = "human"
    box("/kill odin thor"); until(lambda: names() == ["human", "human-input"], names)
    for x in ("bragi", "vidar"):  # into an empty room, twice: the human keeps typing in the input box
        box(f"/spawn claude {x}"); until(lambda: pid(x) and focus() == "human-input", lambda: (names(), focus()))
    assert names()[:2] == ["human", "human-input"] and sorted(names()[2:]) == ["bragi", "vidar"], names()
    chat_py("improve")
    text = chat_py("read", "--all", "--as", "obs").stdout
    assert f"git -C {port.quote(MAC.parent)} worktree" in text and "WORKTREE/mac/chat.py up" in text and "mac/test.py" in text, text
    print("ok panes")


def chat_parts():
    sys.path.insert(0, str(MAC.parent))
    import test_chat
    return ["main"] + sorted(n for n in vars(test_chat) if n.startswith("test_"))


def parts(file):
    return re.findall(r'"(\w+)"', re.search(r"for part in \((.*?)\)", (MAC.parent / file).read_text(encoding="utf-8"))[1])


if __name__ == "__main__":
    if len(sys.argv) > 1:
        try: sys.exit(globals()[sys.argv[1]](*sys.argv[2:]))
        finally: subprocess.run(["tmux", "-L", SOCKET, "kill-server"], capture_output=True)
    jobs = [["chat_tests", p] for p in chat_parts()] + [["input_tests", p] for p in parts("test_input.py")] \
        + [["launcher_tests"], ["units_mac"], ["panes"]]
    bad = 0
    with ThreadPoolExecutor(6) as pool:
        for j, p in zip(jobs, pool.map(lambda j: subprocess.run([sys.executable, __file__, *j], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True), jobs)):
            bad += bool(p.returncode)
            print(f"{'FAIL' if p.returncode else 'ok  '} {' '.join(j)}" + (f"\n{p.stdout}" if p.returncode else ""), flush=True)
    sys.exit(bool(bad))
