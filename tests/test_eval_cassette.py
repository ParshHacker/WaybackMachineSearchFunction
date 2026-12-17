"""Tests for pastsearch.eval.cassette: recording, offline replay, misses and secret headers."""

from __future__ import annotations

import base64
import gzip
import hashlib
import json
import socket
from pathlib import Path

import httpx
import pytest

from pastsearch.eval import cassette

MODEL = "http://model.example.com/v1/chat/completions"


class _NoSocket:
    """Stands in for socket.socket: any attempt to open one fails the test."""

    def __init__(self, *args: object, **kwargs: object) -> None:
        raise AssertionError("a socket was opened")


def _server(request: httpx.Request) -> httpx.Response:
    body = json.loads(request.content or b"{}")
    return httpx.Response(
        200,
        headers={"Set-Cookie": "session=abc", "X-Request-Id": "r-1"},
        json={"echo": body.get("q"), "path": request.url.path},
    )


def _record(path: Path, *bodies: str, server: object = _server) -> None:
    transport = cassette.RecordingTransport(httpx.MockTransport(server), path)  # type: ignore[arg-type]
    with httpx.Client(transport=transport) as client:
        for q in bodies:
            client.post(
                MODEL + "?api_version=1",
                json={"q": q},
                headers={
                    "Authorization": "Bearer sk-not-real",
                    "X-Api-Key": "apikey-not-real",
                    "Cookie": "c=1",
                },
            )


