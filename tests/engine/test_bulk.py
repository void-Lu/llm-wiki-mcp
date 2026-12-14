from __future__ import annotations

import hashlib
import json
import os
import platform
import sqlite3
import sys
import time
from pathlib import Path

import anyio
import pytest

import engine.bulk as bulk
import engine.index as index_module
import engine.search as search_module
from common.privacy import io_path
from engine.bulk import (
    _read_markdown,
    bulk_import_distill_commit,
    bulk_import_distill_prepare,
    bulk_import_index_first,
    hamming_distance64,
    simhash64,
)
from engine.files import EngineError
from engine.index import IndexStore, documents, tree_meta_fingerprint
from engine.search import SearchEngine, _prepare_hits
from engine.store import Store
from app.cli import main
from eval.bench import stdio_session
from retrieval.retrieval_eval_report import percentile_95


def _files(root: Path) -> dict[str, bytes]:
    return {path.relative_to(root).as_posix(): path.read_bytes() for path in root.rglob("*")
            if path.is_file() and not path.name.endswith("-shm")
            and not (path.name.endswith("-wal") and path.stat().st_size == 0)}


def _deep_path(root: Path) -> Path:
    for index in range(8):
        root /= f"nested-{index}-" + "x" * 30
    return root


def test_simhash_signed_width_and_empty_input():
    assert simhash64("") == 0
    assert -(1 << 63) <= simhash64("token sample") < (1 << 63)
    assert simhash64("!!!") != 0
    assert simhash64("!!!") != simhash64("???")
    assert hamming_distance64(-1, 0) == 64
    assert hamming_distance64(0, 1) == 1


def test_search_fast_paths_skip_hit_preparation_scans():
    class NoScan:
        def execute(self, *_args, **_kwargs):
            raise AssertionError("hit preparation must skip this query")

    hit = {"path": "raw/sources/guide.md", "text": "reference", "tier": "fact"}
    assert _prepare_hits(NoScan(), [hit], "", (), lambda: None, "raw") == [hit]
    assert hit["tier"] == "raw"
    assert _prepare_hits(NoScan(), [], "", (), lambda: None, "active") == []
    active_hit = {"path": "wiki/global/guide.md", "text": "reference", "tier": "fact"}
    assert _prepare_hits(NoScan(), [active_hit], "", (), lambda: None, "active", {"contradicts": {}}) == [active_hit]


def test_tree_metadata_fingerprint_matches_document_suffix_rules(tmp_path):
    vault = tmp_path / "vault"
    wiki = vault / "wiki"
    wiki.mkdir(parents=True)
    (wiki / ".md").write_text("ignored extensionless dotfile", encoding="utf-8")
    (wiki / ".hidden.md").write_text("# Hidden Markdown\n\nIncluded by the Markdown projection.", encoding="utf-8")
    (wiki / "café.md").write_text("# Café\n\nUnicode path fingerprint.", encoding="utf-8")
    IndexStore(vault).rebuild("active")
    with IndexStore(vault).snapshot("active") as conn:
        stored = conn.execute("SELECT val FROM meta_state WHERE key='meta_fingerprint'").fetchone()[0]
    expected = hashlib.sha256(json.dumps(sorted(
        (doc.path, len(doc.data), doc.mtime_ns) for doc in documents(vault, "active")
    ), separators=(",", ":")).encode()).hexdigest()
    assert stored == tree_meta_fingerprint(vault, "active") == expected


def test_cli_bulk_no_copy_rejects_vault_external_source(tmp_path, capsys):
    source = tmp_path / "external"
    vault = tmp_path / "vault"
    source.mkdir()
    vault.mkdir()
    result = main(["bulk-import", str(source), "--mode", "index-first", "--no-copy", "--root", str(vault)])
    assert result == 2
    assert json.loads(capsys.readouterr().out)["code"] == "invalid_raw_path"


