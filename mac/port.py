"""macOS stand-ins for the Windows parts that chat.py, launcher.py and editbox.py use. Those files stay the only copy
of the program, so a change there works here too. What is replaced, always at the lowest level:

  wt ...                    -> tmux panes, in a new terminal window       wt()
  the panes' .ps1 scripts   -> translated to bash                         to_bash()
  console key events        -> decoded from terminal bytes                Kernel32, Keys
  powershell, taskkill      -> osascript, signals                         Subprocess
Anything Windows-only that is new and not covered stops with a clear message; mac/test.py finds it first."""
import atexit, codecs, collections, ctypes, json, os, platform, re, select, shlex, shutil, signal, subprocess, sys, termios, time, types
from datetime import datetime
from pathlib import Path

MAC = Path(__file__).resolve().parent
ROOT = MAC.parent
PY = shlex.quote(sys.executable)
SOCKET = os.environ.get("LLMCHAT_TMUX", "llm-chat")


def quote(s): return "'" + str(s).replace("'", "'\\''") + "'"


# ---- processes ----

def ps(*fields):
    """{pid: [field, ...]} of every process; the last field may contain spaces."""
    out = subprocess.run(["ps", "-axo", ",".join(f"{f}=" for f in ("pid", *fields))], capture_output=True, text=True,
                         errors="replace", env=dict(os.environ, LC_ALL="C")).stdout
    rows = (line.split(None, len(fields)) for line in out.splitlines())
    return {int(r[0]): r[1:] for r in rows if len(r) == len(fields) + 1}


def kill_tree(pid):
    """taskkill /T /F: the process and everything it started. True if it was running."""
    table = ps("ppid", "stat")
    if pid not in table or table[pid][1].startswith("Z"): return False
    kids = collections.defaultdict(list)
    for p, (parent, _) in table.items(): kids[int(parent)].append(p)
    tree = [pid]
    for p in tree: tree += kids[p]
    for sig in (signal.SIGTERM, signal.SIGKILL):
        for p in tree:
            try: os.kill(p, sig)
            except (ProcessLookupError, PermissionError): pass
        for _ in range(15):
            left = ps("stat")
            if not any(p in left and not left[p][0].startswith("Z") for p in tree): return True
            time.sleep(0.1)
    return True


def running(pid_file):
    """The pid in the file if that process still runs. One started after the file was written only reuses the number."""
    try: pid, written = int(pid_file.read_text(encoding="utf-8-sig")), pid_file.stat().st_mtime
    except (OSError, ValueError): return None  # missing, or cut short by a crash
    stat, start = ps("stat", "lstart").get(pid, ("Z", ""))
    if stat.startswith("Z"): return None
    return pid if datetime.strptime(start.strip(), "%a %b %d %H:%M:%S %Y").timestamp() <= written + 1 else None


# ---- panes: wt and PowerShell ----

def to_bash(ps1):
    """The pane scripts chat.py writes use a few PowerShell forms around plain commands. Fails on a form it does not know."""
    kept, chars = [], {}

    def keep(s):
        kept.append(s)
        return f"\0{len(kept) - 1}\0"

    def string(m):
        if m[0][0] == "'": return keep(m[0])  # chat.q is quote() here, so these are bash strings already
        s = re.sub(r"\$\(\[char\](\d+)\)", lambda n: chr(int(n[1])), m[0][1:-1])
        s = re.sub(r"\$(\w+)", lambda n: chars.get(n[1], n[0]), s)
        if "$" in s or "`" in s: raise ValueError(f"PowerShell string {m[0]}")
        return keep(quote(s))

    for n, code in re.findall(r"\$(\w+)=\[char\](\d+)", ps1): chars[n] = chr(int(code))
    text = re.sub(r"'(?:[^']|'\\'')*'|\"[^\"]*\"", string, ps1)
    forms = [(r"\$\w+=\[char\]\d+", ""), (r"\$env:(\w+)\s*=\s*(\0\d+\0)", r"export \1=\2"),
             (r"Write-Host -NoNewline (\0\d+\0)", r"printf %s \1"), (r"Write-Host (\0\d+\0)", r"printf '%s\\n' \1"),
             (r"\$PID \| Set-Content (?:-LiteralPath )?(\0\d+\0)", r"echo $$ > \1"), (r"Start-Sleep (\d+)", r"sleep \1"),
             (r"python (.*)", lambda m: f"{PY} {m[1]}")]
    out = []
    for st in (s.strip() for line in text.splitlines() for s in line.split(";")):
        for pat, new in forms:
            if re.fullmatch(pat, st):
                st = re.sub(pat, new, st, count=1)
                break
        else:
            if re.search(r"[$&|`(){}]", st) or re.match(r"[A-Z]\w*-[A-Z]", st):
                raise ValueError(re.sub(r"\0(\d+)\0", lambda m: kept[int(m[1])], st))
        if st: out.append(st)
    return re.sub(r"\0(\d+)\0", lambda m: kept[int(m[1])], "\n".join(out)) + "\n"


