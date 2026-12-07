from __future__ import annotations

from pathlib import Path

import pytest

from retrieval.retrieval_index import RetrievalIndexStore
from wiki.atomic_file import fault_context, sha256_file
from wiki.page_operation_store import PageOperationStore
from wiki.spec_reuse import SharedSpecService, SpecMirrorService
from wiki.wiki_io import split_frontmatter
from wiki.wiki_limits import HARD_PAGE_BYTES


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def test_spec_mirror_preview_and_apply_syncs_nested_tree_and_removes_stale_page(tmp_path: Path) -> None:
    source = tmp_path / "project/.trellis/spec"
    vault = tmp_path / "vault"
    _write(source / "backend/index.md", "# Backend\n")
    _write(source / "guides/shared.md", "# Shared\n")
    stale = vault / "wiki/projects/demo/specs/old.md"
    _write(stale, "# Old\n")

    service = SpecMirrorService(vault)
    preview = service.plan(source, "demo")

    assert preview["ok"] is True
    assert preview["summary"] == {"create": 2, "update": 0, "delete": 1, "unchanged": 0}

    result = service.apply(str(preview["plan_id"]))

    assert result["ok"] is True
    assert (vault / "wiki/projects/demo/specs/backend/index.md").read_text(encoding="utf-8") == "# Backend\n"
    assert (vault / "wiki/projects/demo/specs/guides/shared.md").is_file()
    assert not stale.exists()


def test_spec_mirror_accepts_a_source_directory_that_is_not_trellis(tmp_path: Path) -> None:
    source = tmp_path / "project/docs/standards"
    vault = tmp_path / "vault"
    _write(source / "backend/style.md", "# Style\n")

    service = SpecMirrorService(vault)
    preview = service.plan(source, "demo")

    assert preview["ok"] is True
    assert preview["entries"][0]["page_path"] == "wiki/projects/demo/specs/backend/style.md"
    assert service.apply(str(preview["plan_id"]))["ok"] is True
    assert (vault / "wiki/projects/demo/specs/backend/style.md").is_file()


def test_spec_mirror_apply_rejects_target_drift_before_writing(tmp_path: Path) -> None:
    source = tmp_path / "project/.trellis/spec"
    vault = tmp_path / "vault"
    target = vault / "wiki/projects/demo/specs/backend/index.md"
    _write(source / "backend/index.md", "# Backend\n")
    _write(target, "# Original\n")

    service = SpecMirrorService(vault)
    preview = service.plan(source, "demo")
    target.write_text("# Drift\n", encoding="utf-8")

    result = service.apply(str(preview["plan_id"]))

    assert result == {
        "ok": False,
        "code": "target_changed",
        "plan_id": preview["plan_id"],
        "writes": 0,
        "completed": [],
    }
    assert target.read_text(encoding="utf-8") == "# Drift\n"


def test_spec_mirror_apply_retries_after_projection_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source = tmp_path / "project/.trellis/spec"
    vault = tmp_path / "vault"
    _write(source / "backend/index.md", "# Backend\n")

    service = SpecMirrorService(vault)
    preview = service.plan(source, "demo")
    calls = {"n": 0}

    def flaky_navigation(root, changed_path=None):
        calls["n"] += 1
        if calls["n"] == 1:
            return {"ok": False, "code": "navigation_failed"}
        from wiki.wiki_index import refresh_navigation

        return refresh_navigation(root, changed_path=changed_path)

    monkeypatch.setattr("wiki.page_mutation_adapters.refresh_navigation", flaky_navigation)

    first = service.apply(str(preview["plan_id"]))
    assert first["code"] == "projection_repair_required"
    assert first["writes"] == 0
    assert (vault / "wiki/projects/demo/specs/backend/index.md").is_file()

    result = service.apply(str(preview["plan_id"]))

    assert result["ok"] is True
    assert result["writes"] == 0


