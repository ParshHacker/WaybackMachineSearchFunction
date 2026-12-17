"""Tests for pastsearch.sources.dmoz and the shared parts in pastsearch.sources._common."""

from __future__ import annotations

import gzip
import hashlib
import io
import socket
from collections.abc import Iterator
from pathlib import Path

import pytest

from pastsearch import licences, surt
from pastsearch.sources import _common, dmoz
from tests.sources_helpers import EVIDENCE_KEYS, CollectingWriter, NoSocket, never_excluded

FIXTURE = Path(__file__).parent / "fixtures" / "sources_dmoz_content.rdf.u8"
DAY = "2006-05-07"
DUMP_URI = "http://dmoz.example.org/rdf/content.rdf.u8.gz"


def blocked(url: str, ts: object) -> bool:
    """An is_excluded that excludes one host, and checks it is asked with no time."""
    assert ts is None
    return "blocked.example.com" in url


def _ingest(path: Path, tmp_path: Path, **kwargs: object) -> tuple[_common.IngestReport, list]:
    writer = CollectingWriter()
    report = dmoz.ingest(path, tmp_path / "data", is_excluded=blocked, writer=writer, **kwargs)
    return report, writer.rows


# ------------------------------------------------------------------ iter_pages


def test_iter_pages_reads_entities_multiline_values_and_catids() -> None:
    counts: dict[str, int] = {}
    pages = list(dmoz.iter_pages(FIXTURE.read_bytes().splitlines(keepends=True), counts))
    assert [p.url for p in pages] == [
        "http://www.example.com/band/",
        "http://example.org/long",
        "ftp://example.com/files/",
        "https://web.archive.org/web/20010101000000/http://example.com/old-tool",
        "http://blocked.example.com/page",
        "http://example.net/no-catid",
    ]
    band = pages[0]
    assert band.title == "Bands & Tunes"
    assert band.description == 'A page about bands "and" tunes, café style.'
    assert band.topic == "Top/Arts/Music"
    assert band.catid == 101
    assert pages[1].description == "A description that runs over three lines."
    assert pages[2].catid == 202
    assert pages[2].description is None
    assert pages[5].catid is None
    assert counts == {"malformed": 1}


def test_iter_pages_streams_before_a_failing_line() -> None:
    def lines() -> Iterator[bytes]:
        yield b'<Topic r:id="Top/A">\n'
        yield b"<catid>7</catid>\n"
        yield b"</Topic>\n"
        yield b'<ExternalPage about="http://example.com/first">\n'
        yield b"<topic>Top/A</topic>\n"
        yield b"</ExternalPage>\n"
        raise RuntimeError("read past the first page")

    pages = dmoz.iter_pages(lines())
    first = next(pages)
    assert first.url == "http://example.com/first"
    assert first.catid == 7
    with pytest.raises(RuntimeError):
        next(pages)


def test_iter_pages_tolerates_bad_utf8_and_refuses_non_bytes() -> None:
    lines = [
        b'<ExternalPage about="http://example.com/x">',
        b"<d:Title>caf\xe9</d:Title><topic>Top/B</topic></ExternalPage>",
    ]
    (page,) = dmoz.iter_pages(lines)
    assert page.title == "caf�"
    with pytest.raises(ValueError):
        list(dmoz.iter_pages([12]))  # type: ignore[list-item]


# ------------------------------------------------------------------ ingest, raw and gzip


