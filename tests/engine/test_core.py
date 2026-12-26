from __future__ import annotations

import ast
from concurrent.futures import ThreadPoolExecutor
import errno
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
from threading import Event, get_ident
from pathlib import Path

import pytest

import app.server as server_module
from archive.archive_manifest import content_hash, write_manifest
from archive.archive_models import ArchiveAttachment, ArchiveItem, ArchiveManifest
from common.privacy import Privacy, io_path
from common.privacy_policy import LocatorError
from engine.archive import bundles
from engine.files import EngineError, digest, read, replace, scan, stage
from engine import index as index_module
from engine.index import INDEX_SCHEMA_VERSION, SCOPES, IndexStore, tree_fingerprint
from engine.markdown import parse, render
from engine.search import (
    SearchEngine, _anchor_score, _deduplicate_hits, _has_specific_query_match,
    _exact_code_expression, _has_structured_query_match, _structured_code_rank,
    _has_strong_query_identifier_match,
)
from engine.specs import export_specs, is_placeholder_spec
import engine.search as search_module
from engine.store import Store
from runtime.config import EngineConfig
from app.server import _validate_ops

PAGE = {"op": "upsert_page", "path": "wiki/global/receiving-procedure.md", "title": "Receiving Procedure",
        "content": "# Receiving Procedure\n\n## Checklist\n\nCheck the dispatch evidence."}
FACT = {"op": "upsert_fact", "title": "Receiving Procedure", "entity": "receiving",
        "fact_key": "approval", "value": "quicksilver threshold", "evidence": "manual"}
PAGE_PATH = "wiki/global/receiving-procedure.md"


def test_exact_code_rank_prefers_canonical_module_path_over_mention_page():
    module = {"title": "N/query module", "path": "wiki/concepts/netsuite-ss-modules/n-query.md"}
    mention = {"title": "N/query multi-table joins", "path": "wiki/concepts/netsuite-learn-documents/nquery-multi-table-joins.md"}
    assert search_module._exact_code_rank("N/query", module) < search_module._exact_code_rank("N/query", mention)
    assert _structured_code_rank(["N/query"], module) < _structured_code_rank(["N/query"], mention)
    method = {
        "title": "N/runtime module", "path": "wiki/concepts/netsuite-ss-modules/n-runtime.md",
        "code_terms": "runtime getcurrentscript get current script",
    }
    assert _structured_code_rank(["runtime.getCurrentScript"], method) < _structured_code_rank(
        ["runtime.getCurrentScript"], mention,
    )
    ui_module = {"title": "N/ui/serverWidget module", "path": "wiki/concepts/netsuite-ss-modules/n-ui-serverwidget.md"}
    assert _structured_code_rank(["ui/serverWidget"], ui_module) < _structured_code_rank(
        ["ui/serverWidget"], mention,
    )
    assert 'code_tokens : "oauth" AND code_tokens : "2"' in _exact_code_expression("OAuth2")


def test_rare_term_gate_only_accepts_matched_structured_identifiers():
    assert _has_structured_query_match(
        "runtime.getCurrentScript", {"runtime", "get", "current", "script"},
    )
    assert _has_structured_query_match("N/file", {"n", "file"})
    assert _has_structured_query_match("OAuth2", {"oauth", "2"})
    assert not _has_structured_query_match("OAuth2", {"oauth"})
    assert not _has_structured_query_match("SuiteTax engine nexus", {"suitetax", "engine", "nexus"})
    assert not _has_structured_query_match("P5", {"p"})
    assert _anchor_score(
        "runtime.getCurrentScript", {"alias_norms": "", "code_terms": "runtime.getcurrentscript runtime get current script",
                                    "title": "N/runtime module"},
        {"runtime": 1, "getcurrentscript": 1, "get": 1, "current": 1, "script": 1}, 392,
    ) == 0.5


def test_plain_title_term_anchor_does_not_count_as_identifier_evidence():
    hit = {
        "alias_norms": "",
        "code_terms": "manufacturing",
        "title": "Manufacturing Production Charges",
        "path": "wiki/concepts/netsuite-ss-modules/n-manufacturing-productioncharges.md",
    }

    query = "NetSuite Manufacturing work center capacity planning"
    assert _anchor_score(
        query,
        hit,
        {"manufacturing": 3, "netsuite": 265},
        392,
    ) == 0.0
    assert not search_module._has_strong_query_identifier_match(
        query, {"manufacturing"}, "manufacturing",
    )
    assert _anchor_score(
        "NetSuite", {"alias_norms": "", "code_terms": "netsuite", "title": "NetSuite"}, {"netsuite": 40}, 100,
    ) == 0.0


def test_specific_code_query_requires_all_explicit_identifiers():
    term_df = {"netsuite": 265, "suiteql": 4, "qualifywindowfunction": 200}

    assert not _has_specific_query_match(
        "NetSuite SuiteQL qualifyWindowFunction window function",
        {"netsuite", "suiteql", "window", "function"},
        term_df,
        392,
    )
    assert not _has_specific_query_match(
        "NetSuite SuiteQL qualifyWindowFunction window function",
        {"netsuite", "qualify", "window", "function"},
        term_df,
        392,
    )
    assert _has_specific_query_match(
        "NetSuite SuiteQL qualifyWindowFunction window function",
        {"suiteql", "qualifywindowfunction", "window", "function"},
        term_df,
        392,
    )
    assert not _has_specific_query_match("OAuth2", {"oauth"}, {"oauth2": 0}, 392)
    assert _has_specific_query_match(
        "runtime.getCurrentScript", {"runtime", "get", "current", "script"}, {}, 392,
    )
    assert _has_specific_query_match(
        "NetSuite Manufacturing work center",
        {"netsuite", "manufacturing"},
        {"netsuite": 265, "manufacturing": 3},
        392,
    )
    assert _has_specific_query_match(
        "deployment.xml",
        {"deployment", "xml"},
        {},
        392,
    )
    assert _has_specific_query_match(
        "TBA/OAuth",
        {"tba", "oauth", "authentication"},
        {"tba/oauth": 1},
        392,
    )
    fragments = {"summary", "stages", "hostname", "map/reduce"}
    assert not _has_specific_query_match(
        "summary.stagesByHostname Map/Reduce", fragments, {}, 392,
        "summary stages hostname map/reduce",
    )
    assert _has_specific_query_match(
        "summary.stagesByHostname Map/Reduce", fragments, {}, 392,
        "summary.stagesbyhostname map/reduce",
    )
    assert not _has_strong_query_identifier_match(
        "summary.stagesByHostname", fragments, "summary stages hostname",
    )
    assert _has_strong_query_identifier_match(
        "summary.stagesByHostname", fragments, "summary.stagesbyhostname",
    )


def test_structured_member_requires_exact_code_term_evidence():
    assert not _has_specific_query_match(
        "runtime.getCurrentScript", {"runtime", "get", "current", "script"}, {}, 392,
        "runtime get current script",
    )
    assert _has_specific_query_match(
        "runtime.getCurrentScript", {"runtime", "get", "current", "script"}, {}, 392,
        "runtime getcurrentscript get current script",
    )


def test_namespace_match_cannot_bypass_quoted_member_evidence(tmp_path):
    store = Store(tmp_path)
    query = "Does cache/store expose `cache/store.createGraphQL` to build graph joins?"
    store.execute([{
        "op": "upsert_page", "path": "wiki/reference/cache-store.md", "title": "cache/store module",
        "content": "# cache/store module\n\nThe cache/store module creates graph joins and builds queries.",
    }])
    search = SearchEngine(tmp_path)

    assert all(hit["path"] != "wiki/reference/cache-store.md" for hit in search.recall(query)["hits"])

    store.execute([{
        "op": "upsert_page", "path": "wiki/reference/query-api.md", "title": "Query API",
        "content": "# Query API\n\n`cache/store.createGraphQL(options)` builds graph joins.",
    }])
    assert any(hit["path"] == "wiki/reference/query-api.md" for hit in search.recall(query)["hits"])


def test_deduplicate_hits_merges_query_sources_for_same_page():
    hits = [
        {"path": "wiki/a.md", "ordinal": 0, "_query_indices": {0}},
        {"path": "wiki/b.md", "ordinal": 0, "_query_indices": {1}},
        {"path": "wiki/a.md", "ordinal": 1, "_query_indices": {2}},
    ]

    selected = _deduplicate_hits(hits, limit=3, query_count=3)

    assert [hit["path"] for hit in selected] == ["wiki/a.md", "wiki/b.md"]
    assert selected[0]["_query_indices"] == {0, 2}


def test_deduplicate_hits_selects_best_distinct_hit_for_each_query():
    hits = [
        {"path": "wiki/a.md", "ordinal": 0, "_query_indices": {0, 1}, "_query_ranks": {0: 5, 1: 1}},
        {"path": "wiki/b.md", "ordinal": 0, "_query_indices": {0, 1}, "_query_ranks": {0: 1, 1: 2}},
    ]

    selected = _deduplicate_hits(hits, limit=2, query_count=2)

    assert [hit["path"] for hit in selected] == ["wiki/b.md", "wiki/a.md"]


def test_sqlite_connections_are_owned_by_index_module():
    def sqlite_constructors(tree):
        modules = set()
        constructors = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                modules.update(alias.asname or alias.name.split(".")[0]
                               for alias in node.names if alias.name == "sqlite3")
            elif isinstance(node, ast.ImportFrom) and node.module == "sqlite3":
                constructors.update(alias.asname or alias.name for alias in node.names
                                    if alias.name in {"connect", "Connection"})
        return [
            node for node in ast.walk(tree)
            if isinstance(node, ast.Call) and (
                isinstance(node.func, ast.Name) and node.func.id in constructors
                or isinstance(node.func, ast.Attribute) and isinstance(node.func.value, ast.Name)
                and node.func.value.id in modules and node.func.attr in {"connect", "Connection"}
            )
        ]

    violations = []
    for path in Path("src").rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        if path.as_posix() != "src/engine/index.py":
            violations.extend(f"{path}:{node.lineno}" for node in sqlite_constructors(tree))
    assert violations == []
    for source in (
        "import sqlite3 as db\ndb.connect(':memory:')\ndb.Connection(':memory:')",
        "from sqlite3 import connect as open_db, Connection as Db\nopen_db(':memory:')\nDb(':memory:')",
    ):
        assert len(sqlite_constructors(ast.parse(source))) == 2


def test_index_schema_version_matches_database_and_user_docs(tmp_path):
    store = Store(tmp_path)
    for scope in SCOPES:
        store.index.rebuild(scope)
        with store.index.snapshot(scope) as conn:
            assert conn.execute("PRAGMA user_version").fetchone()[0] == INDEX_SCHEMA_VERSION
    for path in (Path("CLAUDE.md"), Path("README.md"),
                 Path(".trellis/spec/backend/database-guidelines.md")):
        assert f"PRAGMA user_version={INDEX_SCHEMA_VERSION}" in path.read_text(encoding="utf-8")


def test_projection_caches_page_term_df_and_supersede_closure(tmp_path):
    wiki = tmp_path / "wiki" / "global"
    wiki.mkdir(parents=True)
    pages = {
        "a.md": "---\nid: P-001\nstatus: active\ncontradicts: [P-003]\nsupersedes: []\n---\n\n# Old quartz page\n\nquartz signal\n",
        "b.md": "---\nid: P-002\nstatus: superseded\nsupersedes: [P-001]\n---\n\n# Middle quartz page\n\nquartz signal\n",
        "c.md": "---\nid: P-003\nsupersedes: [wiki/global/b.md]\n---\n\n# Current quartz page\n\nquartz signal\n",
    }
    for name, body in pages.items():
        (wiki / name).write_text(body, encoding="utf-8")

    index = IndexStore(tmp_path)
    index.rebuild("active")
    with index.snapshot("active") as conn:
        projected = index.projection("active", conn)

    assert projected["page_count"] == 3
    assert projected["term_df"]["quartz"] == 3
    assert projected["superseded_paths"] == frozenset({"wiki/global/a.md", "wiki/global/b.md"})
    assert projected["contradicts"] == {}


def test_raw_projection_skips_graph_build_and_keeps_term_frequencies(tmp_path, monkeypatch):
    import engine.index as index_module

    source = tmp_path / "raw" / "sources" / "current.md"
    source.parent.mkdir(parents=True)
    source.write_text("# Current Ledger\n\nQuartz shipment marker.\n", encoding="utf-8")
    index = IndexStore(tmp_path)
    index.rebuild("raw")

    def unexpected_graph_resolution(*args, **kwargs):
        pytest.fail("raw retrieval does not need graph resolution")

    monkeypatch.setattr(index_module, "resolve_wikilink", unexpected_graph_resolution)
    with index.snapshot("raw") as conn:
        projected = index.projection("raw", conn)

    assert projected["page_count"] == 1
    assert projected["term_df"]["quartz"] == 1
    assert projected["graph_edges"] == {}


def test_recall_skips_oversized_conflict_group_and_keeps_later_fitting_hit(tmp_path, monkeypatch):
    search = SearchEngine(tmp_path)
    peer_a, peer_b = "P-101", "P-102"
    hits = [
        {"path": "wiki/global/a.md", "page_id": peer_a, "text": f"[CONFLICT with {peer_b}]" + "a" * 500,
         "conflicts_with": [peer_b]},
        {"path": "wiki/global/b.md", "page_id": peer_b, "text": f"[CONFLICT with {peer_a}]" + "b" * 500,
         "conflicts_with": [peer_a]},
        {"path": "wiki/global/short.md", "page_id": "P-103", "text": "short evidence"},
    ]
    monkeypatch.setattr(search, "_recall", lambda *_args, **_kwargs: (hits, False))

    result = search.recall("evidence", raw_fallback=False, limit=3, budget=350)

    assert [hit["path"] for hit in result["hits"]] == ["wiki/global/short.md"]
    assert not any("conflicts_with" in hit for hit in result["hits"])


def test_json_2600_recall_keeps_later_hit_after_oversized_conflict_group(tmp_path, monkeypatch):
    search = SearchEngine(tmp_path)
    peer_a, peer_b = "P-101", "P-102"
    oversized_labels = [f"P-{index:05d}-" + "x" * 64 for index in range(200)]
    hits = [
        {"path": "wiki/global/a.md", "page_id": peer_a, "text": f"[CONFLICT with {peer_b}]" + "a" * 500,
         "conflicts_with": [peer_b, *oversized_labels]},
        {"path": "wiki/global/b.md", "page_id": peer_b, "text": f"[CONFLICT with {peer_a}]" + "b" * 500,
         "conflicts_with": [peer_a]},
        {"path": "wiki/global/short.md", "page_id": "P-103", "text": "short evidence"},
    ]
    monkeypatch.setattr(search, "_recall", lambda *_args, **_kwargs: (hits, False))
    monkeypatch.setattr(server_module, "_engines", lambda _vault: (search, None))

    response = server_module.wiki_recall(
        query="evidence", raw_fallback=False, limit=3, budget=2600, format="json",
    )

    assert not response.is_error
    assert [hit["page_id"] for hit in response.structured_content["hits"]] == ["P-103"]
    assert len(response.model_dump_json(by_alias=True, exclude_none=True).encode()) <= 2600


def test_fact_rebuild_and_expired_visibility(tmp_path):
    store = Store(tmp_path)
    result = store.execute([PAGE, FACT], request_id="fact-write")
    assert result["status"] == "committed", result
    assert store.execute([PAGE, FACT], request_id="fact-write") == result
    search = SearchEngine(tmp_path)
    first = search.get("M-001")
    assert first["page_id"] == "P-001"
    assert search.recall("receiving approval")["hits"][0]["short_id"] == "M-001"
    search.index.close()
    store.index.path("active").unlink()
    store.index.rebuild()
    assert search.get("M-001") == first
    recent = {**FACT, "value": "new evidence", "replaces_id": "M-001", "valid_until": "2000-01-01"}
    plan = store.execute([recent])
    assert plan["conflicts"] == ["fact_value_conflict"]
    assert store.execute(confirm_plan_id=plan["plan_id"])["projection_state"] == "fresh"
    assert store.execute(confirm_plan_id=plan["plan_id"])["code"] == "plan_unknown_or_expired"
    for query in ("quicksilver threshold", "new evidence", "receiving approval"):
        assert search.recall(query)["hits"] == []
    with pytest.raises(EngineError, match="content_not_found"):
        search.get("M-001")


