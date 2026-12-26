"""The web UI: the HTTP handler (pages, JSON endpoints, sign-in), static files, and `serve` with its live reload."""

from __future__ import annotations

import argparse
import contextlib
import gzip
import hashlib
import html
import json
import logging
import os
import re
import secrets
import smtplib
import subprocess
import sys
import time
import urllib.parse
from collections import Counter, defaultdict
from collections.abc import Callable, Mapping
from datetime import datetime, timezone
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from pnitlib.accounts import (
    LOOPBACK_HOSTS,
    MAX_FORM_BYTES,
    MIN_PASSWORD,
    SESSION_COOKIE,
    SESSION_TTL,
    authenticate,
    create_session,
    MAX_GUEST_NAME,
    GUEST_TTL,
    create_guest,
    delete_expired_guests,
    delete_user,
    is_guest,
    shown_name,
    guest_logins,
    guest_name_page,
    guest_refused_page,
    guest_ticket_ok,
    guest_token_claims,
    issue_guest_ticket,
    use_guest_ticket,
    use_guest_token,
    log_guest,
    end_session,
    issue_link_token,
    login_page,
    message_page,
    normalize_email,
    normalize_username,
    register_page,
    send_link_email,
    session_email,
    touch_activity,
    set_password,
    set_password_page,
    token_email,
    user_roles,
)
from pnitlib.analysis import (
    COVERAGE_MAX,
    COVERAGE_POINTS,
    DIST_POINTS,
    ENTITY_PAGE_SIZE,
    GRAPH_MAX_STORIES,
    RELATION_POINTS,
    build_entity_list,
    entity_coverage,
    entity_distribution,
    entity_kinds_from_params,
    entity_relationships,
    entity_story_counts,
    graph_for,
    have_alike,
    list_entities,
    stories_like,
    without_story_outliers,
)
from pnitlib.api_shapes import (
    API_ENDPOINTS,
    CHECK_API_ENV,
    EntityGroup,
    Preferences,
    check_shape,
)
from pnitlib.articles import (
    MAX_TRANSLATION_BYTES,
    article_marks,
    article_page,
    article_text,
    failed_translations,
    pending_translations,
    queue_translation,
    store_translation,
    story_entities,
    story_languages,
    tile_translations,
    translation_languages,
    visible_story,
)
from pnitlib.config import HERE
from pnitlib.db import DB
from pnitlib.feeds import _site
from pnitlib.fetching import (
    PIPELINE_USER,
    all_sources,
    fetch_choices,
    fetch_lock_holder,
    fetch_percent,
    fetch_progress,
    last_fetch,
    request_fetch,
    user_connector_sources,
    waiting_request,
)
from pnitlib.migrations import connect
from pnitlib.pool import give as give_connection, take as take_connection
from pnitlib.moods import (
    PAYWALL_LABEL,
    PUBLIC_PREFIX,
    Clause,
    Mood,
    add_user_feed,
    all_moods,
    available_features,
    check_mood,
    check_public_mood,
    delete_mood,
    delete_public_mood,
    full_text_search,
    give_new_starters,
    hide_disabled_features,
    is_admin,
    like_story,
    liked_ids,
    mood_list,
    new_starters,
    parse_clause,
    personal_feed_source,
    public_mood_list,
    remove_user_feed,
    save_mood,
    save_public_mood,
    set_my_source_labels,
    set_one_clause,
    set_source_labels,
    save_user_features,
    search_sql,
    set_default_mood,
    source_dates,
    source_labels,
    split_kind,
    text_clause,
    translating,
    user_features,
    user_feeds,
    user_moods,
    view_clauses,
)
from pnitlib.news import announce_features, dismiss_news, unseen_news
from pnitlib.stats import article_stats, data_stats
from pnitlib.stage import current_stage, stage_stats
from pnitlib.stories import (
    broaden_counts,
    list_labels,
    list_languages,
    paid_sources,
    query_documents,
    save_paid_sources,
    stories_where,
    story_json,
)
from pnitlib.watches import mark_seen, unwatch, watch, watch_news

log = logging.getLogger("pnit")

UI_DIR = os.path.join(HERE, "ui")
UI_PAGES = {
    "/": "index.html",
    "/clusters": "clusters.html",
    "/preferences": "preferences.html",
    "/fetch": "fetch.html",
    "/entities": "entities.html",
    "/about": "about.html",
    "/admin": "admin.html",  # admins only: the users and their roles, and Data stats, from the user's menu
    "/article-stats": "article-stats.html",
    "/sources": "sources.html",  # the sources editor, opened in a new tab from a Sources dropdown
    "/article-translated": "article-translated.html",  # ?id=&to=: a story's raw text translated (a tile's ⋮ menu)
    "/feed-info": "feed-info.html",  # one source's details, from the sources editor's More info
}


UI_ASSETS = {"common.css", "favicon.png", "apple-touch-icon.png"}
UI_DIST = os.path.join(UI_DIR, "dist")  # the pages' scripts: ui/src/*.ts bundled by esbuild (package.json)
# The production build names each script by its content (index-<hash>.js) and lists them in this
# esbuild metafile; pages are served pointing at those names, which browsers may cache for good.
UI_DIST_META = os.path.join(UI_DIST, "meta.json")
GZIP_MIN_BYTES = 1024  # smaller text responses go uncompressed: the saving doesn't pay for the work


def _given(qs: dict[str, list[str]], name: str) -> list[str]:
    """?name= repeated, without the empty ones."""
    return [v for v in qs.get(name, []) if v]


LIKE_MAX = 500  # stories like= keeps at most


def _both(a: tuple[str, list] | None, b: tuple[str, list] | None) -> tuple[str, list] | None:
    """Two WHERE expressions and their params (None: every story), both to hold."""
    if a is None or b is None:
        return a or b
    return f"({a[0]}) AND ({b[0]})", [*a[1], *b[1]]


