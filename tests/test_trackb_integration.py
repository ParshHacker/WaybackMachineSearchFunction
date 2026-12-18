"""Cross-owner checks the parallel Track B build could not run (TRACKB_CONTRACT section 19 item 7).

Each owner tested its hand-offs with stand-ins; these tests join the real
modules: (a) sources with the default writer feed the schema and a public
export, (b) census.join_to_cdx feeds export, (c) eval.gold.holdout_ids feeds
sources.wikipedia, (d) packer and verify accept a real ai.profile.Profile,
(e) LLM over an eval cassette, (f) the two simhash copies, (g) one result for
both capture spellings, (h) a held-out evidence row in a Hit stops scoring.
All offline, on invented data.
"""

from __future__ import annotations

import io
import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import duckdb
import httpx
import pytest
from warcio.statusandheaders import StatusAndHeaders
from warcio.warcwriter import WARCWriter

from pastsearch import cite, licences, textsig
from pastsearch.ai import packer
from pastsearch.ai.llm import LLM, LLMUnavailable
from pastsearch.ai.profile import Profile, load_all
from pastsearch.ai.verify import LLMJudgeBackend, MiniCheckBackend, Verifier
from pastsearch.eval import gold, run
from pastsearch.eval.cassette import CassetteMiss, CassetteTransport, RecordingTransport
from pastsearch.ledger import ExclusionLedger
from pastsearch.models import Hit, Page
from pastsearch.openexport import cluster
from pastsearch.sources import dmoz, wikipedia
from pastsearch.topicindex import census, export, extract_job, schema
from pastsearch.trailfile import Trail, TrailPointer, export_trail
from tests import eval_helpers as h
from tests.helpers import FakeClock

FIXTURES = Path(__file__).resolve().parent / "fixtures"
DMOZ = FIXTURES / "sources_dmoz_content.rdf.u8"
ARTICLES = FIXTURES / "sources_wiki_articles.jsonl"
HELD_OUT = "enwiki:12345"
DMOZ_DAY = "2015-03-27"


def _read_parquet(folder: Path) -> list[dict[str, Any]]:
    """Every row of every Parquet file under ``folder``, read back from disk."""
    files = sorted(path.as_posix() for path in folder.rglob("*.parquet"))
    assert files, f"no Parquet file under {folder}"
    con = duckdb.connect(":memory:")
    try:
        cursor = con.execute(
            "SELECT * FROM read_parquet(?, hive_partitioning = false, union_by_name = true)",
            [files],
        )
        names = [column[0] for column in cursor.description]
        return [dict(zip(names, row, strict=True)) for row in cursor.fetchall()]
    finally:
        con.close()


def _gold_with_one_held_out_article(folder: Path) -> Path:
    folder.mkdir(parents=True)
    known = [
        {"id": "k1", "wiki": "enwiki", "page_id": 12345},
        {"id": "k2", "wiki": "enwiki", "page_id": 100, "holdout": False},
    ]
    (folder / "known_items.jsonl").write_text(
        "".join(json.dumps(item) + "\n" for item in known), encoding="utf-8", newline="\n"
    )
    return folder


@pytest.fixture
def ledger(tmp_path: Path, clock: FakeClock) -> Iterator[ExclusionLedger]:
    with ExclusionLedger(tmp_path / "ledger.db", clock=clock) as led:
        led.add("http://blocked.example.com/", reason="legal")
        yield led


@pytest.fixture
def evidence_root(tmp_path: Path, ledger: ExclusionLedger) -> Path:
    """DMOZ and Wikipedia evidence written by the sources' own default writer."""
    root = tmp_path / "data"
    held = gold.holdout_ids(_gold_with_one_held_out_article(tmp_path / "gold"))
    assert held == frozenset({HELD_OUT})  # (c) the gold folder names the article
    listed = dmoz.ingest(DMOZ, root, is_excluded=ledger.is_excluded, snapshot_date=DMOZ_DAY)
    cited = wikipedia.ingest_citations(
        ARTICLES, root, holdout_ids=held, is_excluded=ledger.is_excluded
    )
    assert listed.files and cited.files
    assert cited.skipped.get("holdout") == 1
    return root


