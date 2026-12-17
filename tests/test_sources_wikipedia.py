"""Tests for pastsearch.sources.wikipedia: citations, articles, SQL dumps and both ingests."""

from __future__ import annotations

import bz2
import gzip
import hashlib
import socket
from pathlib import Path
from typing import Any

import pytest

from pastsearch import licences, surt
from pastsearch.sources import wikipedia as wp
from tests.sources_helpers import EVIDENCE_KEYS, CollectingWriter, NoSocket, never_excluded

FIXTURES = Path(__file__).parent / "fixtures"
CITES = FIXTURES / "sources_wiki_cites.txt"
ARTICLES = FIXTURES / "sources_wiki_articles.jsonl"
PAGE_SQL = FIXTURES / "sources_wiki_page.sql"
LINKS_OLD = FIXTURES / "sources_wiki_externallinks_old.sql"
LINKS_NEW = FIXTURES / "sources_wiki_externallinks_new.sql"
DUMP_DAY = "2020-01-01"


def blocked(url: str, ts: object) -> bool:
    """An is_excluded that excludes one host, and checks it is asked with no time."""
    assert ts is None
    return "blocked.example.com" in url


def _cite_ingest(
    path: Path, tmp_path: Path, holdout_ids: Any = frozenset(), **kwargs: Any
) -> tuple[Any, list[dict[str, Any]]]:
    writer = CollectingWriter()
    report = wp.ingest_citations(
        path,
        tmp_path / "data",
        holdout_ids=holdout_ids,
        is_excluded=blocked,
        writer=writer,
        **kwargs,
    )
    return report, writer.rows


def _links_ingest(
    path: Path, tmp_path: Path, holdout_ids: Any = frozenset(), **kwargs: Any
) -> tuple[Any, list[dict[str, Any]]]:
    writer = CollectingWriter()
    kwargs.setdefault("page_titles", wp.load_page_titles(PAGE_SQL))
    kwargs.setdefault("dump_date", DUMP_DAY)
    report = wp.ingest_links(
        path,
        tmp_path / "data",
        holdout_ids=holdout_ids,
        is_excluded=blocked,
        writer=writer,
        **kwargs,
    )
    return report, writer.rows


# ------------------------------------------------------------------ parse_citations


def test_parse_citations_rules() -> None:
    counts: dict[str, int] = {}
    cites = wp.parse_citations(
        CITES.read_text(encoding="utf-8"), revision_day="2015-06-01", counts=counts
    )
    assert [(c.url, c.evidence_date, c.template) for c in cites] == [
        ("http://www.example.com/a", "2010-05-04", "cite web"),
        ("http://www.example.com/a", "2010-05-04", "cite web"),  # repeat, accessdate alias
        ("https://example.org/news", "2009-01-02", "cite news"),  # nested template, archive-date
        ("http://example.net/gone", "2008-03-03", "citation"),  # archiveurl unwrapped and dated
        ("http://example.com/book", "2012-07-08", "cite book"),  # positional parameter ignored
        ("http://example.com/wrapped", "2013-02-03", "cite journal"),  # url unwrapped
        ("http://example.com/nested", "2014-04-04", "cite web"),  # cite nested in another
    ]
    # the commented-out cite is gone; undated, future, ancient and ftp cites are counted
    assert counts == {"undated": 1, "bad_date": 2, "bad_url": 1}


def test_parse_citations_without_revision_day_keeps_later_days() -> None:
    text = "{{cite web|url=http://example.com/late|access-date=2016-01-01}}"
    assert [c.evidence_date for c in wp.parse_citations(text)] == ["2016-01-01"]
    assert wp.parse_citations(text, revision_day="2015-12-31") == []


