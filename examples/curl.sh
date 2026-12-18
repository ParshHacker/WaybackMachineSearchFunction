#!/bin/sh
set -eu
# Calls to a pastsearch server with curl. Start the demo first (pastsearch demo, or
# python -m pastsearch.mock), then run: sh examples/curl.sh
# Every answer is a JSON envelope: ok, data, error, coverage, warnings, request, api, version.
# The demo's pages are invented; a real server answers the same calls with real pointers.

# Is the server up?
curl -s 'http://127.0.0.1:8000/healthz'

# What can this server search, in this caller's mode? (lanes, sources, budgets, tools)
curl -s 'http://127.0.0.1:8000/v1/coverage'

# Pages about rain barrels up to the end of 2004 (GET with query parameters).
curl -s 'http://127.0.0.1:8000/v1/search_past?query=rain+barrels&date_to=2004&limit=5'

# The same with POST and a JSON body.
curl -s -X POST -H 'Content-Type: application/json' \
  -d '{"query": "pinhole cameras", "date_from": "2009", "date_to": "2009", "limit": 5}' \
  'http://127.0.0.1:8000/v1/search_past'

# This install's stored pages by their words (no period, no request to any archive).
curl -s 'http://127.0.0.1:8000/v1/search?query=sourdough&limit=3'

# Stored evidence per year, split by period label.
curl -s 'http://127.0.0.1:8000/v1/timeline?query=sourdough&date_from=2002&date_to=2007'

# A short answer from the period with numbered exact quotes and the coverage statement.
curl -s -X POST -H 'Content-Type: application/json' \
  -d '{"question": "How did people keep a sourdough starter alive?", "date_from": "2003", "date_to": "2006"}' \
  'http://127.0.0.1:8000/v1/answer_past'

# The models of the OpenAI-compatible endpoint, and one answer through it.
curl -s 'http://127.0.0.1:8000/v1/models'
curl -s -X POST -H 'Content-Type: application/json' \
  -d '{"model": "pastsearch-extractive", "messages": [{"role": "user", "content": "How did people keep a sourdough starter alive?"}], "pastsearch": {"date_from": "2003", "date_to": "2006"}}' \
  'http://127.0.0.1:8000/v1/chat/completions'

# The machine-readable description of every route.
curl -s 'http://127.0.0.1:8000/v1/openapi.json'