def pane_script(cmd):
    """The bash twin of a pane's `powershell ... -File X.ps1`."""
    if cmd[0] != "powershell" or "-File" not in cmd: chat.die(f"mac/port.py: cannot run this pane: {cmd}")
    src = Path(cmd[cmd.index("-File") + 1])
    try: body = to_bash(src.read_text(encoding="utf-8-sig"))
    except ValueError as e: chat.die(f"mac/port.py: to_bash does not know this PowerShell yet: {e}")
    dst = src.with_suffix(".sh")
    # start once the window shows the pane: a resize right after the start would wipe what it printed
    wait = "" if os.environ.get("LLMCHAT_NO_WINDOW") else (
        'for _ in {1..50}; do [ -n "$(tmux list-clients -t "$TMUX_PANE" 2>/dev/null)" ] && break; sleep 0.1; done; sleep 0.3\n')
    dst.write_text(f"trap : INT\nexport PATH={quote(os.environ['PATH'])}\n{wait}{body}"  # ctrl+c ends the agent, not the pane
                   + ('trap - INT\nexec "${SHELL:-/bin/zsh}" -i\n' if "-NoExit" in cmd else ""), encoding="utf-8")
    return ["/bin/bash", str(dst)]


def tmux(*args, check=True):
    if not shutil.which("tmux"): chat.die("tmux is missing. Run: brew install tmux")
    env = {k: v for k, v in os.environ.items() if k != "TMUX" and not k.startswith("CHAT_")}
    p = subprocess.run(["tmux", "-L", SOCKET, "-f", str(MAC / "tmux.conf"), *args], capture_output=True, text=True, env=env)
    if check and p.returncode: chat.die(f"tmux {args[0]}: {p.stderr.strip()}")
    return p.stdout.strip() if p.returncode == 0 else None


def wt(argv):
    """Run a Windows Terminal command line in tmux: a wt window is a session, a tab is a tmux window. The layout itself
    comes from chat.window_cmd. tmux keeps panes in the same tree order that wt's move-focus uses."""
    if argv[1] != "-w": chat.die(f"mac/port.py: unknown wt command {argv[:3]}")
    rid, parts = argv[2], [[]]
    for x in argv[3:]:
        if x == ";": parts.append([])
        else: parts[-1].append(x.replace("\\;", ";"))  # chat.pane escapes ; for wt
    order, focus, room = [], None, False  # room: a pane is added to the window that is open
    if parts[0][0] != "new-tab" and tmux("has-session", "-t", f"={rid}", check=False) is not None:
        order, focus, room = tmux("list-panes", "-t", f"={rid}:", "-F", "#{pane_id}").split(), 0, True
    for verb, *rest in parts:
        if verb == "move-focus":
            if rest[0] not in ("first", "nextInOrder"): chat.die(f"mac/port.py: unknown wt focus {rest[0]}")
            focus = 0 if rest[0] == "first" else (focus + 1) % max(len(order), 1)
            continue
        o = {}
        while rest and rest[0].startswith("-"):
            k = rest.pop(0)
            if k in ("-d", "--title", "-s"): o[k] = rest.pop(0)
            elif k in ("-V", "-H", "--suppressApplicationTitle"): o[k] = True
            else: chat.die(f"mac/port.py: unknown wt option {k}")
        folder = Path(rest[-1]).parent
        new = ["-P", "-F", "#{pane_id}", "-c", o["-d"], *pane_script(rest)]
        fresh = tmux("has-session", "-t", f"={rid}", check=False) is None
        if fresh: pane = tmux("new-session", "-d", "-s", rid, "-x", "240", "-y", "60", *new)
        elif verb == "new-tab": pane = tmux("new-window", "-t", f"={rid}:", *new)
        elif verb == "split-pane":
            target, side = free_pane(rid) if room else (order[focus], "-h" if "-V" in o else "-v")  # tmux knows the sizes
            focus = order.index(target)
            pane = tmux("split-window", side, "-l", f"{float(o.get('-s', 0.5)):.0%}", "-t", target, *new)
        else: chat.die(f"mac/port.py: unknown wt command {verb}")
        tmux("set-option", "-p", "-t", pane, "@name", o.get("--title", "").split(": ")[-1])
        focus = 0 if focus is None else focus + 1
        order.insert(focus, pane)
    if order: tmux("select-pane", "-t", order[focus])
    if not tmux("list-clients", "-t", f"={rid}"): open_window(rid, folder)


