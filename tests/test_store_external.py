"""Tests for WARC and ARC files indexed in place: register_warc_root, add_indexed_page, reads.

The external files are built in each test under tmp_path (a WARC written with
warcio, and a classic ARC v1 file written by hand), so nothing is downloaded.
"""

from __future__ import annotations

import gzip
import os
import shutil
from collections.abc import Iterator
from dataclasses import replace
from io import BytesIO
from pathlib import Path

import pytest
from warcio.statusandheaders import StatusAndHeaders
from warcio.warcwriter import WARCWriter

from pastsearch.config import Config
from pastsearch.models import Page
from pastsearch.store import ExternalRootMissing, Store, StoredRecordUnreadable
from pastsearch.util import sha1_b32
from tests.helpers import FakeClock

GEO_URL = "http://www.geocities.example.com/Area51/Vault/1234/"
GEO_HTML = (
    b"<html><head><title>My homepage</title></head><body>Welcome to my zeppelin page!</body></html>"
)
CC_URL = "http://blog.example.org/2009/05/okapi.html"
CC_HTML = b"<html><head><title>Okapi</title></head><body>An okapi at the zoo today.</body></html>"
CC_OTHER_URL = "http://blog.example.org/2009/05/other.html"
CC_OTHER_HTML = b"<html><body>Another post, about llamas.</body></html>"


# ------------------------------------------------------------------ files


def write_warc(path: Path, records: list[tuple[str, str, bytes]]) -> list[int]:
    """A gzipped WARC (one member per record) of ``(url, WARC-Date, body)``; the record offsets."""
    path.parent.mkdir(parents=True, exist_ok=True)
    offsets: list[int] = []
    with open(path, "wb") as handle:
        writer = WARCWriter(handle, gzip=True)
        for url, when, body in records:
            offsets.append(handle.tell())
            record = writer.create_warc_record(
                url,
                "response",
                payload=BytesIO(body),
                length=len(body),
                http_headers=StatusAndHeaders(
                    "200 OK", [("Content-Type", "text/html")], protocol="HTTP/1.1"
                ),
                warc_headers_dict={"WARC-Date": when},
            )
            writer.write_record(record)
    return offsets


def _arc_record(url: str, date14: str, body: bytes) -> bytes:
    payload = b"HTTP/1.0 200 OK\r\nContent-Type: text/html\r\n\r\n" + body
    return f"{url} 192.0.2.1 {date14} text/html {len(payload)}\n".encode() + payload + b"\n"


def write_arc(path: Path, records: list[tuple[str, str, bytes]]) -> list[int]:
    """A classic ARC v1 file, gzipped per record, of ``(url, 14-digit date, body)``.

    It opens with the ``filedesc://`` record every ARC file has. Returns the
    offset of each page record (the filedesc record's own offset is 0).
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    desc = b"1 0 Example\nURL IP-address Archive-date Content-type Archive-length\n"
    head = f"filedesc://{path.name} 0.0.0.0 20010101000000 text/plain {len(desc)}\n".encode()
    offsets: list[int] = []
    with open(path, "wb") as handle:
        handle.write(gzip.compress(head + desc + b"\n", mtime=0))
        for url, date14, body in records:
            offsets.append(handle.tell())
            handle.write(gzip.compress(_arc_record(url, date14, body), mtime=0))
    return offsets


# --------------------------------------------------------------- fixtures


@pytest.fixture
def bulk(tmp_path: Path) -> Path:
    """The operator's download folder, configured as an external WARC root."""
    folder = tmp_path / "downloads" / "bulk"
    folder.mkdir(parents=True)
    return folder


@pytest.fixture
def ext_cfg(tmp_path: Path, bulk: Path) -> Config:
    return Config(
        archive_root=tmp_path / "archive",
        models_root=tmp_path / "models",
        external_warc_roots=[bulk],
    )


@pytest.fixture
def ext_store(ext_cfg: Config, clock: FakeClock) -> Iterator[Store]:
    with Store(ext_cfg, clock=clock) as store:
        yield store


def page(url: str, capture_ts: str | None, *, title: str | None = None, **kw: object) -> Page:
    return Page(url=url, host="", title=title, source="bulk", capture_ts=capture_ts, **kw)  # type: ignore[arg-type]


