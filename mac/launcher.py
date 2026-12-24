#!/usr/bin/env python3
"""Runs ../launcher.py on macOS (see port.py)."""
import sys
from pathlib import Path
sys.path[0] = str(Path(__file__).resolve().parent.parent)
from mac import port

if __name__ == "__main__":
    sys.exit(port.launcher().main() or 0)
