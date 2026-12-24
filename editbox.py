"""The human's input box (Windows console): wraps between words, scrolls, and never drops unsent text."""
import ctypes, json, os, re, shutil, sys, time, unicodedata
from ctypes import wintypes as w

SHIFT, CTRL, ALT = 0x10, 0x0C, 0x03  # dwControlKeyState masks
NAMES = {8: "bs", 13: "enter", 27: "esc", 35: "end", 36: "home", 37: "left", 38: "up", 39: "right", 40: "down", 46: "del"}


def cells(ch):
    return 0 if unicodedata.category(ch) in ("Mn", "Me", "Cf") or "\U0001f3fb" <= ch <= "\U0001f3ff" else 2 if unicodedata.east_asian_width(ch) in "WF" else 1


def span(text): return sum(map(cells, text))


def rows(text, width):
    """[(start, end)] of the screen rows. Spaces at a row's end hang past the edge; only a word wider than the row is cut."""
    out, start, brk, x = [], 0, 0, 0
    for i, ch in enumerate(text):
        if ch == "\n":
            out.append((start, i)); start = brk = i + 1; x = 0
            continue
        n = cells(ch)
        if ch == " ": brk = i + 1
        else:
            while x + n > width and i > start:
                cut = brk if brk > start else i
                out.append((start, cut)); start = brk = cut
                x = span(text[start:i])
        x += n
    return out + [(start, len(text))]


def clip(text, width):
    """TEXT cut to WIDTH columns."""
    if span(text) <= width: return text
    while text and span(text) > width - 3: text = text[:-1]
    return text + "..."


def complete(text, words):
    """TEXT with its last word completed: as far as all WORDS agree, and then to the first one."""
    last = text.rsplit(" ", 1)[-1]
    same = os.path.commonprefix(words)
    if len(words) > 1 and len(same) > len(last.lstrip("@")): new = same
    else: new = words[0] + " "
    return text[:len(text) - len(last)] + new


class Editor:
    def __init__(self):
        self.text, self.pos, self.anchor, self.goal, self.width = "", 0, None, None, 80
        self.slots, self.at = [""], 0  # sent and cleared messages; the last slot is the draft
        self.undo, self.redo, self.typing = [], [], False
        self.burst = False  # keys arrive faster than anyone types: a paste

    def sel(self):
        return (self.pos, self.pos) if self.anchor is None else tuple(sorted((self.anchor, self.pos)))

    def replace(self, a, b, new, typing=False):
        if a == b and not new: return
        if a != b or not (typing and self.typing): self.undo = self.undo[-999:] + [(self.text, self.pos)]
        self.redo.clear()
        self.text, self.pos = self.text[:a] + new + self.text[b:], a + len(new)
        self.anchor, self.goal, self.typing = None, None, typing and (self.burst or new != " ")

    def insert(self, s, typing=False):
        s = s.replace("\r\n", "\n").replace("\r", "\n").replace("\t", "    ")
        self.replace(*self.sel(), "".join(c for c in s if c == "\n" or unicodedata.category(c) not in ("Cc", "Cs")), typing)

    def load(self, text):
        self.text, self.pos, self.anchor, self.goal, self.typing = text, len(text), None, None, False
        self.undo.clear(); self.redo.clear()

    def switch(self, step):
        to = self.at + step
        if 0 <= to < len(self.slots):
            self.slots[self.at], self.at = self.text, to
            self.load(self.slots[to])

    def take(self):
        """Empty the box and keep its text as the newest entry; an unsent draft stays one step newer."""
        text, draft, last = self.text, self.slots[-1], self.at == len(self.slots) - 1
        if not text and last: return ""  # nothing to keep, and undo still works
        if text:
            self.slots[-1:] = [text] + ([draft] if self.at < len(self.slots) - 1 and draft else []) + [""]
        self.at = len(self.slots) - 1
        self.load("" if text else draft)
        return text

    def row(self, rs, pos): return max(i for i, (a, _) in enumerate(rs) if a <= pos)

    def vertical(self, step):
        rs = rows(self.text, self.width)
        r = self.row(rs, self.pos)
        goal = span(self.text[rs[r][0]:self.pos]) if self.goal is None else self.goal
        if 0 <= r + step < len(rs):
            self.pos = self.spot(rs, r + step, goal)
        self.goal = goal

    def spot(self, rs, r, col):
        """The text position at a column of a row."""
        a, b = rs[r]
        if r + 1 < len(rs) and rs[r + 1][0] == b: b -= 1  # b itself is on the next row
        p = a
        while p < b and span(self.text[a:p + 1]) <= col: p += 1
        return p

    def point(self, r, col, drag=False):
        """Mouse: a click puts the cursor there, a drag selects from the click."""
        rs = rows(self.text, self.width)
        self.pos = self.spot(rs, min(max(r, 0), len(rs) - 1), col)
        if not drag or self.anchor is None: self.anchor = self.pos
        self.goal, self.typing = None, False

    def key(self, name, ctrl=False, shift=False):
        t, p = self.text, self.pos
        a, b = self.sel()
        left = max((m.start() for m in re.finditer(r"\S+", t[:p])), default=0)
        right = p + re.match(r"\S*\s*", t[p:]).end()
        if ctrl and name in ("up", "down"): return self.switch(-1 if name == "up" else 1)
        if name in ("left", "right", "home", "end", "up", "down"):
            self.typing = False
            if shift and self.anchor is None: self.anchor = p
            if name in ("up", "down"): self.vertical(-1 if name == "up" else 1)
            else:
                end = t.find("\n", p)
                if not shift and a != b and name in ("left", "right") and not ctrl: self.pos = a if name == "left" else b
                else: self.pos = {"left": left if ctrl else max(p - 1, 0), "right": right if ctrl else min(p + 1, len(t)),
                                  "home": 0 if ctrl else t.rfind("\n", 0, p) + 1,
                                  "end": len(t) if ctrl or end < 0 else end}[name]
                self.goal = None
            if not shift: self.anchor = None
        elif name in ("bs", "del"):
            if a == b and name == "bs" and (img := re.search(r"\[Image #\d+\]$", t[:p])): a = img.start()
            elif a == b and name == "bs": a = left if ctrl else max(p - 1, 0)
            elif a == b: b = right if ctrl else min(p + 1, len(t))
            self.replace(a, b, "")
        elif name == "esc": self.take()
        elif name == "a": self.anchor, self.pos = 0, len(t)
        elif name in ("z", "y"):
            src, dst = (self.undo, self.redo) if name == "z" else (self.redo, self.undo)
            if src:
                dst.append((t, p))
                self.text, self.pos = src.pop()
                self.anchor, self.goal, self.typing = None, None, False


