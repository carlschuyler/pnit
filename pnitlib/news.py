"""What's new: announcements of new options, each shown once to every user who signed up before it, and
of Optional Features an admin turned on for one user, shown to them (see /api/me)."""

from __future__ import annotations

import time
from collections.abc import Iterable

from pnitlib.api_shapes import NewsItem
from pnitlib.db import DB
from pnitlib.moods import FEATURES

# (id, title, text), oldest first; ids only grow. A user has seen those up to pnit_users.news_seen
# (migration 035); a new user starts with them all seen. Text for users: no internal names.
NEWS: list[tuple[int, str, str]] = [
    (1, "Translate Stories is out of beta",
     ("Anyone can turn it on in Preferences → Optional Features. Then a story's ⋮ menu can submit it for translation"
      " into your language, show it translated, and tiles show the translations made.")),
    (2, "Watch a mood",
     ("Click 👁 next to a mood, in the filter panel or in Preferences → Moods, and you'll be told when new stories"
      " arrive for it. A mood can now hold entities too: save a search with an entity in it.")),
    (3, "Interactive search",
     "Click ↙ beside the search box to narrow or broaden the stories shown by their entities, sources and languages."),
    (4, "Stories like this one",
     "A story's ⋮ menu can show the stories that share the most with it."),
]
LATEST_NEWS = max(i for i, _, _ in NEWS)


def announce_features(conn: DB, username: str, before: Iterable[str], after: Iterable[str]) -> None:
    """An admin changed the user's Optional Features from before to after: those turned on are announced
    to them (pnit_feature_news, migration 040), those turned off no longer. Doesn't commit."""
    before, after = set(before), set(after)
    conn.executemany("INSERT INTO pnit_feature_news (username, feature, created_at) VALUES (?, ?, ?) ON CONFLICT DO NOTHING",
                     [(username, f, int(time.time())) for f in sorted(after - before)])
    conn.executemany("DELETE FROM pnit_feature_news WHERE username = ? AND feature = ?", [(username, f) for f in sorted(before - after)])


def unseen_news(conn: DB, username: str | None) -> list[NewsItem]:
    """The announcements the user hasn't dismissed yet, oldest first, then the features an admin turned
    on for them, still on (id 0: dismissed with whatever is shown)."""
    row = conn.execute("SELECT news_seen FROM pnit_users WHERE email = ?", (username,)).fetchone() if username else None
    if not row:
        return []
    turned_on = [r["feature"] for r in conn.execute(  # and still on: not if they turned it off since
        "SELECT feature FROM pnit_feature_news n WHERE username = ? AND EXISTS"
        " (SELECT 1 FROM pnit_user_features f WHERE f.username = n.username AND f.feature = n.feature) ORDER BY created_at, feature",
        (username,)) if r["feature"] in FEATURES]
    return ([{"id": i, "title": t, "text": x} for i, t, x in NEWS if i > row["news_seen"]]
            + [{"id": 0, "title": f"{FEATURES[f][0]} is on for you",
                "text": f"{FEATURES[f][1]} An admin turned it on; you can turn it off in Preferences → Optional Features."} for f in turned_on])


def dismiss_news(conn: DB, username: str, upto: int) -> None:
    """The user has seen the announcements up to upto (never back), and the features turned on for them."""
    conn.execute("UPDATE pnit_users SET news_seen = ? WHERE email = ? AND news_seen < ?", (min(upto, LATEST_NEWS), username, upto))
    conn.execute("DELETE FROM pnit_feature_news WHERE username = ?", (username,))
    conn.commit()
