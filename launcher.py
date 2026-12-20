#!/usr/bin/env python3
"""llm-chat: pick agents with checkboxes and open one pane each, plus the chat pane, in the current folder."""
import argparse, json, os, re, subprocess, sys
from pathlib import Path

import chat

CONFIG = Path(__file__).resolve().with_name("agents.json")
NAMES = ["odin", "hera", "thor", "freya", "loki", "athena", "apollo", "tyr", "frigg", "ares"]
DEFAULTS = [
    {"label": "Claude Opus", "runtime": "claude", "model": "opus", "effort": "medium", "on": True},
    {"label": "Claude Sonnet", "runtime": "claude", "model": "sonnet", "effort": "high"},
    {"label": "opencode DeepSeek v4 pro", "runtime": "opencode", "model": "deepseek/deepseek-v4-pro", "effort": "max", "on": True},
    {"label": "Codex gpt-6.3-astra", "runtime": "codex", "model": "gpt-6.3-astra", "effort": "medium"},
    {"label": "Moderator: Claude Haiku", "runtime": "claude", "model": "haiku", "effort": "high", "role": "moderator"},
]
TOPIC = "Wait for the human's instructions"


def load():
    if not CONFIG.exists(): CONFIG.write_text(json.dumps(DEFAULTS, indent=2))
    return json.loads(CONFIG.read_text())


def step(items, cur, key):
    """Apply one key to the picker: returns (cursor, done). done is True (confirm), None (cancel) or False."""
    if key == "up": return (cur - 1) % len(items), False
    if key == "down": return (cur + 1) % len(items), False
    if key == " ": items[cur]["on"] = not items[cur].get("on"); return cur, False
    if key == "\r": return cur, True
    if key in ("\x1b", "q", "\x03"): return cur, None
    return cur, False


def keys_live():
    import msvcrt
    while True:
        k = msvcrt.getwch()
        if k in ("\x00", "\xe0"): k = {"H": "up", "P": "down"}.get(msvcrt.getwch(), "")
        yield k


def pick(items, keys=None):
    os.system("")  # turns on ANSI escapes in the Windows console
    cur, done, first = 0, False, True
    for k in [None, *(keys or [])] if keys is not None else keys_with_first():
        if k is not None: cur, done = step(items, cur, k)
        if done is not False: break
        if not first: print(f"\x1b[{len(items)}A", end="")
        first = False
        for i, it in enumerate(items):
            line = f"{'>' if i == cur else ' '} [{'x' if it.get('on') else ' '}] {it['label']:<30} ({it.get('effort') or '-'})"
            print(("\x1b[7m" + line + "\x1b[0m") if i == cur else line, end="\x1b[K\n", flush=True)
    return done and [it for it in items if it.get("on")]


def keys_with_first():
    yield None  # draw once before the first key
    yield from keys_live()


def command(db, rid, chosen, settings, ask=False):
    """The wt command: agents side by side on top, chat pane below, moderator beside the chat pane."""
    agents = [x for x in chosen if x.get("role") != "moderator"]
    mod = next((x for x in chosen if x.get("role") == "moderator"), None)
    line = lambda x: chat.launch_line(x["runtime"], x["alias"], settings, x.get("model"), x.get("effort"), ask, x.get("role", "lead"))
    a0 = agents[0]
    cmd = ["wt", "-w", rid, "new-tab", *chat.pane(db, rid, a0["alias"], line(a0)),
           ";", "split-pane", "-H", "-s", "0.3", *chat.pane(db, rid, "human", f"python {chat.q(chat.HERE)} ui")]
    if mod:
        cmd += [";", "split-pane", "-V", "-s", "0.45", *chat.pane(db, rid, mod["alias"], line(mod)), ";", "move-focus", "left"]
    cmd += [";", "move-focus", "up"]
    n = len(agents)
    for i, x in enumerate(agents[1:], 1):  # each split keeps 1/(n-i+1) of the focused pane: equal widths
        cmd += [";", "split-pane", "-V", "-s", f"{(n - i) / (n - i + 1):.3f}", *chat.pane(db, rid, x["alias"], line(x))]
    return cmd


def launch(chosen, folder=".", deadline="8h", ask=False, dry_run=False):
    roles = [x.get("role") for x in chosen]
    if roles.count("moderator") == len(roles): chat.die("tick at least one agent")
    if roles.count("moderator") > 1: chat.die("tick at most one moderator")
    folder = Path(folder).resolve()
    db = folder / ".llmchat" / "chat.db"
    c = chat.connect(db)
    # wt -w names a window globally: the folder name keeps two projects' rooms apart
    rid = chat.create_room(c, TOPIC, chat.duration(deadline), re.sub(r"[^a-z0-9]+", "-", folder.name.lower()).strip("-")[:24] or "chat")
    chat.ensure(c, rid, "human", "human")
    names = iter(NAMES)
    for x in chosen:
        x["alias"] = "zeus" if x.get("role") == "moderator" else next(names)
        chat.ensure(c, rid, x["alias"], x.get("role", "lead"), x["runtime"])
    cmd = command(db, rid, chosen, chat.claude_settings(db), ask)
    if dry_run: return print(subprocess.list2cmdline(cmd))
    subprocess.Popen(cmd)
    chat.raise_window(f"{rid}: ")
    print(rid)


def install():
    """Write the llm-chat shim into a folder that Windows keeps on PATH."""
    d = Path(os.environ["LOCALAPPDATA"]) / "Microsoft" / "WindowsApps"
    (d / "llm-chat.cmd").write_text(f'@python "{Path(__file__).resolve()}" %*\n')
    print(f"installed {d / 'llm-chat.cmd'}")


def main(argv=None):
    ap = argparse.ArgumentParser(prog="llm-chat", description=__doc__)
    ap.add_argument("--deadline", default="8h", help="room deadline, e.g. 90m or 8h")
    ap.add_argument("--ask", action="store_true", help="keep permission prompts")
    ap.add_argument("--dry-run", action="store_true", help="print the wt command instead of running it")
    ap.add_argument("--install", action="store_true", help="put the llm-chat command on PATH")
    a = ap.parse_args(argv)
    if a.install: return install()
    items = load()
    chosen = pick(items)
    if not chosen: return print("cancelled")
    CONFIG.write_text(json.dumps([{k: v for k, v in x.items() if k != "alias"} for x in items], indent=2))
    launch(chosen, deadline=a.deadline, ask=a.ask, dry_run=a.dry_run)


if __name__ == "__main__":
    sys.exit(main() or 0)