def test_bulk_index_dedup_no_copy_preserves_raw_scope_and_boundary(tmp_path, monkeypatch):
    vault = tmp_path / "vault"
    source = vault / "raw" / "sources" / "corpus"
    source.mkdir(parents=True)
    exact = "# Exact\n\nRepeated evidence."
    (source / "exact-a.md").write_text(exact, encoding="utf-8")
    (source / "exact-b.md").write_text(exact, encoding="utf-8")
    (source / "near-a.md").write_text("# Near\n\nNEAR signature a", encoding="utf-8")
    (source / "near-b.md").write_text("# Near\n\nNEAR signature b", encoding="utf-8")
    sibling = vault / "raw/sources/sibling.md"
    sibling.write_text("# Sibling\n\nOutside imported subdirectory.", encoding="utf-8")
    deleted = vault / "raw/sources/deleted.md"
    deleted.write_text("# Deleted\n\nOld indexed row.", encoding="utf-8")
    def fake_simhash(text: str) -> int:
        hash_calls.append(text)
        if "NEAR signature" in text:
            return 0 if text.endswith("a") else 1
        value = int(hashlib.sha256(text.encode()).hexdigest()[:16], 16)
        return value - (1 << 64) if value >= 1 << 63 else value

    hash_calls = []
    monkeypatch.setattr(bulk, "simhash64", fake_simhash)
    IndexStore(vault).rebuild("raw")
    hash_calls.clear()
    (source / "near-a.md").write_text("# Near\n\nNEAR signature c", encoding="utf-8")
    deleted.unlink()
    monkeypatch.setattr("engine.index.documents", lambda *_args, **_kwargs: pytest.fail(
        "publish should reuse the complete raw document snapshot"))
    monkeypatch.setattr("engine.index.tree_meta_fingerprint", lambda *_args, **_kwargs: pytest.fail(
        "publish should fingerprint the documents it already read"))
    result = bulk_import_index_first(source, vault, copy_files=False)
    assert result["imported"] == 2
    assert result["indexed"] == 4
    assert result["exact_duplicates"] == result["simhash_duplicates"] == 1
    assert len(hash_calls) == 3
    with sqlite3.connect(vault / ".llm-wiki/raw.sqlite3") as conn:
        assert conn.execute("SELECT count(*) FROM pages").fetchone()[0] == 5
        assert not conn.execute("SELECT 1 FROM pages WHERE page_path='raw/sources/deleted.md'").fetchone()
        assert conn.execute("SELECT simhash64 FROM pages WHERE page_path='raw/sources/sibling.md'").fetchone()[0] is not None
        assert conn.execute("SELECT simhash64 FROM pages WHERE page_path='raw/sources/corpus/near-a.md'").fetchone()[0] == 1
        assert conn.execute("SELECT simhash64 FROM pages WHERE page_path='raw/sources/corpus/near-b.md'").fetchone()[0] == 1
        stored_meta = conn.execute("SELECT val FROM meta_state WHERE key='meta_fingerprint'").fetchone()[0]
    monkeypatch.undo()
    assert stored_meta == tree_meta_fingerprint(vault, "raw")
    assert sibling.read_text(encoding="utf-8").startswith("# Sibling")
    with pytest.raises(EngineError, match="invalid_raw_path"):
        bulk_import_index_first(tmp_path, vault, copy_files=False)


@pytest.mark.slow
@pytest.mark.benchmark
def test_bulk_index_first_10k_real_simhash_benchmark(tmp_path, record_property):
    vault = tmp_path / "vault"
    source = vault / "raw" / "sources" / "corpus"
    source.mkdir(parents=True)
    for number in range(10_000):
        (source / f"doc-{number:05}.md").write_text(
            f"# Record {number}\n\nDispatch evidence token-{number} with distinct reference details.", encoding="utf-8")
    started = time.perf_counter()
    result = bulk_import_index_first(source, vault, copy_files=False)
    elapsed = time.perf_counter() - started
    assert result["indexed"] == 10_000
    assert elapsed > 0
    record_property("raw_in_place_index_seconds", elapsed)
    record_property("raw_in_place_imported", result["imported"])
    record_property("raw_exact_duplicates", result["exact_duplicates"])
    record_property("raw_simhash_duplicates", result["simhash_duplicates"])
    copy_vault = tmp_path / "copy-vault"
    copy_vault.mkdir()
    copied = bulk_import_index_first(source, copy_vault)
    record_property("raw_cross_directory_copy_seconds", copied["copy_seconds"])
    print(f"10k real SimHash index-first: {elapsed:.3f}s; indexed={result['indexed']}, "
          f"imported={result['imported']}, exact={result['exact_duplicates']}, "
          f"SimHash={result['simhash_duplicates']}; cross-directory copy: {copied['copy_seconds']:.3f}s")

@pytest.mark.slow
def test_engine_recall_and_upsert_p95(tmp_path, record_property):
    vault = tmp_path / "vault"
    vault.mkdir()
    store = Store(vault)
    first = store.execute([{
        "op": "upsert_page", "title": "Latency Note", "slug": "latency-note",
        "content": "# Latency Note\n\nDispatch evidence is measured locally.",
    }])
    assert first["ok"] is True

    search = SearchEngine(vault)
    recall_samples = []
    for _ in range(50):
        started = time.perf_counter()
        assert search.recall("dispatch evidence")["hits"]
        recall_samples.append((time.perf_counter() - started) * 1000)

    upsert_samples = []
    for number in range(50):
        started = time.perf_counter()
        result = store.execute([{
            "op": "upsert_page", "path": "wiki/global/latency-note.md", "title": "Latency Note",
            "content": f"# Latency Note\n\nDispatch evidence sample {number:03d}.",
        }])
        assert result["ok"] is True
        upsert_samples.append((time.perf_counter() - started) * 1000)

    recall_p95 = percentile_95(recall_samples)
    upsert_p95 = percentile_95(upsert_samples)
    record_property("engine_recall_p95_ms", recall_p95)
    record_property("engine_upsert_p95_ms", upsert_p95)
    print(f"engine wiki_recall P95={recall_p95:.3f}ms; wiki_upsert P95={upsert_p95:.3f}ms; n=50 each")
    assert recall_p95 > 0
    assert upsert_p95 > 0