class KeyEvent(ctypes.Structure):
    _fields_ = [("type", w.WORD), ("down", w.BOOL), ("repeat", w.WORD), ("vk", w.WORD), ("scan", w.WORD),
                ("ch", w.WCHAR), ("state", w.DWORD)]


class MouseEvent(ctypes.Structure):  # as large as KeyEvent: both are read from the same record
    _fields_ = [("type", w.WORD), ("pad", w.WORD), ("x", w.SHORT), ("y", w.SHORT), ("buttons", w.DWORD), ("state", w.DWORD), ("flags", w.DWORD)]


class ScreenInfo(ctypes.Structure):
    _fields_ = [("size", w._COORD), ("cursor", w._COORD), ("attr", w.WORD), ("window", w.SMALL_RECT), ("max", w._COORD)]


def clipboard(text=None):
    """Read the clipboard text, or set it."""
    u, k = ctypes.WinDLL("user32"), ctypes.WinDLL("kernel32")
    u.GetClipboardData.restype = k.GlobalAlloc.restype = k.GlobalLock.restype = ctypes.c_void_p
    k.GlobalAlloc.argtypes = [w.UINT, ctypes.c_size_t]
    k.GlobalLock.argtypes = k.GlobalUnlock.argtypes = [ctypes.c_void_p]
    u.SetClipboardData.restype = ctypes.c_void_p
    u.SetClipboardData.argtypes = [w.UINT, ctypes.c_void_p]
    for _ in range(10):  # another program can hold it for a moment
        if u.OpenClipboard(None): break
        time.sleep(0.03)
    else: return ""
    try:
        if text is None:
            h = u.GetClipboardData(13)  # CF_UNICODETEXT
            p = h and k.GlobalLock(h)
            if not p: return ""
            try: return ctypes.wstring_at(p)
            finally: k.GlobalUnlock(h)
        data = text.replace("\n", "\r\n").encode("utf-16-le") + b"\0\0"
        h = k.GlobalAlloc(2, len(data))
        ctypes.memmove(k.GlobalLock(h), data, len(data)); k.GlobalUnlock(h)
        u.EmptyClipboard()
        return text if u.SetClipboardData(13, h) else ""
    finally:
        u.CloseClipboard()