def own_day_files(cfg: Config) -> list[Path]:
    return sorted(cfg.warc_root.rglob("*.warc.gz"))


# ---------------------------------------------------------------- roots


def test_only_configured_folders_can_be_registered(
    ext_store: Store, bulk: Path, tmp_path: Path
) -> None:
    root_id = ext_store.register_warc_root(bulk)
    assert isinstance(root_id, int) and root_id >= 1
    assert ext_store.register_warc_root(str(bulk)) == root_id  # the same folder: the same id
    assert ext_store.register_warc_root(bulk / "cc" / ".." ) == root_id  # fmt: skip
    (bulk / "cc").mkdir()
    sub_id = ext_store.register_warc_root(bulk / "cc")  # a folder inside a configured root
    assert sub_id != root_id

    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    sibling = tmp_path / "downloads" / "bulk-other"  # shares a prefix, but is not inside
    sibling.mkdir()
    for refused in (
        elsewhere,
        sibling,
        bulk / ".." / "bulk-other",
        bulk.parent,
        tmp_path,
        bulk / "not-there",  # inside, but not a folder
        "",
        "   ",
        42,
    ):
        with pytest.raises(ValueError):
            ext_store.register_warc_root(refused)  # type: ignore[arg-type]

    roots = ext_store.warc_roots()
    assert [(r["id"], Path(r["path"]), r["present"], r["pages"]) for r in roots] == [
        (root_id, bulk, True, 0),
        (sub_id, bulk / "cc", True, 0),
    ]
    stats = ext_store.stats()
    assert stats["external_roots"] == 2 and stats["external_roots_missing"] == 0


def test_no_folder_can_be_registered_when_none_is_configured(store: Store, bulk: Path) -> None:
    with pytest.raises(ValueError, match="external_warc_roots"):
        store.register_warc_root(bulk)


# ------------------------------------------------------------- indexing


def test_an_indexed_warc_record_is_searchable_and_read_from_the_external_file(
    ext_store: Store, ext_cfg: Config, bulk: Path
) -> None:
    warc = bulk / "cc" / "CC-MAIN-2009-0001.warc.gz"
    offsets = write_warc(
        warc,
        [
            (CC_OTHER_URL, "2009-05-20T08:00:00Z", CC_OTHER_HTML),
            (CC_URL, "2009-05-21T09:30:00Z", CC_HTML),
        ],
    )
    original = warc.read_bytes()
    root_id = ext_store.register_warc_root(bulk)

    hit = page(CC_URL, "2009-05-21T09:30:00Z", title="Okapi", digest=sha1_b32(CC_HTML))
    page_id, created = ext_store.add_indexed_page(
        hit, "An okapi at the zoo today.", root_id=root_id, rel_path="cc/CC-MAIN-2009-0001.warc.gz",
        offset=offsets[1], outlinks=["http://zoo.example.net/"],
    )  # fmt: skip
    assert created

    row = ext_store._conn.execute("SELECT * FROM pages WHERE id = ?", (page_id,)).fetchone()  # noqa: SLF001
    assert row["warc_path"] == f"@{root_id}/cc/CC-MAIN-2009-0001.warc.gz"
    assert row["warc_offset"] == offsets[1]
    assert row["capture_ts"] == "2009-05-21T09:30:00Z" and row["date_basis"] == "capture"

    # Searchable like any stored page, inside its window.
    hits = ext_store.search_fts("okapi", date_from="2009-05-01", date_to="2009-05-31")
    assert [h.url for h in hits] == [CC_URL]
    assert hits[0].source == "bulk" and hits[0].digest == sha1_b32(CC_HTML)
    assert ext_store.links_for(page_id) == ["http://zoo.example.net/"]

    # From the Page back to the record, read from the operator's own file at the offset.
    where = ext_store.locate(hits[0].digest)
    assert where == {"id": page_id, "warc_path": row["warc_path"], "warc_offset": offsets[1]}
    record = ext_store.read_warc_record(where["warc_path"], where["warc_offset"])
    assert record["body"] == CC_HTML and record["status"] == 200
    assert record["warc_headers"]["WARC-Target-URI"] == CC_URL
    assert record["warc_headers"]["WARC-Date"] == "2009-05-21T09:30:00Z"
    assert ext_store.has_digest(sha1_b32(CC_HTML))

    # Nothing was copied or written: no day file of our own, the external file unchanged.
    assert own_day_files(ext_cfg) == []
    assert warc.read_bytes() == original
    stats = ext_store.stats()
    assert stats["pages"] == 1 and stats["external_pages"] == 1 and stats["warc_bytes"] == 0
    assert ext_store.warc_roots()[0]["pages"] == 1