def test_bulk_copy_routes_and_separately_reports_copy_time(tmp_path):
    source = tmp_path / "outside"
    source.mkdir()
    (source / "guide.md").write_bytes(b"\xef\xbb\xbf# Guide\n\nUnique reference material.")
    vault = tmp_path / "vault"
    vault.mkdir()
    result = bulk_import_index_first(source, vault, project="atlas")
    assert result["copy_seconds"] >= 0
    copied = vault / "raw/sources/projects/atlas/guide.md"
    assert copied.is_file()
    assert not copied.read_bytes().startswith(b"\xef\xbb\xbf")


def test_bulk_read_markdown_uses_relative_paths_for_long_windows_paths(tmp_path):
    source = _deep_path(tmp_path / "raw")
    target = source / "guide.md"
    io_path(target).parent.mkdir(parents=True)
    io_path(target).write_text("# Long path\n\nLong path content.", encoding="utf-8")
    assert _read_markdown(source)[0][0] == "guide.md"


@pytest.mark.parametrize("copy_files", [False, True])
def test_bulk_import_handles_long_paths_and_bom(tmp_path, copy_files):
    vault = tmp_path / "vault"
    vault.mkdir()
    if copy_files:
        source = tmp_path / "external"
    else:
        source = vault / "raw/sources"
    source_file = _deep_path(source) / "guide.md"
    io_path(source_file).parent.mkdir(parents=True)
    io_path(source_file).write_bytes(b"\xef\xbb\xbf# Long BOM Guide\n\nLong path import.")
    assert len(str(source_file)) >= 260

    result = bulk_import_index_first(source, vault, copy_files=copy_files)

    assert result["ok"] is True and result["indexed"] == 1
    with IndexStore(vault).snapshot("raw") as conn:
        row = conn.execute("SELECT title FROM pages").fetchone()
        assert row[0] == "Long BOM Guide"
    if copy_files:
        copied = _deep_path(vault / "raw/sources/references") / "guide.md"
        assert len(str(copied)) >= 260
        assert not io_path(copied).read_bytes().startswith(b"\xef\xbb\xbf")
    else:
        assert io_path(source_file).read_bytes().startswith(b"\xef\xbb\xbf")


def test_distill_prepare_commit_resume_and_conflict_report(tmp_path):
    vault = tmp_path / "vault"
    source = vault / "raw/sources/import"
    source.mkdir(parents=True)
    (source / "fact.md").write_text("# Device\n\nSerial marker is blue.", encoding="utf-8")
    prepared = bulk_import_distill_prepare(source, vault, job_id="job-1")
    assert prepared["batches"] == 1
    job = vault / ".llm-wiki/import-jobs/job-1"
    batch = json.loads((job / "batches.jsonl").read_text(encoding="utf-8"))
    assert batch["documents"][0]["path"] == "raw/sources/import/fact.md"
    (job / "staging.jsonl").write_text(json.dumps([
        {"op": "upsert_fact", "path": "wiki/projects/atlas/atlas-device.md", "title": "Atlas Device",
         "project": "atlas", "entity": "device", "fact_key": "serial_marker", "value": "blue marker"},
        {"op": "upsert_fact", "path": "wiki/projects/atlas/atlas-device.md", "title": "Atlas Device",
         "project": "atlas", "entity": "device", "fact_key": "serial_marker", "value": "red marker"},
        {"op": "upsert_page", "path": "wiki/projects/atlas/atlas-device.md", "title": "Atlas Device",
         "project": "atlas", "content": "# Atlas Device\n\nReviewed device summary."},
    ]) + "\n", encoding="utf-8")
    first = bulk_import_distill_commit(vault, job_id="job-1")
    with IndexStore(vault).snapshot("active") as conn:
        assert conn.execute("SELECT count(*) FROM facts WHERE fact_key='serial_marker'").fetchone()[0] == 0
        epoch = conn.execute("SELECT val FROM meta_state WHERE key='write_epoch'").fetchone()[0]
    second = bulk_import_distill_commit(vault, job_id="job-1")
    assert first["conflicts"] == 1 and first["ok"] is False, (first, (job / "conflicts_report.md").read_text())
    assert second["conflicts"] == 1
    assert "Conflicting values" in (job / "conflicts_report.md").read_text(encoding="utf-8")
    assert (job / "committed.jsonl").read_text(encoding="utf-8").splitlines() == ["0"]
    with IndexStore(vault).snapshot("active") as conn:
        assert conn.execute("SELECT val FROM meta_state WHERE key='write_epoch'").fetchone()[0] == epoch
    assert IndexStore(vault).status("active")["page_count"] >= 1