def test_ingest_raw_rows_and_report(tmp_path: Path) -> None:
    report, rows = _ingest(FIXTURE, tmp_path, snapshot_date=DAY)
    sha = hashlib.sha256(FIXTURE.read_bytes()).hexdigest()
    assert [r["url"] for r in rows] == [
        "http://www.example.com/band/",
        "http://example.org/long",
        "http://example.com/old-tool",
        "http://example.net/no-catid",
    ]
    for row in rows:
        assert tuple(row) == EVIDENCE_KEYS
        assert row["evidence_date"] == DAY
        assert row["evidence_year"] == 2006
        assert row["evidence_basis"] == "listing"
        assert row["label_kind"] == "dir"
        assert row["count"] == 1
        assert row["resolved"] is False
        assert row["urlkey"] is None and row["capture_ts"] is None and row["digest"] is None
        assert row["urlkey_guess"] == surt.urlkey_guess(row["url"])
        assert row["canonicaliser"] == surt.CANONICALISER_VERSION
        assert row["source_id"] == "dmoz"
        assert row["licence"] == dmoz.LICENCE
        assert row["input_sha256"] == sha
        assert row["extractor_version"] == "pastsearch-dmoz/1"
    assert [r["source_item"] for r in rows] == ["dmoz:101", "dmoz:101", "dmoz:202", None]
    assert [r["label"] for r in rows] == [
        "Top/Arts/Music",
        "Top/Arts/Music",
        "Top/Computers/Software",
        "Top/Regional/Nowhere",
    ]
    assert rows[0]["title"] == "Bands & Tunes"
    assert rows[1]["description"] == "A description that runs over three lines."
    assert report.to_dict() == {
        "source_id": "dmoz",
        "input_name": "sources_dmoz_content.rdf.u8",
        "input_sha256": sha,
        "extractor_version": "pastsearch-dmoz/1",
        "rows_written": 4,
        "skipped": {"bad_url": 1, "excluded": 1, "malformed": 1},
        "files": ["evidence/stand-in.parquet"],
    }


def test_ingest_calls_the_writer_once_with_a_lazy_stream(tmp_path: Path) -> None:
    calls: list[tuple[Path, str, str]] = []

    def writer(rows, data_root, source_id, input_sha256):  # type: ignore[no-untyped-def]
        assert not isinstance(rows, list)
        calls.append((data_root, source_id, input_sha256))
        first = next(iter(rows))
        assert first["url"] == "http://www.example.com/band/"
        return ["a.parquet"]

    report = dmoz.ingest(
        str(FIXTURE), str(tmp_path), is_excluded=never_excluded, snapshot_date=DAY, writer=writer
    )
    assert calls == [(tmp_path, "dmoz", report.input_sha256)]
    assert report.rows_written == 1  # counted as the writer consumed them
    assert report.files == ["a.parquet"]
    assert not any(tmp_path.iterdir())  # ingest never writes under data_root itself


def test_ingest_gzip_and_given_sha(tmp_path: Path) -> None:
    gz = tmp_path / "content.rdf.u8.gz"
    gz.write_bytes(gzip.compress(FIXTURE.read_bytes(), mtime=0))
    report, rows = _ingest(gz, tmp_path, snapshot_date=DAY)
    assert len(rows) == 4
    assert report.input_sha256 == hashlib.sha256(gz.read_bytes()).hexdigest()
    given = "ab" * 32
    report, rows = _ingest(gz, tmp_path, snapshot_date=DAY, input_sha256=given)
    assert report.input_sha256 == given
    assert {r["input_sha256"] for r in rows} == {given}


def test_ingest_is_reproducible(tmp_path: Path) -> None:
    _, first = _ingest(FIXTURE, tmp_path, snapshot_date=DAY)
    _, second = _ingest(FIXTURE, tmp_path, snapshot_date=DAY)
    assert first == second