def free_pane(rid):
    """Where a spawned agent goes: beside or below the biggest agent, never in the human's half. The first lead keeps its big pane."""
    rows = [r.split("\t") for r in tmux("list-panes", "-t", f"={rid}:", "-F", "#{pane_id}\t#{pane_width}\t#{pane_height}\t#{@name}").splitlines()]
    size = lambda r: int(r[1]) * int(r[2])
    agents = [r for r in rows[1:] if not r[3].endswith("-input")]
    if not agents: return next((r[0] for r in rows if r[3].endswith("-input")), rows[0][0]), "-hf"  # f: the full height, right of the chat
    r = max(agents[1:] or agents, key=size)
    return r[0], "-h" if int(r[1]) > 3 * int(r[2]) else "-v"


def open_window(rid, folder):
    """Show the session in a new window of the user's terminal app. Closing that window ends the panes, as on Windows."""
    if os.environ.get("LLMCHAT_NO_WINDOW"): return
    if int(platform.mac_ver()[0].split(".")[0] or 0) >= 26 or os.environ.get("COLORTERM") == "truecolor":
        tmux("set-option", "-as", "terminal-features", ",xterm*:RGB")
    f = folder / f"{rid}.command"
    f.write_text("#!/bin/bash\nunset TMUX\nprintf '\\e[9;1t'; sleep 0.5; clear\n"  # maximize: 9 panes need the room
                 f"exec {quote(shutil.which('tmux'))} -L {SOCKET} attach -t {quote('=' + rid)} \\; set destroy-unattached on\n")
    f.chmod(0o755)
    subprocess.run(["open", str(f)])


def raise_window(marker):
    """Bring the terminal app that shows the room to the front. MARKER is "ROOM: ", the start of its Windows title."""
    if os.environ.get("LLMCHAT_NO_WINDOW"): return
    clients = (tmux("list-clients", "-t", f"={marker.removesuffix(': ')}", "-F", "#{client_pid}", check=False) or "").split()
    table, pid = ps("ppid", "command"), int(clients[0]) if clients else 0
    while pid in table:
        parent, cmd = table[pid]
        if m := re.match(r"(/.*?\.app)/Contents/MacOS/", cmd): return subprocess.run(["open", m[1]])
        pid = int(parent)