def test_distill_confirmation_required_remains_resumable(tmp_path):
    vault = tmp_path / "vault"
    page = vault / "wiki/global/locked.md"
    page.parent.mkdir(parents=True)
    page.write_text("---\nlocked_fields: [title]\n---\n# Locked\n\nStable content.", encoding="utf-8")
    store = Store(vault)
    store.index.rebuild("active")
    job = vault / ".llm-wiki/import-jobs/job-confirm"
    job.mkdir(parents=True)
    (job / "staging.jsonl").write_text(json.dumps({
        "op": "frontmatter_patch", "path": "wiki/global/locked.md", "frontmatter_patch": {"title": "Changed"},
    }) + "\n", encoding="utf-8")
    result = bulk_import_distill_commit(vault, job_id="job-confirm")
    assert result["conflicts"] == 1
    assert not (job / "committed.jsonl").exists()


@pytest.mark.parametrize(("status", "expected"), [
    ("active", 1), ("accepted", 1), ("resolved", 1), ("superseded", 0), ("deprecated", 0),
])
def test_page_status_controls_distilled_raw_sources_after_write_and_rebuild(tmp_path, status, expected):
    vault = tmp_path / "vault"
    raw = vault / "raw/sources/guide.md"
    raw.parent.mkdir(parents=True)
    raw.write_text("# Guide\n\nThe original source.", encoding="utf-8")
    bulk_import_index_first(raw.parent, vault, copy_files=False)
    store = Store(vault)
    result = store.execute([{
        "op": "upsert_page", "path": "wiki/global/summary.md", "title": "Summary",
        "content": f"---\nstatus: {status}\nsources: [raw/sources/guide.md]\n---\n# Summary\n\nA distilled summary.",
    }])
    assert result["ok"]
    raw_index = vault / ".llm-wiki/raw.sqlite3"
    with sqlite3.connect(raw_index) as conn:
        distilled = conn.execute("SELECT distilled FROM pages WHERE page_path='raw/sources/guide.md'").fetchone()[0]
        assert distilled == expected
        conn.execute("UPDATE pages SET distilled=0 WHERE page_path='raw/sources/guide.md'")
    store.index.rebuild("raw")
    with sqlite3.connect(raw_index) as conn:
        distilled = conn.execute("SELECT distilled FROM pages WHERE page_path='raw/sources/guide.md'").fetchone()[0]
        assert distilled == expected


def test_distilled_source_projection_cache_tracks_source_set_changes(tmp_path):
    vault = tmp_path / "vault"
    raw = vault / "raw/sources/guide.md"
    raw.parent.mkdir(parents=True)
    raw.write_text("# Guide\n\nThe original source.", encoding="utf-8")
    bulk_import_index_first(raw.parent, vault, copy_files=False)
    store = Store(vault)

    def upsert(path: str, content: str) -> None:
        assert store.execute([{
            "op": "upsert_page", "path": path, "content": content,
            "title": "Summary" if path.endswith("summary.md") else "Unrelated",
        }])["ok"]

    upsert("wiki/global/summary.md", "---\nsources: [raw/sources/guide.md]\n---\n# Summary\n\nEvidence.")
    raw_index = vault / ".llm-wiki/raw.sqlite3"
    with sqlite3.connect(raw_index) as conn:
        initial_epoch = int(conn.execute("SELECT val FROM meta_state WHERE key='write_epoch'").fetchone()[0])
        initial_hash = conn.execute("SELECT val FROM meta_state WHERE key='distilled_sources_hash'").fetchone()[0]
        assert conn.execute("SELECT distilled FROM pages WHERE page_path='raw/sources/guide.md'").fetchone()[0] == 1

    upsert("wiki/global/unrelated.md", "# Unrelated\n\nNo source link.")
    with sqlite3.connect(raw_index) as conn:
        assert int(conn.execute("SELECT val FROM meta_state WHERE key='write_epoch'").fetchone()[0]) == initial_epoch

    upsert("wiki/global/summary.md", "---\nstatus: superseded\nsources: [raw/sources/guide.md]\n---\n# Summary\n\nEvidence.")
    with sqlite3.connect(raw_index) as conn:
        assert conn.execute("SELECT val FROM meta_state WHERE key='distilled_sources_hash'").fetchone()[0] != initial_hash
        assert conn.execute("SELECT distilled FROM pages WHERE page_path='raw/sources/guide.md'").fetchone()[0] == 0


