"""Executable lint for the current Trellis backend contracts."""

from __future__ import annotations

import argparse
import ast
import json
from pathlib import Path
import posixpath
import re
import subprocess
import sys
from typing import Iterable


BACKEND_SPECS = Path(".trellis/spec/backend")
SPEC_INDEX = BACKEND_SPECS / "index.md"
DELIVERY_REQUIRED = (
    SPEC_INDEX.as_posix(),
    ".github/workflows/ci.yml",
    ".trellis/scripts/spec_lint.py",
)
# shortcut: the index uses inline links with plain paths; use a Markdown parser if it adopts other link forms.
_INDEX_LINK = re.compile(r"\]\(((?!/)[^\s():#]+\.md)(?:#[^\s)]*)?\)")
EXPECTED_CORE_TOOLS = frozenset(
    {
        "wiki_recall",
        "wiki_get",
        "wiki_upsert",
        "wiki_list",
        "wiki_spec",
    }
)
_ANCHOR = re.compile(r"(?<![\w.-])((?:src|tests)/[A-Za-z0-9_./-]+\.py)(?::([A-Za-z_][A-Za-z0-9_.]*))?")
_PLACEHOLDER = re.compile(r"<!--|-->|\b(?:to be filled(?: by the team)?|todo|placeholder)\b", re.IGNORECASE)
_RETIRED_TOOLS = ("wiki_status", "wiki_query", "wiki_ingest", "wiki_archive", "wiki_sync_specs",
                  "wiki_manage_shared_spec", "wiki_update")


def lint_specs(repo_root: str | Path = ".", *, delivery: bool = False) -> dict[str, object]:
    root = Path(repo_root).resolve()
    errors: list[dict[str, str]] = []
    checked_files: list[str] = []
    tracked: set[str] | None = None
    if delivery:
        try:
            tracked = _git_paths(root, "--cached")
            untracked = _git_paths(root, "--others", "--exclude-standard", "--", BACKEND_SPECS.as_posix())
        except (OSError, subprocess.CalledProcessError) as exc:
            detail = str(exc)
            if isinstance(exc, subprocess.CalledProcessError) and exc.stderr:
                detail += f": {exc.stderr.strip()}"
            return {
                "ok": False,
                "checked_specs": [],
                "core_tools": [],
                "errors": [{"code": "git_index_unavailable", "detail": detail}],
            }
        specs = _delivery_specs(root, tracked, untracked, errors)
        _delivery_test_fixtures(root, tracked, errors)
        _delivery_claude_doc(root, tracked, errors)
    else:
        specs = sorted(path.relative_to(root) for path in (root / BACKEND_SPECS).glob("*.md"))
    if not specs:
        errors.append({"code": "specs_missing", "path": BACKEND_SPECS.as_posix()})
    for relative in specs:
        path = root / relative
        checked_files.append(relative.as_posix())
        if not path.is_file():
            errors.append({"code": "spec_missing", "path": relative.as_posix()})
            continue
        text = path.read_text(encoding="utf-8")
        if _PLACEHOLDER.search(text):
            errors.append({"code": "spec_placeholder", "path": relative.as_posix()})
        for source, symbol in _anchors(text):
            source_path = root / source
            if not source_path.is_file():
                errors.append({"code": "anchor_file_missing", "spec": relative.as_posix(), "anchor": source})
                continue
            if tracked is not None and source not in tracked:
                errors.append({"code": "anchor_file_untracked", "spec": relative.as_posix(), "anchor": source})
                continue
            if symbol:
                source_text = source_path.read_text(encoding="utf-8")
                if not re.search(rf"\b{re.escape(symbol.split('.')[-1])}\b", source_text):
                    errors.append({"code": "anchor_symbol_missing", "spec": relative.as_posix(), "anchor": f"{source}:{symbol}"})

    registry = _registered_core_tools(root / "src/app/server.py")
    if registry != EXPECTED_CORE_TOOLS:
        errors.append(
            {
                "code": "core_registry_mismatch",
                "expected": ",".join(sorted(EXPECTED_CORE_TOOLS)),
                "actual": ",".join(sorted(registry)),
            }
        )
    return {
        "ok": not errors,
        "checked_specs": checked_files,
        "core_tools": sorted(registry),
        "errors": errors,
    }