def test_shared_spec_upsert_normalizes_scope_and_can_delete(tmp_path: Path) -> None:
    _write(tmp_path / "vault/wiki/projects/demo/specs/backend/style.md", "style\n")
    service = SharedSpecService(tmp_path / "vault")
    preview = service.plan(
        "upsert",
        "wiki/entities/shared-specs/general/specs/common/python-style.md",
        title="Python style",
        body="# Python style\n\nUse one owner for each boundary.\n",
        applies_to={"languages": ["python", "Python"], "frameworks": ["pytest"]},
        conditions="Only for application code.",
        derived_from=[{"project": "demo", "path": "wiki/projects/demo/specs/backend/style.md", "rule": "style"}],
    )

    assert preview["ok"] is True
    assert preview["summary"] == {"create": 1, "update": 0}
    applied = service.apply(str(preview["plan_id"]))
    assert applied["ok"] is True

    page = tmp_path / "vault/wiki/entities/shared-specs/general/specs/common/python-style.md"
    text = page.read_text(encoding="utf-8")
    frontmatter, _ = split_frontmatter(text)
    assert frontmatter["applies_to"] == {"frameworks": ["pytest"], "languages": ["Python", "python"]}
    assert "Use one owner for each boundary." in text

    delete_preview = service.plan("delete", "wiki/entities/shared-specs/general/specs/common/python-style.md")
    assert service.apply(str(delete_preview["plan_id"]))["ok"] is True
    assert not page.exists()


def test_shared_spec_apply_rejects_target_drift(tmp_path: Path) -> None:
    _write(tmp_path / "vault/wiki/projects/demo/specs/style.md", "original\n")
    service = SharedSpecService(tmp_path / "vault")
    preview = service.plan(
        "upsert",
        "wiki/entities/shared-specs/general/specs/common/python-style.md",
        title="Python style",
        body="Keep boundaries explicit.",
        derived_from=[{"project": "demo", "path": "wiki/projects/demo/specs/style.md", "rule": "style"}],
    )
    page = tmp_path / "vault/wiki/entities/shared-specs/general/specs/common/python-style.md"
    page.parent.mkdir(parents=True)
    page.write_text("drift\n", encoding="utf-8")

    result = service.apply(str(preview["plan_id"]))

    assert result["ok"] is False
    assert result["code"] == "target_changed"


def test_shared_spec_apply_rejects_origin_drift(tmp_path: Path) -> None:
    origin = tmp_path / "vault/wiki/projects/demo/specs/style.md"
    _write(origin, "original\n")
    service = SharedSpecService(tmp_path / "vault")
    preview = service.plan(
        "upsert",
        "wiki/entities/shared-specs/general/specs/common/python-style.md",
        title="Python style",
        body="Keep boundaries explicit.",
        derived_from=[{"project": "demo", "path": "wiki/projects/demo/specs/style.md", "rule": "style"}],
    )
    origin.write_text("changed\n", encoding="utf-8")

    result = service.apply(str(preview["plan_id"]))

    assert result["ok"] is False
    assert result["code"] == "source_changed"


def test_discard_removes_transient_plan_without_touching_target(tmp_path: Path) -> None:
    _write(tmp_path / "vault/wiki/projects/demo/specs/style.md", "original\n")
    service = SharedSpecService(tmp_path / "vault")
    preview = service.plan(
        "upsert",
        "wiki/entities/shared-specs/general/specs/common/python-style.md",
        title="Python style",
        body="rule",
        derived_from=[{"project": "demo", "path": "wiki/projects/demo/specs/style.md", "rule": "style"}],
    )

    result = service.discard(str(preview["plan_id"]))

    assert result == {"ok": True, "plan_id": preview["plan_id"], "discarded": True}
    assert service.apply(str(preview["plan_id"]))["code"] == "plan_not_found"
    assert not (tmp_path / "vault/wiki/entities/shared-specs/general/specs/common/python-style.md").exists()


def test_shared_spec_legacy_flat_path_can_be_deleted_but_not_upserted(tmp_path: Path) -> None:
    path = "wiki/entities/shared-specs/legacy.md"
    _write(tmp_path / path, "# Legacy\n")
    service = SharedSpecService(tmp_path)

    assert service.plan("upsert", path)["code"] == "shared_spec_path_required"
    plan = service.plan("delete", path)
    assert service.apply(str(plan["plan_id"]))["ok"] is True
    assert not (tmp_path / path).exists()