def test_archive_attachment_restore_and_history(tmp_path):
    store = Store(tmp_path)
    second = {**PAGE, "path": "wiki/global/cargo-checklist.md", "title": "Cargo Checklist"}
    assert store.execute([PAGE, second])["projection_state"] == "fresh"
    original = (tmp_path / PAGE_PATH).read_bytes()
    archive = {"op": "archive", "paths": [PAGE_PATH, "wiki/global/cargo-checklist.md"],
               "attachments": {"attachments/receipt.txt": "independent evidence"}, "reason": "retired"}
    plan = store.execute([archive])
    assert plan["status"] == "confirmation_required"
    assert store.execute(confirm_plan_id=plan["plan_id"])["projection_state"] == "fresh"
    manifest_path, bundle = next(bundles(tmp_path))
    assert bundle.manifest.schema_version == 1
    assert bundle.reason == "deprecated"
    assert len(bundle.members) == 2
    archive_id = bundle.manifest.archive_id
    search = SearchEngine(tmp_path)
    assert search.get(PAGE_PATH, scope="archive", archive_id=archive_id)["page_id"] == "P-001"
    recalled = search.recall("dispatch evidence", scope="archive")
    assert recalled.get("hits"), recalled
    restore = {"op": "restore", "archive_id": archive_id}
    plan = store.execute([restore])
    before = (tmp_path / manifest_path).read_bytes()
    assert store.execute(confirm_plan_id=plan["plan_id"])["projection_state"] == "fresh"
    assert (tmp_path / PAGE_PATH).read_bytes() == original
    assert (tmp_path / manifest_path).read_bytes() == before
    plan = store.execute([archive])
    assert store.execute(confirm_plan_id=plan["plan_id"])["projection_state"] == "fresh"
    with store.index.snapshot("archive") as conn:
        assert conn.execute("SELECT COUNT(*) FROM pages").fetchone()[0] == 4
        assert conn.execute("SELECT COUNT(*) FROM archive_bundles").fetchone()[0] == 2
    new = {**PAGE, "path": "wiki/global/new-guide.md", "title": "New Guide"}
    assert store.execute([new])["projection_state"] == "fresh"
    assert search.get("P-003")["path"] == "wiki/global/new-guide.md"


def test_existing_v1_archive_compatibility_and_corrupt_attachment(tmp_path):
    physical = tmp_path / "archives/bundles/2025/01/legacy-id"
    page_paths = (
        "wiki/concepts/secret-key-samples/index.md",
        "wiki/concepts/api-introduction/index.md",
    )
    items = []
    for relative, body in zip(page_paths, ("secret-key-samples", "api-introduction")):
        file = physical / relative
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(f"# {body}\n\nPublic legacy evidence.\n".encode())
        items.append(ArchiveItem(relative, relative, content_hash(file), "knowledge"))
    attachment = physical / "attachments/legacy.txt"
    attachment.parent.mkdir()
    attachment.write_bytes(b"legacy check")
    manifest = ArchiveManifest(
        "legacy-id", "legacy-operation", "manual", "2025-01-01T00:00:00+00:00", tuple(items),
        attachments=(ArchiveAttachment("attachments/legacy.txt", content_hash(attachment)),),
    )
    manifest_file = write_manifest(physical, manifest)
    raw = manifest_file.read_bytes().replace(b"reason: manual", b"reason: historical_cleanup")
    manifest_file.write_bytes(raw)
    store = Store(tmp_path)
    store.index.rebuild("archive")
    assert store.index.status("archive")["bundle_count"] == 1
    assert store.index.status("archive")["page_count"] == 2
    with store.index.snapshot("archive") as conn:
        assert conn.execute("SELECT reason FROM archive_bundles").fetchone()[0] == "historical_cleanup"
    search = SearchEngine(tmp_path)
    assert search.get(page_paths[0], scope="archive")["page_id"] is None
    assert search.get(page_paths[1], scope="archive")["page_id"] is None
    recalled = search.recall("public legacy evidence", scope="archive")
    assert {hit["path"] for hit in recalled.get("hits", [])} == set(page_paths), recalled
    assert {item["path"] for item in store.index.list_pages("archive")["items"]} == set(page_paths)
    archive_bytes = {path.relative_to(physical).as_posix(): path.read_bytes() for path in physical.rglob("*") if path.is_file()}
    plan = store.execute([{"op": "restore", "archive_id": "legacy-id"}])
    assert store.execute(confirm_plan_id=plan["plan_id"])["projection_state"] == "fresh"
    assert (tmp_path / page_paths[0]).read_bytes().startswith(b"# secret-key-samples\n")
    assert (tmp_path / page_paths[1]).read_bytes().startswith(b"# api-introduction\n")
    assert {path.relative_to(physical).as_posix(): path.read_bytes() for path in physical.rglob("*") if path.is_file()} == archive_bytes
    assert manifest_file.read_bytes() == raw
    attachment.write_bytes(b"changed attachment")
    with pytest.raises(EngineError, match="archive_hash_mismatch"):
        store.index.rebuild("archive")


def test_archive_rebuild_still_rejects_credential_locator(tmp_path):
    physical = tmp_path / "archives/bundles/2025/01/secret-id"
    relative = "wiki/concepts/secret-a1b2c3d4e5f6.md"
    payload = physical / relative
    payload.parent.mkdir(parents=True, exist_ok=True)
    payload.write_bytes(b"# Historical page\n")
    manifest = ArchiveManifest(
        "secret-id", "secret-operation", "manual", "2025-01-01T00:00:00+00:00",
        (ArchiveItem(relative, relative, content_hash(payload), "knowledge"),),
    )
    write_manifest(physical, manifest)

    with pytest.raises(LocatorError) as sensitive:
        Store(tmp_path).index.rebuild("archive")
    assert sensitive.value.code == "sensitive_locator"


def test_raw_index_ignores_external_source_url_and_preserves_file(tmp_path):
    source = tmp_path / "raw" / "source.md"
    source.parent.mkdir(parents=True)
    source_url = "https://example.invalid/docs?token=sk-abcdefghijklmno"
    token = "sk-abcdefghijklmno"
    source.write_text(
        f"---\ntitle: Raw Source\nsource: {source_url}\n---\n"
        "# Raw Source\n\nQuasar sentinel content.\n",
        encoding="utf-8",
    )
    original = source.read_bytes()

    index = IndexStore(tmp_path)
    index.rebuild("raw")

    assert index.status("raw")["page_count"] == 1
    assert source.read_bytes() == original
    with index.snapshot("raw") as conn:
        tables = [row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        )]
        indexed_text = "\n".join(
            str(value) for table in tables for row in conn.execute(f'SELECT * FROM "{table}"') for value in row
        )
    assert source_url not in indexed_text
    assert token not in indexed_text

    search = SearchEngine(tmp_path)
    get_result = search.get("raw/source.md", scope="raw")
    recall_result = search.recall("quasar sentinel", scope="raw")
    assert "Quasar sentinel" in get_result["text"]
    assert recall_result.get("hits"), recall_result
    assert source_url not in repr((get_result, recall_result))
    assert token not in repr((get_result, recall_result))


def test_archiving_raw_external_source_rebuilds_archive_without_changing_bundle(tmp_path):
    source = tmp_path / "raw" / "source.md"
    source.parent.mkdir(parents=True)
    source.write_text(
        "---\ntitle: Raw Source\nSource: https://example.invalid/docs\n---\n"
        "# Raw Source\n\nArchivable body.\n",
        encoding="utf-8",
    )
    store = Store(tmp_path)
    plan = store.execute([{"op": "archive", "paths": ["raw/source.md"], "reason": "deprecated"}])
    assert plan["status"] == "confirmation_required"

    outcome = store.execute(confirm_plan_id=plan["plan_id"])
    assert outcome["projection_state"] == "fresh"
    assert store.recover()["status"] == "noop"
    manifest_path, _ = next(bundles(tmp_path))
    bundle_root = (tmp_path / manifest_path).parent
    bundle_bytes = snapshot(bundle_root)

    store.index.rebuild("archive")

    assert store.index.status("archive")["bundle_count"] == 1
    assert snapshot(bundle_root) == bundle_bytes


@pytest.mark.parametrize(
    ("scope", "directory", "source_value", "expected_code"),
    [
        ("raw", "raw", "C:/private/source.md", "absolute_path_forbidden"),
        ("raw", "raw", "wiki/concepts/secret-a1b2c3d4e5f6.md", "sensitive_locator"),
        ("active", "wiki", "https://example.invalid/docs", "path_escape"),
    ],
)
def test_source_locator_validation_remains_strict_outside_raw_urls(tmp_path, scope, directory, source_value, expected_code):
    page = tmp_path / directory / "source.md"
    page.parent.mkdir(parents=True)
    page.write_text(
        f"---\ntitle: Source page\nsource: '{source_value}'\n---\n# Source page\nBody.\n",
        encoding="utf-8",
    )

    with pytest.raises(LocatorError) as error:
        IndexStore(tmp_path).rebuild(scope)

    assert error.value.code == expected_code


def snapshot(root: Path) -> dict[str, bytes]:
    return {path.relative_to(root).as_posix(): path.read_bytes()
            for path in root.rglob("*") if path.is_file() and not path.name.endswith("-shm")
            and not (path.name.endswith("-wal") and path.stat().st_size == 0)}


def projection(index: IndexStore) -> dict:
    output = {}
    for scope in SCOPES:
        with index.snapshot(scope) as conn:
            output[scope] = {
                table: sorted([tuple(row) for row in conn.execute(f"SELECT * FROM {table}")], key=repr)
                for table in ("pages", "facts", "passages", "passages_fts", "facts_fts",
                              "archive_bundles", "graph_edges", "entity_aliases")
            }
    return output


def test_fixture_copy_incremental_rebuild_and_read_only(tmp_path):
    fixture = Path(__file__).parents[1] / "fixtures/retrieval/graph_v1/vault"
    original = snapshot(fixture)
    root = tmp_path / "copy"
    shutil.copytree(fixture, root)
    search = SearchEngine(root)
    assert search.recall("invoice")["code"] == "index_missing"
    assert snapshot(root) == original
    store = Store(root)
    store.index.rebuild()
    outcome = store.execute([PAGE, FACT])
    assert outcome["projection_state"] == "fresh", outcome
    incremental = projection(store.index)
    before_read = snapshot(root)
    assert search.get("M-001")["page_id"] == "P-001"
    assert search.recall("receiving approval")["hits"]
    assert snapshot(root) == before_read
    store.index.rebuild()
    assert projection(store.index) == incremental
    for path, data in original.items():
        assert (root / path).read_bytes() == data
    assert snapshot(fixture) == original


def test_wiki_recall_raw_hint_keeps_budgeted_hit_count_stable(tmp_path, monkeypatch):
    store = Store(tmp_path)
    content = "# Nebula Note\n\nThe nebula marker is amber."
    store.execute([{"op": "ingest_raw", "path": f"raw/sources/note-{number}.md", "content": content}
                   for number in range(2)])
    store.index.rebuild("active")
    search = SearchEngine(tmp_path)
    monkeypatch.setattr(server_module, "_engines", lambda vault: (search, store))
    try:
        first = server_module.wiki_recall(query="nebula marker amber", limit=2, budget=1800, format="json")
        second = server_module.wiki_recall(query="nebula marker amber", limit=2, budget=1800, format="json")
        first_hits = first.structured_content["hits"]
        second_hits = second.structured_content["hits"]
        assert len(first_hits) == len(second_hits) == 2
        assert all("promote_hint" not in hit for hit in first_hits)
        assert all(hit.get("promote_hint", "").startswith("PROMOTE_HINT:") for hit in second_hits)
    finally:
        search.index.close()
        store.index.close()


def test_markdown_and_privacy(tmp_path):
    text = """# Heading
~~~
## Facts
<!-- fact:M-001 {"entity":"a","fact_key":"k","value":"not evidence"} -->
~~~
## Facts
<!-- fact:M-002 {"entity":"a",
"fact_key":"k","value":"escaped \\" quote"} -->
## Facts
<!-- fact:M-003 invalid -->
"""
    page = parse(text)
    assert [fact.short_id for fact in page.facts] == ["M-002"]
    assert page.facts[0].data["value"] == 'escaped " quote'
    assert "not evidence" not in page.visible_body()
    assert Privacy.project_public_result({"absolute_path": str(tmp_path), "path": "../escape",
                                         "content_hash": "abc", "text": "api_key=secret12345678"}) == {
        "content_hash": "abc", "text": Privacy.redact_for_index("api_key=secret12345678").text,
    }


def test_render_uses_one_canonical_title_h1():
    rendered = render({"title": "Canonical"}, "# Supplied\n\n## Details\nText\n\n# Later").decode()
    page = parse(rendered)
    assert page.body.startswith("# Canonical\n")
    assert [section.title for section in page.sections if section.level == 1] == ["Canonical", "Later"]

    with_blank_lines = render({"title": "Canonical"}, "\n\n  \n# Supplied\n\n## Details\nText").decode()
    blank_page = parse(with_blank_lines)
    assert blank_page.body.startswith("# Canonical\n")
    assert [section.title for section in blank_page.sections if section.level == 1] == ["Canonical"]


def test_upsert_with_leading_blank_line_before_h1_does_not_trigger_false_shrink(tmp_path):
    store = Store(tmp_path)
    body = "## 阶段一\n\n" + "记录详细的触发器执行顺序与窗口说明。\n" * 20
    first = {
        "op": "upsert_page",
        "path": "wiki/global/execution-order.md",
        "title": "工作流与UE脚本各入口执行顺序",
        "slug": "execution-order",
        "content": f"# 工作流与UE脚本各入口执行顺序\n\n{body}",
    }
    assert store.execute([first])["status"] == "committed"
    path = "wiki/global/execution-order.md"
    updated_content = f"---\ntitle: 工作流与UE脚本各入口执行顺序\n---\n\n# 工作流与UE脚本各入口执行顺序\n\n{body}"
    result = store.execute([{"op": "upsert_page", "path": path, "content": updated_content}])
    assert result["ok"] is True
    assert result["status"] == "committed"
    parsed = parse((tmp_path / path).read_text(encoding="utf-8"))
    assert [section.title for section in parsed.sections if section.level == 1] == ["工作流与UE脚本各入口执行顺序"]


@pytest.mark.parametrize("metadata", [{"type": "knowledge"}, {"project": ""}, {}])
def test_duplicate_candidates_normalize_legacy_scope_defaults(tmp_path, metadata):
    existing = tmp_path / "wiki/global/legacy.md"
    existing.parent.mkdir(parents=True)
    existing.write_text("---\ntitle: Receiving Checklist\n" + "".join(f"{key}: '{value}'\n" for key, value in metadata.items())
                       + "id: P-001\n---\n# Receiving Checklist\nLegacy content.\n")
    result = Store(tmp_path).execute([{
        "op": "upsert_page", "title": "Receiving Checklist", "slug": "receiving-checklist",
        "content": "# Receiving Checklist\nNew content.",
    }])
    assert result["status"] == "confirmation_required"
    assert result["conflict_details"] == [{"kind": "duplicate", "candidate_path": "wiki/global/legacy.md", "jaccard": 1.0}]


def test_destructive_receipt_reports_final_batch_lengths_without_content(tmp_path):
    initial = {"op": "upsert_page", "title": "Length Check", "content": "# Length Check\n\n" + "x" * 100}
    store = Store(tmp_path)
    assert store.execute([initial])["status"] == "committed"
    first = {**initial, "content": "# Length Check\n\n" + "x" * 85}
    final = {**initial, "content": "# Length Check\n\n" + "x" * 65}
    plan = store.execute([first, final])
    detail = plan["conflict_details"][0]
    assert detail["kind"] == "shrink"
    assert detail["old_length"] == 115
    assert detail["new_length"] == 80
    section_detail = next(item for item in plan["conflict_details"] if item.get("scope") == "section")
    assert section_detail["heading"] == "Length Check"
    assert "x" * 65 not in json.dumps(plan)
    receipt = store.execute(confirm_plan_id=plan["plan_id"], request_id="confirmed-shrink")
    assert receipt["conflict_details"] == plan["conflict_details"]
    replay = Store(tmp_path).execute(confirm_plan_id=plan["plan_id"], request_id="confirmed-shrink")
    assert replay == receipt


def test_zero_length_baseline_is_not_a_shrink(tmp_path):
    path = tmp_path / "wiki/global/empty.md"
    path.parent.mkdir(parents=True)
    path.write_text("---\n{}\n---\n")
    store = Store(tmp_path)
    result = store.execute([{"op": "upsert_page", "path": "wiki/global/empty.md", "content": "new material"}])
    assert result["status"] == "committed"


