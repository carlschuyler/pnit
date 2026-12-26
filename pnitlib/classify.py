"""Labels from a story's own text and its translations, whatever its source (origin "enrich" in
pnit_story_labels): `pnit enrich` gives them as it enriches a story, and to stories enriched before or
translated since (classify_backlog; storing a translation queues its story again). Best effort: weighted
words in the text's language and English, the title's counting double."""

from __future__ import annotations

import re
import time
from collections.abc import Callable, Iterable, Sequence

from pnitlib.content import summarize
from pnitlib.db import DB, Row

# Which classification a story has had (pnit_enriched.classified, migration 037): raise it when the words
# or the rule change, and the next `pnit enrich` classifies every story again.
CLASSIFY_VERSION = 1
FOOD_LABEL = "food"
FOOD_THRESHOLD = 4  # a story is about food at this score or more
# Per language: words that say food strongly (2 points each) and those that only hint at it (1). Matched
# lowercased, as whole words, except in languages written without spaces (substrings: see _SUBSTRING).
FOOD_WORDS: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    "en": (("recipe", "recipes", "chef", "chefs", "restaurant", "restaurants", "cuisine", "culinary", "ingredients",
            "baking", "bakery", "dessert", "desserts", "cookbook", "foodie", "michelin"),
           ("food", "foods", "cooking", "cook", "dish", "dishes", "meal", "meals", "dinner", "lunch", "breakfast",
            "kitchen", "flavor", "flavour", "delicious", "tasting", "cheese", "bread", "pasta", "soup", "salad",
            "vegan", "vegetarian", "snack", "chocolate", "wine", "barbecue", "grill", "menu", "bake")),
    "es": (("receta", "recetas", "chef", "restaurante", "restaurantes", "gastronomía", "gastronómico", "ingredientes",
            "postre", "postres", "repostería"),
           ("cocina", "cocinar", "comida", "plato", "platos", "cena", "almuerzo", "desayuno", "sabor", "delicioso",
            "queso", "pan", "sopa", "ensalada", "vino", "menú")),
    "fr": (("recette", "recettes", "chef", "restaurant", "restaurants", "gastronomie", "gastronomique", "ingrédients",
            "dessert", "desserts", "pâtisserie", "boulangerie"),
           ("cuisine", "cuisiner", "plat", "plats", "repas", "dîner", "déjeuner", "saveur", "délicieux", "fromage",
            "pain", "soupe", "salade", "vin", "menu")),
    "de": (("rezept", "rezepte", "koch", "köchin", "restaurant", "restaurants", "gastronomie", "zutaten", "backen",
            "dessert", "konditorei", "sternekoch"),
           ("küche", "kochen", "essen", "gericht", "gerichte", "mahlzeit", "abendessen", "frühstück", "geschmack",
            "lecker", "käse", "brot", "suppe", "salat", "wein", "speisekarte")),
    "pt": (("receita", "receitas", "chef", "restaurante", "restaurantes", "gastronomia", "gastronômico", "ingredientes",
            "sobremesa", "sobremesas", "confeitaria"),
           ("cozinha", "cozinhar", "comida", "prato", "pratos", "jantar", "almoço", "sabor", "delicioso", "queijo",
            "pão", "sopa", "salada", "vinho", "cardápio")),
    "it": (("ricetta", "ricette", "chef", "ristorante", "ristoranti", "gastronomia", "ingredienti", "dolci",
            "pasticceria"),
           ("cucina", "cucinare", "piatto", "piatti", "cena", "pranzo", "colazione", "sapore", "delizioso", "formaggio",
            "pane", "zuppa", "insalata", "vino", "pasta")),
    "ru": (("рецепт", "рецепты", "шеф-повар", "ресторан", "ресторана", "рестораны", "гастрономия", "ингредиенты",
            "десерт", "десерты", "выпечка"),
           ("кухня", "кухни", "готовить", "еда", "блюдо", "блюда", "ужин", "обед", "завтрак", "вкус", "вкусно",
            "сыр", "хлеб", "суп", "салат", "вино", "меню")),
    "uk": (("рецепт", "рецепти", "шеф-кухар", "ресторан", "ресторану", "ресторани", "гастрономія", "інгредієнти",
            "десерт", "десерти", "випічка"),
           ("кухня", "кухні", "готувати", "їжа", "страва", "страви", "вечеря", "обід", "сніданок", "смак", "смачно",
            "сир", "хліб", "суп", "салат", "вино", "меню")),
    "id": (("resep", "kuliner", "koki", "restoran", "hidangan", "makanan khas"), ("masakan", "makanan", "memasak", "menu", "rasa")),
    "ms": (("resipi", "kulinari", "cef", "restoran", "hidangan"), ("masakan", "makanan", "memasak", "menu", "rasa")),
    "ja": (("レシピ", "料理人", "シェフ", "レストラン", "グルメ", "食材", "スイーツ", "和食"), ("料理", "食べ", "味", "メニュー", "ランチ")),
    "ko": (("레시피", "셰프", "레스토랑", "맛집", "식재료", "디저트", "요리사"), ("요리", "음식", "메뉴", "맛", "먹방")),
    "zh": (("食谱", "菜谱", "烹饪", "厨师", "餐厅", "美食", "食材", "甜点"), ("菜", "吃", "味道", "菜单", "料理")),
    "hi": (("रेसिपी", "व्यंजन", "शेफ", "रेस्टोरेंट", "रेस्तरां", "पकवान"), ("खाना", "रसोई", "भोजन", "स्वाद", "मिठाई")),
}
# Written without spaces between words (or with marks a word boundary splits): matched as substrings.
_SUBSTRING = {"ja", "ko", "zh", "hi"}


