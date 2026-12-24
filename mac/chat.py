#!/usr/bin/env python3
"""Runs ../chat.py on macOS. All the code is there; port.py stands in for the Windows parts it calls."""
import sys
from pathlib import Path
sys.path[0] = str(Path(__file__).resolve().parent.parent)
from mac import port

if __name__ == "__main__":
    sys.exit(port.chat.main() or 0)
