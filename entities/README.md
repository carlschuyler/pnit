# Entities

`pnit-entities`, a library the enricher (`../enricher`) and the translator (`../translator`) both depend
on (a uv path dependency): finding the names in a text and resolving each to its Wikidata item. It brings
spaCy and its models, so neither the web app nor its image carries them.

```
entities/
  entities/
    names.py         finding names in text (spaCy's multilingual NER, else capitalised runs)
    resolve.py       the names tables (one SQLite file per language): format, and lookups
    lemmas.py        a name's dictionary form, for languages whose names change form
    translations.py  resolving and placing names; one translation enriched (enrich_translation), and the
                     translator's TranslationEnricher: each translation it keeps, enriched straight away
```

The names tables are built by the enricher (`./pnit enrich --build-names`) into `enricher/names/`
(`PNIT_NAMES_DIR`). A translator on a machine without them keeps translations without their entities;
the enricher finds those later, where one shares the database. Tests are the enricher's
(`enricher/tests`).
