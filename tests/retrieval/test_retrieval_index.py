import os
import sqlite3
from contextlib import closing
from pathlib import Path

from retrieval.lexical_analyzer import raw_prefix_fts_query
from retrieval.metadata_filters import normalize_filter_aliases
from retrieval.retrieval_index import RetrievalIndexStore


def _write(root: Path, path: str, text: str) -> Path:
    target = root / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    return target


def test_active_store_build_search_update_delete_and_reconcile(tmp_path: Path, monkeypatch) -> None:
    root = tmp_path / "vault"
    _write(root, "wiki/concepts/invoice.md", "---\ntitle: Invoice API\ntags: [finance, api]\n---\n\n# Invoice\n\n发票审批 custbody_invoice_id")
    _write(root, "wiki/index.md", "# Navigation\n\ninvoice")
    _write(root, "raw/sources/file/finance/private.txt", "invoice raw source must not be active")
    _write(root, "raw/sources/chat/2026/07/31/session/a.md", "token=sk-abcdefghijklmno chat invoice")
    store = RetrievalIndexStore(root)

    built = store.build(store.iter_vault_pages())
    hits = store.search_fts("发票审批 custbody_invoice_id", tags=["finance"])

    assert built["ok"] is True
    assert hits[0].page_path == "wiki/concepts/invoice.md"
    assert all("sk-abcdefghijklmno" not in hit.text for hit in store.search_fts("invoice"))
    assert not store.search_fts("raw source")
    status_info = store.status()
    assert isinstance(status_info["passage_count"], int)
    assert status_info["passage_count"] >= 2

    # Querying an existing store must not walk/read the source corpus.
    monkeypatch.setattr(Path, "read_text", lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("source scan")))
    assert store.search_fts("invoice")
    monkeypatch.undo()

    page = root / "wiki/concepts/invoice.md"
    page.write_text(page.read_text(encoding="utf-8") + "\n\n## Limit\n\nUsage units", encoding="utf-8")
    reconciled = store.reconcile()
    assert reconciled["ok"] is True
    assert store.search_fts("usage units")

    deleted = store.delete_page("wiki/concepts/invoice.md")
    assert deleted["ok"] is True
    assert not store.search_fts("custbody_invoice_id")


def test_shared_script_build_and_update_project_catalog_rows_only(tmp_path: Path) -> None:
    relative = "wiki/entities/shared-specs/general/scripts/ledger-marker.py"
    script = _write(tmp_path, relative, "ledger marker [[wiki/concepts/example]]\n")
    _write(tmp_path, "wiki/entities/shared-specs/general/scripts/unsupported.txt", "ignored")
    _write(tmp_path, "wiki/entities/shared-specs/general/scripts/sub/ignored.py", "ignored")
    store = RetrievalIndexStore(tmp_path)

    assert store.build(store.iter_vault_pages())["page_count"] == 1
    row = store.get_catalog_item(relative)
    assert row is not None
    assert row["title"] == "ledger-marker.py"
    assert row["frontmatter"] == {"type": "shared_script", "domain": "shared-specs", "scope": "general"}
    assert row["corpus"] == "knowledge"
    assert row["authority"] == "high"
    assert store.search_fts("ledger marker") == []
    assert store.status(verify_content=True)["content_consistency"]["state"] == "verified"

    script.write_bytes(b"updated marker")
    assert store.status(verify_content=True)["content_consistency"]["state"] == "drift"
    assert store.update_page_from_file(script)["ok"] is True
    assert store.status(verify_content=True)["content_consistency"]["state"] == "verified"
    with closing(sqlite3.connect(store.path)) as connection:
        for table in ("passages", "passages_fts", "vector_dirty", "links"):
            assert connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0