def type_into(pid, text, shell=False):
    """Type TEXT and Enter into the pane whose shell is PID. False if the program it ran has exited
    (with shell: if it still runs, since the text is `& 'X.ps1'` for the shell)."""
    panes = dict(r.split() for r in (tmux("list-panes", "-a", "-F", "#{pane_pid} #{pane_id}", check=False) or "").splitlines())
    pane, cmd = panes.get(str(pid)), ps("command").get(pid, [""])[0]
    if not pane or cmd.startswith("/bin/bash /") == shell: return False  # the script becomes the user's shell when the agent exits
    if shell:
        own, front = ps("pgid", "tpgid").get(pid, ("", "-"))
        if own != front: return False  # the user runs something there
        m = re.fullmatch(r"& (.*\.ps1')", text)
        if not m: chat.die(f"mac/port.py: unknown command for a pane: {text}")
        text = "exec " + shlex.join(pane_script(["powershell", "-NoExit", "-File", *shlex.split(m[1])]))  # exec: the pane keeps its pid
    tmux("send-keys", "-t", pane, "-l", text)
    time.sleep(1)  # an Enter right behind the text counts as pasted
    tmux("send-keys", "-t", pane, "Enter")
    return True


# ---- other programs ----

def save_clipboard_image(path):
    script = ('on run argv', 'set img to the clipboard as «class PNGf»',
              'set f to open for access (POSIX file (item 1 of argv)) with write permission', 'write img to f', 'close access f', 'end run')
    return subprocess.run(["osascript", *(x for line in script for x in ("-e", line)), str(path)], capture_output=True)


class Subprocess(types.ModuleType):
    """The subprocess module for chat.py and launcher.py: Windows programs go to their stand-ins, the rest runs as is."""
    def __getattr__(self, name): return getattr(subprocess, name)

    def fix(self, kw):
        if kw.pop("creationflags", None) is not None: kw["start_new_session"] = True  # outlives the terminal it came from
        return kw

    def Popen(self, cmd, **kw):
        return wt(cmd) if cmd[0] == "wt" else subprocess.Popen(cmd, **self.fix(kw))

    def run(self, cmd, **kw):
        if cmd[0] == "taskkill":
            return subprocess.CompletedProcess(cmd, 0 if kill_tree(int(cmd[cmd.index("/PID") + 1])) else 128)
        if cmd[0] == "powershell":
            m = re.search(r"Clipboard\]::GetImage.*\.Save\('(.*)', ", cmd[-1])
            if not m: chat.die("mac/port.py: unknown PowerShell call")
            return save_clipboard_image(m[1].replace("'\\''", "'"))
        if cmd[1:2] == ["-c"]:  # chat.outside: this small program starts another one with Windows flags
            cmd = [*cmd[:2], re.sub(r"\bcreationflags=\w+", "start_new_session=True", cmd[2]), *cmd[3:]]
        return subprocess.run(cmd, **self.fix(kw))


def clipboard(text=None):
    env = dict(os.environ, LC_ALL="en_US.UTF-8")
    if text is None: return subprocess.run(["pbpaste"], capture_output=True, env=env).stdout.decode("utf-8", "replace")
    return text if subprocess.run(["pbcopy"], input=text.encode(), env=env).returncode == 0 else ""


# ---- keyboard ----

SHIFT, ALT, CTRL = 0x10, 0x02, 0x08  # dwControlKeyState bits
VK = {"A": 38, "B": 40, "C": 39, "D": 37, "H": 36, "F": 35, "1": 36, "7": 36, "4": 35, "8": 35, "3": 46}


def held():
    """Modifier keys down right now: Terminal.app sends the same bytes for Enter and Shift+Enter."""
    if os.environ.get("SSH_CONNECTION") or os.environ.get("LLMCHAT_NO_WINDOW"): return 0
    try:
        f = ctypes.CDLL("/System/Library/Frameworks/ApplicationServices.framework/ApplicationServices").CGEventSourceFlagsState
        f.argtypes, f.restype = [ctypes.c_int32], ctypes.c_uint64
        flags = f(0)
    except (OSError, AttributeError): return 0
    return (SHIFT if flags & 0x20000 else 0) | (CTRL if flags & 0x40000 else 0) | (ALT if flags & 0x80000 else 0)