class UIHandler(BaseHTTPRequestHandler):
    """Serves the pages in UI_PAGES plus JSON endpoints:
    /api/sources                              -> [{"source", "count", "language", "labels", "my_labels", "site", "error", "country"}]
    POST /api/source-labels (source, label repeated, for=mine|everyone) -> [SourceInfo]: its labels for the
                                                 user, or for everyone (admins only)
    /api/stories?<search>&sort=relevance|new|old|alike&limit=&liked=1  -> [story, with "liked"]; liked=1: only liked;
    relevance (the default) ranks by the search box's words with full text on, else is new; alike: most like
    the like= story first;
    to=: each story's stored translation into that language, as "translation" (null if none)
    /api/stories/alike?id= repeated            -> {alike}: those of them sharing an entity with another story
    /api/graph?<search>&limit=&to=            -> {nodes, links, clusters, unlinked}; to=: as /api/stories
    <search>: mood= repeated (all of them; "mood=" alone: none; absent: the default mood), source=, language=, label=
    (one clause each), clause= repeated and q= (the search box): text clauses (see view_clauses); like=<story id>: only
    the story and the limit - 1 stories most like it (see stories_like)
    /api/languages                            -> ["en", ...] declared by sources with stories
    /api/dev/reload                           -> {"token"} under `serve --reload` (changes on any change), else 404
    POST /api/news/seen (id)                  -> NewsSeen: the What's new popup dismissed up to that announcement
    /api/me                                   -> {"username", "admin", "features", "new_sources", "news"}: who is signed in; Optional
                                                 Features on; starter sources added to My Sources, not yet shown
                                                 (POST /api/starters/seen: shown)
    /api/about                                -> {"version"}: the deploy time and commit, YYYY-MM-DD_hh.mm.ss_<short sha> (UTC), or "dev"
    /api/stats                                -> data_stats: story dates and counts, sizes per month and table
    /api/admin/users                          -> [UserRole] (admins only); POST action=features&username=&feature=…
                                                 replaces that user's Optional Features
    /api/admin/guest-logins                   -> [GuestLogin] (admins only): the latest guest sign-ins, newest first
    /api/admin/public-moods                   -> MoodList of the public moods (admins only); POST as /api/moods:
                                                 save or check (old: its name, "" for a new one; name; clause
                                                 repeated), delete (key)
    /api/article-stats?source=                -> article_stats: how many already-counted stories of each length in words,
                                             and each range's ten sources with the most
    /api/article?id=&to=                      -> ArticleText: a story's raw text, its language, its stored translation into to
    POST /api/translations (story, language, title, paragraph repeated) -> Translation: kept (the first stays)
    POST /api/translations/queue (story, language) -> TranslationRequest: for the translator (`pnit translate`) to do
    (all translation endpoints, to= and the translated page need the Optional Feature translate)
    /api/watches                              -> Watches: the moods the user watches, with how many stories are new
    POST /api/watches (action=watch|unwatch|seen, key) -> Watches
    /api/stories/broaden?kind=&(a search)     -> Broaden: per language or source the search keeps out, the stories it would add
    /api/stories/entities?id= (repeated)      -> StoryEntities: those stories' entities and labels (the interactive search bar)
    /api/entities?limit=&sort=most|least|alpha&outliers=1 -> {"total", "matched", "entities": [...]} (outliers=1: Tukey fence)
    /api/entities/distribution?q=&limit=       -> {"matched", "points": [{"entity", "label", "stories", "filtered", "idf"}]}
    /api/preferences                          -> {"feeds", "api_sources", "features", "available_features"}
    POST /api/preferences (action=features&feature=…) -> Preferences (replace Optional Features)
    POST /api/likes (story=…, liked=1|0)      -> {"story", "liked"}: like a story, or take it back
    /api/moods (with a page's search)         -> MoodList; POST save, check, save-search, delete, default
    /api/fetch                                -> {last (unix time or null), running, percent (of feeds finished, while running), requested}
    /api/fetch/progress                       -> {running, started_by, started_at, last, requested, items: [{name, status, added, seen, detail}]}
    /api/fetch/feeds                          -> [FetchChoice] (admins only): what POST /api/fetch's feed= can name
    POST /api/fetch                           -> ask the fetcher for a fetch: 202 {status: "requested"}
    /ui/<file>, /ui/dist/<file>.js            -> static .css/.png from ui/, the pages' compiled scripts from ui/dist/
    All of those need a signed-in session, except /ui/common.css, /ui/favicon.png and /ui/apple-touch-icon.png. The account pages
    /login (GET + POST), /login/guest (GET t=<guest token>: takes the token once and asks a name; POST ticket=&name=:
    logs the name, signs in as the shared guest account) and /logout (POST) are public, as are /register and /verify
    (GET + POST) when the server has registration on (SMTP_HOST set). /about signed out is public_about_page."""

    REGISTRATION_PATHS = ("/register", "/verify")

    def _start_timing(self) -> None:
        self._timing: list[tuple[str, float]] = []
        self._timing_at = self._timing_start = time.perf_counter()

    def _mark(self, name: str) -> None:
        """Server-Timing: the milliseconds since the last mark (or the request's start) go to name."""
        now = time.perf_counter()
        self._timing.append((name, (now - self._timing_at) * 1000))
        self._timing_at = now

    def end_headers(self) -> None:
        """Every response says where its time went (Server-Timing: connect, session, touch, then handle, the
        rest; and total), for the browser's developer tools."""
        if hasattr(self, "_timing_at"):
            self._mark("handle")
            parts = [*self._timing, ("total", (time.perf_counter() - self._timing_start) * 1000)]
            self.send_header("Server-Timing", ", ".join(f"{n};dur={d:.1f}" for n, d in parts))
            del self._timing_at
        super().end_headers()

    def do_GET(self) -> None:
        self._start_timing()
        parsed = urllib.parse.urlparse(self.path)
        qs = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)  # "mood=" alone means every story
        if parsed.path in ("/ui/common.css", "/ui/favicon.png", "/ui/apple-touch-icon.png"):
            return self._send_file(os.path.basename(parsed.path))
        if parsed.path == "/api/dev/reload":  # only under `serve --reload`; no database, no sign-in
            if os.environ.get(LIVE_RELOAD_ENV) != "1":
                return self._send(404, "text/plain; charset=utf-8", b"Not found\n")
            return self._send_json({"token": live_reload_token()})
        if parsed.path in self.REGISTRATION_PATHS and not self.server.registration:
            return self._send(404, "text/plain; charset=utf-8", b"Not found\n")
        if parsed.path == "/register":
            return self._send_html(register_page())
        conn = take_connection()
        self._mark("connect")
        try:
            if parsed.path == "/login":
                if session_email(conn, self._cookie()):
                    return self._redirect("/")
                return self._send_html(login_page(registration=self.server.registration))
            if parsed.path == "/login/guest":
                return self._get_guest_login(conn, qs.get("t", [""])[0])
            if parsed.path == "/verify":
                token = qs.get("token", [""])[0]
                email = token_email(conn, token)
                if not email:
                    return self._send_html(message_page("Link expired", "That link is invalid or has expired. Register again for a new one."), 400)
                return self._send_html(set_password_page(token, email))
            username = session_email(conn, self._cookie())
            self._mark("session")
            if not username:
                if parsed.path == "/about":
                    return self._send_html(public_about_page())
                if parsed.path.startswith("/api/"):
                    return self._send(401, "text/plain; charset=utf-8", b"Sign in required\n")
                return self._redirect("/login")
            touch_activity(conn, username)
            self._mark("touch")
            self._get_app(conn, parsed.path, qs)
        finally:
            give_connection(conn)

    # GET path -> the method that answers it, given (conn, qs): the article page and the JSON endpoints
    GET_ROUTES = {
        "/article": "_get_article_page",
        "/api/graph": "_get_graph",
        "/api/fetch": "_get_fetch",
        "/api/fetch/progress": "_get_fetch_progress",
        "/api/fetch/feeds": "_get_fetch_feeds",
        "/api/languages": "_get_languages",
        "/api/labels": "_get_labels",
        "/api/preferences": "_get_preferences",
        "/api/moods": "_get_moods",
        "/api/me": "_get_me",
        "/api/about": "_get_about",
        "/api/stats": "_get_stats",
        "/api/admin/users": "_get_admin_users",
        "/api/admin/public-moods": "_get_admin_public_moods",
        "/api/admin/guest-logins": "_get_admin_guest_logins",
        "/api/article-stats": "_get_article_stats",
        "/api/article": "_get_article",
        "/api/tile-translations": "_get_tile_translations",
        "/api/stories/entities": "_get_stories_entities",
        "/api/stories/broaden": "_get_stories_broaden",
        "/api/watches": "_get_watches",
        "/api/tile-translation": "_get_tile_translation",
        "/api/entities": "_get_entities",
        "/api/entities/coverage": "_get_entities_coverage",
        "/api/entities/distribution": "_get_entities_distribution",
        "/api/entities/relationships": "_get_entities_relationships",
        "/api/sources": "_get_sources",
        "/api/sources/dates": "_get_sources_dates",
        "/api/stories/where": "_get_stories_where",
        "/api/stories/alike": "_get_stories_alike",
        "/api/stories": "_get_stories",
    }

    def _get_app(self, conn: DB, path: str, qs: dict[str, list[str]]) -> None:
        if path == "/admin" and not is_admin(conn, session_email(conn, self._cookie())):  # Admin: admins only
            return self._send(403, "text/plain; charset=utf-8", b"For admins only\n")
        if path == "/article-translated" and not translating(conn, session_email(conn, self._cookie())):
            self._send(404, "text/plain; charset=utf-8", b"Not found\n")
        elif path in UI_PAGES:
            self._send_page(conn, path)
        elif path.startswith("/ui/dist/") and os.path.basename(path) in _dist_files():
            self._send_file(os.path.join("dist", os.path.basename(path)))
        elif path.startswith("/ui/") and os.path.basename(path) in UI_ASSETS:
            self._send_file(os.path.basename(path))
        elif path in self.GET_ROUTES:
            getattr(self, self.GET_ROUTES[path])(conn, qs)
        else:
            self._send(404, "text/plain; charset=utf-8", b"Not found\n")

    def _get_article_page(self, conn: DB, qs: dict[str, list[str]]) -> None:
        """/article?id=: a story's text as stored, sparsely formatted (a tile's ⋮ menu)."""
        username = session_email(conn, self._cookie())
        row = conn.execute("SELECT title, body, source, published_at, canonical_url, owner FROM pnit_documents WHERE id = ?",
                           (qs.get("id", [""])[0],)).fetchone()
        if not row or row["owner"] not in ("", username):
            return self._send(404, "text/plain; charset=utf-8", b"No such story\n")
        story = qs.get("id", [""])[0]
        marks = article_marks(conn, story, qs.get("q", [""])[0], {e for e in qs.get("entity", []) if e})
        made = translation_languages(conn, [story]).get(story, []) if translating(conn, username) else None
        self._send_html(article_page(row["title"], row["body"] or "", row["source"], row["published_at"] or "",
                                     row["canonical_url"] or "", **marks, story=story, translations=made))

    def _get_graph(self, conn: DB, qs: dict[str, list[str]]) -> None:
        username = session_email(conn, self._cookie())
        since = self._since(qs)
        rows = query_documents(
            conn, limit=GRAPH_MAX_STORIES if since else self._int_param(qs, "limit", 400), viewer=username, since=since,
            **self._order(conn, username, qs),  # sort and liked: as Stories shows them
            liked_by=username if qs.get("liked", [""])[0] == "1" else None,
            entity=_given(qs, "entity"), rule=self._view(conn, username, qs),
        )
        graph = graph_for(conn, rows, True)
        ids = [n["id"] for n in graph["nodes"]]
        extras = self._tile_extras(conn, username, qs, ids)
        for n in graph["nodes"]:
            n.update(extras[n["id"]])
        self._send_json(graph)

    def _get_fetch(self, conn: DB, qs: dict[str, list[str]]) -> None:
        holder = fetch_lock_holder(conn)
        running = holder is not None
        self._send_json({"last": last_fetch(conn), "running": running,
                         "continuous": running and holder["username"] == PIPELINE_USER,
                         "percent": fetch_percent(conn) if running else None,
                         "requested": waiting_request(conn), "stage": current_stage(conn)})

    def _get_fetch_feeds(self, conn: DB, qs: dict[str, list[str]]) -> None:
        if not is_admin(conn, session_email(conn, self._cookie())):
            return self._send(403, "text/plain; charset=utf-8", b"For admins only\n")
        self._send_json(fetch_choices(conn))

    def _get_fetch_progress(self, conn: DB, qs: dict[str, list[str]]) -> None:
        holder = fetch_lock_holder(conn)
        self._send_json({
            "running": holder is not None,
            "continuous": holder is not None and holder["username"] == PIPELINE_USER,
            "started_by": holder["username"] if holder else "",
            "started_at": holder["acquired_at"] if holder else None,
            "last": last_fetch(conn),
            "requested": waiting_request(conn),
            "stage": current_stage(conn),
            "stats": stage_stats(conn),
            "items": fetch_progress(conn),
        })

    def _get_languages(self, conn: DB, qs: dict[str, list[str]]) -> None:
        username = session_email(conn, self._cookie())
        self._send_json(list_languages(conn, username))

    def _get_labels(self, conn: DB, qs: dict[str, list[str]]) -> None:
        username = session_email(conn, self._cookie())
        self._send_json(list_labels(conn, username))

    def _get_preferences(self, conn: DB, qs: dict[str, list[str]]) -> None:
        username = session_email(conn, self._cookie())
        self._send_json(self._preferences(conn, username))

    def _get_moods(self, conn: DB, qs: dict[str, list[str]]) -> None:
        username = session_email(conn, self._cookie())
        made: dict[str, Mood] = {}
        self._send_json(mood_list(conn, username, self._search(conn, username, qs, made=made), made))

    def _get_me(self, conn: DB, qs: dict[str, list[str]]) -> None:
        username = session_email(conn, self._cookie())
        give_new_starters(conn, username)
        self._send_json({"username": username, "admin": is_admin(conn, username), "features": user_features(conn, username),
                         "new_sources": new_starters(conn, username), "news": unseen_news(conn, username)})

    def _get_about(self, conn: DB, qs: dict[str, list[str]]) -> None:
        self._send_json({"version": app_version()})

    def _get_stats(self, conn: DB, qs: dict[str, list[str]]) -> None:
        if not is_admin(conn, session_email(conn, self._cookie())):
            return self._send(403, "text/plain; charset=utf-8", b"For admins only\n")
        self._send_json(data_stats(conn))

    def _get_admin_users(self, conn: DB, qs: dict[str, list[str]]) -> None:
        if not is_admin(conn, session_email(conn, self._cookie())):
            return self._send(403, "text/plain; charset=utf-8", b"For admins only\n")
        self._send_json(user_roles(conn))

    def _post_admin_users(self, conn: DB, form: dict[str, str], fields: dict[str, list[str]]) -> None:
        """action=features&username=&feature=… (repeated): replace that user's Optional Features (admins only)."""
        if not is_admin(conn, session_email(conn, self._cookie())):
            return self._send(403, "text/plain; charset=utf-8", b"For admins only\n")
        username = form.get("username", "")
        if form.get("action", "") != "features":
            return self._send(400, "text/plain; charset=utf-8", b"action must be features\n")
        if not conn.execute("SELECT 1 FROM pnit_users WHERE email = ?", (username,)).fetchone():
            return self._send(400, "text/plain; charset=utf-8", b"No such user\n")
        before = user_features(conn, username)
        save_user_features(conn, username, fields.get("feature", []))
        announce_features(conn, username, before, user_features(conn, username))  # shown in their What's new
        conn.commit()
        self._send_json(user_roles(conn))

    def _get_admin_guest_logins(self, conn: DB, qs: dict[str, list[str]]) -> None:
        if not is_admin(conn, session_email(conn, self._cookie())):
            return self._send(403, "text/plain; charset=utf-8", b"For admins only\n")
        self._send_json(guest_logins(conn))

    def _get_admin_public_moods(self, conn: DB, qs: dict[str, list[str]]) -> None:
        if not is_admin(conn, session_email(conn, self._cookie())):
            return self._send(403, "text/plain; charset=utf-8", b"For admins only\n")
        self._send_json(public_mood_list(conn))

    def _post_admin_public_moods(self, conn: DB, form: dict[str, str], fields: dict[str, list[str]]) -> None:
        """save or check (old: its name, "" for a new one; name; clause and feature, repeated), delete
        (key: PUBLIC_PREFIX + its name), as _post_moods for a user's (admins only). 400 with why, if refused."""
        if not is_admin(conn, session_email(conn, self._cookie())):
            return self._send(403, "text/plain; charset=utf-8", b"For admins only\n")
        action = form.get("action", "")
        try:
            if action in ("save", "check"):
                mood = Mood(form.get("name", ""), [parse_clause(c) for c in fields.get("clause", []) if c.strip()],
                            tuple(fields.get("feature", [])))
                (save_public_mood if action == "save" else check_public_mood)(conn, mood, form.get("old", ""))
            elif action == "delete":
                delete_public_mood(conn, form.get("key", "").removeprefix(PUBLIC_PREFIX))
            else:
                raise ValueError("action must be save, check or delete")
        except ValueError as e:
            conn.rollback()
            return self._send(400, "text/plain; charset=utf-8", f"{e}\n".encode())
        self._send_json(public_mood_list(conn))

    def _get_article_stats(self, conn: DB, qs: dict[str, list[str]]) -> None:
        """/api/article-stats: ?source= repeated (none: every source)"""
        username = session_email(conn, self._cookie())
        self._send_json(article_stats(conn, username, self._sources(qs)))

    def _get_article(self, conn: DB, qs: dict[str, list[str]]) -> None:
        """/api/article: ?id=&to=: a story's raw text, and its stored translation into to"""
        username = session_email(conn, self._cookie())
        found = article_text(conn, qs.get("id", [""])[0], username, self._to(conn, username, qs))
        if found is None:
            return self._send(404, "text/plain; charset=utf-8", b"No such story\n")
        if not translating(conn, username):
            found["translations"] = []
        self._send_json(found)

    def _get_stories_entities(self, conn: DB, qs: dict[str, list[str]]) -> None:
        """/api/stories/entities: ?id= (repeated): those stories' entities, with their labels (the interactive search bar)"""
        username = session_email(conn, self._cookie())
        ids = [i for i in qs.get("id", [])[:500] if visible_story(conn, i, username)]
        self._send_json(story_entities(conn, ids))

    def _get_watches(self, conn: DB, qs: dict[str, list[str]]) -> None:
        """/api/watches: the moods the user watches, each with how many stories are new since they looked"""
        username = session_email(conn, self._cookie())
        self._send_json({"watches": watch_news(conn, username) if username else []})

    def _post_watches(self, conn: DB, form: dict[str, str]) -> None:
        """action=watch|unwatch|seen, key (a mood's): start or stop watching it, or note it's been looked at."""
        username = session_email(conn, self._cookie())
        if not username:
            return self._send(401, "text/plain; charset=utf-8", b"Sign in required\n")
        action, key = form.get("action", ""), form.get("key", "")
        try:
            if action == "watch":
                watch(conn, username, key)
            elif action == "unwatch":
                unwatch(conn, username, key)
            elif action == "seen":
                mark_seen(conn, username, key)
            else:
                raise ValueError("action must be watch, unwatch or seen")
        except ValueError as e:
            return self._send(400, "text/plain; charset=utf-8", f"{e}\n".encode())
        self._send_json({"watches": watch_news(conn, username)})

    def _get_stories_broaden(self, conn: DB, qs: dict[str, list[str]]) -> None:
        """/api/stories/broaden: ?kind=language|source and a Stories search: how many stories each value of
        kind the search keeps out would add, were it let in (the interactive search bar's Broaden)."""
        kind = qs.get("kind", [""])[0]
        if kind not in ("language", "source"):
            return self._send(400, "text/plain; charset=utf-8", b"kind is language or source\n")
        username = session_email(conn, self._cookie())
        made: dict[str, Mood] = {}
        clauses = self._search(conn, username, qs, True, made)
        moods = {**all_moods(conn, username), **made}
        rest, current = split_kind(clauses, moods, kind)
        if not current:  # every one of them is let in already
            return self._send_json({"counts": {}})
        postgres = full_text_search(conn, username)
        self._send_json({"counts": broaden_counts(
            conn, kind, _both(search_sql(rest, moods, postgres=postgres, viewer=username), self._like_rule(self._like(conn, username, qs))),
            search_sql(current, moods, postgres=postgres, viewer=username),  # not None: there are some
            username, username if qs.get("liked", [""])[0] == "1" else None, _given(qs, "entity"))})

    def _get_tile_translations(self, conn: DB, qs: dict[str, list[str]]) -> None:
        """/api/tile-translations: ?to=&id= (repeated): which of those tiles' translations are done"""
        username = session_email(conn, self._cookie())
        ids = [i for i in qs.get("id", [])[:500] if visible_story(conn, i, username)]
        to = self._to(conn, username, qs)
        self._send_json({"translated": tile_translations(conn, ids, to), "pending": sorted(pending_translations(conn, ids, to)),
                         "failed": failed_translations(conn, ids, to)})

    def _get_tile_translation(self, conn: DB, qs: dict[str, list[str]]) -> None:
        """/api/tile-translation: ?id=&to=: a story's stored translation as its tile shows it, or null"""
        username = session_email(conn, self._cookie())
        story, to = qs.get("id", [""])[0], self._to(conn, username, qs)
        if article_text(conn, story, username, to) is None:
            return self._send(404, "text/plain; charset=utf-8", b"No such story\n")
        self._send_json(tile_translations(conn, [story], to).get(story))

    def _get_entities(self, conn: DB, qs: dict[str, list[str]]) -> None:
        # One page (1-based, of size entities) of those matching q; matched counts them all.
        # filtered: each entity's stories in the selection (source, language) the page sends.
        username = session_email(conn, self._cookie())
        filtered = self._shown_entity_counts(conn, username, qs)
        found = list_entities(conn, None, qs.get("q", [""])[0].strip(), sort=qs.get("sort", ["most"])[0], filtered=filtered)
        # scope: in keeps entities with stories in the selection, out those without any there.
        scope = qs.get("scope", ["all"])[0]
        if scope in ("in", "out"):
            found = [e for e in found if bool(e["filtered"]) == (scope == "in")]
        # kind= repeated (PER, LOC, ORG, MISC, or unknown for ''); none means every type.
        kinds = entity_kinds_from_params(qs.get("kind", []))
        if kinds is not None:
            found = [e for e in found if e["kind"] in kinds]
        # outliers=1 drops entities above the Tukey fence on story count (same as the chart).
        if qs.get("outliers", [""])[0] == "1":
            found = without_story_outliers(found)
        # group=kind: each type's totals (groups), and the page from the types not collapsed
        # (collapsed= repeated, as kind=) only, so collapsed groups leave no gap in it. Every
        # page shows every group's heading: each takes an entity's place in the page size.
        groups: dict[str, EntityGroup] = {}
        paged = found
        if qs.get("group", [""])[0] == "kind":
            for e in found:
                g = groups.setdefault(e["kind"], {"kind": e["kind"], "entities": 0, "stories": 0, "filtered": 0})
                g["entities"] += 1
                g["stories"] += e["stories"]
                g["filtered"] += e["filtered"]
            collapsed = entity_kinds_from_params(qs.get("collapsed", [])) or set()
            paged = [e for e in found if e["kind"] not in collapsed]
        size = max(1, self._int_param(qs, "size", ENTITY_PAGE_SIZE) - len(groups))
        start = (max(1, self._int_param(qs, "page", 1)) - 1) * size
        total = conn.execute("SELECT COUNT(*) AS n FROM pnit_entities").fetchone()["n"]
        self._send_json({"total": total, "matched": len(found), "entities": paged[start:start + size],
                         "groups": list(groups.values())})

    def _get_entities_coverage(self, conn: DB, qs: dict[str, list[str]]) -> None:
        # The coverage map: the top entities by stories, each with its stories in the selection.
        username = session_email(conn, self._cookie())
        filtered = self._shown_entity_counts(conn, username, qs)
        limit = max(1, min(COVERAGE_MAX, self._int_param(qs, "limit", COVERAGE_POINTS)))
        self._send_json(entity_coverage(conn, limit, qs.get("q", [""])[0].strip(), filtered))

    def _get_entities_distribution(self, conn: DB, qs: dict[str, list[str]]) -> None:
        # Occurrences per entity: in the whole collection, in the selection, and how rare it is.
        username = session_email(conn, self._cookie())
        filtered = self._shown_entity_counts(conn, username, qs)
        limit = max(1, min(COVERAGE_MAX, self._int_param(qs, "limit", DIST_POINTS)))
        self._send_json(entity_distribution(conn, limit, qs.get("q", [""])[0].strip(), filtered))

    def _get_entities_relationships(self, conn: DB, qs: dict[str, list[str]]) -> None:
        # The relationship diagram: the entities commonest in the shown stories, and the stories each pair shares.
        username = session_email(conn, self._cookie())
        stories = self._shown_story_ids(conn, username, qs)
        limit = self._int_param(qs, "limit", RELATION_POINTS)  # 0: all of them
        kinds = entity_kinds_from_params(qs.get("kind", []))
        self._send_json(entity_relationships(conn, stories, limit, qs.get("q", [""])[0].strip(), kinds))

    def _get_sources(self, conn: DB, qs: dict[str, list[str]]) -> None:
        username = session_email(conn, self._cookie())
        self._send_json(all_sources(conn, username))

    def _post_source_labels(self, conn: DB, form: dict[str, str], fields: dict[str, list[str]]) -> None:
        """source, label repeated: its labels for the user (for=mine), or for everyone (for=everyone,
        admins only). The answer is the source list, as GET /api/sources."""
        username = session_email(conn, self._cookie())
        if not username:
            return self._send(401, "text/plain; charset=utf-8", b"Sign in required\n")
        source, labels = form.get("source", ""), fields.get("label", [])
        try:
            if not source:
                raise ValueError("source is needed")
            if form.get("for", "mine") == "everyone":
                if not is_admin(conn, username):
                    return self._send(403, "text/plain; charset=utf-8", b"For admins only\n")
                set_source_labels(conn, source, labels)
            else:
                set_my_source_labels(conn, username, source, labels)
        except ValueError as e:
            conn.rollback()
            return self._send(400, "text/plain; charset=utf-8", f"{e}\n".encode())
        self._send_json(all_sources(conn, username))

    def _get_sources_dates(self, conn: DB, qs: dict[str, list[str]]) -> None:
        """/api/sources/dates: ?source=: the dates its stories span (Feed Info)"""
        username = session_email(conn, self._cookie())
        self._send_json(source_dates(conn, qs.get("source", [""])[0], username))

    def _get_stories_alike(self, conn: DB, qs: dict[str, list[str]]) -> None:
        """/api/stories/alike?id= repeated: those sharing an entity with another story (asked once the tiles are drawn)."""
        ids = [i for i in qs.get("id", []) if i]
        found = have_alike(conn, ids)
        self._send_json({"alike": [i for i in ids if i in found]})

    def _get_stories_where(self, conn: DB, qs: dict[str, list[str]]) -> None:
        username = session_email(conn, self._cookie())
        self._send_json(stories_where(
            conn, username, search=qs.get("q", [""])[0].strip(), entity=qs.get("entity", [""])[0],
            liked_by=username if qs.get("liked", [""])[0] == "1" else None, full_text=full_text_search(conn, username),
        ))

    def _get_stories(self, conn: DB, qs: dict[str, list[str]]) -> None:
        username = session_email(conn, self._cookie())
        like = self._like(conn, username, qs)
        rows = query_documents(
            conn,
            limit=self._int_param(qs, "limit", 200),
            **self._order(conn, username, qs),
            liked_by=username if qs.get("liked", [""])[0] == "1" else None,
            viewer=username,
            entity=_given(qs, "entity"),  # several: stories with any of them
            rule=self._view(conn, username, qs, like=like),
        )
        if like is not None and qs.get("sort", [""])[0] == "alike":  # in stories_like's order
            rank = {s: i for i, s in enumerate(like)}
            rows = sorted(rows, key=lambda r: rank[r["id"]])
        ids = [r["id"] for r in rows]
        extras = self._tile_extras(conn, username, qs, ids)
        self._send_json([dict(story_json(r), **extras[r["id"]]) for r in rows])

    def _tile_extras(self, conn: DB, username: str, qs: dict[str, list[str]], ids: list[str]) -> dict[str, dict]:
        """Per story id, what its tile shows beyond the story (for Stories and Clusters alike): whether the
        user liked it, its translation into to= and whether one is waiting, the languages it has been
        translated into, why its translation into to= failed (if it did), and its own language (for the translate
        menu and the interactive search bar)."""
        to = self._to(conn, username, qs)
        liked = liked_ids(conn, username, ids)
        translations = tile_translations(conn, ids, to)
        on = translating(conn, username)
        made = translation_languages(conn, ids) if on else {}
        waiting = pending_translations(conn, ids, to)
        failed = failed_translations(conn, ids, to)
        languages = story_languages(conn, ids)
        return {i: {"liked": i in liked, "translation": translations.get(i), "translations": made.get(i, []), "pending": i in waiting,
                    "language": languages.get(i, ""), "error": failed.get(i, "")}
                for i in ids}

    def do_POST(self) -> None:
        path = urllib.parse.urlparse(self.path).path
        if path in self.REGISTRATION_PATHS and not self.server.registration:
            return self._send(404, "text/plain; charset=utf-8", b"Not found\n")
        origin = self.headers.get("Origin")
        if origin and urllib.parse.urlparse(origin).netloc != self.headers.get("Host"):
            return self._send(403, "text/plain; charset=utf-8", b"Cross-origin request refused\n")
        length = int(self.headers.get("Content-Length") or 0)
        if length > (MAX_TRANSLATION_BYTES if path == "/api/translations" else MAX_FORM_BYTES):
            return self._send(413, "text/plain; charset=utf-8", b"Form too large\n")
        fields = urllib.parse.parse_qs(self.rfile.read(length).decode("utf-8", "replace"), keep_blank_values=True)  # "mood=": not the default
        form = {k: v[0] for k, v in fields.items()}
        conn = take_connection()
        try:
            routes: dict[str, Callable[[], None]] = {
                "/login": lambda: self._post_login(conn, form),
                "/login/guest": lambda: self._post_guest_login(conn, form),
                "/register": lambda: self._post_register(conn, form),
                "/verify": lambda: self._post_verify(conn, form),
                "/logout": lambda: self._post_logout(conn),
                "/api/fetch": lambda: self._post_fetch(conn, fields),
                "/api/likes": lambda: self._post_like(conn, form.get("story", ""), form.get("liked", "") == "1"),
                "/api/starters/seen": lambda: self._post_starters_seen(conn),
                "/api/news/seen": lambda: self._post_news_seen(conn, form),
                "/api/feeds": lambda: self._post_feeds(conn, form),
                "/api/preferences": lambda: self._post_preferences(conn, form, fields),
                "/api/moods": lambda: self._post_moods(conn, form, fields),
                "/api/admin/users": lambda: self._post_admin_users(conn, form, fields),
                "/api/admin/public-moods": lambda: self._post_admin_public_moods(conn, form, fields),
                "/api/source-labels": lambda: self._post_source_labels(conn, form, fields),
                "/api/translations": lambda: self._post_translation(conn, form, fields),
                "/api/translations/queue": lambda: self._post_translation_request(conn, form),
                "/api/watches": lambda: self._post_watches(conn, form),
            }
            if path in routes:
                if username := session_email(conn, self._cookie()):
                    touch_activity(conn, username)
                routes[path]()
            else:
                self._send(404, "text/plain; charset=utf-8", b"Not found\n")
        finally:
            give_connection(conn)

    def _post_logout(self, conn: DB) -> None:
        """Ends the session; a guest's account goes with it (there's no way back into it)."""
        username = session_email(conn, self._cookie())
        end_session(conn, self._cookie())
        if is_guest(conn, username):
            delete_user(conn, username)
            conn.commit()
        self._redirect("/login", cookie="")

    def _get_guest_login(self, conn: DB, token: str) -> None:
        """A guest link's landing: a token signed with PNIT_GUEST_KEY, unexpired and not used before, is taken
        and swapped for a ticket to the name form; else the refusal page."""
        now = int(time.time())
        claims = guest_token_claims(self.server.guest_key, token, now)
        if not claims or not use_guest_token(conn, *claims, now):
            return self._send_html(guest_refused_page(self.server.guest_return_url), 403)
        self._send_html(guest_name_page(issue_guest_ticket(conn, now)))

    def _post_guest_login(self, conn: DB, form: dict[str, str]) -> None:
        """ticket: from the name form (one use); name: who they say they are. Makes them a guest account of
        their own for a day (create_guest; the expired ones deleted first), logs the name (log_guest), signs them in."""
        now, ticket = int(time.time()), form.get("ticket", "")
        name = " ".join(form.get("name", "").split())[:MAX_GUEST_NAME]
        if not name and guest_ticket_ok(conn, ticket, now):
            return self._send_html(guest_name_page(ticket, "Enter your name to log in as Guest."), 400)
        if not name or not use_guest_ticket(conn, ticket, now):
            return self._send_html(guest_refused_page(self.server.guest_return_url), 403)
        delete_expired_guests(conn, now)
        username = create_guest(conn, name, now)
        log_guest(conn, name, username, now)
        self._redirect("/", cookie=create_session(conn, username, GUEST_TTL), max_age=GUEST_TTL)

    def _post_login(self, conn: DB, form: dict[str, str]) -> None:
        email = normalize_username(form.get("email", ""))
        if not email or not authenticate(conn, email, form.get("password", "")):
            return self._send_html(login_page("Wrong username or password.", form.get("email", ""), self.server.registration), 401)
        session = create_session(conn, email)
        self._redirect("/", cookie=session)

    @staticmethod
    def _also(conn: DB, username: str, fields: dict[str, list[str]]) -> None:
        """also ("NAME\nCLAUSE", repeated): each a mood of one clause set to that clause (set_one_clause),
        before the mood being saved, so its clause now the same points at it."""
        for also in fields.get("also", []):
            name, _, clause = also.partition("\n")
            set_one_clause(conn, username, name, parse_clause(clause))

    def _post_moods(self, conn: DB, form: dict[str, str], fields: dict[str, list[str]]) -> None:
        """save (old: the name it had, or ""; name; clause and feature, repeated), check (the same, without
        saving), save-search (name, and a page's search: see view_clauses), update-search (key: one of the
        user's moods becomes the page's search); save and update-search take keep and adopt (as
        save_mood's) and also (see _also), delete (key), default (key; ""
        for every story). The answer is the mood list for the search sent with it. 400 with why, if refused."""
        username = session_email(conn, self._cookie())
        if not username:
            return self._send(401, "text/plain; charset=utf-8", b"Sign in required\n")
        action, key = form.get("action", ""), form.get("key", "")
        try:
            if action in ("save", "check"):
                mood = Mood(form.get("name", ""), [parse_clause(c) for c in fields.get("clause", []) if c.strip()],
                            tuple(fields.get("feature", [])))
                if action == "save":
                    self._also(conn, username, fields)
                    save_mood(conn, username, mood, form.get("old", ""), keep=fields.get("keep", []), adopt=fields.get("adopt", []))
                else:
                    check_mood(conn, username, mood, form.get("old", ""))
            elif action == "save-search":
                save_mood(conn, username, Mood(form.get("name", ""), self._unchanged_search(conn, username, fields)))
            elif action == "update-search":  # one of the user's moods becomes the page's search
                if key not in user_moods(conn, username):
                    raise ValueError(f"No mood {key} of yours")
                self._also(conn, username, fields)
                save_mood(conn, username, Mood(key, self._unchanged_search(conn, username, fields)), key, keep=fields.get("keep", []),
                          adopt=fields.get("adopt", []))
            elif action == "delete":
                delete_mood(conn, username, key)
            elif action == "default":
                set_default_mood(conn, username, key)
            else:
                raise ValueError("action must be save, check, save-search, update-search, delete or default")
        except ValueError as e:
            conn.rollback()
            return self._send(400, "text/plain; charset=utf-8", f"{e}\n".encode())
        self._send_json(mood_list(conn, username, self._with_entities(self._search(conn, username, fields), fields)))

    def _unchanged_search(self, conn: DB, username: str, fields: dict[str, list[str]]) -> list[Clause]:
        """The page's search, to save as a mood. Raises ValueError when it changes moods (see _search),
        which have to be saved first."""
        made: dict[str, Mood] = {}
        search = self._with_entities(self._search(conn, username, fields, made=made), fields)
        if made:
            raise ValueError("These moods are changed: save each of them (one at a time) first")
        return search

    @staticmethod
    def _with_entities(search: list[Clause], qs: dict[str, list[str]]) -> list[Clause]:
        """A search's clauses and, when it has entities (entity=, repeated: any of them), an entity clause:
        a mood saved from it keeps them."""
        entities = tuple(dict.fromkeys(_given(qs, "entity")))
        return [*search, Clause("entity", entities)] if entities else search

    def _post_feeds(self, conn: DB, form: dict[str, str]) -> None:
        """Adds (action=add, url, name) or removes (action=remove, url) one of the user's personal feeds."""
        username = session_email(conn, self._cookie())
        if not username:
            return self._send(401, "text/plain; charset=utf-8", b"Sign in required\n")
        url = _site(form.get("url"))
        if not url:
            return self._send(400, "text/plain; charset=utf-8", b"An http(s) feed URL is required\n")
        action = form.get("action", "")
        if action == "add" and is_guest(conn, username):
            return self._send(403, "text/plain; charset=utf-8", b"Personal Sources aren't available to guests\n")
        if action == "add":
            add_user_feed(conn, username, url, " ".join(form.get("name", "").split()))
        elif action == "remove":
            remove_user_feed(conn, username, url)
        else:
            return self._send(400, "text/plain; charset=utf-8", b"action must be add or remove\n")
        self._send_json(self._preferences(conn, username))

    def _shown_entity_counts(self, conn: DB, username: str, qs: dict[str, list[str]]) -> Counter:
        """Each entity's stories among those Stories shows for this search: its first
        stories-shown (default 200) by stories-sort (see _order), only the liked ones with
        stories-liked=1, its text clause from stories-q (the Entities page's own q finds entities)."""
        return entity_story_counts(conn, stories=self._shown_story_ids(conn, username, qs))

    def _shown_story_ids(self, conn: DB, username: str, qs: dict[str, list[str]]) -> list[str]:
        """The stories Stories shows for this search (see _shown_entity_counts)."""
        view = {**qs, "q": qs.get("stories-q", [""]), "limit": qs.get("stories-shown", ["200"])}  # like= keeps as many
        rows = query_documents(conn, limit=max(1, self._int_param(qs, "stories-shown", 200)),
                               **self._order(conn, username, qs, "stories-"),
                               liked_by=username if qs.get("stories-liked", [""])[0] == "1" else None,
                               viewer=username, rule=self._view(conn, username, view))
        return [r["id"] for r in rows]

    @staticmethod
    def _to(conn: DB, username: str | None, qs: dict[str, list[str]]) -> str:
        """?to=, the language translations are asked for in: "" (none) unless the user has translate on."""
        return qs.get("to", [""])[0] if translating(conn, username) else ""

    @staticmethod
    def _order(conn: DB, username: str, qs: dict[str, list[str]], prefix: str = "") -> dict[str, Any]:
        """query_documents' order from ?sort= (with prefix): new, old, or relevance (the default):
        by relevance to the search box's words (?q=) with full text on, else newest first. alike: newest
        first here (the caller puts them in stories_like's order)."""
        sort = qs.get(prefix + "sort", [""])[0]
        clause = text_clause(qs.get(prefix + "q", [""])[0]) if sort not in ("new", "old", "alike") and full_text_search(conn, username) else None
        rank = tuple(t for t in clause.values if not t.startswith("label:")) if clause else ()
        return {"oldest_first": sort == "old", "rank": rank}

    @staticmethod
    def _preferences(conn: DB, username: str) -> Preferences:
        return {
            "feeds": [{"url": f.url, "name": f.name, "source": personal_feed_source(conn, username, f)}
                      for f in user_feeds(conn, username)],
            "api_sources": user_connector_sources(conn, username),
            "features": user_features(conn, username),
            "available_features": available_features(is_admin(conn, username)),
            "paywalled": sorted(s for s, labels in source_labels(conn).items() if PAYWALL_LABEL in labels),
            "paid": paid_sources(conn, username) if username else [],
            "guest": is_guest(conn, username),
        }

    def _post_preferences(self, conn: DB, form: dict[str, str], fields: dict[str, list[str]]) -> None:
        """action=features&feature=… (repeated): replace the user's Optional Features.
        action=paid&source=… (repeated): replace the paywalled sources they subscribe to."""
        username = session_email(conn, self._cookie())
        if not username:
            return self._send(401, "text/plain; charset=utf-8", b"Sign in required\n")
        action = form.get("action", "")
        if action == "paid":
            save_paid_sources(conn, username, fields.get("source", []))
        elif action == "features":
            save_user_features(conn, username, fields.get("feature", []))
        else:
            return self._send(400, "text/plain; charset=utf-8", b"action must be features or paid\n")
        self._send_json(self._preferences(conn, username))

    def _post_like(self, conn: DB, story: str, liked: bool) -> None:
        username = session_email(conn, self._cookie())
        if not username:
            return self._send(401, "text/plain; charset=utf-8", b"Sign in required\n")
        if not story:
            return self._send(400, "text/plain; charset=utf-8", b"story required\n")
        like_story(conn, username, story, liked)
        self._send_json({"story": story, "liked": liked})

    def _post_translation(self, conn: DB, form: dict[str, str], fields: dict[str, list[str]]) -> None:
        """story, language, title, paragraph (repeated), requested_at (Unix time, optional): a translation
        made in the browser of a story the user can see."""
        username = session_email(conn, self._cookie())
        if not username:
            return self._send(401, "text/plain; charset=utf-8", b"Sign in required\n")
        if not translating(conn, username):
            return self._send(403, "text/plain; charset=utf-8", b"Translation is off\n")
        story = form.get("story", "")
        if not visible_story(conn, story, username):
            return self._send(404, "text/plain; charset=utf-8", b"No such story\n")
        try:
            asked = form.get("requested_at", "")
            requested = min(int(asked), int(time.time())) if asked.isdigit() else None  # when the reader asked (the browser's clock)
            self._send_json(store_translation(conn, story, form.get("language", ""), form.get("title", ""), fields.get("paragraph", []),
                                              method="browser", requested_at=requested))
        except ValueError as e:
            self._send(400, "text/plain; charset=utf-8", f"{e}\n".encode())

    def _post_translation_request(self, conn: DB, form: dict[str, str]) -> None:
        """story, language: put the story's raw text in the queue for the translator (when the browser can't)."""
        username = session_email(conn, self._cookie())
        if not username:
            return self._send(401, "text/plain; charset=utf-8", b"Sign in required\n")
        if not translating(conn, username):
            return self._send(403, "text/plain; charset=utf-8", b"Translation is off\n")
        try:
            found = queue_translation(conn, form.get("story", ""), username, form.get("language", ""))
        except ValueError as e:
            return self._send(400, "text/plain; charset=utf-8", f"{e}\n".encode())
        if found is None:
            return self._send(404, "text/plain; charset=utf-8", b"No such story\n")
        self._send_json(found)

    def _post_news_seen(self, conn: DB, form: dict[str, str]) -> None:
        """id: the newest announcement the user dismissed (Dismiss on the What's new popup)."""
        username = session_email(conn, self._cookie())
        if not username:
            return self._send(401, "text/plain; charset=utf-8", b"Sign in required\n")
        try:
            dismiss_news(conn, username, int(form.get("id", "")))
        except ValueError:
            return self._send(400, "text/plain; charset=utf-8", b"id must be a number\n")
        self._send_json({"news": unseen_news(conn, username)})

    def _post_starters_seen(self, conn: DB) -> None:
        username = session_email(conn, self._cookie())
        if not username:
            return self._send(401, "text/plain; charset=utf-8", b"Sign in required\n")
        conn.execute("UPDATE pnit_starters_given SET shown = 1 WHERE username = ?", (username,))
        conn.commit()
        self._send_json({"new_sources": []})

    def _post_fetch(self, conn: DB, fields: dict[str, list[str]]) -> None:
        """feed= repeated (a FetchChoice's key): ask for only those; none, every feed. The fetcher takes it."""
        username = session_email(conn, self._cookie())
        if not username:
            return self._send(401, "text/plain; charset=utf-8", b"Sign in required\n")
        if not is_admin(conn, username):  # the Fetch button, on the Admin page
            return self._send(403, "text/plain; charset=utf-8", b"For admins only\n")
        request_fetch(conn, username, fields.get("feed", []))
        self._send_json({"status": "requested"}, 202)

    def _post_register(self, conn: DB, form: dict[str, str]) -> None:
        email = normalize_email(form.get("email", ""))
        if not email:
            return self._send_html(register_page("Enter a valid email address."), 400)
        token = issue_link_token(conn, email)
        if token:
            link = f"{self.server.base_url}/verify?{urllib.parse.urlencode({'token': token})}"
            try:
                send_link_email(email, link)
            except (smtplib.SMTPException, OSError) as e:
                log.error("Email to %s failed: %s", email, e)
                return self._send_html(message_page("Couldn't send email", "Try again in a minute."), 502)
        # Same answer whether or not the email is registered, and during the cooldown.
        self._send_html(message_page("Check your email", f"A link to choose your password is on its way to {email}. It expires in an hour."))

    def _post_verify(self, conn: DB, form: dict[str, str]) -> None:
        token, password = form.get("token", ""), form.get("password", "")
        email = token_email(conn, token)
        if not email:
            return self._send_html(message_page("Link expired", "That link is invalid or has expired. Register again for a new one."), 400)
        error = (
            f"Use at least {MIN_PASSWORD} characters." if len(password) < MIN_PASSWORD
            else "The passwords don't match." if password != form.get("password2", "")
            else ""
        )
        if error:
            return self._send_html(set_password_page(token, email, error), 400)
        set_password(conn, token, password)
        self._redirect("/", cookie=create_session(conn, email))

    def _cookie(self) -> str:
        jar = SimpleCookie()
        try:
            jar.load(self.headers.get("Cookie", ""))
        except CookieError:
            return ""
        morsel = jar.get(SESSION_COOKIE)
        return morsel.value if morsel else ""

    def _redirect(self, location: str, cookie: str | None = None, max_age: int = SESSION_TTL) -> None:
        """303 to location; cookie sets the session ("" clears it) for max_age seconds, None leaves it alone."""
        self.send_response(303)
        self.send_header("Location", location)
        if cookie is not None:
            secure = "; Secure" if self.server.base_url.startswith("https://") else ""
            max_age = max_age if cookie else 0
            self.send_header("Set-Cookie", f"{SESSION_COOKIE}={cookie}; Path=/; Max-Age={max_age}; HttpOnly; SameSite=Lax{secure}")
        self.send_header("Content-Length", "0")
        self.end_headers()

    @staticmethod
    def _sources(qs: dict[str, list[str]]) -> list[str]:
        return _given(qs, "source")

    @staticmethod
    def _languages(qs: dict[str, list[str]]) -> list[str]:
        return _given(qs, "language")

    @staticmethod
    def _search(conn: DB, username: str, qs: dict[str, list[str]], box: bool = True, made: dict[str, Mood] | None = None) -> list[Clause]:
        """A page's search (see view_clauses): ?mood= repeated ("mood=" alone: none; absent: the default
        mood), ?source=, ?language=, ?label=, ?clause= repeated (clause text, e.g. `text a | b`), with box the
        search box, ?q=, and with several moods ?set-language=, ?set-source=, ?set-label= (that kind's clause in each:
        see view_clauses; the moods so made go into made). ?alt=N:clause repeated: the search is several
        moods, any of them (N numbering them from 1), each of its alt clauses, none saved (they go into
        made as ~altN); the other parameters then hold for all of them."""
        alts = UIHandler._alts(qs)
        if alts:
            made = {} if made is None else made
            for n, clauses in sorted(alts.items()):
                made[f"~alt{n}"] = Mood(f"~alt{n}", clauses)
            rest = {k: v for k, v in qs.items() if k != "alt"}
            return [Clause("mood", tuple(f"~alt{n}" for n in sorted(alts))), *UIHandler._search(conn, username, {**rest, "mood": [""]}, box, made)]
        moods = _given(qs, "mood") if "mood" in qs else None
        changes = {kind: _given(qs, f"set-{kind}") for kind in ("language", "source", "label") if f"set-{kind}" in qs}
        return view_clauses(conn, username, moods, _given(qs, "source"), _given(qs, "language"),
                            [c for c in qs.get("clause", []) if c.strip()], qs.get("q", [""])[0] if box else "",
                            _given(qs, "label"), changes, made)

    @staticmethod
    def _alts(qs: dict[str, list[str]]) -> dict[int, list[Clause]]:
        """?alt=N:clause repeated: each alternative mood's clauses, by N."""
        alts: dict[int, list[Clause]] = defaultdict(list)
        for a in qs.get("alt", []):
            n, _, text = a.partition(":")
            if n.isdigit() and text.strip():
                alts[int(n)].append(parse_clause(text))
        return alts

    @classmethod
    def _view(cls, conn: DB, username: str, qs: dict[str, list[str]], box: bool = True,
              like: list[str] | None = None) -> tuple[str, list] | None:
        """The WHERE expression and params of a page's search (see _search), and like= (see _like; like,
        when given, is that already)."""
        made: dict[str, Mood] = {}
        clauses = cls._search(conn, username, qs, box, made)
        rule = search_sql(clauses, {**all_moods(conn, username), **made}, postgres=full_text_search(conn, username), viewer=username)
        return _both(rule, cls._like_rule(like if like is not None else cls._like(conn, username, qs)))

    @classmethod
    def _like(cls, conn: DB, username: str, qs: dict[str, list[str]]) -> list[str] | None:
        """?like=<story id>: the story, then the limit - 1 (?limit=, at most LIKE_MAX) stories most like it
        (see stories_like); [] when it isn't the user's to see; None without like=."""
        story = qs.get("like", [""])[0]
        if not story:
            return None
        if not visible_story(conn, story, username):
            return []
        return stories_like(conn, story, username, max(1, min(cls._int_param(qs, "limit", 200), LIKE_MAX)))

    @staticmethod
    def _like_rule(like: list[str] | None) -> tuple[str, list] | None:
        """A WHERE expression keeping only the stories in like (none when it is empty); None without like."""
        if like is None:
            return None
        return (f"id IN ({', '.join('?' * len(like))})", list(like)) if like else ("1 = 0", [])

    @staticmethod
    def _since(qs: dict[str, list[str]]) -> datetime | None:
        """The since parameter (ISO 8601 with an offset or Z), or None if absent or unreadable."""
        try:
            since = datetime.fromisoformat(qs.get("since", [""])[0].replace("Z", "+00:00"))
        except ValueError:
            return None
        return since if since.tzinfo else since.replace(tzinfo=timezone.utc)

    @staticmethod
    def _int_param(qs: dict[str, list[str]], name: str, default: int) -> int:
        try:
            return int(qs.get(name, [str(default)])[0])
        except ValueError:
            return default

    def _send_page(self, conn: DB, path: str) -> None:
        """An app page, with its header (page_header) and Optional Features that are off already hidden
        (see hide_disabled_features). The ETag covers that, so a 304 is the same page for this user."""
        body, _, _ = _static_file(UI_PAGES[path], "text/html; charset=utf-8")
        username = session_email(conn, self._cookie()) or ""
        body = page_header(body, path, shown_name(conn, username), is_admin(conn, username))
        features = user_features(conn, username) if username else []
        body = hide_disabled_features(body, features)
        body = viewer_meta(body, username, features)
        etag = f'"{hashlib.sha256(body).hexdigest()[:20]}"'
        headers = {"ETag": etag, "Cache-Control": "private, no-cache"}
        if not self._not_modified(headers):
            self._send(200, "text/html; charset=utf-8", body, headers)

    def _not_modified(self, headers: Mapping[str, str]) -> bool:
        """When the browser already has this version (If-None-Match is headers' ETag): an empty 304 sent."""
        if self.headers.get("If-None-Match") != headers["ETag"]:
            return False
        self.send_response(304)
        for k, v in headers.items():
            self.send_header(k, v)
        self.end_headers()
        return True

    def _send_file(self, name: str) -> None:
        """A file in ui/. A content-hashed script never changes, so browsers keep it for a year
        without asking again; anything else they keep but check each time (ETag: 304 if unchanged)."""
        ctype = {".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8",
                 ".css": "text/css; charset=utf-8", ".png": "image/png"}[os.path.splitext(name)[1]]
        body, etag, packed = _static_file(name, ctype)
        hashed = name.startswith("dist/") and os.path.basename(name) in _dist_names().values()
        headers = {"ETag": etag, "Cache-Control": "private, max-age=31536000, immutable" if hashed else "private, no-cache"}
        if not self._not_modified(headers):
            self._send(200, ctype, body, headers, packed)

    def _send_html(self, body: bytes, status: int = 200) -> None:
        self._send(status, "text/html; charset=utf-8", body)

    def _send_json(self, data: object, status: int = 200) -> None:
        if os.environ.get(CHECK_API_ENV) == "1":
            key = f"{self.command} {urllib.parse.urlparse(self.path).path}"
            if key not in API_ENDPOINTS:
                raise ValueError(f"{key} has no shape in API_ENDPOINTS")
            check_shape(data, API_ENDPOINTS[key], key)
        body = json.dumps(data).encode("utf-8")
        if self.command != "GET" or status != 200:
            return self._send(status, "application/json", body)
        # A GET's answer: the browser keeps it and asks again with its ETag; unchanged, an empty 304.
        headers = {"ETag": f'"{hashlib.sha256(body).hexdigest()[:20]}"', "Cache-Control": "private, no-cache"}
        if not self._not_modified(headers):
            self._send(200, "application/json", body, headers)

    def _send(self, status: int, content_type: str, body: bytes, headers: Mapping[str, str] | None = None,
              packed: bytes | None = None) -> None:
        """Send body; text of GZIP_MIN_BYTES or more gzipped (packed, if already) when the browser takes it."""
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        if _compressible(content_type):
            self.send_header("Vary", "Accept-Encoding")
            if len(body) >= GZIP_MIN_BYTES and "gzip" in (self.headers.get("Accept-Encoding") or ""):
                body = packed or gzip.compress(body, 6)
                self.send_header("Content-Encoding", "gzip")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: object) -> None:
        log.debug("%s %s", self.address_string(), format % args)  # each request, at PNIT_LOG_LEVEL=DEBUG


