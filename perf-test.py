#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.10"
# dependencies = ["playwright>=1.40"]
# ///
"""Performance check of a running Snooooze server, to run now and then (not on every change). Standalone: imports
nothing from this repo.

    SMOKE_URL=https://host SMOKE_USER=me SMOKE_PASS=secret uv run perf-test.py [--page '/?mood=…'] [--runs N] [--out FILE] [--headed]

Signs in (as smoke-test.py), then measures:
  - Stories (--page, default /; e.g. a mood's URL copied from the address bar): a cold load (the browser's cache emptied) and --runs cached reloads: when the tiles were drawn and the
    largest paint (ms from navigation), and whether the stories came from the browser's cache (drawn before the
    server's answer).
  - The startup requests (me, moods, sources, languages, labels, and about as the bare round trip): each alone,
    --runs times (median), then all at once: the browser's time and the server's own (Server-Timing total).
Prints a table, appends one JSON line per run to --out (default ~/.local/state/snooooze/perf.jsonl) for trends, and
checks the budgets (--budget-*): one PASS/FAIL line each; exit status 1 if any FAIL.
"""
from __future__ import annotations

import argparse
import json
import os
import statistics
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import sync_playwright

API = ["/api/about", "/api/me", "/api/moods?mood=", "/api/sources", "/api/languages", "/api/labels"]
# Before the page's own script: when #tiles first gets something in it (performance.now(), ms from navigation).
TILES_WATCH = """
new MutationObserver((_, obs) => {
  const tiles = document.getElementById("tiles");
  if (tiles && tiles.children.length) { window.__tilesAt = performance.now(); obs.disconnect(); }
}).observe(document, { childList: true, subtree: true });
"""
READY = "window.__tilesAt !== undefined && !document.body.classList.contains('starting')"
# The load's numbers, read once it is ready (LCP is reported after the fact, so wait for it briefly).
LOAD_NUMBERS = """async () => {
  const lcp = await new Promise((resolve) => {
    new PerformanceObserver((l) => resolve(l.getEntries().at(-1).startTime)).observe({ type: "largest-contentful-paint", buffered: true });
    setTimeout(() => resolve(null), 2000);
  });
  const stories = performance.getEntriesByType("resource").find((e) => new URL(e.name).pathname === "/api/stories");
  return { tiles: window.__tilesAt, lcp, storiesDone: stories ? stories.responseEnd : null };
}"""
# Each path alone (runs times), then all at once: [browser ms, server ms (Server-Timing total)] per request.
API_NUMBERS = """async ([paths, runs]) => {
  const time = async (p) => {
    const t = performance.now();
    const r = await fetch(p, { cache: "no-store" });
    await r.text();
    const m = (r.headers.get("Server-Timing") || "").match(/total;dur=([\\d.]+)/);
    return [performance.now() - t, m ? Number(m[1]) : null];
  };
  const alone = {};
  for (const p of paths) { alone[p] = []; for (let i = 0; i < runs; i++) alone[p].push(await time(p)); }
  const t = performance.now();
  const together = await Promise.all(paths.map(time));
  return { alone, together: Object.fromEntries(paths.map((p, i) => [p, together[i]])), wall: performance.now() - t };
}"""

failures = 0


def report(status: str, name: str, detail: str = "") -> None:
    global failures
    failures += status == "FAIL"
    print(f"{status:4} {name}{f' — {detail}' if detail else ''}", flush=True)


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
    page.goto(f"{base}/login")
    page.wait_for_selector('input[name="email"]')
    page.fill('input[name="email"]', user)
    page.fill('input[name="password"]', password)
    page.click('form[action="/login"] button[type="submit"]')
    page.wait_for_load_state()
    ok = urlparse(page.url).path != "/login"
    report("PASS" if ok else "FAIL", "login", "" if ok else "still on the sign-in page")
    return ok


def load_stories(page, url: str) -> dict:
    """One load of Stories: ms to tiles and largest paint, and whether the browser's cache drew them."""
    page.goto(url)
    page.wait_for_function(READY)
    n = page.evaluate(LOAD_NUMBERS)
    hit = n["storiesDone"] is not None and n["tiles"] < n["storiesDone"]
    return {"tiles": round(n["tiles"]), "lcp": round(n["lcp"]) if n["lcp"] is not None else None, "cache_hit": hit}


def median(xs: list[float]) -> float:
    return round(statistics.median(xs)) if xs else 0