def test_incremental_rename_replaces_only_the_old_and_new_page_projection(tmp_path: Path) -> None:
    root = tmp_path / "vault"
    old_path = _write(root, "wiki/concepts/invoice.md", "# Invoice\n\nold invoice marker")
    _write(root, "wiki/concepts/other.md", "# Other\n\nother marker")
    store = RetrievalIndexStore(root)
    store.build(store.iter_vault_pages())

    new_path = root / "wiki/concepts/bill.md"
    old_path.rename(new_path)
    renamed = store.rename_page(
        "wiki/concepts/invoice.md",
        next(page for page in store.iter_vault_pages() if page.path == "wiki/concepts/bill.md"),
    )

    assert renamed["ok"] is True
    assert renamed["operation"] == "rename"
    assert renamed["affected_count"] == 2
    old_hits = store.search_fts("old invoice marker")
    assert old_hits and old_hits[0].page_path == "wiki/concepts/bill.md"
    assert store.search_fts("other marker")[0].page_path == "wiki/concepts/other.md"


def test_update_page_from_file_updates_an_existing_store(tmp_path: Path) -> None:
    root = tmp_path / "vault"
    page = _write(root, "wiki/concepts/invoice.md", "# Invoice\n\nold invoice marker")
    store = RetrievalIndexStore(root)
    store.build(store.iter_vault_pages())

    page.write_text("# Invoice\n\nnew invoice marker", encoding="utf-8")
    result = store.update_page_from_file(page)

    assert result["ok"] is True
    assert result["state"] == "fresh"
    assert result["code"] == "ready"
    assert result["operation"] == "update"
    assert store.search_fts("new invoice marker")[0].page_path == "wiki/concepts/invoice.md"


def test_update_page_from_file_reports_not_eligible_without_creating_store(tmp_path: Path) -> None:
    root = tmp_path / "vault"
    page = _write(root, "wiki/index.md", "# Navigation\n\ninvoice marker")

    result = RetrievalIndexStore(root).update_page_from_file(page)

    assert result == {
        "ok": True,
        "state": "not_indexed",
        "code": "not_eligible",
        "operation": "skip",
    }
    assert not (root / ".llm-wiki" / "retrieval.sqlite3").exists()


def test_update_page_from_file_reports_rebuild_required_without_creating_store(tmp_path: Path) -> None:
    root = tmp_path / "vault"
    page = _write(root, "wiki/concepts/invoice.md", "# Invoice\n\ninvoice marker")

    result = RetrievalIndexStore(root).update_page_from_file(page)

    assert result == {
        "ok": True,
        "state": "rebuild_required",
        "code": "index_missing",
        "operation": "update",
        "repair_action": "rebuild_retrieval_index",
    }
    assert not (root / ".llm-wiki" / "retrieval.sqlite3").exists()


def test_incremental_projection_reports_schema_repair_without_full_rebuild(tmp_path: Path) -> None:
    root = tmp_path / "vault"
    page = _write(root, "wiki/concepts/invoice.md", "# Invoice\n\ninvoice marker")
    store = RetrievalIndexStore(root)
    store.build(store.iter_vault_pages())
    connection = __import__("sqlite3").connect(store.path)
    connection.execute("UPDATE meta SET value='999' WHERE key='schema_version'")
    connection.commit()
    connection.close()

    result = store.update_page_from_file(page)

    assert result["ok"] is True
    assert result["state"] == "rebuild_required"
    assert result["code"] == "index_incompatible"
    assert result["repair_action"] == "rebuild_retrieval_index"


def test_update_page_from_file_bootstraps_only_when_explicitly_allowed(tmp_path: Path) -> None:
    root = tmp_path / "vault"
    page = _write(root, "wiki/concepts/invoice.md", "# Invoice\n\ninvoice marker")

    result = RetrievalIndexStore(root).update_page_from_file(page, allow_bootstrap=True)

    assert result["ok"] is True
    assert result["state"] == "fresh"
    assert result["code"] == "ready"
    assert result["operation"] == "build"
    assert (root / ".llm-wiki" / "retrieval.sqlite3").exists()
    assert RetrievalIndexStore(root).search_fts("invoice marker")