def test_shared_spec_source_preflight_drift_and_preservation(tmp_path: Path) -> None:
    path = "wiki/entities/shared-specs/netsuite/specs/scenarios/example.md"
    origin = "wiki/projects/demo/specs/example.md"
    raw = "raw/sources/file/example.txt"
    _write(tmp_path / origin, "origin")
    _write(tmp_path / raw, "source v1")
    service = SharedSpecService(tmp_path)
    args = dict(title="Example", derived_from=[{"project": "demo", "path": origin, "rule": "example"}])
    before = set(tmp_path.rglob("*"))

    for sources, code in (
        ([raw, "raw/sources/file/missing.txt"], "source_not_found"),
        ([origin], "source_path_not_allowed"),
        (["raw/sources/file"], "source_not_file"),
        ([], "source_required"),
    ):
        assert service.plan("upsert", path, sources=sources, **args)["code"] == code
        assert set(tmp_path.rglob("*")) == before

    stale = service.plan("upsert", path, body="A", sources=[raw], **args)
    _write(tmp_path / raw, "source v2")
    assert service.apply(str(stale["plan_id"]))["code"] == "source_changed"
    assert not (tmp_path / path).exists()

    create = service.plan("upsert", path, body="A", sources=[raw], **args)
    assert service.apply(str(create["plan_id"]))["ok"] is True
    expected_hashes = {raw: sha256_file(tmp_path / raw)}
    _write(tmp_path / raw, "source v3")
    update = service.plan("upsert", path, body="B", **args)
    assert service.apply(str(update["plan_id"]))["ok"] is True
    frontmatter, body = split_frontmatter((tmp_path / path).read_text(encoding="utf-8"))
    assert frontmatter["sources"] == [raw]
    assert frontmatter["source_hashes"] == expected_hashes
    assert body == "# Example\n\nB"


def test_shared_script_preview_apply_update_delete_and_discard(tmp_path: Path) -> None:
    path = "wiki/entities/shared-specs/general/scripts/check.py"
    target = tmp_path / path
    store = RetrievalIndexStore(tmp_path)
    store.build([])
    service = SharedSpecService(tmp_path)
    args = {"asset_kind": "script"}
    script = "# check résumé\r\nprint('ok')\r\n"
    preview = service.plan("upsert", path, body=script, **args)

    assert preview["summary"] == {"create": 1, "update": 0}
    assert not target.exists()
    assert store.get_catalog_item(path) is None
    create = service.apply(str(preview["plan_id"]))
    assert create["ok"] is True
    assert target.read_bytes() == script.replace("\r\n", "\n").encode("utf-8")
    assert store.get_catalog_item(path)["source_kind"] == "shared_script"

    discarded = service.plan("upsert", path, body="discard", **args)
    assert service.discard(str(discarded["plan_id"]))["ok"] is True
    assert service.apply(str(discarded["plan_id"]))["code"] == "plan_not_found"

    stale = service.plan("upsert", path, body="stale", **args)
    _write(target, "manual change")
    assert service.apply(str(stale["plan_id"]))["code"] == "target_changed"
    assert target.read_bytes() == b"manual change"

    update = service.plan("upsert", path, body="print(2)", **args)
    assert update["summary"] == {"create": 0, "update": 1}
    assert service.apply(str(update["plan_id"]))["ok"] is True
    assert target.read_bytes() == b"print(2)"

    delete = service.plan("delete", path, **args)
    assert service.apply(str(delete["plan_id"]))["ok"] is True
    assert not target.exists()
    assert store.get_catalog_item(path) is None
    assert service.plan("delete", path, **args)["code"] == "page_not_found"


def _fail_retrieval(stage: str) -> None:
    if stage == "projection:retrieval":
        raise OSError("retrieval failure")