def test_an_indexed_arc_record_reads_back(ext_store: Store, bulk: Path) -> None:
    arc = bulk / "geocities" / "GEO-20011030.arc.gz"
    offsets = write_arc(
        arc,
        [
            ("http://www.geocities.example.com/other/", "20011030101010", b"<p>other</p>"),
            (GEO_URL, "20011030123456", GEO_HTML),
        ],
    )
    root_id = ext_store.register_warc_root(bulk)
    page_id, created = ext_store.add_indexed_page(
        page(GEO_URL, "20011030123456", title="My homepage"),
        "Welcome to my zeppelin page!",
        root_id=root_id,
        rel_path="geocities\\GEO-20011030.arc.gz",  # a Windows-style path is stored with "/"
        offset=offsets[1],
    )
    assert created  # no digest was given, so the row is reached by its id
    row = ext_store._conn.execute(  # noqa: SLF001
        "SELECT warc_path, warc_offset FROM pages WHERE id = ?", (page_id,)
    ).fetchone()
    assert row["warc_path"] == f"@{root_id}/geocities/GEO-20011030.arc.gz"

    record = ext_store.read_warc_record(row["warc_path"], row["warc_offset"])
    assert record["body"] == GEO_HTML and record["status"] == 200
    assert record["warc_headers"]["WARC-Target-URI"] == GEO_URL
    assert record["warc_headers"]["WARC-Date"] == "2001-10-30T12:34:56Z"
    assert [h.url for h in ext_store.search_fts("zeppelin")] == [GEO_URL]
    # The first record of an ARC file is its filedesc header, read as a warcinfo record.
    assert ext_store.read_warc_record(row["warc_path"], 0)["warc_headers"]["WARC-Type"] == (
        "warcinfo"
    )


def test_add_indexed_page_refuses_bad_locations(ext_store: Store, bulk: Path) -> None:
    write_warc(bulk / "a.warc.gz", [(CC_URL, "2009-05-21T09:30:00Z", CC_HTML)])
    root_id = ext_store.register_warc_root(bulk)
    good = page(CC_URL, "2009-05-21T09:30:00Z")
    for rel in ("../outside.warc.gz", "cc/../../outside.warc.gz", "/etc/a.warc.gz",
                "\\\\server\\share\\a.warc.gz", "C:a.warc.gz", "C:\\a.warc.gz", "", "."):  # fmt: skip
        with pytest.raises(ValueError):
            ext_store.add_indexed_page(good, "t", root_id=root_id, rel_path=rel, offset=0)
    for offset in (-1, 1.5, True, "0"):
        with pytest.raises(ValueError):
            ext_store.add_indexed_page(good, "t", root_id=root_id, rel_path="a.warc.gz",
                                       offset=offset)  # type: ignore[arg-type]  # fmt: skip
    for root in (root_id + 1, "1", True):
        with pytest.raises(ValueError):
            ext_store.add_indexed_page(good, "t", root_id=root, rel_path="a.warc.gz", offset=0)  # type: ignore[arg-type]
    for capture in (None, "someday", "2009-02-30"):
        with pytest.raises(ValueError, match="capture_ts"):
            ext_store.add_indexed_page(page(CC_URL, capture), "t", root_id=root_id,
                                       rel_path="a.warc.gz", offset=0)  # fmt: skip
    assert ext_store.stats()["pages"] == 0


