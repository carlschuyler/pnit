"""Entities in pnit's texts, shared by the enricher and the translator: names found with spaCy's NER
(names), each resolved to its Wikidata item through the names tables (resolve) or its dictionary form
(lemmas), and a translation's found and stored (translations). It uses pnitlib, from the repo (or
image) it sits in, for the database."""

import os
import sys

try:
    import pnitlib  # noqa: F401
except ImportError:
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
    import pnitlib  # noqa: F401
