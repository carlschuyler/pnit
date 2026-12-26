"""The pnit enricher: finds the entities in pnit stories and links them to Wikidata, from a
local table of Wikipedia names (see build). A separate program from the web app, so it can run
on another machine: the two share only the database. It uses pnitlib, from the repo (or image)
it sits in, for the database and the parts of enrichment the web app shares."""

import os
import sys

try:
    import pnitlib  # noqa: F401
except ImportError:
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
    import pnitlib  # noqa: F401
