# Contributing to pastsearch

Thank you for helping. pastsearch points people and AI systems at the web's past, mostly through the Internet Archive, so a careless change can cost a public service real load or put someone's words where they do not belong. The rules below keep that from happening. A change that breaks one is not merged, however useful it is otherwise.

## Set up

Follow "Install" in [README.md](README.md): Python 3.12 or newer, a virtual environment, and `pip install -e ".[dev]"`. Then check that the suite passes before you change anything:

```
python -m pytest -q
python -m ruff check .
python -m ruff format --check .
```

## Tests

- **Offline.** No test makes a network request. Use `httpx.MockTransport` or an injected callable in place of a server. Give each new module a "no socket" test: replace `socket.socket` with a class whose constructor raises, run the module's main entry point on fixture data, and check that it still succeeds.
- **No archive requests, ever, from a test.** Never send a request to web.archive.org, archive.org, index.commoncrawl.org, arquivo.pt or hn.algolia.com. Building a string that names one of these hosts (a replay link, a link-out) is fine; sending a request to it is not.
- **Invented data.** Fixtures use addresses on example.com, example.org and example.net, and invented text. Never commit a real person's page, name, address or account.
- **Deterministic.** Time comes from an injected clock (`tests.helpers.FakeClock`), never from the wall clock, and nothing really sleeps. The same inputs give the same outputs, byte for byte where a file is written.
- **Able to fail.** Each test checks something a wrong implementation would get wrong. A test that passes against an empty function is not a test.
- **Small fixtures.** Commit only small text fixtures. Build binary ones (WARC, gzip, Parquet, GIF) inside the test, in a temporary folder.

## Code

- **Python 3.12 syntax.** The package supports Python 3.12 and newer. A test parses every file with the 3.12 grammar, so newer syntax fails the suite. Use portable paths (`pathlib.Path`, and POSIX form for paths written into files).
- **ruff.** `ruff check .` and `ruff format --check .` must be clean. The settings are in pyproject.toml: line length 100, rules E, F, I, UP and B.
- **Type hints and contract docstrings** on everything public. A docstring says what the function takes, what it returns, what it raises and what it must never do.
- **Bad input raises ValueError** (or a subclass of it), with a message that never echoes a secret, a prompt, a page body or a full URL with its query.
- **Importing a module has no side effects:** no file, network or environment access and no logging set-up at import time.
- **Remote requests go through `Net`** in pastsearch/net.py, which holds the manners toward the Internet Archive described in the README. A model endpoint is not an archive and uses its own client, which never touches archive traffic.
- **Secrets stay in the environment.** No key, token or password goes into a setting, a file in the repository, a log line or an error message.

## Dependencies

No new third-party dependency without a recorded decision. Propose it in an issue or pull request with the reason, and if it is accepted the decision is written into DECISIONS.md before the dependency goes into pyproject.toml. Heavy optional libraries (for example transformers and torch for the entailment checker) are imported lazily inside the function that needs them, never at module import, and every test passes without them.

## Data and licences

- Every row of evidence names its source and that source's licence from pastsearch/data/sources.json. A source whose terms are unknown is treated as not redistributable.
- Page text is never exported or published. Exports carry pointers: address, dates, labels and counts.
- Every new path that ingests, serves or exports rows must check the exclusion ledger (pastsearch/ledger.py).

## Writing

Documents, docstrings and messages are plain prose: short sentences, no marketing words, and no em dashes or en dashes (a test checks the documents). Describe only what exists in the repository, and mark anything else as being built or planned. Never put a personal name, a postal address or a machine name in the code or the documents: the person running an install is "the operator".

## Pull requests

Keep a pull request to one change. Say what it does, which tests cover it, and any decision it records. Run the three commands under "Set up" before you open it.
