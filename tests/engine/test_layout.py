from __future__ import annotations

from pathlib import Path

import pytest

from common.privacy_policy import LocatorError
from engine import lint as lint_module, mutations
from engine.lint import lint_vault
from engine.markdown import parse
from engine.mutations import Batch
from engine.store import Store


def test_non_slug_entity_history_does_not_break_new_category_confirmation(tmp_path: Path) -> None:
    entities = tmp_path / "wiki/entities"
    (entities / "Legacy Category").mkdir(parents=True)
    (entities / "Legacy Category/old-page.md").write_text("# Historical page\n", encoding="utf-8")
    (entities / "existing-category").mkdir()
    store = Store(tmp_path)

    preview = store.execute([{
        "op": "upsert_page", "path": "wiki/entities/labs/new-page.md", "content": "# New page\n",
    }])

    assert preview["status"] == "confirmation_required"
    assert preview["conflict_details"] == [{
        "kind": "new_entity_category", "category": "labs",
        "existing_categories": [
            "existing-category", "people", "shared-specs", "systems", "tools", "vendors",
        ],
    }]
    committed = store.execute(confirm_plan_id=preview["plan_id"])
    assert committed["status"] == "committed"
    assert (entities / "labs/new-page.md").is_file()


def test_mutation_category_scan_rejects_reparse_point(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    legacy = tmp_path / "wiki/entities/Legacy Category"
    legacy.mkdir(parents=True)
    legacy_stat = legacy.lstat()
    original_check_link = mutations.Privacy.check_link

    def reject_legacy(info) -> None:
        if (info.st_dev, info.st_ino) == (legacy_stat.st_dev, legacy_stat.st_ino):
            raise LocatorError("path_escape")
        original_check_link(info)

    monkeypatch.setattr(mutations.Privacy, "check_link", staticmethod(reject_legacy))
    path = "wiki/entities/labs/new-page.md"
    batch = Batch(changes={path: b"# New page\n"})

    with pytest.raises(LocatorError) as error:
        mutations._validate_final(tmp_path, {}, {path: parse("# New page\n")}, batch)
    assert error.value.code == "path_escape"


def test_lint_entity_directory_scan_checks_extended_paths_and_links(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    legacy = tmp_path / "wiki/entities/Legacy Category"
    legacy.mkdir(parents=True)
    legacy_stat = legacy.lstat()
    monkeypatch.setattr(lint_module, "documents", lambda *_args: [])
    paths: list[Path] = []
    original_io_path = lint_module.io_path
    original_check_link = lint_module.Privacy.check_link

    def track_io_path(path: Path) -> Path:
        paths.append(Path(path))
        return original_io_path(path)

    def reject_legacy(info) -> None:
        if (info.st_dev, info.st_ino) == (legacy_stat.st_dev, legacy_stat.st_ino):
            raise LocatorError("path_escape")
        original_check_link(info)

    monkeypatch.setattr(lint_module, "io_path", track_io_path)
    monkeypatch.setattr(lint_module.Privacy, "check_link", staticmethod(reject_legacy))

    with pytest.raises(LocatorError) as error:
        lint_vault(tmp_path, emit_repair_plan=True)
    assert error.value.code == "path_escape"
    assert legacy in paths


def test_lint_brief_uses_checked_extended_paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(lint_module, "documents", lambda *_args: [])
    brief = tmp_path / "wiki/memories/brief.md"
    brief.parent.mkdir(parents=True)
    brief.write_text(" ".join(f"briefword{index}" for index in range(201)), encoding="utf-8")
    brief_info = brief.lstat()
    paths: list[Path] = []
    checked_brief_links = []
    original_io_path = lint_module.io_path
    original_check_link = lint_module.Privacy.check_link

    def track_io_path(path: Path) -> Path:
        paths.append(Path(path))
        return original_io_path(path)

    def track_link(info) -> None:
        if (info.st_dev, info.st_ino) == (brief_info.st_dev, brief_info.st_ino):
            checked_brief_links.append(info)
        original_check_link(info)

    monkeypatch.setattr(lint_module, "io_path", track_io_path)
    monkeypatch.setattr(lint_module.Privacy, "check_link", staticmethod(track_link))

    report = lint_vault(tmp_path, emit_repair_plan=True)

    assert sum(path == brief for path in paths) >= 2
    assert len(checked_brief_links) >= 2
    assert {warning["kind"] for warning in report["layout_warnings"]} == {"memory_brief_over_200_tokens"}


def test_lint_brief_rejects_reparse_point(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(lint_module, "documents", lambda *_args: [])
    brief = tmp_path / "wiki/memories/brief.md"
    brief.parent.mkdir(parents=True)
    brief.write_text("short brief", encoding="utf-8")
    brief_stat = brief.lstat()
    calls = 0
    original_check_link = lint_module.Privacy.check_link

    def reject_explicit_brief_check(info) -> None:
        nonlocal calls
        if (info.st_dev, info.st_ino) == (brief_stat.st_dev, brief_stat.st_ino):
            calls += 1
            if calls == 2:
                raise LocatorError("path_escape")
        original_check_link(info)

    monkeypatch.setattr(lint_module.Privacy, "check_link", staticmethod(reject_explicit_brief_check))

    with pytest.raises(LocatorError) as error:
        lint_vault(tmp_path, emit_repair_plan=True)
    assert error.value.code == "path_escape"
