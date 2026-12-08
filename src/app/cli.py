"""Local Vault administration and deterministic evaluation."""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
from collections.abc import Sequence
from pathlib import Path
from typing import Any, cast
from uuid import uuid4

import yaml

from app.public_contracts import emit_diagnostic, public_error
from archive.archive_models import ArchiveError
from common.privacy import Privacy
from engine.archive import bundles
from engine.bulk import bulk_import_distill_commit, bulk_import_distill_prepare, bulk_import_index_first
from engine.files import EngineError, PENDING, replace, stage, vault_lock
from engine.index import SCOPES, IndexStore, Scope
from engine.lint import lint_vault
from engine.store import Store
from runtime.config import EngineConfig
from runtime.platform_paths import default_vault_root, persist_user_env_var, read_user_env_var
from runtime.runtime_config import (
    VAULT_ROOT_ENV, ConfigRegistry, RuntimeConfigError, rename_global_config_vault, write_global_config,
)
from runtime.runtime_provenance import RUNTIME_PROVENANCE


def _vault_option(parser: argparse.ArgumentParser) -> None:
    choice = parser.add_mutually_exclusive_group()
    choice.add_argument("--vault", help="Configured logical vault")
    choice.add_argument("--root", type=Path, help="Explicit absolute vault root")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="llm-wiki-mcp")
    commands = parser.add_subparsers(dest="command")
    commands.add_parser("server", help="Serve MCP over stdio")
    init = commands.add_parser("init", help="Initialize a Vault and register it")
    init.add_argument("--vault", help="Logical name")
    init.add_argument("--root", type=Path)
    init.add_argument("--default", action="store_true")
    init.add_argument("--no-set-env", action="store_true")
    _vault_option(commands.add_parser("status", help="Read index status"))
    _vault_option(commands.add_parser("recover", help="Resume the pending commit"))
    lint = commands.add_parser("lint", help="Run read-only Vault health checks")
    lint.add_argument("--contradictions", action="store_true")
    _vault_option(lint)

    config = commands.add_parser("config").add_subparsers(dest="action", required=True)
    config.add_parser("show").add_argument("--vault")
    config.add_parser("validate")
    rename = config.add_parser("rename-vault")
    rename.add_argument("--from", dest="from_vault")
    rename.add_argument("--to", required=True)
    rename.add_argument("--keep-dir", action="store_true")
    rename.add_argument("--no-set-env", action="store_true")
    for name in ("index",):
        actions = commands.add_parser(name).add_subparsers(dest="action", required=True)
        for action in ("build", "update", "status"):
            operation = actions.add_parser(action)
            _vault_option(operation)
            operation.add_argument("--scope", choices=(*SCOPES, "all"), default="all")

    archive = commands.add_parser("archive").add_subparsers(dest="action", required=True)
    verify = archive.add_parser("verify")
    _vault_option(verify)
    verify.add_argument("--archive-id")
    purge = archive.add_parser("purge")
    _vault_option(purge)
    purge.add_argument("--archive-id", required=True)
    purge.add_argument("--authorize", action="store_true")

    evaluation = commands.add_parser("eval", help="Run read-only evaluation and compare a frozen baseline")
    _vault_option(evaluation)
    evaluation.add_argument("--dataset", type=Path, required=True)
    evaluation.add_argument("--manifest", type=Path)
    evaluation.add_argument("--baseline-report", type=Path)
    evaluation.add_argument("--output-dir", type=Path)
    evaluation.add_argument("--repeats", type=int, default=3)
    evaluation.add_argument("--no-graph-expansion", action="store_true")
    evaluation.add_argument("--baseline-pythonpath", type=Path, help="Source directory of an isolated v1 checkout")
    evaluation.add_argument("--baseline-root", type=Path, help="Separately indexed copy of the same corpus")
    evaluation.add_argument("--write-samples", type=int, default=0, help="Measure synthetic writes in disposable Vaults")
    bulk = commands.add_parser("bulk-import", help="Index raw Markdown or prepare/commit offline distillation")
    bulk.add_argument("source", type=Path)
    bulk.add_argument("--mode", choices=("index-first", "distill-prepare", "distill-commit"), required=True)
    bulk.add_argument("--project")
    bulk.add_argument("--no-copy", action="store_true")
    bulk.add_argument("--job-id")
    _vault_option(bulk)
    return parser


def _init(args: argparse.Namespace) -> dict[str, Any]:
    registry = ConfigRegistry.from_file()
    configured = registry.config.vaults.get(args.vault or registry.config.default_vault or "")
    env_root = os.environ.get(VAULT_ROOT_ENV) or read_user_env_var(VAULT_ROOT_ENV)
    if args.vault:
        if (args.vault.strip() != args.vault or not args.vault or args.vault.startswith(".")
                or any(char in args.vault for char in '/\\<>:"|?*')):
            raise EngineError("invalid_config")
    root = args.root or (configured.root if configured else None)
    if root is None:
        default = default_vault_root()
        root = Path(env_root) if env_root else default.with_name(args.vault) if args.vault else default
    root = _absolute(root)
    name = args.vault or (configured.name if configured and configured.root == root else root.name)
    if configured and configured.name == name and configured.root != root:
        raise EngineError("vault_root_mismatch")
    with vault_lock(root, 2):
        if Privacy.path(root, PENDING).exists():
            raise EngineError("recovery_pending")
        for folder in ("raw/sources", "wiki/global", "wiki/projects", "wiki/memories",
                       "wiki/entities/shared-specs", "archives/bundles"):
            Privacy.path(root, folder).mkdir(parents=True, exist_ok=True)
        brief = Privacy.path(root, "wiki/memories/brief.md")
        if not brief.exists():
            replace(stage(brief, b"# Memory Brief\n", uuid4().hex), brief)
    make_default = args.default or registry.config.default_vault is None
    if not configured or configured.name != name or (make_default and registry.config.default_vault != name):
        write_global_config(registry.config_path, vault_name=name, vault_root=root, make_default=make_default)
    if not args.no_set_env and (make_default or not env_root):
        persist_user_env_var(VAULT_ROOT_ENV, str(root))
    return {"ok": True, "vault": name}