def type_into(pid, text, shell=False):
    """Type TEXT and Enter into the console of the pane shell PID. False if the program it ran has exited
    (with shell: if it still runs, since the text is for the shell).
    Run it in a process of its own: it leaves its console."""
    k = ctypes.WinDLL("kernel32")
    k.CreateFileW.restype = w.HANDLE
    k.FreeConsole()
    if not k.AttachConsole(pid) or (k.GetConsoleProcessList((w.DWORD * 8)(), 8) < 3) != shell: return False  # 2: the shell and this process
    h = k.CreateFileW("CONIN$", 0xC0000000, 3, None, 3, 0, None)
    raw = text.encode("utf-16-le")
    keys = [(0, chr(int.from_bytes(raw[i:i + 2], "little"))) for i in range(0, len(raw), 2)]
    for vk, ch in keys + [(13, "\r")]:
        if vk: time.sleep(1)  # an Enter right behind the text counts as pasted
        for down in (1, 0):
            if not k.WriteConsoleInputW(w.HANDLE(h), ctypes.byref(KeyEvent(1, down, 1, vk, 0, ch, 0)), 1, ctypes.byref(w.DWORD())): return False
    return True


class Box(Editor):
    def __init__(self, file=None, image=lambda: None, suggest=lambda text: ([], "")):
        super().__init__()
        self.suggest = suggest  # for a /command being typed: (words that complete it, the line to show under it)
        self.image = image  # saves the clipboard image and returns its [Image #N], or None
        self.file, self.saved = file, None
        try:
            old = json.loads(file.read_text(encoding="utf-8"))
            if old and all(isinstance(x, str) for x in old):
                self.slots, self.at = old, len(old) - 1
                self.load(old[-1])
        except (OSError, ValueError, AttributeError, TypeError): pass  # none yet, or unreadable
        self.k = ctypes.WinDLL("kernel32")
        self.k.GetStdHandle.restype = w.HANDLE
        self.hin, self.hout = (w.HANDLE(self.k.GetStdHandle(w.DWORD(n))) for n in (-10, -11))
        self.top, self.cy, self.size, self.high, self.held = 0, 0, None, "", 0
        self.k.SetConsoleMode(self.hout, 7)  # ANSI codes

    def save(self):
        """Keep the draft and the last messages on disk: a crash or a closed window must not lose them."""
        slots = self.slots[:self.at] + [self.text] + self.slots[self.at + 1:]
        if not self.file or slots == self.saved: return
        try:
            tmp = self.file.with_name(self.file.name + ".tmp")
            tmp.write_text(json.dumps(slots[-100:]), encoding="utf-8")
            os.replace(tmp, self.file)
            self.saved = slots
        except OSError: pass  # tried again at the next pause

    def pending(self, ms=0):
        """Is a key press waiting? Handles mouse events and drops the others."""
        ev, n, end = KeyEvent(), w.DWORD(), time.monotonic() + ms / 1000
        while self.k.WaitForSingleObject(self.hin, max(0, int((end - time.monotonic()) * 1000))) == 0:
            self.k.PeekConsoleInputW(self.hin, ctypes.byref(ev), 1, ctypes.byref(n))
            if not n.value: return False
            if ev.type == 1 and (ev.down or (ev.vk == 18 and ev.ch != "\0")): return True  # 18: Alt+numpad gives its char on release
            self.k.ReadConsoleInputW(self.hin, ctypes.byref(ev), 1, ctypes.byref(n))
            if ev.type == 2: self.mouse(MouseEvent.from_buffer(ev))
            if ms and time.monotonic() >= end: break  # a moving mouse must not hold up Enter or the save
        return False

    def mouse(self, m):
        held, self.held = self.held, m.buttons & 3
        if m.flags not in (0, 1, 2): return  # wheel
        if 1 in (held, self.held):  # press, drag or release
            info = ScreenInfo()
            self.k.GetConsoleScreenBufferInfo(self.hout, ctypes.byref(info))
            self.point(self.top + m.y - (info.cursor.Y - self.cy), m.x - 2, drag=held == 1)
        elif self.held == 2 and not held:  # right button, as in the terminal: copy the selection, else paste
            a, b = self.sel()
            if a != b: clipboard(self.text[a:b]); self.anchor = None
            else: self.insert(clipboard())
        else: return
        self.draw()

    def hints(self):
        """Suggestions while a /command is typed, with the cursor at its end."""
        a, b = self.sel()
        if not self.text.startswith("/") or "\n" in self.text or self.pos < len(self.text) or a != b: return [], ""
        try: return self.suggest(self.text)
        except Exception: return [], ""  # a busy database must not stop the typing

    def draw(self):
        size = shutil.get_terminal_size()
        out = f"\x1b[?25l\r\x1b[{self.cy}A" if self.cy else "\x1b[?25l\r"
        if self.size and size != self.size: out = "\x1b[?25l\x1b[2J\x1b[H"  # the terminal reflowed the old rows
        self.size, self.width = size, max(size.columns - 3, 4)
        rs = rows(self.text, self.width)
        r = self.row(rs, self.pos)
        height = max(size.lines, 1)
        self.top = max(0, min(max(self.top, r - height + 1), r, len(rs) - height))
        a, b = self.sel()
        lines = []
        for i, (s, e) in enumerate(rs[self.top:self.top + height], self.top):
            e = max(s, min(e, s + len(self.text[s:e].rstrip(" ")) + max(0, self.width - span(self.text[s:e].rstrip(" ")))))
            m, n = min(max(a, s), e), min(max(b, s), e)
            lines.append(("\x1b[32m> \x1b[0m" if i == 0 else "  ") + self.text[s:m]
                         + (f"\x1b[7m{self.text[m:n]}\x1b[0m" if m < n else "") + self.text[n:e])
        self.cy = r - self.top
        if len(rs) < height and (hint := self.hints()[1]): lines.append(f"  \x1b[90m{clip(hint, self.width)}\x1b[0m")
        up = len(lines) - 1 - self.cy
        col = min(span(self.text[rs[r][0]:self.pos]), self.width) + 3
        sys.stdout.write(out + "\x1b[J" + "\n".join(lines) + (f"\x1b[{up}A" if up else "") + f"\x1b[{col}G\x1b[?25h")
        sys.stdout.flush()

    def read(self):
        """Edit until Enter; returns the text. Enter in the middle or at the end of a burst of keys is a pasted line break."""
        self.k.SetConsoleMode(self.hin, 0x90)  # raw keys (ctrl+c too) and mouse events
        self.k.SetConsoleMode(self.hout, 7)
        self.cy = 0
        self.draw()
        run, last = 0, 0.0
        while True:
            queued = self.pending()
            run = run + 1 if queued else 0
            self.burst = run > 1
            while not self.pending(300):
                self.save()
                if shutil.get_terminal_size() != self.size: self.draw()
            ev, n = KeyEvent(), w.DWORD()
            self.k.ReadConsoleInputW(self.hin, ctypes.byref(ev), 1, ctypes.byref(n))
            quick = time.monotonic() - last < 0.03  # nobody presses Enter this soon after a key
            ctrl, shift, ch = bool(ev.state & CTRL), bool(ev.state & SHIFT), ev.ch
            altgr = ctrl and ev.state & ALT
            alt_v = ev.vk == 86 and ev.state & ALT and not ctrl  # Windows Terminal keeps ctrl+v for itself
            text = clipboard() if ev.vk == 86 and ctrl and not altgr else ""
            if alt_v or ev.vk == 86 and ctrl and not altgr and not text:
                if label := self.image(): self.insert(label + " ")
                else: sys.stdout.write("\a")
                self.draw()
                continue
            for _ in range(max(ev.repeat, 1)):
                if ev.vk == 13 or ch in "\r\n":
                    if ctrl or shift or self.burst or quick or self.pending(30): self.insert("\n", typing=self.burst)
                    else:
                        self.pos, self.anchor = 0, None
                        self.draw()
                        sys.stdout.write("\r\x1b[J"); sys.stdout.flush()
                        text = self.take()
                        self.save()
                        return text
                elif ev.vk in NAMES: self.key(NAMES[ev.vk], ctrl, shift)
                elif ch >= " " and (not ctrl or altgr):
                    if "\ud800" <= ch < "\udc00": self.high = ch; continue  # first half of an emoji
                    if "\udc00" <= ch < "\ue000": ch = (self.high + ch).encode("utf-16", "surrogatepass").decode("utf-16", "ignore")
                    self.insert(ch, typing=True)
                elif ctrl and ev.vk in (67, 88):  # c, x
                    a, b = self.sel()
                    if a != b:
                        if clipboard(self.text[a:b]) and ev.vk == 88: self.replace(a, b, "")
                    elif ev.vk == 67: self.take()
                elif ctrl and ev.vk == 86: self.insert(text)
                elif ctrl and ev.vk in (65, 89, 90): self.key(chr(ev.vk).lower())
                elif ch == "\t":
                    words, hint = ([], "") if self.burst or quick else self.hints()  # a pasted tab stays a tab
                    if words: self.replace(0, len(self.text), complete(self.text, words))
                    elif not hint: self.insert(ch)
            if not self.pending(): self.draw()
            last = time.monotonic()


if __name__ == "__main__": sys.exit(not type_into(int(sys.argv[1]), sys.argv[2], len(sys.argv) > 3))