def test_raw_fallback_auto_promote_hint_and_zero_writes(tmp_path):
    vault = tmp_path / "vault"
    (vault / "raw/sources").mkdir(parents=True)
    source = vault / "raw/sources/guide.md"
    source.write_text("# Xenon receipt\n\nThe xenon marker is violet.", encoding="utf-8")
    IndexStore(vault).rebuild("active")
    bulk_import_index_first(vault / "raw/sources", vault, copy_files=False)
    search = SearchEngine(vault)
    before = _files(vault)
    first = search.recall("xenon marker violet")
    second = search.recall("xenon marker violet")
    after = _files(vault)
    assert first["scope"] == second["scope"] == "raw"
    assert "promote_hint" not in first["hits"][0]
    assert "_promote_hint_reserve" not in first["hits"][0]
    assert second["hits"][0]["promote_hint"] == "PROMOTE_HINT: hit >=2x; distill key facts via wiki_upsert"
    assert second["hits"][0]["tier"] == "raw_fallback"
    assert second["hits"][0]["promote_hint"] in second["hits"][0]["text"]
    assert before == after


def test_raw_fallback_rejects_partial_common_term_matches(tmp_path):
    Store(tmp_path).execute([{
        "op": "ingest_raw", "path": "raw/sources/manufacturing.md",
        "content": "# Manufacturing Preferences\n\nConfigure work center capacity for manufacturing.",
    }])
    IndexStore(tmp_path).rebuild("active")
    search = SearchEngine(tmp_path)

    result = search.recall("manufacturing capacity planning", raw_fallback=True)

    assert result["hits"] == []


def test_raw_projection_caches_page_term_frequencies(tmp_path, monkeypatch):
    raw = tmp_path / "raw/sources"
    raw.mkdir(parents=True)
    (raw / "a.md").write_text("# Xenon Guide\n\nShared violet marker.", encoding="utf-8")
    (raw / "b.md").write_text("# Other Guide\n\nShared amber marker.", encoding="utf-8")
    index = IndexStore(tmp_path)
    index.rebuild("raw")

    with index.snapshot("raw") as conn:
        projection = index.projection("raw", conn)
        assert index.projection("raw", conn) is projection

    assert projection["page_count"] == 2
    assert projection["term_df"]["shared"] == 2
    assert projection["term_df"]["xenon"] == 1
    assert projection["term_df"].get("missing", 0) == 0

    monkeypatch.setattr(search_module, "_query_term_df", lambda *_: pytest.fail("raw term_df cache was bypassed"))
    search = SearchEngine(tmp_path)
    assert search.recall("shared violet marker", scope="raw", raw_fallback=False)["hits"]

    (tmp_path / "raw/sources/a.md").write_text(
        "# Xenon Guide\n\nFresh orange marker.", encoding="utf-8")
    (tmp_path / "raw/sources/b.md").unlink()
    (tmp_path / "raw/sources/c.md").write_text(
        "# Other Guide\n\nShared amber marker.", encoding="utf-8")
    index.rebuild("raw", force=False)
    with index.snapshot("raw") as conn:
        projection = index.projection("raw", conn)
    assert projection["page_count"] == 2
    assert projection["term_df"].get("shared", 0) == 1
    assert projection["term_df"]["xenon"] == 1
    assert projection["term_df"]["fresh"] == 1

    with sqlite3.connect(index.path("raw")) as conn:
        conn.execute("DELETE FROM meta_state WHERE key='raw_term_df'")
    index.rebuild("raw", force=False)
    with index.snapshot("raw") as conn:
        projection = index.projection("raw", conn)
    assert projection["term_df_cached"] is True
    assert projection["term_df"]["shared"] == 1


def test_raw_skips_relaxed_query_after_sufficient_precise_hits(tmp_path, monkeypatch):
    raw = tmp_path / "raw/sources"
    raw.mkdir(parents=True)
    (raw / "guide.md").write_text(
        "# Violet Marker Guide\n\nThe violet marker guide is the precise source.", encoding="utf-8")
    IndexStore(tmp_path).rebuild("raw")

    monkeypatch.setattr(
        search_module, "relaxed_fts_query",
        lambda _query: pytest.fail("sufficient precise raw hits should skip relaxed OR search"),
    )
    result = SearchEngine(tmp_path).recall(
        "violet marker guide", scope="raw", raw_fallback=False, limit=1)

    assert [hit["path"] for hit in result["hits"]] == ["raw/sources/guide.md"]


