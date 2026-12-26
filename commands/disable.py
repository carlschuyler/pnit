"""``pnit disable``."""

from __future__ import annotations

import argparse
import sys

from pnitlib.connectors import API_CONNECTORS
from pnitlib.feeds import read_feeds_file
from pnitlib.fetching import disabled_feeds, set_feed_disabled
from pnitlib.migrations import connect


def cmd_disable(args: argparse.Namespace) -> int:
    """Disable feeds (by URL) or API connectors (by name), or enable them again."""
    known = {f.url for f in read_feeds_file()} | set(API_CONNECTORS)
    unknown = [f for f in args.feeds if f not in known]
    if unknown:
        print(f"Not in feeds.txt or the API connectors: {', '.join(unknown)}", file=sys.stderr)
        return 1
    conn = connect()
    for feed in args.feeds:
        set_feed_disabled(conn, feed, not args.enable)
    total = len(disabled_feeds(conn))
    conn.close()
    print(f"{'Enabled' if args.enable else 'Disabled'} {len(args.feeds)}; {total} disabled in all.")
    return 0