def test_indexed_pages_follow_the_digest_and_sighting_rules(ext_store: Store, bulk: Path) -> None:
    offsets = write_warc(
        bulk / "a.warc.gz",
        [(CC_URL, "2009-05-21T09:30:00Z", CC_HTML), (CC_OTHER_URL, "2010-01-01", CC_OTHER_HTML)],
    )
    root_id = ext_store.register_warc_root(bulk)
    digest = sha1_b32(CC_HTML)
    first, created = ext_store.add_indexed_page(
        page(CC_URL, "2009-05-21T09:30:00Z", digest=digest), "An okapi at the zoo today.",
        root_id=root_id, rel_path="a.warc.gz", offset=offsets[0],
    )  # fmt: skip
    assert created
    # The same bytes in another collection, at another URL and an earlier time: a sighting.
    again = ext_store.add_indexed_page(
        page("http://mirror.example.net/okapi.html", "2009-05-01T00:00:00Z", digest=digest),
        "An okapi at the zoo today.", root_id=root_id, rel_path="b.warc.gz", offset=123,
    )  # fmt: skip
    assert again == (first, False)
    assert ext_store.stats()["pages"] == 1
    mirror = ext_store.find_capture("http://mirror.example.net/okapi.html")
    assert mirror is not None and mirror.capture_ts == "2009-05-01T00:00:00Z"
    # The body is already held (in the external file), so a fetched copy is not stored twice.
    wayback = Page(url=CC_URL, host="", source="wayback", capture_ts="2009-06-01")
    assert ext_store.add_page(wayback, "okapi", raw=CC_HTML) == (first, False)

    # A text-only row (a search snippet carrying the digest) is completed by the record.
    other = sha1_b32(CC_OTHER_HTML)
    snippet_id, _ = ext_store.add_page(
        Page(url=CC_OTHER_URL, host="", source="arquivo", digest=other), "a snippet"
    )
    assert not ext_store.has_digest(other)
    completed = ext_store.add_indexed_page(
        page(CC_OTHER_URL, "2010-01-01", digest=other), "Another post, about llamas.",
        root_id=root_id, rel_path="a.warc.gz", offset=offsets[1],
    )  # fmt: skip
    assert completed == (snippet_id, True)
    assert ext_store.has_digest(other)
    assert ext_store.get_text(snippet_id) == "Another post, about llamas."
    record = ext_store.read_warc_record(f"@{root_id}/a.warc.gz", offsets[1])
    assert record["body"] == CC_OTHER_HTML


def test_a_dateline_after_the_capture_is_dropped_for_indexed_pages_too(
    ext_store: Store, bulk: Path
) -> None:
    root_id = ext_store.register_warc_root(bulk)
    page_id, _ = ext_store.add_indexed_page(
        page(CC_URL, "2009-05-21T09:30:00Z", dateline="2012-01-01", date_basis="dateline"),
        "okapi", root_id=root_id, rel_path="a.warc.gz", offset=0,
    )  # fmt: skip
    stored = ext_store.get_page(page_id)
    assert stored is not None and stored.dateline is None and stored.date_basis == "capture"


# ---------------------------------------------------------------- reads


def test_external_paths_that_leave_the_root_are_refused(ext_store: Store, bulk: Path) -> None:
    write_warc(bulk / "a.warc.gz", [(CC_URL, "2009-05-21T09:30:00Z", CC_HTML)])
    root_id = ext_store.register_warc_root(bulk)
    for bad in (
        f"@{root_id}/../outside.warc.gz",
        f"@{root_id}/x/../../outside.warc.gz",
        f"@{root_id}//etc/a.warc.gz",
        f"@{root_id}/C:a.warc.gz",
        f"@{root_id}/",
        f"@{root_id}",
        "@abc/a.warc.gz",
        "@/a.warc.gz",
        f"@{root_id + 7}/a.warc.gz",  # no such root
    ):
        with pytest.raises(ValueError):
            ext_store.read_warc_record(bad, 0)
    assert ext_store.read_warc_record(f"@{root_id}/a.warc.gz", 0)["body"] == CC_HTML


