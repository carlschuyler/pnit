#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.10"
# dependencies = ["playwright>=1.40"]
# ///
"""Browser smoke test for a running Snooooze server. Standalone: imports nothing from this repo.

    SMOKE_URL=https://host SMOKE_USER=me SMOKE_PASS=secret uv run smoke-test.py [--min-stories N] [--headed]

Signs in, opens every visible header tab and checks it rendered, and every other page and subtab
(⋮ menu, Preferences, Admin, Entities' views, fetch progress, Feed Info; see PAGES), then shows every story (no mood:
all sources, all languages), 500 of them, and checks there are at least --min-stories and the newest
is at most --max-age-hours old. Then checks Entities lists some in the stories shown (its default
view), and if not, whether there are any at all (none in the shown stories: the newest stories aren't
enriched yet). One PASS/FAIL/SKIP line per check; exit status 1 if any FAIL.
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
from datetime import datetime, timezone
from urllib.parse import parse_qs, quote, urlparse

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import sync_playwright

# Tab path -> JS expression that is true once the page has rendered its data.
READY = {
    "/": "document.querySelector('#tiles > article, #tiles > p.empty') !== null",
    "/clusters": "document.querySelector('#stat').textContent.trim() !== ''",
    "/entities": "document.querySelector('#entities > tr') !== null",
    "/sources": "document.querySelector('#source-count').textContent.trim() !== ''",
    "/article-stats": "(t => t !== '' && !t.startsWith(\"Couldn't\"))(document.querySelector('#summary').textContent.trim())",
    "/about": "document.querySelector('#version').textContent.trim() !== ''",
}
IGNORED_API = ("/api/dev/reload",)  # 404 outside dev mode, by design
# Every other page and subtab: (name, path, JS true once rendered, a selector that must be shown or it's
# SKIPped: a feature off). {source}: the first source's name. Admin's are SKIPped for a user who isn't one.
VIEW_COUNT = "document.querySelector('#view-count').textContent.trim() !== ''"
PAGES = [
    ("⋮ Article stats", "/article-stats", READY["/article-stats"], None),
    ("⋮ About", "/about", READY["/about"], None),
    ("Preferences > Moods", "/preferences#rules", "document.querySelector('#rule-list .mood-row') !== null", None),
    ("Preferences > Personal Sources", "/preferences#feeds",
     "!document.querySelector('#panel-feeds').hidden && document.querySelector('#feed-list').children.length > 0", None),
    ("Preferences > Optional Features", "/preferences#features",
     "!document.querySelector('#panel-features').hidden && document.querySelector('#features-list').children.length > 0", None),
    ("Admin > Users", "/admin#users", "document.querySelector('#users tbody tr') !== null", None),
    ("Admin > Public moods", "/admin#moods", "document.querySelector('#panel-moods #rule-list .mood-row') !== null", None),
    ("Admin > Fetch", "/admin#fetch", "/\\(\\d+\\)/.test(document.querySelector('#fetch-now').textContent)", None),
    ("Admin > Data stats", "/admin#stats", "!document.querySelector('#results').hidden", None),
    ("Entities > Relationships", "/entities?entity-view=relationships", VIEW_COUNT, None),
    ("Entities > Coverage", "/entities?entity-view=coverage", VIEW_COUNT, '#views button[data-view="coverage"]'),
    ("Entities > Distribution", "/entities?entity-view=distribution", VIEW_COUNT, '#views button[data-view="distribution"]'),
    ("Fetch progress", "/fetch", "document.querySelector('#summary').textContent.trim() !== ''", None),
    ("Feed info", "/feed-info?source={source}", "document.querySelector('#feed-facts').children.length > 0", None),
]

failures = 0


def report(status: str, name: str, detail: str = "") -> None:
    global failures
    failures += status == "FAIL"
    print(f"{status:4} {name}{f' — {detail}' if detail else ''}", flush=True)


def parse_ts(value: str) -> datetime | None:
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def launch(p, headed: bool):
    try:
        return p.chromium.launch(headless=not headed)
    except PlaywrightError as e:
        if "Executable doesn't exist" not in str(e):
            raise
        print("Installing Playwright's Chromium (first run)…", file=sys.stderr)
        subprocess.run([sys.executable, "-m", "playwright", "install", "chromium"], check=True)
        return p.chromium.launch(headless=not headed)


def login(page, base: str, user: str, password: str) -> bool:
    try:
        page.goto(f"{base}/login")
        page.wait_for_selector('input[name="email"]')
    except PlaywrightError as e:
        got = f"{page.url} (page title {page.title()!r})" if page.url != "about:blank" else str(e).splitlines()[0]
        report("FAIL", "login", f"no sign-in form at {base}/login: {got}")
        return False
    page.fill('input[name="email"]', user)
    page.fill('input[name="password"]', password)
    page.click('form[action="/login"] button[type="submit"]')
    page.wait_for_load_state()
    ok = urlparse(page.url).path != "/login"
    report("PASS" if ok else "FAIL", "login", "" if ok else "still on the sign-in page")
    return ok


def watching_errors(page, check) -> None:
    """Run check(errors) with the page's script errors and failed API calls collected in errors."""
    errors: list[str] = []

    def on_error(e) -> None:
        errors.append(f"script error: {e}")

    def on_resp(r) -> None:
        path = urlparse(r.url).path
        if path.startswith("/api/") and r.status >= 400 and path not in IGNORED_API:
            errors.append(f"{r.status} {path}")

    page.on("pageerror", on_error)
    page.on("response", on_resp)
    try:
        check(errors)
    finally:
        page.remove_listener("pageerror", on_error)
        page.remove_listener("response", on_resp)


