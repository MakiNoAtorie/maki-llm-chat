#!/usr/bin/env python3
"""llm-chat: pick agents with checkboxes and open one pane each, plus the chat pane, in the current folder."""
import argparse, json, os, re, subprocess, sys
from pathlib import Path

import chat

CONFIG = Path(__file__).resolve().with_name("agents.json")
NAMES = {"claude": "odin thor freya loki tyr frigg baldur heimdall njord skadi idun bragi vidar sif".split(),  # Norse
         "codex": "hera athena apollo ares artemis hermes hestia demeter hades poseidon dionysus".split(),  # Greek
         "opencode": "kitsune tengu kappa tanuki oni raijin fujin baku ryujin nue kodama".split()}  # Japanese folklore
DEFAULTS = [
    {"label": "Claude Opus", "runtime": "claude", "model": "opus", "effort": "medium", "n": 1},
    {"label": "Claude Sonnet", "runtime": "claude", "model": "sonnet", "effort": "high"},
    {"label": "opencode DeepSeek V4.1 Flash", "runtime": "opencode", "model": "deepseek/deepseek-flash", "effort": "max", "n": 1},
    {"label": "Codex gpt-6.3-astra", "runtime": "codex", "model": "gpt-6.3-astra", "effort": "medium"},
    {"label": "Codex gpt-6.2-sol", "runtime": "codex", "model": "gpt-6.2-sol", "effort": "high"},
    {"label": "Moderator: Codex gpt-6-luna", "runtime": "codex", "model": "gpt-6-luna", "effort": "high", "role": "moderator"},
    {"label": "Moderator: Claude Haiku", "runtime": "claude", "model": "haiku", "effort": "high", "role": "moderator", "n": 1},
]
TOPIC = "Wait for the human's instructions"


def load():
    if not CONFIG.exists(): CONFIG.write_text(json.dumps(DEFAULTS, indent=2))
    items = json.loads(CONFIG.read_text())
    for x in items: x.setdefault("n", int(bool(x.pop("on", False))))  # agents.json from before the counter
    have = {x["label"] for x in items}
    for i, d in enumerate(DEFAULTS):  # entries added since it was saved go to their default place
        if d["label"] not in have: items.insert(i, dict(d, n=0))
    return items


def step(items, cur, key):
    """Apply one key to the picker: returns (cursor, done). done is True (confirm), None (cancel) or False."""
    it = items[cur]; top = 1 if it.get("role") == "moderator" else 9
    if key == "up": return (cur - 1) % len(items), False
    if key == "down": return (cur + 1) % len(items), False
    if key == " ": it["n"] = 0 if it.get("n") else 1
    if key in ("right", "+"): it["n"] = min(top, it.get("n", 0) + 1)
    if key in ("left", "-"): it["n"] = max(0, it.get("n", 0) - 1)
    if key in set("0123456789"): it["n"] = min(top, int(key))  # str.isdigit also passes "²", which int() rejects
    if it.get("role") == "moderator" and it.get("n"):
        for x in items:
            if x is not it and x.get("role") == "moderator": x["n"] = 0
    if key == "\r": return cur, True
    if key in ("\x1b", "q", "\x03"): return cur, None
    return cur, False


def keys_live():
    import msvcrt
    while True:
        k = msvcrt.getwch()
        if k in ("\x00", "\xe0"): k = {"H": "up", "P": "down", "K": "left", "M": "right"}.get(msvcrt.getwch(), "")
        yield k


def pick(items, keys=None):
    os.system("")  # turns on ANSI escapes in the Windows console
    cur, done, first = 0, False, True
    print("space on/off, left/right or 0-9 count, enter start, esc cancel")
    for k in [None, *(keys or [])] if keys is not None else keys_with_first():
        if k is not None: cur, done = step(items, cur, k)
        if done is not False: break
        if not first: print(f"\x1b[{len(items)}A", end="")
        first = False
        for i, it in enumerate(items):
            line = f"{'>' if i == cur else ' '} [{it.get('n') or ' '}] {it['label']:<30} ({it.get('effort') or '-'})"
            print(("\x1b[7m" + line + "\x1b[0m") if i == cur else line, end="\x1b[K\n", flush=True)
    return done and [dict(it) for it in items for _ in range(it.get("n", 0))]


def keys_with_first():
    yield None  # draw once before the first key
    yield from keys_live()


def command(db, rid, chosen, ask=False):
    agents = [x for x in chosen if x.get("role") != "moderator"]
    mod = next((x for x in chosen if x.get("role") == "moderator"), None)
    return chat.window_cmd(db, rid, agents, mod, ask)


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
    names = {rt: iter(v + [f"{rt}{i}" for i in range(len(v) + 1, 100)]) for rt, v in NAMES.items()}
    for x in chosen:
        x["alias"] = "zeus" if x.get("role") == "moderator" else next(names[x["runtime"]])
        chat.ensure(c, rid, x["alias"], x.get("role", "lead"), x["runtime"])
    cmd = command(db, rid, chosen, ask)
    if dry_run: return print(subprocess.list2cmdline(cmd))
    subprocess.Popen(cmd)
    chat.start_helpers(db, rid)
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
    ap.add_argument("--discord", action="store_true", help="set up the Discord bridge once; later launches start it")
    a = ap.parse_args(argv)
    if a.install: return install()
    if a.discord:
        import discord_bridge
        return discord_bridge.setup()
    items = load()
    chosen = pick(items)
    if not chosen: return print("cancelled")
    CONFIG.write_text(json.dumps([{k: v for k, v in x.items() if k != "alias"} for x in items], indent=2))
    launch(chosen, deadline=a.deadline, ask=a.ask, dry_run=a.dry_run)


if __name__ == "__main__":
    sys.exit(main() or 0)