def app_version() -> str:
    """The deployed version: PNIT_VERSION, as the image was built with it; "dev" when unset, as in a local checkout."""
    return os.environ.get("PNIT_VERSION", "").strip() or "dev"


RELOAD_POLL = 1.0  # seconds between checks for a changed pnit.py under `serve --reload`
# Set by `serve --reload` for its server: pages then reload themselves on changes (/api/dev/reload).
LIVE_RELOAD_ENV = "PNIT_LIVE_RELOAD"
_BOOT_ID = secrets.token_hex(4)  # differs after every restart
_dist_names_cache: tuple[float, dict[str, str]] = (0.0, {})


# The header every page gets: (path, label, Optional Feature or ""). A page's own <header> holds only
# what goes between the tabs and the menus (its search, filters and count; see HEADER_PARTS in the tests).
HEADER_TABS = (("/", "Stories", ""), ("/clusters", "Clusters", "clusters"), ("/entities", "Entities", "entities"),
               ("/sources", "Sources", ""))
MENU_PAGES = (("/article-stats", "Article stats", ""),)  # in ⋮, before About
ABOUT = ("/about", "About", "")
_HEADER = re.compile(rb"<header>(.*?)</header>", re.S)


def _header_link(path: str, label: str, feature: str, current: str) -> str:
    feature_attr = f' data-feature="{feature}"' if feature else ""
    current_attr = ' aria-current="page"' if path == current else ""
    return f'<a href="{path}"{feature_attr}{current_attr}>{label}</a>'


