"""Local Vault administration and deterministic evaluation."""
from __future__ import annotations

import argparse
import json
import sqlite3
from collections.abc import Sequence
from pathlib import Path
from typing import Any, cast
from uuid import uuid4

import yaml

from app.public_contracts import PublicError, emit_diagnostic
from archive.archive_models import ArchiveError
from common.privacy import Privacy
from engine.archive import bundles
from engine.bulk import bulk_import_distill_commit, bulk_import_distill_prepare, bulk_import_index_first
from engine.files import EngineError, PENDING, replace, stage, vault_lock
from engine.index import SCOPES, IndexStore, Scope
from engine.lint import lint_vault
from engine.raw_sync import SYNC_PROFILES, sync
from engine.store import Store
from runtime.config import EngineConfig
from runtime.platform_paths import default_vault_root
from runtime.runtime_config import (
    DEFAULT_ENTITY_CATEGORIES, ConfigRegistry, RuntimeConfigError, rename_global_config_vault, write_global_config,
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
    _vault_option(commands.add_parser("status", help="Read index status"))
    _vault_option(commands.add_parser("recover", help="Resume the pending commit"))
    lint = commands.add_parser("lint", help="Run read-only Vault health checks")
    lint.add_argument("--contradictions", action="store_true")
    lint.add_argument("--emit-repair-plan", action="store_true")
    lint.add_argument("--out", type=Path)
    _vault_option(lint)

    config = commands.add_parser("config").add_subparsers(dest="action", required=True)
    config.add_parser("show").add_argument("--vault")
    config.add_parser("validate")
    rename = config.add_parser("rename-vault")
    rename.add_argument("--from", dest="from_vault")
    rename.add_argument("--to", required=True)
    rename.add_argument("--keep-dir", action="store_true")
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
    evaluation.add_argument("--raw-fallback", action="store_true",
                             help="Include raw corpus fallback; default evaluates active Wiki only")
    evaluation.add_argument("--measurement", choices=("cold-first-pass", "stdio-warm-steady-state"),
                            default="cold-first-pass")
    evaluation.add_argument("--diagnostics", action="store_true",
                            help="Include the top five false positives, misses, and slowest cases")
    evaluation.add_argument("--tune", action="store_true", help="Run a read-only local retrieval parameter grid")
    evaluation.add_argument("--no-graph-expansion", action="store_true")
    evaluation.add_argument("--baseline-pythonpath", type=Path, help="Source directory of an isolated v1 checkout")
    evaluation.add_argument("--baseline-root", type=Path, help="Separately indexed copy of the same corpus")
    evaluation.add_argument("--write-samples", type=int, default=0, help="Measure synthetic writes in disposable Vaults")
    raw = commands.add_parser("raw").add_subparsers(dest="action", required=True).add_parser("sync")
    _vault_option(raw)
    raw.add_argument("--target", required=True)
    origin = raw.add_mutually_exclusive_group(required=True)
    origin.add_argument("--source", type=Path)
    origin.add_argument("--restore")
    raw.add_argument(
        "--profile",
        choices=SYNC_PROFILES,
        help=("source format: markdown (default) or manifest (manifest_schema: 1, "
              "complete crawler export with URL-based move tracking)"),
    )
    raw.add_argument("--adopt", action="store_true")
    mode = raw.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true")
    mode.add_argument("--apply")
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
    if args.vault:
        if (args.vault.strip() != args.vault or not args.vault or args.vault.startswith(".")
                or any(char in args.vault for char in '/\\<>:"|?*')):
            raise EngineError("invalid_config")
    root = args.root or (configured.root if configured else None)
    if root is None:
        default = default_vault_root()
        root = default.with_name(args.vault) if args.vault else default
    root = _absolute(root)
    name = args.vault or (configured.name if configured and configured.root == root else root.name)
    if configured and configured.name == name and configured.root != root:
        raise EngineError("vault_root_mismatch")
    with vault_lock(root, 2):
        if Privacy.path(root, PENDING).exists():
            raise EngineError("recovery_pending")
        categories = configured.layout.entity_categories if configured else DEFAULT_ENTITY_CATEGORIES
        folders = ("raw/sources", "wiki/global", "wiki/projects", "wiki/memories", "wiki/concepts",
                   "archives/bundles", *(f"wiki/entities/{category}" for category in categories))
        for folder in folders:
            Privacy.path(root, folder).mkdir(parents=True, exist_ok=True)
        brief = Privacy.path(root, "wiki/memories/brief.md")
        if not brief.exists():
            replace(stage(brief, b"# Memory Brief\n", uuid4().hex), brief)
    make_default = args.default or registry.config.default_vault is None
    if not configured or configured.name != name or (make_default and registry.config.default_vault != name):
        write_global_config(registry.config_path, vault_name=name, vault_root=root, make_default=make_default)
    return {"ok": True, "vault": name}


def _config(args: argparse.Namespace) -> dict[str, Any]:
    registry = ConfigRegistry.from_file()
    if args.action == "validate":
        return {"ok": True, "schema_version": registry.config.schema_version}
    if args.action == "rename-vault":
        _, old, _, _, moved = rename_global_config_vault(
            registry.config_path, old_name=args.from_vault, new_name=args.to,
            rename_directory=not args.keep_dir,
        )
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
    if args.command == "raw":
        return sync(Store(root), target=args.target, source=args.source, profile=args.profile,
                    restore=args.restore, adopt=args.adopt, apply=args.apply)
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
        if args.out is not None and not args.emit_repair_plan:
            raise EngineError("invalid_command")
        categories = config.vault.settings.layout.entity_categories if config else DEFAULT_ENTITY_CATEGORIES
        result = lint_vault(root, contradictions=args.contradictions, emit_repair_plan=args.emit_repair_plan,
                            entity_categories=categories)
        if args.out is not None:
            output = args.out.expanduser().resolve()
            if output == root.resolve() or output.is_relative_to(root.resolve()):
                raise EngineError("invalid_output_path")
            output.parent.mkdir(parents=True, exist_ok=True)
            output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return result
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

        server_main(parse_cli=False)
        return 0
    try:
        result = _run(args)
    except (EngineError, RuntimeConfigError, ArchiveError, OSError, sqlite3.Error,
            yaml.YAMLError, ValueError, RuntimeError, TypeError, LookupError) as exc:
        code = getattr(exc, "code", "invalid_command")
        fallback_code = "invalid_command" if not hasattr(exc, "code") else "internal_error"
        result = PublicError.from_exception(exc, fallback_code=fallback_code).to_payload()
        if not isinstance(exc, (EngineError, RuntimeConfigError, ArchiveError)):
            emit_diagnostic("cli.main", code, exc, correlation_id=str(result["correlation_id"]))
    print(json.dumps(Privacy.project_public_result(result), ensure_ascii=False, indent=2))
    return 0 if result.get("ok") else 2


if __name__ == "__main__":
    raise SystemExit(main())