def check_tabs(page, base: str) -> None:
    page.goto(f"{base}/")
    tabs = page.eval_on_selector_all(
        "header nav.tabs a",
        "as => as.map(a => ({path: new URL(a.href).pathname, name: a.textContent.trim(),"
        " hidden: a.hidden || getComputedStyle(a).display === 'none'}))")
    watching_errors(page, lambda errors: [check_tab(page, base, tab, errors) for tab in tabs])


def check_pages(page, base: str) -> None:
    sources = page.evaluate("fetch('/api/sources').then(r => r.json())")
    first = sources[0]["source"] if sources else ""
    watching_errors(page, lambda errors: [check_page(page, base, *p, first, errors) for p in PAGES])


def check_page(page, base: str, name: str, path: str, ready: str, shown: str | None, source: str, errors: list[str]) -> None:
    errors.clear()
    if "{source}" in path:
        if not source:
            report("SKIP", name, "no sources")
            return
        path = path.replace("{source}", quote(source))
    page.goto("about:blank")  # a fresh load, also between a page's subtabs
    resp = page.goto(f"{base}{path}")
    status = resp.status if resp else 0
    if path.startswith("/admin") and status == 403:
        report("SKIP", name, "admins only")
        return
    if status != 200:
        report("FAIL", name, f"HTTP {status}")
        return
    if shown and not page.locator(shown).is_visible():
        report("SKIP", name, "hidden (feature off for this user)")
        return
    try:
        page.wait_for_function(ready)
        page.wait_for_load_state("networkidle")
    except PlaywrightError:
        errors.append("content did not render")
    report("FAIL" if errors else "PASS", name, "; ".join(errors))


def check_tab(page, base: str, tab: dict, errors: list[str]) -> None:
    name = f"tab {tab['name']} ({tab['path']})"
    if tab["hidden"]:
        report("SKIP", name, "hidden (feature off for this user)")
        return
    errors.clear()
    resp = page.goto(f"{base}{tab['path']}")
    status = resp.status if resp else 0
    if tab["path"] == "/stats" and status == 403:
        report("SKIP", name, "admins only")
        return
    if status != 200:
        report("FAIL", name, f"HTTP {status}")
        return
    if urlparse(page.url).path == "/login":
        report("FAIL", name, "redirected to sign-in")
        return
    ready = READY.get(tab["path"])
    if ready:
        try:
            page.wait_for_function(ready)
        except PlaywrightError:
            errors.append("content did not render")
    else:
        page.wait_for_load_state("networkidle")
    report("FAIL" if errors else "PASS", name, "; ".join(errors))


def is_all_stories(resp, limit: str) -> bool:
    u = urlparse(resp.url)
    if u.path != "/api/stories":
        return False
    q = parse_qs(u.query, keep_blank_values=True)
    return (q.get("limit") == [limit] and "mood" in q
            and not any(k in q for k in ("clause", "alt", "q", "entity")) and q.get("liked", [""]) == [""])