def viewer_meta(page: bytes, username: str, features: list[str]) -> bytes:
    """The page with <meta name="viewer"> before </head>: who is signed in and their Optional Features
    (space-separated), so its script needn't ask /api/me before drawing (currentUser, ensureFeatures in common.ts)."""
    meta = f'<meta name="viewer" content="{html.escape(username)}" data-features="{html.escape(" ".join(features))}">\n'
    return page.replace(b"</head>", meta.encode() + b"</head>", 1)


def page_header(page: bytes, path: str, username: str, admin: bool = False) -> bytes:
    """The page with its <header> filled in: the tabs, then the page's own part of it, then at the right
    a page opened from ⋮ as a tab, the ⋮ menu and the user's menu, labelled with who is signed in
    (with Admin in it for an admin)."""
    m = _HEADER.search(page)
    if not m:
        return page
    side = next((label for p, label, _ in (*MENU_PAGES, ABOUT) if p == path), "")
    menu = [_header_link(*item, path) for item in MENU_PAGES]
    if path == "/":
        menu.append('<button type="button" id="translate-all" data-feature="translate"'
                    ' title="Queue every story shown that isn\'t in your language for translation">Translate All</button>')
    menu += ["<hr>", _header_link(*ABOUT, path)]
    header = "\n".join([
        "<header>",
        '  <h1><a href="/">Snooooze</a></h1>',
        f'  <nav class="tabs">{"".join(_header_link(*tab, path) for tab in HEADER_TABS)}</nav>',
        m.group(1).decode().strip("\n"),
        *([f'  <nav class="tabs side"><a href="{path}" aria-current="page">{side}</a></nav>'] if side else []),
        f'  <details class="account page-menu{"" if side else " side"}">',
        '    <summary class="btn" title="More" aria-label="More">⋮</summary>',
        '    <div class="menu">', *(f"      {item}" for item in menu), "    </div>",
        "  </details>",
        f'  <details class="account{" current" if path in ("/preferences", "/admin") else ""}">',
        f'    <summary class="btn" title="Account">{html.escape(username)}</summary>',
        '    <div class="menu">',
        f'      {_header_link("/preferences", "Preferences", "", path)}',
        *([f'      {_header_link("/admin", "Admin", "", path)}'] if admin else []),
        '      <form method="post" action="/logout"><button type="submit">Sign out</button></form>',
        "    </div>",
        "  </details>",
        "</header>",
    ])
    return page[:m.start()] + header.encode() + page[m.end():]


