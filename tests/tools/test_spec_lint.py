from __future__ import annotations

from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
import subprocess

import pytest


_SPEC = spec_from_file_location("trellis_spec_lint", Path(".trellis/scripts/spec_lint.py"))
assert _SPEC is not None and _SPEC.loader is not None
_MODULE = module_from_spec(_SPEC)
_SPEC.loader.exec_module(_MODULE)
EXPECTED_CORE_TOOLS = _MODULE.EXPECTED_CORE_TOOLS
lint_specs = _MODULE.lint_specs


def _git(root: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=root, check=True, capture_output=True)


def _server_source() -> str:
    names = ", ".join(sorted(EXPECTED_CORE_TOOLS))
    return "\n".join(f"def {name}(): pass" for name in EXPECTED_CORE_TOOLS) + (
        f"\n_handlers.update((tool.__name__, tool) for tool in ({names}))\n"
    )


def test_current_specs_have_live_anchors_and_exact_core_registry() -> None:
    result = lint_specs(Path.cwd())

    assert result["ok"] is True, result
    assert set(result["core_tools"]) == EXPECTED_CORE_TOOLS
    assert result["checked_specs"] == sorted(
        path.as_posix() for path in Path(".trellis/spec/backend").glob("*.md")
    )


def test_spec_lint_rejects_missing_anchor(tmp_path: Path) -> None:
    spec = tmp_path / ".trellis/spec/backend/error-handling.md"
    spec.parent.mkdir(parents=True)
    spec.write_text("- `src/missing.py:Nope`\n", encoding="utf-8")
    for relative in (
        Path(".trellis/spec/backend/logging-guidelines.md"),
        Path(".trellis/spec/backend/database-guidelines.md"),
    ):
        target = tmp_path / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("current\n", encoding="utf-8")
    server = tmp_path / "src/app/server.py"
    server.parent.mkdir(parents=True)
    server.write_text(_server_source(), encoding="utf-8")

    result = lint_specs(tmp_path)

    assert result["ok"] is False
    assert any(error["code"] == "anchor_file_missing" for error in result["errors"])


def test_spec_lint_discovers_new_backend_spec(tmp_path: Path) -> None:
    backend = tmp_path / ".trellis/spec/backend"
    backend.mkdir(parents=True)
    (backend / "new.md").write_text("<!-- TODO -->\n", encoding="utf-8")
    server = tmp_path / "src/app/server.py"
    server.parent.mkdir(parents=True)
    server.write_text(_server_source(), encoding="utf-8")

    result = lint_specs(tmp_path)

    assert result["checked_specs"] == [".trellis/spec/backend/new.md"]
    assert any(error["code"] == "spec_placeholder" for error in result["errors"])


def test_delivery_checks_tracked_files_and_preserves_local_review(tmp_path: Path) -> None:
    def write(path: str, body: str = "") -> None:
        target = tmp_path / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(body, encoding="utf-8")

    _git(tmp_path, "init", "-q")
    backend = ".trellis/spec/backend"
    index = f"{backend}/index.md"
    local = f"{backend}/local.md"
    workflow = ".github/workflows/ci.yml"
    write(".gitignore", f"/{local}\n/tests/local.py\n/tests/fixtures/gitignored.md\n")
    write(workflow)
    write(".trellis/scripts/spec_lint.py")
    write("src/app/server.py", _server_source())
    write("CLAUDE.md", "See (src/app/server.py) and (tests/test_fixtures.py).\n")
    fixture_test = "".join((
        'GRAPH = REPO / "tests" / "fixtures" / "retrieval" / "graph_v1"\n',
        'V21 = REPO / "tests" / "fixtures" / "retrieval" / "v21_zero_vector"\n',
        'CORE = Path(__file__).parents[1] / "fixt' + 'ures/retrieval/graph_v1/vault"\n',
        'DIRECT = "tests' + '/fixtures/retrieval/graph_v1/README.md"\n',
    ))
    write("tests/test_fixtures.py", fixture_test)
    write("tests/" + "fixtures" + "/retrieval/graph_v1/README.md")
    write("tests/" + "fixtures" + "/retrieval/v21_zero_vector/README.md")
    write("tests/" + "fixtures" + "/retrieval/graph_v1/vault/README.md")
    write(index, "[Guide](./guide.md#details)\n[Normalized](../backend/guide.md)\n")
    write(f"{backend}/guide.md")
    _git(tmp_path, "add", ".")
    write(local, "Local review material.\n")

    assert local in lint_specs(tmp_path)["checked_specs"]
    delivery = lint_specs(tmp_path, delivery=True)
    assert delivery["ok"] is True, delivery
    assert local not in delivery["checked_specs"]

    invalid_links = ("./local.md", "./missing.md", "./Guide.md", r".\guide.md", "../../../../outside.md")
    write(index, "".join(f"[Guide]({link})\n" for link in invalid_links))
    write(f"{backend}/guide.md", "See src/untracked.py:example and tests/local.py:example.\n")
    write("src/untracked.py", "def example(): pass\n")
    write("tests/local.py", 'ROOT / "tests" / "fixtures" / "missing-local"\n')
    assert lint_specs(tmp_path)["ok"] is True
    write("tests/test_fixtures.py", 'FIXTURE = ROOT / "tests" / "fixtures" / "gitignored.md"\n')
    write("tests/" + "fixtures" + "/gitignored.md", "fixture\n")
    write("CLAUDE.md", "See (src/does-not-exist.py), (tests/local.py), and wiki_query.\n")
    write(f"{backend}/new.md")
    (tmp_path / workflow).unlink()
    delivery = lint_specs(tmp_path, delivery=True)
    assert delivery["ok"] is False
    assert {(error["code"], error.get("path", error.get("anchor"))) for error in delivery["errors"]} == {
        ("delivery_file_missing", workflow),
        ("delivery_spec_untracked", f"{backend}/new.md"),
        ("anchor_file_untracked", "src/untracked.py"),
        ("anchor_file_untracked", "tests/local.py"),
        ("delivery_fixture_untracked", "tests/fixtures/" + "gitignored.md"),
        ("delivery_claude_anchor_missing", "src/does-not-exist.py"),
        ("delivery_claude_anchor_untracked", "tests/local.py"),
        ("delivery_retired_tool", "CLAUDE.md"),
        *(("delivery_link_missing", link) for link in invalid_links),
    }


def test_delivery_rejects_missing_fixture_reference(tmp_path: Path) -> None:
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests/test_fixture.py").write_text('FIXTURE = "tests' + "/fixtures/missing.md\"\n", encoding="utf-8")
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "add", "tests/test_fixture.py")
    result = lint_specs(tmp_path, delivery=True)
    assert ("delivery_fixture_missing", "tests" + "/fixtures/missing.md") in {
        (error["code"], error.get("path")) for error in result["errors"]
    }


def test_delivery_reports_git_error_without_missing_specs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.parent))
    monkeypatch.setenv("LC_ALL", "C")

    result = lint_specs(tmp_path, delivery=True)

    assert result["ok"] is False
    assert result["checked_specs"] == []
    assert [error["code"] for error in result["errors"]] == ["git_index_unavailable"]
    assert "not a git repository" in result["errors"][0]["detail"].lower()
