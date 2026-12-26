"""CLI command implementations for pnit.

``pnit.py`` remains the importable module and the ``./pnit`` / ``./pnit.py`` entry
point, and re-exports the handlers. Command code imports what it uses from pnitlib
directly (pnitlib never imports pnit, so ``python pnit.py`` loads one copy of each).
"""