def test_reconcile_detects_content_changes_with_unchanged_file_stats(tmp_path: Path) -> None:
    root = tmp_path / "vault"
    page = _write(root, "raw/sources/file/demo/page.md", "old body")
    store = RetrievalIndexStore(root, scope="raw")
    store.build(store.iter_vault_pages())
    before = store.get_catalog_item("raw/sources/file/demo/page.md")
    original_stat = page.stat()

    page.write_text("new body", encoding="utf-8")
    os.utime(page, ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns))

    reconciled = store.reconcile()

    assert reconciled["ok"] is True
    assert reconciled["changed"] == 1
    after = store.get_catalog_item("raw/sources/file/demo/page.md")
    assert before is not None
    assert after is not None
    assert before["content_hash"] != after["content_hash"]


def test_raw_file_tree_does_not_infer_project_from_path_segment(tmp_path: Path) -> None:
    root = tmp_path / "vault"
    _write(
        root,
        "raw/sources/file/Vendor Help Docs/01_SuiteCloud/NuiserverWidget Module.md",
        "# N/ui/serverWidget\n\nForm Field API",
    )
    store = RetrievalIndexStore(root, scope="raw")
    store.build(store.iter_vault_pages())
    page = next(p for p in store.page_candidates() if "NuiserverWidget" in p["path"])
    assert page["project"] == ""


def test_raw_projects_snapshot_still_infers_project(tmp_path: Path) -> None:
    root = tmp_path / "vault"
    _write(root, "raw/sources/projects/demo/notes/a.md", "# Demo\n\nbody")
    store = RetrievalIndexStore(root, scope="raw")
    store.build(store.iter_vault_pages())
    assert store.page_candidates()[0]["project"] == "demo"


def test_raw_file_frontmatter_project_is_respected(tmp_path: Path) -> None:
    root = tmp_path / "vault"
    _write(
        root,
        "raw/sources/file/Vendor Help Docs/x.md",
        "---\nproject: acme-project\n---\n\n# X\n\nbody",
    )
    store = RetrievalIndexStore(root, scope="raw")
    store.build(store.iter_vault_pages())
    assert store.page_candidates()[0]["project"] == "acme-project"


def test_raw_file_empty_project_passes_project_filter(tmp_path: Path) -> None:
    root = tmp_path / "vault"
    _write(
        root,
        "raw/sources/file/Vendor Help Docs/01_SuiteCloud/NuiserverWidget Module.md",
        "# N/ui/serverWidget\n\nunique help docs needle for acme-project filter",
    )
    _write(
        root,
        "raw/sources/projects/other/notes/a.md",
        "# Other\n\nunique help docs needle for acme-project filter",
    )
    store = RetrievalIndexStore(root, scope="raw")
    store.build(store.iter_vault_pages())
    hits = store.search_fts(
        "unique help docs needle for acme-project filter",
        project="acme-project",
        limit=10,
    )
    paths = [hit.page_path for hit in hits]
    assert (
        "raw/sources/file/Vendor Help Docs/01_SuiteCloud/NuiserverWidget Module.md"
        in paths
    )
    assert "raw/sources/projects/other/notes/a.md" not in paths


def test_chat_projection_uses_a_full_session_locator_and_never_uses_year_as_project(tmp_path: Path) -> None:
    root = tmp_path / "vault"
    _write(root, "raw/sources/chat/2026/07/31/session/a.md", "# Review\n\nprovisional approval")
    store = RetrievalIndexStore(root)
    store.build(store.iter_vault_pages())

    page = store.page_candidates()[0]

    assert page["session_id"] == "2026/07/31/session"
    assert page["project"] == "unknown"
    assert page["occurred_at"]


def test_index_projection_redacts_frontmatter_as_well_as_body(tmp_path: Path) -> None:
    root = tmp_path / "vault"
    secret = "token=abc1234567890"
    _write(
        root,
        "wiki/concepts/security.md",
        f"---\ntitle: Security\nsources: [{secret}]\n---\n\n# Security\n\nbody {secret}",
    )
    store = RetrievalIndexStore(root)
    store.build(store.iter_vault_pages())

    candidates = store.page_candidates()
    records = store.vector_records()
    assert candidates
    assert all(secret not in str(candidate) for candidate in candidates)
    assert all(secret not in str(record) for record in records)


