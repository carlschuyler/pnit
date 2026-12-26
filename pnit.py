#!/usr/bin/env python3
"""PNIT - Personal News and Information Trove.

A zero-dependency CLI that reads RSS/Atom feeds and keyed JSON APIs (Guardian,
NYT), normalizes each item into a common Document model, and stores them in
SQLite as a deduplicated story list.

Usage:
    ./pnit.py fetch            Fetch all feeds + enabled API connectors
    ./pnit.py list             Show stored stories, newest first
    ./pnit.py feeds            Show configured feeds and API connectors
    ./pnit.py adduser USER     Add a user or reset their password (prompts)
    ./pnit.py sync FROM TO     Copy one pnit database into another (SQLite files or postgresql:// URLs)
    ./pnit enrich              Link entities in stories to Wikidata (the enricher, in enricher/)
    ./pnit.py clusters         Print clusters of the newest stories
    ./pnit.py disable URL...   Disable feeds (fetch and the source lists skip them); --enable undoes it
    ./pnit.py delete-source NAME
                               Delete one source's stories and metadata; offers to drop its feeds.txt line
    ./pnit.py entities         List entities found by enrich, most-mentioned first
    ./pnit.py --man            Document the environment variables

API connectors are enabled by setting an env var with the key:
    GUARDIAN_API_KEY   https://open-platform.theguardian.com/access/
    NYT_API_KEY        https://developer.nytimes.com/get-started
    APIFY_API_TOKEN    https://console.apify.com/settings/integrations (Reuters, AP News, Wired, Times of India)
Connectors with no key are skipped.
"""

from __future__ import annotations

import argparse
import logging
import os
import sys

from commands.adduser import cmd_adduser
from commands.clusters import cmd_clusters
from commands.delete_source import cmd_delete_source
from commands.disable import cmd_disable
from commands.entities import cmd_entities
from commands.feeds import cmd_feeds
from commands.fetch import cmd_fetch
from commands.list import cmd_list
from commands.prune import PRUNE_DAYS, cmd_prune
from commands.sync import cmd_sync
from pnitlib.migrations import describe_database
from pnitlib.progress import configure_logging
from pnitlib.web import cmd_serve

log = logging.getLogger("pnit")


DC_NS = "http://purl.org/dc/elements/1.1/"


# Environment variables that configure connectors, storage and accounts, documented by `--man`.
# (variable, one-line description, where to get it / notes)
ENV_DOCS: list[tuple[str, str, str]] = [
    (
        "GUARDIAN_API_KEY",
        "Enables the Guardian connector (Content API).",
        "Free developer key: https://open-platform.theguardian.com/access/",
    ),
    (
        "NYT_API_KEY",
        "Enables both NYT connectors (Top Stories + Article Search).",
        (
            "Free key: https://developer.nytimes.com/get-started "
            "(create an app, enable Top Stories API and Article Search API)."
        ),
    ),
    (
        "NYT_SEARCH_QUERY",
        "Optional topic filter for the NYT Article Search connector.",
        (
            'Example: export NYT_SEARCH_QUERY="artificial intelligence". '
            "Without it, the connector returns newest articles."
        ),
    ),
    (
        "APIFY_API_TOKEN",
        "Enables the Reuters, AP News, Wired and Times of India connectors (Apify actor timgreen/fast-news-scraper).",
        "Token: https://console.apify.com/settings/integrations. Each fetch runs the actor once per site, billed by Apify.",
    ),
    (
        "APIFY_NEWS_QUERY",
        "Search term for the Reuters, AP News and Times of India connectors; those sites need one. Wired takes none.",
        'Default "news". Example: export APIFY_NEWS_QUERY="world".',
    ),
    (
        "PNIT_CLUSTER_WORDS_PERCENT",
        "Share of each story's distinct words that clustering keeps: those with the highest TF-IDF.",
        "Default 10. A number in (0, 100]; 100 keeps every word.",
    ),
    (
        "PNIT_LOG_LEVEL",
        "Console log level: INFO (default), DEBUG (adds every request), WARNING or ERROR.",
        "The server stamps each line with time and level; other commands print plain messages.",
    ),
    (
        "PNIT_APP_DATABASE_URL",
        "The app's database (what the web app serves), in Postgres instead of the local SQLite file pnit.db. Tables are prefixed pnit_.",
        "Example: postgresql://user:pass@host:5432/pnit. Needs the `postgres` extra (psycopg).",
    ),
    (
        "PNIT_FETCH_DATABASE_URL",
        "The fetch database: where fetch and enrich write. Unset: the app's database.",
        "The pipeline needs both, copying from this one into the app's. Example as above.",
    ),
    (
        "PNIT_BASE_URL",
        "Public URL of `serve`, used in emailed sign-up links. Required off loopback.",
        "Example: https://pnit.example.com. https:// also marks the session cookie Secure.",
    ),
    (
        "SMTP_HOST",
        "Mail server for sign-up links (STARTTLS). Turns on /register.",
        "Unset: registration is off; add users with `pnit adduser USER`.",
    ),
    ("SMTP_PORT", "Mail server port.", "Default 587."),
    ("SMTP_USER", "Mail server login, if it needs one.", "Also the From address when SMTP_FROM is unset."),
    ("SMTP_PASSWORD", "Mail server password.", "Used with SMTP_USER."),
    ("SMTP_FROM", "From address on sign-up emails.", "Default: SMTP_USER."),
    (
        "PNIT_GUEST_KEY",
        "Turns on guest access: the secret that signs guest links (/login/guest?t=<token>, HMAC-SHA256).",
        "Unset: no guest access. The same string as the linking site's; e.g. `openssl rand -base64 32`.",
    ),
    ("PNIT_GUEST_RETURN_URL", "Where a refused guest link's page links back to.", "Unset: no link."),
]


