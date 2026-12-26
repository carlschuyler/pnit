"""Watching: a user watches moods, and is told how many stories each has gained since they last looked."""

from __future__ import annotations

from datetime import datetime, timezone

from pnitlib.api_shapes import WatchNews
from pnitlib.db import DB
from pnitlib.moods import Clause, all_moods, search_sql
from pnitlib.stories import _document_where


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def watched(conn: DB, username: str) -> dict[str, str]:
    """The moods (keys) the user watches, each with when they last looked (ISO 8601)."""
    return {r["mood"]: r["seen_at"] for r in conn.execute("SELECT mood, seen_at FROM pnit_watches WHERE username = ?", (username,))}


def watch(conn: DB, username: str, mood: str) -> None:
    """Watch one of the moods the user has (theirs or public), from now on. Raises ValueError for one they haven't."""
    if mood not in all_moods(conn, username):
        raise ValueError(f"No mood {mood}")
    conn.execute("INSERT INTO pnit_watches (username, mood, seen_at) VALUES (?, ?, ?) ON CONFLICT (username, mood) DO NOTHING",
                 (username, mood, _now()))
    conn.commit()


def unwatch(conn: DB, username: str, mood: str) -> None:
    conn.execute("DELETE FROM pnit_watches WHERE username = ? AND mood = ?", (username, mood))
    conn.commit()


def mark_seen(conn: DB, username: str, mood: str) -> None:
    """The user has looked at a watched mood's stories: none of them is new any more."""
    conn.execute("UPDATE pnit_watches SET seen_at = ? WHERE username = ? AND mood = ?", (_now(), username, mood))
    conn.commit()


def watch_news(conn: DB, username: str) -> list[WatchNews]:
    """Each watched mood (by name), with how many stories the user may see it lets in that were fetched
    since they last looked. A watch of a mood that's gone is left out."""
    moods = all_moods(conn, username)
    news: list[WatchNews] = []
    for key, seen in sorted(watched(conn, username).items(), key=lambda kv: moods[kv[0]].name.lower() if kv[0] in moods else ""):
        if key not in moods:
            continue
        rule = search_sql([Clause("mood", (key,))], moods, viewer=username)
        where, params = _document_where(conn, viewer=username, rule=rule)
        where.append("fetched_at > ?")
        params.append(seen)
        n = conn.execute("SELECT COUNT(*) AS n FROM pnit_documents WHERE " + " AND ".join(where), params).fetchone()["n"]
        news.append({"key": key, "name": moods[key].name, "new": int(n)})
    return news
