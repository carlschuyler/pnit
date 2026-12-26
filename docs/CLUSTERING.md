# Clustering

How pnit groups stories into clusters. Details and tuning constants are in `pnit.py`
(`build_graph`, `_entity_vectors`).

## Algorithm

```
stories  = the newest stories in view (default 400; up to 2000 for a time window)
text     = title (twice) + whole body, HTML stripped

words    : per language, TF-IDF over the story's words; keep each story's top 10% by TF-IDF
           (PNIT_CLUSTER_WORDS_PERCENT). Words in only one story, or in more than 20% of that
           language's stories, are dropped. Keys are "language:word", so words only match
           within a language.
entities : TF-IDF over the story's Wikidata ids, across all languages

similarity(a, b) = 0.5 × word cosine + 0.5 × entity cosine
                   (a story with only words or only entities uses that part alone)

graph    : link each story to its 4 most similar stories with similarity ≥ 0.18
clusters : label propagation over the links (each story takes its neighbours' heaviest label)
label    : a cluster's three heaviest terms: entity names, or words
```

Without entities (`pnit clusters` without `--entities`), only words are used, from one TF-IDF
across all stories.

## Multiple languages

- Words never match across languages.
- Entities do: "Путин" and "Putin" both resolve to the same Wikidata item (Q7747). Stories in
  different languages link only through shared entities.

## Offline: the enricher (`./pnit enrich`, `enricher/`)

Runs apart from the web app, on any machine with access to the database.

- **Once:** `--build-names` builds the names table, every Wikipedia article title and redirect
  per language with its Wikidata item, from the dumps on dumps.wikimedia.org. A SQLite file per
  language (`enricher/names/`), not the app's database.
- **Per story:**
  - spaCy's multilingual NER model (`xx_ent_wiki_sm`) finds the names; capitalised words where
    it finds none.
  - Each name is looked up locally in the names table, with no network.
  - The Wikidata ids found go into `pnit_story_entities`, and Wikipedia links into
    `pnit_entity_links`.
- Started before a fetch, it takes the new stories as they are stored.

## Online: the web app

- The Clusters page (`/api/graph`) and `pnit clusters` build the graph on each request from the
  stored stories and entities.
- Standard library only: TF-IDF, nearest neighbours and label propagation are plain Python.
  Nothing about clustering is stored.

## Libraries and sources

| Part | What | Where |
|---|---|---|
| NER | spaCy 3.8, model `xx_ent_wiki_sm` (multilingual, CPU) | enricher |
| Entity ids | Wikidata items, via Wikipedia titles and redirects | names table |
| Names table | Wikipedia dumps: `page`, `redirect`, `page_props` | built by the enricher |
| Clustering | Python standard library | web app |
