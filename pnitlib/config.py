"""Paths and constants every pnitlib module may need. pnitlib never imports pnit: `python pnit.py`
runs it as __main__, and importing it again would load a second copy."""

from __future__ import annotations

import os

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))  # the repo root
FEEDS_PATH = os.path.join(HERE, "feeds.txt")

USER_AGENT = "pnit/0.1 (+https://github.com/; personal news and information trove)"

ATOM_NS = "http://www.w3.org/2005/Atom"
RULES_PATH = os.path.join(HERE, "rules.txt")  # the public moods a new database starts with (see migration 039)