def test_a_root_whose_folder_has_gone_fails_on_read_not_on_open(
    ext_cfg: Config, clock: FakeClock, bulk: Path
) -> None:
    disk = bulk / "usb-disk"
    offsets = write_warc(disk / "a.warc.gz", [(CC_URL, "2009-05-21T09:30:00Z", CC_HTML)])
    with Store(ext_cfg, clock=clock) as store:
        root_id = store.register_warc_root(disk)
        store.add_indexed_page(
            page(CC_URL, "2009-05-21T09:30:00Z", digest=sha1_b32(CC_HTML)), "An okapi.",
            root_id=root_id, rel_path="a.warc.gz", offset=offsets[0],
        )  # fmt: skip
    shutil.rmtree(disk)  # the disk was unplugged

    with Store(ext_cfg, clock=clock) as store:  # opening is fine
        stats = store.stats()
        assert stats["external_pages"] == 1 and stats["external_roots_missing"] == 1
        assert [r["present"] for r in store.warc_roots()] == [False]
        assert [h.url for h in store.search_fts("okapi")] == [CC_URL]  # still searchable
        with pytest.raises(ExternalRootMissing, match="gone") as caught:
            store.read_warc_record(f"@{root_id}/a.warc.gz", offsets[0])
        assert str(disk) in str(caught.value)
        assert isinstance(caught.value, FileNotFoundError)

        write_warc(disk / "a.warc.gz", [(CC_URL, "2009-05-21T09:30:00Z", CC_HTML)])  # back
        assert store.read_warc_record(f"@{root_id}/a.warc.gz", offsets[0])["body"] == CC_HTML


def test_a_root_taken_out_of_the_configuration_is_no_longer_read(
    ext_cfg: Config, clock: FakeClock, bulk: Path
) -> None:
    offsets = write_warc(bulk / "a.warc.gz", [(CC_URL, "2009-05-21T09:30:00Z", CC_HTML)])
    with Store(ext_cfg, clock=clock) as store:
        root_id = store.register_warc_root(bulk)
        store.add_indexed_page(page(CC_URL, "2009-05-21T09:30:00Z"), "An okapi.",
                               root_id=root_id, rel_path="a.warc.gz", offset=offsets[0])  # fmt: skip
    with Store(replace(ext_cfg, external_warc_roots=[]), clock=clock) as store:
        assert [h.url for h in store.search_fts("okapi")] == [CC_URL]
        with pytest.raises(ValueError, match="external_warc_roots"):
            store.read_warc_record(f"@{root_id}/a.warc.gz", offsets[0])
        with pytest.raises(ValueError, match="external_warc_roots"):
            store.add_indexed_page(page(CC_OTHER_URL, "2010-01-01"), "x", root_id=root_id,
                                   rel_path="a.warc.gz", offset=0)  # fmt: skip


# ------------------------------------------------------- purge and pywb


def test_purging_an_indexed_page_leaves_the_external_file_alone(
    ext_store: Store, bulk: Path
) -> None:
    warc = bulk / "a.warc.gz"
    offsets = write_warc(warc, [(CC_URL, "2009-05-21T09:30:00Z", CC_HTML)])
    original = warc.read_bytes()
    root_id = ext_store.register_warc_root(bulk)
    ext_store.add_indexed_page(
        page(CC_URL, "2009-05-21T09:30:00Z", digest=sha1_b32(CC_HTML)), "An okapi.",
        root_id=root_id, rel_path="a.warc.gz", offset=offsets[0],
    )  # fmt: skip
    counts = ext_store.purge(lambda url, capture_ts: url == CC_URL)
    # The record is in the operator's collection, not in a day file of ours.
    assert counts == {"pages": 1, "captures": 0, "links": 0, "warc_records_orphaned": 0,
                      "queue": 0, "cache_rows": 0}  # fmt: skip
    assert ext_store.search_fts("okapi") == [] and not ext_store.has_digest(sha1_b32(CC_HTML))
    assert ext_store.stats()["external_pages"] == 0
    assert warc.read_bytes() == original