# ------------------------------------------------------------- (a), (b), (c)


def test_a_c_sources_write_rows_the_schema_accepts_and_skip_the_held_out_article(
    evidence_root: Path,
) -> None:
    rows = _read_parquet(evidence_root / "evidence")
    for row in rows:
        assert schema.validate_row(row)["url"] == row["url"]
    assert {row["source_id"] for row in rows} == {"dmoz", "wikipedia"}
    assert all(row["source_item"] != HELD_OUT for row in rows)
    assert all("example.com/gold" not in row["url"] for row in rows)  # the held-out page's cite
    assert any(row["source_item"] == "dewiki:12345" for row in rows)  # another wiki's page 12345
    assert all("blocked.example.com" not in row["url"] for row in rows)  # excluded at ingest


def test_a_a_public_export_of_source_rows_re_read_from_disk_is_clean(
    evidence_root: Path, ledger: ExclusionLedger, tmp_path: Path, clock: FakeClock
) -> None:
    ledger.add("http://example.com/a", reason="owner_request")  # excluded after ingest
    sources = licences.load_sources()
    sources["wikipedia"] = {**sources["wikipedia"], "redistributable": "no"}
    manifest = export.export(
        tmp_path / "out", data_root=evidence_root, exclusions=ledger, sources=sources, clock=clock
    )
    rows = _read_parquet(tmp_path / "out")
    assert rows, "the public export holds no row"
    assert {row["source_id"] for row in rows} == {"dmoz"}  # wikipedia is not redistributable here
    for row in rows:
        assert not ledger.is_excluded(row["url"]), row["url"]
        assert licences.redistributable(row["source_id"], sources)
        assert set(row) == set(schema.column_names())
        schema.validate_row(row)
    assert all(row["url"] != "http://example.com/a" for row in rows)
    assert manifest.path.is_file()


def test_b_the_census_join_feeds_the_export(
    evidence_root: Path, ledger: ExclusionLedger, tmp_path: Path, clock: FakeClock
) -> None:
    rows = _read_parquet(evidence_root / "evidence")
    band = next(row for row in rows if row["url"] == "http://www.example.com/band/")
    fields = {"url": band["url"], "mime": "text/html", "status": "200", "digest": "AAAABBBB"}
    cdxj = tmp_path / "captures.cdxj"
    cdxj.write_text(
        f"{band['urlkey_guess']} 20150301000000 {json.dumps(fields)}\n",
        encoding="utf-8",
        newline="\n",
    )
    evidence_files = sorted((evidence_root / "evidence").rglob("*.parquet"))
    resolutions = tmp_path / "resolutions.parquet"
    joined = census.join_to_cdx(evidence_files, [cdxj], resolutions)
    assert joined["resolved"] == 1
    export.export(
        tmp_path / "private",
        data_root=evidence_root,
        exclusions=ledger,
        profile="private",
        resolutions=resolutions,
        clock=clock,
    )
    exported = [row for row in _read_parquet(tmp_path / "private") if row["url"] == band["url"]]
    assert exported
    for row in exported:
        assert (row["urlkey"], row["capture_ts"], row["digest"]) == (
            band["urlkey_guess"],
            "20150301000000",
            "AAAABBBB",
        )
        assert row["resolved"] is True


def test_b_a_name_value_folder_in_the_data_path_never_replaces_a_column(
    tmp_path: Path, ledger: ExclusionLedger
) -> None:
    # Reported by topicindex-export: DuckDB reads "url=odd" in a path as a column
    # "url" unless hive_partitioning is off, and the join then resolved every row as "odd".
    root = tmp_path / "url=odd" / "data"
    dmoz.ingest(DMOZ, root, is_excluded=ledger.is_excluded, snapshot_date=DMOZ_DAY)
    files = sorted((root / "evidence").rglob("*.parquet"))
    fields = {"url": "http://www.example.com/band/", "mime": "text/html", "status": "200"}
    cdxj = tmp_path / "captures.cdxj"
    cdxj.write_text(
        f"com,example)/band 20150301000000 {json.dumps({**fields, 'digest': 'AAAA'})}\n",
        encoding="utf-8",
        newline="\n",
    )
    resolutions = tmp_path / "resolutions.parquet"
    joined = census.join_to_cdx(files, [cdxj], resolutions)
    urls = {row["url"] for row in _read_parquet(root / "evidence")}
    assert joined["wanted"] == len(urls) > 1
    con = duckdb.connect(":memory:")
    try:
        resolved = con.execute(
            "SELECT url FROM read_parquet(?, hive_partitioning = false)", [resolutions.as_posix()]
        ).fetchall()
    finally:
        con.close()
    assert resolved == [("http://www.example.com/band/",)]