def _matcher(language: str) -> tuple[re.Pattern[str] | None, re.Pattern[str] | None]:
    strong, weak = FOOD_WORDS[language]
    def pattern(words: Sequence[str]) -> re.Pattern[str] | None:
        alts = "|".join(re.escape(w) for w in sorted(words, key=len, reverse=True))
        return re.compile(alts if language in _SUBSTRING else rf"(?<!\w)(?:{alts})(?!\w)") if words else None
    return pattern(strong), pattern(weak)


_MATCHERS = {lang: _matcher(lang) for lang in FOOD_WORDS}


def _score(text: str, language: str) -> int:
    """Food words in text: 2 per strong one, 1 per weak one, in language and in English."""
    score, text = 0, text.lower()
    for lang in dict.fromkeys((language, "en")):
        strong, weak = _MATCHERS.get(lang, (None, None))
        score += 2 * len(strong.findall(text)) if strong else 0
        score += len(weak.findall(text)) if weak else 0
    return score


def is_food(title: str, body: str, language: str) -> bool:
    """Whether a story is about food: its title's food words count double, its body's (summarized,
    markup gone) once; FOOD_THRESHOLD or more is food."""
    lang = (language or "en").split("-")[0].lower()
    return 2 * _score(title or "", lang) + _score(summarize(body or "", 4000), lang) >= FOOD_THRESHOLD


def label_stories(conn: DB, rows: Iterable[Row]) -> int:
    """Give these stories (id, title, body, language) the labels classification finds in them or in any of
    their translations, taking back those it no longer does, and record them classified at CLASSIFY_VERSION.
    Doesn't commit. Returns how many are food."""
    rows = list(rows)
    ids = [r["id"] for r in rows]
    translated: dict[str, list[Row]] = {}
    for i in range(0, len(ids), 500):
        chunk = ids[i:i + 500]
        for t in conn.execute(f"SELECT story, language, title, body FROM pnit_translations WHERE story IN ({', '.join('?' * len(chunk))})", chunk):
            translated.setdefault(t["story"], []).append(t)
    food = [r["id"] for r in rows if is_food(r["title"], r["body"], r["language"])
            or any(is_food(t["title"], t["body"], t["language"]) for t in translated.get(r["id"], []))]
    for i in range(0, len(ids), 500):
        chunk = ids[i:i + 500]
        marks = ", ".join("?" * len(chunk))
        conn.execute(f"DELETE FROM pnit_story_labels WHERE origin = 'enrich' AND story IN ({marks})", chunk)
        # classified_at: when, so sync copies the labels of a story labelled again (see commands/sync.py)
        conn.execute(f"UPDATE pnit_enriched SET classified = ?, classified_at = ? WHERE story IN ({marks})",
                     [CLASSIFY_VERSION, int(time.time()), *chunk])
    conn.executemany("INSERT INTO pnit_story_labels (story, label, origin) VALUES (?, ?, 'enrich') ON CONFLICT DO NOTHING",
                     [(i, FOOD_LABEL) for i in food])
    return len(food)


def classify_backlog(conn: DB, batch: int = 1000, progress: Callable[[int], None] | None = None) -> tuple[int, int]:
    """Classify the stories enriched before CLASSIFY_VERSION (or before classification), a batch at a time,
    committing each, and telling progress the stories done so far. Returns (stories classified, of them food)."""
    done = food = 0
    while rows := conn.execute(
            "SELECT d.id, d.title, d.body, d.language FROM pnit_documents d JOIN pnit_enriched e ON e.story = d.id"
            " WHERE e.classified < ? LIMIT ?", (CLASSIFY_VERSION, batch)).fetchall():
        food += label_stories(conn, rows)
        conn.commit()
        done += len(rows)
        if progress:
            progress(done)
    return done, food
