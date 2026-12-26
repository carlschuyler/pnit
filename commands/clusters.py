"""``pnit clusters``."""

from __future__ import annotations

import argparse

from pnitlib.analysis import graph_for
from pnitlib.migrations import connect
from pnitlib.stories import query_documents


def cmd_clusters(args: argparse.Namespace) -> int:
    """Print clusters of the newest stories, as the Clusters page draws them."""
    conn = connect()
    graph = graph_for(conn, query_documents(conn, limit=args.limit), args.entities)
    conn.close()
    print(f"{'Entity clustering' if args.entities else 'Word clustering'}: {len(graph['clusters'])} clusters,"
          f" {graph['unlinked']} stories unlinked.")
    for c in graph["clusters"]:
        print(f"\n{c['size']:4d}  {c['label']}")
        for n in [n for n in graph["nodes"] if n["cluster"] == c["id"]][: args.titles]:
            print(f"        [{n['source']}] {n['title']}")
    return 0