def test_raw_dump_needs_a_real_snapshot_date(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        dmoz.ingest(FIXTURE, tmp_path, is_excluded=never_excluded, writer=CollectingWriter())
    with pytest.raises(ValueError):
        dmoz.iter_dumps(FIXTURE)
    for bad in ("2006-02-30", "20060507", "2006-5-7"):
        with pytest.raises(ValueError):
            dmoz.iter_dumps(FIXTURE, bad)


def test_remote_paths_are_refused(tmp_path: Path) -> None:
    writer = CollectingWriter()
    for path in ("https://example.com/content.rdf.u8", "http://example.org/x.warc.gz"):
        with pytest.raises(ValueError, match="remote inputs are refused"):
            dmoz.ingest(
                path, tmp_path, is_excluded=never_excluded, snapshot_date=DAY, writer=writer
            )
        with pytest.raises(ValueError, match="remote inputs are refused"):
            dmoz.iter_dumps(path, DAY)
    assert writer.calls == []


def test_ingest_argument_checks(tmp_path: Path) -> None:
    writer = CollectingWriter()
    with pytest.raises(TypeError):
        dmoz.ingest(FIXTURE, tmp_path, snapshot_date=DAY, writer=writer)  # type: ignore[call-arg]
    with pytest.raises(ValueError):
        dmoz.ingest(FIXTURE, tmp_path, is_excluded=None, snapshot_date=DAY, writer=writer)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        dmoz.ingest(
            FIXTURE,
            tmp_path,
            is_excluded=never_excluded,
            snapshot_date=DAY,
            writer=writer,
            input_sha256="ABC",
        )
    assert writer.calls == []


# ------------------------------------------------------------------ WARC input


def _dump_bytes(url: str, topic: str) -> bytes:
    return (
        f'<ExternalPage about="{url}">\n<d:Title>T</d:Title>\n'
        f"<topic>{topic}</topic>\n</ExternalPage>\n"
    ).encode()


def _write_warc(path: Path) -> None:
    from warcio.statusandheaders import StatusAndHeaders
    from warcio.warcwriter import WARCWriter

    dump_a = gzip.compress(_dump_bytes("http://example.com/a", "Top/A"), mtime=0)
    dump_b = _dump_bytes("http://example.org/b", "Top/B")

    def http() -> StatusAndHeaders:
        return StatusAndHeaders("200 OK", [("Content-Type", "text/plain")], protocol="HTTP/1.1")

    with open(path, "wb") as handle:
        writer = WARCWriter(handle, gzip=True)

        def response(uri: str, payload: bytes, when: str) -> None:
            record = writer.create_warc_record(
                uri,
                "response",
                payload=io.BytesIO(payload),
                http_headers=http(),
                warc_headers_dict={"WARC-Date": when},
            )
            writer.write_record(record)

        response(DUMP_URI, dump_a, "2004-01-02T03:04:05Z")
        response("http://dmoz.example.org/index.html", b"<html></html>", "2004-01-03T00:00:00Z")
        response(DUMP_URI, dump_a, "2005-06-07T00:00:00Z")  # same payload, later
        revisit = writer.create_revisit_record(
            DUMP_URI,
            digest="sha1:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA",
            refers_to_uri=DUMP_URI,
            refers_to_date="2004-01-02T03:04:05Z",
            warc_headers_dict={"WARC-Date": "2005-08-09T00:00:00Z"},
        )
        writer.write_record(revisit)
        response("http://dmoz.example.org/rdf/content.rdf.u8", dump_b, "2006-03-04T05:06:07Z")


def test_warc_dumps_dated_by_first_record_and_deduplicated(tmp_path: Path) -> None:
    warc = tmp_path / "dmoz.warc.gz"
    _write_warc(warc)
    counts: dict[str, int] = {}
    seen = [
        (day, [p.url for p in dmoz.iter_pages(lines)])
        for day, lines in dmoz.iter_dumps(warc, counts=counts)
    ]
    assert seen == [
        ("2004-01-02", ["http://example.com/a"]),
        ("2006-03-04", ["http://example.org/b"]),
    ]
    assert counts == {"duplicate_payload": 1, "revisit": 1}


def test_warc_ingest_one_writer_call(tmp_path: Path) -> None:
    warc = tmp_path / "dmoz.warc.gz"
    _write_warc(warc)
    writer = CollectingWriter()
    report = dmoz.ingest(warc, tmp_path / "data", is_excluded=never_excluded, writer=writer)
    assert len(writer.calls) == 1
    assert [(r["url"], r["evidence_date"], r["label"]) for r in writer.rows] == [
        ("http://example.com/a", "2004-01-02", "Top/A"),
        ("http://example.org/b", "2006-03-04", "Top/B"),
    ]
    assert report.rows_written == 2
    assert report.skipped == {"duplicate_payload": 1, "revisit": 1}
    assert report.input_name == "dmoz.warc.gz"


def test_warc_refuses_snapshot_date(tmp_path: Path) -> None:
    warc = tmp_path / "dmoz.warc.gz"
    _write_warc(warc)
    with pytest.raises(ValueError):
        dmoz.iter_dumps(warc, DAY)
    with pytest.raises(ValueError):
        dmoz.ingest(
            warc, tmp_path, is_excluded=never_excluded, snapshot_date=DAY, writer=CollectingWriter()
        )


# ------------------------------------------------------------------ make_row and the rest


def _row(**overrides: object) -> dict | None:
    args: dict[str, object] = {
        "url": " http://example.com/x ",
        "evidence_date": "2001-02-03",
        "evidence_basis": "listing",
        "label": "Top/X",
        "label_kind": "dir",
        "count": 1,
        "title": None,
        "description": None,
        "source_id": "dmoz",
        "source_item": None,
        "licence": dmoz.LICENCE,
        "input_sha256": "0" * 64,
        "extractor_version": dmoz.EXTRACTOR_VERSION,
    }
    args.update(overrides)
    return _common.make_row(**args)  # type: ignore[arg-type]


def test_make_row_refuses_unusable_urls() -> None:
    row = _row()
    assert row is not None and row["url"] == "http://example.com/x"
    assert _row(url="HTTPS://example.com/y") is not None
    for url in (
        "ftp://example.com/",
        "mailto:someone@example.com",
        "example.com/no-scheme",
        "http://user:secret@example.com/",
        "http://account@example.com/",
        "http://[::1/",
        "http://example.com/" + "a" * 2048,
    ):
        assert _row(url=url) is None, url


def test_make_row_cuts_and_checks() -> None:
    row = _row(title="t" * 300, description="d" * 199 + "  e", label="L" * 2000)
    assert row is not None
    assert len(row["title"]) == 256
    assert row["description"] == "d" * 199
    assert len(row["label"]) == 1024
    blank = _row(title="   ", description="")
    assert blank is not None and blank["title"] is None and blank["description"] is None
    for bad in ("2001-02-30", "2001-2-3", "20010203", None):
        with pytest.raises(ValueError):
            _row(evidence_date=bad)
    for count in (0, -1, True, 1.0):
        with pytest.raises(ValueError):
            _row(count=count)


def test_licence_matches_the_manifest() -> None:
    assert dmoz.LICENCE == licences.load_sources()["dmoz"]["licence"]
    assert dmoz.SOURCE_ID == "dmoz"


def test_sha256_file_and_report_dict(tmp_path: Path) -> None:
    path = tmp_path / "x.bin"
    path.write_bytes(b"abc")
    assert _common.sha256_file(path) == hashlib.sha256(b"abc").hexdigest()
    with pytest.raises(ValueError):
        _common.sha256_file("file://x.bin")
    report = _common.IngestReport("dmoz", "x", "0" * 64, "v", skipped={"b": 1, "a": 2})
    assert list(report.to_dict()["skipped"]) == ["a", "b"]
    assert set(_common.SKIP_REASONS) >= {"bad_url", "excluded", "revisit", "duplicate_payload"}


def test_default_writer_hands_rows_to_the_schema_module(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The default writer imports the schema module at call time (stand-in module here)."""
    import sys
    import types

    seen: dict[str, object] = {}

    def write_evidence(rows, data_root, *, source_id, input_sha256):  # type: ignore[no-untyped-def]
        seen.update(rows=list(rows), root=data_root, source_id=source_id, sha=input_sha256)
        return types.SimpleNamespace(files=("evidence/dmoz/2006/x-00000.parquet",))

    stand_in = types.ModuleType("pastsearch.topicindex.schema")
    stand_in.write_evidence = write_evidence  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "pastsearch.topicindex.schema", stand_in)
    report = dmoz.ingest(FIXTURE, tmp_path, is_excluded=never_excluded, snapshot_date=DAY)
    assert report.files == ["evidence/dmoz/2006/x-00000.parquet"]
    assert seen["source_id"] == "dmoz" and seen["root"] == tmp_path
    assert seen["sha"] == report.input_sha256
    assert len(seen["rows"]) == 5  # type: ignore[arg-type]


def test_no_socket(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(socket, "socket", NoSocket)
    warc = tmp_path / "dmoz.warc.gz"
    _write_warc(warc)
    report, rows = _ingest(FIXTURE, tmp_path, snapshot_date=DAY)
    assert report.rows_written == 4
    writer = CollectingWriter()
    report = dmoz.ingest(warc, tmp_path, is_excluded=never_excluded, writer=writer)
    assert report.rows_written == 2