def public_about_page() -> bytes:
    """About for someone not signed in (linked from the sign-in pages): no app header or script, which
    need a session; a Sign in link instead, and the version filled in here."""
    body, _, _ = _static_file(UI_PAGES["/about"], "text/html; charset=utf-8")
    body = _HEADER.sub(b'<p class="stat"><a href="/login">Sign in</a></p>', body, count=1)
    body = re.sub(rb'<script[^>]*src="/ui/dist/[^"]+"></script>\n?', b"", body)
    return body.replace(b'<span id="version"></span>', f'<span id="version">{html.escape(app_version())}</span>'.encode())


def _dist_names() -> dict[str, str]:
    """Each page script's content-hashed name in the production build ("index.js" ->
    "index-ABC123.js"), from esbuild's metafile; {} without one (run-dev.sh's plain names)."""
    global _dist_names_cache
    try:
        mtime = os.stat(UI_DIST_META).st_mtime
    except OSError:
        return {}
    if _dist_names_cache[0] != mtime:
        with open(UI_DIST_META, encoding="utf-8") as f:
            outputs = json.load(f)["outputs"]
        names = {os.path.basename(o["entryPoint"]).replace(".ts", ".js"): os.path.basename(path)
                 for path, o in outputs.items() if o.get("entryPoint")}
        _dist_names_cache = (mtime, names)
    return _dist_names_cache[1]