def check_search(page, base: str, min_stories: int, max_age_hours: float) -> None:
    limit = "500"
    page.goto(f"{base}/")
    page.wait_for_function(READY["/"])
    page.click("#filter-toggle")
    with page.expect_response(lambda r: urlparse(r.url).path == "/api/stories" and f"limit={limit}" in r.url):
        page.select_option("#shown", limit)
    # "Every story (no mood)" in the mood picker = no source or language restriction. The picker is
    # absent when the search is several moods or an unsaved one; ?mood= is the same search by URL.
    pick = page.locator('#mood select[aria-label="Mood"]')
    with page.expect_response(lambda r: is_all_stories(r, limit)) as got:
        if pick.count():
            pick.select_option("*")
        else:
            page.goto(f"{base}/?mood=&shown={limit}")
    stories = got.value.json()
    try:
        page.wait_for_function("n => document.querySelectorAll('#tiles > article').length === n", arg=len(stories))
        shown = len(stories)
    except PlaywrightError:
        shown = page.locator("#tiles > article").count()
    report("PASS" if len(stories) >= min_stories and shown == len(stories) else "FAIL",
           "search: all sources and languages",
           f"{len(stories)} stories returned, {shown} shown (need ≥ {min_stories})")

    if max_age_hours <= 0:
        report("SKIP", "search: newest story recent", "not checked (--max-age-hours 0)")
        return
    stamps = [t for t in (parse_ts(s.get("published_at") or "") for s in stories) if t]
    if not stamps:
        report("FAIL", "search: newest story recent", "no story has a timestamp")
        return
    newest = max(stamps)
    age = (datetime.now(timezone.utc) - newest).total_seconds() / 3600
    report("PASS" if age <= max_age_hours else "FAIL", "search: newest story recent",
           f"newest {newest.isoformat()}, {age:.1f} h old (limit {max_age_hours:g} h)")


# Rows of the Entities list that are entities, not the "No matching entities." line (one cell across).
ENTITY_ROWS = "rows => rows.filter(r => !r.querySelector('td[colspan]')).length"


def entity_rows(page) -> tuple[int, str]:
    """Once the Entities list has rendered: its entity rows, and the count line above it."""
    page.wait_for_function(READY["/entities"])
    page.wait_for_load_state("networkidle")
    return page.eval_on_selector_all("#entities > tr", ENTITY_ROWS), page.inner_text("#view-count").strip()


def check_entities(page, base: str) -> None:
    page.goto(f"{base}/entities")
    if page.locator('#views button[data-view="list"]').count():
        page.click('#views button[data-view="list"]')
    rows, count = entity_rows(page)
    if rows:
        report("PASS", "entities: in the shown stories", count)
        return
    page.goto(f"{base}/entities?entity-scope=all")  # Show: All
    every, every_count = entity_rows(page)
    report("FAIL", "entities: in the shown stories", f"{count}; " + (
        f"with Show: All, {every_count}: the newest stories aren't enriched yet" if every else "and none at all with Show: All"))


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--url", default=os.environ.get("SMOKE_URL"), help="base URL (env SMOKE_URL)")
    ap.add_argument("--user", default=os.environ.get("SMOKE_USER"), help="username or email (env SMOKE_USER)")
    ap.add_argument("--password", default=os.environ.get("SMOKE_PASS"), help="password (env SMOKE_PASS)")
    ap.add_argument("--min-stories", type=int, default=int(os.environ.get("SMOKE_MIN_STORIES", "100")),
                    help="stories the search must return (env SMOKE_MIN_STORIES, default 100)")
    ap.add_argument("--max-age-hours", type=float, default=20, help="newest story at most this old (default 20; 0: not checked)")
    ap.add_argument("--timeout", type=float, default=30, help="seconds to wait for each page (default 30)")
    ap.add_argument("--headed", action="store_true", help="show the browser")
    a = ap.parse_args()
    missing = [n for n, v in (("SMOKE_URL", a.url), ("SMOKE_USER", a.user), ("SMOKE_PASS", a.password)) if not v]
    if missing:
        ap.error(f"set {', '.join(missing)} (or pass the matching options)")
    base = a.url.rstrip("/")

    with sync_playwright() as p:
        browser = launch(p, a.headed)
        page = browser.new_page()
        page.set_default_timeout(a.timeout * 1000)
        page.on("dialog", lambda d: d.dismiss())
        try:
            if login(page, base, a.user, a.password):
                for check in (lambda: check_tabs(page, base), lambda: check_pages(page, base),
                              lambda: check_search(page, base, a.min_stories, a.max_age_hours),
                              lambda: check_entities(page, base)):
                    try:
                        check()
                    except PlaywrightError as e:
                        report("FAIL", "browser", str(e).splitlines()[0])
        finally:
            browser.close()
    print("FAILED" if failures else "ALL PASSED")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