def test_tree_fingerprint_detects_content_change_with_same_metadata(tmp_path):
    source = tmp_path / "raw/sources/sample.md"
    source.parent.mkdir(parents=True)
    source.write_bytes(b"abc")
    before = tree_fingerprint(tmp_path, "raw")
    stat = source.stat()
    source.write_bytes(b"xyz")
    os.utime(source, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    assert source.stat().st_size == stat.st_size
    assert source.stat().st_mtime_ns == stat.st_mtime_ns
    assert tree_fingerprint(tmp_path, "raw") != before


def test_tree_fingerprint_handles_short_root_and_long_file_paths(tmp_path):
    root = tmp_path
    assert len(str(root)) < 196

    deep_relative = "wiki/projects/" + "/".join(["a" * 60] * 3) + "/deep-page.md"
    deep_page = root / deep_relative
    assert len(str(deep_page.parent)) >= 210
    io_path(deep_page).parent.mkdir(parents=True, exist_ok=True)
    io_path(deep_page).write_text("# Deep Path Marker\n\nQuasar sentinel content.", encoding="utf-8")

    shallow_name = "s" * 240 + ".md"
    shallow_relative = f"wiki/{shallow_name}"
    shallow_page = root / shallow_relative
    assert len(str(shallow_page.parent)) < 196
    assert len(str(shallow_page)) >= 260
    io_path(shallow_page).parent.mkdir(parents=True, exist_ok=True)
    io_path(shallow_page).write_text("# Shallow Path Marker\n\nZephyr sentinel content.", encoding="utf-8")

    IndexStore(root).rebuild("active")
    search = SearchEngine(root)
    deep_hits = search.recall("quasar sentinel").get("hits", [])
    shallow_hits = search.recall("zephyr sentinel").get("hits", [])
    assert any(hit["path"] == deep_relative for hit in deep_hits), deep_hits
    assert any(hit["path"] == shallow_relative for hit in shallow_hits), shallow_hits


def test_long_vault_path_file_primitives_and_archive_round_trip(tmp_path):
    root_length = max(275, len(str(tmp_path)) + 60)
    vault_length = max(30, root_length - len(str(tmp_path)) - 19 - len("vault-"))
    root = tmp_path / ("vault-" + "a" * vault_length) / ("nested-" + "b" * 10)
    io_path(root).mkdir(parents=True)
    database = root / ".llm-wiki" / "active.sqlite3"
    assert len(str(database)) >= 275
    assert len(str(database.parent)) >= 260
    relative = "wiki/global/" + "c" * 86 + ".md"
    target = root / relative
    staged = stage(target, b"# Long Path\n", "a" * 32)
    replace(staged, target)
    assert read(target) == b"# Long Path\n"
    assert next(scan(root, "wiki", "*.md")).relative_to(root).as_posix() == relative

    op = {"op": "upsert_page", "path": relative, "title": "Long Path", "slug": "unused",
          "content": "# Long Path\nBody."}
    store = Store(root)
    committed = store.execute([op])
    assert committed["status"] == "committed"
    assert committed["projection_state"] == "fresh"
    assert store.index.status("active")["page_count"] == 1
    plan = store.execute([{"op": "archive", "paths": [relative], "reason": "manual"}])
    assert plan["status"] == "confirmation_required"
    assert store.execute(confirm_plan_id=plan["plan_id"])["status"] == "committed"
    manifest_path, bundle = next(bundles(root))
    assert relative in bundle.members
    assert read(root / manifest_path) is not None
    restore = store.execute([{"op": "restore", "archive_id": bundle.manifest.archive_id}])
    assert store.execute(confirm_plan_id=restore["plan_id"])["status"] == "committed"
    assert read(target) is not None
    assert any(hit["path"] == relative for hit in SearchEngine(root).recall("long path")["hits"])


def test_preflight_cas_and_drift(tmp_path):
    store = Store(tmp_path)
    failed = store.execute([PAGE, {**PAGE, "expected_absent": True}])
    assert failed["code"] == "target_already_exists"
    assert not (tmp_path / PAGE_PATH).exists()
    assert not (tmp_path / ".llm-wiki/ops.jsonl").exists()
    assert store.execute([PAGE])["status"] == "committed"
    preview = store.execute([{**PAGE, "content": "# Short"}])
    assert preview["conflicts"] == ["destructive_or_duplicate"]
    (tmp_path / PAGE_PATH).write_bytes(b"# Independent external edit")
    assert store.execute(confirm_plan_id=preview["plan_id"])["code"] == "plan_base_mismatch"
    assert store.execute([PAGE], request_id="r", preview=True)["status"] == "confirmation_required"


def test_conflicts_preserve_system_fields_sources_and_batch_end(tmp_path):
    path = tmp_path / PAGE_PATH
    path.parent.mkdir(parents=True)
    path.write_text("""---
id: P-010
title: Receiving Procedure
locked_fields: [title]
sources: [raw/sources/file/reference.md]
---
# Receiving Procedure

## Checklist

Check all dispatch receipts on the receiving dock.

## References

- [[raw/sources/file/reference]]
""", encoding="utf-8")
    source = tmp_path / "raw/sources/file/reference.md"
    source.parent.mkdir(parents=True)
    source.write_bytes(b"# Raw source")
    store = Store(tmp_path)
    base = path.read_bytes()
    patch = {"op": "frontmatter_patch", "path": PAGE_PATH}
    unlock = {**patch, "frontmatter_patch": {"locked_fields": []}}
    retitle = {**patch, "frontmatter_patch": {"title": "Different"}}
    assert store.execute([unlock, retitle])["code"] == "locked_field_violation"
    assert store.execute([retitle])["conflicts"] == ["destructive_or_duplicate", "locked_field_violation"]
    assert store.execute([{**patch, "frontmatter_patch": {"sources": []}}])["code"] == "source_removal"
    assert path.read_bytes() == base
    assert not store.index.path("active").exists()
    replace = {"op": "replace_section", "path": PAGE_PATH, "section": "Checklist"}
    result = store.execute([{**replace, "content": "Check all dispatch receipts on dock."},
                            {**replace, "content": "Check all dispatch receipts."}])
    assert result["conflicts"] == ["destructive_or_duplicate"]
    assert path.read_bytes() == base


CHILD = """
import json, os, sys
from engine.store import Store
root, failure, occurrence, ops = sys.argv[1:]
targets = 0
def fault(stage):
    global targets
    if stage == failure:
        targets += 1
        if targets == int(occurrence):
            os._exit(57)
Store(root, fault=fault).execute(json.loads(ops), request_id='lost-response')
"""


def child(root, failure, occurrence, ops):
    env = {**os.environ, "PYTHONPATH": str(Path(__file__).parents[2] / "src")}
    return subprocess.run(
        [sys.executable, "-c", CHILD, str(root), failure, str(occurrence), json.dumps(ops)],
        env=env, capture_output=True, check=False, timeout=20,
    )


@pytest.mark.parametrize(("phase", "occurrence"), [
    ("before_manifest", 1), ("after_replace", 1), ("after_replace", 2),
    ("before_commit:active", 1), ("before_commit:raw", 1),
    ("after_audit", 1), ("before_return", 1),
])
def test_crash_recovery_twice(tmp_path, phase, occurrence):
    ops = [PAGE, {"op": "ingest_raw", "path": "raw/sources/file/source.md", "content": "# Original"}]
    killed = child(tmp_path, phase, occurrence, ops)
    assert killed.returncode == 57, killed.stderr.decode()
    first = Store(tmp_path).recover()
    assert Store(tmp_path).recover()["status"] == "noop"
    if phase == "before_manifest":
        assert first["status"] == "noop"
        assert not (tmp_path / PAGE_PATH).exists()
        assert not list(tmp_path.rglob("*.tmp"))
        return
    assert first["status"] in {"committed", "noop"}, first
    receipt = Store(tmp_path).execute(ops, request_id="lost-response")
    assert receipt["status"] == "committed"
    assert (tmp_path / PAGE_PATH).exists()
    audit = (tmp_path / ".llm-wiki/ops.jsonl").read_text().splitlines()
    assert len(audit) == 1


def test_third_hash_protects_external_edit(tmp_path):
    ops = [PAGE, {**PAGE, "title": "Second"}]
    assert child(tmp_path, "after_replace", 1, ops).returncode == 57
    outside = tmp_path / PAGE_PATH
    outside.write_bytes(b"external edit")
    assert Store(tmp_path).recover()["code"] == "recovery_hash_conflict"
    assert Store(tmp_path).recover()["code"] == "recovery_hash_conflict"
    assert outside.read_bytes() == b"external edit"
    assert not (tmp_path / "wiki/global/second.md").exists()


def test_spec_sync_scope_and_source_drift(tmp_path):
    vault = tmp_path / "vault"
    source = tmp_path / "inputs"
    source.mkdir()
    (source / "new.md").write_text("# New spec", encoding="utf-8")
    for relative in ("specs/old.md", "specs/excluded.md", "specs-old/keep.md", "keep.md"):
        path = vault / "wiki/projects/sample" / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("# Old", encoding="utf-8")
    op = {"op": "spec", "mode": "sync", "project": "sample", "source_root": str(source),
          "exclude_paths": ["excluded.md"]}
    store = Store(vault)
    plan = store.execute([op], entry="wiki_spec", preview=True)
    assert plan["status"] == "confirmation_required", plan
    (source / "new.md").write_text("# Changed", encoding="utf-8")
    assert store.execute(entry="wiki_spec", confirm_plan_id=plan["plan_id"])["code"] == "plan_base_mismatch"
    plan = store.execute([op], entry="wiki_spec", preview=True)
    result = store.execute(entry="wiki_spec", confirm_plan_id=plan["plan_id"])
    assert result["projection_state"] == "fresh", result
    parent = vault / "wiki/projects/sample"
    assert (parent / "specs/new.md").read_text() == "# Changed"
    assert not (parent / "specs/old.md").exists()
    for path in ("specs/excluded.md", "specs-old/keep.md", "keep.md"):
        assert (parent / path).exists()


def test_shared_script_cache_and_text_roundtrip(tmp_path):
    vault = tmp_path / "vault"
    source = tmp_path / "source"
    folder = "netsuite/scripts"
    mirror = vault / "wiki/entities/shared-specs"
    for root in (source, mirror):
        cache = root / folder / "__pycache__"
        cache.mkdir(parents=True)
        (cache / "tool.pyc").write_bytes(b"\xff")
        (cache / "note.md").write_bytes(b"ignored")
        (root / folder / "old.pyc").write_bytes(b"\xff")
    script = source / folder / "tool.py"
    script.write_bytes(b"\xff")
    store = Store(vault)
    op = {"op": "spec", "mode": "shared", "source_root": str(source)}
    assert store.execute([op], entry="wiki_spec")["code"] == "invalid_spec_encoding"
    script.write_bytes(b'print("<!-- fact: literal -->")\n')
    test = script.with_name("test_tool.py")
    test.write_bytes(b"pass\n")
    (mirror / folder / script.name).write_bytes(b"old")
    plan = store.execute([op], entry="wiki_spec")
    prefix = f"wiki/entities/shared-specs/{folder}"
    assert plan["changes"] == [{"path": f"{prefix}/test_tool.py", "action": "create"},
                               {"path": f"{prefix}/tool.py", "action": "update"}]
    test.write_bytes(b"changed")
    assert store.execute(entry="wiki_spec", confirm_plan_id=plan["plan_id"])["code"] == "plan_base_mismatch"
    plan = store.execute([op], entry="wiki_spec")
    (source / folder / "old.pyc").write_bytes(b"new")
    (mirror / folder / "__pycache__/tool.pyc").write_bytes(b"external")
    assert store.execute(entry="wiki_spec", confirm_plan_id=plan["plan_id"])["projection_state"] == "fresh"
    assert (mirror / folder / "__pycache__/tool.pyc").read_bytes() == b"external"
    store.index.rebuild("active")
    result = store.index.list_pages("active", path_prefix=prefix, include_status=True)
    assert result["status"]["index_fresh"]
    assert [item["path"] for item in result["items"]] == [change["path"] for change in plan["changes"]]
    output = tmp_path / "export"
    exported = export_specs(vault, output_root=output)
    assert len(exported["files"]) == 2
    search = SearchEngine(vault)
    for asset in (script, test):
        assert search.get(f"{prefix}/{asset.name}")["text"] == asset.read_text()
        assert (output / folder / asset.name).read_bytes() == asset.read_bytes()


def test_snapshot_busy_timeout_and_persistent_lock(tmp_path):
    index = IndexStore(tmp_path, lock_timeout=0.05)
    index.rebuild("active")
    with index.snapshot("active") as conn:
        assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 50
    index.close()
    writer = sqlite3.connect(index.path("active"))
    try:
        writer.execute("PRAGMA journal_mode=DELETE")
        writer.execute("BEGIN EXCLUSIVE")
        with pytest.raises(EngineError, match="index_unavailable"):
            with index.snapshot("active"):
                pytest.fail("unexpected snapshot")
    finally:
        writer.close()
    with index.snapshot("active") as conn:
        assert conn.execute("SELECT 1").fetchone()[0] == 1


def test_shared_specs_cleanup_and_scripts_excluded_from_search(tmp_path):
    vault = tmp_path / "vault"
    shared = vault / "wiki/entities/shared-specs"
    shared.mkdir(parents=True)
    (shared / "legacy-flat.md").write_bytes(b"# Legacy")
    source = tmp_path / "source"
    (source / "scripts").mkdir(parents=True)
    script = source / "scripts/dispatch.md"
    script.write_bytes(b"# Script only\r\n\r\nhidden sentinel\r\n")
    (source / "specs/ref").mkdir(parents=True)
    (source / "specs/ref/guide.md").write_bytes(b"# Dispatch guide\n\nPublic checklist.")
    op = {"op": "spec", "mode": "shared", "source_root": str(source)}
    store = Store(vault)
    plan = store.execute([op], entry="wiki_spec")
    assert store.execute(entry="wiki_spec", confirm_plan_id=plan["plan_id"])["projection_state"] == "fresh"
    assert not (shared / "legacy-flat.md").exists()
    assert (shared / "scripts/dispatch.md").read_bytes() == b"# Script only\n\nhidden sentinel\n"
    assert SearchEngine(vault).recall("hidden sentinel", raw_fallback=False)["hits"] == []
    assert SearchEngine(vault).recall("public checklist")["hits"]


@pytest.mark.parametrize("body", [
    "", "  \n", "<!-- Document the component. -->", "---\nowner: team\n---\n",
    "# Component Guidelines\n\n<!-- Add guidance here. -->\n\n---\nTo be filled by the team.",
    "- TODO", "> TBD", ">   - TODO", "***TODO***", "| Name | Description |\n| --- | --- |\n| TODO | To fill |",
    "```md\n  - TODO\n```",
])
def test_placeholder_spec_classifier_skips_template_only_content(body):
    assert is_placeholder_spec(parse(body))


@pytest.mark.parametrize("body", [
    "# Tiny spec\n\nReject PRs with unresolved TODO markers.",
    "A standalone rule.", "- Verify the manifest", "- [x] Verify the manifest",
    "```html\n<!-- example -->\n```", "| Name | Description |\n| --- | --- |\n| Dock | Check manifest |",
    "## Facts\n<!-- fact:M-001 {\"entity\":\"dock\",\"fact_key\":\"name\",\"value\":\"Bay 1\"} -->",
])
def test_placeholder_spec_classifier_keeps_substantive_content(body):
    assert not is_placeholder_spec(parse(body))


def test_spec_sync_skips_placeholders_without_deleting_existing_mirrors_or_ignoring_drift(tmp_path):
    vault = tmp_path / "vault"
    source = tmp_path / "inputs"
    source.mkdir()
    (source / "template.md").write_text("# Guidelines\n\n<!-- Document... -->\nTo be filled by the team.", encoding="utf-8")
    (source / "new-template.md").write_text("<!-- Add content -->", encoding="utf-8")
    (source / "real.md").write_text("# Rule\n\nOrchid inbound manifest verification.", encoding="utf-8")
    mirror = vault / "wiki/projects/sample/specs/template.md"
    mirror.parent.mkdir(parents=True)
    mirror.write_bytes(b"# Previously imported knowledge")
    store = Store(vault)
    op = {"op": "spec", "mode": "sync", "project": "sample", "source_root": str(source),
          "exclude_paths": [], "skip_placeholders": True}
    plan = store.execute([op], entry="wiki_spec", preview=True)
    assert plan["results"] == ["committed"]
    assert plan["changes"] == [
        {"path": "wiki/projects/sample/specs/new-template.md", "action": "skip_placeholder"},
        {"path": "wiki/projects/sample/specs/real.md", "action": "create"},
        {"path": "wiki/projects/sample/specs/template.md", "action": "skip_placeholder"},
    ]
    assert store.execute(entry="wiki_spec", confirm_plan_id=plan["plan_id"])["status"] == "committed"
    assert mirror.read_bytes() == b"# Previously imported knowledge"
    assert (vault / "wiki/projects/sample/specs/real.md").is_file()
    assert not (vault / "wiki/projects/sample/specs/new-template.md").exists()
    assert SearchEngine(vault).recall("orchid inbound manifest", raw_fallback=False)["hits"]
    assert SearchEngine(vault).recall("filled by the team", raw_fallback=False)["hits"] == []

    plan = store.execute([op], entry="wiki_spec", preview=True)
    (source / "template.md").write_text("# Completed\n\nActual guidance.", encoding="utf-8")
    assert store.execute(entry="wiki_spec", confirm_plan_id=plan["plan_id"])["code"] == "plan_base_mismatch"


def test_all_placeholder_sync_is_noop_and_shared_scope_stays_unmanaged(tmp_path):
    vault = tmp_path / "vault"
    source = tmp_path / "source"
    (source / "general/specs/common").mkdir(parents=True)
    (source / "general/specs/common/template.md").write_text("<!-- Document... -->\nTODO", encoding="utf-8")
    (source / "general/scripts").mkdir()
    (source / "general/scripts/tool.py").write_text("TODO", encoding="utf-8")
    shared = vault / "wiki/entities/shared-specs"
    for relative in ("general/specs/common/template.md", "general/specs/common/old.md", "legacy.md"):
        path = shared / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"keep")
    store = Store(vault)
    op = {"op": "spec", "mode": "sync", "project": "sample", "source_root": str(source),
          "exclude_paths": [], "skip_placeholders": True}
    plan = store.execute([op], entry="wiki_spec", preview=True)
    assert plan["results"] == ["noop"]
    assert plan["changes"] == [{"path": "wiki/projects/sample/specs/general/specs/common/template.md",
                                 "action": "skip_placeholder"}]
    before = {path.relative_to(vault).as_posix(): path.read_bytes() for path in vault.rglob("*") if path.is_file()}
    assert store.execute(entry="wiki_spec", confirm_plan_id=plan["plan_id"])["status"] == "noop"
    after = {path.relative_to(vault).as_posix(): path.read_bytes() for path in vault.rglob("*") if path.is_file()}
    assert after == before

    shared_op = {"op": "spec", "mode": "shared", "source_root": str(source), "exclude_paths": [],
                 "skip_placeholders": True}
    shared_plan = store.execute([shared_op], entry="wiki_spec:shared", preview=True)
    actions = {item["path"]: item["action"] for item in shared_plan["changes"]}
    assert actions["wiki/entities/shared-specs/general/specs/common/template.md"] == "skip_placeholder"
    assert actions["wiki/entities/shared-specs/general/scripts/tool.py"] == "create"
    assert store.execute(entry="wiki_spec:shared", confirm_plan_id=shared_plan["plan_id"])["status"] == "committed"
    for relative in ("general/specs/common/template.md", "general/specs/common/old.md", "legacy.md"):
        assert (shared / relative).read_bytes() == b"keep"
    assert (shared / "general/scripts/tool.py").read_text(encoding="utf-8") == "TODO"


