"""The evaluation harness: gold set, code checks, metrics, cassettes, runs and reports.

``pastsearch.eval.gold`` reads a gold folder, ``pastsearch.eval.checks`` holds
the code checks a run is scored with, ``pastsearch.eval.metrics`` the metric
and bootstrap functions, ``pastsearch.eval.cassette`` records and replays model
traffic so a run can be repeated offline, ``pastsearch.eval.run`` writes and
scores runs (and is the ``python -m pastsearch.eval.run`` command), and
``pastsearch.eval.report`` renders scores as Markdown or a public export.
Scoring never makes a network call.

This file imports nothing, so each module is imported by its full name.
"""

__all__: list[str] = []