def test_raw_skips_relaxed_query_after_confident_identifier_match(tmp_path, monkeypatch):
    raw = tmp_path / "raw/sources/guide.md"
    raw.parent.mkdir(parents=True)
    raw.write_text(
        "# Ticket Reference\n\nCASE-824 is the ticket marker for these details.", encoding="utf-8")
    IndexStore(tmp_path).rebuild("raw")

    monkeypatch.setattr(
        search_module, "relaxed_fts_query",
        lambda _query: pytest.fail("a high-confidence raw identifier hit should skip relaxed OR search"),
    )
    result = SearchEngine(tmp_path).recall(
        "CASE-824 ticket marker details", scope="raw", raw_fallback=False, limit=1)

    assert [hit["path"] for hit in result["hits"]] == ["raw/sources/guide.md"]


def test_recall_rejects_candidates_missing_most_rare_query_terms(tmp_path):
    Store(tmp_path).execute([{
        "op": "upsert_page", "path": "wiki/global/xenon-guide.md", "title": "Xenon Guide",
        "content": "# Xenon Guide\n\nThe xenon marker is visible.",
    }])
    search = SearchEngine(tmp_path)
    result = search.recall("xenon marker missingtoken", raw_fallback=False)

    assert result["hits"] == []


def test_raw_promotion_hint_is_budgeted_only_when_shown(tmp_path):
    content = "# Xenon Note\n\nThe xenon marker is violet. " + "padding word with details. " * 90
    Store(tmp_path).execute([{
        "op": "ingest_raw", "path": f"raw/sources/note-{number}.md", "content": content,
    } for number in range(2)])
    IndexStore(tmp_path).rebuild("active")
    search = SearchEngine(tmp_path)

    first = search.recall("xenon marker violet", raw_fallback=True, limit=2, budget=1200)
    second = search.recall("xenon marker violet", raw_fallback=True, limit=2, budget=1200)

    assert first["hits"] and second["hits"]
    assert all("_promote_hint_reserve" not in hit for hit in first["hits"] + second["hits"])
    assert all("promote_hint" not in hit for hit in first["hits"])
    assert any(hit.get("promote_hint") for hit in second["hits"])
    hinted = [hit for hit in second["hits"] if hit.get("promote_hint")]
    assert len(hinted[0]["text"]) < len(content)
    for hit in second["hits"]:
        if hint := hit.get("promote_hint"):
            assert hit["text"].endswith(f"\n\n{hint}")
    assert len(json.dumps(second["hits"], ensure_ascii=False).encode()) <= 1200


def test_raw_fallback_without_raw_index_returns_normal_no_match(tmp_path):
    store = Store(tmp_path)
    store.execute([{
        "op": "upsert_page", "title": "Existing Note", "slug": "existing-note",
        "content": "# Existing Note\n\nA known active page.",
    }])
    assert not store.index.path("raw").exists()
    result = SearchEngine(tmp_path).recall("unknown unique phrase")
    assert result == {"ok": True, "scope": "active", "hits": [], "code": "no_match"}


def test_raw_hit_clears_active_rejection_state(tmp_path, monkeypatch):
    raw_path = IndexStore(tmp_path).path("raw")
    raw_path.parent.mkdir(parents=True)
    raw_path.touch()
    search = SearchEngine(tmp_path)

    def fake_recall(scope, *_args):
        if scope == "active":
            return [], True
        return [{"path": "raw/sources/guide.md", "title": "Guide", "text": "Found raw evidence.",
                 "content_hash": "a" * 64, "tier": "raw_fallback", "status": "active", "distilled": 1}], False

    monkeypatch.setattr(search, "_recall", fake_recall)
    result = search.recall("raw evidence")
    assert result["ok"] and result["scope"] == "raw" and result["hits"]
    assert result.get("code") is None


def test_exact_fact_keys_preserve_same_page_hits_and_exact_page_text(tmp_path):
    store = Store(tmp_path)
    page = {"op": "upsert_page", "title": "Device Notes", "slug": "device-notes",
            "content": "# Device Notes\n\nThe device summary is available."}
    result = store.execute([
        page,
        {"op": "upsert_fact", "path": "wiki/global/device-notes.md", "entity": "device",
         "fact_key": "serial_marker", "value": "violet label"},
        {"op": "upsert_fact", "path": "wiki/global/device-notes.md", "entity": "sensor",
         "fact_key": "serial_marker", "value": "blue label"},
    ])
    assert result["ok"]
    search = SearchEngine(tmp_path)
    facts = search.recall("serial_marker", limit=5)["hits"]
    assert len(facts) == 2 and {hit["short_id"] for hit in facts} == {"M-001", "M-002"}
    page_hit = search.recall("P-001")["hits"][0]
    assert "device summary is available" in page_hit["text"]