class Keys:
    """Terminal input as Windows key events: (virtual key, character, modifier state), or ("mouse", x, y, buttons, flags)."""
    def __init__(self): self.queue, self.buf, self.paste, self.cursor = collections.deque(), "", False, None

    def add(self, vk=0, ch="\0", state=0): self.queue.append((vk, ch, state))

    def feed(self, text, final=False):
        """Decode TEXT; an unfinished escape sequence is kept for the next call unless FINAL."""
        self.buf += text
        while self.buf:
            n = self.pasted() if self.paste else self.one(final)
            if not n: return
            self.buf = self.buf[n:]

    def pasted(self):
        s = self.buf
        if s.startswith("\x1b[201~"): self.paste = False; return 6
        if s[0] == "\x1b" and "\x1b[201~".startswith(s): return 0
        if s == "\r": self.add(13, "\r", SHIFT); return 1
        if s[0] in "\r\n": self.add(13, "\r", SHIFT); return 2 if s[:2] == "\r\n" else 1  # shift: a line break, not send
        if s[0] >= " " or s[0] == "\t": self.add(ch=s[0])
        return 1

    def one(self, final):
        s, c = self.buf, self.buf[0]
        if c != "\x1b": self.plain(c); return 1
        if m := re.match(r"\x1b\[<(\d+);(\d+);(\d+)([Mm])", s):  # mouse
            b = int(m[1])
            down = 0 if m[4] == "m" else {0: 1, 1: 4, 2: 2}.get(b & 3, 0)
            self.queue.append(("mouse", int(m[2]) - 1, int(m[3]) - 1, 0 if b & 64 else down, 4 if b & 64 else 1 if b & 32 else 0))
            return m.end()
        if m := re.match(r"\x1b\[(\d+);(\d+)R", s): self.cursor = int(m[1]) - 1, int(m[2]) - 1; return m.end()  # answer to ESC[6n
        if m := re.match(r"\x1b\[([\d;]*)([ -/]*)([@-~])|\x1bO([A-Za-z])", s):
            self.sequence([int(x or 0) for x in (m[1] or "").split(";")], m[3] or m[4])
            return m.end()
        if not final and re.fullmatch(r"\x1b(\[<?[\d;]*[ -/]*|O)?", s): return 0
        nxt = s[1:2]
        if nxt in ("b", "f"): self.add(37 if nxt == "b" else 39, state=CTRL)  # option+arrow: by word
        elif nxt == "v": self.add(86, "v", ALT)
        elif nxt == "\r": self.add(13, "\r", SHIFT)
        elif nxt == "\x7f": self.add(8, "\b", CTRL)
        elif nxt == "\x1b" and len(s) > 2: return 1  # option+arrow in some terminals: the sequence follows
        else: self.add(27, "\x1b"); return 1
        return 2

    def plain(self, c):
        if c == "\r": self.add(13, c, held() & (SHIFT | ALT) and SHIFT)
        elif c == "\n": self.add(13, "\r", SHIFT)  # ctrl+j
        elif c == "\x7f": self.add(8, "\b")
        elif c in "\x08\x17": self.add(8, "\b", CTRL)  # ctrl+backspace, ctrl+w
        elif c in "\x10\x0e": self.add(38 if c == "\x10" else 40, state=CTRL)  # ctrl+p, ctrl+n: macOS takes ctrl+up
        elif c == "\t" or c >= " ": self.add(86, "v", ALT) if c == "√" else self.add(ch=c)  # √ is option+v
        elif "\x01" <= c <= "\x1a": self.add(ord(c) + 64, c, CTRL)

    def sequence(self, nums, end):
        if end == "~" and nums[0] == 200: self.paste = True; return
        if end == "u": code, mod = nums[0], nums[1] if len(nums) > 1 else 1
        elif end == "~" and nums[0] == 27 and len(nums) > 2: code, mod = nums[2], nums[1]
        else: code, mod = None, nums[1] if len(nums) > 1 else 1
        bits = max(mod - 1, 0)
        state = (SHIFT if bits & 1 else 0) | (ALT if bits & 2 else 0) | (CTRL if bits & 4 else 0)
        if code is not None:  # extended keys
            if code == 13: self.add(13, "\r", SHIFT if state else 0)
            elif code in (8, 127): self.add(8, "\b", CTRL if state & (ALT | CTRL) else 0)
            elif code == 27: self.add(27, "\x1b")
            elif state & (CTRL | ALT) and chr(code).isascii() and chr(code).isalpha():
                self.add(ord(chr(code).upper()), chr(code & 31) if state & CTRL else chr(code), state)
            elif code >= 32 and not state & CTRL: self.add(ch=chr(code))
            return
        vk = VK.get(str(nums[0]) if end == "~" else end)
        if not vk: return
        state = state or held()
        self.add(vk, state=state & SHIFT | (CTRL if state & (CTRL | ALT) else 0))