def test_parse_citations_date_order_and_bounds() -> None:
    text = (
        "{{cite web|url=http://example.com/1|access-date=not a date|archive-date=2005-05-05}}"
        "{{cite web|url=http://example.com/2|archive-url="
        "https://web.archive.org/web/20070809101112/http://example.com/2}}"
        "{{cite web|url=http://example.com/3|access-date=1990-12-31}}"
        "{{cite web|url=http://example.com/4|access-date=1991-01-01}}"
        "{{cite web|url=http://example.com/5|archive-url=http://example.com/no-replay}}"
    )
    counts: dict[str, int] = {}
    cites = wp.parse_citations(text, counts=counts)
    assert [(c.url, c.evidence_date) for c in cites] == [
        ("http://example.com/1", "2005-05-05"),
        ("http://example.com/2", "2007-08-09"),
        ("http://example.com/4", "1991-01-01"),
    ]
    assert counts == {"bad_date": 1, "undated": 1}


def test_parse_citations_archive_url_that_is_not_a_replay_is_bad_url() -> None:
    counts: dict[str, int] = {}
    text = "{{cite web|archive-url=http://example.com/plain|access-date=2010-01-01}}"
    assert wp.parse_citations(text, counts=counts) == []
    assert counts == {"bad_url": 1}


def test_parse_citations_checks_arguments() -> None:
    with pytest.raises(ValueError):
        wp.parse_citations(b"{{cite web}}")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        wp.parse_citations("", revision_day="2015-02-30")


# ------------------------------------------------------------------ articles


def test_iter_articles_jsonl() -> None:
    counts: dict[str, int] = {}
    articles = list(wp.iter_articles(ARTICLES, counts=counts))
    assert [(a.wiki, a.page_id, a.title, a.revid, a.timestamp) for a in articles] == [
        ("enwiki", 100, "Example Topic", 5, "2015-06-01T12:00:00Z"),
        ("enwiki", 12345, "Held Out", 6, "2014-01-01T00:00:00Z"),
        ("dewiki", 12345, "Zurückgehalten", 7, None),
        ("enwiki", 200, "No Wiki Field", None, None),
    ]
    assert counts == {"malformed": 4}
    other = list(wp.iter_articles(ARTICLES, wiki="frwiki"))
    assert [a.wiki for a in other] == ["enwiki", "enwiki", "dewiki", "frwiki"]


def test_iter_articles_jsonl_gz(tmp_path: Path) -> None:
    path = tmp_path / "articles.jsonl.gz"
    path.write_bytes(gzip.compress(ARTICLES.read_bytes(), mtime=0))
    assert [a.page_id for a in wp.iter_articles(path)] == [100, 12345, 12345, 200]


_XML_HEAD = (
    '<mediawiki xmlns="http://www.mediawiki.org/xml/export-0.10/" xml:lang="en">\n'
    "<siteinfo><sitename>Example</sitename></siteinfo>\n"
)


def _xml_page(page_id: int, title: str, text: str, *, ns: int = 0, redirect: bool = False) -> str:
    return (
        f"<page><title>{title}</title><ns>{ns}</ns><id>{page_id}</id>"
        + ('<redirect title="Elsewhere" />' if redirect else "")
        + f"<revision><id>{page_id * 10}</id><timestamp>2012-03-04T05:06:07Z</timestamp>"
        f'<text bytes="{len(text)}" xml:space="preserve">{text}</text></revision></page>\n'
    )


def _xml_dump() -> str:
    cite = "{{cite web|url=http://example.com/x|access-date=2011-01-01}}"
    return (
        _XML_HEAD
        + _xml_page(10, "First Article", cite)
        + _xml_page(11, "Old Name", "#REDIRECT [[First Article]]", redirect=True)
        + _xml_page(12, "Talk:First Article", cite, ns=1)
        + _xml_page(13, "Second_Article", "no cites &amp; text")
        + "</mediawiki>\n"
    )