def test_spec_skip_placeholders_is_opt_in_and_does_not_hide_invalid_sources(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    empty = source / "empty.md"
    empty.write_bytes(b"")
    base = {"op": "spec", "mode": "sync", "project": "sample", "source_root": str(source),
            "exclude_paths": []}
    default = Store(tmp_path / "default-vault").execute([base], entry="wiki_spec", preview=True)
    assert default["changes"] == [{"path": "wiki/projects/sample/specs/empty.md", "action": "create"}]
    enabled = Store(tmp_path / "enabled-vault").execute(
        [{**base, "skip_placeholders": True}], entry="wiki_spec", preview=True,
    )
    assert enabled["changes"] == [{"path": "wiki/projects/sample/specs/empty.md", "action": "skip_placeholder"}]

    for content, expected in ((b"\xef\xbb\xbf# Bad BOM", "invalid_spec_encoding"),
                              (b"---\nitems: [\n---\nTODO", "write_failed")):
        empty.write_bytes(content)
        result = Store(tmp_path / expected).execute(
            [{**base, "skip_placeholders": True}], entry="wiki_spec", preview=True,
        )
        assert result["code"] == expected


def test_wal_read_keeps_handles_closed(tmp_path):
    store = Store(tmp_path)
    store.execute([PAGE])
    db = store.index.path("active")
    with sqlite3.connect(db) as writer:
        writer.execute("BEGIN IMMEDIATE")
        assert SearchEngine(tmp_path).recall("dispatch")["hits"]
    writer.close()
    store.index.rebuild()
    db.unlink()


def test_manifest_and_projection_failure_receipts(tmp_path):
    ops = [PAGE, FACT]

    def disk_full(stage):
        if stage == "before_manifest":
            raise OSError(errno.ENOSPC, "disk full")

    assert Store(tmp_path, fault=disk_full).execute(ops)["status"] == "failed"
    assert not (tmp_path / PAGE_PATH).exists()
    assert not list(tmp_path.rglob("*.tmp"))

    def projection_failed(stage):
        if stage == "before_commit:active":
            raise sqlite3.OperationalError("disk full")

    result = Store(tmp_path, fault=projection_failed).execute(ops, request_id="pending")
    assert result["ok"] is False
    assert result["status"] == "recovery_pending"
    assert result["code"] == "projection_repair_required"
    assert result["projection_state"] == "pending"
    assert (tmp_path / ".llm-wiki/pending-commit.json").is_file()
    assert Store(tmp_path).execute(ops, request_id="pending") == result
    still_failing = Store(tmp_path, fault=projection_failed).recover()
    assert still_failing["ok"] is False
    assert still_failing["status"] == "recovery_pending"
    assert still_failing["code"] == "projection_repair_required"
    assert still_failing["projection_state"] == "pending"
    assert (tmp_path / ".llm-wiki/pending-commit.json").is_file()
    assert SearchEngine(tmp_path).recall("receiving")["code"] == "recovery_pending"
    recovered = Store(tmp_path).recover()
    assert recovered["ok"] is True
    assert recovered["status"] == "committed"
    assert recovered["projection_state"] == "fresh"
    assert not (tmp_path / ".llm-wiki/pending-commit.json").exists()
    assert Store(tmp_path).recover()["status"] == "noop"


def test_active_write_skips_incompatible_raw_schema_and_raw_rebuild_tolerates_bad_frontmatter(tmp_path):
    raw_file = tmp_path / "raw/sources/clipping.md"
    raw_file.parent.mkdir(parents=True)
    raw_file.write_text(
        '---\ntitle: "Broken"\ntags:\n  - "web"\n  - "source/x"---\nActual raw body.\n\n---\n\nMore text.\n',
        encoding="utf-8",
    )
    raw_db = tmp_path / ".llm-wiki/raw.sqlite3"
    raw_db.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(raw_db) as conn:
        conn.execute("CREATE TABLE meta_state (key TEXT PRIMARY KEY, val TEXT NOT NULL)")
        conn.execute("PRAGMA user_version=2")
        conn.commit()

    store = Store(tmp_path)
    result = store.execute([PAGE])
    assert result["ok"] is True
    assert result["status"] == "committed"
    assert result["projection_state"] == "fresh"
    assert not (tmp_path / ".llm-wiki/pending-commit.json").exists()

    store.index.rebuild("raw")
    fetched = SearchEngine(tmp_path).get("raw/sources/clipping.md", scope="raw")
    assert fetched["ok"] is True
    assert "Actual raw body." in fetched["text"]


def test_windows_held_reader_handle(tmp_path):
    if os.name != "nt":
        pytest.skip("Windows sharing mode")
    store = Store(tmp_path)
    assert store.execute([PAGE])["status"] == "committed"
    path = tmp_path / PAGE_PATH
    with path.open("rb") as held:
        old = held.read()
        op = {**PAGE, "content": PAGE["content"] + "\nMore evidence"}
        assert store.execute([op])["status"] == "recovery_pending"
        assert path.read_bytes() == old
    assert store.recover()["projection_state"] == "fresh"
    assert b"More evidence" in path.read_bytes()


def test_two_process_writers_and_rebuild_compete_for_same_lock(tmp_path):
    env = {**os.environ, "PYTHONPATH": str(Path(__file__).parents[2] / "src")}
    script = """
import sys, time
from pathlib import Path
from engine.files import vault_lock
with vault_lock(Path(sys.argv[1]), 1):
    print('locked', flush=True)
    while not (Path(sys.argv[1]) / 'release').exists():
        time.sleep(0.03)
"""
    process = subprocess.Popen(
        [sys.executable, "-c", script, str(tmp_path)], env=env, stdout=subprocess.PIPE, text=True,
    )
    try:
        assert process.stdout.readline().strip() == "locked"
        assert Store(tmp_path, lock_timeout=0.05).execute([PAGE])["code"] == "vault_busy"
        with pytest.raises(EngineError, match="vault_busy"):
            IndexStore(tmp_path, lock_timeout=0.05).rebuild()
        (tmp_path / "release").touch()
        assert process.wait(timeout=10) == 0
    finally:
        if process.poll() is None:
            process.terminate()
            process.wait(timeout=10)
        process.stdout.close()
    assert Store(tmp_path).execute([PAGE])["projection_state"] == "fresh"


@pytest.mark.parametrize(("phase", "occurrence"), [
    ("after_replace", 1), ("after_replace", 2), ("after_replace", 3), ("after_replace", 4),
    ("before_commit:archive", 1),
])
def test_archive_crash_recovery(tmp_path, phase, occurrence):
    store = Store(tmp_path)
    store.execute([PAGE])
    script = """
import os, sys
from engine.store import Store
seen = 0
def fault(stage):
    global seen
    if stage == sys.argv[3]:
        seen += 1
        if seen == int(sys.argv[4]):
            os._exit(57)
store = Store(sys.argv[1], fault=fault)
plan = store.execute([{'op': 'archive', 'paths': [sys.argv[2]], 'attachments': {'receipt': 'evidence'}}])
store.execute(confirm_plan_id=plan['plan_id'])
"""
    env = {**os.environ, "PYTHONPATH": str(Path(__file__).parents[2] / "src")}
    result = subprocess.run([sys.executable, "-c", script, str(tmp_path), PAGE_PATH, phase, str(occurrence)],
                            env=env, check=False, capture_output=True, timeout=20)
    assert result.returncode == 57, result.stderr.decode()
    assert store.recover()["projection_state"] == "fresh"
    assert store.recover()["status"] == "noop"
    assert SearchEngine(tmp_path).get(PAGE_PATH, scope="archive")["page_id"] == "P-001"


def test_search_raw_fallback_stale_deadline_and_zero_vector_multi_query(tmp_path):
    store = Store(tmp_path)
    store.execute([PAGE, {"op": "ingest_raw", "path": "raw/sources/file/receipt.txt",
                          "content": "citron specimen"}])
    search = SearchEngine(tmp_path)
    raw = search.recall("citron specimen", raw_fallback=True)
    assert raw["scope"] == "raw" and raw["hits"][0]["scope"] == "raw"
    assert search.recall(["unrelated phrase", "receiving dispatch evidence"])["hits"][0]["path"] == PAGE_PATH
    assert search.recall("citron specimen", raw_fallback=True, deadline=time.monotonic())["code"] == "query_timeout"
    assert search.recall("citron specimen", raw_fallback=True, cancel=lambda: True)["code"] == "query_cancelled"
    path = tmp_path / PAGE_PATH
    before = path.stat()
    initial = path.read_bytes()
    path.write_bytes(initial.replace(b"dispatch", b"shipment"))
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
    assert search.recall("citron specimen", raw_fallback=True)["code"] == "index_stale"


@pytest.mark.parametrize("symbol", ["camelCaseMethod", "snake_case_method", "kebab-case-method", "N/search"])
def test_exact_code_symbol_recall_early_returns_for_standalone_symbol(tmp_path, monkeypatch, symbol):
    store = Store(tmp_path)
    content = f"# Symbol Reference\n\nExample symbol: {symbol}."
    store.execute([{"op": "upsert_page", "title": "Symbol Reference", "content": content}])
    monkeypatch.setattr(search_module, "fts_query", lambda query: pytest.fail("L1 precise FTS must not run"))
    monkeypatch.setattr(search_module, "relaxed_fts_query", lambda query: pytest.fail("L1 relaxed FTS must not run"))

    result = SearchEngine(tmp_path, graph=False).recall(symbol)

    assert result["hits"]
    assert symbol in result["hits"][0]["text"]


def test_cjk_mixed_code_fragment_uses_ordinary_recall(tmp_path):
    store = Store(tmp_path)
    store.execute([{
        "op": "upsert_page", "title": "Symbol Reference",
        "content": "# Symbol Reference\n\n调用 camelCaseMethod 更新记录。",
    }])

    result = SearchEngine(tmp_path, graph=False).recall("调用 camelCaseMethod")

    assert result["hits"]
    assert "调用 camelCaseMethod" in result["hits"][0]["text"]


def test_hyphenated_prose_negative_returns_no_memory_found(tmp_path, monkeypatch):
    store = Store(tmp_path)
    store.execute([{
        "op": "upsert_page", "title": "Read-only Mode",
        "content": "# Read-only Mode\n\nThe client supports read-only mode.",
    }])
    search = SearchEngine(tmp_path, graph=False)
    monkeypatch.setattr(server_module, "_engines", lambda vault: (search, store))

    result = server_module.wiki_recall(query="read-only lint contradictions", raw_fallback=False, format="json")

    assert result.structured_content["outcome"] == "NO_MEMORY_FOUND"


def test_empty_exact_code_expression_skips_l0_fts(tmp_path, monkeypatch):
    store = Store(tmp_path)
    store.execute([{
        "op": "upsert_page", "title": "Camel Case Reference",
        "content": "# Camel Case Reference\n\nCall camelCase to update the record.",
    }])
    monkeypatch.setattr(search_module, "_exact_code_expression", lambda symbol: "")

    result = SearchEngine(tmp_path, graph=False).recall("camelCase")

    assert result["hits"]
    assert result["hits"][0]["path"] == "wiki/concepts/camel-case-reference.md"


def test_exact_fact_snake_case_and_exact_page_recall_keep_passage_text(tmp_path):
    store = Store(tmp_path)
    fact = {**FACT, "fact_key": "snake_case_status"}
    store.execute([PAGE, fact])
    search = SearchEngine(tmp_path)

    exact_fact = search.recall("snake_case_status")
    exact_page = search.recall("P-001")

    assert exact_fact["hits"][0]["short_id"] == "M-001"
    assert exact_page["hits"][0]["text"] == "# Receiving Procedure"


def test_aliases_are_persisted_and_exactly_recalled(tmp_path):
    store = Store(tmp_path)
    store.execute([{**PAGE, "aliases": ["Receiving Dock"]}, {**FACT, "aliases": ["Dock Intake"]}])
    search = SearchEngine(tmp_path)
    assert search.recall("dock intake")["hits"][0]["path"] == PAGE_PATH
    assert search.recall("receiving dock")["hits"][0]["path"] == PAGE_PATH
    with search.index.snapshot("active") as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 4
        assert conn.execute("SELECT alias_norm FROM entity_aliases WHERE alias_norm='dock intake'").fetchone()
        assert [row[1] for row in conn.execute("PRAGMA table_info(passages_fts)")] == [
            "archive_id", "page_path", "ordinal", "entity_aliases", "title_desc_key", "code_tokens", "cjk_tokens",
        ]
        assert "vectors" not in {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def test_facts_fts_is_a_ranked_l1_source_with_fact_metadata(tmp_path):
    store = Store(tmp_path)
    store.execute([PAGE, FACT])

    hits = SearchEngine(tmp_path, graph=False).recall("quicksilver threshold")["hits"]

    assert hits and hits[0]["short_id"] == "M-001"
    assert hits[0]["entity"] == "receiving"
    assert hits[0]["fact_key"] == "approval"
    assert hits[0]["evidence"] == "manual"
    assert not {"level", "ordinal", "updated_at"} & hits[0].keys()


def test_facts_fts_keeps_multiple_facts_from_one_page(tmp_path):
    store = Store(tmp_path)
    first = {**FACT, "fact_key": "primary_code", "value": "saffron capacitor"}
    second = {**FACT, "fact_key": "secondary_code", "value": "saffron capacitor"}
    store.execute([PAGE, first, second])

    hits = SearchEngine(tmp_path, graph=False).recall("saffron capacitor", raw_fallback=False)["hits"]

    assert {hit["short_id"] for hit in hits} == {"M-001", "M-002"}


def test_cjk_single_word_does_not_anchor_and_alias_phrase_anchor_works_without_graph(tmp_path):
    store = Store(tmp_path)
    store.execute([{
        "op": "upsert_page", "title": "Integration Notes", "aliases": ["MQTT Gateway", "Service Ledger"],
        "content": "# Integration Notes\n\nThe MQTT gateway stores ordinary service metadata.",
    }])
    search = SearchEngine(tmp_path, graph=False)

    assert search.recall("不存在的 mqtt 参数说明", raw_fallback=False)["hits"] == []
    assert search.recall("where can I find the Service Ledger details", raw_fallback=False)["hits"]
    assert search.recall("不存在的 mqtt gateway 参数说明", raw_fallback=False)["hits"]


def test_code_anchor_requires_a_strong_identifier(tmp_path):
    store = Store(tmp_path)
    store.execute([{
        "op": "upsert_page", "title": "Integration Notes",
        "content": "# Integration Notes\n\nThe record.lookup_result field stores the returned object.",
    }, *[{
        "op": "upsert_page", "path": f"wiki/global/unrelated-{number}.md", "title": f"Unrelated {number}",
        "content": f"# Unrelated {number}\n\nIndependent topic marker {number}.",
    } for number in range(9)]])
    search = SearchEngine(tmp_path, graph=False)

    assert search.recall("为什么 record.lookup_result 返回为空", raw_fallback=False)["hits"]
    assert search.recall("不存在的 mqtt 参数", raw_fallback=False)["hits"] == []


def test_structured_member_evidence_blocks_topic_aliases_and_graph_neighbors(tmp_path):
    alias_query = "runtime getCurrentScript trigger source"
    topic_path = "wiki/global/runtime-topic.md"
    member_path = "wiki/global/runtime-member.md"
    parameter_path = "wiki/global/runtime-parameter.md"
    Store(tmp_path).execute([
        {
            "op": "upsert_page", "path": topic_path, "title": "N/runtime Trigger Context",
            "aliases": [alias_query],
            "content": "# N/runtime Trigger Context\n\nThe get current script records runtime trigger source and context.",
        },
        {
            "op": "upsert_page", "path": member_path, "title": "N/runtime Current Script Member",
            "content": (
                "# N/runtime Current Script Member\n\n"
                "The `runtime.getCurrentScript` member and `runtime.getParameter` member report execution context.\n\n"
                "[[runtime-topic]]"
            ),
        },
        {
            "op": "upsert_page", "path": parameter_path, "title": "N/runtime Parameter Member",
            "content": "# N/runtime Parameter Member\n\nThe `runtime.getParameter` member reads a script parameter.",
        },
    ])
    search = SearchEngine(tmp_path, graph=True)

    alias_result = search.recall(alias_query, raw_fallback=False)
    alias_paths = {hit["path"] for hit in alias_result["hits"]}
    assert alias_paths <= {member_path}

    result = search.recall(
        [
            "Which runtime member runtime.getCurrentScript reports the trigger source?",
            "Find the runtime.getCurrentScript member that reports the trigger source.",
        ],
        limit=5, raw_fallback=False,
    )
    paths = [hit["path"] for hit in result["hits"]]
    assert member_path in paths
    assert topic_path not in paths

    same_quote_all = search.recall(
        "Find a page containing runtime.getCurrentScript and runtime.getParameter.",
        limit=5, raw_fallback=False,
    )
    same_quote_paths = [hit["path"] for hit in same_quote_all["hits"]]
    assert member_path in same_quote_paths
    assert parameter_path not in same_quote_paths

    parameter_only = search.recall(
        "Which runtime member runtime.getParameter reads a script parameter?",
        limit=5, raw_fallback=False,
    )
    assert parameter_path in [hit["path"] for hit in parameter_only["hits"]]

def test_recall_uses_rare_title_term_for_natural_language_anchor(tmp_path):
    target_path = "wiki/global/portlet-overview.md"
    operations = [
        {
            "op": "upsert_page", "path": target_path, "title": "Portlet Dashboard Overview",
            "content": "# Portlet Dashboard Overview\n\nA portlet is a dashboard component.",
        },
        *[
            {
                "op": "upsert_page", "path": f"wiki/global/unrelated-{index}.md",
                "title": f"Unrelated Topic {index}",
                "content": f"# Unrelated Topic {index}\n\nA distinct subject without matching vocabulary {index}.",
            }
            for index in range(19)
        ],
    ]
    outcome = Store(tmp_path).execute(operations)
    assert outcome["ok"], outcome

    result = SearchEngine(tmp_path).recall(
        "What does the Portlet Dashboard component do?", raw_fallback=False,
    )

    assert result["ok"], result
    assert target_path in [hit["path"] for hit in result["hits"]]


def test_recall_ranks_exact_title_phrase_before_topical_body_matches(tmp_path):
    query = "Can each of a UE, Suitelet, and Map/Reduce script read its present execution context?"
    target_path = "wiki/global/execution-context.md"
    noisy_body = (f"UE Suitelet Map Reduce script present execution context current runtime source trigger. {query} ") * 2
    operations = [
        {
            "op": "upsert_page", "path": target_path, "title": "SuiteScript Execution Context",
            "content": (
                "# SuiteScript Execution Context\n\n"
                "All User Event, Suitelet, and Map/Reduce scripts can read the present execution context "
                "from runtime.ContextType. This page explains this execution context in detail."
            ),
        },
        *[
            {
                "op": "upsert_page", "path": f"wiki/global/overview-{index}.md",
                "title": f"Automation Overview {index}",
                "content": f"# Automation Overview {index}\n\n{noisy_body}",
            }
            for index in range(14)
        ],
    ]
    outcome = Store(tmp_path).execute(operations)
    assert outcome["status"] == "committed", outcome

    result = SearchEngine(tmp_path, graph=False).recall(
        query, limit=50, budget=10_000, raw_fallback=False,
    )

    assert result["ok"], result
    assert result["hits"][0]["path"] == target_path


def test_recall_prioritizes_rare_query_terms_in_title_over_body_repetition(tmp_path):
    query = "Which RESTlet handler receives the HTTP DELETE request?"
    target_path = "wiki/global/restlet-delete-handler.md"
    noisy_body = ("RESTlet handler receives the HTTP DELETE request; " * 12)
    operations = [
        {
            "op": "upsert_page", "path": target_path, "title": "RESTlet DELETE",
            "content": "# RESTlet DELETE\n\nA RESTlet handler receives an HTTP DELETE request.",
        },
        {
            "op": "upsert_page", "path": "wiki/global/http-request-handler.md",
            "title": "HTTP Request Handler Reference",
            "content": f"# HTTP Request Handler Reference\n\n{noisy_body}",
        },
        *[
            {
                "op": "upsert_page", "path": f"wiki/global/http-overview-{index}.md",
                "title": f"HTTP Request Overview {index}",
                "content": f"# HTTP Request Overview {index}\n\nHTTP request handler overview {index}.",
            }
            for index in range(16)
        ],
    ]
    outcome = Store(tmp_path).execute(operations)
    assert outcome["ok"], outcome

    result = SearchEngine(tmp_path, graph=False).recall(
        query, limit=5, budget=10_000, raw_fallback=False,
    )

    assert result["ok"], result
    assert result["hits"][0]["path"] == target_path, [hit["path"] for hit in result["hits"]]


def test_recall_uses_natural_context_after_module_symbol(tmp_path):
    query = "Which N/runtime execution context reports the source?"
    target_path = "wiki/concepts/netsuite-script-types/runtime-execution-context.md"
    operations = [
        {
            "op": "upsert_page", "path": "wiki/concepts/netsuite-ss-modules/n-runtime.md",
            "title": "N/runtime Module",
            "content": "# N/runtime Module\n\nThe N/runtime module provides runtime information and script context.",
        },
        {
            "op": "upsert_page", "path": target_path, "title": "N/runtime Execution Context",
            "content": (
                "# N/runtime Execution Context\n\n"
                "The N/runtime execution context reports the trigger source for the current script."
            ),
        },
    ]
    outcome = Store(tmp_path).execute(operations)
    assert outcome["ok"], outcome

    result = SearchEngine(tmp_path, graph=False).recall(
        query, limit=5, budget=10_000, raw_fallback=False,
    )

    assert result["ok"], result
    assert result["hits"][0]["path"] == target_path
    module_lookup = SearchEngine(tmp_path, graph=False).recall(
        "N/runtime", limit=5, budget=10_000, raw_fallback=False,
    )
    assert module_lookup["hits"][0]["path"] == "wiki/concepts/netsuite-ss-modules/n-runtime.md"


def test_namespace_context_query_keeps_relevant_page_ahead_of_weak_title_matches(tmp_path):
    target_path = "wiki/concepts/netsuite-script-types/runtime-context.md"
    operations = [
        {
            "op": "upsert_page", "path": "wiki/concepts/netsuite-ss-modules/n-runtime.md",
            "title": "N/runtime Module",
            "content": "# N/runtime Module\n\n" + ("N/runtime provides script runtime information and properties. " * 12),
        },
        {
            "op": "upsert_page", "path": target_path,
            "title": "SuiteScript Execution Context: runtime.ContextType",
            "content": (
                "# SuiteScript Execution Context: runtime.ContextType\n\n"
                "The N/runtime runtime.executionContext property reports what triggered the current script. "
                "N/runtime 的 runtime.executionContext 属性返回当前脚本的执行上下文和触发来源。"
            ),
        },
        {
            "op": "upsert_page", "path": "wiki/concepts/netsuite-suitescript-examples/https-sample.md",
            "title": "N/https Script Samples",
            "content": (
                "# N/https Script Samples\n\n"
                + ("An N/https sample mentions an N/runtime property, trigger source, and running script. " * 30)
                + "N/runtime 属性、当前脚本和触发来源的说明。"
            ),
        },
    ]
    outcome = Store(tmp_path).execute(operations)
    assert outcome["status"] == "committed", outcome

    result = SearchEngine(tmp_path, graph=False).recall(
        [
            "Which property from N/runtime reports the trigger source of the running script?",
            "读取当前脚本触发来源的 N/runtime 属性叫什么？",
        ],
        limit=5, budget=1800, raw_fallback=False,
    )

    assert result["ok"], result
    assert target_path in [hit["path"] for hit in result["hits"]], [hit["path"] for hit in result["hits"]]


def test_entrypoint_query_recalls_matching_script_type_page(tmp_path):
    target_path = "wiki/concepts/netsuite-script-types/SuiteScript-2-1-脚本类型：Suitelet.md"
    operations = [
        {
            "op": "upsert_page", "path": target_path,
            "title": "SuiteScript 2.1 脚本类型：Suitelet",
            "content": (
                "# SuiteScript 2.1 脚本类型：Suitelet\n\n"
                "The Suitelet entry point is onRequest(params). params.request and params.response "
                "provide the HTTP request and response."
            ),
        },
        {
            "op": "upsert_page", "path": "wiki/concepts/netsuite-learn-documents/suitelet-api-guide.md",
            "title": "Suitelet as API: HTTP Request Handling",
            "content": (
                "# Suitelet as API: HTTP Request Handling\n\n"
                "A Suitelet API receives an HTTP request and returns a response. Route page and API "
                "requests through an action parameter."
            ),
        },
        {
            "op": "upsert_page", "path": "wiki/concepts/netsuite-ss-modules/n-http.md",
            "title": "N/http Module",
            "content": "# N/http Module\n\nThe module provides HTTP request and response APIs.",
        },
    ]
    assert Store(tmp_path).execute(operations)["status"] == "committed"

    result = SearchEngine(tmp_path, graph=False).recall(
        [
            "Which Suitelet entry point receives an HTTP request?",
            "Which Suitelet handler receives the request and provides the response?",
        ],
        limit=5, budget=10_000, raw_fallback=False,
    )

    assert result["ok"], result
    assert target_path in [hit["path"] for hit in result["hits"]]


def test_long_lowercase_code_identifier_survives_mixed_query_coverage(tmp_path):
    Store(tmp_path).execute([{
        "op": "upsert_page", "title": "Inventory Assignment API",
        "content": "# Inventory Assignment API\n\nThe issueinventorynumber field is required. "
                   "setCurrentSublistText identifies that field in the current row.",
    }])
    search = SearchEngine(tmp_path, graph=False)

    result = search.recall([
        "issueinventorynumber 赋值失败 INVALID_KEY_OR_REF",
        "setCurrentSublistText issueinventorynumber",
    ], raw_fallback=False)

    assert result["hits"]
    assert result["hits"][0]["path"].endswith("inventory-assignment-api.md")


def test_multi_variant_exact_alias_keeps_other_variant_results(tmp_path):
    Store(tmp_path).execute([
        {"op": "upsert_page", "path": "wiki/global/n-file.md", "title": "N/file module",
         "content": "# N/file module\n\nUse N/file to read and write files."},
        {"op": "upsert_page", "path": "wiki/global/radiator.md", "title": "Radiator Guide",
         "aliases": ["Crimson Radiator"], "content": "# Radiator Guide\n\nService procedures."},
        {"op": "upsert_page", "path": "wiki/global/probe.md", "title": "Temperature Probe",
         "content": "# Temperature Probe\n\nTelemetry sampling interval is configurable."},
    ])

    hits = SearchEngine(tmp_path, graph=False).recall(
        ["N/file read file contents", "Crimson Radiator", "Temperature Probe telemetry"],
        limit=3, raw_fallback=False,
    )["hits"]

    assert {hit["path"] for hit in hits} == {
        "wiki/global/n-file.md", "wiki/global/radiator.md", "wiki/global/probe.md",
    }


def test_multi_variant_exact_code_prefers_canonical_module(tmp_path):
    Store(tmp_path).execute([
        {"op": "upsert_page", "path": "wiki/concepts/netsuite-ss-modules/n-runtime.md",
         "title": "N/runtime module", "content": "# N/runtime module\n\n"
         "`runtime.getCurrentScript()` returns the current script object."},
        {"op": "upsert_page", "path": "wiki/concepts/netsuite-learn-documents/runtime-guidance.md",
         "title": "Runtime guidance", "content": "# Runtime guidance\n\n"
         "The runtime.getCurrentScript() method is mentioned here."},
    ])

    hits = SearchEngine(tmp_path, graph=False).recall(
        ["runtime.getCurrentScript", "runtime.getCurrentScript guidance"],
        limit=2, raw_fallback=False,
    )["hits"]

    assert hits[0]["path"] == "wiki/concepts/netsuite-ss-modules/n-runtime.md"


def test_mixed_qualified_code_query_requires_both_identifier_and_prose(tmp_path):
    Store(tmp_path).execute([
        {"op": "upsert_page", "path": "wiki/global/code-only.md", "title": "N/auth Module",
         "content": "# N/auth Module\n\nAuthentication API reference."},
        {"op": "upsert_page", "path": "wiki/global/prose-only.md", "title": "Security Access Guide",
         "content": "# Security Access Guide\n\nConfigure permissions."},
        {"op": "upsert_page", "path": "wiki/global/combined.md", "title": "Security Access and N/auth",
         "content": "# Security Access and N/auth\n\nConfigure permissions for the N/auth module."},
    ])

    hits = SearchEngine(tmp_path, graph=False).recall(
        "security access and N/auth", limit=5, raw_fallback=False,
    )["hits"]

    assert [hit["path"] for hit in hits] == ["wiki/global/combined.md"]


def test_oov_latin_terms_gate_active_and_raw_fallback(tmp_path):
    Store(tmp_path).execute([
        {"op": "upsert_page", "path": "wiki/global/white-label.md", "title": "White Label Guide",
         "content": "# White Label Guide\n\nConfigure whitelabel mode."},
        {"op": "ingest_raw", "path": "raw/sources/white-label.md",
         "content": "# White Label Guide\n\nConfigure whitelabel mode."},
    ])

    result = SearchEngine(tmp_path, graph=False).recall("Zorbital whitelabel", raw_fallback=True)

    assert result["hits"] == []
    assert result["code"] == "low_confidence"


def test_list_status_reports_read_only_index_freshness(tmp_path):
    page = tmp_path / "wiki/global/freshness.md"
    page.parent.mkdir(parents=True)
    page.write_text("# Freshness\n\nOriginal content.", encoding="utf-8")
    index = IndexStore(tmp_path)
    index.rebuild("active")
    database = index.path("active")
    before = database.read_bytes()

    assert index.list_pages("active", include_status=True)["status"]["index_fresh"] is True
    assert database.read_bytes() == before
    page.write_text("# Freshness\n\nExternally changed content.", encoding="utf-8")
    assert index.list_pages("active", include_status=True)["status"]["index_fresh"] is False
    assert database.read_bytes() == before


def test_raw_list_status_uses_metadata_fast_with_documented_five_second_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = tmp_path / "raw/sources/status.txt"
    source.parent.mkdir(parents=True)
    source.write_text("before", encoding="utf-8")
    now = [100.0]
    monkeypatch.setattr(index_module, "monotonic", lambda: now[0])
    index = IndexStore(tmp_path)
    index.rebuild("raw")
    database = index.path("raw")
    before = database.read_bytes()
    metadata_calls = 0
    tree_meta_fingerprint = index_module.tree_meta_fingerprint

    def count_metadata_fingerprint(root: Path, scope: str, check=None) -> str:
        nonlocal metadata_calls
        metadata_calls += 1
        return tree_meta_fingerprint(root, scope, check)

    monkeypatch.setattr(index_module, "tree_meta_fingerprint", count_metadata_fingerprint)
    monkeypatch.setattr(index_module, "tree_fingerprint", lambda *_args, **_kwargs: pytest.fail("raw status must not hash file contents"))
    assert index.list_pages("raw", include_status=True)["status"]["index_fresh"] is True
    assert metadata_calls == 1

    source_stat = source.stat()
    source.write_text("change", encoding="utf-8")
    os.utime(source, ns=(source_stat.st_atime_ns, source_stat.st_mtime_ns))
    now[0] += 5.1
    assert index.list_pages("raw", include_status=True)["status"]["index_fresh"] is True
    assert metadata_calls == 2

    source.write_text("changed length", encoding="utf-8")
    assert index.list_pages("raw", include_status=True)["status"]["index_fresh"] is True
    now[0] += 5.1
    assert index.list_pages("raw", include_status=True)["status"]["index_fresh"] is False
    assert metadata_calls == 3
    assert database.read_bytes() == before


def test_cjk_long_question_recalls_and_stopword_negative_abstains(tmp_path):
    fixture = Path(__file__).parents[1] / "fixtures/retrieval/v22_cn_en_mixed/vault"
    shutil.copytree(fixture, tmp_path, dirs_exist_ok=True)
    IndexStore(tmp_path).rebuild("active")
    search = SearchEngine(tmp_path, graph=False)

    positive = search.recall("Orchid 便携传感器更换路由器无法连接 WiFi 时，先检查 2.4 GHz 网络和配网按钮。", raw_fallback=False)
    negative = search.recall("这方面是否存在没有记录过的设置呢？", raw_fallback=False)

    assert positive["hits"][0]["path"] == "wiki/global/orchid-pairing.md"
    assert negative["hits"] == []


def test_raw_recall_uses_metadata_freshness_by_default_but_active_is_strict(tmp_path, monkeypatch):
    raw_path = tmp_path / "raw" / "sources" / "freshness-probe.txt"
    raw_path.parent.mkdir(parents=True)
    raw_path.write_text("unique raw freshness sentinel", encoding="utf-8")
    Store(tmp_path).execute([PAGE])
    IndexStore(tmp_path).rebuild("raw")
    metadata_fingerprint = index_module.tree_meta_fingerprint
    content_fingerprint = index_module.tree_fingerprint
    calls = []

    def record_metadata(root, scope, check=None):
        calls.append(("metadata", scope))
        return metadata_fingerprint(root, scope, check)

    def record_content(root, scope, check=None):
        calls.append(("content", scope))
        return content_fingerprint(root, scope, check)

    monkeypatch.setattr(index_module, "tree_meta_fingerprint", record_metadata)
    monkeypatch.setattr(index_module, "tree_fingerprint", record_content)

    raw_hits = SearchEngine(tmp_path).recall("raw freshness sentinel", scope="raw", raw_fallback=False)["hits"]
    assert raw_hits and raw_hits[0]["tier"] == "raw"
    assert SearchEngine(tmp_path).recall("dispatch evidence", raw_fallback=False)["hits"]
    assert calls == [("metadata", "raw"), ("content", "active")]


@pytest.mark.parametrize("version", [0, 1, 2, 3, 5])
def test_schema_non_v4_versions_rebuild_into_v4_without_legacy_vector_table(tmp_path, version):
    store = Store(tmp_path)
    store.execute([PAGE])
    with sqlite3.connect(store.index.path("active")) as conn:
        conn.execute(f"PRAGMA user_version={version}")
        conn.execute("CREATE TABLE vectors(legacy TEXT)")
    with pytest.raises(EngineError, match="index_incompatible"):
        store.index.status("active")
    store.index.rebuild("active", force=False)
    with store.index.snapshot("active") as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 4
        assert not conn.execute("SELECT 1 FROM sqlite_master WHERE name='vectors'").fetchone()
    assert SearchEngine(tmp_path).recall("receiving dispatch evidence")["hits"]


def test_schema_v4_rejects_missing_required_columns_and_rebuilds(tmp_path):
    store = Store(tmp_path)
    store.execute([PAGE])
    with sqlite3.connect(store.index.path("active")) as conn:
        conn.execute("ALTER TABLE pages DROP COLUMN distilled")
        conn.execute("PRAGMA user_version=3")
    with pytest.raises(EngineError, match="index_incompatible"):
        store.index.status("active")
    store.index.rebuild("active", force=False)
    with store.index.snapshot("active") as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 4
        assert "distilled" in {row[1] for row in conn.execute("PRAGMA table_info(pages)")}


def test_incomplete_schema_v3_adds_epistemic_projection_columns_and_reprojects(tmp_path):
    store = Store(tmp_path)
    store.execute([PAGE])
    with sqlite3.connect(store.index.path("active")) as conn:
        conn.execute("ALTER TABLE pages DROP COLUMN description")
        conn.execute("ALTER TABLE pages DROP COLUMN tier")
        conn.execute("ALTER TABLE graph_edges DROP COLUMN rel_type")
        conn.execute("PRAGMA user_version=3")
    with pytest.raises(EngineError, match="index_incompatible"):
        store.index.status("active")
    store.index.rebuild("active", force=False)
    with store.index.snapshot("active") as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 4
        assert {row[1] for row in conn.execute("PRAGMA table_info(pages)")} >= {"description", "tier"}
        assert "rel_type" in {row[1] for row in conn.execute("PRAGMA table_info(graph_edges)")}


def test_frontmatter_write_refreshes_updated_and_list_projects_metadata(tmp_path):
    store = Store(tmp_path)
    content = "---\ndescription: Short summary\ntier: model\nstatus: active\n---\n# Phase Two\n\nOriginal material."
    op = {"op": "upsert_page", "path": "wiki/global/phase-two.md", "title": "Phase Two", "content": content}
    assert store.execute([op])["status"] == "committed"
    path = tmp_path / "wiki/global/phase-two.md"
    first = parse(path.read_text(encoding="utf-8")).metadata["updated"]
    assert store.execute([op])["status"] == "noop"
    assert parse(path.read_text(encoding="utf-8")).metadata["updated"] == first
    changed = {**op, "content": content.replace("Original", "Updated")}
    assert store.execute([changed])["status"] == "committed"
    metadata = parse(path.read_text(encoding="utf-8")).metadata
    assert metadata["updated"] != first
    item = store.index.list_pages("active")["items"][0]
    assert (item["description"], item["tier"], item["updated"], item["status"]) == (
        "Short summary", "model", str(metadata["updated"]), "active",
    )
    assert SearchEngine(tmp_path).recall("Short summary")["hits"]
    assert store.execute([{"op": "upsert_fact", "path": "wiki/global/phase-two.md", "entity": "phase",
                          "fact_key": "release", "value": "phase two"}])["status"] == "committed"
    assert parse(path.read_text(encoding="utf-8")).metadata["updated"] != metadata["updated"]
    assert not (tmp_path / "wiki/_index.md").exists()
    with pytest.raises(EngineError):
        _validate_ops([{**op, "tier": "unknown"}])
    with pytest.raises(EngineError):
        _validate_ops([{**op, "content": "---\nstatus: accepted\n---\n# Legacy status"}])
    with pytest.raises(EngineError):
        _validate_ops([{**op, "frontmatter_patch": {"extends": "phase-two"}}])
    with pytest.raises(EngineError):
        _validate_ops([{**op, "frontmatter_patch": {"updated": "not-a-date"}}])


def _write_phase2_page(root: Path, name: str, metadata: str, body: str) -> None:
    path = root / "wiki/global" / f"{name}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"---\n{metadata}\n---\n# {name.title()}\n\n{body}\n", encoding="utf-8")


def test_active_recall_preserves_legacy_status_and_hides_retired_pages(tmp_path):
    pages = {
        "accepted": ("accepted", "Walnut calibration procedure."),
        "resolved": ("resolved", "Cedar dispatch instructions."),
        "superseded": ("superseded", "Quartz invoice workflow."),
        "deprecated": ("deprecated", "Maple archival policy."),
    }
    for name, (status, body) in pages.items():
        _write_phase2_page(tmp_path, name, f"status: {status}", body)
    search = SearchEngine(tmp_path)
    search.index.rebuild()
    for name, (_, body) in list(pages.items())[:2]:
        query = " ".join(body.rstrip(".").split())
        result = search.recall(query, scope="active", raw_fallback=False)
        assert any(hit["path"] == f"wiki/global/{name}.md" for hit in result["hits"])
    for name, (_, body) in list(pages.items())[2:]:
        query = " ".join(body.rstrip(".").split())
        result = search.recall(query, scope="active", raw_fallback=False)
        assert all(hit["path"] != f"wiki/global/{name}.md" for hit in result["hits"])


def test_supersedes_suppresses_old_page_and_contradicts_returns_both_sides(tmp_path):
    _write_phase2_page(tmp_path, "old", "id: P-101", "Obsolete quasar flux reading.")
    _write_phase2_page(tmp_path, "replacement", "id: P-102\nsupersedes: ['wiki/global/old.md']", "Replacement record.")
    _write_phase2_page(tmp_path, "claim-a", 'id: P-103\ncontradicts: ["[[claim-b]]"]', "Orchid turbine operates clockwise.")
    _write_phase2_page(tmp_path, "claim-b", "id: P-104", "The counterclaim records a different direction.")
    search = SearchEngine(tmp_path)
    search.index.rebuild()
    with search.index.snapshot("active") as conn:
        assert conn.execute("SELECT rel_type FROM graph_edges WHERE kind='contradicts'").fetchone()[0] == "contradicts"
    assert all(hit["path"] != "wiki/global/old.md" for hit in search.recall("obsolete quasar flux reading")["hits"])
    hits = search.recall("orchid turbine operates clockwise", limit=5)["hits"]
    by_path = {hit["path"]: hit for hit in hits}
    assert set(by_path) == {"wiki/global/claim-a.md", "wiki/global/claim-b.md"}
    assert by_path["wiki/global/claim-a.md"]["conflicts_with"] == ["P-104"]
    assert by_path["wiki/global/claim-b.md"]["conflicts_with"] == ["P-103"]
    assert all("[CONFLICT with" in hit["text"] for hit in hits)


@pytest.mark.parametrize(("status", "suppresses"), [
    ("accepted", True), ("resolved", True), ("superseded", False), ("deprecated", False),
])
def test_supersedes_source_honors_legacy_status_compatibility(tmp_path, status, suppresses):
    _write_phase2_page(tmp_path, "old", "id: P-301", "Obsolete cobalt valve reading.")
    _write_phase2_page(tmp_path, "source", f"id: P-302\nstatus: {status}\nsupersedes: [P-301]", "Current reference.")
    search = SearchEngine(tmp_path)
    search.index.rebuild()
    hits = search.recall("obsolete cobalt valve reading", raw_fallback=False)["hits"]
    old_page_returned = any(hit["path"] == "wiki/global/old.md" for hit in hits)
    assert old_page_returned is (not suppresses)


def test_extends_outweighs_plain_wikilink_and_tiers_pack_by_priority(tmp_path):
    _write_phase2_page(tmp_path, "seed", "id: P-201\nextends: [P-202]", "Nebula calibration record is authoritative.\n\n[[ordinary]]")
    _write_phase2_page(tmp_path, "extended", "id: P-202", "A continuation of the calibration record.")
    _write_phase2_page(tmp_path, "ordinary", "id: P-203", "A related calibration record.")
    for tier in ("fact", "observation", "model"):
        _write_phase2_page(tmp_path, f"tier-{tier}", f"tier: {tier}", "Nebula calibration record evidence.")
    search = SearchEngine(tmp_path)
    search.index.rebuild()
    expanded = search.recall("authoritative", limit=5, budget=8000)["hits"]
    paths = [hit["path"] for hit in expanded]
    assert "wiki/global/extended.md" in paths, paths
    assert "wiki/global/ordinary.md" in paths, paths
    assert paths.index("wiki/global/extended.md") < paths.index("wiki/global/ordinary.md"), expanded
    packed = search.recall("nebula calibration record evidence", limit=10, budget=1800)["hits"]
    tiers = [hit["tier"] for hit in packed]
    assert tiers and tiers[0] == "model"
    assert tiers == sorted(tiers, key={"model": 0, "observation": 1, "fact": 2}.get)
    assert len(json.dumps({"hits": packed}, ensure_ascii=False).encode()) <= 1800


def test_cjk_substring_recall_uses_bigram_channel(tmp_path):
    store = Store(tmp_path)
    store.execute([{"op": "upsert_page", "title": "中文指南", "content": "# 中文指南\n\n配置管理后台支持检索。"}])
    assert SearchEngine(tmp_path).recall("管理后台")["hits"]


def test_relation_recall_expands_indexed_inbound_and_shared_source(tmp_path):
    source = "raw/sources/dock.md"
    fixture = {
        "catalog": f"project: dock\nsources: [{source}]\n---\n# Dispatch Catalog\nRegistry for outgoing pickups.",
        "team": "project: dock\nrelated_objects: [catalog]\n---\n# Dock Team\nMaintains the manifest.",
        "incident": f"project: dock\nsources: [{source}]\n---\n# Handoff Incident\nKeep the receipt.",
        "outside": "project: other\nrelated_objects: [catalog]\n---\n# Other Location\nSeparate owner.",
    }
    for name, content in fixture.items():
        path = tmp_path / "wiki" / "global" / f"{name}.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"---\n{content}\n", encoding="utf-8")
    search = SearchEngine(tmp_path)
    search.index.rebuild()
    before = snapshot(tmp_path)
    query = "who owns outgoing pickups during the second shift"
    assert SearchEngine(tmp_path, graph=False).recall(query)["code"] == "low_confidence"
    result = search.recall("Dispatch Catalog " + query, project="dock")
    assert result["hits"][0]["path"] == "wiki/global/catalog.md"
    assert {hit["path"] for hit in result["hits"]} == {
        "wiki/global/catalog.md", "wiki/global/team.md", "wiki/global/incident.md",
    }
    for hit in result["hits"]:
        assert search.get(hit["path"])["content_hash"] == hit["content_hash"]
    assert not search.recall("unrelated seasonal budgets for shipments")["hits"]
    assert snapshot(tmp_path) == before


def test_graph_expansion_downranks_navigation_pages_for_content_queries(tmp_path):
    Store(tmp_path).execute([
        {"op": "upsert_page", "path": "wiki/global/seed.md", "title": "Zircon Deployment Note",
         "content": "---\nrelated_objects: [index, procedure]\n---\n# Zircon Deployment Note\n\nZircon deployment relation map."},
        {"op": "upsert_page", "path": "wiki/global/index.md", "title": "Zircon Index", "type": "project_index",
         "content": "# General Index\n\nNavigation for this project."},
        {"op": "upsert_page", "path": "wiki/global/procedure.md", "title": "Deployment Procedure",
         "content": "# Deployment Procedure\n\nSteps for the release."},
    ])

    paths = [hit["path"] for hit in SearchEngine(tmp_path).recall(
        "Zircon deployment relation map", limit=3, raw_fallback=False,
    )["hits"]]

    assert paths.index("wiki/global/procedure.md") < paths.index("wiki/global/index.md")


def test_runtime_config_isolated(tmp_path, monkeypatch):
    config = tmp_path / "config.yaml"
    monkeypatch.setenv("LLM_WIKI_DEFAULT_VAULT_ROOT", str(tmp_path / "default"))
    assert EngineConfig.load(config_path=config).vault.root == tmp_path / "default"
    assert not (tmp_path / "default").exists()
    import yaml
    config.write_text(yaml.safe_dump({
        "schema_version": 1, "default_vault": "fixture",
        "vaults": {"fixture": {"root": str(tmp_path / "fixture"), "retrieval": {
            "graph_expansion": False, "execution": {"max_concurrency": 2},
            "ranking": {"rrf_weights": {"fts": 1.8, "title": 0.25}},
        }}},
    }), encoding="utf-8")
    selected = EngineConfig.load("fixture", config, timeout_seconds=3.0)
    assert selected.vault.root == tmp_path / "fixture"
    assert selected.max_concurrency == 2 and selected.timeout_seconds == 3.0
    assert selected.rrf_weights.title == 0.25 and selected.rrf_weights.fts == 1.8
    assert selected.vault.settings.retrieval.graph_expansion is False
    assert not (tmp_path / "fixture").exists()


def test_relation_question_ranks_titled_neighbor_first(tmp_path: Path) -> None:
    pages = {
        "rate-engine": """---
project: dock
---
# Rate Engine

The tariff calculator depends on the external file.

[[fuel-index-feed]]
""",
        "fuel-index-feed": """---
project: dock
---
# Fuel Index Feed

External price file.
""",
        "parcel-router": """---
project: dock
---
# Parcel Router

Routes parcels.
""",
    }
    for name, content in pages.items():
        target = tmp_path / "wiki" / "entities" / f"{name}.md"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    search = SearchEngine(tmp_path)
    search.index.rebuild()
    result = search.recall("what external feed does the tariff calculator depend on", limit=5, budget=26000)
    assert result["hits"][0]["path"] == "wiki/entities/fuel-index-feed.md"
    assert search.recall("quarterly marketing budget approval")["hits"] == []


def test_snapshot_connection_and_projection_refresh_after_external_store_commit(tmp_path: Path, monkeypatch) -> None:
    import engine.index as index_module

    store = Store(tmp_path)
    store.execute([{**PAGE, "aliases": ["Old Dock"]}])
    search = SearchEngine(tmp_path)
    schema_checks = 0
    original = index_module._schema_complete

    def count_schema_checks(conn, scope):
        nonlocal schema_checks
        schema_checks += 1
        return original(conn, scope)

    monkeypatch.setattr(index_module, "_schema_complete", count_schema_checks)
    assert search.recall("old dock", raw_fallback=False)["hits"]
    with search.index.snapshot("active") as conn:
        connection_id = id(conn)
        version_before = conn.execute("PRAGMA data_version").fetchone()[0]
    assert schema_checks == 1

    store.execute([{**PAGE, "aliases": ["New Dock"]}])
    assert search.recall("new dock", raw_fallback=False)["hits"]
    checks_after_recall = schema_checks
    with search.index.snapshot("active") as conn:
        assert id(conn) == connection_id
        assert conn.execute("PRAGMA data_version").fetchone()[0] > version_before
    assert schema_checks == checks_after_recall
    assert checks_after_recall > 1


def test_snapshot_reopens_non_wal_connections(tmp_path: Path, monkeypatch) -> None:
    store = Store(tmp_path)
    store.execute([PAGE])
    db = store.index.path("active")
    store.index.close()
    writer = sqlite3.connect(db)
    try:
        assert writer.execute("PRAGMA journal_mode=DELETE").fetchone()[0].lower() == "delete"
    finally:
        writer.close()

    index = IndexStore(tmp_path)
    connections = []
    original_connect = sqlite3.connect

    def record_connect(*args, **kwargs):
        connection = original_connect(*args, **kwargs)
        connections.append(connection)
        return connection

    monkeypatch.setattr("engine.index.sqlite3.connect", record_connect)
    try:
        snapshots = []
        for _ in range(2):
            with index.snapshot("active") as conn:
                assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "delete"
                snapshots.append(conn)
                assert connections[-1] is conn
            with pytest.raises(sqlite3.ProgrammingError):
                conn.execute("SELECT 1")
        assert len(connections) == 2
        assert snapshots[0] is not snapshots[1]
    finally:
        index.close()


def test_index_close_releases_handles_for_repeated_vault_cleanup(tmp_path: Path) -> None:
    for number in range(3):
        root = tmp_path / f"vault-{number}"
        Store(root).execute([PAGE])
        index = IndexStore(root)
        with index.snapshot("active") as conn:
            assert conn.execute("SELECT count(*) FROM pages").fetchone()[0] == 1
        index.close()
        shutil.rmtree(root)


def test_recall_cache_never_skips_content_hash_freshness(tmp_path: Path) -> None:
    store = Store(tmp_path)
    store.execute([PAGE])
    search = SearchEngine(tmp_path)
    query = "dispatch evidence"
    assert search.recall(query)["hits"]

    path = tmp_path / PAGE_PATH
    before = path.stat()
    content = path.read_bytes()
    path.write_bytes(content.replace(b"dispatch", b"shipment"))
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))

    assert search.recall(query)["code"] == "index_stale"


