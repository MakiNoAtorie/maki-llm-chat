"""The human's input box (Windows console): wraps between words, scrolls, and never drops unsent text."""
import ctypes, re, shutil, sys, unicodedata
from ctypes import wintypes as w

SHIFT, CTRL, ALT = 0x10, 0x0C, 0x03  # dwControlKeyState masks
NAMES = {8: "bs", 13: "enter", 27: "esc", 35: "end", 36: "home", 37: "left", 38: "up", 39: "right", 40: "down", 46: "del"}


def cells(ch):
    return 0 if unicodedata.combining(ch) else 2 if unicodedata.east_asian_width(ch) in "WF" else 1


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


class Editor:
    def __init__(self):
        self.text, self.pos, self.anchor, self.goal, self.width = "", 0, None, None, 80
        self.slots, self.at = [""], 0  # sent and cleared messages; the last slot is the draft
        self.undo, self.redo, self.typing = [], [], False

    def sel(self):
        return (self.pos, self.pos) if self.anchor is None else tuple(sorted((self.anchor, self.pos)))

    def replace(self, a, b, new, typing=False):
        if a == b and not new: return
        if not (typing and self.typing): self.undo.append((self.text, self.pos))
        self.redo.clear()
        self.text, self.pos = self.text[:a] + new + self.text[b:], a + len(new)
        self.anchor, self.goal, self.typing = None, None, typing and new != " "

    def insert(self, s, typing=False):
        s = s.replace("\r\n", "\n").replace("\r", "\n").replace("\t", "    ")
        self.replace(*self.sel(), "".join(c for c in s if c == "\n" or c.isprintable()), typing)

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
        text, draft = self.text, self.slots[-1]
        if text:
            self.slots[-1:] = [text] + ([draft] if self.at < len(self.slots) - 1 and draft else []) + [""]
        self.at = len(self.slots) - 1
        self.load("")
        return text

    def row(self, rs, pos): return max(i for i, (a, _) in enumerate(rs) if a <= pos)

    def vertical(self, step):
        rs = rows(self.text, self.width)
        r = self.row(rs, self.pos)
        goal = span(self.text[rs[r][0]:self.pos]) if self.goal is None else self.goal
        if 0 <= r + step < len(rs):
            a, b = rs[r + step]
            if r + step + 1 < len(rs) and rs[r + step + 1][0] == b: b -= 1  # b itself is on the next row
            p = a
            while p < b and span(self.text[a:p + 1]) <= goal: p += 1
            self.pos = p
        self.goal = goal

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
            if a == b and name == "bs": a = left if ctrl else max(p - 1, 0)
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


def clipboard(text=None):
    """Read the clipboard text, or set it."""
    u, k = ctypes.WinDLL("user32"), ctypes.WinDLL("kernel32")
    u.GetClipboardData.restype = k.GlobalAlloc.restype = k.GlobalLock.restype = ctypes.c_void_p
    k.GlobalAlloc.argtypes = [w.UINT, ctypes.c_size_t]
    k.GlobalLock.argtypes = k.GlobalUnlock.argtypes = [ctypes.c_void_p]
    u.SetClipboardData.argtypes = [w.UINT, ctypes.c_void_p]
    if not u.OpenClipboard(None): return ""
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
        u.EmptyClipboard(); u.SetClipboardData(13, h)
        return text
    finally:
        u.CloseClipboard()


class Box(Editor):
    def __init__(self):
        super().__init__()
        self.k = ctypes.WinDLL("kernel32")
        self.k.GetStdHandle.restype = w.HANDLE
        self.hin, self.hout = (w.HANDLE(self.k.GetStdHandle(w.DWORD(n))) for n in (-10, -11))
        self.top, self.cy, self.size, self.high = 0, 0, None, ""

    def pending(self, ms=0):
        """Is a key press waiting? Drops other events."""
        ev, n = KeyEvent(), w.DWORD()
        while self.k.WaitForSingleObject(self.hin, ms) == 0:
            self.k.PeekConsoleInputW(self.hin, ctypes.byref(ev), 1, ctypes.byref(n))
            if not n.value: return False
            if ev.type == 1 and (ev.down or (ev.vk == 18 and ev.ch != "\0")): return True  # 18: Alt+numpad gives its char on release
            self.k.ReadConsoleInputW(self.hin, ctypes.byref(ev), 1, ctypes.byref(n))
        return False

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
        up = len(lines) - 1 - self.cy
        col = min(span(self.text[rs[r][0]:self.pos]), self.width) + 3
        sys.stdout.write(out + "\x1b[J" + "\n".join(lines) + (f"\x1b[{up}A" if up else "") + f"\x1b[{col}G\x1b[?25h")
        sys.stdout.flush()

    def read(self):
        """Edit until Enter; returns the text. Enter with more keys right behind it is a pasted line break."""
        self.k.SetConsoleMode(self.hin, 0xC0)  # raw keys (ctrl+c too), mouse selection stays
        self.k.SetConsoleMode(self.hout, 7)
        self.cy = 0
        self.draw()
        while True:
            while not self.pending(300):
                if shutil.get_terminal_size() != self.size: self.draw()
            ev, n = KeyEvent(), w.DWORD()
            self.k.ReadConsoleInputW(self.hin, ctypes.byref(ev), 1, ctypes.byref(n))
            ctrl, shift, ch = bool(ev.state & CTRL), bool(ev.state & SHIFT), ev.ch
            altgr = ctrl and ev.state & ALT
            for _ in range(max(ev.repeat, 1)):
                if ev.vk == 13 or ch in "\r\n":
                    if ctrl or shift or self.pending(30): self.insert("\n")
                    else:
                        self.pos, self.anchor = 0, None
                        self.draw()
                        sys.stdout.write("\r\x1b[J"); sys.stdout.flush()
                        return self.take()
                elif ev.vk in NAMES: self.key(NAMES[ev.vk], ctrl, shift)
                elif ch >= " " and (not ctrl or altgr):
                    if "\ud800" <= ch < "\udc00": self.high = ch; continue  # first half of an emoji
                    if "\udc00" <= ch < "\ue000": ch = (self.high + ch).encode("utf-16", "surrogatepass").decode("utf-16", "ignore")
                    self.insert(ch, typing=True)
                elif ctrl and ev.vk in (67, 88):  # c, x
                    a, b = self.sel()
                    if a != b:
                        clipboard(self.text[a:b])
                        if ev.vk == 88: self.replace(a, b, "")
                    elif ev.vk == 67: self.take()
                elif ctrl and ev.vk == 86: self.insert(clipboard())
                elif ctrl and ev.vk in (65, 89, 90): self.key(chr(ev.vk).lower())
                elif ch == "\t": self.insert(ch)
            if not self.pending(): self.draw()