def test_iter_articles_xml_bz2(tmp_path: Path) -> None:
    path = tmp_path / "pages-articles.xml.bz2"
    path.write_bytes(bz2.compress(_xml_dump().encode("utf-8")))
    counts: dict[str, int] = {}
    articles = list(wp.iter_articles(path, wiki="enwiki", counts=counts))
    assert [(a.page_id, a.title, a.revid, a.timestamp) for a in articles] == [
        (10, "First Article", 100, "2012-03-04T05:06:07Z"),
        (13, "Second Article", 130, "2012-03-04T05:06:07Z"),
    ]
    assert articles[0].wikitext.startswith("{{cite web")
    assert articles[1].wikitext == "no cites & text"
    assert counts == {"redirect": 1, "not_article": 1}
    plain = tmp_path / "pages.xml"
    plain.write_text(_xml_dump(), encoding="utf-8")
    assert [a.page_id for a in wp.iter_articles(plain)] == [10, 13]


def test_iter_articles_xml_yields_before_the_stream_ends(tmp_path: Path) -> None:
    filler = "".join(
        _xml_page(1000 + n, f"Filler {n}", "word " * 2000) for n in range(200)
    )  # about two megabytes, then broken XML
    text = _XML_HEAD + _xml_page(10, "First Article", "text") + filler + "<page><<<broken"
    path = tmp_path / "broken.xml.bz2"
    path.write_bytes(bz2.compress(text.encode("utf-8")))
    articles = wp.iter_articles(path)
    first = next(articles)
    assert (first.page_id, first.title) == (10, "First Article")
    with pytest.raises(Exception):  # noqa: B017 - lxml's syntax error, raised only at the end
        for _ in articles:
            pass