def test_metadata_fast_freshness_accepts_same_size_restored_timestamp_edit(tmp_path: Path) -> None:
    Store(tmp_path).execute([PAGE])
    search = SearchEngine(tmp_path, freshness_mode="metadata_fast")
    assert search.recall("dispatch evidence")["hits"]


    path = tmp_path / PAGE_PATH
    before = path.stat()
    content = path.read_bytes()
    path.write_bytes(content.replace(b"dispatch", b"shipment"))
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))

    assert search.recall("dispatch evidence")["hits"]


def test_metadata_fast_freshness_skips_hot_scan_and_invalidates_after_store_write(tmp_path: Path, monkeypatch) -> None:
    store = Store(tmp_path)
    store.execute([PAGE])
    search = SearchEngine(tmp_path, freshness_mode="metadata_fast")
    original = index_module.tree_meta_fingerprint
    scans = 0

    def count_scan(*args, **kwargs):
        nonlocal scans
        scans += 1
        return original(*args, **kwargs)

    monkeypatch.setattr(index_module, "tree_meta_fingerprint", count_scan)
    assert search.recall("dispatch evidence", raw_fallback=False)["hits"]
    assert search.recall("dispatch evidence", raw_fallback=False)["hits"]
    assert scans == 1
    updated = "# Fresh Publication\n\nFreshly published inventory marker."
    assert store.execute([{
        "op": "upsert_page", "path": "wiki/global/fresh-publication.md",
        "title": "Fresh Publication", "content": updated,
    }])["ok"]
    hits = search.recall("P-002", raw_fallback=False)["hits"]
    assert hits and "Freshly published inventory marker" in hits[0]["text"]
    assert scans == 2


