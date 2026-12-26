"""The pnit translator: translates the stories readers asked for (the translation queue) with Argos
Translate, offline once each language pair's model is downloaded. A separate program from the web
app, so it can run on a machine with the memory for the models: the two share only the database.
It uses pnitlib, from the repo (or image) it sits in, for the database, and entities for each
translation's entities."""

import os
import sys

try:
    import pnitlib  # noqa: F401
except ImportError:
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
    import pnitlib  # noqa: F401
# entities is installed with the translator; run without uv (the tests), it's the repo's entities/entities. (With
# the repo on the path, a bare `import entities` finds the entities/ directory, a namespace package: no __file__.)
try:
    import entities
    if getattr(entities, "__file__", None) is None:
        raise ImportError
except ImportError:
    sys.modules.pop("entities", None)
    sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "entities"))