def test_an_external_record_keeps_the_archive_link_when_pywb_is_set(
    ext_cfg: Config, clock: FakeClock, bulk: Path
) -> None:
    cfg = replace(ext_cfg, pywb_url="http://pywb.example.com:8080")
    origin = "https://web.archive.org/web/20090521093000/" + CC_URL
    with Store(cfg, clock=clock) as store:
        root_id = store.register_warc_root(bulk)
        page_id, _ = store.add_indexed_page(
            page(CC_URL, "2009-05-21T09:30:00Z", replay_url=origin), "An okapi.",
            root_id=root_id, rel_path="a.warc.gz", offset=0,
        )  # fmt: skip
        # pywb indexes the store's own day files only, so it cannot replay this record.
        assert store.get_page(page_id).replay_url == origin  # type: ignore[union-attr]


# ------------------------------------------------------- fixes from the M1a review


def test_a_root_taken_out_of_the_configuration_names_no_folder(
    ext_cfg: Config, clock: FakeClock, bulk: Path
) -> None:
    from pastsearch import envelope

    offsets = write_warc(bulk / "a.warc.gz", [(CC_URL, "2009-05-21T09:30:00Z", CC_HTML)])
    with Store(ext_cfg, clock=clock) as store:
        root_id = store.register_warc_root(bulk)
        store.add_indexed_page(page(CC_URL, "2009-05-21T09:30:00Z"), "An okapi.",
                               root_id=root_id, rel_path="a.warc.gz", offset=offsets[0])  # fmt: skip
    with Store(replace(ext_cfg, external_warc_roots=[]), clock=clock) as store:
        for where, offset in ((f"@{root_id}/a.warc.gz", offsets[0]), (f"@{root_id + 9}/a", 0)):
            with pytest.raises(ValueError) as caught:
                store.read_warc_record(where, offset)
            assert str(bulk) not in str(caught.value)
            err = envelope.from_exception(caught.value)["error"]
            assert err["kind"] == "internal" and str(bulk) not in err["message"]


def test_colons_in_file_names_are_refused_only_on_windows() -> None:
    from pastsearch.store import _safe_rel

    name = "2009/crawl-2009-01-01T12:00:00Z.warc.gz"
    assert _safe_rel(name, windows=False).as_posix() == name
    with pytest.raises(ValueError):
        _safe_rel(name, windows=True)  # an alternate data stream on NTFS
    for bad in ("C:a.warc.gz", "C:\\a.warc.gz", "c:/a.warc.gz", "../a.warc.gz", "/etc/a", ""):
        for windows in (False, True):
            with pytest.raises(ValueError):
                _safe_rel(bad, windows=windows)


@pytest.mark.skipif(os.name == "nt", reason="a colon cannot be part of a file name on Windows")
def test_a_warc_file_with_a_colon_in_its_name_is_indexed_on_posix(
    ext_store: Store, bulk: Path
) -> None:
    rel = "2009/crawl-2009-01-01T12:00:00Z.warc.gz"
    offsets = write_warc(bulk / rel, [(CC_URL, "2009-05-21T09:30:00Z", CC_HTML)])
    root_id = ext_store.register_warc_root(bulk)
    ext_store.add_indexed_page(page(CC_URL, "2009-05-21T09:30:00Z"), "An okapi.",
                               root_id=root_id, rel_path=rel, offset=offsets[0])  # fmt: skip
    assert ext_store.read_warc_record(f"@{root_id}/{rel}", offsets[0])["body"] == CC_HTML


# ------------------------------------------------------------ declared inputs (schema 4)


