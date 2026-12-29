"""Local Vault administration and deterministic evaluation."""
from __future__ import annotations

import argparse
import json
import platform
import sqlite3
import sys
import tomllib
from collections.abc import Sequence
from importlib import metadata
from pathlib import Path
from typing import Any, cast
from uuid import uuid4

import yaml

from app.public_contracts import PublicError, emit_diagnostic
from archive.archive_models import ArchiveError
from common.privacy import Privacy, external_output_path, io_path
from common.privacy_policy import LocatorError
from engine.archive import bundles
from engine.bulk import bulk_import_distill_commit, bulk_import_distill_prepare, bulk_import_index_first
from engine.files import EngineError, PENDING, digest, replace, stage, vault_lock
from engine.index import SCOPES, IndexStore, Scope, documents
from engine.lint import lint_vault
from engine.raw_sync import SYNC_PROFILES, hashes, registry as raw_registry, sync, tree
from engine.specs import export_specs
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
    parser = argparse.ArgumentParser(prog="llm-wiki-mcp", allow_abbrev=False)
    parser.add_argument("--version", action="version", version=RUNTIME_PROVENANCE.server_version)
    commands = parser.add_subparsers(dest="command")
    commands.add_parser("server", help="Serve MCP over stdio")
    init = commands.add_parser("init", help="Initialize a Vault and register it")
    init.add_argument("--vault", help="Logical name")
    init.add_argument("--root", type=Path)
    init.add_argument("--default", action="store_true")
    _vault_option(commands.add_parser("status", help="Read index status"))
    _vault_option(commands.add_parser("recover", help="Resume the pending commit"))
    lint = commands.add_parser("lint", allow_abbrev=False, help="Run read-only Vault health checks")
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
            if action == "update":
                operation.add_argument("--if-stale", action="store_true", help="Only refresh an existing stale active index")
            operation.add_argument("--scope", choices=(*SCOPES, "all"), default="all")

    spec = commands.add_parser("spec").add_subparsers(dest="action", required=True)
    export = spec.add_parser("export", allow_abbrev=False, help="Export shared or project specs outside the Vault")
    _vault_option(export)
    export.add_argument("--mode", choices=("shared", "sync"), default="shared")
    export.add_argument("--project")
    export.add_argument("--scope")
    export.add_argument("--target-path")
    export.add_argument("--out", type=Path, required=True)

    _vault_option(commands.add_parser("verify", help="Run read-only Vault health checks"))
    _vault_option(commands.add_parser("doctor", help="Report runtime provenance and capabilities"))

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


def _archive_verify(root: Path, archive_id: str | None = None) -> dict[str, Any]:
    index = IndexStore(root)
    index._check_pending("archive")
    verified = []
    missing = set()
    for _, bundle in bundles(root):
        if archive_id is not None and archive_id != bundle.manifest.archive_id:
            continue
        verified.append(bundle.manifest.archive_id)
        for path in set(bundle.manifest.dependencies) | {
            dep for item in bundle.manifest.items for dep in item.dependencies
        }:
            if path.startswith("raw/"):
                try:
                    dependency_path = Privacy.path(root, path)
                    present = io_path(dependency_path).is_file()
                except LocatorError:
                    present = False
                if not present:
                    missing.add(path)
    if archive_id and not verified:
        raise EngineError("archive_not_found")
    index._check_pending("archive")
    return {"ok": not missing, "bundle_count": len(verified), "archive_ids": verified,
            "missing_raw_dependencies": sorted(missing)}


def _raw_verify(root: Path) -> dict[str, Any]:
    expected = {doc.path: str(digest(doc.data)) for doc in documents(root, "raw")}
    index = IndexStore(root)
    index_path = index.path("raw")
    actual_index: dict[str, str] = {}
    if io_path(index_path).is_file():
        try:
            actual_index = index.raw_index_contents()
        except sqlite3.Error as exc:
            raise EngineError("index_unavailable") from exc
    missing_index = sorted(expected.keys() - actual_index.keys())
    extra_index = sorted(actual_index.keys() - expected.keys())
    changed_index = sorted(path for path in expected.keys() & actual_index.keys()
                           if expected[path] != actual_index[path])
    mirrors = []
    for name, state in raw_registry(root).items():
        actual = hashes(tree(root, name))
        baseline = state["baseline"]["files"]
        drift = sorted(path for path in actual.keys() | baseline.keys()
                       if actual.get(path) != baseline.get(path))
        mirrors.append({"target": name, "ok": not drift, "drift": drift})
    index_exists = io_path(index_path).is_file()
    ok = index_exists and not missing_index and not extra_index and not changed_index \
        and all(row["ok"] for row in mirrors)
    return {"ok": ok, "index_ok": index_exists and not missing_index and not extra_index and not changed_index,
            "missing_indexed_paths": missing_index, "extra_indexed_paths": extra_index,
            "changed_indexed_paths": changed_index, "mirrors": mirrors}


