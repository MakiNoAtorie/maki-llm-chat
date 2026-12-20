"""Token-cost measure for a scripted chat session: python .agent/measure.py

Prints chars of stdout per command and the session total, so chat.py changes
can be measured before/after. Uses a throwaway CHAT_DB, never the live one.
"""
import os, subprocess, sys, tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parents[1]
CHAT = HERE / "chat.py"
DB = Path(tempfile.mkdtemp()) / "chat.db"
ENV = dict(os.environ, CHAT_DB=str(DB))
ENV.pop("CHAT_AS", None); ENV.pop("CHAT_ROOM", None)

SESS = [
    ("init", ["init", "typical session", "--id", "meas"]),
    ("join a", ["join", "--as", "a", "--room", "meas"]),
    ("join b", ["join", "--as", "b", "--room", "meas"]),
    ("status empty", ["status", "--as", "a", "--room", "meas"]),
    *[("post a", ["post", "--as", "a", "--room", "meas",
                  f"finding {i}: the {i}-th module reads its config twice per loop"]) for i in range(5)],
    ("read b", ["read", "--as", "b", "--room", "meas"]),
    ("status", ["status", "--as", "b", "--room", "meas"]),
    ("wait b timeout", ["wait", "--as", "b", "--room", "meas", "--timeout", "1"]),
    *[("claim", ["claim", f"C{i}", "--as", "a", "--room", "meas",
                 "--title", f"claim {i}", "--sev", "medium", "--ev", "chat.py:1"]) for i in range(3)],
    ("read b claims", ["read", "--as", "b", "--room", "meas"]),
    ("status claims", ["status", "--as", "b", "--room", "meas"]),
]

total = 0
for label, args in SESS:
    p = subprocess.run([sys.executable, CHAT, *args], capture_output=True, text=True,
                       encoding="utf-8", env=ENV, timeout=30)
    n = len(p.stdout)
    total += n
    print(f"{n:5d}  {label}")
print(f"{total:5d}  total ({len(SESS)} commands)")