def test_indexed_pages_name_their_declared_input(ext_store: Store, bulk: Path) -> None:
    offsets = write_warc(bulk / "a.warc.gz", [(CC_URL, "2009-05-21T09:30:00Z", CC_HTML)])
    root_id = ext_store.register_warc_root(bulk)
    digest = sha1_b32(CC_HTML)

    def index(url: str, when: str, input_id: object, offset: int = offsets[0]) -> tuple[int, bool]:
        return ext_store.add_indexed_page(
            page(url, when, digest=digest), "An okapi at the zoo today.",
            root_id=root_id, rel_path="a.warc.gz", offset=offset, input_id=input_id,  # type: ignore[arg-type]
        )  # fmt: skip

    # An input that was never declared is refused before anything is written.
    for bad in ("cc-undeclared", 3):
        with pytest.raises(ValueError, match="input"):
            index(CC_URL, "2009-05-21T09:30:00Z", bad)
    assert ext_store.stats()["pages"] == 0 and ext_store.stats()["external_pages"] == 0

    declared = ext_store.inputs.register(
        "cc-2009", kind="warc_root", source_id="commoncrawl", licence="unknown", root_id=root_id
    )
    assert declared["root_id"] == root_id
    page_id, created = index(CC_URL, "2009-05-21T09:30:00Z", "cc-2009")
    assert created
    info = ext_store.page_info(page_id)
    assert info is not None and info["input_id"] == "cc-2009" and info["has_record"] is True

    # The same bytes in another declared collection: a sighting, and the row keeps its input.
    ext_store.inputs.register(
        "geo-mirror", kind="warc_root", source_id="bulk", licence="unknown", root_id=root_id
    )
    again = index("http://mirror.example.net/okapi.html", "2009-05-01T00:00:00Z", "geo-mirror", 77)
    assert again == (page_id, False)
    info = ext_store.page_info(page_id)
    assert info is not None and info["input_id"] == "cc-2009"
    assert ext_store.held_captures("http://mirror.example.net/okapi.html", "bulk") == [
        {"url": "http://mirror.example.net/okapi.html", "capture_ts": "2009-05-01T00:00:00Z"}
    ]


# ------------------------------------------------ deferred review finding gates-18

TINY_WARC = Path(__file__).parent / "fixtures" / "tiny.warc.gz"


def test_an_absolute_path_outside_every_root_is_refused(store: Store, tmp_path: Path) -> None:
    elsewhere = tmp_path / "zzelsewhere"
    elsewhere.mkdir()
    secret = elsewhere / "secret.warc.gz"
    secret.write_bytes(TINY_WARC.read_bytes())
    with pytest.raises(StoredRecordUnreadable) as refused:
        store.read_warc_record(str(secret), 0)
    assert "zzelsewhere" not in str(refused.value)  # the message names no folder
    assert "secret" not in str(refused.value)


def test_an_absolute_path_inside_a_root_is_still_read(
    ext_store: Store, ext_cfg: Config, bulk: Path
) -> None:
    held = bulk / "held.warc.gz"
    held.write_bytes(TINY_WARC.read_bytes())
    assert ext_store.read_warc_record(str(held), 0)["body"]
    own = ext_cfg.warc_root / "wayback" / "own.warc.gz"
    own.parent.mkdir(parents=True, exist_ok=True)
    own.write_bytes(TINY_WARC.read_bytes())
    assert ext_store.read_warc_record(str(own), 0)["body"]
    # A folder whose name merely starts like a root is outside it.
    sibling = bulk.parent / (bulk.name + "-other")
    sibling.mkdir()
    (sibling / "x.warc.gz").write_bytes(TINY_WARC.read_bytes())
    with pytest.raises(StoredRecordUnreadable):
        ext_store.read_warc_record(str(sibling / "x.warc.gz"), 0)
    with pytest.raises(StoredRecordUnreadable):
        ext_store.read_warc_record(str(bulk / ".." / "bulk-other" / "x.warc.gz"), 0)


def test_odd_external_references_raise_the_documented_errors(store: Store) -> None:
    with pytest.raises(ValueError):  # not OverflowError
        store.read_warc_record("@99999999999999999999999999/in.warc.gz", 0)


def test_an_offset_inside_a_record_is_unreadable_not_a_library_error(
    ext_store: Store, bulk: Path
) -> None:
    buffer = BytesIO()
    writer = WARCWriter(buffer, gzip=False)
    payload = b"<html><body>plain</body></html>"
    headers = StatusAndHeaders("200 OK", [("Content-Type", "text/html")], protocol="HTTP/1.0")
    writer.write_record(
        writer.create_warc_record(
            "http://example.com/", "response", payload=BytesIO(payload), http_headers=headers
        )
    )
    (bulk / "plain.warc").write_bytes(buffer.getvalue())
    root_id = ext_store.register_warc_root(bulk)
    assert ext_store.read_warc_record(f"@{root_id}/plain.warc", 0)["body"] == payload
    with pytest.raises(StoredRecordUnreadable) as refused:
        ext_store.read_warc_record(f"@{root_id}/plain.warc", 7)
    assert "plain.warc" not in str(refused.value)
