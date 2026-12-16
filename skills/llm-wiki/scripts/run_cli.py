#!/usr/bin/env python3
"""Launch the bundled llm-wiki-mcp CLI with plugin safety gates."""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path
from typing import Callable, Sequence

ALLOWED_COMMANDS = frozenset(
    {
        "status", "config", "index", "lint", "raw", "bulk-import", "recover",
        "archive", "eval", "init", "doctor", "verify", "spec",
    }
)


def _canonical_path(path: Path) -> Path:
    value = os.fspath(path.expanduser().resolve())
    if os.name == "nt":
        if value.lower().startswith("\\\\?\\unc\\"):
            value = "\\\\" + value[8:]
        elif value.startswith("\\\\?\\"):
            value = value[4:]
        value = os.path.normcase(os.path.normpath(value))
    return Path(value)


def _has_reparse_point(path: Path) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    )


def _has_vault_marker(path: Path) -> bool:
    try:
        (path / ".llm-wiki").lstat()
    except FileNotFoundError:
        return False
    return True


def _configured_vault_roots() -> list[Path]:
    override = os.environ.get("LLM_WIKI_DEFAULT_VAULT_ROOT")
    if override:
        root = Path(override).expanduser()
        if not root.is_absolute():
            raise ValueError("LLM_WIKI_DEFAULT_VAULT_ROOT must be an absolute path")
        return [root.resolve()]
    if os.name == "nt":
        config_dir = Path(os.environ.get("APPDATA") or Path.home() / "AppData/Roaming") / "llm-wiki-mcp"
    elif sys.platform == "darwin":
        config_dir = Path.home() / "Library/Application Support/llm-wiki-mcp"
    else:
        config_dir = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "llm-wiki-mcp"
    config_override = os.environ.get("LLM_WIKI_CONFIG_DIR")
    config_dir = Path(config_override).expanduser() if config_override else config_dir
    config_path = config_dir / "config.yaml"
    default_root = (Path.home() / "Documents/llm-wiki-vault").resolve()
    if not config_path.exists():
        return [default_root]
    try:
        lines = config_path.read_text(encoding="utf-8").splitlines()
    except OSError:
        raise ValueError("cannot safely inspect configured Vault paths for --out") from None
    roots = []
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or not stripped.startswith("root:"):
            continue
        value = stripped.partition(":")[2].strip()
        if value.startswith('"'):
            try:
                raw_value = value
                value, end = json.JSONDecoder().raw_decode(raw_value)
            except json.JSONDecodeError:
                continue
            if raw_value[end:].strip() and not raw_value[end:].lstrip().startswith("#"):
                continue
        elif value.startswith("'"):
            end = value.find("'", 1)
            if end < 0:
                continue
            value = value[1:end].replace("''", "'")
            trailing = stripped.partition(":")[2].strip()[end + 1 :].strip()
            if trailing and not trailing.startswith("#"):
                continue
        else:
            value = value.split(" #", 1)[0].strip()
        candidate = Path(value).expanduser()
        if candidate.is_absolute():
            roots.append(candidate.resolve())
    return roots or [default_root]


def _output_path_arg(argv: Sequence[str], command_name: str) -> tuple[Path | None, str | None]:
    values: list[str] = []
    index = 0
    while index < len(argv):
        arg = argv[index]
        if arg == "--out":
            if index + 1 >= len(argv) or argv[index + 1].startswith("--"):
                return None, f"{command_name} --out requires a path"
            values.append(argv[index + 1])
            index += 2
            continue
        if arg.startswith("--out="):
            value = arg.partition("=")[2]
            if not value:
                return None, f"{command_name} --out requires a path"
            values.append(value)
        index += 1
    if len(values) > 1:
        return None, f"{command_name} accepts only one --out path"
    return (Path(values[0]).expanduser(), None) if values else (None, None)


def validate_gate(argv: Sequence[str]) -> tuple[list[str] | None, str | None]:
    args = list(argv)
    confirmed = "--confirm-destructive" in args
    args = [arg for arg in args if arg != "--confirm-destructive"]
    if not args:
        return None, f"provide one CLI subcommand: {', '.join(sorted(ALLOWED_COMMANDS))}"
    if args[0] in {"--help", "-h", "--version"}:
        return args, None
    if args[0] not in ALLOWED_COMMANDS:
        return None, f"unsupported CLI command {args[0]!r}; allowed: {', '.join(sorted(ALLOWED_COMMANDS))}"
    if args[:2] == ["archive", "purge"]:
        if not confirmed:
            return None, "archive purge is irreversible; rerun with --confirm-destructive"
        if "--authorize" not in args:
            args.append("--authorize")
    if args[0] == "lint" or args[:2] == ["spec", "export"]:
        command_name = "lint" if args[0] == "lint" else "spec export"
        output, error = _output_path_arg(args[1:], command_name)
        if error:
            return None, error
        if output is None:
            return args, None
        try:
            vault_roots = _configured_vault_roots()
        except ValueError as exc:
            return None, str(exc)
        for index, arg in enumerate(args):
            if arg.startswith("--root="):
                vault_roots.append(Path(arg.partition("=")[2]).expanduser())
            elif arg == "--root" and index + 1 < len(args):
                vault_roots.append(Path(args[index + 1]).expanduser())
        try:
            normalized_output = _canonical_path(output)
            normalized_roots = [_canonical_path(root) for root in vault_roots]
            inside_vault = any(
                normalized_output == root or normalized_output.is_relative_to(root)
                for root in normalized_roots
            )
            linked_path = any(_has_reparse_point(parent) for parent in (output, *output.parents))
            has_vault_marker = any(_has_vault_marker(parent) for parent in (output, *output.parents))
        except (OSError, RuntimeError, ValueError):
            return None, f"{command_name} --out could not be safely inspected"
        if inside_vault or linked_path or has_vault_marker:
            return None, f"{command_name} --out must be outside the target Vault"
    return args, None


def resolve_command(
    argv: Sequence[str], *, script_path: Path, which: Callable[[str], str | None] = shutil.which,
) -> tuple[list[str] | None, str | None]:
    parents = script_path.resolve().parents
    if len(parents) < 4:
        server_dir = None
    else:
        server_dir = parents[3] / "server"
    wheels = sorted(server_dir.glob("llm_wiki_mcp-*.whl")) if server_dir and server_dir.is_dir() else []
    constraints = server_dir / "constraints.txt" if server_dir else None
    if len(wheels) == 1 and constraints and constraints.is_file():
        uvx = which("uvx")
        if not uvx:
            return None, "uvx was not found; install uv or run this script outside the plugin bundle"
        return [uvx, "--python", ">=3.11", "--with-requirements", str(constraints), "--from",
                str(wheels[0]), "llm-wiki-mcp", *argv], None
    cli = which("llm-wiki-mcp")
    if cli:
        return [cli, *argv], None
    return None, "bundled wheel was not found and llm-wiki-mcp is not on PATH; install the package or restore the plugin server files"


def main(argv: Sequence[str] | None = None) -> int:
    args, error = validate_gate(sys.argv[1:] if argv is None else argv)
    if error:
        print(error, file=sys.stderr)
        return 2
    command, error = resolve_command(args or [], script_path=Path(__file__))
    if error:
        print(error, file=sys.stderr)
        return 2
    try:
        return subprocess.run(command, check=False).returncode  # type: ignore[arg-type]
    except OSError as exc:
        print(f"failed to launch llm-wiki-mcp: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