def test_b_no_writer_or_reader_takes_a_column_from_a_name_value_folder(
    evidence_root: Path, ledger: ExclusionLedger, tmp_path: Path, clock: FakeClock
) -> None:
    # DuckDB's read_json and read_csv guess hive partitions as read_parquet does,
    # so every JSONL-to-Parquet writer and the urlkeys CSV need the setting too.
    odd = tmp_path / "url=odd"
    export.export(odd / "out", data_root=evidence_root, exclusions=ledger, clock=clock)
    assert "odd" not in {row["url"] for row in _read_parquet(odd / "out")}

    warc = tmp_path / "crawl.warc.gz"
    with open(warc, "wb") as handle:
        writer = WARCWriter(handle, gzip=True)
        http = StatusAndHeaders("200 OK", [("Content-Type", "text/html")], protocol="HTTP/1.1")
        writer.write_record(
            writer.create_warc_record(
                "http://example.com/kites",
                "response",
                payload=io.BytesIO(b"<html><head><title>Kites</title></head></html>"),
                http_headers=http,
                warc_headers_dict={"WARC-Date": "2009-05-01T12:00:00Z"},
            )
        )
    assert extract_job.run([warc], odd / "job")["rows"] == 1
    assert [row["url"] for row in _read_parquet(odd / "job" / "rows")] == [
        "http://example.com/kites"
    ]

    band = "http://www.example.com/band/"
    keys = odd / "urlkeys.csv"
    keys.write_text(f'url,urlkey\n{band},"com,example)/band"\n', encoding="utf-8", newline="\n")
    fields = {"url": band, "mime": "text/html", "status": "200", "digest": "AAAA"}
    cdxj = tmp_path / "captures.cdxj"
    cdxj.write_text(
        f"com,example)/band 20150301000000 {json.dumps(fields)}\n", encoding="utf-8", newline="\n"
    )
    files = sorted((evidence_root / "evidence").rglob("*.parquet"))
    resolutions = tmp_path / "by-csv.parquet"
    assert census.join_to_cdx(files, [cdxj], resolutions, urlkeys_path=keys)["resolved"] == 1
    assert [row["url"] for row in _read_parquet_file(resolutions)] == [band]


def _read_parquet_file(path: Path) -> list[dict[str, Any]]:
    con = duckdb.connect(":memory:")
    try:
        cursor = con.execute(
            "SELECT * FROM read_parquet(?, hive_partitioning = false)", [path.as_posix()]
        )
        names = [column[0] for column in cursor.description]
        return [dict(zip(names, row, strict=True)) for row in cursor.fetchall()]
    finally:
        con.close()


# ------------------------------------------------------------------ (d), (e)


@pytest.fixture(scope="module")
def profiles() -> dict[str, Profile]:
    return load_all()


def _tokens(text: str) -> int:
    return len(text.split())


def test_d_the_packer_accepts_a_real_profile(profiles: dict[str, Profile]) -> None:
    librarian = profiles["local-16gb-qwen3.5-9b"]
    page = Page(
        url="http://example.com/widgets",
        host="",
        source="wayback",
        capture_ts="2005-03-10T12:00:00Z",
        dateline="2005-03-01",
        date_basis="dateline",
    )
    record = {**Hit(page=page, lane="wayback", score=1.0).to_dict(), "text": "Widgets are handy."}
    packed = packer.pack(
        [record], librarian, "What did people say about widgets?", mode="local",
        count_tokens=_tokens, window=("2005", "2005"),
    )  # fmt: skip
    assert packed.tokens_used <= librarian.context.evidence_budget_tokens
    assert packed.record_map["E-1"]["label"] == "P1"
    assert packed.dropped == []