def test_iter_articles_refuses_unknown_names_and_remote_paths(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        wp.iter_articles(tmp_path / "articles.csv")
    with pytest.raises(ValueError):
        wp.iter_articles(ARTICLES, wiki="En-Wiki")
    with pytest.raises(ValueError, match="remote inputs are refused"):
        wp.iter_articles("https://example.com/articles.jsonl")


# ------------------------------------------------------------------ ingest_citations


def test_ingest_citations_rows_and_report(tmp_path: Path) -> None:
    report, rows = _cite_ingest(ARTICLES, tmp_path, holdout_ids={"enwiki:12345"})
    sha = hashlib.sha256(ARTICLES.read_bytes()).hexdigest()
    assert [
        (r["url"], r["evidence_date"], r["count"], r["label"], r["source_item"]) for r in rows
    ] == [
        ("http://example.com/a", "2011-02-03", 2, "Example Topic", "enwiki:100"),
        ("http://example.com/b", "2010-01-01", 1, "Example Topic", "enwiki:100"),
        ("http://example.org/de", "2013-03-03", 1, "Zurückgehalten", "dewiki:12345"),
        ("http://example.net/kept", "2012-02-02", 1, "No Wiki Field", "enwiki:200"),
    ]
    for row in rows:
        assert tuple(row) == EVIDENCE_KEYS
        assert row["label_kind"] == "wiki_cite"
        assert row["evidence_basis"] == "citation"
        assert row["title"] is None and row["description"] is None
        assert row["source_id"] == "wikipedia"
        assert row["licence"] == wp.LICENCE
        assert row["extractor_version"] == "pastsearch-wiki-cite/1"
        assert row["input_sha256"] == sha
        assert row["resolved"] is False
        assert row["urlkey_guess"] == surt.urlkey_guess(row["url"])
        assert row["evidence_year"] == int(row["evidence_date"][:4])
    assert report.rows_written == 4
    assert report.skipped == {"bad_date": 1, "holdout": 1, "excluded": 1, "malformed": 4}
    assert report.input_name == "sources_wiki_articles.jsonl"
    assert report.extractor_version == wp.EXTRACTOR_VERSION_CITE


def test_ingest_citations_holdout_is_per_wiki(tmp_path: Path) -> None:
    _, rows = _cite_ingest(ARTICLES, tmp_path, holdout_ids=["dewiki:12345"])
    items = {r["source_item"] for r in rows}
    assert "enwiki:12345" in items
    assert "dewiki:12345" not in items
    assert "http://example.com/gold" in {r["url"] for r in rows}
    _, rows = _cite_ingest(ARTICLES, tmp_path, holdout_ids=["enwiki:12345"])
    assert "http://example.com/gold" not in {r["url"] for r in rows}
    assert "dewiki:12345" in {r["source_item"] for r in rows}


def test_ingest_citations_holdout_skips_before_parsing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    parsed: list[str] = []
    real = wp.parse_citations

    def spy(wikitext: str, **kwargs: Any) -> list[wp.Citation]:
        parsed.append(wikitext)
        return real(wikitext, **kwargs)

    monkeypatch.setattr(wp, "parse_citations", spy)
    _cite_ingest(ARTICLES, tmp_path, holdout_ids=["enwiki:12345", "dewiki:12345"])
    assert not any("example.com/gold" in text or "example.org/de" in text for text in parsed)
    assert len(parsed) == 2


def test_ingest_citations_xml(tmp_path: Path) -> None:
    path = tmp_path / "pages-articles.xml.bz2"
    path.write_bytes(bz2.compress(_xml_dump().encode("utf-8")))
    report, rows = _cite_ingest(path, tmp_path, wiki="simplewiki")
    assert [(r["url"], r["source_item"], r["label"]) for r in rows] == [
        ("http://example.com/x", "simplewiki:10", "First Article")
    ]
    assert report.skipped == {"redirect": 1, "not_article": 1}


def test_ingest_citations_holdout_ids_are_required_and_checked(tmp_path: Path) -> None:
    writer = CollectingWriter()
    with pytest.raises(TypeError):
        wp.ingest_citations(ARTICLES, tmp_path, is_excluded=never_excluded, writer=writer)  # type: ignore[call-arg]
    for bad in ("enwiki:12345", ["enwiki-12345"], ["EN:1"], ["enwiki:"], [12345], {"a:1": 1}):
        with pytest.raises(ValueError):
            wp.ingest_citations(
                ARTICLES, tmp_path, holdout_ids=bad, is_excluded=never_excluded, writer=writer
            )
    assert writer.calls == []


def test_ingest_citations_refuses_remote_paths(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="remote inputs are refused"):
        wp.ingest_citations(
            "http://example.com/a.jsonl",
            tmp_path,
            holdout_ids=[],
            is_excluded=never_excluded,
            writer=CollectingWriter(),
        )


# ------------------------------------------------------------------ SQL dumps


def test_iter_sql_rows_old_schema_escapes_and_null() -> None:
    rows = list(wp.iter_sql_rows(LINKS_OLD, "externallinks"))
    assert len(rows) == 9
    assert list(rows[0]) == ["el_id", "el_from", "el_to", "el_index", "el_index_60"]
    assert rows[0]["el_to"] == "http://www.example.com/a?x=1&y='2'"
    assert rows[2]["el_index"] is None
    assert rows[6]["el_to"] == "https://example.org/tab\there\\path"


def test_iter_sql_rows_page_numbers_and_quotes() -> None:
    rows = list(wp.iter_sql_rows(PAGE_SQL, "page"))
    assert [r["page_id"] for r in rows] == [100, 101, 12345, 102, 103]
    assert rows[1]["page_random"] == pytest.approx(0.0015)
    assert isinstance(rows[0]["page_random"], float)
    assert rows[3]["page_title"] == "Rock_'n'_roll"
    assert rows[4]["page_title"] == 'It\'s_"quoted"'
    assert rows[4]["page_random"] is None


def test_iter_sql_rows_all_escapes_and_gzip(tmp_path: Path) -> None:
    text = (
        "CREATE TABLE `t` (\n  `a` int,\n  `b` blob\n) ENGINE=InnoDB;\n"
        "INSERT INTO `t` VALUES (1,'\\0\\'\\\"\\b\\n\\r\\t\\Z\\\\x'''),(-2,'caf\xc3\xa9'),"
        "(3,'\xff');\n"
        "INSERT INTO `other` VALUES (9,'skip');\n"
    )
    path = tmp_path / "t.sql.gz"
    path.write_bytes(gzip.compress(text.encode("latin-1"), mtime=0))
    rows = list(wp.iter_sql_rows(path, "t"))
    assert rows == [
        {"a": 1, "b": "\x00'\"\x08\n\r\t\x1a\\x'"},
        {"a": -2, "b": "café"},
        {"a": 3, "b": "�"},
    ]


def test_iter_sql_rows_malformed_tuple_names_the_line(tmp_path: Path) -> None:
    path = tmp_path / "bad.sql"
    path.write_text(
        "CREATE TABLE `t` (\n  `a` int,\n  `b` blob\n);\nINSERT INTO `t` VALUES (1,'x'),(2,oops);\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="line 5"):
        list(wp.iter_sql_rows(path, "t"))
    path.write_text(
        "CREATE TABLE `t` (\n  `a` int,\n  `b` blob\n);\nINSERT INTO `t` VALUES (1);\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="line 5"):
        list(wp.iter_sql_rows(path, "t"))
    with pytest.raises(ValueError):
        wp.iter_sql_rows(path, "t`; DROP")
    with pytest.raises(ValueError, match="remote inputs are refused"):
        wp.iter_sql_rows("https://example.com/x.sql", "t")


def test_load_page_titles() -> None:
    assert wp.load_page_titles(PAGE_SQL) == {
        100: "Example Topic",
        12345: "Held Out",
        102: "Rock 'n' roll",
        103: 'It\'s "quoted"',
    }
    assert wp.load_page_titles(PAGE_SQL, namespace=1) == {101: "Example Topic"}
    with pytest.raises(ValueError):
        wp.load_page_titles(PAGE_SQL, namespace="0")  # type: ignore[arg-type]


# ------------------------------------------------------------------ ingest_links


def test_ingest_links_old_schema(tmp_path: Path) -> None:
    report, rows = _links_ingest(LINKS_OLD, tmp_path, holdout_ids={"enwiki:12345"})
    assert [(r["url"], r["label"], r["source_item"]) for r in rows] == [
        ("http://www.example.com/a?x=1&y='2'", "Example Topic", "enwiki:100"),
        ("https://example.org/tab\there\\path", "Rock 'n' roll", "enwiki:102"),
        ("http://www.example.com/a?x=1&y='2'", "Example Topic", "enwiki:100"),
        ("https://example.net/q", 'It\'s "quoted"', "enwiki:103"),
    ]
    for row in rows:
        assert tuple(row) == EVIDENCE_KEYS
        assert row["evidence_date"] == DUMP_DAY
        assert row["label_kind"] == "wiki_link"
        assert row["evidence_basis"] == "citation"
        assert row["count"] == 1
        assert row["title"] is None and row["description"] is None
        assert row["licence"] == wp.LICENCE
        assert row["extractor_version"] == "pastsearch-wiki-links/1"
    assert "http://example.com/gold" not in {r["url"] for r in rows}
    assert report.rows_written == 4
    assert report.skipped == {"holdout": 1, "not_article": 2, "bad_url": 1, "excluded": 1}
    assert report.extractor_version == wp.EXTRACTOR_VERSION_LINKS


def test_ingest_links_new_schema_rebuilds_urls(tmp_path: Path) -> None:
    report, rows = _links_ingest(LINKS_NEW, tmp_path, holdout_ids=["enwiki:12345"])
    assert [r["url"] for r in rows] == [
        "https://www.example.org/a",
        'http://example.com:8080/p?q="x"',
        "https://example.net/rel",
        "https://example.com",
    ]
    assert report.skipped == {"holdout": 1, "bad_url": 1}


def test_ingest_links_holdout_is_per_wiki(tmp_path: Path) -> None:
    _, rows = _links_ingest(LINKS_OLD, tmp_path, holdout_ids=["dewiki:12345"])
    assert "http://example.com/gold" in {r["url"] for r in rows}
    report, rows = _links_ingest(LINKS_OLD, tmp_path, holdout_ids=["enwiki:12345"], wiki="dewiki")
    assert ("http://example.com/gold", "dewiki:12345") in {
        (r["url"], r["source_item"]) for r in rows
    }
    report, rows = _links_ingest(LINKS_OLD, tmp_path, holdout_ids=["dewiki:12345"], wiki="dewiki")
    assert "http://example.com/gold" not in {r["url"] for r in rows}
    assert report.skipped["holdout"] == 1


def test_ingest_links_holdout_checked_before_anything_else(tmp_path: Path) -> None:
    # page 12345 is missing from page_titles here: a held-out row still counts as holdout
    report, _ = _links_ingest(
        LINKS_OLD, tmp_path, holdout_ids=["enwiki:12345"], page_titles={100: "Example Topic"}
    )
    assert report.skipped["holdout"] == 1


def test_ingest_links_first_seen(tmp_path: Path) -> None:
    first_seen = {(100, "https://www.example.org/a"): "2004-05-06"}
    _, rows = _links_ingest(LINKS_NEW, tmp_path, first_seen=first_seen)
    assert [(r["url"], r["evidence_date"], r["label_kind"], r["evidence_year"]) for r in rows][
        :2
    ] == [
        ("https://www.example.org/a", "2004-05-06", "wiki_link_first_seen", 2004),
        ('http://example.com:8080/p?q="x"', DUMP_DAY, "wiki_link", 2020),
    ]


def test_ingest_links_argument_checks(tmp_path: Path) -> None:
    titles = wp.load_page_titles(PAGE_SQL)
    writer = CollectingWriter()
    with pytest.raises(TypeError):
        wp.ingest_links(  # type: ignore[call-arg]
            LINKS_OLD,
            tmp_path,
            page_titles=titles,
            dump_date=DUMP_DAY,
            is_excluded=never_excluded,
            writer=writer,
        )
    bad_calls: list[dict[str, Any]] = [
        {"holdout_ids": "enwiki:12345"},
        {"holdout_ids": ["enwiki:x"]},
        {"dump_date": "2020-02-30"},
        {"dump_date": "20200101"},
        {"page_titles": [(100, "Example Topic")]},
        {"first_seen": [((100, "u"), "2004-05-06")]},
        {"wiki": "En"},
    ]
    for override in bad_calls:
        args: dict[str, Any] = {
            "page_titles": titles,
            "dump_date": DUMP_DAY,
            "is_excluded": never_excluded,
            "holdout_ids": [],
            "writer": writer,
        }
        args.update(override)
        with pytest.raises(ValueError):
            wp.ingest_links(LINKS_OLD, tmp_path, **args)
    with pytest.raises(ValueError, match="remote inputs are refused"):
        wp.ingest_links(
            "https://example.com/externallinks.sql",
            tmp_path,
            page_titles=titles,
            dump_date=DUMP_DAY,
            is_excluded=never_excluded,
            holdout_ids=[],
            writer=writer,
        )
    assert writer.calls == []


# ------------------------------------------------------------------ the rest


def test_licence_matches_the_manifest() -> None:
    assert wp.LICENCE == licences.load_sources()["wikipedia"]["licence"]
    assert wp.SOURCE_ID == "wikipedia"


def test_no_socket(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(socket, "socket", NoSocket)
    report, _ = _cite_ingest(ARTICLES, tmp_path, holdout_ids=[])
    assert report.rows_written == 5
    report, _ = _links_ingest(LINKS_NEW, tmp_path)
    assert report.rows_written == 5
