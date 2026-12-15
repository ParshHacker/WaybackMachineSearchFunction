"""pastsearch: ask the past by topic.

A discovery layer over the Wayback Machine, which is keyed by URL and has no
full-text search: a dated topic -> URL map, the archives as the body store, and
a local WARC and full-text store of everything that was ever fetched.

This file must stay import-free: the build reads ``__version__`` from it.
"""

__version__ = "0.1.0"