def print_manual() -> None:
    print("Snooooze - environment configuration\n")
    print("API connectors are enabled by setting environment variables. Connectors")
    print("with no key are skipped by `fetch`.\n")
    for var, desc, note in ENV_DOCS:
        status = "set" if os.environ.get(var) else "unset"
        print(f"  {var}  [{status}]")
        print(f"      {desc}")
        print(f"      {note}\n")
    print("Set for the current shell (to persist, put them in .envrc; see envrc-template):")
    print("  export GUARDIAN_API_KEY=...")
    print("  export NYT_API_KEY=...")
    print("  export APIFY_API_TOKEN=...")
    print("Then verify and fetch:")
    print("  ./pnit.py feeds")
    print("  ./pnit.py fetch")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="pnit", description="Personal News and Information Trove"
    )
    parser.add_argument(
        "--man",
        action="store_true",
        help="Show environment-variable documentation and exit",
    )
    sub = parser.add_subparsers(dest="command")

    p_fetch = sub.add_parser("fetch", help="Fetch all feeds into the story list")
    p_fetch.add_argument("--production", metavar="URL",
                         help="The app's database, when fetching into a fetch database of its own: its users' personal feeds and sources are fetched"
                              " too, its fetch requests taken, and the progress shown there")
    p_fetch.set_defaults(func=cmd_fetch)

    p_list = sub.add_parser("list", help="Show stored stories, newest first")
    p_list.add_argument("-n", "--limit", type=int, default=25, help="Max stories")
    p_list.add_argument("--source", help="Filter by source (substring match)")
    p_list.set_defaults(func=cmd_list)

    p_feeds = sub.add_parser("feeds", help="Show configured feeds")
    p_feeds.set_defaults(func=cmd_feeds)

    p_serve = sub.add_parser("serve", help="Serve the web UI")
    p_serve.add_argument("--host", default="127.0.0.1", help="Bind address")
    p_serve.add_argument("--port", type=int, default=8001, help="Port")
    p_serve.add_argument("--reload", action=argparse.BooleanOptionalAction, default=False,
                         help="Restart the server when pnit.py changes (run-dev.sh turns this on)")
    p_serve.set_defaults(func=cmd_serve)

    p_adduser = sub.add_parser("adduser", help="Add a user, or reset their password (prompts for it)")
    p_adduser.add_argument("user", help="Email address or any other username")
    p_adduser.set_defaults(func=cmd_adduser)

    p_entities = sub.add_parser("entities", help="List entities found by enrich, most-mentioned first")
    p_entities.add_argument("-n", "--limit", type=int, default=50, help="Max entities")
    p_entities.add_argument("-s", "--search", help="Only entities whose label or a name contains this")
    p_entities.add_argument("--names", action="store_true", help="Also show the names each was found under")
    p_entities.set_defaults(func=cmd_entities)

    p_disable = sub.add_parser("disable", help="Disable feeds (URLs) or API connectors (names): fetch and the source lists skip them")
    p_disable.add_argument("feeds", nargs="+", help="Feed URLs as in feeds.txt, or connector names")
    p_disable.add_argument("--enable", action="store_true", help="Enable them again instead")
    p_disable.set_defaults(func=cmd_disable)

    p_delete = sub.add_parser(
        "delete-source",
        help="Delete one source's stories and metadata; offers to drop its feeds.txt line",
    )
    p_delete.add_argument("source", nargs="+", help="Source name as shown in the app")
    p_delete.set_defaults(func=cmd_delete_source)

    p_prune = sub.add_parser("prune", help="Delete old stories, the rows that belong to them, and entities no story refers to")
    p_prune.add_argument("--days", type=int, default=PRUNE_DAYS,
                         help=f"Keep stories from the last this many days (default {PRUNE_DAYS})")
    p_prune.add_argument("--yes", action="store_true", help="Delete without asking")
    p_prune.set_defaults(func=cmd_prune)

    p_clusters = sub.add_parser("clusters", help="Print clusters of the newest stories")
    p_clusters.add_argument("-n", "--limit", type=int, default=400, help="Stories to cluster")
    p_clusters.add_argument("--titles", type=int, default=5, help="Titles shown per cluster")
    p_clusters.add_argument("--entities", action="store_true", help="Cluster through entities (see enrich)")
    p_clusters.set_defaults(func=cmd_clusters)

    p_sync = sub.add_parser("sync", help="Copy one pnit database into another: what changed since the last copy (the first: all of it)")
    p_sync.add_argument("source", help="SQLite file or postgresql:// URL to copy from (only read)")
    p_sync.add_argument("target", help="SQLite file or postgresql:// URL to copy into")
    p_sync.add_argument("--full", action="store_true",
                        help="Compare every row of every table, adding those the target lacks (slow; catches what timestamps miss)")
    p_sync.add_argument("--since", type=int, metavar="EPOCH",
                        help="Copy the stories changed since this time (epoch seconds), not since the last copy; 0: every story,"
                             " which also makes every story's entities and mentions the source's")
    p_sync.set_defaults(func=cmd_sync)


    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    configure_logging(args.command)
    if args.man:
        print_manual()
        return 0
    if not args.command:
        parser.print_help()
        return 1
    # sync names its own source and target
    if args.command != "sync":
        log.info("Database: %s", describe_database(fetch=args.command == "fetch"))
    try:
        return args.func(args)
    except KeyboardInterrupt:
        print("\nInterrupted.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
