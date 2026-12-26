"""``pnit list``."""

from __future__ import annotations

import argparse

from pnitlib.migrations import connect
from pnitlib.stories import query_documents


def cmd_list(args: argparse.Namespace) -> int:
    conn = connect()
    rows = query_documents(conn, limit=args.limit, source=args.source)
    conn.close()
    if not rows:
        print("No stories yet. Run `./pnit.py fetch` first.")
        return 0
    for r in rows:
        when = (r["published_at"] or "")[:16].replace("T", " ") or "(no date)"
        title = r["title"] or "(untitled)"
        print(f"{when:16}  [{r['source']}]  {title}")
        if r["canonical_url"]:
            print(f"                    {r['canonical_url']}")
    return 0