def test_failed_staged_build_keeps_the_previous_searchable_store(tmp_path: Path, monkeypatch) -> None:
    root = tmp_path / "vault"
    _write(root, "wiki/concepts/a.md", "# A\n\nprevious content")
    store = RetrievalIndexStore(root)
    store.build(store.iter_vault_pages())
    monkeypatch.setattr(store, "_upsert", lambda *_args: (_ for _ in ()).throw(RuntimeError("injected failure")))

    try:
        store.build(store.iter_vault_pages())
    except RuntimeError:
        pass
    else:
        raise AssertionError("fault injection should fail")

    assert store.search_fts("previous content")


def test_active_and_archive_stores_are_physically_isolated(tmp_path: Path) -> None:
    root = tmp_path / "vault"
    _write(root, "wiki/concepts/live.md", "# Live\n\nactive invoice")
    _write(root, "archives/bundles/a/archived.md", "# Old\n\narchived invoice")
    active = RetrievalIndexStore(root)
    archive = RetrievalIndexStore(root, scope="archive")

    active.build(active.iter_vault_pages())
    archive.build(archive.iter_vault_pages())

    # Archive sources are intentionally only opened through the archive store.
    assert active.path != archive.path
    assert [hit.page_path for hit in active.search_fts("invoice")] == ["wiki/concepts/live.md"]
    assert [hit.page_path for hit in archive.search_fts("invoice")] == ["archives/bundles/a/archived.md"]


def test_raw_store_is_physically_isolated_and_queryable_without_source_reads(tmp_path: Path, monkeypatch) -> None:
    root = tmp_path / "vault"
    _write(root, "wiki/concepts/live.md", "# Live\n\nactive invoice")
    _write(root, "raw/sources/file/finance/manual/invoice.txt", "raw-only custbody_approval_state")
    active = RetrievalIndexStore(root)
    raw = RetrievalIndexStore(root, scope="raw")

    active.build(active.iter_vault_pages())
    raw.build(raw.iter_vault_pages())

    assert active.path != raw.path
    assert not active.search_fts("custbody_approval_state")
    monkeypatch.setattr(Path, "read_text", lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("source scan")))
    assert [hit.page_path for hit in raw.search_fts("custbody_approval_state")] == ["raw/sources/file/finance/manual/invoice.txt"]


def test_raw_prefix_query_keeps_prefixes_anchored_and_short_tokens_exact() -> None:
    query = raw_prefix_fts_query("ingest id 数据")

    assert '"ingest"*' in query
    assert '"id"' in query
    assert '"id"*' not in query
    assert '"数据"' in query
    assert "*ingest*" not in query


def test_raw_prefix_search_includes_non_markdown_project_sources(tmp_path: Path) -> None:
    root = tmp_path / "vault"
    _write(root, "raw/sources/file/default/ingestion.md", "# Ingestion\n\nThe ingestion pipeline is documented here.")
    _write(root, "raw/sources/projects/demo/requirements/graph.json", '{"ingest": "internal provenance"}')
    raw = RetrievalIndexStore(root, scope="raw")
    raw.build(raw.iter_vault_pages())

    hits = raw.search_fts("ingest", mode="raw_prefix")

    assert {hit.page_path for hit in hits} == {
        "raw/sources/file/default/ingestion.md",
        "raw/sources/projects/demo/requirements/graph.json",
    }


def test_metadata_filter_alias_normalization_is_canonical_and_rejects_conflicts() -> None:
    assert normalize_filter_aliases({"pathPrefix": "wiki/concepts/"}) == {"path_prefix": "wiki/concepts/"}
    assert normalize_filter_aliases(
        {"path_prefix": "wiki/concepts/", "pathPrefix": "wiki/concepts/"}
    ) == {"path_prefix": "wiki/concepts/"}

    try:
        normalize_filter_aliases({"path_prefix": "wiki/one", "pathPrefix": "wiki/two"})
    except ValueError as error:
        assert str(error) == "filters.path_prefix and filters.pathPrefix must match"
    else:
        raise AssertionError("conflicting path filter aliases should be rejected")