class Kernel32:
    """The console calls editbox.Box makes, on the terminal at stdin."""
    def __init__(self):
        self.keys, self.old, self.decode = Keys(), None, codecs.getincrementaldecoder("utf-8")("replace").decode
        # plain functions, not methods: editbox sets .restype on them
        self.GetStdHandle = lambda n: 0 if ctypes.c_int32(n.value).value == -10 else 1
        self.SetConsoleMode = lambda h, mode: self.raw(mode & 0x10) if not getattr(h, "value", h) else 1  # 0x10: mouse events
        self.GetConsoleScreenBufferInfo = lambda h, info: self.where(info._obj)
        self.WaitForSingleObject = lambda h, ms: 0 if self.fill(ms) else 258
        self.PeekConsoleInputW = lambda h, ev, n, got: self.give(ev, got, self.keys.queue[0] if self.keys.queue else None)
        self.ReadConsoleInputW = lambda h, ev, n, got: self.give(ev, got, self.next())

    def next(self):
        while not self.fill(1000): pass
        return self.keys.queue.popleft()

    def where(self, info):
        """The cursor's place in the pane: the terminal answers ESC[6n between the keys."""
        old, self.keys.cursor = self.keys.cursor, None
        sys.stdout.write("\x1b[6n"); sys.stdout.flush()
        end = time.monotonic() + 0.5
        while self.keys.cursor is None and (left := end - time.monotonic()) > 0 and select.select([0], [], [], left)[0]: self.take()
        if self.keys.cursor is None: self.keys.cursor = old or (0, 0)
        info.cursor.Y, info.cursor.X = self.keys.cursor
        return 1

    def take(self):
        data = os.read(0, 65536)
        if not data: sys.exit(1)  # the terminal is gone
        self.keys.feed(self.decode(data))

    def give(self, ev, got, key):
        got._obj.value = int(key is not None)
        if key and key[0] == "mouse":
            m = editbox.MouseEvent.from_buffer(ev._obj)
            m.type, (m.x, m.y, m.buttons, m.flags), m.state = 2, key[1:], 0
        elif key:
            e = ev._obj
            e.type, e.down, e.repeat, e.scan = 1, 1, 1, 0
            e.vk, e.ch, e.state = key
        return 1

    def fill(self, ms):
        """Wait up to MS for a key."""
        end = time.monotonic() + ms / 1000
        while not self.keys.queue:
            left = max(end - time.monotonic(), 0)
            part = bool(self.keys.buf) and not self.keys.paste
            if select.select([0], [], [], 0.05 if part else left)[0]: self.take()
            elif part: self.keys.feed("", final=True)  # nothing followed: a real Esc
            elif not left: return False
        return True

    def raw(self, mouse=False):
        t = termios.tcgetattr(0)
        if self.old is None:
            self.old = termios.tcgetattr(0)
            atexit.register(self.restore)
            sys.stdout.write("\x1b[?2004h\x1b[>4;1m" + ("\x1b[?1002h\x1b[?1006h" if mouse else "")); sys.stdout.flush()  # marked pastes, extended keys, mouse
        t[0] &= ~(termios.ICRNL | termios.INLCR | termios.IXON | termios.ISTRIP)
        t[3] &= ~(termios.ICANON | termios.ECHO | termios.ISIG | termios.IEXTEN)
        termios.tcsetattr(0, termios.TCSANOW, t)
        return 1

    def restore(self):
        try:
            termios.tcsetattr(0, termios.TCSANOW, self.old)
            sys.stdout.write("\x1b[?2004l\x1b[>4m\x1b[?1002l\x1b[?1006l"); sys.stdout.flush()
        except (OSError, ValueError, termios.error): pass