def _config(args: argparse.Namespace) -> dict[str, Any]:
    registry = ConfigRegistry.from_file()
    if args.action == "validate":
        return {"ok": True, "schema_version": registry.config.schema_version}
    if args.action == "rename-vault":
        path, old, old_root, new_root, moved = rename_global_config_vault(
            registry.config_path, old_name=args.from_vault, new_name=args.to,
            rename_directory=not args.keep_dir,
        )
        after = ConfigRegistry.from_file(path)
        env_root = os.environ.get(VAULT_ROOT_ENV) or read_user_env_var(VAULT_ROOT_ENV)
        if not args.no_set_env and (after.config.default_vault == args.to or
                                    env_root and Path(env_root).resolve() == old_root):
            persist_user_env_var(VAULT_ROOT_ENV, str(new_root))
        return {"ok": True, "old_vault": old, "vault": args.to, "directory_renamed": moved, "restart_required": True}
    vault = registry.resolve_vault(args.vault)
    if args.action == "show":
        return {"ok": True, "config": registry.public_status(vault)}
    raise EngineError("invalid_operation")


def _absolute(path: Path) -> Path:
    path = path.expanduser()
    if not path.is_absolute():
        raise EngineError("invalid_vault_root")
    return path.resolve()


def _status(index: IndexStore, scopes: tuple[Scope, ...]) -> dict[str, Any]:
    statuses = {}
    for scope in scopes:
        try:
            status = index.status(scope)
            statuses[scope] = {"ok": True, **status}
        except EngineError as exc:
            statuses[scope] = {"ok": False, "code": exc.code}
    return {
        "ok": all(row["ok"] for row in statuses.values()),
        "scopes": statuses,
        "server": {
            "version": RUNTIME_PROVENANCE.server_version,
            "revision": RUNTIME_PROVENANCE.revision or "unknown",
            "dirty": RUNTIME_PROVENANCE.dirty,
            "revision_source": RUNTIME_PROVENANCE.revision_source,
        },
    }


def _run(args: argparse.Namespace) -> dict[str, Any]:
    if args.command == "init":
        return _init(args)
    if args.command == "config":
        return _config(args)
    config = EngineConfig.load(args.vault) if args.root is None else None
    root = config.vault.root if config else _absolute(args.root)
    if not root.is_dir():
        raise EngineError("missing_vault_root")
    if args.command == "bulk-import":
        if args.mode == "index-first":
            return bulk_import_index_first(args.source, root, args.project, not args.no_copy)
        if not args.job_id:
            raise EngineError("invalid_import_job")
        if args.no_copy:
            raise EngineError("invalid_command")
        if args.mode == "distill-prepare":
            return bulk_import_distill_prepare(args.source, root, job_id=args.job_id)
        return bulk_import_distill_commit(root, job_id=args.job_id)
    index = IndexStore(root)
    if args.command == "status":
        return _status(index, SCOPES)
    if args.command == "recover":
        return Store(root).recover()
    if args.command == "lint":
        return lint_vault(root, contradictions=args.contradictions)
    if args.command == "index":
        scopes = SCOPES if args.scope == "all" else (cast(Scope, args.scope),)
        if args.action != "status":
            index.rebuild(*scopes, force=args.action == "build")
        return _status(index, scopes)
    if args.command == "archive":
        if args.action == "verify":
            index._check_pending("archive")
            verified = [bundle.manifest.archive_id for _, bundle in bundles(root)
                        if args.archive_id is None or args.archive_id == bundle.manifest.archive_id]
            index._check_pending("archive")
            if args.archive_id and not verified:
                raise EngineError("archive_not_found")
            return {"ok": True, "bundle_count": len(verified), "archive_ids": verified}
        if not args.authorize:
            raise EngineError("purge_not_authorized")
        return Store(root).execute(
            [{"op": "purge", "archive_id": args.archive_id}], entry="archive_purge",
        )
    from eval.bench import run
    return run(args, root)


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if args.command in {None, "server"}:
        from app.server import main as server_main

        server_main()
        return 0
    try:
        result = _run(args)
    except (EngineError, RuntimeConfigError, ArchiveError, OSError, sqlite3.Error,
            yaml.YAMLError, ValueError, RuntimeError, TypeError, LookupError) as exc:
        code = getattr(exc, "code", "invalid_command")
        result = public_error(code)
        if not isinstance(exc, (EngineError, RuntimeConfigError, ArchiveError)):
            emit_diagnostic("cli.main", code, exc, correlation_id=str(result["correlation_id"]))
    print(json.dumps(Privacy.project_public_result(result), ensure_ascii=False, indent=2))
    return 0 if result.get("ok") else 2


if __name__ == "__main__":
    raise SystemExit(main())
