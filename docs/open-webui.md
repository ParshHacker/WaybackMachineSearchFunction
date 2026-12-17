# Connecting Open WebUI

Status: **planned.** pastsearch does not serve HTTP or MCP yet, so there is nothing to connect today. This page records how the connection is meant to work once FastMCP serving exists, so that the people building it and the operators waiting for it share one picture. It gives no commands, because the commands do not exist yet.

Open WebUI is a self-hosted chat front end for language models. It is one possible way for a person to ask pastsearch questions in a chat window; the companion web page (also planned) is the other.

## What will be connected

The design (planned) gives pastsearch one server process with two doors a chat front end can use:

- **MCP tools**, served by FastMCP over Streamable HTTP at the path `/mcp`. The planned tools are `search_past`, `search`, `fetch`, `history`, `verify_answer` and `ask_past`, plus `host_as_of` in local mode only. The tool list a client sees depends on the mode of its request.
- **An OpenAI-compatible chat endpoint** at `/v1/chat/completions` with the model name `pastsearch-librarian`, for front ends that talk to models rather than tools. It is meant to be on in local mode and off in shared mode unless the operator turns it on.

Every answer from either door will carry the same envelope as the rest of pastsearch: the data, the coverage statement written by code, and any warnings. A front end should show the coverage line with the answer.

Which door Open WebUI should use, and whether a given Open WebUI version speaks MCP over Streamable HTTP itself or needs a bridge, is to be checked against Open WebUI's own documentation when serving is built. This page will then gain the exact steps.

## Rules that already apply

These rules are built today in pastsearch/mode.py and pastsearch/keys.py, and the server will apply them to every request from a front end:

- **Shared mode is the default.** A front end reaching pastsearch in shared mode gets pointers, metadata and short quotes, never full stored text or playback of stored copies.
- **Local mode needs this machine or the operator's token.** A request counts as local only when it carries no proxy header and either presents the operator's token or, while no access token is configured at all, comes from this machine, addressed to this machine by name and not sent from another site. A front end in a container or on another machine usually reaches pastsearch through a non-loopback address, so it is served in shared mode unless it sends the operator's token.
- **A proxy header makes a request shared.** A request that names a proxy in a header is shared, whatever address the proxy itself uses. A proxy that adds no header (a plain TCP tunnel, or a reverse proxy left at its defaults) cannot be told from the operator, so put a token in place before putting any proxy in front of pastsearch: once a token exists, local mode needs the operator's own token.
- **A public bind needs a token.** The start-up check refuses a bind address other than loopback unless an access token exists.
- **Tokens are secrets.** The operator's token lives in the `PASTSEARCH_TOKEN` environment variable. Put it into the front end's own secret settings, never into a shared configuration file or a chat.
- **Questions stay private.** Usage counts never hold question text or caller addresses.

## What the front end cannot change

Whatever front end is used, code writes the citations, dates, period labels and coverage, and the librarian's answers are checked against their quotes before they are shown (always in shared mode). A front end's own system prompt cannot switch these off. See [the policy prompt](policy-prompt.md) for the instructions the librarian's model receives.