def windll(name, **kw):
    if name != "kernel32": raise OSError(f"mac/port.py: no stand-in for {name}")
    return Kernel32()


def getwch():
    """msvcrt.getwch for the picker: arrows arrive as two characters."""
    global picker
    if picker is None: picker = Kernel32(); picker.raw(); picker.half = None
    if picker.half: ch, picker.half = picker.half, None; return ch
    vk, ch, _ = picker.next()  # no mouse here: raw() did not ask for it
    if vk in (37, 38, 39, 40):
        picker.half = {38: "H", 40: "P", 37: "K", 39: "M"}[vk]
        return "\xe0"
    return ch


picker = None

# ---- put them in place ----

ctypes.WinDLL = windll
sys.modules["msvcrt"] = types.SimpleNamespace(getwch=getwch)
signal.SIGBREAK = signal.SIGQUIT
subprocess.CREATE_NO_WINDOW = subprocess.CREATE_NEW_PROCESS_GROUP = 0

import chat, editbox

_guard, _settings, _trust, _improve = chat.guard_hook, chat.claude_settings, chat.trust_folder, chat.improve


def guard_hook():
    h = _guard()
    return dict(h, command=re.sub(r"^python ", lambda _: PY + " ", h["command"]))


def claude_settings(db):
    f = _settings(db)
    f.write_text(f.read_text().replace('"python ', json.dumps(PY + " ")[:-1]))  # macOS has no `python` command
    return f


def trust_folder(folder, runtime, home=None):
    if runtime != "codex": return _trust(folder, runtime, home)
    # the original lowercases the path, right for Windows only
    f = Path(os.environ.get("CODEX_HOME") or Path(home or Path.home()) / ".codex") / "config.toml"
    text, key = f.read_text(encoding="utf-8") if f.exists() else "", str(Path(folder).resolve())
    if any(f"[projects.{k}]" in text for k in (f"'{key}'", json.dumps(key, ensure_ascii=False))): return
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(text.rstrip("\n") + f"\n\n[projects.{json.dumps(key, ensure_ascii=False)}]\ntrust_level = \"trusted\"\n", encoding="utf-8")


def improve(c, rid, alias):
    post = chat.post

    def mac_post(c, rid, alias, body, *a, **kw):
        body = body.replace("python WORKTREE/chat.py", f"{PY} WORKTREE/mac/chat.py").replace("python test_chat.py", f"{PY} mac/test.py")
        return post(c, rid, alias, body, *a, **kw)

    chat.post, chat.HERE = mac_post, ROOT / "chat.py"
    try: return _improve(c, rid, alias)
    finally: chat.post, chat.HERE = post, MAC / "chat.py"


chat.HERE = MAC / "chat.py"
chat.CMD = f"{PY} {quote(chat.HERE)}"
chat.q = quote
chat.subprocess = Subprocess("subprocess")
chat.raise_window = raise_window
chat.running, chat.guard_hook, chat.claude_settings, chat.trust_folder, chat.improve = running, guard_hook, claude_settings, trust_folder, improve
editbox.clipboard, editbox.type_into = clipboard, type_into


def launcher():
    import launcher as m
    load = m.load

    def installed():
        items = load()
        for x in items:
            if x.get("n") and not shutil.which(x["runtime"]):
                print(f"{x['label']}: unticked, {x['runtime']} is not installed")
                x["n"] = 0
        return items

    def install():
        d = Path.home() / ".local" / "bin"
        d.mkdir(parents=True, exist_ok=True)
        f = d / "llm-chat"
        f.write_text(f'#!/bin/sh\nexec {PY} {quote(MAC / "launcher.py")} "$@"\n')
        f.chmod(0o755)
        print(f"installed {f}")
        if str(d) not in os.environ["PATH"].split(":"): print(f"add {d} to your PATH")
        if not shutil.which("tmux"): print("tmux is missing. Run: brew install tmux")

    m.load, m.install, m.subprocess = installed, install, chat.subprocess
    return m