def _delivery_test_fixtures(root: Path, tracked: set[str], errors: list[dict[str, str]]) -> None:
    for relative in sorted(path for path in tracked if path.startswith("tests/") and path.endswith(".py")):
        test = root / relative
        if not test.is_file():
            continue
        try:
            tree = ast.parse(test.read_text(encoding="utf-8"), filename=relative)
        except (SyntaxError, UnicodeDecodeError):
            continue
        for fixture in _fixture_paths(tree):
            target = root / fixture
            if not target.exists():
                errors.append({"code": "delivery_fixture_missing", "path": fixture})
            elif fixture not in tracked and not any(path.startswith(fixture.rstrip("/") + "/") for path in tracked):
                errors.append({"code": "delivery_fixture_untracked", "path": fixture})


def _fixture_paths(tree: ast.AST) -> set[str]:
    candidates: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            candidates.update(_fixture_suffix(node.value))
        elif isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
            joined = "/".join(_path_string_parts(node))
            candidates.update(_fixture_suffix(joined))
    return candidates


def _path_string_parts(node: ast.AST) -> list[str]:
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
        return _path_string_parts(node.left) + _path_string_parts(node.right)
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return [node.value.replace("\\", "/")]
    return []


def _fixture_suffix(value: str) -> set[str]:
    value = value.replace("\\", "/").strip().strip("'\"")
    if value.startswith("tests/fixtures/"):
        return {posixpath.normpath(value).rstrip(".")}
    if value.startswith("fixtures/"):
        return {posixpath.normpath(f"tests/{value}").rstrip(".")}
    return set()


def _delivery_claude_doc(root: Path, tracked: set[str], errors: list[dict[str, str]]) -> None:
    claude = root / "CLAUDE.md"
    if not claude.is_file():
        return
    text = claude.read_text(encoding="utf-8")
    for source, _ in _anchors(text):
        if not (root / source).is_file():
            errors.append({"code": "delivery_claude_anchor_missing", "path": source})
        elif source not in tracked:
            errors.append({"code": "delivery_claude_anchor_untracked", "path": source})
    for tool in _RETIRED_TOOLS:
        if re.search(rf"\b{re.escape(tool)}\b", text):
            errors.append({"code": "delivery_retired_tool", "path": "CLAUDE.md", "tool": tool})


def _git_paths(root: Path, *options: str) -> set[str]:
    result = subprocess.run(
        ["git", "ls-files", "-z", *options],
        cwd=root,
        check=True,
        capture_output=True,
        encoding="utf-8",
    )
    return set(result.stdout.rstrip("\0").split("\0")) if result.stdout else set()


def _backend_spec_paths(paths: set[str]) -> set[str]:
    return {path for path in paths if posixpath.dirname(path) == BACKEND_SPECS.as_posix() and path.endswith(".md")}


def _delivery_specs(
    root: Path, tracked: set[str], untracked: set[str], errors: list[dict[str, str]]
) -> list[Path]:
    for path in DELIVERY_REQUIRED:
        if path not in tracked or not (root / path).is_file():
            errors.append({"code": "delivery_file_missing", "path": path})
    for path in sorted(_backend_spec_paths(untracked).difference(DELIVERY_REQUIRED)):
        errors.append({"code": "delivery_spec_untracked", "path": path})

    index = root / SPEC_INDEX
    if index.is_file():
        for link in _INDEX_LINK.findall(index.read_text(encoding="utf-8")):
            relative = posixpath.normpath(posixpath.join(SPEC_INDEX.parent.as_posix(), link))
            target = root / relative
            if (
                "\\" in link
                or relative == ".."
                or relative.startswith("../")
                or relative not in tracked
                or not target.is_file()
                or not target.resolve().is_relative_to(root)
            ):
                errors.append({"code": "delivery_link_missing", "spec": SPEC_INDEX.as_posix(), "path": link})
    return [Path(path) for path in sorted(_backend_spec_paths(tracked))]


def _anchors(text: str) -> Iterable[tuple[str, str | None]]:
    for match in _ANCHOR.finditer(text):
        yield match.group(1), match.group(2)


def _registered_core_tools(path: Path) -> set[str]:
    if not path.is_file():
        return set()
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    names: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
            continue
        if (isinstance(node.func.value, ast.Name) and node.func.value.id == "_handlers"
                and node.func.attr == "update" and node.args):
            generator = node.args[0]
            if isinstance(generator, ast.GeneratorExp) and isinstance(generator.generators[0].iter, ast.Tuple):
                names.update(item.id for item in generator.generators[0].iter.elts if isinstance(item, ast.Name))
    return names


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--delivery", action="store_true", help="Check specs and links present in the Git index.")
    payload = lint_specs(Path.cwd(), delivery=parser.parse_args().delivery)
    print(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True))
    return 0 if payload["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