def test_shared_spec_replays_projection_after_raw_source_drift(tmp_path: Path) -> None:
    path = "wiki/entities/shared-specs/netsuite/specs/scenarios/example.md"
    target = tmp_path / path
    origin = "wiki/projects/demo/specs/example.md"
    raw = "raw/sources/file/example.txt"
    _write(tmp_path / origin, "origin")
    _write(tmp_path / raw, "source v1")
    service = SharedSpecService(tmp_path)
    store = RetrievalIndexStore(tmp_path)
    store.build([])
    plan = service.plan(
        "upsert",
        path,
        title="Example",
        body="Rule text",
        sources=[raw],
        derived_from=[{"project": "demo", "path": origin, "rule": "example"}],
    )
    plan_id = str(plan["plan_id"])

    with fault_context(_fail_retrieval):
        first = service.apply(plan_id)
    assert first["code"] == "projection_repair_required"
    assert first["failed_stage"] == "retrieval"
    assert first["completed"] == [path]
    committed = target.read_bytes()
    mtime = target.stat().st_mtime_ns

    _write(tmp_path / raw, "source v2")
    repaired = service.apply(plan_id)
    assert repaired["ok"] is True
    assert repaired["writes"] == 0
    assert repaired["operation_id"] == first["operation_id"]
    assert target.read_bytes() == committed
    assert target.stat().st_mtime_ns == mtime
    assert store.get_catalog_item(path) is not None


@pytest.mark.parametrize("operation", ["upsert", "delete"])
def test_shared_script_replays_failed_projection_without_rewriting(
    tmp_path: Path, operation: str
) -> None:
    path = "wiki/entities/shared-specs/netsuite/scripts/check.json"
    target = tmp_path / path
    origin = "wiki/projects/demo/specs/example.md"
    _write(tmp_path / origin, "origin v1")
    if operation == "delete":
        _write(target, "{}")
    store = RetrievalIndexStore(tmp_path)
    store.build(store.iter_vault_pages())
    service = SharedSpecService(tmp_path)
    plan = service.plan(
        operation,
        path,
        asset_kind="script",
        body="{}",
        derived_from=[{"project": "demo", "path": origin, "rule": "example"}],
    )
    plan_id = str(plan["plan_id"])

    with fault_context(_fail_retrieval):
        first = service.apply(plan_id)
    assert first["code"] == "projection_repair_required"
    assert first["failed_stage"] == "retrieval"
    assert first["completed"] == [path]
    assert target.exists() is (operation == "upsert")
    if operation == "upsert":
        target.write_bytes(b"changed")
        assert service.apply(plan_id)["code"] == "target_changed"
        assert target.read_bytes() == b"changed"
        target.write_bytes(b"{}")
    mtime = target.stat().st_mtime_ns if target.exists() else None

    _write(tmp_path / origin, "origin v2")
    repaired = service.apply(plan_id)
    assert repaired["ok"] is True
    assert repaired["writes"] == 0
    assert repaired["operation_id"] == first["operation_id"]
    assert (target.stat().st_mtime_ns if target.exists() else None) == mtime
    if operation == "upsert":
        assert target.read_bytes() == b"{}"
    operation_id = str(repaired["operation_id"])
    journal = PageOperationStore(tmp_path).get_operation(operation_id)
    assert journal is not None
    assert journal.operation_kind == ("shared_script_delete" if operation == "delete" else "shared_script_create")
    for stage in ("dependencies", "navigation", "overview"):
        assert journal.stages[stage]["result"]["state"] == "not_applicable"
    assert (tmp_path / "wiki/log.md").read_text(encoding="utf-8").count(operation_id) == 1
    assert (store.get_catalog_item(path) is not None) is (operation == "upsert")


@pytest.mark.parametrize(
    ("body", "fields", "code"),
    [
        ("", {}, "invalid_shared_script"),
        ("\ufeff{}", {}, "invalid_shared_script"),
        ("{\x00}", {}, "invalid_shared_script"),
        ("\ud800", {}, "invalid_shared_script"),
        pytest.param("é" * (HARD_PAGE_BYTES // 2 + 1), {}, "shared_script_too_large", id="oversize-utf8"),
        ("{}", {"title": "Check"}, "invalid_shared_script"),
        ("{}", {"applies_to": {"languages": ["Python"]}}, "invalid_shared_script"),
        ("{}", {"conditions": "sometimes"}, "invalid_shared_script"),
        ("{}", {"sources": ["raw/sources/file/example.txt"]}, "invalid_shared_script"),
    ],
)
def test_invalid_shared_script_never_creates_plan(
    tmp_path: Path, body: str, fields: dict, code: str
) -> None:
    path = "wiki/entities/shared-specs/general/scripts/check.json"
    service = SharedSpecService(tmp_path)
    assert service.plan("upsert", path, asset_kind="script", body=body, **fields)["code"] == code
    assert list(tmp_path.iterdir()) == []