def test_d_verify_builds_from_real_profiles(profiles: dict[str, Profile]) -> None:
    verifier_id = profiles["local-16gb-qwen3.5-9b"].citation.verifier_profile_id
    minicheck = Verifier.from_profile(profiles[verifier_id], supported=0.5, partial=0.25)
    assert isinstance(minicheck.backend, MiniCheckBackend)
    transport = httpx.MockTransport(lambda request: httpx.Response(500))
    judge = Verifier.from_profile(
        profiles["local-16gb-qwen3.5-9b"],
        llm_factory=lambda profile: LLM(profile, mode="local", transport=transport),
    )
    assert isinstance(judge.backend, LLMJudgeBackend)


def _completion(request: httpx.Request) -> httpx.Response:
    message = {"role": "assistant", "content": "Widgets were handy in 2005."}
    body = {
        "id": "x",
        "model": "example-model",
        "choices": [{"index": 0, "message": message, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 5, "completion_tokens": 6, "total_tokens": 11},
    }
    return httpx.Response(200, json=body)


def test_e_the_llm_replays_a_cassette_and_a_miss_is_never_model_unavailable(
    profiles: dict[str, Profile], tmp_path: Path
) -> None:
    librarian = profiles["local-16gb-qwen3.5-9b"]
    tape = tmp_path / "cassette.jsonl"
    asked = [{"role": "user", "content": "What did people say about widgets?"}]
    recorder = RecordingTransport(httpx.MockTransport(_completion), tape)
    recorded = LLM(librarian, mode="local", transport=recorder).chat(asked)
    replay = LLM(librarian, mode="local", transport=CassetteTransport(tape))
    assert replay.chat(asked).content == recorded.content == "Widgets were handy in 2005."
    other = [{"role": "user", "content": "A question nobody recorded."}]
    with pytest.raises(CassetteMiss) as caught:
        replay.chat(other)
    assert not isinstance(caught.value, LLMUnavailable)


# ----------------------------------------------------------------------- (f)

VECTOR_A = (
    "The quick brown fox jumps over the lazy dog near the old mill by the river bank on a "
    "sunny day in early spring while children play"
)
VECTORS = [
    (VECTOR_A, 0x4A845F79D7B22CE1),
    (VECTOR_A.upper(), 0x4A845F79D7B22CE1),
    ("Hello", 0xA7B6EDA801E5347D),
    ("one two three four", 0x197B7AA56DB71AD2),
    ("", None),
    (VECTOR_A.replace("sunny", "rainy"), 0x4894D970DF922CE1),
    (VECTOR_A.replace("children", "tree"), 0x4A8C4F79DFB22CE1),
    ("door" + VECTOR_A[3:], 0x42845D7BF7B22CE1),
]


@pytest.mark.parametrize(("text", "expected"), VECTORS)
def test_f_both_simhash_copies_give_the_contract_vectors(text: str, expected: int | None) -> None:
    # One function since the merge: the packer and the clusterer both use textsig's.
    assert cluster.simhash64 is textsig.simhash64 is packer.simhash64
    assert cluster.hamming is textsig.hamming is packer.hamming
    assert not hasattr(packer, "_simhash64") and not hasattr(packer, "_hamming")
    assert textsig.simhash64(text) == cluster.simhash64(text) == expected
    if expected is not None:
        base = 0x4A845F79D7B22CE1
        assert textsig.hamming(base, expected) == cluster.hamming(base, expected)


# ----------------------------------------------------------------------- (g)


def _hit_dict(capture_ts: str) -> dict[str, Any]:
    page = Page(
        url="http://example.org/notes",
        host="",
        source="wayback",
        title="Example notes",
        capture_ts="2005-07-04T08:00:00Z",
        dateline="2005-07-01",
        date_basis="dateline",
        digest="ABCDEFGHIJKLMNOPQRSTUVWXYZ234567",
    )
    data = Hit(page=page, lane="wayback", score=1.0).to_dict()
    assert data["capture_ts"] == "2005-07-04T08:00:00Z"  # what the store writes
    return {**data, "capture_ts": capture_ts}


ISO, TS14 = "2005-07-04T08:00:00Z", "20050704080000"


@pytest.mark.parametrize("fmt", ["csl", "bibtex", "text"])
def test_g_cite_reads_both_capture_spellings_alike(fmt: str) -> None:
    assert cite.cite([_hit_dict(ISO)], fmt, accessed="2026-12-15") == cite.cite(
        [_hit_dict(TS14)], fmt, accessed="2026-12-15"
    )


@pytest.mark.parametrize("fmt", ["json", "csv", "markdown", "cite"])
def test_g_trailfile_reads_both_capture_spellings_alike(fmt: str) -> None:
    def trail(capture_ts: str) -> Trail:
        data = _hit_dict(capture_ts)
        pointer = TrailPointer(
            url=data["url"],
            capture_ts=data["capture_ts"],
            digest=data["digest"],
            source_id=data["source"],
            title=data["title"],
        )
        return Trail(name="widgets", pointers=[pointer], created_at="2026-12-15T00:00:00Z")

    written = export_trail(trail(ISO), fmt)
    assert written == export_trail(trail(TS14), fmt)
    assert TS14 in written or fmt in ("cite",)


def test_g_the_packer_and_doc_id_read_both_capture_spellings_alike(
    profiles: dict[str, Profile],
) -> None:
    librarian = profiles["local-16gb-qwen3.5-9b"]

    def packed(capture_ts: str) -> packer.Packed:
        record = {**_hit_dict(capture_ts), "text": "The price was low."}
        return packer.pack(
            [record], librarian, "What did the shop say?", mode="local", count_tokens=_tokens
        )

    iso, ts14 = packed(ISO), packed(TS14)
    assert iso.messages == ts14.messages
    assert iso.tokens_used == ts14.tokens_used
    with_key = {"urlkey": "org,example)/notes"}
    assert gold.doc_id({**_hit_dict(ISO), **with_key}) == "org,example)/notes|20050704080000"
    assert gold.doc_id({**_hit_dict(ISO), **with_key}) == gold.doc_id(
        {**_hit_dict(TS14), **with_key}
    )
    assert gold.doc_id(_hit_dict(ISO)) == gold.doc_id(_hit_dict(TS14))


# ----------------------------------------------------------------------- (h)


def test_h_a_hit_built_from_a_held_out_evidence_row_stops_scoring(tmp_path: Path) -> None:
    gold_dir = h.write_toy_gold(tmp_path / "gold")
    snapshots = tmp_path / "snapshots"
    h.write_toy_snapshot(snapshots)

    def system(item: gold.Item) -> dict[str, Any]:
        result = h.toy_system(item)
        if item.id == "g001":
            row = {"url": "http://example.com/gold", "label": "Held Out", "source_item": HELD_OUT}
            page = Page(url=row["url"], host="", source="wikipedia")
            from_evidence = Hit(
                page=page,
                lane="wikipedia",
                evidence_date="2012-01-01",
                evidence_basis="citation",
                evidence_count=1,
                extra={"topic_label": row["label"], "source_item": row["source_item"]},
            ).to_dict()
            assert from_evidence["extra"]["source_item"] == HELD_OUT  # kept by scrub_identifiers
            # The run record itself does not say where it came from: only the Hit does.
            result["records"]["r4"] = h.record(row["url"], None, None, None, source="wikipedia")
            result["hits"].append({**from_evidence, "id": "r4"})
        return result

    folder = run.run_items(
        gold.load_gold(gold_dir),
        system,
        tmp_path / "runs",
        run_id="run-1",
        mode="extractive",
        snapshot_id=h.SNAPSHOT_ID,
        clock=FakeClock(),
    )
    with pytest.raises(run.HoldoutLeak, match="g001"):
        run.score_run(folder, gold_dir, snapshots, clock=FakeClock(), n_boot=10)