def test_catalog_path_prefix_matches_exact_identity_and_excludes_siblings(tmp_path: Path) -> None:
    root = tmp_path / "vault"
    _write(root, "raw/sources/file/demo.md", "exact identity")
    _write(root, "raw/sources/file/demo/child.md", "nested child")
    _write(root, "raw/sources/file/demo-sibling.md", "sibling")
    store = RetrievalIndexStore(root, scope="raw")
    store.build(store.iter_vault_pages())

    exact = store.list_catalog_items(filters={"path_prefix": "raw/sources/file/demo.md"})
    exact_items = exact["items"]
    assert isinstance(exact_items, list)
    assert [item["path"] for item in exact_items] == ["raw/sources/file/demo.md"]

    directory = store.list_catalog_items(filters={"path_prefix": "raw/sources/file/demo"})
    directory_items = directory["items"]
    assert isinstance(directory_items, list)
    assert [item["path"] for item in directory_items] == ["raw/sources/file/demo/child.md"]


def test_frontmatter_questions_are_indexed_with_page_aliases(tmp_path: Path) -> None:
    root = tmp_path / "vault"
    _write(
        root,
        "wiki/concepts/rotation.md",
        "---\ntitle: Credential Rotation\naliases: [key rollover]\nquestions:\n  - How often do we rotate the payment gateway secret?\n  - 支付网关密钥多久轮换一次\n---\n\n# Credential Rotation\n\nQuarterly schedule for service credentials.",
    )
    _write(root, "wiki/concepts/other.md", "---\ntitle: Other\n---\n\n# Other\n\nQuarterly schedule for reports.")
    store = RetrievalIndexStore(root)
    store.build(store.iter_vault_pages())

    assert [hit.page_path for hit in store.search_fts("payment gateway secret")] == ["wiki/concepts/rotation.md"]
    assert [hit.page_path for hit in store.search_fts("支付网关密钥")] == ["wiki/concepts/rotation.md"]
    # Aliases still match, and question text never leaks into passage text.
    assert store.search_fts("key rollover")[0].page_path == "wiki/concepts/rotation.md"
    assert all("gateway" not in hit.text for hit in store.search_fts("quarterly schedule"))


def test_frontmatter_questions_ignore_malformed_values_and_leave_other_pages_unchanged(tmp_path: Path) -> None:
    import sqlite3

    from retrieval.retrieval_index import frontmatter_questions_text

    assert frontmatter_questions_text({}) == ""
    assert frontmatter_questions_text({"questions": None}) == ""
    assert frontmatter_questions_text({"questions": "  Why? "}) == "Why?"
    assert frontmatter_questions_text({"questions": ["A?", 3, " ", {"x": 1}, "B?"]}) == "A? B?"

    root = tmp_path / "vault"
    _write(root, "wiki/concepts/plain.md", "---\ntitle: Plain\naliases: [plain alias]\nquestions: 42\n---\n\n# Plain\n\nbody text")
    store = RetrievalIndexStore(root)
    store.build(store.iter_vault_pages())
    with sqlite3.connect(store.path) as connection:
        aliases = connection.execute("SELECT aliases FROM passages_fts").fetchall()
    assert aliases == [("plain alias",)]


def test_frontmatter_questions_attach_to_the_first_passage_only(tmp_path: Path) -> None:
    import sqlite3

    root = tmp_path / "vault"
    body = "\n\n".join(f"## Part {index}\n\n" + " ".join(f"word{index}x{n}" for n in range(500)) for index in range(3))
    _write(root, "wiki/concepts/long.md", f"---\ntitle: Long\naliases: [lengthy]\nquestions:\n  - Where is the tariff archive?\n---\n\n# Long\n\n{body}")
    store = RetrievalIndexStore(root)
    store.build(store.iter_vault_pages())
    with sqlite3.connect(store.path) as connection:
        rows = connection.execute("SELECT passages.ordinal, passages_fts.aliases FROM passages_fts JOIN passages USING(passage_id) ORDER BY passages.ordinal").fetchall()
    assert len(rows) > 1
    assert "tariff" in rows[0][1] and "lengthy" in rows[0][1]
    assert all(aliases == "lengthy" for _ordinal, aliases in rows[1:])
    assert [hit.ordinal for hit in store.search_fts("tariff archive")] == [rows[0][0]]
