#!/usr/bin/env python3
"""editbox.py PID TEXT [shell]: types TEXT and Enter into the pane whose shell is PID (chat.py's rouse runs this)."""
import sys
from pathlib import Path
sys.path[0] = str(Path(__file__).resolve().parent.parent)
from mac import port

if __name__ == "__main__":
    sys.exit(not port.type_into(int(sys.argv[1]), sys.argv[2], len(sys.argv) > 3))
