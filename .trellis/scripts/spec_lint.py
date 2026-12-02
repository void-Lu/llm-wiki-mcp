"""Executable lint for the current Trellis backend contracts."""

from __future__ import annotations

import ast
import json
from pathlib import Path
import re
import sys
from typing import Iterable


BACKEND_SPECS = Path(".trellis/spec/backend")
EXPECTED_CORE_TOOLS = frozenset(
    {
        "wiki_status",
        "wiki_ingest",
        "wiki_write_note",
        "wiki_update",
        "wiki_query",
        "wiki_list",
        "wiki_get",
        "wiki_archive",
        "wiki_restore",
        "wiki_sync_specs",
        "wiki_manage_shared_spec",
    }
)
_ANCHOR = re.compile(r"(?<![\w.-])((?:src|tests)/[A-Za-z0-9_./-]+\.py)(?::([A-Za-z_][A-Za-z0-9_.]*))?")
_PLACEHOLDER = re.compile(r"<!--|-->|\b(?:to be filled(?: by the team)?|todo|placeholder)\b", re.IGNORECASE)


def lint_specs(repo_root: str | Path = ".") -> dict[str, object]:
    root = Path(repo_root).resolve()
    errors: list[dict[str, str]] = []
    checked_files: list[str] = []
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


def _anchors(text: str) -> Iterable[tuple[str, str | None]]:
    for match in _ANCHOR.finditer(text):
        yield match.group(1), match.group(2)


def _registered_core_tools(path: Path) -> set[str]:
    if not path.is_file():
        return set()
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    names: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for decorator in node.decorator_list:
            rendered = ast.unparse(decorator)
            if "_register" in rendered:
                names.add(node.name)
                break
    return names


def main() -> int:
    payload = lint_specs(Path.cwd())
    print(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True))
    return 0 if payload["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