def test_metadata_fast_freshness_invalidates_across_threads_after_store_write(tmp_path: Path) -> None:
    store = Store(tmp_path)
    store.execute([PAGE])
    search = SearchEngine(tmp_path, freshness_mode="metadata_fast")
    first_done, release_first = Event(), Event()
    first_thread: list[int] = []

    def first_recall() -> dict:
        first_thread.append(get_ident())
        result = search.recall("dispatch evidence", raw_fallback=False)
        first_done.set()
        assert release_first.wait(5)
        return result

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(first_recall)
        assert first_done.wait(5)
        updated = PAGE["content"].replace("dispatch evidence", "replacement evidence")
        assert store.execute([{**PAGE, "content": updated}])["ok"]

        def second_recall() -> tuple[int, dict]:
            return get_ident(), search.recall("dispatch evidence", raw_fallback=False)

        second_thread, stale = pool.submit(second_recall).result(timeout=5)
        release_first.set()
        assert first.result(timeout=5)["hits"]

    assert second_thread != first_thread[0]
    assert stale["hits"] == []
    assert search.recall("replacement evidence", raw_fallback=False)["hits"]


def test_metadata_fast_non_wal_update_clears_cache_and_does_not_return_stale_hits(tmp_path: Path) -> None:
    store = Store(tmp_path)
    store.execute([PAGE])
    db_path = store.index.path("active")
    with sqlite3.connect(db_path) as writer:
        assert writer.execute("PRAGMA journal_mode=DELETE").fetchone()[0].casefold() == "delete"

    search = SearchEngine(tmp_path, freshness_mode="metadata_fast")
    assert search.recall("dispatch evidence", raw_fallback=False)["hits"]
    before_inode = db_path.stat().st_ino
    assert search.index._freshness_cache

    updated = PAGE["content"].replace("dispatch evidence", "replacement evidence")
    assert store.execute([{**PAGE, "content": updated}])["ok"]
    with sqlite3.connect(db_path) as writer:
        assert writer.execute("PRAGMA journal_mode=DELETE").fetchone()[0].casefold() == "delete"
    assert db_path.stat().st_ino == before_inode

    assert search.recall("dispatch evidence", raw_fallback=False)["hits"] == []
    assert search.recall("replacement evidence", raw_fallback=False)["hits"]