def _doctor() -> dict[str, Any]:
    try:
        version = metadata.version("llm-wiki-mcp")
    except metadata.PackageNotFoundError:
        version = "unknown"
    warning = None
    try:
        source_root = io_path(Path(__file__)).resolve().parents[2]
        project_file = source_root / "pyproject.toml"
        if io_path(project_file).is_file():
            project = tomllib.loads(io_path(project_file).read_text(encoding="utf-8"))
            source_version = project["project"]["version"]
            if not isinstance(source_version, str):
                raise ValueError("project version must be a string")
            if source_version != version:
                warning = {"source_version": source_version, "installed_version": version,
                           "message": "Editable package metadata differs from pyproject.toml; reinstall the local project metadata."}
    except (OSError, RuntimeError, IndexError, KeyError, TypeError, ValueError, tomllib.TOMLDecodeError):
        warning = {"message": "Source project version metadata could not be read."}
    return {"ok": True, "runtime": RUNTIME_PROVENANCE.to_public_dict(),
            "server_version": RUNTIME_PROVENANCE.server_version, "executable": sys.executable,
            "python_version": platform.python_version(), "capabilities": ["raw_sync", "spec_export", "verify"],
            "version_drift_warning": warning}


def _run(args: argparse.Namespace) -> dict[str, Any]:
    if args.command == "init":
        return _init(args)
    if args.command == "config":
        return _config(args)
    if args.command == "doctor":
        return _doctor()
    config = EngineConfig.load(args.vault) if args.root is None else None
    root = config.vault.root if config else _absolute(args.root)
    if not root.is_dir():
        raise EngineError("missing_vault_root")
    if args.command == "raw":
        return sync(Store(root), target=args.target, source=args.source, profile=args.profile,
                    restore=args.restore, adopt=args.adopt, apply=args.apply)
    if args.command == "spec":
        if args.mode == "sync" and not args.project or args.mode == "shared" and args.project is not None:
            raise EngineError("invalid_spec_request")
        return export_specs(root, mode=args.mode, project=args.project or "", target_path=args.target_path,
                            scope=args.scope, output_root=args.out)
    if args.command == "verify":
        index_result = _status(IndexStore(root), SCOPES)
        raw_result = _raw_verify(root)
        categories = config.vault.settings.layout.entity_categories if config else DEFAULT_ENTITY_CATEGORIES
        lint_result = lint_vault(root, entity_categories=categories)
        archive_result = _archive_verify(root)
        return {"ok": index_result["ok"] and raw_result["ok"] and archive_result["ok"]
                and lint_result.get("ok", False), "index": index_result, "raw": raw_result,
                "lint": lint_result, "archive": archive_result}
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
            try:
                output = external_output_path(args.out, (root,))
            except (LocatorError, OSError, RuntimeError, ValueError) as exc:
                raise EngineError("invalid_output_path") from exc
            try:
                output.parent.mkdir(parents=True, exist_ok=True)
                output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            except OSError as exc:
                raise EngineError("invalid_output_path") from exc
        return result
    if args.command == "index":
        scopes = SCOPES if args.scope == "all" else (cast(Scope, args.scope),)
        if args.action == "update" and args.if_stale:
            if args.scope != "active":
                raise EngineError("invalid_command")
            with index.snapshot("active") as conn:
                if index.fresh("active", conn, lambda: None):
                    return {"ok": True, "updated": False}
        if args.action != "status":
            index.rebuild(*scopes, force=args.action == "build")
        return _status(index, scopes)
    if args.command == "archive":
        if args.action == "verify":
            return _archive_verify(root, args.archive_id)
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
    output = result if args.command == "doctor" and result.get("ok") else Privacy.project_public_result(result)
    print(json.dumps(output, ensure_ascii=False, indent=2))
    return 0 if result.get("ok") else 2


if __name__ == "__main__":
    raise SystemExit(main())
