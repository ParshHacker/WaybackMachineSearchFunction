"""Tests for pastsearch.topicindex.export: the public and private topic-index exports.

The evidence trees are written with schema.write_evidence, except the one file
that write_evidence would refuse (an over-long title and a URL with user
info), which the test writes straight through DuckDB. Every public export is
read back from disk, not judged by its counts alone.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import socket
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from pastsearch import licences, surt
from pastsearch.ledger import ExclusionLedger
from pastsearch.topicindex import cdxj, export, schema
from tests.helpers import FakeClock
from tests.topicindex_helpers import (
    SHA_CC0,
    SHA_DMOZ,
    SHA_HAND,
    SHA_HN,
    SHA_OTHER,
    SHA_WIKI,
    field_names,
    identifier_like,
    make_row,
    parquet_columns,
    parquet_kv,
    read_parquet,
    sources_with,
    wiki_row,
    write_evidence_by_hand,
    write_resolutions,
)

MUSIC = "http://example.com/music"
JAZZ = "http://example.com/jazz"
EXCLUDED = "http://excluded.example.net/a"
BOOKMARKED = "http://example.com/bookmarked"
HN_ONLY = "http://example.com/hn-only"
CC0 = "http://example.com/cc0"
LONG_TITLE = "http://example.com/long-title"
CREDS = "http://user:secret@example.com/creds"
HISTORY = "https://example.org/history"

JOIN_FIELDS = {
    "url",
    "source_id",
    "label",
    "label_kind",
    "evidence_date",
    "evidence_basis",
    "count",
    "digest",
    "licence",
    "first_ts",
}


# --------------------------------------------------------------------- fixtures


def build_tree(data_root: Path) -> None:
    """The evidence tree most tests share: eleven rows read, ten after aggregation."""
    dmoz = [
        make_row(url=MUSIC),
        make_row(url=MUSIC, count=2),
        make_row(url=JAZZ, label="Top/Arts/Music/Jazz", source_item="dmoz:11", title="Jazz"),
        make_row(url=EXCLUDED, label="Top/Arts", source_item="dmoz:2"),
        make_row(url=BOOKMARKED, evidence_basis="bookmark", source_item="dmoz:12"),
    ]
    schema.write_evidence(dmoz, data_root, source_id="dmoz", input_sha256=SHA_DMOZ)
    wiki = [wiki_row(), wiki_row(evidence_date="2010-01-02", source_item="enwiki:12346")]
    schema.write_evidence(wiki, data_root, source_id="wikipedia", input_sha256=SHA_WIKI)
    hn = [
        make_row(
            url=HN_ONLY,
            evidence_date="2014-06-01",
            evidence_basis="post",
            label="example music",
            label_kind="title",
            title=None,
            description=None,
            source_id="hn",
            source_item=None,
            licence="unknown",
            input_sha256=SHA_HN,
            extractor_version="hn-test/1",
        )
    ]
    schema.write_evidence(hn, data_root, source_id="hn", input_sha256=SHA_HN)
    cc0 = [make_row(url=CC0, licence="CC0-1.0", input_sha256=SHA_CC0, source_item="dmoz:13")]
    schema.write_evidence(cc0, data_root, source_id="dmoz", input_sha256=SHA_CC0)
    # write_evidence refuses both of these rows, so the file is written by hand.
    hand = [
        make_row(url=LONG_TITLE, title="T" * 300, input_sha256=SHA_HAND, source_item="dmoz:14"),
        make_row(url=CREDS, input_sha256=SHA_HAND, source_item="dmoz:15"),
    ]
    with pytest.raises(ValueError):
        schema.validate_row(hand[0])
    with pytest.raises(ValueError):
        schema.validate_row(hand[1])
    write_evidence_by_hand(data_root, hand, source_id="dmoz", input_sha256=SHA_HAND, year=2015)


RESOLUTION_ROWS: list[dict[str, Any]] = [
    {
        "url": HN_ONLY,
        "evidence_year": 2014,
        "urlkey": "com,example)/hn-only",
        "capture_ts": "20140602000000",
        "digest": "HNDIGEST",
        "first_ts": "20140602000000",
    },
    {
        "url": MUSIC,
        "evidence_year": 2015,
        "urlkey": "com,example)/music",
        "capture_ts": "20150401000000",
        "digest": "MUSICDIGEST",
        "first_ts": "20140101000000",
    },
    {
        "url": EXCLUDED,
        "evidence_year": 2015,
        "urlkey": "net,example,excluded)/a",
        "capture_ts": "20150402000000",
        "digest": "EXCLUDEDDIGEST",
        "first_ts": None,
    },
]


@pytest.fixture
def tree(tmp_path: Path) -> Path:
    root = tmp_path / "data"
    build_tree(root)
    return root


@pytest.fixture
def ledger(tmp_path: Path) -> Iterator[ExclusionLedger]:
    led = ExclusionLedger(tmp_path / "ledger.db", clock=FakeClock())
    led.add("http://excluded.example.net/", origin="operator:a note that must stay private")
    yield led
    led.close()


@pytest.fixture
def resolutions(tmp_path: Path) -> Path:
    return write_resolutions(tmp_path / "res" / "resolved.parquet", RESOLUTION_ROWS)


def run(out: Path, root: Path, ledger: Any, **kwargs: Any) -> export.Manifest:
    kwargs.setdefault("clock", FakeClock())
    return export.export(out, data_root=root, exclusions=ledger, **kwargs)


# --------------------------------------------------------------------- reading back


def parts_of(out: Path) -> list[Path]:
    return sorted(out.glob("evidence/source=*/year=*/part-*.parquet"), key=lambda p: p.as_posix())


def exported_rows(out: Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for path in parts_of(out):
        rows.extend(read_parquet(path))
    return rows


def sample_of(out: Path) -> list[dict[str, Any]]:
    text = (out / "sample" / "evidence.jsonl").read_text(encoding="utf-8")
    return [json.loads(line) for line in text.splitlines()]


def cdxj_lines_of(out: Path) -> list[str]:
    path = out / "join" / "topicindex.cdxj.gz"
    if not path.exists():
        return []
    return gzip.decompress(path.read_bytes()).decode("utf-8").splitlines()


def check_public_output(out: Path, banned_urls: set[str], sources: Any = None) -> dict[str, Any]:
    """Read every public file back and check what it may hold; the rows, sample and CDXJ records."""
    table = licences.load_sources() if sources is None else sources
    urls: list[str] = []
    source_ids: set[str] = set()
    names: list[str] = []
    rows: list[dict[str, Any]] = []
    for path in parts_of(out):
        columns = parquet_columns(path)
        assert columns == list(schema.column_names()), path
        names.extend(columns)
        assert parquet_kv(path)["pastsearch_export_profile"] == "public"
        for row in read_parquet(path):
            rows.append(row)
            urls.append(row["url"])
            source_ids.add(row["source_id"])
            assert path.parent.parent.name == f"source={row['source_id']}"
            assert path.parent.name == f"year={row['evidence_year']:04d}"
    sample = sample_of(out)
    for line in sample:
        assert set(line) == set(schema.column_names())
        assert len(line) == 20
        urls.append(line["url"])
        source_ids.add(line["source_id"])
        names.extend(field_names(line))
    records = [cdxj.parse_cdxj_line(line) for line in cdxj_lines_of(out)]
    for record in records:
        assert set(record.fields) <= JOIN_FIELDS
        urls.append(record.fields["url"])
        source_ids.add(record.fields["source_id"])
        names.extend(field_names(record.fields))
    assert not banned_urls & set(urls)
    for source_id in source_ids:
        assert licences.redistributable(source_id, table), source_id
    assert not [name for name in names if identifier_like(name)]
    text = (out / "README.md").read_text(encoding="utf-8")
    text += (out / "manifest.json").read_text(encoding="utf-8")
    for url in banned_urls:
        assert url not in text
    return {"rows": rows, "sample": sample, "records": records}


# --------------------------------------------------------------------- tests


def test_a_tiny_tree_round_trips_from_parquet_to_export_to_cdxj(
    tmp_path: Path, tree: Path, ledger: ExclusionLedger, resolutions: Path
) -> None:
    out = tmp_path / "out"
    manifest = run(
        out,
        tree,
        ledger,
        sources=sources_with(wayback="yes"),
        resolutions=resolutions,
        publish_resolutions=True,
    )
    assert manifest.path == out / "manifest.json"
    rows = exported_rows(out)
    assert [(row["source_id"], row["evidence_year"], row["url"]) for row in rows] == [
        ("dmoz", 2015, MUSIC),
        ("dmoz", 2015, JAZZ),
        ("wikipedia", 2009, HISTORY),
        ("wikipedia", 2010, HISTORY),
    ]
    music = rows[0]
    assert music == {
        **make_row(url=MUSIC),
        "count": 3,
        "urlkey": "com,example)/music",
        "capture_ts": "20150401000000",
        "digest": "MUSICDIGEST",
        "resolved": True,
    }
    assert rows[1] == make_row(
        url=JAZZ, label="Top/Arts/Music/Jazz", source_item="dmoz:11", title="Jazz"
    )
    assert rows[2] == wiki_row()
    index = cdxj.CdxjIndex(out / "join")
    found = index.lookup("com,example)/music")
    assert len(found) == 1
    assert found[0].timestamp == "20150401000000"
    assert found[0].fields == {
        "url": MUSIC,
        "source_id": "dmoz",
        "label": "Top/Arts/Music",
        "label_kind": "dir",
        "evidence_date": "2015-03-27",
        "evidence_basis": "listing",
        "count": 3,
        "digest": "MUSICDIGEST",
        "licence": "CC-BY-3.0",
        "first_ts": "20140101000000",
    }
    assert manifest.data["counts"]["cdxj_lines"] == 1
    assert manifest.data["resolution"] == {"source": "wayback", "published": True}
    assert (out / "schema" / "evidence.schema.json").read_text(encoding="utf-8") == (
        json.dumps(schema.json_schema(), ensure_ascii=False, sort_keys=True, indent=2) + "\n"
    )


def test_the_public_profile_drops_what_it_must_and_the_counts_match(
    tmp_path: Path, tree: Path, ledger: ExclusionLedger
) -> None:
    out = tmp_path / "out"
    manifest = run(out, tree, ledger)
    counts = manifest.data["counts"]
    assert counts == {
        "rows_read": 11,
        "rows_aggregated": 10,
        "rows_written": 4,
        "dropped_excluded": 1,
        "dropped_licence": 3,
        "dropped_text_cap": 1,
        "dropped_invalid": 1,
        "resolved_rows": 0,
        "cdxj_lines": 0,
        "by_source": {"dmoz": 2, "wikipedia": 2},
        "by_year": {"2009": 1, "2010": 1, "2015": 2},
    }
    dropped = sum(counts[key] for key in counts if key.startswith("dropped_"))
    assert counts["rows_aggregated"] == counts["rows_written"] + dropped
    banned = {EXCLUDED, BOOKMARKED, HN_ONLY, CC0, LONG_TITLE, CREDS}
    seen = check_public_output(out, banned)
    assert sorted({row["url"] for row in seen["rows"]}) == [JAZZ, MUSIC, HISTORY]
    assert not (out / "join").exists()
    assert manifest.data["licences"] == {"dmoz": "CC-BY-3.0", "wikipedia": "CC-BY-SA-4.0"}
    assert manifest.data["lanes_absent"] == ["delicious", "hn"]
    assert [(i["source_id"], i["input_sha256"]) for i in manifest.data["inputs"]] == sorted(
        [("dmoz", SHA_DMOZ), ("wikipedia", SHA_WIKI)]
    )
    dmoz_input = next(i for i in manifest.data["inputs"] if i["input_sha256"] == SHA_DMOZ)
    assert dmoz_input == {
        "source_id": "dmoz",
        "input_sha256": SHA_DMOZ,
        "licence": "CC-BY-3.0",
        "extractor_version": "dmoz-test/1",
        "rows_read": 5,
    }
    assert manifest.data["versions"]["extractors"] == ["dmoz-test/1", "wikipedia-test/1"]
    assert manifest.data["date_spans"] == {
        "dmoz": {"from": "2015-03-27", "to": "2015-03-27"},
        "wikipedia": {"from": "2009-05-01", "to": "2010-01-02"},
    }


def test_a_bookmark_basis_row_is_dropped_by_the_public_profile(
    tmp_path: Path, ledger: ExclusionLedger
) -> None:
    root = tmp_path / "data"
    rows = [make_row(url=MUSIC), make_row(url=BOOKMARKED, evidence_basis="bookmark")]
    schema.write_evidence(rows, root, source_id="dmoz", input_sha256=SHA_DMOZ)
    manifest = run(tmp_path / "out", root, ledger)
    assert manifest.data["counts"]["dropped_licence"] == 1
    assert manifest.data["counts"]["rows_written"] == 1
    check_public_output(tmp_path / "out", {BOOKMARKED})
    private = run(tmp_path / "private", root, ledger, profile="private")
    assert {row["url"] for row in exported_rows(tmp_path / "private")} == {MUSIC, BOOKMARKED}
    assert private.data["counts"]["dropped_licence"] == 0


def test_a_licence_column_mismatch_is_dropped_by_public_and_kept_by_private(
    tmp_path: Path, ledger: ExclusionLedger
) -> None:
    root = tmp_path / "data"
    schema.write_evidence([make_row(url=MUSIC)], root, source_id="dmoz", input_sha256=SHA_DMOZ)
    cc0 = [make_row(url=CC0, licence="CC0-1.0", input_sha256=SHA_CC0)]
    schema.write_evidence(cc0, root, source_id="dmoz", input_sha256=SHA_CC0)
    public = run(tmp_path / "public", root, ledger)
    assert public.data["counts"]["dropped_licence"] == 1
    assert [row["url"] for row in exported_rows(tmp_path / "public")] == [MUSIC]
    assert [i["input_sha256"] for i in public.data["inputs"]] == [SHA_DMOZ]
    check_public_output(tmp_path / "public", {CC0})

    private = run(tmp_path / "private", root, ledger, profile="private")
    assert {row["url"] for row in exported_rows(tmp_path / "private")} == {MUSIC, CC0}
    assert private.data["counts"]["dropped_licence"] == 0
    # Rows disagree, so the private manifest states the smallest licence by string order.
    assert private.data["licences"] == {"dmoz": "CC-BY-3.0"}
    assert sorted(i["input_sha256"] for i in private.data["inputs"]) == sorted([SHA_DMOZ, SHA_CC0])


def test_a_ranged_exclusion_drops_a_row_resolved_outside_its_range(tmp_path: Path) -> None:
    root = tmp_path / "data"
    ranged = "http://example.net/ranged"
    rows = [make_row(url=ranged), make_row(url=MUSIC)]
    schema.write_evidence(rows, root, source_id="dmoz", input_sha256=SHA_DMOZ)
    res = write_resolutions(
        tmp_path / "resolved.parquet",
        [
            {
                "url": MUSIC,
                "evidence_year": 2015,
                "urlkey": "com,example)/music",
                "capture_ts": "20150401000000",
                "digest": "MUSICDIGEST",
                "first_ts": None,
            },
            {
                "url": ranged,
                "evidence_year": 2015,
                "urlkey": "net,example)/ranged",
                "capture_ts": "20090101000000",
                "digest": "RANGEDDIGEST",
                "first_ts": "20040101000000",
            },
        ],
    )
    with ExclusionLedger(tmp_path / "ledger.db", clock=FakeClock()) as led:
        led.add(ranged, from_ts="2005", to_ts="2005")
        assert not led.is_excluded(ranged, "20090101000000")
        manifest = run(
            tmp_path / "out",
            root,
            led,
            sources=sources_with(wayback="yes"),
            resolutions=res,
            publish_resolutions=True,
        )
    out = tmp_path / "out"
    assert manifest.data["counts"]["dropped_excluded"] == 1
    assert [row["url"] for row in exported_rows(out)] == [MUSIC]
    lines = cdxj_lines_of(out)
    assert len(lines) == 1
    assert not [line for line in lines if line.startswith("net,example)/ranged ")]
    assert "RANGEDDIGEST" not in "".join(lines)
    check_public_output(out, {ranged}, sources_with(wayback="yes"))


def test_an_exclusion_of_a_host_drops_every_row_under_it(tmp_path: Path, tree: Path) -> None:
    with ExclusionLedger(tmp_path / "ledger.db", clock=FakeClock()) as led:
        led.add("com,example)")
        manifest = run(tmp_path / "out", tree, led, profile="private")
    urls = {row["url"] for row in exported_rows(tmp_path / "out")}
    assert urls == {HISTORY, EXCLUDED}
    # Every example.com row is gone: music (aggregated), jazz, bookmarked, hn, cc0, long title, creds.
    assert manifest.data["counts"]["dropped_excluded"] == 7
    assert not [url for url in urls if "example.com" in url]


def test_the_output_reread_from_disk_holds_nothing_it_must_not(
    tmp_path: Path, tree: Path, ledger: ExclusionLedger, resolutions: Path
) -> None:
    out = tmp_path / "out"
    table = sources_with(wayback="yes")
    run(out, tree, ledger, sources=table, resolutions=resolutions, publish_resolutions=True)
    seen = check_public_output(out, {EXCLUDED, BOOKMARKED, HN_ONLY, CC0, LONG_TITLE, CREDS}, table)
    assert [record.urlkey for record in seen["records"]] == ["com,example)/music"]
    joined = "\n".join(cdxj_lines_of(out))
    assert "net,example,excluded)/a" not in joined
    assert "com,example)/hn-only" not in joined
    assert "secret" not in joined
    # The checker itself can fail: a banned URL that was written is caught.
    with pytest.raises(AssertionError):
        check_public_output(out, {MUSIC}, table)


def test_export_without_a_ledger_raises_and_writes_nothing(tmp_path: Path, tree: Path) -> None:
    out = tmp_path / "out"

    class FilterOnly:
        def filter(self, rows: Any, key: Any = None) -> list[Any]:
            return list(rows)

    for missing in (None, object(), FilterOnly()):
        with pytest.raises(ValueError, match="exclusions"):
            export.export(out, data_root=tree, exclusions=missing, clock=FakeClock())
        assert not out.exists()
    out.mkdir()
    with pytest.raises(ValueError, match="exclusions"):
        export.export(out, data_root=tree, exclusions=None, profile="private")
    assert list(out.iterdir()) == []


def test_the_private_profile_keeps_gated_rows_but_applies_the_ledger(
    tmp_path: Path, tree: Path, ledger: ExclusionLedger
) -> None:
    out = tmp_path / "out"
    manifest = run(out, tree, ledger, profile="private")
    urls = {row["url"] for row in exported_rows(out)}
    assert urls == {MUSIC, JAZZ, BOOKMARKED, HN_ONLY, CC0, LONG_TITLE, CREDS, HISTORY}
    assert EXCLUDED not in urls
    counts = manifest.data["counts"]
    assert counts["dropped_excluded"] == 1
    assert counts["rows_written"] == 9
    assert counts["dropped_licence"] == counts["dropped_text_cap"] == counts["dropped_invalid"] == 0
    readme = (out / "README.md").read_text(encoding="utf-8")
    assert readme.splitlines()[0] == "Private export: not for publication."
    for path in parts_of(out):
        assert parquet_kv(path) == {
            "pastsearch_evidence_schema": "1",
            "pastsearch_export_format": "pastsearch-topic-index/0.2",
            "pastsearch_export_profile": "private",
        }
    assert len(manifest.data["inputs"]) == 5
    assert manifest.data["lanes_absent"] == ["delicious"]


def test_resolution_facts_are_left_out_with_the_packaged_manifest(
    tmp_path: Path, tree: Path, ledger: ExclusionLedger, resolutions: Path
) -> None:
    out = tmp_path / "out"
    manifest = run(out, tree, ledger, resolutions=resolutions, publish_resolutions=True)
    assert not (out / "join").exists()
    rows = exported_rows(out)
    assert rows and all(row["resolved"] is False for row in rows)
    assert all(row["urlkey"] is row["capture_ts"] is row["digest"] is None for row in rows)
    assert manifest.data["notes"] == [
        "Resolution facts from wayback were left out: the licence manifest does not mark "
        "wayback redistributable."
    ]
    assert manifest.data["resolution"] == {"source": "wayback", "published": False}
    assert "MUSICDIGEST" not in json.dumps(sample_of(out))


def test_resolution_facts_need_a_redistributable_source_and_publish_resolutions(
    tmp_path: Path, tree: Path, ledger: ExclusionLedger, resolutions: Path
) -> None:
    table = sources_with(wayback="yes")
    kept = run(
        tmp_path / "kept",
        tree,
        ledger,
        sources=table,
        resolutions=resolutions,
        publish_resolutions=True,
    )
    assert (tmp_path / "kept" / "join" / "topicindex.cdxj.gz").is_file()
    assert kept.data["notes"] == []
    assert kept.data["counts"]["resolved_rows"] == 1

    off = run(tmp_path / "off", tree, ledger, sources=table, resolutions=resolutions)
    assert not (tmp_path / "off" / "join").exists()
    assert all(row["resolved"] is False for row in exported_rows(tmp_path / "off"))
    assert off.data["notes"] == [
        "Resolution facts from wayback were left out: publish_resolutions is off."
    ]
    assert off.data["resolution"] == {"source": "wayback", "published": False}

    private = run(tmp_path / "private", tree, ledger, profile="private", resolutions=resolutions)
    assert private.data["resolution"] == {"source": "wayback", "published": True}
    assert private.data["counts"]["resolved_rows"] == 2  # music, and the hn row
    assert private.data["counts"]["cdxj_lines"] == 2


def test_resolved_fraction_is_right(
    tmp_path: Path, tree: Path, ledger: ExclusionLedger, resolutions: Path
) -> None:
    manifest = run(
        tmp_path / "out",
        tree,
        ledger,
        sources=sources_with(wayback="yes"),
        resolutions=resolutions,
        publish_resolutions=True,
    )
    assert manifest.data["resolved_fraction"] == 0.25
    assert manifest.data["resolved_fractions"] == {
        "dmoz": {"2015": 0.5},
        "wikipedia": {"2009": 0.0, "2010": 0.0},
    }
    nothing = run(tmp_path / "plain", tree, ledger)
    assert nothing.data["resolved_fraction"] == 0.0


def test_the_same_inputs_and_clock_give_a_byte_identical_out_dir(
    tmp_path: Path, tree: Path, ledger: ExclusionLedger, resolutions: Path
) -> None:
    table = sources_with(wayback="yes")
    outs = [tmp_path / "one", tmp_path / "two"]
    for out in outs:
        run(
            out,
            tree,
            ledger,
            sources=table,
            resolutions=resolutions,
            publish_resolutions=True,
            git_commit="0123456789abcdef0123456789abcdef01234567",
            lines_per_block=1,
        )

    def snapshot(out: Path) -> dict[str, bytes]:
        return {
            path.relative_to(out).as_posix(): path.read_bytes()
            for path in sorted(out.rglob("*"))
            if path.is_file()
        }

    first, second = snapshot(outs[0]), snapshot(outs[1])
    assert first == second
    assert "manifest.json" in first and "join/topicindex.idx" in first
    manifest = json.loads(first["manifest.json"])
    listed = {item["path"]: item for item in manifest["files"]}
    assert set(listed) == set(first) - {"manifest.json"}
    for rel, data in first.items():
        if rel == "manifest.json":
            continue
        assert listed[rel]["bytes"] == len(data)
        assert listed[rel]["sha256"] == hashlib.sha256(data).hexdigest()
    assert manifest["created_at"] == "2026-03-01T12:00:00Z"
    assert manifest["git_commit"] == "0123456789abcdef0123456789abcdef01234567"
    assert not [rel for rel in first if ".staging" in rel or ".tmp-" in rel]


def test_a_non_empty_out_dir_and_a_wrong_schema_version_are_refused(
    tmp_path: Path, tree: Path, ledger: ExclusionLedger
) -> None:
    out = tmp_path / "out"
    out.mkdir()
    (out / "keep.txt").write_text("the operator's file", encoding="utf-8")
    with pytest.raises(ValueError, match="not an empty folder"):
        run(out, tree, ledger)
    assert [p.name for p in out.iterdir()] == ["keep.txt"]

    write_evidence_by_hand(
        tree,
        [make_row(url="http://example.net/v2", input_sha256=SHA_OTHER)],
        source_id="dmoz",
        input_sha256=SHA_OTHER,
        year=2015,
        schema_version="2",
    )
    fresh = tmp_path / "fresh"
    with pytest.raises(export.ExportError, match=f"evidence/dmoz/2015/{SHA_OTHER[:16]}-00000"):
        run(fresh, tree, ledger)
    assert not fresh.exists()


def test_no_evidence_and_bad_arguments_are_refused(tmp_path: Path, ledger: ExclusionLedger) -> None:
    with pytest.raises(export.ExportError, match="no evidence"):
        run(tmp_path / "out", tmp_path / "empty", ledger)
    assert not (tmp_path / "out").exists()
    root = tmp_path / "data"
    schema.write_evidence([make_row()], root, source_id="dmoz", input_sha256=SHA_DMOZ)
    bad: list[dict[str, Any]] = [
        {"profile": "secret"},
        {"sample_rows": -1},
        {"rows_per_file": 0},
        {"lines_per_block": 0},
        {"known_biases": "one string"},
        {"publish_resolutions": "yes"},
        {"sources": ["dmoz"]},
        {"resolutions": "https://example.com/resolved.parquet"},
    ]
    for kwargs in bad:
        with pytest.raises(ValueError):
            run(tmp_path / "out", root, ledger, **kwargs)
        assert not (tmp_path / "out").exists()
    with pytest.raises(ValueError, match="remote inputs are refused"):
        run("https://example.com/out", root, ledger)  # type: ignore[arg-type]


def test_bad_resolution_files_are_refused(
    tmp_path: Path, tree: Path, ledger: ExclusionLedger
) -> None:
    good_meta = {
        "pastsearch_resolution_schema": "1",
        "resolution_source": "wayback",
        "key": "urlkey_guess",
    }
    cases = {
        "version.parquet": {"metadata": {**good_meta, "pastsearch_resolution_schema": "2"}},
        "nosource.parquet": {"metadata": {"pastsearch_resolution_schema": "1", "key": "x"}},
        "blank.parquet": {"metadata": {**good_meta, "resolution_source": " "}},
        "columns.parquet": {
            "columns": {"url": "VARCHAR", "evidence_year": "INTEGER", "urlkey": "VARCHAR"}
        },
    }
    for name, kwargs in cases.items():
        rows = RESOLUTION_ROWS
        if "columns" in kwargs:
            rows = [{k: row[k] for k in kwargs["columns"]} for row in RESOLUTION_ROWS]
        path = write_resolutions(tmp_path / "res" / name, rows, **kwargs)
        out = tmp_path / f"out-{name}"
        with pytest.raises(export.ExportError, match=name):
            run(out, tree, ledger, resolutions=path, profile="private")
        assert not out.exists()
    duplicated = write_resolutions(
        tmp_path / "res" / "dup.parquet", RESOLUTION_ROWS + [RESOLUTION_ROWS[1]]
    )
    with pytest.raises(export.ExportError, match="unique"):
        run(tmp_path / "out-dup", tree, ledger, resolutions=duplicated)
    short = [dict(RESOLUTION_ROWS[1], capture_ts="2015")]
    with pytest.raises(export.ExportError, match="usable"):
        run(
            tmp_path / "out-short",
            tree,
            ledger,
            resolutions=write_resolutions(tmp_path / "res" / "short.parquet", short),
        )
    with pytest.raises(export.ExportError, match="does not exist"):
        run(tmp_path / "out-missing", tree, ledger, resolutions=tmp_path / "nothing.parquet")


def test_parts_are_split_by_rows_per_file_and_sorted_for_lookups(
    tmp_path: Path, tree: Path, ledger: ExclusionLedger
) -> None:
    out = tmp_path / "out"
    manifest = run(out, tree, ledger, rows_per_file=1, sample_rows=3)
    rel = [p.relative_to(out).as_posix() for p in parts_of(out)]
    assert rel == [
        "evidence/source=dmoz/year=2015/part-00000.parquet",
        "evidence/source=dmoz/year=2015/part-00001.parquet",
        "evidence/source=wikipedia/year=2009/part-00000.parquet",
        "evidence/source=wikipedia/year=2010/part-00000.parquet",
    ]
    assert [row["url"] for row in exported_rows(out)] == [MUSIC, JAZZ, HISTORY, HISTORY]
    assert [row["url"] for row in sample_of(out)] == [MUSIC, JAZZ, HISTORY]
    assert sample_of(out)[0] == exported_rows(out)[0]
    assert manifest.data["counts"]["rows_written"] == 4
    run(tmp_path / "nosample", tree, ledger, sample_rows=0)
    assert (tmp_path / "nosample" / "sample" / "evidence.jsonl").read_bytes() == b""


def test_the_manifest_has_every_key_and_the_datasheet_its_sections(
    tmp_path: Path, tree: Path, ledger: ExclusionLedger
) -> None:
    out = tmp_path / "out"
    manifest = run(out, tree, ledger, known_biases=["Only one test bias."])
    data = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
    assert data == manifest.to_dict()
    copy = manifest.to_dict()
    copy["counts"]["rows_written"] = -1
    assert manifest.data["counts"]["rows_written"] == 4
    assert set(data) == {
        "format",
        "format_version",
        "profile",
        "created_at",
        "versions",
        "git_commit",
        "inputs",
        "licences",
        "ledger",
        "counts",
        "resolved_fraction",
        "resolved_fractions",
        "date_spans",
        "known_biases",
        "lanes_absent",
        "resolution",
        "files",
        "notes",
    }
    assert data["format"] == "pastsearch-topic-index"
    assert data["format_version"] == "0.2"
    assert data["profile"] == "public"
    assert data["versions"]["evidence_schema"] == 1
    assert data["versions"]["canonicaliser"] == surt.CANONICALISER_VERSION
    assert data["git_commit"] is None
    assert data["ledger"] == {"version": ledger.version(), "freshness": ledger.freshness()}
    assert data["known_biases"] == ["Only one test bias."]
    assert data["resolution"] == {"source": None, "published": False}
    assert data["notes"] == []
    readme = (out / "README.md").read_text(encoding="utf-8")
    assert not readme.startswith("Private export")
    for heading in (
        "## What this is",
        "## Licences and attribution",
        "## What a date means",
        "## Counts",
        "## Known biases",
        "## Exclusions",
        "## Files",
    ):
        assert heading in readme
    assert "Contains data from the DMOZ Open Directory Project, licensed under CC BY 3.0." in readme
    assert "Contains link facts from Wikipedia dumps (CC BY-SA 4.0); no article text." in readme
    assert "existed by that day" in readme
    assert ledger.version() in readme
    assert "Only one test bias." in readme
    # The ledger's origins and prefixes never reach a file.
    for path in out.rglob("*"):
        if path.suffix in (".md", ".json", ".jsonl"):
            text = path.read_text(encoding="utf-8")
            assert "must stay private" not in text
            assert "excluded.example.net" not in text
            assert "\u2014" not in text  # no em dash in a written document


def test_the_export_runs_with_every_socket_refused(
    tmp_path: Path,
    tree: Path,
    ledger: ExclusionLedger,
    resolutions: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class NoSocket:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            raise OSError("the network is off in this test")

    monkeypatch.setattr(socket, "socket", NoSocket)
    manifest = run(
        tmp_path / "out",
        tree,
        ledger,
        sources=sources_with(wayback="yes"),
        resolutions=resolutions,
        publish_resolutions=True,
    )
    assert manifest.data["counts"]["rows_written"] == 4
    assert (tmp_path / "out" / "join" / "topicindex.idx").is_file()


def test_a_data_root_whose_path_looks_like_a_partition_still_reads(
    tmp_path: Path, ledger: ExclusionLedger
) -> None:
    # DuckDB reads "name=value" folders as Hive partitions unless told not to,
    # which would add columns to every evidence file under such a data_root.
    root = tmp_path / "pool=archive"
    schema.write_evidence([make_row(url=MUSIC)], root, source_id="dmoz", input_sha256=SHA_DMOZ)
    manifest = run(tmp_path / "out=public", root, ledger)
    assert manifest.data["counts"]["rows_written"] == 1
    assert parquet_columns(parts_of(tmp_path / "out=public")[0]) == list(schema.column_names())