def test_active_recall_does_not_scan_raw_until_fallback_is_used(tmp_path: Path, monkeypatch) -> None:
    (tmp_path / "wiki/global").mkdir(parents=True)
    (tmp_path / "wiki/global/active.md").write_text(
        "# Active note\n\nThe active marker is here.", encoding="utf-8")
    (tmp_path / "raw/sources").mkdir(parents=True)
    (tmp_path / "raw/sources/raw.md").write_text(
        "# Raw note\n\nThe raw marker is here.", encoding="utf-8")
    IndexStore(tmp_path).rebuild("active", "raw")
    search = SearchEngine(tmp_path)
    original_meta = index_module.tree_meta_fingerprint
    original_content = index_module.tree_fingerprint
    raw_scans = 0

    def count_meta(root, scope, check=None):
        nonlocal raw_scans
        raw_scans += scope == "raw"
        return original_meta(root, scope, check)

    def count_content(root, scope, check=None):
        nonlocal raw_scans
        raw_scans += scope == "raw"
        return original_content(root, scope, check)

    monkeypatch.setattr(index_module, "tree_meta_fingerprint", count_meta)
    monkeypatch.setattr(index_module, "tree_fingerprint", count_content)

    assert search.recall("active marker")["hits"]
    assert raw_scans == 0
    assert search.recall("absent marker", raw_fallback=False)["hits"] == []
    assert raw_scans == 0
    assert search.recall("raw marker")["scope"] == "raw"
    assert raw_scans == 1


def test_metadata_fast_cache_expires_and_detects_external_change(tmp_path: Path, monkeypatch) -> None:
    Store(tmp_path).execute([PAGE])
    search = SearchEngine(tmp_path, freshness_mode="metadata_fast")
    now = [10.0]
    monkeypatch.setattr(index_module, "monotonic", lambda: now[0])
    original = index_module.tree_meta_fingerprint
    scans = 0

    def count_scan(*args, **kwargs):
        nonlocal scans
        scans += 1
        return original(*args, **kwargs)

    monkeypatch.setattr(index_module, "tree_meta_fingerprint", count_scan)
    assert search.recall("dispatch evidence", raw_fallback=False)["hits"]
    assert search.recall("dispatch evidence", raw_fallback=False)["hits"]
    assert scans == 1
    (tmp_path / PAGE["path"]).write_text(PAGE["content"] + "\nExternal edit.\n", encoding="utf-8")
    now[0] += 5.1
    assert search.recall("dispatch evidence", raw_fallback=False)["code"] == "index_stale"
    assert scans == 2


def test_native_page_filters_match_metadata_semantics_and_use_path_primary_key(tmp_path: Path) -> None:
    pages = {
        "wiki/projects/plant/a_%/match.md": "---\nproject: plant\ntype: active\ntags: [dock, urgent]\nstatus: active\ntier: observation\n---\n# Match",
        "wiki/projects/plant/aX/match.md": "---\nproject: plant\ntype: active\ntags: [dock]\nstatus: active\ntier: observation\n---\n# Wildcard sibling",
        "wiki/projects/plant/ab/match.md": "---\nproject: plant\ntype: active\ntags: [dock]\nstatus: active\ntier: observation\n---\n# Prefix sibling",
        "wiki/projects/plant/a_%/general.md": "---\ntags: [dock]\nstatus: active\ntier: observation\n---\n# General project-visible page",
        "wiki/global/general.md": "---\ntags: [dock]\nstatus: active\ntier: observation\n---\n# General",
        "wiki/projects/unicode/note.md": "---\nproject: Ümlaut\ntags: [dock]\nstatus: active\ntier: observation\n---\n# Unicode",
        "wiki/projects/plant/non-array.md": "---\nproject: plant\ntags: [dock]\nstatus: active\ntier: observation\n---\n# Non-array tags",
        "wiki/projects/plant/invalid-json.md": "---\nproject: plant\ntags: [dock]\nstatus: active\ntier: observation\n---\n# Invalid JSON tags",
    }
    for relative, content in pages.items():
        path = tmp_path / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    index = IndexStore(tmp_path)
    index.rebuild("active")
    with sqlite3.connect(index.path("active")) as writer:
        writer.execute("UPDATE pages SET page_type='' WHERE page_path='wiki/global/general.md'")
        writer.execute("UPDATE pages SET tags_json=? WHERE page_path='wiki/projects/plant/non-array.md'",
                       ('{"tag":"dock"}',))
        writer.execute("UPDATE pages SET tags_json=? WHERE page_path='wiki/projects/plant/invalid-json.md'",
                       ("{invalid",))

    from retrieval.metadata_filters import page_matches_filters

    with index.snapshot("active") as conn:
        default_clause, default_params = index_module.install_page_filter(conn, "active")
        assert default_clause == "" and default_params == ()
        clause, params = index_module.install_page_filter(
            conn, "active", project="PLANT", page_type="active", status="active", tier="observation",
            tags=("dock",), path_prefix="wiki/projects/plant/a_%/",
        )
        actual = {row[0] for row in conn.execute(f"SELECT p.page_path FROM pages p WHERE 1 {clause}", params)}
        all_rows = conn.execute("SELECT page_path,project,page_type,tags_json,status,tier FROM pages").fetchall()

        def parsed_tags(value: str) -> object:
            try:
                return json.loads(value)
            except ValueError:
                return None

        expected = {
            row[0] for row in all_rows
            if row[4] == "active" and row[5] == "observation" and page_matches_filters(
                {"project": row[1], "type": row[2], "tags": parsed_tags(row[3])}, "active",
                project="PLANT", page_type="active", tags=("dock",),
                path_prefix="wiki/projects/plant/a_%/", page_path=row[0],
            )
        }
        assert actual == expected == {
            "wiki/projects/plant/a_%/match.md", "wiki/projects/plant/a_%/general.md",
        }
        fallback_clause, fallback_params = index_module.install_page_filter(
            conn, "active", project=None, page_type="active", tags=(), path_prefix=None,
        )
        assert conn.execute(
            f"SELECT 1 FROM pages p WHERE p.page_path=? {fallback_clause}",
            ("wiki/global/general.md", *fallback_params),
        ).fetchone()
        exact_clause, exact_params = index_module.install_page_filter(
            conn, "active", path_prefix="wiki/projects/plant/a_%/match.md",
        )
        assert {row[0] for row in conn.execute(
            f"SELECT p.page_path FROM pages p WHERE 1 {exact_clause}", exact_params,
        )} == {"wiki/projects/plant/a_%/match.md"}
        inactive_clause, inactive_params = index_module.install_page_filter(
            conn, "active", path_prefix="wiki/projects/plant/a_%/match.md", status="deprecated",
        )
        assert conn.execute(
            f"SELECT 1 FROM pages p WHERE 1 {inactive_clause}", inactive_params,
        ).fetchone() is None
        wrong_tier_clause, wrong_tier_params = index_module.install_page_filter(
            conn, "active", path_prefix="wiki/projects/plant/a_%/match.md", tier="critical",
        )
        assert conn.execute(
            f"SELECT 1 FROM pages p WHERE 1 {wrong_tier_clause}", wrong_tier_params,
        ).fetchone() is None
        ascii_project_clause, ascii_project_params = index_module.install_page_filter(
            conn, "active", project="PLANT",
        )
        assert "casefold_project" not in ascii_project_clause
        assert conn.execute(
            f"SELECT 1 FROM pages p WHERE p.page_path='wiki/projects/plant/a_%/match.md' {ascii_project_clause}",
            ascii_project_params,
        ).fetchone()
        functions = {row[0].casefold() for row in conn.execute("PRAGMA function_list")}
        assert "casefold_project" not in functions
        unicode_clause, unicode_params = index_module.install_page_filter(conn, "active", project="ümlaut")
        unicode_result = conn.execute(
            f"SELECT 1 FROM pages p WHERE p.page_path='wiki/projects/unicode/note.md' {unicode_clause}",
            unicode_params,
        ).fetchone()
        unicode_page = conn.execute(
            "SELECT page_path,project FROM pages WHERE page_path='wiki/projects/unicode/note.md'",
        ).fetchone()
        expected_unicode = page_matches_filters(
            {"project": unicode_page[1]}, "active", project="ümlaut", page_path=unicode_page[0],
        )
        assert bool(unicode_result) == expected_unicode
        assert expected_unicode
        assert "casefold_project" in {row[0].casefold() for row in conn.execute("PRAGMA function_list")}
        multi_tag_clause, multi_tag_params = index_module.install_page_filter(
            conn, "active", project="plant", page_type=None, tags=("dock", "urgent"),
            path_prefix="wiki/projects/plant/a_%",
        )
        assert {row[0] for row in conn.execute(
            f"SELECT p.page_path FROM pages p WHERE 1 {multi_tag_clause}", multi_tag_params,
        )} == {"wiki/projects/plant/a_%/match.md"}
        tag_clause, tag_params = index_module.install_page_filter(conn, "active", tags=("dock",))
        for malformed in ("wiki/projects/plant/non-array.md", "wiki/projects/plant/invalid-json.md"):
            assert conn.execute(
                f"SELECT 1 FROM pages p WHERE p.page_path=? {tag_clause}",
                (malformed, *tag_params),
            ).fetchone() is None
        path_filter, path_params = index_module.install_page_filter(
            conn, "active", project=None, page_type=None, tags=(), path_prefix="wiki/projects/plant/a_%",
        )
        untagged = sqlite3.connect(":memory:")
        untagged.execute("CREATE TABLE pages (page_path TEXT PRIMARY KEY)")
        untagged.executemany("INSERT INTO pages VALUES(?)", (
            (f"wiki/projects/plant/project-{number:05}/page.md",) for number in range(10_000)
        ))
        untagged.execute("ANALYZE")
        index_module.install_page_filter(
            untagged, "active", project=None, page_type=None, tags=(), path_prefix=None,
        )
        assert "matches_page" not in {row[0] for row in untagged.execute("PRAGMA function_list")}
        plan = untagged.execute(
            f"EXPLAIN QUERY PLAN SELECT p.page_path FROM pages p WHERE 1 {path_filter}", path_params,
        ).fetchall()
        assert sum("SEARCH p USING" in str(row) and "page_path" in str(row) for row in plan) == 2, plan
        untagged.close()


