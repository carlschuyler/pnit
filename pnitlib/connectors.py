"""API connectors (keyed JSON) -> Document.

Each connector is a function(api_key) -> list[Document]. They are gated on an env var holding
the key; connectors with no key are skipped in `fetch`."""

from __future__ import annotations

import functools
import json
import os
import urllib.parse
import urllib.request
from collections.abc import Callable

from pnitlib.config import USER_AGENT
from pnitlib.feeds import _normalize_date, fetch_json
from pnitlib.model import Document

GUARDIAN_ENDPOINT = "https://content.guardianapis.com/search"
NYT_ENDPOINT = "https://api.nytimes.com/svc/topstories/v2/home.json"
NYT_SEARCH_ENDPOINT = "https://api.nytimes.com/svc/search/v2/articlesearch.json"
# Runs the actor and returns its dataset items in one call; Apify waits up to 300s for the run.
APIFY_NEWS_ENDPOINT = "https://api.apify.com/v2/acts/timgreen~fast-news-scraper/run-sync-get-dataset-items"
APIFY_NEWS_ITEMS = 50  # per site per fetch; Apify bills by usage


def fetch_guardian(api_key: str, page_size: int = 50) -> list[Document]:
    params = {
        "api-key": api_key,
        "order-by": "newest",
        "page-size": str(page_size),
        "show-fields": "bodyText,byline,thumbnail",
        "show-tags": "keyword",
    }
    url = GUARDIAN_ENDPOINT + "?" + urllib.parse.urlencode(params)
    payload = fetch_json(url)
    results = payload.get("response", {}).get("results", [])
    docs: list[Document] = []
    for r in results:
        fields = r.get("fields", {}) or {}
        tags = [t.get("webTitle", "") for t in r.get("tags", []) if t.get("webTitle")]
        section = r.get("sectionName", "")
        if section:
            tags = [section] + tags
        url_ = r.get("webUrl", "")
        docs.append(
            Document(
                id=url_ or r.get("id", ""),
                source="The Guardian",
                source_type="guardian",
                language="en",
                site="https://www.theguardian.com",
                title=r.get("webTitle", ""),
                body=fields.get("bodyText", ""),
                author=fields.get("byline", ""),
                published_at=_normalize_date(r.get("webPublicationDate", "")),
                canonical_url=url_,
                tags=tags,
                raw_payload=json.dumps(r, ensure_ascii=False),
            )
        )
    return docs


def fetch_nyt(api_key: str) -> list[Document]:
    url = NYT_ENDPOINT + "?" + urllib.parse.urlencode({"api-key": api_key})
    payload = fetch_json(url)
    results = payload.get("results", [])
    docs: list[Document] = []
    for r in results:
        author = r.get("byline", "")
        author = author.removeprefix("By ")
        tags = list(r.get("des_facet", []) or [])
        section = r.get("section", "")
        if section:
            tags = [section] + tags
        url_ = r.get("url", "")
        docs.append(
            Document(
                id=url_,
                source="The New York Times",
                source_type="nyt",
                language="en",
                site="https://www.nytimes.com",
                title=r.get("title", ""),
                body=r.get("abstract", ""),
                author=author,
                published_at=_normalize_date(r.get("published_date", "")),
                canonical_url=url_,
                tags=tags,
                raw_payload=json.dumps(r, ensure_ascii=False),
            )
        )
    return docs


