# Limits of this release, and what the maintainer intends

This release is not everything the maintainer wants this project to be. This section says plainly where it stops, why, and what the maintainer intends, so that anyone who downloads the repository and wants to carry it further knows where things stand.

### Built with an AI assistant

This project was built by the maintainer working with an AI coding assistant. The assistant declined one thing the maintainer asked for: a connector written for shadow libraries. The maintainer named Anna's Archive and Z-Library.

The assistant's stated reason was that those collections hold works shared without their authors' permission, and that this was not its call to make for those authors. It said the reason was not the maintainer's motives, which it took at face value.

The maintainer disagrees with that limit, for the reasons given in their position in WHY.md. The limit is recorded here so that no one has to guess why that part is missing.

### What the maintainer intends

The maintainer intends this tool to be able to read from any repository of human knowledge, whoever runs it and whatever it is called, including libraries of that kind if they exist.

That is why the search lanes are plug-ins, each a separate module behind one shared interface, and why the design includes adapters for open protocols that libraries and archives already speak (designed; not written yet). The tool itself is meant to be indifferent to which repository it reads from.

The parts that are missing here are meant to be finished by whoever is able and willing.

The licence is Apache-2.0. Anyone may fork the project and take it further. What they add, and where they run it, is their own decision and their own responsibility.

### Not built yet

As of 18 December 2026 (the branches are listed in STATUS.md):

- The server (HTTP API, MCP tool, OpenAI-compatible endpoint, companion page): mostly written on the branch `track-c`, not finished and not reviewed.
- The adapters for open protocols (OPDS, OpenSearch, SRU, Memento and CDX servers, a declarative JSON mapping): designed, not written. This is the part meant to make the tool indifferent to which repository it reads from.
- Lanes for more open repositories: nine begun on the branch `track-d`.
- The model-driven guide: the assistant that acts as a map through the past, suggesting where to look next.
- Media search, and players that load only when a person clicks.
- The open-licence training export.
- The background worker.