def _lines(path: Path) -> list[dict[str, object]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def test_recording_writes_the_format_line_and_drops_secret_headers(tmp_path: Path) -> None:
    path = tmp_path / "c.jsonl"
    _record(path, "one")
    head, entry = _lines(path)
    assert head == {"format": cassette.CASSETTE_FORMAT}
    request = entry["request"]
    response = entry["response"]
    assert isinstance(request, dict) and isinstance(response, dict)
    assert "authorization" not in request["headers"]
    assert "x-api-key" not in request["headers"]
    assert "cookie" not in request["headers"]
    assert request["headers"]["content-type"] == "application/json"
    names = [name.lower() for name, _ in response["headers"]]
    assert "set-cookie" not in names and "x-request-id" in names
    text = path.read_text(encoding="utf-8")
    for secret in ("sk-not-real", "apikey-not-real", "session=abc"):
        assert secret not in text
    assert request["method"] == "POST"
    assert request["url"] == MODEL + "?api_version=1"
    assert request["body_sha256"] == hashlib.sha256(b'{"q":"one"}').hexdigest()


def test_the_cassette_replays_with_no_network(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "c.jsonl"
    _record(path, "one", "two")
    monkeypatch.setattr(socket, "socket", _NoSocket)
    replay = cassette.CassetteTransport(path)
    assert replay.remaining() == 2
    with httpx.Client(transport=replay) as client:
        second = client.post(MODEL + "?api_version=1", json={"q": "two"})
        first = client.post(MODEL + "?api_version=1", json={"q": "one"})
    assert second.json() == {"echo": "two", "path": "/v1/chat/completions"}
    assert first.json()["echo"] == "one"
    assert replay.calls == 2
    assert replay.remaining() == 0


def test_a_miss_raises_cassette_miss_through_a_real_client(tmp_path: Path) -> None:
    path = tmp_path / "c.jsonl"
    _record(path, "one")
    replay = cassette.CassetteTransport(path)
    with httpx.Client(transport=replay) as client:
        with pytest.raises(cassette.CassetteMiss) as caught:
            client.post(MODEL + "?api_version=1&token=hidden", json={"q": "secret question"})
    error = caught.value
    assert isinstance(error, LookupError)
    assert not isinstance(error, httpx.TransportError)
    assert not isinstance(error, httpx.HTTPError)
    message = str(error)
    assert message == f"no recorded answer for POST {MODEL}"
    assert "hidden" not in message and "secret question" not in message


def test_each_interaction_answers_once(tmp_path: Path) -> None:
    path = tmp_path / "c.jsonl"
    _record(path, "same", "same")
    replay = cassette.CassetteTransport(path)
    with httpx.Client(transport=replay) as client:
        client.post(MODEL + "?api_version=1", json={"q": "same"})
        client.post(MODEL + "?api_version=1", json={"q": "same"})
        with pytest.raises(cassette.CassetteMiss):
            client.post(MODEL + "?api_version=1", json={"q": "same"})


def test_strict_order_needs_the_next_interaction_in_file_order(tmp_path: Path) -> None:
    path = tmp_path / "c.jsonl"
    _record(path, "one", "two")
    strict = cassette.CassetteTransport(path, strict_order=True)
    with httpx.Client(transport=strict) as client:
        with pytest.raises(cassette.CassetteMiss):
            client.post(MODEL + "?api_version=1", json={"q": "two"})
        assert client.post(MODEL + "?api_version=1", json={"q": "one"}).json()["echo"] == "one"
        assert client.post(MODEL + "?api_version=1", json={"q": "two"}).json()["echo"] == "two"
    loose = cassette.CassetteTransport(path)
    with httpx.Client(transport=loose) as client:
        assert client.post(MODEL + "?api_version=1", json={"q": "two"}).json()["echo"] == "two"


def test_a_gzip_body_is_recorded_raw_and_decoded_on_replay(tmp_path: Path) -> None:
    packed = gzip.compress(b'{"answer": "ok"}', mtime=0)

    def gz(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"Content-Encoding": "gzip"}, content=packed)

    path = tmp_path / "c.jsonl"
    transport = cassette.RecordingTransport(httpx.MockTransport(gz), path)
    with httpx.Client(transport=transport) as client:
        assert client.get("http://model.example.com/v1/models").json() == {"answer": "ok"}
    entry = _lines(path)[1]
    assert base64.b64decode(entry["response"]["body_b64"]) == packed  # type: ignore[index]
    with httpx.Client(transport=cassette.CassetteTransport(path)) as client:
        assert client.get("http://model.example.com/v1/models").json() == {"answer": "ok"}


def test_recording_appends_to_an_existing_cassette(tmp_path: Path) -> None:
    path = tmp_path / "c.jsonl"
    _record(path, "one")
    _record(path, "two")
    lines = _lines(path)
    assert len(lines) == 3
    assert lines[0] == {"format": cassette.CASSETTE_FORMAT}
    assert all("request" in line for line in lines[1:])


def test_recording_the_same_exchanges_gives_the_same_bytes(tmp_path: Path) -> None:
    _record(tmp_path / "a.jsonl", "one", "two")
    _record(tmp_path / "b.jsonl", "one", "two")
    assert (tmp_path / "a.jsonl").read_bytes() == (tmp_path / "b.jsonl").read_bytes()


def test_recording_refuses_a_file_that_is_not_a_cassette(tmp_path: Path) -> None:
    path = tmp_path / "notes.txt"
    path.write_text("shopping list\n", encoding="utf-8")
    with pytest.raises(ValueError, match="not a pastsearch-cassette/1 file"):
        cassette.RecordingTransport(httpx.MockTransport(_server), path)


def test_close_closes_the_inner_transport(tmp_path: Path) -> None:
    closed: list[bool] = []

    class Inner(httpx.MockTransport):
        def close(self) -> None:
            closed.append(True)

    cassette.RecordingTransport(Inner(_server), tmp_path / "c.jsonl").close()
    assert closed == [True]


def _good_entry() -> dict[str, object]:
    return {
        "request": {
            "method": "GET",
            "url": MODEL,
            "body_sha256": hashlib.sha256(b"").hexdigest(),
            "headers": {},
        },
        "response": {
            "status": 200,
            "headers": [["content-type", "text/plain"]],
            "body_b64": base64.b64encode(b"hi").decode("ascii"),
        },
    }


@pytest.mark.parametrize(
    "lines",
    [
        [],
        ['{"format":"something-else/1"}'],
        ["not json"],
        ['{"format":"pastsearch-cassette/1"}', "not json"],
        ['{"format":"pastsearch-cassette/1"}', '{"request": {}}'],
        ['{"format":"pastsearch-cassette/1"}', "BAD_SHA"],
        ['{"format":"pastsearch-cassette/1"}', "BAD_B64"],
        ['{"format":"pastsearch-cassette/1"}', "BAD_STATUS"],
        ['{"format":"pastsearch-cassette/1"}', ""],
    ],
)
def test_a_malformed_cassette_raises_when_the_transport_is_built(
    tmp_path: Path, lines: list[str]
) -> None:
    out: list[str] = []
    for line in lines:
        entry = _good_entry()
        if line == "BAD_SHA":
            entry["request"]["body_sha256"] = "xyz"  # type: ignore[index]
        elif line == "BAD_B64":
            entry["response"]["body_b64"] = "***"  # type: ignore[index]
        elif line == "BAD_STATUS":
            entry["response"]["status"] = 42  # type: ignore[index]
        else:
            out.append(line)
            continue
        out.append(json.dumps(entry))
    path = tmp_path / "c.jsonl"
    path.write_text("".join(f"{line}\n" for line in out), encoding="utf-8")
    with pytest.raises(ValueError):
        cassette.CassetteTransport(path)


def test_a_hand_written_cassette_replays(tmp_path: Path) -> None:
    path = tmp_path / "c.jsonl"
    path.write_text(
        '{"format":"pastsearch-cassette/1"}\n' + json.dumps(_good_entry()) + "\n",
        encoding="utf-8",
    )
    with httpx.Client(transport=cassette.CassetteTransport(path)) as client:
        response = client.get(MODEL)
    assert response.status_code == 200 and response.text == "hi"


def test_a_missing_cassette_and_remote_paths_are_refused(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="does not exist"):
        cassette.CassetteTransport(tmp_path / "missing.jsonl")
    with pytest.raises(ValueError, match="remote inputs are refused"):
        cassette.CassetteTransport("https://example.com/c.jsonl")


def test_request_key_hashes_the_body() -> None:
    request = httpx.Request("POST", MODEL + "?a=1", content=b"payload")
    assert cassette.request_key(request) == (
        "POST",
        MODEL + "?a=1",
        hashlib.sha256(b"payload").hexdigest(),
    )
    with pytest.raises(ValueError):
        cassette.request_key("GET /")  # type: ignore[arg-type]