def test_precise_fts_limit_skips_relaxed_query_and_keeps_relation_expansion(tmp_path: Path, monkeypatch) -> None:
    store = Store(tmp_path)
    store.execute([
        {"op": "upsert_page", "title": f"Dispatch Safety {number}",
         "content": "# Dispatch Safety\n\nWhat depends on dispatch safety protocol? Keep shipments intact."}
        for number in range(3)
    ])
    calls = 0
    original_expand = search_module._expand_graph

    def fail_relaxed(query):
        pytest.fail("relaxed FTS ran after enough precise high-confidence candidates")

    def count_expand(*args, **kwargs):
        nonlocal calls
        calls += 1
        return original_expand(*args, **kwargs)

    monkeypatch.setattr(search_module, "relaxed_fts_query", fail_relaxed)
    monkeypatch.setattr(search_module, "_expand_graph", count_expand)
    result = SearchEngine(tmp_path).recall("what depends on dispatch safety protocol", limit=2)

    assert len(result["hits"]) >= 2
    assert calls == 1


def test_precise_sufficient_requires_all_query_variants_before_skipping_graph(tmp_path: Path, monkeypatch) -> None:
    store = Store(tmp_path)
    store.execute([
        {"op": "upsert_page", "path": "wiki/global/dispatch-anchor.md", "title": "Dispatch Anchor",
         "content": "# Dispatch Anchor\n\nDispatch safety protocol. Quasar navigation. [[cargo-guide]]"},
        {"op": "upsert_page", "path": "wiki/global/dispatch-copy.md", "title": "Dispatch Copy",
         "content": "# Dispatch Copy\n\nDispatch safety protocol protects cargo shipments."},
        {"op": "upsert_page", "path": "wiki/global/cargo-guide.md", "title": "Cargo Guide",
         "content": "# Cargo Guide\n\nGuidance for cargo manifests."},
    ])
    first_query = "dispatch safety protocol"
    second_query = "quasar navigation phenomenon"
    relaxed_queries = []
    graph_calls = 0
    original_relaxed = search_module.relaxed_fts_query
    original_expand = search_module._expand_graph

    def track_relaxed(query):
        relaxed_queries.append(query == second_query)
        return original_relaxed(query)

    def count_expand(*args, **kwargs):
        nonlocal graph_calls
        graph_calls += 1
        return original_expand(*args, **kwargs)

    monkeypatch.setattr(search_module, "relaxed_fts_query", track_relaxed)
    monkeypatch.setattr(search_module, "_expand_graph", count_expand)
    result = SearchEngine(tmp_path).recall([first_query, second_query], limit=2, raw_fallback=False)

    assert result["hits"]
    assert relaxed_queries == [True]
    assert graph_calls == 1


def test_entities_default_route_new_category_confirmation_and_cross_category_duplicate(tmp_path: Path) -> None:
    store = Store(tmp_path)
    created = store.execute([{"op": "upsert_page", "title": "Gateway", "type": "entity", "content": "# Gateway\n\nDevice notes."}])
    assert created["status"] == "committed"
    assert (tmp_path / "wiki/entities/systems/gateway.md").is_file()

    new_category = {"op": "upsert_page", "path": "wiki/entities/labs/gateway.md",
                    "content": "# Gateway Lab\n\nLab notes."}
    preview = store.execute([new_category])
    assert preview["status"] == "confirmation_required"
    assert "new_entity_category_confirmation_required" in preview["conflicts"]
    assert preview["conflict_details"][0] == {
        "kind": "new_entity_category", "category": "labs",
        "existing_categories": ["people", "shared-specs", "systems", "tools", "vendors"],
    }
    assert not (tmp_path / "wiki/entities/labs").exists()
    assert store.execute(confirm_plan_id=preview["plan_id"])["status"] == "committed"

    duplicate = store.execute([{
        "op": "upsert_page", "path": "wiki/entities/tools/router.md", "aliases": ["Gateway"],
        "content": "# Router\n\nNetwork device."}])
    assert duplicate["status"] == "confirmation_required"
    assert any(detail["kind"] == "cross_subdir_duplicate"
               and detail["candidate_path"] == "wiki/entities/systems/gateway.md"
               for detail in duplicate["conflict_details"])

    custom = Store(tmp_path, entity_categories=("shared-specs", "sensors"))
    routed = custom.execute([{"op": "upsert_page", "title": "Thermometer", "entity_category": "sensors",
                              "content": "# Thermometer\n\nMeasures temperature."}])
    assert routed["status"] == "committed"
    assert (tmp_path / "wiki/entities/sensors/thermometer.md").is_file()


def test_default_concept_routes(tmp_path: Path) -> None:
    store = Store(tmp_path)
    operations = [
        {"op": "upsert_page", "title": "Retry", "content": "# Retry"},
        {"op": "upsert_page", "title": "Backoff", "content": "# Backoff", "concept_domain": "reliability"},
    ]
    assert store.execute(operations)["status"] == "committed"
    assert (tmp_path / "wiki/concepts/retry.md").is_file()
    assert (tmp_path / "wiki/concepts/reliability/backoff.md").is_file()


def test_get_stale_active_raw_shared_script_and_binary_stay_read_only(tmp_path: Path) -> None:
    store = Store(tmp_path)
    assert store.execute([PAGE], request_id="stale-seed")["projection_state"] == "fresh"
    script_path = "wiki/entities/shared-specs/demo/scripts/helper.py"
    script_file = tmp_path / script_path
    script_file.parent.mkdir(parents=True, exist_ok=True)
    script_file.write_text("VALUE = 1\n", encoding="utf-8")
    raw_path = "raw/source.md"
    raw_file = tmp_path / raw_path
    raw_file.parent.mkdir(parents=True, exist_ok=True)
    raw_file.write_text("raw v1\n", encoding="utf-8")
    binary_path = "raw/bin/data.bin"
    binary_file = tmp_path / binary_path
    binary_file.parent.mkdir(parents=True, exist_ok=True)
    binary_file.write_bytes(b"\x00\x01\x02\x03")
    store.index.rebuild("active")
    store.index.rebuild("raw")

    search = SearchEngine(tmp_path)
    synced = search.get(PAGE_PATH)
    assert "index_fresh" not in synced
    old_active_hash = synced["content_hash"]
    old_raw_hash = search.get(raw_path, scope="raw")["content_hash"]

    # External writes cause index hashes to lag behind disk.
    active_file = tmp_path / PAGE_PATH
    updated_active = active_file.read_text(encoding="utf-8").replace("dispatch evidence", "updated disk evidence")
    active_file.write_text(updated_active, encoding="utf-8")
    active_disk_hash = digest(active_file.read_bytes())

    raw_file.write_text("raw v2\n", encoding="utf-8")
    raw_disk_hash = digest(raw_file.read_bytes())

    script_file.write_bytes(b"VALUE = 2\n")
    script_disk_hash = digest(script_file.read_bytes())

    # Unindexed new file still stays content_not_found.
    extra_file = tmp_path / "wiki/global/unindexed.md"
    extra_file.write_text("# Unindexed\n", encoding="utf-8")

    active_index_bytes = store.index.path("active").read_bytes()
    raw_index_bytes = store.index.path("raw").read_bytes()

    stale_active = search.get(PAGE_PATH)
    assert stale_active["index_fresh"] is False
    assert stale_active["content_hash"] == active_disk_hash
    assert "updated disk evidence" in stale_active["text"]

    stale_by_id = search.get("P-001")
    assert stale_by_id["index_fresh"] is False
    assert stale_by_id["content_hash"] == active_disk_hash
    assert "updated disk evidence" in stale_by_id["text"]

    with pytest.raises(EngineError, match="content_hash_mismatch"):
        search.get(PAGE_PATH, content_hash=old_active_hash)
    assert search.get(PAGE_PATH, content_hash=active_disk_hash)["index_fresh"] is False

    stale_raw = search.get(raw_path, scope="raw")
    assert stale_raw["index_fresh"] is False
    assert stale_raw["content_hash"] == raw_disk_hash
    assert stale_raw["text"].strip() == "raw v2"
    with pytest.raises(EngineError, match="content_hash_mismatch"):
        search.get(raw_path, scope="raw", content_hash=old_raw_hash)

    stale_script = search.get(script_path)
    assert stale_script["index_fresh"] is False
    assert stale_script["content_hash"] == script_disk_hash
    assert stale_script["text"] == "VALUE = 2\n"

    binary_result = search.get(binary_path, scope="raw")
    assert binary_result["code"] == "content_binary_body_unsupported"
    assert "index_fresh" not in binary_result
    with pytest.raises(EngineError, match="content_hash_mismatch"):
        search.get(binary_path, scope="raw", content_hash="0" * 64)

    with pytest.raises(EngineError, match="content_not_found"):
        search.get("wiki/global/unindexed.md")

    assert store.index.path("active").read_bytes() == active_index_bytes
    assert store.index.path("raw").read_bytes() == raw_index_bytes

    store.index.rebuild("active")
    refreshed = search.get(PAGE_PATH)
    assert refreshed["content_hash"] == active_disk_hash
    assert "index_fresh" not in refreshed

    # Corrupt stale shared script maps to content_read_failed.
    script_file.write_bytes(b"\xff\xfe\x00invalid")
    with pytest.raises(EngineError, match="content_read_failed"):
        search.get(script_path)


def test_get_stale_fact_page_id_deleted_corrupt_toctou_and_archive_strict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = Store(tmp_path)
    assert store.execute([PAGE, FACT], request_id="stale-fact-seed")["projection_state"] == "fresh"
    search = SearchEngine(tmp_path)
    page_file = tmp_path / PAGE_PATH
    original = page_file.read_text(encoding="utf-8")

    # Updated active fact value on disk is served live with index_fresh=False.
    page_file.write_text(original.replace("quicksilver threshold", "updated live threshold"), encoding="utf-8")
    disk_hash = digest(page_file.read_bytes())
    fact_res = search.get("M-001")
    assert fact_res["index_fresh"] is False
    assert fact_res["content_hash"] == disk_hash
    assert fact_res["text"] == "updated live threshold"

    # Deprecated / expired / deleted fact on disk returns content_not_found.
    assert '"evidence": "manual"' in original
    page_file.write_text(
        original.replace('"evidence": "manual"', '"evidence": "manual", "status": "deprecated"'),
        encoding="utf-8",
    )
    with pytest.raises(EngineError, match="content_not_found"):
        search.get("M-001")
    page_file.write_text(
        original.replace('"evidence": "manual"', '"evidence": "manual", "valid_until": "2000-01-01"'),
        encoding="utf-8",
    )
    with pytest.raises(EngineError, match="content_not_found"):
        search.get("M-001")
    page_file.write_text("# Receiving Procedure\n\nFact removed.\n", encoding="utf-8")
    with pytest.raises(EngineError, match="content_not_found"):
        search.get("M-001")
    # Also test changed and removed frontmatter page id.
    page_file.write_text(original.replace("id: P-001", "id: P-999"), encoding="utf-8")
    with pytest.raises(EngineError, match="content_not_found"):
        search.get("P-001")
    by_path_renamed = search.get(PAGE_PATH)
    assert by_path_renamed["page_id"] == "P-999"
    assert by_path_renamed["index_fresh"] is False

    page_file.write_text(original.replace("id: P-001\n", ""), encoding="utf-8")
    with pytest.raises(EngineError, match="content_not_found"):
        search.get("P-001")
    assert search.get(PAGE_PATH)["page_id"] is None

    # Corrupt frontmatter and invalid UTF-8 map to content_read_failed.
    page_file.write_text("---\ntitle: [broken\n---\n# Broken\n", encoding="utf-8")
    with pytest.raises(EngineError, match="content_read_failed"):
        search.get(PAGE_PATH)
    page_file.write_bytes(b"\x80\x81\x82")
    with pytest.raises(EngineError, match="content_read_failed"):
        search.get(PAGE_PATH)

    # TOCTOU size drift between fstat and lstat maps to content_hash_mismatch.
    page_file.write_text(original, encoding="utf-8")
    real_fstat = search_module.fstat

    class _FakeStat:
        def __init__(self, real):
            self.st_ino = real.st_ino
            self.st_mtime_ns = real.st_mtime_ns
            self.st_size = real.st_size + 1

    monkeypatch.setattr(search_module, "fstat", lambda fd: _FakeStat(real_fstat(fd)))
    with pytest.raises(EngineError, match="content_hash_mismatch"):
        search.get(PAGE_PATH)
    monkeypatch.setattr(search_module, "fstat", real_fstat)

    # Externally deleted file maps to content_not_found rather than FileNotFoundError.
    page_file.unlink()
    with pytest.raises(EngineError, match="content_not_found"):
        search.get(PAGE_PATH)

    # Immutable archive scope keeps strict index hash verification.
    page_file.write_text(original, encoding="utf-8")
    store.index.rebuild("active")
    plan = store.execute([{"op": "archive", "paths": [PAGE_PATH], "reason": "retired"}])
    assert store.execute(confirm_plan_id=plan["plan_id"])["projection_state"] == "fresh"
    _manifest_path, bundle = next(bundles(tmp_path))
    archive_id = bundle.manifest.archive_id
    search.index.close()
    with sqlite3.connect(store.index.path("archive")) as conn:
        conn.execute("UPDATE pages SET content_hash=? WHERE archive_id=? AND page_path=?", ("0" * 64, archive_id, PAGE_PATH))
        conn.commit()
    with pytest.raises(EngineError, match="content_hash_mismatch"):
        search.get(PAGE_PATH, scope="archive", archive_id=archive_id)