# name in ui/ -> (its mtime and the metafile's, body as served, its ETag, the body gzipped or None)
_static_cache: dict[str, tuple[tuple[float, float], bytes, str, bytes | None]] = {}


def _compressible(content_type: str) -> bool:
    return content_type.startswith(("text/", "application/json"))


def _static_file(name: str, content_type: str) -> tuple[bytes, str, bytes | None]:
    """A file in ui/ as served: a page with its scripts' content-hashed names (see _dist_names),
    its ETag, and the body gzipped once if worth it. Kept until the file or the metafile changes."""
    path = os.path.join(UI_DIR, name)
    try:
        meta_mtime = os.stat(UI_DIST_META).st_mtime
    except OSError:
        meta_mtime = 0.0
    key = (os.stat(path).st_mtime, meta_mtime)
    cached = _static_cache.get(name)
    if cached is None or cached[0] != key:
        with open(path, "rb") as f:
            body = f.read()
        if name.endswith(".html"):
            for plain, hashed in _dist_names().items():
                body = body.replace(f'"/ui/dist/{plain}"'.encode(), f'"/ui/dist/{hashed}"'.encode())
        etag = f'"{hashlib.sha256(body).hexdigest()[:20]}"'
        packed = gzip.compress(body, 9, mtime=0) if _compressible(content_type) and len(body) >= GZIP_MIN_BYTES else None
        cached = _static_cache[name] = (key, body, etag, packed)
    return cached[1], cached[2], cached[3]


