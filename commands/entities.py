"""``pnit entities``."""

from __future__ import annotations

import argparse

from pnitlib.analysis import list_entities
from pnitlib.migrations import connect


def cmd_entities(args: argparse.Namespace) -> int:
    """Print the entities `pnit enrich` found, most-mentioned first."""
    conn = connect()
    total = conn.execute("SELECT COUNT(*) AS n FROM pnit_entities").fetchone()["n"]
    found = list_entities(conn, args.limit, args.search or "")
    conn.close()
    if not found:
        print("No matching entities." if args.search else "No entities yet. Run `pnit enrich`.")
        return 0
    for e in found:
        print(f"{e['stories']:5d}  {e['entity']:<11} {e['label']}")
        if args.names:
            print(f"                   {', '.join(e['names'])}")
    print(f"\n{len(found)} shown of {total} entities.")
    return 0
