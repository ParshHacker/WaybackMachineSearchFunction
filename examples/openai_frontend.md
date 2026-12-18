# Using pastsearch from a local model front end

Many chat front ends that run on the operator's own computer can talk to any server that
speaks the OpenAI chat completions protocol. pastsearch has such an endpoint, so it can sit in
such a front end's model list next to the operator's own models.

## Settings

| Setting in the front end | Value |
|---|---|
| Base URL (sometimes "API base" or "OpenAI-compatible URL") | `http://127.0.0.1:8000/v1` |
| Model | `pastsearch-extractive` |
| API key | a token issued by this server (see below) |

The front end lists the models from `GET /v1/models` and sends questions to
`POST /v1/chat/completions`.

## The API key

Make a token for the front end:

```
pastsearch token create front-end
```

Until the `token` command is added to the command line, the same token is made with:

```
python -c "from pastsearch import serve; from pastsearch.config import load_config; print(serve.token_create(load_config(), 'front-end')['token'])"
```

The token is shown once. Paste it as the front end's API key; it is sent as
`Authorization: Bearer <token>`. The server refuses a key it did not issue with 401
`unauthorized`: a made-up key is never treated as "no key". A front end that insists on a key
cannot leave the field empty, so issue one even for a server that needs none.

## What a reply contains

`pastsearch-extractive` involves no language model. It answers the last user message with
pastsearch's extractive answer:

- numbered quotes (`[1]`, `[2]`, ...), each copied exactly from a stored capture of a page from
  the period, followed by the page's voice, its dates, its period label and its Wayback Machine
  link;
- later copies of period pages (label P3) listed apart, because their text may have changed;
- the coverage statement last: which sources were searched, which were skipped and why, and the
  period covered.

When fewer than two pages give evidence from the period, the reply opens with "No period
evidence found in what was searched." The reply never says that something did not exist.

Earlier messages of the conversation are not used: each question is answered on its own.

## Giving a period

The period goes in an extra field of the request body, `pastsearch`:

```json
{"model": "pastsearch-extractive",
 "messages": [{"role": "user", "content": "How did people keep a sourdough starter alive?"}],
 "pastsearch": {"date_from": "2003", "date_to": "2006"}}
```

`date_from` and `date_to` take `YYYY`, `YYYY-MM` or `YYYY-MM-DD` (a year means the whole year).
Front ends that let the operator add extra body fields to a model's requests can send it there.
Without it, the server uses its default period, everything up to the end of the current year,
and says so in the warnings of the envelope behind the reply (`x_pastsearch.warnings`). The
question text itself is never read for dates.

## Streaming

Both kinds of request work. With `"stream": true` the reply comes as server-sent events
(`chat.completion.chunk` objects, then `data: [DONE]`). The answer is complete before the first
piece is sent, so streaming changes only how it arrives.

A full example in Python is [openai_chat.py](openai_chat.py); the endpoint is described in
[docs/api.md](../docs/api.md).