def _dist_files() -> set[str]:
    """The compiled page scripts in ui/dist/ (none until tsc has run)."""
    try:
        return {name for name in os.listdir(UI_DIST) if name.endswith(".js")}
    except FileNotFoundError:
        return set()


def live_reload_token() -> str:
    """Changes when the server restarts or a UI file changes; pages poll it under `serve --reload`.
    It looks at the files in ui/ (pages, CSS) and ui/dist/ (scripts), not at ui/src/: a .ts edit
    shows once tsc has compiled it."""
    newest = 0.0
    paths = [os.path.join(UI_DIR, name) for name in os.listdir(UI_DIR)] + [os.path.join(UI_DIST, n) for n in _dist_files()]
    for path in paths:
        try:
            if os.path.isfile(path):
                newest = max(newest, os.stat(path).st_mtime)
        except OSError:
            pass
    return f"{_BOOT_ID}:{newest}"


def _serve_reloading(args: argparse.Namespace) -> int:
    """Run `serve` in a child process and restart it whenever pnit.py or pnitlib/ changes (UI
    files are read on every request, so they need no restart). A server that crashes is
    restarted at the next change. Open pages reload themselves after either (see live_reload_token)."""
    source = os.path.join(HERE, "pnit.py")
    command = [sys.executable, source, "serve", "--host", args.host, "--port", str(args.port), "--no-reload"]
    lib = os.path.join(HERE, "pnitlib")

    def mtime() -> float:
        newest = 0.0
        with contextlib.suppress(OSError):
            for path in [source] + [os.path.join(lib, n) for n in os.listdir(lib) if n.endswith(".py")]:
                with contextlib.suppress(OSError):
                    newest = max(newest, os.stat(path).st_mtime)
        return newest

    env = {**os.environ, LIVE_RELOAD_ENV: "1"}
    child = subprocess.Popen(command, env=env)
    seen = mtime()
    log.info("Reloading when %s or %s changes.", source, lib)
    try:
        while True:
            time.sleep(RELOAD_POLL)
            now = mtime()
            if now == seen:
                continue
            seen = now
            log.info("pnit.py or pnitlib/ changed; restarting the server.")
            if child.poll() is None:
                child.terminate()
                child.wait()
            child = subprocess.Popen(command, env=env)
    finally:
        if child.poll() is None:
            child.terminate()
            child.wait()


