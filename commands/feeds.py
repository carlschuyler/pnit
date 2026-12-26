"""``pnit feeds``."""

from __future__ import annotations

import argparse
import os

from pnitlib.config import FEEDS_PATH
from pnitlib.connectors import API_CONNECTORS
from pnitlib.feeds import Feed, read_feeds_file
from pnitlib.fetching import connector_owners, disabled_feeds
from pnitlib.migrations import PUBLIC_CONNECTORS, connect


def cmd_feeds(args: argparse.Namespace) -> int:
    feeds = read_feeds_file()
    conn = connect()
    disabled, owners = disabled_feeds(conn), connector_owners(conn)
    conn.close()
    print("RSS/Atom feeds:")
    if feeds:
        for feed in feeds:
            print(_feed_line(feed, disabled))
    else:
        print(f"  (none - add feed URLs to {FEEDS_PATH})")
    print("\nAPI connectors:")
    for name, (env_var, _fn) in API_CONNECTORS.items():
        print(_connector_line(name, env_var, disabled, owners))
    return 0


def _feed_line(feed: Feed, disabled: set[str]) -> str:
    """A feeds.txt line as listed: its URL, then its name, options and DISABLED if any."""
    url, name, language, labels, country = feed
    extra = ", ".join([*([name] if name else []), *([f"lang={language}"] if language else []),
                       *([f"country={country}"] if country else []), *(f"label={x}" for x in labels),
                       *(["DISABLED"] if url in disabled else [])])
    return f"  {url}  ({extra})" if extra else f"  {url}"


def _connector_line(name: str, env_var: str, disabled: set[str], owners: dict[str, str]) -> str:
    """An API connector as listed: whether fetch runs it, and whose it is."""
    if name in disabled:
        state = "DISABLED"
    elif name not in PUBLIC_CONNECTORS and name not in owners:
        state = "not in anyone's Personal Sources"
    else:
        state = "enabled" if os.environ.get(env_var) else f"disabled (set {env_var})"
    whose = "everyone" if name in PUBLIC_CONNECTORS else f"Personal Sources of {owners[name]}" if name in owners else ""
    return f"  {name}: {state}" + (f" ({whose})" if whose else "")