def test_v4_incomplete_index_is_rejected_then_rebuilt_without_stale_aliases(tmp_path):
    store = Store(tmp_path)
    store.execute([{
        "op": "upsert_page", "title": "Schema Note", "slug": "schema-note",
        "content": "# Schema Note\n\nRebuild source content.",
    }])
    with sqlite3.connect(store.index.path("active")) as conn:
        conn.execute("ALTER TABLE pages DROP COLUMN distilled")
        conn.execute("INSERT INTO entity_aliases VALUES('', 'stale alias', 'wiki/global/schema-note.md', '', '', NULL)")
        conn.execute("PRAGMA user_version=4")
    with pytest.raises(EngineError, match="index_incompatible"):
        store.index.status("active")
    store.index.rebuild("active", force=False)
    with store.index.snapshot("active") as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 4
        assert not conn.execute("SELECT 1 FROM entity_aliases WHERE alias_norm='stale alias'").fetchone()
        assert any(row[2] == "pages" for row in conn.execute("PRAGMA foreign_key_list(facts)"))


def test_raw_metadata_freshness_tradeoff_and_strict_content_check(tmp_path):
    vault = tmp_path / "vault"
    source = vault / "raw/sources/doc.md"
    source.parent.mkdir(parents=True)
    source.write_text("# Before\n\nSame-size text.", encoding="utf-8")
    bulk_import_index_first(source.parent, vault, copy_files=False)
    index = IndexStore(vault)
    with index.snapshot("raw") as conn:
        before_stat = source.stat()
        source.write_text("# Before\n\nSame-size edit!", encoding="utf-8")
        os.utime(source, ns=(before_stat.st_atime_ns, before_stat.st_mtime_ns))
        assert index.fresh("raw", conn, lambda: None, metadata_only=True)
        assert not index.fresh("raw", conn, lambda: None)


@pytest.mark.slow
@pytest.mark.benchmark
def test_10k_raw_recall_and_upsert_p95_engine_and_stdio(tmp_path, record_property):
    vault = tmp_path / "latency-vault"
    source = vault / "raw/sources/corpus"
    source.mkdir(parents=True)
    for number in range(10_000):
        marker = "Quasartoken" if number == 9_999 else "Commonarchive"
        (source / f"doc-{number:05}.md").write_text(
            f"# Corpus {number}\n\n{marker} itemnumber{number:05} archived research details.", encoding="utf-8")
    bulk_import_index_first(source, vault, copy_files=False)
    with IndexStore(vault).snapshot("raw") as conn:
        published_meta = conn.execute("SELECT val FROM meta_state WHERE key='meta_fingerprint'").fetchone()[0]
    assert tree_meta_fingerprint(vault, "raw") == published_meta
    store = Store(vault)
    page = {"op": "upsert_page", "path": "wiki/global/latency-probe.md", "title": "Latency Probe",
            "content": "# Latency Probe\n\nActive query probe."}
    assert store.execute([page])["ok"]
    cold_queries = [f"Commonarchive itemnumber{number:05} archived research" for number in range(50)]
    assert len(set(cold_queries)) == 50
    search = SearchEngine(vault)
    freshness_samples = []
    scandir_samples = []
    stat_samples = []
    for _ in range(50):
        started = time.perf_counter()
        tree_meta_fingerprint(vault, "raw")
        freshness_samples.append((time.perf_counter() - started) * 1000)
        started = time.perf_counter()
        with os.scandir(io_path(source)) as entries:
            children = list(entries)
        scandir_samples.append((time.perf_counter() - started) * 1000)
        started = time.perf_counter()
        assert sum(entry.stat(follow_symlinks=False).st_size for entry in children) > 0
        stat_samples.append((time.perf_counter() - started) * 1000)
    recall_samples = []
    for query in cold_queries:
        started = time.perf_counter()
        result = search.recall(query, limit=1)
        recall_samples.append((time.perf_counter() - started) * 1000)
        assert result["scope"] == "raw" and result["hits"]
    assert len(search._recall_cache) == 100
    upsert_samples = []
    for number in range(50):
        started = time.perf_counter()
        result = store.execute([{**page, "content": f"# Latency Probe\n\nActive query sample {number:03}."}])
        upsert_samples.append((time.perf_counter() - started) * 1000)
        assert result["ok"]

    async def stdio_samples():
        async with stdio_session(vault) as (session, _):
            recalls = []
            for query in cold_queries:
                started = time.perf_counter()
                result = await session.call_tool("wiki_recall", {
                    "query": query, "limit": 1, "format": "json",
                }, read_timeout_seconds=45)
                recalls.append((time.perf_counter() - started) * 1000)
                assert not result.is_error and result.structured_content["hits"]
            upserts = []
            for number in range(50):
                started = time.perf_counter()
                result = await session.call_tool("wiki_upsert", {
                    "ops": [{**page, "content": f"# Latency Probe\n\nStdio query sample {number:03}."}],
                }, read_timeout_seconds=45)
                upserts.append((time.perf_counter() - started) * 1000)
                assert not result.is_error and result.structured_content["ok"]
            return recalls, upserts

    stdio_recall, stdio_upsert = anyio.run(stdio_samples)
    metrics = {
        "raw_tree_meta_fingerprint_p95_ms": percentile_95(freshness_samples),
        "raw_scandir_p95_ms": percentile_95(scandir_samples),
        "raw_direntry_stat_p95_ms": percentile_95(stat_samples),
        "engine_recall_p95_ms": percentile_95(recall_samples),
        "engine_upsert_p95_ms": percentile_95(upsert_samples),
        "stdio_recall_p95_ms": percentile_95(stdio_recall),
        "stdio_upsert_p95_ms": percentile_95(stdio_upsert),
    }
    for key, value in metrics.items():
        record_property(key, value)
    engine_worst = max(enumerate(recall_samples), key=lambda item: item[1])
    stdio_worst = max(enumerate(stdio_recall), key=lambda item: item[1])
    environment = f"{platform.platform()} | Python {sys.version.split()[0]} | SQLite {sqlite3.sqlite_version}"
    record_property("cold_multiterm_environment", environment)
    record_property("engine_recall_worst_sample", engine_worst[0])
    record_property("engine_recall_worst_ms", engine_worst[1])
    record_property("stdio_recall_worst_sample", stdio_worst[0])
    record_property("stdio_recall_worst_ms", stdio_worst[1])
    print("10k raw P95 n=50: " + "; ".join(f"{key}={value:.3f}ms" for key, value in metrics.items()))
    print(f"cold multi-term engine worst sample={engine_worst[0]} {engine_worst[1]:.3f}ms; "
          f"stdio worst sample={stdio_worst[0]} {stdio_worst[1]:.3f}ms; {environment}")
    assert all(value > 0 for value in metrics.values())
    assert metrics["engine_recall_p95_ms"] <= 64
    assert metrics["stdio_recall_p95_ms"] <= 70
    assert metrics["engine_upsert_p95_ms"] <= 36
    assert metrics["stdio_upsert_p95_ms"] <= 44