class UIServer(ThreadingHTTPServer):
    """The web server. A browser that leaves before its answer arrives (a reload, navigating
    away) isn't an error: no traceback for it."""

    def handle_error(self, request: Any, client_address: Any) -> None:
        if isinstance(sys.exc_info()[1], (BrokenPipeError, ConnectionResetError)):
            return
        super().handle_error(request, client_address)


def cmd_serve(args: argparse.Namespace) -> int:
    if args.reload:
        return _serve_reloading(args)
    base_url = os.environ.get("PNIT_BASE_URL", "").rstrip("/")
    if args.host not in LOOPBACK_HOSTS and not base_url:
        log.error("Refusing to serve on %s without PNIT_BASE_URL (the public URL).", args.host)
        return 2
    connect().close()  # create tables once, before requests race to do it
    server = UIServer((args.host, args.port), UIHandler)
    server.base_url = base_url or f"http://{args.host}:{args.port}"
    server.registration = bool(os.environ.get("SMTP_HOST"))
    server.guest_key = os.environ.get("PNIT_GUEST_KEY", "")
    server.guest_return_url = os.environ.get("PNIT_GUEST_RETURN_URL", "")
    with contextlib.closing(connect()) as conn:
        if gone := delete_expired_guests(conn, int(time.time())):
            log.info("Deleted %d expired guest account(s).", gone)
        build_entity_list(conn)  # in the background: the Entities page's list, ready for its first visitor
    log.info("Guest access %s.", "on, for /login/guest?t=<token signed with PNIT_GUEST_KEY>" if server.guest_key else "off (PNIT_GUEST_KEY unset)")
    log.info("Registration %s.", "on" if server.registration else "off (SMTP_HOST unset); add users with `pnit adduser`")
    log.info("Snooooze UI at http://%s:%s/  (Ctrl-C to stop)", args.host, args.port)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0