def measure(page, base: str, path: str, runs: int) -> dict:
    page.goto(f"{base}/about")  # a light page to measure the API from
    page.evaluate("() => localStorage.clear()")
    cold = load_stories(page, base + path)
    warm = [load_stories(page, base + path) for _ in range(runs)]
    page.goto(f"{base}/about")
    api = page.evaluate(API_NUMBERS, [API, runs])
    version = page.evaluate("async () => (await (await fetch('/api/about')).json()).version")
    return {
        "version": version,
        "page": path,
        "stories": {"cold": cold, "cached": warm, "cached_tiles_median": median([w["tiles"] for w in warm]),
                    "cached_hits": sum(w["cache_hit"] for w in warm)},
        "api": {p: {"browser_median": median([b for b, _ in api["alone"][p]]),
                    "server_median": median([s for _, s in api["alone"][p] if s is not None])} for p in API},
        "together": {"wall": round(api["wall"]),
                     **{p: {"browser": round(b), "server": round(s) if s is not None else None} for p, (b, s) in api["together"].items()}},
    }


def show(r: dict) -> None:
    s = r["stories"]
    print(f"Version {r['version']}, page {r['page']}")
    print(f"Stories cold: tiles {s['cold']['tiles']} ms, largest paint {s['cold']['lcp']} ms")
    print(f"Stories cached ({len(s['cached'])}): tiles median {s['cached_tiles_median']} ms, "
          f"{s['cached_hits']} of {len(s['cached'])} from the browser's cache")
    print(f"{'request':20} {'alone ms':>9} {'server':>7} {'together':>9} {'server':>7}")
    for p in API:
        a, t = r["api"][p], r["together"][p]
        print(f"{p:20} {a['browser_median']:9} {a['server_median']:7} {t['browser']:9} {t['server'] if t['server'] is not None else '':>7}")
    print(f"{'all at once (wall)':20} {'':9} {'':7} {r['together']['wall']:9}")


def check_budgets(r: dict, a: argparse.Namespace) -> dict:
    s = r["stories"]
    checks = {
        "cold stories tiles": (s["cold"]["tiles"], a.budget_cold),
        "cached stories tiles (median)": (s["cached_tiles_median"], a.budget_cached),
        "startup requests all at once": (r["together"]["wall"], a.budget_together),
        "slowest request's server time (median)": (max(v["server_median"] for v in r["api"].values()), a.budget_server),
    }
    for name, (got, budget) in checks.items():
        report("PASS" if got <= budget else "FAIL", name, f"{got} ms (budget {budget} ms)")
    hits = s["cached_hits"] == len(s["cached"])
    report("PASS" if hits else "FAIL", "cached reloads drawn from the browser's cache", f"{s['cached_hits']} of {len(s['cached'])}")
    return {name: {"ms": got, "budget": budget} for name, (got, budget) in checks.items()}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--url", default=os.environ.get("SMOKE_URL"), help="base URL (env SMOKE_URL)")
    ap.add_argument("--user", default=os.environ.get("SMOKE_USER"), help="username or email (env SMOKE_USER)")
    ap.add_argument("--password", default=os.environ.get("SMOKE_PASS"), help="password (env SMOKE_PASS)")
    ap.add_argument("--page", default="/", help="the Stories URL to load, from the host on, e.g. '/?mood=…' (default /)")
    ap.add_argument("--runs", type=int, default=3, help="cached reloads, and times each request is timed alone (default 3)")
    ap.add_argument("--out", type=Path, default=Path.home() / ".local/state/snooooze/perf.jsonl",
                    help="file each run's results are appended to, a JSON line (default ~/.local/state/snooooze/perf.jsonl)")
    ap.add_argument("--budget-cold", type=int, default=6000, help="ms to Stories' tiles with nothing cached (default 6000)")
    ap.add_argument("--budget-cached", type=int, default=1500, help="ms to Stories' tiles cached, median (default 1500)")
    ap.add_argument("--budget-together", type=int, default=1000, help="ms for all startup requests at once (default 1000)")
    ap.add_argument("--budget-server", type=int, default=300, help="ms of server time for the slowest startup request, median (default 300)")
    ap.add_argument("--timeout", type=float, default=60, help="seconds to wait for each page (default 60)")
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
        page.add_init_script(TILES_WATCH)
        try:
            if not login(page, base, a.user, a.password):
                print("FAILED")
                return 1
            results = measure(page, base, a.page if a.page.startswith("/") else "/" + a.page, a.runs)
        except PlaywrightError as e:
            report("FAIL", "browser", str(e).splitlines()[0])
            print("FAILED")
            return 1
        finally:
            browser.close()
    show(results)
    budgets = check_budgets(results, a)
    record = {"at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "host": urlparse(base).netloc,
              **results, "budgets": budgets, "passed": not failures}
    a.out.parent.mkdir(parents=True, exist_ok=True)
    with a.out.open("a", encoding="utf-8") as f:
        f.write(json.dumps(record) + "\n")
    print(f"Appended to {a.out}")
    print("FAILED" if failures else "ALL PASSED")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