@pytest.mark.slow
@pytest.mark.benchmark
def test_10k_active_metadata_fast_hot_recall_has_zero_scans_under_15ms(tmp_path, monkeypatch, record_property):
    vault = tmp_path / "active-10k"
    pages = vault / "wiki/global"
    pages.mkdir(parents=True)
    for number in range(10_000):
        (pages / f"doc-{number:05}.md").write_text(
            f"# Document {number}\n\nHotmarker indexed page {number}.", encoding="utf-8")
    raw = vault / "raw/sources/source.md"
    raw.parent.mkdir(parents=True)
    raw.write_text("# Raw source\n\nRawmarker content.", encoding="utf-8")
    IndexStore(vault).rebuild("active", "raw")
    search = SearchEngine(vault, freshness_mode="metadata_fast")
    assert search.recall("hotmarker", limit=1, raw_fallback=False)["hits"]
    assert search.recall("rawmarker", scope="raw", raw_fallback=False)["hits"]

    scandir_calls = 0
    original_scandir = os.scandir

    def count_scandir(path):
        nonlocal scandir_calls
        scandir_calls += 1
        return original_scandir(path)

    monkeypatch.setattr(index_module.os, "scandir", count_scandir)
    monkeypatch.setattr(index_module, "tree_meta_fingerprint", lambda *_a, **_k: pytest.fail("hot metadata scan"))
    monkeypatch.setattr(index_module, "tree_fingerprint", lambda *_a, **_k: pytest.fail("hot content scan"))
    samples = []
    for _ in range(50):
        started = time.perf_counter()
        assert search.recall("hotmarker", limit=1, raw_fallback=False)["hits"]
        samples.append((time.perf_counter() - started) * 1000)
        assert search.recall("rawmarker", scope="raw", raw_fallback=False)["hits"]
    p50, p95 = sorted(samples)[24], percentile_95(samples)
    record_property("active_10k_recall_p95_ms", p95)
    record_property("active_10k_recall_p50_ms", p50)
    print(f"10k active hot recall n=50: p50={p50:.3f}ms p95={p95:.3f}ms os.scandir={scandir_calls}")
    assert scandir_calls == 0
    assert p95 < 15.0