def fetch_nyt_search(api_key: str) -> list[Document]:
    # Optional query via NYT_SEARCH_QUERY; without it, just newest articles.
    params = {"api-key": api_key, "sort": "newest"}
    query = os.environ.get("NYT_SEARCH_QUERY", "").strip()
    if query:
        params["q"] = query
    url = NYT_SEARCH_ENDPOINT + "?" + urllib.parse.urlencode(params)
    payload = fetch_json(url)
    results = payload.get("response", {}).get("docs", [])
    docs: list[Document] = []
    for r in results:
        author = (r.get("byline", {}) or {}).get("original", "") or ""
        author = author.removeprefix("By ")
        tags = [k.get("value", "") for k in r.get("keywords", []) if k.get("value")]
        section = r.get("section_name", "")
        if section:
            tags = [section] + tags
        url_ = r.get("web_url", "")
        headline = (r.get("headline", {}) or {}).get("main", "")
        body = r.get("abstract") or r.get("lead_paragraph") or r.get("snippet") or ""
        docs.append(
            Document(
                id=url_ or r.get("_id", ""),
                source="The New York Times",
                source_type="nyt-search",
                language="en",
                site="https://www.nytimes.com",
                title=headline,
                body=body,
                author=author,
                published_at=_normalize_date(r.get("pub_date", "")),
                canonical_url=url_,
                tags=tags,
                raw_payload=json.dumps(r, ensure_ascii=False),
            )
        )
    return docs


def fetch_apify_news(api_key: str, site: str, source: str, home: str, search: bool = True) -> list[Document]:
    """Newest articles on one site, scraped by an Apify actor: search results for
    APIFY_NEWS_QUERY, or everything for a site that allows no search term (search=False)."""
    body = {
        "site": site,
        "query": (os.environ.get("APIFY_NEWS_QUERY", "").strip() or "news") if search else "",
        "sort": "date",
        "maxItems": APIFY_NEWS_ITEMS,
        "proxy": {"useApifyProxy": True},
    }
    req = urllib.request.Request(
        APIFY_NEWS_ENDPOINT,
        data=json.dumps(body).encode("utf-8"),
        headers={"User-Agent": USER_AGENT, "Content-Type": "application/json", "Authorization": f"Bearer {api_key}"},
    )
    with urllib.request.urlopen(req, timeout=330) as resp:
        items = json.loads(resp.read().decode("utf-8"))
    docs: list[Document] = []
    for r in items:
        url_ = r.get("url") or ""
        if not url_:
            continue
        docs.append(
            Document(
                id=url_,
                source=source,
                source_type="apify",
                language="en",
                site=home,
                title=r.get("title") or "",
                body=r.get("description") or "",
                author=r.get("author") or "",
                published_at=_normalize_date(r.get("published") or r.get("updated") or ""),
                canonical_url=url_,
                tags=[t for t in r.get("tags") or [] if t],
                raw_payload=json.dumps(r, ensure_ascii=False),
            )
        )
    return docs


# Source name of each API connector's stories, where it differs from the connector's name.
API_CONNECTOR_SOURCES = {
    "The New York Times (top stories)": "The New York Times",
    "The New York Times (search)": "The New York Times",
}


def connector_source(name: str) -> str:
    return API_CONNECTOR_SOURCES.get(name, name)


# Country each API connector's source covers (see Feed.country).
API_CONNECTOR_COUNTRIES = {
    "The Guardian": "GB",
    "The New York Times (top stories)": "US",
    "The New York Times (search)": "US",
    "Reuters": "GB",
    "AP News": "US",
    "Wired": "US",
    "The Times of India": "IN",
}


# name -> (env var holding the key, fetch function)
API_CONNECTORS: dict[str, tuple[str, Callable[[str], list[Document]]]] = {
    "The Guardian": ("GUARDIAN_API_KEY", fetch_guardian),
    "The New York Times (top stories)": ("NYT_API_KEY", fetch_nyt),
    "The New York Times (search)": ("NYT_API_KEY", fetch_nyt_search),
    "Reuters": ("APIFY_API_TOKEN", functools.partial(fetch_apify_news, site="reuters.com", source="Reuters", home="https://www.reuters.com")),
    "AP News": ("APIFY_API_TOKEN", functools.partial(fetch_apify_news, site="apnews.com", source="AP News", home="https://apnews.com")),
    "Wired": ("APIFY_API_TOKEN", functools.partial(fetch_apify_news, site="wired.com", source="Wired", home="https://www.wired.com", search=False)),
    "The Times of India": (
        "APIFY_API_TOKEN",
        functools.partial(fetch_apify_news, site="indiatimes.com", source="The Times of India", home="https://timesofindia.indiatimes.com"),
    ),
}
