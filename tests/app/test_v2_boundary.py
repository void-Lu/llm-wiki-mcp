from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from time import sleep

import anyio
import pytest
from mcp.types import CallToolResult

from app import cli as app_cli
from app.instructions import SERVER_INSTRUCTIONS
from app import server as app_server
from common.privacy_policy import LocatorError
from engine.files import EngineError, digest
from engine.index import IndexStore
from engine.store import Store
from eval.bench import _tree, stdio_session
from runtime.config import EngineConfig
from runtime.runtime_config import RetrievalSettings, RrfWeights, write_global_config

PAGE = "wiki/projects/plant/reference/receiving.md"
RAW = "raw/sources/reference.md"
RAW_HINT = "raw/sources/undistilled.md"
BODY = "## Checklist\n" + "Inspect receiving manifests and dispatch receipts. 中文配送\n" * 30


def test_server_warmup_and_cli_import_do_not_write_to_stdout():
    result = subprocess.run(
        [sys.executable, "-c", "import app.server; app.server.warmup(); import app.cli"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert result.stdout == ""
    assert "Building prefix dict" not in result.stderr
    assert "Loading model" not in result.stderr


def test_reorganization_operations_have_strict_boundary_validation():
    app_server._validate_ops([{"op": "move_page", "page_id": "P-001",
                               "target_path": "wiki/concepts/topic/page.md", "project": ""}])
    app_server._validate_ops([{"op": "merge_pages", "path": "wiki/global/target.md",
                               "from_pages": ["P-002"],
                               "content": "---\nsuperseded_by: P-001\nrelated_objects:\n- P-002\n---\n# Merged",
                               "update_links": True,
                               "related_objects": ["wiki/global/other"],
                               "frontmatter_patch": {"superseded_by": "P-001"}}])
    app_server._validate_ops([{"op": "upsert_page", "path": "wiki/global/page.md",
                               "content": "---\nsuperseded_by: P-001\n---\n# Page"}])
    with pytest.raises(EngineError, match="invalid_operation_fields"):
        app_server._validate_ops([{"op": "move_page", "path": "wiki/global/a.md",
                                   "target_path": "wiki/global/b.md", "update_links": "yes"}])
    with pytest.raises(EngineError, match="invalid_operation_fields"):
        app_server._validate_ops([{"op": "merge_pages", "path": "wiki/global/a.md",
                                   "from_pages": [f"wiki/global/{index}.md" for index in range(11)],
                                   "content": "# Merged"}])
    with pytest.raises(EngineError, match="invalid_operation_fields"):
        app_server._validate_ops([{"op": "merge_pages", "path": "wiki/global/a.md",
                                   "from_pages": ["P-002"], "content": "# Merged",
                                   "expected_source_hashes": {"P-invalid": "a" * 64}}])


def test_wiki_upsert_tool_reorganizes_with_spec_and_privacy_projection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    config_dir = tmp_path / "config"
    root = tmp_path / "vault"
    target, source = "wiki/global/target.md", "wiki/global/source.md"
    spec = "wiki/projects/demo/specs/reference.md"
    _seed(root, target, "---\nid: P-001\ntitle: Target\n---\n# Target\n\nExisting target.")
    _seed(root, source, "---\nid: P-002\ntitle: Source\n---\n# Source\n\nSource body.")
    spec_content = "---\nid: P-003\ntitle: Reference\n---\n# Reference\n\n[[P-002]]"
    _seed(root, spec, spec_content)
    write_global_config(config_dir / "config.yaml", vault_name="fixture", vault_root=root)
    monkeypatch.setenv("LLM_WIKI_CONFIG_DIR", str(config_dir))
    monkeypatch.setattr(app_server, "_config_snapshot", None)

    async def call(arguments: dict[str, Any]) -> dict[str, Any]:
        response = await app_server.mcp.call_tool("wiki_upsert", arguments)
        assert not response.is_error
        assert isinstance(response.structured_content, dict)
        return response.structured_content

    secret = "api_key=secretValue123456"
    preview = anyio.run(call, {"ops": [{
        "op": "merge_pages", "path": target, "from_pages": [source],
        "content": f"---\ntitle: Target\ndescription: '{secret}'\n---\n# Target\n\n{secret}",
        "related_objects": ["wiki/global/target"],
        "frontmatter_patch": {"superseded_by": "P-001"},
    }]})
    assert preview["status"] == "needs_confirmation"
    expected_reference = [{"path": spec, "target": "P-002"}]
    assert preview["unresolved_spec_references"] == expected_reference, preview
    assert str(root) not in json.dumps(preview)

    committed = anyio.run(call, {"confirm_plan_id": preview["plan_id"]})
    assert committed["status"] == "committed"
    assert committed["unresolved_spec_references"] == expected_reference
    saved = (root / target).read_text(encoding="utf-8")
    assert secret not in saved
    assert "[REDACTED_SECRET]" in saved
    assert (root / spec).read_text(encoding="utf-8") == spec_content


def _cli(
    config: Path,
    *args: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> dict[str, Any]:
    monkeypatch.setenv("LLM_WIKI_CONFIG_DIR", str(config))
    capsys.readouterr()
    returncode = app_cli.main(list(args))
    captured = capsys.readouterr()
    assert captured.out, captured.err
    payload = json.loads(captured.out)
    assert returncode == (0 if payload["ok"] else 2)
    return payload


def _cli_subprocess(config: Path, *args: str) -> dict[str, Any]:
    result = subprocess.run(
        [sys.executable, "-m", "app.cli", *args],
        env={**os.environ, "LLM_WIKI_CONFIG_DIR": str(config), "PYTHONPATH": str(Path("src").resolve())},
        encoding="utf-8", capture_output=True, check=False, timeout=30,
    )
    assert result.stdout, result.stderr
    payload = json.loads(result.stdout)
    assert result.returncode == (0 if payload["ok"] else 2)
    return payload


def _seed(root: Path, relative: str, body: str | bytes) -> None:
    page = root / relative
    page.parent.mkdir(parents=True, exist_ok=True)
    page.write_bytes(body.encode() if isinstance(body, str) else body)


def test_server_configuration_is_an_immutable_process_snapshot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config_dir = tmp_path / "config"
    first, second = tmp_path / "first", tmp_path / "second"
    write_global_config(config_dir / "config.yaml", vault_name="fixture", vault_root=first)
    monkeypatch.setenv("LLM_WIKI_CONFIG_DIR", str(config_dir))
    monkeypatch.setattr(app_server, "_config_snapshot", None)
    snapshot = app_server._initialize_config()

    write_global_config(config_dir / "config.yaml", vault_name="fixture", vault_root=second)

    assert app_server._initialize_config() is snapshot
    assert app_server._engine_config(None).vault.root == first.resolve()
    assert app_server._engine_config("fixture").vault.root == first.resolve()


def test_server_engine_uses_graph_expansion_from_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config_dir = tmp_path / "config"
    config_path = config_dir / "config.yaml"
    root = tmp_path / "vault"
    _seed(root, "wiki/global/catalog.md", "# Dispatch Catalog\n\nRegistry for outgoing pickups.")
    _seed(root, "wiki/global/team.md", "# Dock Team\n\nMaintains the manifest. See [[catalog]].")
    IndexStore(root).rebuild()
    write_global_config(config_path, vault_name="fixture", vault_root=root,
                        retrieval={"graph_expansion": False})
    monkeypatch.setenv("LLM_WIKI_CONFIG_DIR", str(config_dir))
    monkeypatch.setattr(app_server, "_config_snapshot", None)

    async def recall_paths() -> set[str]:
        response = await app_server.mcp.call_tool("wiki_recall", {
            "query": "outgoing pickups", "limit": 10, "format": "json",
        })
        assert not response.is_error
        assert isinstance(response.structured_content, dict)
        assert response.structured_content["ok"] is True
        return {hit["path"] for hit in response.structured_content["hits"]}

    without_graph = anyio.run(recall_paths)
    assert "wiki/global/catalog.md" in without_graph
    assert "wiki/global/team.md" not in without_graph

    write_global_config(config_path, vault_name="fixture", vault_root=root,
                        retrieval={"graph_expansion": True})
    monkeypatch.setattr(app_server, "_config_snapshot", None)
    with_graph = anyio.run(recall_paths)
    assert "wiki/global/team.md" in with_graph


def test_json_2600_long_code_page_does_not_leak_fts_fields(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config_dir = tmp_path / "config"
    root = tmp_path / "vault"
    identifiers = "\n".join(f"LongGeneratedIdentifier{index:04d}" for index in range(800))
    content = (
        "# TaxCalculationService Configuration\n\n"
        "The TaxCalculationService configuration describes the endpoint behavior.\n\n"
        f"```ts\n{identifiers}\n```\n"
    )
    _seed(root, "wiki/global/tax-calculation-service.md", content)
    IndexStore(root).rebuild()
    write_global_config(config_dir / "config.yaml", vault_name="fixture", vault_root=root,
                        retrieval={"graph_expansion": False})
    monkeypatch.setenv("LLM_WIKI_CONFIG_DIR", str(config_dir))
    monkeypatch.setattr(app_server, "_config_snapshot", None)
    app_server._engine.cache_clear()

    search, _ = app_server._engines(None)
    with IndexStore(root).snapshot("active") as conn:
        code_terms = conn.execute("SELECT code_tokens FROM passages_fts LIMIT 1").fetchone()[0]
    assert len(code_terms.encode()) > 2600

    async def recall() -> CallToolResult:
        return await app_server.mcp.call_tool("wiki_recall", {
            "query": "TaxCalculationService configuration", "format": "json", "budget": 2600,
            "raw_fallback": False,
        })

    response = anyio.run(recall)
    assert not response.is_error, response.structured_content
    assert len(response.model_dump_json(by_alias=True, exclude_none=True).encode()) <= 2600
    assert response.structured_content["hits"]
    assert all("alias_norms" not in hit and "code_terms" not in hit
               for hit in response.structured_content["hits"])
    direct = search.recall("TaxCalculationService configuration", raw_fallback=False)
    assert direct["hits"]
    assert all("alias_norms" not in hit and "code_terms" not in hit for hit in direct["hits"])
    too_small = search.recall("TaxCalculationService configuration", raw_fallback=False, budget=0)
    assert too_small["hits"] == []
    assert too_small["code"] == "content_budget_too_small"


def test_budget_removal_prefers_tail_singleton_before_conflict_pair() -> None:
    hits = [
        {"path": "wiki/tail-singleton.md", "page_id": "P-3"},
        {"path": "wiki/a.md", "page_id": "P-1", "conflicts_with": ["P-2"]},
        {"path": "wiki/b.md", "page_id": "P-2", "conflicts_with": ["P-1"]},
    ]
    assert app_server._budget_removal_indices(hits) == [0]


def test_server_instructions_and_tools_are_always_full(monkeypatch: pytest.MonkeyPatch) -> None:
    assert all(name in SERVER_INSTRUCTIONS for name in (
        "wiki_recall", "wiki_get", "wiki_upsert", "wiki_list", "wiki_spec",
    ))
    assert "query=[...]" in SERVER_INSTRUCTIONS
    assert "aliases and tier" in SERVER_INSTRUCTIONS
    assert "only for complex writes, shared-spec, CLI, or recovery" in SERVER_INSTRUCTIONS
    async def exercise() -> None:
        tools = await app_server.mcp.list_tools()
        assert {tool.name for tool in tools} == {
            "wiki_recall", "wiki_get", "wiki_upsert", "wiki_list", "wiki_spec",
        }
        assert all(tool.input_schema["additionalProperties"] is False for tool in tools)

    anyio.run(exercise)


@pytest.mark.parametrize("response_format", ["compact", "json"])
def test_recall_budget_trims_all_long_hits_before_dropping_and_projects_hits_once(
    response_format: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    hits = [
        {
            "path": f"wiki/global/hit-{index}.md", "scope": "active", "content_hash": f"{index:064x}",
            "page_id": f"P-{index + 1:03d}", "title": f"Hit {index}", "tier": "fact",
            "updated": "2026-12-09", "status": "active", "text": f"hit-{index} " * 300,
        }
        for index in range(6)
    ]
    search = SimpleNamespace(
        index=SimpleNamespace(root=tmp_path),
        recall=lambda *_args, **_kwargs: {"ok": True, "scope": "active", "hits": hits},
    )
    monkeypatch.setattr(app_server, "_engines", lambda _vault: (search, None))
    projected = []
    project = app_server._project

    def count_projection(value: object, root: Path | None = None) -> dict[str, Any]:
        if isinstance(value, dict) and isinstance(value.get("hits"), list):
            projected.extend(hit["path"] for hit in value["hits"] if hit.get("path") and "text" in hit)
        return project(value, root)

    monkeypatch.setattr(app_server, "_project", count_projection)
    response = app_server.wiki_recall(query="synthetic", format=response_format, budget=1800)

    assert not response.is_error
    if response_format == "json":
        assert len(response.structured_content["hits"]) > 1
        assert response.structured_content["path_scope"] == "vault_relative"
    else:
        assert response.structured_content is None
        assert not response.content[0].text.startswith("{")
    assert len(response.model_dump_json(by_alias=True, exclude_none=True).encode()) <= 1800
    assert projected == [hit["path"] for hit in hits]


@pytest.mark.parametrize("response_format", ["compact", "json"])
def test_recall_budget_reports_when_only_conflict_pair_cannot_fit(
    response_format: str, tmp_path: Path, monkeypatch,
) -> None:
    peer_a, peer_b = "P-101", "P-102"
    path_a = "wiki/global/" + "a" * 150 + ".md"
    path_b = "wiki/global/" + "b" * 150 + ".md"
    hits = [
        {"path": "wiki/global/standalone.md", "scope": "active", "page_id": "P-100", "text": "Keep this."},
        {"path": path_a, "scope": "active", "page_id": peer_a, "conflicts_with": [peer_b],
         "text": f"[CONFLICT with {peer_b}] " + "a" * 500},
        {"path": path_b, "scope": "active", "page_id": peer_b, "conflicts_with": [peer_a],
         "text": f"[CONFLICT with {peer_a}] " + "b" * 500},
    ]
    search = SimpleNamespace(
        index=SimpleNamespace(root=tmp_path),
        recall=lambda *_args, **_kwargs: {"ok": True, "scope": "active", "hits": hits},
    )
    monkeypatch.setattr(app_server, "_engines", lambda _vault: (search, None))

    response = app_server.wiki_recall(query="synthetic", format=response_format, budget=512)

    assert response.is_error
    assert response.structured_content["code"] == "content_budget_too_small"


def test_recall_brief_checks_io_path_before_reading_metadata(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    brief = tmp_path / "wiki/memories/brief.md"
    brief.parent.mkdir(parents=True)
    brief.write_text("short brief", encoding="utf-8")
    brief_stat = brief.lstat()
    search = SimpleNamespace(
        index=SimpleNamespace(root=tmp_path),
        recall=lambda *_args, **_kwargs: {"ok": True, "scope": "active", "hits": [{"text": "match"}]},
    )
    monkeypatch.setattr(app_server, "_engines", lambda _vault: (search, None))
    monkeypatch.setattr(app_server, "_cached_brief", lambda *_args: "short brief")
    paths: list[Path] = []
    original_io_path = app_server.io_path
    original_check_link = app_server.Privacy.check_link
    brief_checks = 0

    def track_io_path(path: Path) -> Path:
        paths.append(Path(path))
        return original_io_path(path)

    def reject_second_brief_check(info) -> None:
        nonlocal brief_checks
        if (info.st_dev, info.st_ino) == (brief_stat.st_dev, brief_stat.st_ino):
            brief_checks += 1
            if brief_checks == 2:
                raise LocatorError("path_escape")
        original_check_link(info)

    monkeypatch.setattr(app_server, "io_path", track_io_path)
    monkeypatch.setattr(app_server.Privacy, "check_link", staticmethod(reject_second_brief_check))

    with pytest.raises(LocatorError) as error:
        app_server.wiki_recall(query="synthetic", include_brief=True)
    assert error.value.code == "path_escape"
    assert brief in paths


def test_compact_long_paths_keep_a_readable_leading_snippet(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    hits = [{
        "path": f"raw/sources/{index}-" + "x" * (255 - len(f"raw/sources/{index}-.md")) + ".md",
        "scope": "raw", "page_id": f"P-{index + 1}", "tier": "raw_fallback",
        "text": "Evidence remains readable. " * 80,
    } for index in range(6)]
    assert all(len(hit["path"]) == 255 for hit in hits)
    search = SimpleNamespace(
        index=SimpleNamespace(root=tmp_path),
        recall=lambda *_args, **_kwargs: {"ok": True, "scope": "raw", "hits": hits},
    )
    monkeypatch.setattr(app_server, "_engines", lambda _vault: (search, None))
    original_text = [hit["text"] for hit in hits]
    for hit in hits:
        hit["text"] = ""
    empty = app_server.wiki_recall(query="synthetic", format="compact", budget=1773)
    assert app_server._bytes(empty) <= 1773
    for hit, text in zip(hits, original_text):
        hit["text"] = text

    response = app_server.wiki_recall(query="synthetic", format="compact", budget=1773)

    assert not response.is_error
    assert len(response.model_dump_json(by_alias=True, exclude_none=True).encode()) <= 1773
    rows = [line.split(": ", 1)[1] for line in response.content[0].text.splitlines() if "raw/sources/" in line]
    assert rows and all(len(row.encode()) >= 80 for row in rows)
    assert len(rows) < len(hits)


def test_compact_truncation_keeps_promote_hint_whole(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    hint = "PROMOTE_HINT: hit >=2x; distill key facts via wiki_upsert"
    hits = [{
        "path": "raw/sources/guide.md", "scope": "raw", "page_id": "P-1", "tier": "raw_fallback",
        "promote_hint": hint, "text": "Evidence is useful. " * 100 + f"\n\n{hint}",
    }]
    search = SimpleNamespace(
        index=SimpleNamespace(root=tmp_path),
        recall=lambda *_args, **_kwargs: {"ok": True, "scope": "raw", "hits": hits},
    )
    monkeypatch.setattr(app_server, "_engines", lambda _vault: (search, None))

    response = app_server.wiki_recall(query="synthetic", format="compact", budget=512)

    assert not response.is_error
    assert len(response.model_dump_json(by_alias=True, exclude_none=True).encode()) <= 512
    text = response.content[0].text
    assert text.count(hint) == 1
    evidence_rows = [line for line in text.splitlines() if "Evidence" in line]
    assert evidence_rows and len(evidence_rows[0].encode()) < len("Evidence is useful. " * 100)
    assert all("PROMOTE_HINT" not in line for line in evidence_rows)


def test_compact_raw_promotion_hint_does_not_change_returned_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    hint = "PROMOTE_HINT: hit >=2x; distill key facts via wiki_upsert"
    source_hits = [{
        "path": f"raw/sources/{index}-" + "x" * (255 - len(f"raw/sources/{index}-.md")) + ".md",
        "scope": "raw", "page_id": f"P-{index + 1}", "tier": "raw_fallback",
        "text": "Evidence remains readable. " * 80,
    } for index in range(6)]
    calls = 0

    def recall(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        hits = [dict(hit) for hit in source_hits]
        if calls > 1:
            for hit in hits:
                hit["promote_hint"] = hint
                hit["text"] += f"\n\n{hint}"
        return {"ok": True, "scope": "raw", "hits": hits}

    search = SimpleNamespace(index=SimpleNamespace(root=tmp_path), recall=recall)
    monkeypatch.setattr(app_server, "_engines", lambda _vault: (search, None))

    first = app_server.wiki_recall(query="synthetic", format="compact", budget=1773)
    second = app_server.wiki_recall(query="synthetic", format="compact", budget=1773)
    targets = lambda response: [line.split("] ", 1)[1].split(": ", 1)[0]
        for line in response.content[0].text.splitlines() if "] raw/sources/" in line]

    assert not first.is_error and not second.is_error
    assert targets(first) == targets(second)


def test_compact_recall_inlines_brief_without_structured_payload(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    brief = tmp_path / "wiki/memories/brief.md"
    brief.parent.mkdir(parents=True)
    brief.write_text("daily priorities", encoding="utf-8")
    search = SimpleNamespace(
        index=SimpleNamespace(root=tmp_path),
        recall=lambda *_args, **_kwargs: {
            "ok": True, "scope": "active", "hits": [{"path": "wiki/global/note.md", "text": "useful note"}],
        },
    )
    monkeypatch.setattr(app_server, "_engines", lambda _vault: (search, None))
    monkeypatch.setattr(app_server, "_cached_brief", lambda *_args: "daily priorities")

    response = app_server.wiki_recall(query="synthetic", include_brief=True)

    assert response.structured_content is None
    assert response.content[0].text.startswith("STATUS: OK (")
    assert "BRIEF: daily priorities" in response.content[0].text


def test_result_always_has_serialized_content(tmp_path: Path) -> None:
    response = app_server._result({"ok": True, "value": "ready"}, tmp_path)
    assert len(response.content) == 1
    assert json.loads(response.content[0].text) == response.structured_content


def test_server_engine_defaults_to_strict_content_hash_and_detects_external_edits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    app_server._engine.cache_clear()
    store = Store(tmp_path)
    store.execute([{"op": "upsert_page", "path": "wiki/global/engine-default.md",
                    "title": "Engine Default", "content": "# Engine Default\n\nDefault mode marker."}])
    retrieval = RetrievalSettings()
    search, _ = app_server._engine(tmp_path.resolve(), "fixture", retrieval, RrfWeights(), 10.0, ())
    assert search.freshness_mode == "content_hash"
    monkeypatch.setattr(app_server, "_engines", lambda _vault: (search, store))
    response = app_server.wiki_recall(query="Default mode marker", format="json", raw_fallback=False)
    assert response.structured_content["hits"]

    page = tmp_path / "wiki/global/engine-default.md"
    before = page.stat()
    page.write_bytes(page.read_bytes().replace(b"Default mode marker", b"Changed mode marker"))
    os.utime(page, ns=(before.st_atime_ns, before.st_mtime_ns))
    stale = app_server.wiki_recall(query="Default mode marker", format="json", raw_fallback=False)
    assert stale.structured_content["ok"] is False
    assert stale.structured_content["code"] == "index_stale"

    for mode in ("content_hash", "metadata_fast"):
        explicit = RetrievalSettings(freshness_mode=mode)
        configured, _ = app_server._engine(
            tmp_path / mode, f"fixture-{mode}", explicit, RrfWeights(), 10.0, (),
        )
        assert configured.freshness_mode == mode

    legacy_root = tmp_path / "legacy-data-version"
    legacy_page = legacy_root / "wiki/global/legacy.md"
    Store(legacy_root).execute([{
        "op": "upsert_page", "path": "wiki/global/legacy.md", "title": "Legacy Freshness",
        "content": "# Legacy Freshness\n\nOriginal external freshness marker.",
    }])
    legacy_settings = RetrievalSettings(freshness_mode="data_version")
    legacy_search, _ = app_server._engine(
        legacy_root.resolve(), "fixture-data-version", legacy_settings, RrfWeights(), 10.0, (),
    )
    assert legacy_search.freshness_mode == "content_hash"
    before = legacy_page.stat()
    legacy_page.write_bytes(legacy_page.read_bytes().replace(b"Original", b"Changed!"))
    os.utime(legacy_page, ns=(before.st_atime_ns, before.st_mtime_ns))
    stale = legacy_search.recall("Original external freshness marker", raw_fallback=False)
    assert stale["ok"] is False
    assert stale["code"] == "index_stale"
    app_server._engine.cache_clear()


def test_stdio_tool_results_keep_json_text_for_empty_binary_and_errors(tmp_path: Path) -> None:
    root = tmp_path / "vault"
    specs = tmp_path / "specs"
    _seed(root, "wiki/global/empty.md", "")
    _seed(root, "raw/sources/binary.png", b"\x89PNG\x00")
    _seed(specs, "document.md", "# Spec")
    IndexStore(root).rebuild()

    async def exercise() -> None:
        async with stdio_session(root) as (session, _details):
            async def assert_json_result(name: str, arguments: dict[str, Any]) -> CallToolResult:
                result = await session.call_tool(name, arguments)
                assert isinstance(result, CallToolResult)
                assert result.content and result.content[0].text
                assert isinstance(result.structured_content, dict)
                assert json.loads(result.content[0].text) == result.structured_content
                return result

            await assert_json_result("wiki_list", {"scope": "active"})
            await assert_json_result("wiki_upsert", {
                "ops": [{"op": "upsert_page", "path": "wiki/global/preview.md",
                         "title": "Preview", "content": "# Preview"}],
            })
            await assert_json_result("wiki_spec", {
                "mode": "shared", "action": "preview", "source_root": str(specs),
            })
            await assert_json_result("wiki_get", {"target": "wiki/global/empty.md"})
            await assert_json_result("wiki_get", {"target": "raw/sources/binary.png"})
            error = await assert_json_result("wiki_get", {"target": "wiki/global/missing.md"})
            assert error.is_error

    anyio.run(exercise)


def test_server_rejects_removed_profile_argument(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(app_server, "_initialize_config", lambda: None)
    monkeypatch.setattr(app_server.mcp, "run", lambda: None)
    monkeypatch.setattr("sys.argv", ["llm-wiki-mcp-server", "--profile", "core"])
    with pytest.raises(SystemExit):
        app_server.main()


def test_call_tool_uses_selected_engine_timeout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config_path = tmp_path / "config.yaml"
    write_global_config(config_path, vault_name="fixture", vault_root=tmp_path / "vault")
    config = EngineConfig.load("fixture", config_path, timeout_seconds=0.01)
    monkeypatch.setattr(app_server, "_engine_config", lambda _vault: config)
    monkeypatch.setitem(app_server._handlers, "wiki_recall", lambda **_kwargs: sleep(0.05))

    async def call() -> dict[str, Any]:
        response = await app_server.mcp.call_tool("wiki_recall", {"query": "delayed"})
        assert isinstance(response.structured_content, dict)
        return response.structured_content

    payload = anyio.run(call)
    assert payload["code"] == "query_timeout"


def test_call_tool_explains_vault_path_misuse(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config_dir = tmp_path / "config"
    root = tmp_path / "registered-vault"
    write_global_config(config_dir / "config.yaml", vault_name="primary", vault_root=root)
    monkeypatch.setenv("LLM_WIKI_CONFIG_DIR", str(config_dir))
    monkeypatch.setattr(app_server, "_config_snapshot", None)

    async def call() -> dict[str, Any]:
        response = await app_server.mcp.call_tool("wiki_list", {"vault": str(root)})
        assert isinstance(response.structured_content, dict)
        return response.structured_content

    payload = anyio.run(call)
    assert payload["code"] == "vault_path_not_name"
    assert "primary" in payload["message"]
    assert "default vault" in payload["message"]
    assert str(root) not in payload["message"]


@pytest.mark.parametrize("sensitive_name", ["sk-1234567890ab", "13800138000"])
def test_call_tool_keeps_friendly_error_for_sensitive_vault_name(
    sensitive_name: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    config_dir = tmp_path / "config"
    root = tmp_path / "registered-vault"
    write_global_config(config_dir / "config.yaml", vault_name=sensitive_name, vault_root=root)
    monkeypatch.setenv("LLM_WIKI_CONFIG_DIR", str(config_dir))
    monkeypatch.setattr(app_server, "_config_snapshot", None)

    async def call() -> dict[str, Any]:
        response = await app_server.mcp.call_tool("wiki_list", {"vault": str(root)})
        assert isinstance(response.structured_content, dict)
        return response.structured_content

    payload = anyio.run(call)
    assert payload["code"] == "vault_path_not_name"
    assert "logical name only" in payload["message"]
    assert sensitive_name not in payload["message"]
    assert payload["message"] != "The operation could not be completed."


def test_cli_explains_vault_path_misuse(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    config_dir = tmp_path / "config"
    root = tmp_path / "registered-vault"
    write_global_config(config_dir / "config.yaml", vault_name="primary", vault_root=root)

    payload = _cli(config_dir, "status", "--vault", str(root), monkeypatch=monkeypatch, capsys=capsys)

    assert payload["code"] == "vault_path_not_name"
    assert "primary" in payload["message"]
    assert str(root) not in payload["message"]


def test_cli_init_rebuild_and_status_preserve_legacy_vault(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    root = tmp_path / "vault"
    cfg = tmp_path / "config"
    options = ("--root", str(root))
    assert _cli(cfg, "init", *options, monkeypatch=monkeypatch, capsys=capsys)["ok"]
    assert (root / "wiki/memories/brief.md").is_file()
    assert all((root / "wiki/entities" / category).is_dir()
               for category in ("shared-specs", "systems", "tools", "vendors", "people"))
    before = _tree(tmp_path)
    assert not any(path.endswith(("/index.md", "/_index.md", "/overview.md", "/log.md")) for path in before)
    assert _cli(cfg, "init", *options, monkeypatch=monkeypatch, capsys=capsys)["ok"]
    assert _tree(tmp_path) == before
    assert _cli(cfg, "status", *options, monkeypatch=monkeypatch, capsys=capsys)["scopes"]["active"]["code"] == "index_missing"
    assert _tree(tmp_path) == before
    for path in (PAGE, "wiki/log.md", "wiki/index.md", "wiki/global/_index.md", "wiki/overview.md"):
        _seed(root, path, "# Historical bytes\r\n\r\nPreserve manual content.\r\n")
    facts = _tree(root / "wiki")
    assert _cli(cfg, "init", *options, monkeypatch=monkeypatch, capsys=capsys)["ok"]
    assert _cli(cfg, "index", "build", *options, monkeypatch=monkeypatch, capsys=capsys)["ok"]
    assert _tree(root / "wiki") == facts
    before = _tree(root)
    status_payload = _cli_subprocess(cfg, "status", *options)
    assert status_payload["ok"]
    assert status_payload["server"]["version"]
    assert status_payload["server"]["revision"]
    assert _cli(cfg, "index", "status", *options, monkeypatch=monkeypatch, capsys=capsys)["ok"]
    assert _cli(cfg, "index", "update", *options, monkeypatch=monkeypatch, capsys=capsys)["ok"]
    assert _tree(root) == before


def test_cli_no_longer_accepts_no_set_env() -> None:
    with pytest.raises(SystemExit):
        app_cli._parser().parse_args(["init", "--no-set-env"])
    with pytest.raises(SystemExit):
        app_cli._parser().parse_args(["config", "rename-vault", "--to", "new", "--no-set-env"])


def test_stdio_five_tools_conflicts_readback_and_strict_validation(tmp_path: Path) -> None:
    root = tmp_path / "vault"
    specs = tmp_path / "local-specs"
    _seed(root, PAGE, f"---\nid: P-011\ntitle: Receiving\nproject: plant\ntags: [dock]\n"
                      f"description: Receiving workflow\ntier: observation\nupdated: '2024-01-02T03:04:05Z'\n"
                      f"locked_fields: [title]\nsources: [{RAW}]\n---\n{BODY}")
    _seed(root, RAW, "# Raw receiving reference")
    _seed(root, RAW_HINT, "# Raw fallback hint marker")
    _seed(root, "raw/sources/binary.png", b"\x89PNG\x00")
    _seed(specs, "document.md", "# Mirrored")
    _seed(specs, "specs/standard.md", "---\napplies_to: {area: plant}\nconditions: dry\n---\n# Standard")
    _seed(specs, "scripts/normalize.py", b"print(1)\r\n")
    IndexStore(root).rebuild()

    async def exercise() -> None:
        async with stdio_session(root) as (session, details):
            names = ["wiki_recall", "wiki_get", "wiki_upsert", "wiki_list", "wiki_spec"]
            tools = (await session.list_tools()).tools
            assert [tool.name for tool in tools] == names
            assert details["tool_count"] == 5
            assert (await session.initialize()).instructions == SERVER_INSTRUCTIONS
            assert [tool.name for tool in tools if tool.annotations and tool.annotations.read_only_hint] == [
                "wiki_recall", "wiki_get", "wiki_list",
            ]
            list_tool = next(tool for tool in tools if tool.name == "wiki_list")
            recall_tool = next(tool for tool in tools if tool.name == "wiki_recall")
            assert "Active scope only" in recall_tool.input_schema["properties"]["raw_fallback"]["description"]
            assert "wiki/projects" in (list_tool.description or "")
            assert "project_index" in (list_tool.description or "")
            assert all(not tool.input_schema["additionalProperties"] for tool in tools)
            for tool in tools:
                vault_description = tool.input_schema["properties"]["vault"]["description"]
                assert "Logical Vault name only" in vault_description
                assert "null" in vault_description
                assert "filesystem paths" in vault_description.lower()

            async def call(name: str, **kwargs: Any) -> CallToolResult:
                result = await session.call_tool("wiki_" + name, kwargs)
                assert isinstance(result, CallToolResult)
                return result

            async def payload(name: str, **kwargs: Any) -> dict[str, Any]:
                if name == "recall" and "format" not in kwargs:
                    kwargs["format"] = "json"
                result = await call(name, **kwargs)
                assert isinstance(result.structured_content, dict), result
                return result.structured_content

            invalid_fallback = await payload("recall", query="Receiving", scope="raw", raw_fallback=True)
            assert invalid_fallback["code"] == "validation_error"
            assert invalid_fallback["message"] == "raw_fallback=true is only valid when scope='active'"
            blank_query = await payload("recall", query=["Receiving", "  "])
            assert blank_query["code"] == "validation_error"
            assert blank_query["message"] == "query entries must contain non-whitespace text"

            before = _tree(root)
            for name, args in (
                ("recall", {"query": "Receiving", "limit": True}),
                ("recall", {"query": "Receiving", "raw_fallback": "false"}),
                ("get", {"target": "P-011", "offset": 1}),
                ("get", {"target": "../escape"}),
                ("list", {"scope": "all"}),
                ("list", {"page_size": 201}),
                ("list", {"unknown": 1}),
                ("upsert", {"ops": []}),
                ("upsert", {"ops": [{"op": "ingest_raw", "path": RAW, "content": "x"}] * 21}),
                ("upsert", {"ops": [{"op": "ingest_raw", "path": RAW, "content": "x" * 2_000_001}]}),
                ("upsert", {"ops": [{"op": "append_bullet", "path": PAGE, "section": "Checklist",
                                     "content": "Extra", "entity": "foreign"}]}),
                ("upsert", {"ops": [{"op": "upsert_page", "path": PAGE, "content": BODY,
                                     "aliases": ["valid", 7]}]}),
                ("upsert", {"ops": [{"op": "unknown"}]}),
                ("spec", {"mode": "shared", "action": "preview", "source_root": str(specs), "project": None}),
                ("spec", {"mode": "sync", "action": "apply", "confirm_plan_id": "0" * 32, "exclude_paths": []}),
            ):
                result = await call(name, **args)
                assert result.is_error, (name, result)
                assert str(root) not in str(result)
            catalog = await payload("list", project="PLANT", tags=["dock"], path_prefix="wiki/projects/plant/",
                                    include_status=True, page_size=1)
            assert [item["path"] for item in catalog["items"]] == [PAGE]
            assert catalog["items"][0]["description"] == "Receiving workflow"
            assert catalog["items"][0]["tier"] == "observation"
            assert catalog["items"][0]["updated"] and catalog["items"][0]["status"] == "active"
            assert catalog["status"]["page_count"] == 1
            assert catalog["status"]["index_fresh"] is True
            assert catalog["status"]["entity_categories"] == ["shared-specs", "systems", "tools", "vendors", "people"]
            assert catalog["status"]["server"]["version"]
            assert catalog["status"]["server"]["revision"]
            archive = await payload("list", scope="archive", include_status=True)
            assert archive["status"]["page_count"] == archive["status"]["bundle_count"] == 0
            recall = await call("recall", query="Receiving", budget=512, tags=["dock"], format="compact")
            assert len(recall.model_dump_json(by_alias=True, exclude_none=True).encode()) <= 512
            assert recall.content[0].text.startswith("STATUS: OK (")
            assert recall.structured_content is None
            variants_res = await call("recall", query=["no matching phrase", "Receiving dispatch"], format="json")
            variants = variants_res.structured_content
            assert isinstance(variants, dict) and variants["hits"]
            assert "text" not in variants
            assert variants_res.content[0].text.startswith("{")
            assert json.loads(variants_res.content[0].text)["hits"]
            assert len(variants_res.model_dump_json(by_alias=True, exclude_none=True).encode()) <= 2600
            assert str(root) not in variants_res.model_dump_json(by_alias=True, exclude_none=True)
            assert "text" not in variants["hits"][0]
            json_recall = await call("recall", query="Receiving", format="json")
            assert isinstance(json_recall.structured_content, dict)
            assert "text" not in json_recall.structured_content
            assert json_recall.structured_content["hits"][0]["title"] == "Receiving"
            assert len(json_recall.model_dump_json(by_alias=True, exclude_none=True).encode()) <= 2600
            hits = json_recall.structured_content["hits"]
            for alias, value in (("queries", ["Receiving"]), ("keyword", "Receiving")):
                assert (await call("recall", **{alias: value}, format="json")).structured_content["hits"]
            assert (await call("recall", query="Receiving", max_results=1, format="json")).structured_content["hits"]
            alias_recall = await call("recall", q="Receiving", top_k=1, scope_project="plant", max_bytes=2600, format="json")
            assert alias_recall.structured_content["hits"]
            conflicting = await call("recall", query="Receiving", q="different", limit=1, top_k=1)
            assert conflicting.structured_content["code"] == "conflicting_arguments"
            assert conflicting.structured_content["conflicting_arguments"] == ["q", "query"]
            assert "Receiving" not in str(conflicting) and "different" not in str(conflicting)
            unknown = await call("recall", query="Receiving", bad_option="private-value")
            assert "unknown arguments: bad_option; allowed:" in unknown.structured_content["message"]
            assert "private-value" not in str(unknown)
            assert (await call("get", path=PAGE)).structured_content["path"] == PAGE
            assert (await call("get", id="P-011")).structured_content["page_id"] == "P-011"
            assert (await call("list", limit=1, prefix="wiki/projects/plant" )).structured_content["items"]
            assert (await call("upsert", ops={"op": "unsupported"})).structured_content["code"] == "invalid_operation"
            assert (await call("upsert", plan_id="0" * 32)).structured_content["code"] == "plan_unknown_or_expired"
            assert (await call("list", limit=1, page_size=2)).structured_content["code"] == "conflicting_arguments"
            assert (await call("get", path=PAGE, target="wiki/global/other.md")).structured_content[
                "code"
            ] == "conflicting_arguments"
            assert (await call("recall", query=["one", "two", "three", "four"])).is_error
            assert (await call("recall", query=["Receiving", "  "])).is_error
            for hit in hits:
                exact = await payload("get", target=hit["path"], scope=hit["scope"],
                                      content_hash=hit["content_hash"])
                assert exact["content_hash"] == digest((root / hit["path"]).read_bytes())
                assert exact.get("text")
            no_match = await call("recall", query="unanswerable quasar fern", format="json")
            assert no_match.structured_content["outcome"] == "NO_MEMORY_FOUND"
            assert json.loads(no_match.content[0].text) == no_match.structured_content
            await call("recall", query="Raw fallback hint marker", format="json")
            raw_repeat = await call("recall", query="Raw fallback hint marker", format="json")
            assert isinstance(raw_repeat.structured_content, dict)
            raw_content = json.loads(raw_repeat.content[0].text)
            hint = raw_repeat.structured_content["hits"][0]["promote_hint"]
            assert hint.startswith("PROMOTE_HINT:")
            assert not raw_content["hits"][0]["text"].endswith(f"\n\n{hint}")
            assert raw_repeat.content[0].text.count(hint) == 1
            assert (await payload("get", target="raw/sources/binary.png"))["code"] == "content_binary_body_unsupported"
            assert (await payload("get", target="P-011", content_hash="0" * 64))["code"] == "content_hash_mismatch"
            text = ""
            structured_text = ""
            args = {"target": "P-011", "budget": 512}
            while True:
                page = await call("get", **args)
                assert isinstance(page.structured_content, dict)
                assert len(page.model_dump_json(by_alias=True, exclude_none=True).encode()) <= 512
                assert page.structured_content.get("text") == page.content[0].text
                text += page.content[0].text
                structured_text += page.structured_content["text"]
                cursor = page.structured_content
                if "next_offset" not in cursor:
                    break
                args.update(offset=cursor["next_offset"], content_hash=cursor["content_hash"])
            assert text.strip() == BODY.strip()
            assert structured_text.strip() == BODY.strip()
            mid_char = text.encode().index("中".encode()) + 1
            assert (await payload("get", target="P-011", offset=mid_char,
                                  content_hash=cursor["content_hash"]))["code"] == "invalid_offset"
            assert _tree(root) == before

            locked = {"op": "upsert_page", "page_id": "P-011", "content": BODY,
                      "frontmatter_patch": {"title": "Warehouse Receiving"}}
            preview = await payload("upsert", ops=[locked])
            assert preview["status"] == "needs_confirmation"
            assert preview["conflicts"] == ["locked_field_violation"]
            assert _tree(root) == before
            removal = {**locked, "frontmatter_patch": {"sources": []}}
            assert (await payload("upsert", ops=[removal]))["code"] == "source_removal"
            shrink = await payload("upsert", ops=[{"op": "replace_section", "path": PAGE, "section": "Checklist",
                                                   "content": "Short"}])
            assert shrink["conflicts"] == ["destructive_or_duplicate"]
            section_shrinks = [item for item in shrink["conflict_details"] if item.get("scope") == "section"]
            assert section_shrinks and section_shrinks[0]["heading"] == "Checklist"
            assert _tree(root) == before

            commit = await payload("upsert", confirm_plan_id=preview["plan_id"], request_id="confirm")
            assert commit["status"] == "committed"
            assert await payload("upsert", confirm_plan_id=preview["plan_id"], request_id="confirm") == commit
            assert (await payload("upsert", confirm_plan_id=preview["plan_id"]))["code"] == "plan_unknown_or_expired"
            append = {"op": "append_bullet", "path": PAGE, "section": "Checklist", "content": "Check manifest"}
            receipt = await payload("upsert", ops=[append], request_id="append")
            assert await payload("upsert", ops=[append], request_id="append") == receipt
            assert (root / PAGE).read_bytes().count(b"- Check manifest") == 1

            new_page = {"op": "upsert_page", "slug": "dock-status", "project": "plant",
                        "title": "Receiving dock status",
                        "content": "# Dock status\n\n## Summary\n\nCheck manifests and dispatch receipts."}
            assert (await payload("upsert", ops=[new_page]))["link_suggestions"] == [PAGE]
            flat = root / "wiki/projects/plant/dock-status.md"
            assert flat.is_file() and (root / PAGE).is_file()
            fact = {"op": "upsert_fact", "path": flat.relative_to(root).as_posix(), "entity": "dock",
                    "fact_key": "capacity", "value": "10 pallets"}
            assert (await payload("upsert", ops=[fact]))["ok"]
            compact_fact = await call("recall", query="10 pallets")
            assert "dock.capacity: 10 pallets" in compact_fact.content[0].text, compact_fact.content[0].text
            assert "[M-001|" in compact_fact.content[0].text
            initial_fact = await payload("get", target="M-001")
            before_conflict = _tree(root)
            changed = await payload("upsert", ops=[{"op": "supersede_fact", "short_id": "M-001", "value": "20 pallets"}])
            assert changed["conflicts"] == ["fact_value_conflict"]
            assert _tree(root) == before_conflict
            assert (await payload("upsert", confirm_plan_id=changed["plan_id"]))["ok"]
            assert (await payload("get", target="M-001"))["code"] == "content_not_found"
            assert initial_fact["path"] == (await payload("get", target="M-002"))["path"]
            assert (await payload("upsert", ops=[{"op": "deprecate_fact", "short_id": "M-002"}]))["ok"]
            assert (await payload("upsert", ops=[{"op": "ingest_raw", "path": "raw/sources/new.txt",
                                                 "content": "Additional raw source"}]))["ok"]

            before_archive = _tree(root)
            plan = await payload("upsert", ops=[{"op": "archive", "paths": [flat.relative_to(root).as_posix()]}])
            assert plan["conflicts"] == ["lifecycle_confirmation_required"]
            assert _tree(root) == before_archive
            outcomes = []

            async def confirm_archive() -> None:
                outcomes.append(await payload("upsert", confirm_plan_id=plan["plan_id"]))

            async with anyio.create_task_group() as group:
                group.start_soon(confirm_archive)
                group.start_soon(confirm_archive)
            assert sum(outcome["ok"] for outcome in outcomes) == 1
            assert any(outcome.get("code") == "plan_unknown_or_expired" for outcome in outcomes)
            archived = await payload("list", scope="archive", include_status=True)
            bundle = archived["items"][0]["archive_id"]
            assert archived["status"]["page_count"] == archived["status"]["bundle_count"] == 1
            restore = await payload("upsert", ops=[{"op": "restore", "archive_id": bundle}])
            assert (await payload("upsert", confirm_plan_id=restore["plan_id"]))["ok"]
            assert flat.is_file()

            before_spec = _tree(root)
            mirror = await payload("spec", mode="sync", action="preview", source_root=str(specs),
                                   project="plant", exclude_paths=["specs"])
            assert _tree(root) == before_spec
            assert (await payload("spec", mode="shared", action="apply",
                                  confirm_plan_id=mirror["plan_id"]))["code"] == "plan_unknown_or_expired"
            assert (await payload("spec", mode="sync", action="apply", confirm_plan_id=mirror["plan_id"]))["ok"]
            assert (root / "wiki/projects/plant/specs/document.md").is_file()
            shared = await payload("spec", mode="shared", action="preview", source_root=str(specs))
            assert (await payload("spec", mode="shared", action="discard", confirm_plan_id=shared["plan_id"]))["ok"]
            assert (await payload("spec", mode="shared", action="apply",
                                  confirm_plan_id=shared["plan_id"]))["code"] == "plan_unknown_or_expired"
            shared = await payload("spec", mode="shared", action="preview", source_root=str(specs))
            assert (await payload("spec", mode="shared", action="apply", confirm_plan_id=shared["plan_id"]))["ok"]
            listing = await payload("list", path_prefix="wiki/entities/shared-specs")
            assert listing["items"][0]["asset_kind"] == "script"
            assert listing["items"][1]["applies_to"] == {"area": "plant"}
            assert listing["items"][1]["conditions"] == "dry"
            assert (root / "wiki/entities/shared-specs/scripts/normalize.py").read_bytes() == b"print(1)\n"

    anyio.run(exercise)


def test_project_spec_mirror_deletes_only_in_scope_pages(tmp_path: Path) -> None:
    root = tmp_path / "vault"
    source = tmp_path / "project-specs"
    _seed(root, "wiki/projects/plant/specs/a.md", "remove this mirrored page")
    _seed(root, "wiki/projects/plant/a.md", "keep project root page")
    _seed(root, "wiki/projects/plant/specs-old/a.md", "keep old sibling")
    _seed(root, "wiki/projects/other/specs/a.md", "keep other project")
    _seed(root, "wiki/projects/plant/specs/frontend/template.md", "keep excluded page")
    _seed(root, "wiki/entities/shared-specs/general/specs/common/a.md", "keep shared spec")
    _seed(source, "b.md", "# New mirrored page")
    _seed(source, "frontend/template.md", "# Source template")

    async def exercise() -> None:
        async with stdio_session(root) as (session, _details):
            async def payload(action: str, **kwargs: Any) -> dict[str, Any]:
                result = await session.call_tool("wiki_spec", {"mode": "sync", "action": action, **kwargs})
                assert isinstance(result.structured_content, dict), result
                return result.structured_content

            plan = await payload("preview", source_root=str(source), project="plant",
                                 exclude_paths=["frontend/"])
            assert "changes" in plan, plan
            actions = [change["action"] for change in plan["changes"]]
            assert actions.count("delete") == 1
            assert actions.count("create") == 1
            assert not (root / "wiki/projects/plant/specs/b.md").exists()
            applied = await payload("apply", confirm_plan_id=plan["plan_id"])
            assert applied["ok"] is True

    anyio.run(exercise)
    assert not (root / "wiki/projects/plant/specs/a.md").exists()
    assert (root / "wiki/projects/plant/specs/b.md").read_text(encoding="utf-8") == "# New mirrored page"
    for path in (
        "wiki/projects/plant/a.md",
        "wiki/projects/plant/specs-old/a.md",
        "wiki/projects/other/specs/a.md",
        "wiki/projects/plant/specs/frontend/template.md",
        "wiki/entities/shared-specs/general/specs/common/a.md",
    ):
        assert (root / path).is_file(), path


def test_wiki_spec_skip_placeholders_is_preview_only_and_strict(tmp_path: Path) -> None:
    root = tmp_path / "vault"
    source = tmp_path / "specs"
    _seed(source, "template.md", "# Guidelines\n\n<!-- Document... -->\nTODO")
    _seed(source, "real.md", "# Orchid protocol\n\nVerify the inbound manifest.")
    _seed(source, "general/specs/common/template.md", "<!-- Document... -->\nTBD")
    _seed(source, "general/specs/common/real.md", "# Shared orchid protocol\n\nVerify inbound manifests.")
    _seed(source, "general/scripts/normalize.py", b'print("script sentinel")\r\n')

    async def exercise() -> None:
        async with stdio_session(root) as (session, _details):
            tool = next(item for item in (await session.list_tools()).tools if item.name == "wiki_spec")
            assert "skip_placeholders" in tool.input_schema["properties"]
            assert "Preview only" in tool.input_schema["properties"]["skip_placeholders"]["description"]

            async def payload(action: str, mode: str = "sync", **kwargs: Any) -> dict[str, Any]:
                result = await session.call_tool("wiki_spec", {"mode": mode, "action": action, **kwargs})
                assert isinstance(result.structured_content, dict), result
                return result.structured_content

            default = await payload("preview", source_root=str(source), project="sample", skip_placeholders=None)
            assert {change["action"] for change in default["changes"]} == {"create"}
            assert str(source) not in json.dumps(default)
            assert str(root) not in json.dumps(default)

            preview = await payload("preview", source_root=str(source), project="sample", skip_placeholders=True)
            assert preview["changes"] == [
                {"path": "wiki/projects/sample/specs/general/specs/common/real.md", "action": "create"},
                {"path": "wiki/projects/sample/specs/general/specs/common/template.md", "action": "skip_placeholder"},
                {"path": "wiki/projects/sample/specs/real.md", "action": "create"},
                {"path": "wiki/projects/sample/specs/template.md", "action": "skip_placeholder"}
            ]
            assert str(source) not in json.dumps(preview)
            assert str(root) not in json.dumps(preview)
            applied = await payload("apply", confirm_plan_id=preview["plan_id"])
            assert applied["status"] == "committed"
            assert (root / "wiki/projects/sample/specs/real.md").is_file()
            assert not (root / "wiki/projects/sample/specs/template.md").exists()

            for value in (False, True):
                assert (await payload("apply", confirm_plan_id=preview["plan_id"],
                                      skip_placeholders=value))["code"] == "invalid_spec_request"
                assert (await payload("discard", confirm_plan_id=preview["plan_id"],
                                      skip_placeholders=value))["code"] == "invalid_spec_request"
                for action in ("apply", "discard"):
                    with pytest.raises(EngineError, match="invalid_spec_request"):
                        app_server.wiki_spec(mode="sync", action=action, confirm_plan_id="a" * 32,
                                             skip_placeholders=value)
            for value in ("true", 1):
                assert (await payload("preview", source_root=str(source), project="sample",
                                      skip_placeholders=value))["code"] == "validation_error"

            shared = await payload("preview", mode="shared", source_root=str(source), skip_placeholders=True)
            shared_actions = {change["path"]: change["action"] for change in shared["changes"]}
            assert shared_actions == {
                "wiki/entities/shared-specs/general/scripts/normalize.py": "create",
                "wiki/entities/shared-specs/general/specs/common/real.md": "create",
                "wiki/entities/shared-specs/general/specs/common/template.md": "skip_placeholder",
            }
            assert str(source) not in json.dumps(shared)
            assert str(root) not in json.dumps(shared)
            shared_applied = await payload("apply", mode="shared", confirm_plan_id=shared["plan_id"])
            assert shared_applied["status"] == "committed"
            assert (root / "wiki/entities/shared-specs/general/specs/common/real.md").is_file()
            assert not (root / "wiki/entities/shared-specs/general/specs/common/template.md").exists()
            assert (root / "wiki/entities/shared-specs/general/scripts/normalize.py").read_bytes() == b'print("script sentinel")\n'

    anyio.run(exercise)


def test_shared_spec_scope_mirror_preview_apply_and_readback(tmp_path: Path) -> None:
    root = tmp_path / "vault"
    source = tmp_path / "shared-source"
    shared = "wiki/entities/shared-specs"
    _seed(root, f"{shared}/general/specs/common/stale.md", "# Old general spec")
    _seed(root, f"{shared}/netsuite/specs/common/keep.md", "# Keep absent scope")
    _seed(root, f"{shared}/legacy-flat.md", "# Legacy flat page")
    _seed(source, "general/specs/common/receiving.md", "# Receiving\n\nInspect the inbound manifest.")
    _seed(source, "general/scripts/normalize.py", b'print("nested-script-sentinel")\r\n')

    async def exercise() -> None:
        async with stdio_session(root) as (session, _details):
            async def payload(name: str, **kwargs: Any) -> dict[str, Any]:
                if name == "recall" and "format" not in kwargs:
                    kwargs["format"] = "json"
                result = await session.call_tool("wiki_" + name, kwargs)
                assert isinstance(result.structured_content, dict), result
                return result.structured_content

            before = _tree(root / shared)
            plan = await payload("spec", mode="shared", action="preview", source_root=str(source))
            changes = {change["path"]: change["action"] for change in plan["changes"]}
            assert changes == {
                f"{shared}/general/specs/common/receiving.md": "create",
                f"{shared}/general/specs/common/stale.md": "delete",
                f"{shared}/general/scripts/normalize.py": "create",
                f"{shared}/legacy-flat.md": "delete",
            }
            assert _tree(root / shared) == before

            applied = await payload("spec", mode="shared", action="apply", confirm_plan_id=plan["plan_id"])
            assert applied["ok"] is True
            listing = await payload("list", path_prefix=f"{shared}/general/")
            assert {item["path"]: item["asset_kind"] for item in listing["items"]} == {
                f"{shared}/general/scripts/normalize.py": "script",
                f"{shared}/general/specs/common/receiving.md": "doc",
            }
            doc = await session.call_tool("wiki_get", {"target": f"{shared}/general/specs/common/receiving.md"})
            script = await session.call_tool("wiki_get", {"target": f"{shared}/general/scripts/normalize.py"})
            assert doc.content and "Inspect the inbound manifest." in doc.content[0].text
            assert isinstance(doc.structured_content, dict) and doc.structured_content["text"] == doc.content[0].text
            assert script.content and script.content[0].text == 'print("nested-script-sentinel")\n'
            assert isinstance(script.structured_content, dict) and script.structured_content["text"] == script.content[0].text
            assert (await payload("recall", query="nested-script-sentinel", raw_fallback=False))["hits"] == []

            _seed(source, "general/scripts/oversize.py", "x" * 200_001)
            too_large = await payload("spec", mode="shared", action="preview", source_root=str(source))
            assert too_large["code"] == "spec_script_too_large"

    anyio.run(exercise)
    assert not (root / f"{shared}/general/specs/common/stale.md").exists()
    assert not (root / f"{shared}/legacy-flat.md").exists()
    assert (root / f"{shared}/general/scripts/normalize.py").read_bytes() == b'print("nested-script-sentinel")\n'
    assert (root / f"{shared}/netsuite/specs/common/keep.md").is_file()


def test_plan_and_request_expiry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    clock = SimpleNamespace(now=10.0)
    monkeypatch.setattr("engine.store.time", SimpleNamespace(monotonic=lambda: clock.now, time=lambda: clock.now))
    _seed(tmp_path, PAGE, BODY)
    initial = (tmp_path / PAGE).read_bytes()
    store = Store(tmp_path)
    archive = [{"op": "archive", "paths": [PAGE]}]
    pending = store.execute(archive)
    clock.now += 900
    assert store.execute(confirm_plan_id=pending["plan_id"])["code"] == "plan_unknown_or_expired"
    assert (tmp_path / PAGE).read_bytes() == initial
    append = [{"op": "append_bullet", "path": PAGE, "section": "Checklist", "content": "Verify seal"}]
    receipt = store.execute(append, request_id="row")
    clock.now += 86_399
    assert Store(tmp_path).execute(append, request_id="row") == receipt
    clock.now += 1
    new = Store(tmp_path).execute(append, request_id="row")
    assert new["operation_id"] != receipt["operation_id"]
    assert (tmp_path / PAGE).read_bytes().count(b"- Verify seal") == 2


def test_cli_archive_verify_and_purge_preserve_id_high_water(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    root = tmp_path / "vault"
    cfg = tmp_path / "config"
    _seed(root, PAGE, f"---\nid: P-099\n---\n{BODY}")
    store = Store(root)
    plan = store.execute([{"op": "archive", "paths": [PAGE]}])
    assert store.execute(confirm_plan_id=plan["plan_id"])["projection_state"] == "fresh"
    before = _tree(root)
    archive = _cli(cfg, "archive", "verify", "--root", str(root), monkeypatch=monkeypatch, capsys=capsys)
    assert archive["bundle_count"] == 1
    assert _tree(root) == before
    args = ("archive", "purge", "--root", str(root), "--archive-id", archive["archive_ids"][0])
    assert _cli(cfg, *args, monkeypatch=monkeypatch, capsys=capsys)["code"] == "purge_not_authorized"
    assert _tree(root) == before
    assert _cli(cfg, *args, "--authorize", monkeypatch=monkeypatch, capsys=capsys)["projection_state"] == "fresh"
    assert _cli(cfg, "archive", "verify", "--root", str(root), monkeypatch=monkeypatch, capsys=capsys)["bundle_count"] == 0
    assert store.execute([{"op": "upsert_page", "title": "New record", "content": "# Different content"}])["ok"]
    assert b"P-100" in (root / "wiki/concepts/new-record.md").read_bytes()


def test_mcp_reads_return_recovery_pending_while_pending_commit_exists(tmp_path: Path) -> None:
    import sqlite3

    root = tmp_path / "vault"
    _seed(root, PAGE, f"---\nid: P-011\ntitle: Receiving\n---\n{BODY}")
    IndexStore(root).rebuild()

    def fail_publish(stage: str) -> None:
        if stage == "before_commit:active":
            raise sqlite3.OperationalError("simulated publish failure")

    failed = Store(root, fault=fail_publish).execute([
        {"op": "append_bullet", "path": PAGE, "section": "Checklist", "content": "Pending check"},
    ])
    assert failed["ok"] is False
    assert failed["status"] == "recovery_pending"
    assert failed["code"] == "projection_repair_required"
    assert (root / ".llm-wiki/pending-commit.json").is_file()

    async def exercise() -> None:
        async with stdio_session(root) as (session, _details):
            for name, kwargs in (
                ("wiki_recall", {"query": "Receiving"}),
                ("wiki_get", {"target": PAGE}),
                ("wiki_list", {"path_prefix": "wiki/projects"}),
            ):
                result = await session.call_tool(name, kwargs)
                assert result.is_error is True
                assert isinstance(result.structured_content, dict)
                assert result.structured_content["code"] == "recovery_pending"

    anyio.run(exercise)


def test_upsert_reports_field_names_without_input_values():
    response = app_server.wiki_upsert([{
        "op": "upsert_page",
        "extra": "private value",
        "C:/private/page.md": "other private value",
    }])
    payload = response.structured_content
    assert response.is_error and payload is not None
    assert payload["code"] == "invalid_operation_fields"
    assert payload["op"] == "upsert_page"
    assert payload["missing_fields"] == ["content"]
    assert payload["unknown_fields"] == ["extra"]
    assert "concept_domain" in payload["allowed_fields"]
    assert "private" not in response.model_dump_json()

    response = app_server.wiki_upsert([{
        "op": "upsert_page", "content": "Notes", "concept_domain": "../private",
    }])
    payload = response.structured_content
    assert payload is not None and payload["invalid_fields"] == ["concept_domain"]
    assert "private" not in response.model_dump_json()


def test_concept_domain_conflicts_report_field_names():
    response = app_server.wiki_upsert([{
        "op": "upsert_page", "content": "Notes", "type": "entity", "concept_domain": "reliability",
    }])
    payload = response.structured_content
    assert response.is_error and payload is not None
    assert payload["code"] == "conflicting_arguments"
    assert payload["conflicting_arguments"] == ["concept_domain", "type"]


def test_wiki_list_compact_preserves_pagination(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    root = tmp_path / "vault"
    config = tmp_path / "config"
    _seed(root, "wiki/concepts/first.md", '---\nid: P-1\ntitle: First\ntype: "concept\\nInjected"\n---\n# First')
    _seed(root, "wiki/concepts/second.md", "---\nid: P-2\ntitle: Second\n---\n# Second")
    IndexStore(root).rebuild("active")
    write_global_config(config / "config.yaml", vault_name="fixture", vault_root=root)
    monkeypatch.setenv("LLM_WIKI_CONFIG_DIR", str(config))
    monkeypatch.setattr(app_server, "_config_snapshot", None)

    async def call():
        args = {"path_prefix": "wiki/concepts", "page_size": 1, "include_status": True}
        default = await app_server.mcp.call_tool("wiki_list", args)
        compact = await app_server.mcp.call_tool("wiki_list", {**args, "format": "compact"})
        assert default.structured_content is not None
        assert default.structured_content["next_offset"] == 1
        assert default.structured_content["items"][0]["content_hash"]
        assert compact.structured_content is None
        assert len(compact.content) == 1 and compact.content[0].type == "text"
        lines = compact.content[0].text.splitlines()
        assert len(lines) == 3
        status, metadata, row = lines
        assert status == "STATUS: OK (1 items, scope=active, offset=0, next_offset=1)"
        assert metadata.startswith("META: page_count=2 ")
        assert "wiki/concepts/first.md — First" in row
        assert "[P-1|concept Injected]" in row

    anyio.run(call)


def test_wiki_get_preserves_script_across_token_boundaries(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    root = tmp_path / "vault"
    target = "wiki/entities/shared-specs/scripts/parser.py"
    source = b"class JsToken: pass\ndef _fn_xx(token: JsToken) -> bool:\n    token = tokens[index]\n" * 5
    _seed(root, target, source)
    IndexStore(root).rebuild("active")
    write_global_config(tmp_path / "config.yaml", vault_name="fixture", vault_root=root)
    monkeypatch.setenv("LLM_WIKI_CONFIG_DIR", str(tmp_path))
    monkeypatch.setattr(app_server, "_config_snapshot", None)

    def read(offset: int):
        result = app_server.wiki_get(target, offset=offset, content_hash=digest(source) if offset else None, budget=535)
        assert not result.is_error and app_server._bytes(result) <= 535
        page = result.structured_content
        assert page is not None and "redacted" not in page
        assert page["text"] and "[REDACTED_SECRET]" not in page["text"]
        assert result.content[0].text == page["text"]
        return page

    collected = b""
    while len(collected) < len(source):
        page = read(len(collected))
        collected += page["text"].encode()
        assert page.get("next_offset", len(source)) == len(collected)
    assert collected == source
    for start in (b"JsToken: pass", b"token: JsToken", b"token = tokens[index]"):
        offset = source.index(start)
        assert source[offset:].startswith(read(offset)["text"].encode())
    empty = app_server.wiki_get(target, offset=len(source), content_hash=digest(source))
    assert empty.structured_content["text"] == ""
    assert json.loads(empty.content[0].text) == empty.structured_content


def test_wiki_get_stale_index_pagination_and_strict_hash(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    root = tmp_path / "vault"
    config = tmp_path / "config"
    _seed(root, PAGE, f"---\nid: P-011\ntitle: Receiving\n---\n{BODY}")
    IndexStore(root).rebuild("active")
    write_global_config(config / "config.yaml", vault_name="fixture", vault_root=root)
    monkeypatch.setenv("LLM_WIKI_CONFIG_DIR", str(config))
    monkeypatch.setattr(app_server, "_config_snapshot", None)

    updated_body = "token:plainSecret\n## Checklist\n" + "Updated external receiving evidence. 新版中文校验\n" * 30
    page_file = root / PAGE

    async def call():
        synced = await app_server.mcp.call_tool("wiki_get", {"target": PAGE})
        assert not synced.is_error and synced.structured_content is not None
        assert "index_fresh" not in synced.structured_content
        assert "redacted" not in synced.structured_content

        listed = await app_server.mcp.call_tool("wiki_list", {"path_prefix": "wiki/projects/plant"})
        assert listed.structured_content is not None
        stale_index_hash = listed.structured_content["items"][0]["content_hash"]

        # External modification leaves the index hash stale.
        page_file.write_text(f"---\nid: P-011\ntitle: Receiving\n---\n{updated_body}", encoding="utf-8")
        disk_hash_1 = digest(page_file.read_bytes())
        before_reads = _tree(root)

        # Passing the stale wiki_list hash must strictly fail.
        mismatch = await app_server.mcp.call_tool("wiki_get", {"target": PAGE, "content_hash": stale_index_hash})
        assert mismatch.is_error and mismatch.structured_content is not None
        assert mismatch.structured_content["code"] == "content_hash_mismatch"

        # Continuation without content_hash remains validation_error.
        missing_hash = await app_server.mcp.call_tool("wiki_get", {"target": PAGE, "offset": 10})
        assert missing_hash.is_error and missing_hash.structured_content is not None
        assert missing_hash.structured_content["code"] == "validation_error"

        # Initial stale read returns latest disk text, H_disk, index_fresh=False, and paginates cleanly.
        args: dict[str, Any] = {"target": PAGE, "budget": 512}
        collected = ""
        first_next_offset: int | None = None
        while True:
            page = await app_server.mcp.call_tool("wiki_get", args)
            assert not page.is_error and page.structured_content is not None
            assert len(page.model_dump_json(by_alias=True, exclude_none=True).encode()) <= 512
            cursor = page.structured_content
            assert cursor["index_fresh"] is False
            assert cursor["redacted"] is True
            assert cursor["content_hash"] == disk_hash_1
            collected += cursor["text"]
            if "next_offset" not in cursor:
                break
            if first_next_offset is None:
                first_next_offset = cursor["next_offset"]
            args = {"target": PAGE, "budget": 512, "offset": cursor["next_offset"],
                    "content_hash": cursor["content_hash"]}
        assert first_next_offset is not None
        assert collected.strip() == updated_body.replace("token:plainSecret", "token=[REDACTED_SECRET]").strip()
        assert _tree(root) == before_reads

        # Mid-pagination disk modification invalidates the H_disk_1 cursor.
        page_file.write_text(
            f"---\nid: P-011\ntitle: Receiving\n---\n{updated_body}Second drift.\n", encoding="utf-8",
        )
        disk_hash_2 = digest(page_file.read_bytes())
        drifted = await app_server.mcp.call_tool(
            "wiki_get", {"target": PAGE, "offset": first_next_offset, "content_hash": disk_hash_1},
        )
        assert drifted.is_error and drifted.structured_content is not None
        assert drifted.structured_content["code"] == "content_hash_mismatch"

        # Explicit rebuild clears index_fresh on subsequent reads.
        IndexStore(root).rebuild("active")
        refreshed = await app_server.mcp.call_tool("wiki_get", {"target": PAGE})
        assert not refreshed.is_error and refreshed.structured_content is not None
        assert refreshed.structured_content["content_hash"] == disk_hash_2
        assert "index_fresh" not in refreshed.structured_content

    anyio.run(call)
