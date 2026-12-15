"""Own the Vault write lock, intent validation, durable publication and recovery."""
from __future__ import annotations

import json
import os
import re
import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import uuid4

import yaml

from app.public_contracts import emit_diagnostic
from common.entity_layout import DEFAULT_ENTITY_CATEGORIES, is_entity_category_slug
from common.privacy import Privacy, io_path
from common.privacy_policy import normalize_vault_relative
from engine import raw_sync
from engine.archive import plan_archive, plan_purge, plan_restore, read_bundle
from engine.files import PENDING, STAGED, STATE, EngineError, check_directory, digest, read, replace, scan, stage, vault_lock
from engine.index import SCOPES, IndexStore, Scope, documents, is_shared_script
from engine.markdown import parse, render
from engine.mutations import Batch, fact_key, prepare, source_list, spec_path
from engine.reorganize import plan_merge, plan_move
from engine.specs import plan_spec_page, plan_specs

PLAN_TTL = 900
REQUEST_TTL = 86_400
SPEC_ENTRIES = {"wiki_spec", "wiki_spec:sync", "wiki_spec:shared"}
ENTRIES = SPEC_ENTRIES | {"wiki_upsert", "archive_purge"}
_LIMIT = 128
_ID = re.compile(r"[0-9a-f]{32}")
_HASH = re.compile(r"[0-9a-f]{64}")
_PAGE_ID = re.compile(r"P-[0-9]+")


def _encode(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def _error(code: str, *, status: str = "failed") -> dict[str, Any]:
    return {"ok": False, "status": status, "code": code}


def _pending_error(
    record: dict[str, Any], exc: BaseException | None = None, *, stage: str = "commit_recovery",
) -> dict[str, Any]:
    code = getattr(exc, "code", None) if exc is not None else None
    if not isinstance(code, str) or not code:
        code = "projection_repair_required"
    result = {
        **_error(code, status="recovery_pending"),
        "operation_id": record["operation_id"],
        "projection_state": "pending",
        "affected_scopes": record["affected_scopes"],
    }
    if record["entry"] == "raw_sync":
        result.update(stage=stage, disk_may_be_written=True)
    return result


def _scopes(changes: dict[str, bytes | None]) -> list[str]:
    roots = {path.split("/", 1)[0] for path in changes}
    return [scope for root, scope in zip(("wiki", "raw", "archives"), SCOPES, strict=True) if root in roots]


def _normalized_ops(ops: list[dict[str, Any]] | None) -> list[dict[str, Any]] | None:
    if ops is None:
        return None
    result = []
    for op in ops:
        item = op.copy()
        if isinstance(item.get("path"), str):
            item["path"] = normalize_vault_relative(item["path"])
        if item.get("op") == "move_page" and isinstance(item.get("target_path"), str):
            item["target_path"] = normalize_vault_relative(item["target_path"])
        if item.get("op") == "merge_pages":
            if isinstance(item.get("from_pages"), list):
                item["from_pages"] = [value if isinstance(value, str) and _PAGE_ID.fullmatch(value)
                                      else normalize_vault_relative(value) for value in item["from_pages"]]
            if isinstance(item.get("expected_source_hashes"), dict):
                expected: dict[str, str] = {}
                for key, value in item["expected_source_hashes"].items():
                    normalized = key if _PAGE_ID.fullmatch(key) else normalize_vault_relative(key)
                    if normalized in expected and expected[normalized] != value:
                        raise EngineError("invalid_operation_fields")
                    expected[normalized] = value
                item["expected_source_hashes"] = expected
        for key in ("paths", "exclude_paths"):
            if isinstance(item.get(key), list):
                item[key] = [normalize_vault_relative(value) for value in item[key]]
        result.append(item)
    return result


def _unresolved_spec_references(batch: Batch) -> list[dict[str, str]]:
    unique = {(item["path"], item["target"]) for item in batch.unresolved_spec_references}
    return [{"path": path, "target": target} for path, target in sorted(unique)]


@dataclass
class Plan:
    deadline: float
    entry: str
    intent: str
    ops: list[dict[str, Any]]
    inputs: str
    batch: Batch


def _ignore_fault(_: str) -> None:
    pass


class Store:
    def __init__(
        self, root: str | Path, *, lock_timeout: float = 2.0, fault: Callable[[str], None] | None = None,
        entity_categories: tuple[str, ...] = DEFAULT_ENTITY_CATEGORIES,
    ) -> None:
        self.root = Path(root).resolve()
        self.lock_timeout = lock_timeout
        self.fault = fault or _ignore_fault
        self.entity_categories = entity_categories
        self.index = IndexStore(self.root, lock_timeout=lock_timeout)
        self._plans: dict[str, Plan] = {}

    def execute(
        self,
        ops: list[dict[str, Any]] | None = None,
        *,
        request_id: str | None = None,
        confirm_plan_id: str | None = None,
        entry: str = "wiki_upsert",
        preview: bool = False,
        discard: bool = False,
    ) -> dict[str, Any]:
        try:
            with vault_lock(self.root, self.lock_timeout):
                if entry not in ENTRIES:
                    raise EngineError("invalid_entry")
                if ops is not None and (
                    not isinstance(ops, list) or not 1 <= len(ops) <= 20
                    or any(not isinstance(item, dict) for item in ops) or len(_encode(ops)) > 2_000_000
                ):
                    raise EngineError("invalid_operations")
                ops = _normalized_ops(ops)
                pending = read(Privacy.path(self.root, PENDING))
                if pending is not None:
                    record = json.loads(pending)
                    self._validate_record(record)
                    if request_id is not None and digest(request_id.encode()) == record["request_id"]:
                        same_intent = digest(_encode([entry, ops])) == record["intent"]
                        same_plan = ops is None and confirm_plan_id is not None and confirm_plan_id == record["plan_id"]
                        if record["entry"] != entry or not (same_intent or same_plan):
                            return _error("request_id_conflict")
                        if self._facts_published(record):
                            return _pending_error(record)
                    return {**_error("recovery_pending", status="recovery_pending"),
                            "affected_scopes": record["affected_scopes"]}
                if discard:
                    plan = self._plans.get(confirm_plan_id or "")
                    if plan is None or plan.entry != entry or plan.deadline <= time.monotonic():
                        return _error("plan_unknown_or_expired")
                    del self._plans[confirm_plan_id or ""]
                    return {"ok": True, "status": "discarded"}
                return self._execute(ops, request_id, confirm_plan_id, entry, preview)
        except (ValueError, KeyError, TypeError, OSError, sqlite3.Error, yaml.YAMLError, RuntimeError) as exc:
            code = getattr(exc, "code", "write_failed")
            if not isinstance(exc, EngineError):
                emit_diagnostic("store.execute", code, exc, vault_root=self.root)
            return _error(code)

    def _execute(
        self, ops: list[dict[str, Any]] | None, request_id: str | None,
        confirm_plan_id: str | None, entry: str, preview: bool,
    ) -> dict[str, Any]:
        if confirm_plan_id is not None and not _ID.fullmatch(confirm_plan_id):
            return _error("plan_unknown_or_expired")
        plan = self._plans.get(confirm_plan_id) if confirm_plan_id is not None else None
        if ops is None and plan is not None:
            ops = plan.ops
        intent = str(digest(_encode([entry, ops])))
        if request_id is not None:
            if not isinstance(request_id, str) or not request_id.strip() or len(request_id) > 128:
                raise EngineError("invalid_request_id")
            key = str(digest(request_id.encode()))
            if replay := self._replay(key, intent, confirm_plan_id, entry, ops is None):
                return replay
        else:
            key = None
        if confirm_plan_id is not None:
            if plan is None or plan.deadline <= time.monotonic() or plan.entry != entry:
                return _error("plan_unknown_or_expired")
            self._plans.pop(confirm_plan_id, None)
            if plan.intent != intent:
                return _error("plan_intent_drift")
            if entry in SPEC_ENTRIES:
                current = self._prepare(plan.ops, entry)
                if (current.changes != plan.batch.changes or current.read_set != plan.batch.read_set
                        or current.skipped_placeholders != plan.batch.skipped_placeholders):
                    return _error("plan_base_mismatch")
            if plan.inputs != self._inputs(plan.batch, plan.ops):
                return _error("plan_base_mismatch")
            batch = plan.batch
        else:
            if ops is None:
                raise EngineError("invalid_operations")
            batch = self._prepare(ops, entry)
            self._validate_projection(batch)
            if batch.conflicts or preview or entry in SPEC_ENTRIES:
                now = time.monotonic()
                self._plans = {key: value for key, value in self._plans.items() if value.deadline > now}
                if len(self._plans) >= _LIMIT:
                    del self._plans[next(iter(self._plans))]
                identifier = uuid4().hex
                frozen_ops = json.loads(_encode(ops))
                self._plans[identifier] = Plan(now + PLAN_TTL, entry, intent, frozen_ops,
                                               self._inputs(batch, frozen_ops), batch)
                return {"ok": True, "status": "confirmation_required", "plan_id": identifier,
                        "conflicts": sorted(batch.conflicts), "results": batch.results,
                        **batch.details,
                        **({"unresolved_spec_references": _unresolved_spec_references(batch)}
                           if batch.unresolved_spec_references else {}),
                        **({"conflict_details": batch.conflict_details} if batch.conflict_details else {}),
                        "changes": sorted([
                            *({"path": path, "action": "delete" if data is None else
                              "update" if batch.read_set[path] is not None else "create"}
                              for path, data in batch.changes.items()),
                            *({"path": path, "action": "skip_placeholder"}
                              for path in batch.skipped_placeholders),
                        ], key=lambda item: item["path"])}
        self._verify_reads(batch)
        record = {
            "schema_version": 1, "operation_id": uuid4().hex, "request_id": key, "intent": intent,
            "plan_id": confirm_plan_id, "entry": entry, "created_at": time.time(),
            "results": batch.results, "affected_scopes": _scopes(batch.changes), "files": [],
            "link_suggestions": batch.link_suggestions,
            "conflict_details": batch.conflict_details,
            "unresolved_spec_references": _unresolved_spec_references(batch),
            "details": batch.details,
        }
        if not batch.changes:
            if key is not None:
                self._audit(record)
            return self._receipt(record)
        return self._publish(batch, record)

    def _prepare(self, ops: list[dict[str, Any]], entry: str) -> Batch:
        op = ops[0]
        kind = op.get("op")
        if entry == "archive_purge":
            if len(ops) != 1 or kind != "purge":
                raise EngineError("invalid_archive_request")
            changes, purge_inputs = plan_purge(self.root, op["archive_id"])
            return Batch(changes, {path: digest(data) for path, data in purge_inputs.items()}, ["committed"])
        if entry in SPEC_ENTRIES:
            if len(ops) != 1 or kind != "spec" or entry not in {"wiki_spec", f"wiki_spec:{op['mode']}"}:
                raise EngineError("invalid_spec_request")
            if not isinstance(op.get("skip_placeholders", False), bool):
                raise EngineError("invalid_spec_request")
            if op.get("target_path") is not None:
                if entry != "wiki_spec:shared" or op.get("source_root") is not None:
                    raise EngineError("invalid_spec_request")
                return plan_spec_page(
                    self.root, op["target_path"], op["content"],
                    preserve_unknown_frontmatter=op.get("preserve_unknown_frontmatter", True),
                    remove_frontmatter_keys=tuple(op.get("remove_frontmatter_keys", ())),
                )
            return plan_specs(
                self.root, Path(op["source_root"]).expanduser().absolute(),
                mode=op["mode"], project=op.get("project", ""), exclude_paths=tuple(op.get("exclude_paths", ())),
                skip_placeholders=op.get("skip_placeholders", False),
            )
        if kind in {"archive", "restore"} and len(ops) == 1:
            details = {}
            if kind == "archive":
                attachments = {path: data.encode() for path, data in op.get("attachments", {}).items()}
                changes, inputs = plan_archive(self.root, op["paths"], attachments, op.get("reason", "manual"))
            else:
                changes, inputs, missing, flagged = plan_restore(self.root, op["archive_id"])
                details = {"missing_raw_dependencies": missing, "flagged_review_pages": flagged}
            read_set: dict[str, bytes | None] = dict(inputs)
            for path in changes:
                read_set.setdefault(path, read(Privacy.path(self.root, path)))
            archived_raw = {path for path, data in changes.items() if path.startswith("raw/") and data is None}
            if archived_raw:
                for doc in documents(self.root, "active"):
                    if doc.path in changes:
                        continue
                    page = doc.page()
                    if source_list(page) & archived_raw:
                        read_set[doc.path] = doc.data
                        changes[doc.path] = render({**page.metadata, "review_required": True}, page.body)
            return Batch({path: data for path, data in changes.items() if data != read_set[path]},
                         {path: digest(data) for path, data in read_set.items()},
                         ["committed"], {"lifecycle_confirmation_required"}, details=details)
        if kind in {"move_page", "merge_pages"}:
            if len(ops) != 1:
                raise EngineError("invalid_operations")
            return plan_move(self.root, op) if kind == "move_page" else plan_merge(self.root, op)
        return prepare(self.root, ops, self.entity_categories)

    def _validate_projection(self, batch: Batch) -> None:
        scopes: tuple[tuple[Scope, str], ...] = (("active", "wiki/"), ("raw", "raw/"))
        for scope, prefix in scopes:
            if not any(path.startswith(prefix) for path in batch.changes):
                continue
            projected = {doc.path: doc.data for doc in documents(self.root, scope)}
            for path, data in batch.changes.items():
                if not path.startswith(prefix):
                    continue
                if data is None:
                    projected.pop(path, None)
                elif path.endswith((".md", ".txt", ".json", ".yaml", ".yml", ".csv")):
                    projected[path] = data
            page_ids = set()
            fact_ids = set()
            keys = set()
            for path, data in projected.items():
                if is_shared_script(path):
                    continue
                page = parse(
                    data.decode("utf-8-sig" if scope == "raw" else "utf-8"),
                    strict_frontmatter=scope != "raw",
                )
                if page.page_id is not None:
                    if page.page_id in page_ids:
                        raise EngineError("duplicate_id")
                    page_ids.add(page.page_id)
                for fact in page.facts:
                    if fact.short_id in fact_ids:
                        raise EngineError("duplicate_id")
                    fact_ids.add(fact.short_id)
                    if fact.status == "active":
                        key = fact_key(page, fact.data)
                        if key in keys:
                            raise EngineError("fact_value_conflict")
                        keys.add(key)

    def _inputs(self, batch: Batch, ops: list[dict[str, Any]]) -> str:
        current = {path: digest(read(Privacy.path(self.root, path))) for path in batch.read_set}
        for directory in ("wiki", "archives"):
            for path in scan(self.root, directory, "*"):
                if not path.name.startswith(".llm-wiki-"):
                    current[path.relative_to(self.root).as_posix()] = digest(read(path))
        source = {}
        if ops[0].get("op") == "spec" and ops[0].get("source_root") is not None:
            root = Path(ops[0]["source_root"]).expanduser().absolute()
            if not root.is_dir():
                raise EngineError("plan_base_mismatch")
            source = {path.relative_to(root).as_posix(): digest(read(path)) for path in scan(root, ".", "*")}
        return str(digest(_encode([current, source])))

    def _verify_reads(self, batch: Batch) -> None:
        for target, expected in batch.read_set.items():
            if digest(read(Privacy.path(self.root, target))) != expected:
                raise EngineError("expected_hash_mismatch")

    def _facts_published(self, record: dict[str, Any]) -> bool:
        return all(
            digest(read(Privacy.path(self.root, item["path"]))) == item["intended_hash"]
            for item in record["files"]
        )

    def _publish(self, batch: Batch, record: dict[str, Any], state: bytes | None = None,
                 recheck: Callable[[], None] | None = None) -> dict[str, Any]:
        pending = Privacy.path(self.root, PENDING)
        staged = []
        try:
            if state is not None:
                meta = record["sync"]
                path = raw_sync.state_path(self.root, meta["target"])
                temporary = stage(path, state, record["operation_id"])
                staged.append(temporary)
                meta.update(staged=temporary.relative_to(self.root).as_posix(), hash=digest(state))
            else:
                raw_sync.guard(self.root, list(batch.changes))
            for relative, data in batch.changes.items():
                target = Privacy.path(self.root, relative)
                staged_file = stage(target, data, record["operation_id"]) if data is not None else None
                if staged_file is not None:
                    staged.append(staged_file)
                base = batch.read_set[relative]
                record["files"].append({
                    "path": relative, "base_hash": base, "expected_absent": base is None,
                    "intended_hash": digest(data),
                    "staged": staged_file.relative_to(self.root).as_posix() if staged_file is not None else None,
                })
            self._verify_reads(batch)
            self.fault("before_manifest")
            if recheck:
                recheck()
            temporary = stage(pending, _encode(record), record["operation_id"])
            staged.append(temporary)
            replace(temporary, pending)
            return self._resume(record)
        except (OSError, sqlite3.Error, ValueError, RuntimeError, yaml.YAMLError) as exc:
            if io_path(pending).exists():
                if self._facts_published(record):
                    result = _pending_error(record, exc, stage="publish_recovery")
                    emit_diagnostic("store.publish", str(result["code"]), exc,
                                    operation_id=record["operation_id"], vault_root=self.root)
                    return result
                emit_diagnostic("store.publish", "recovery_pending", exc,
                                operation_id=record["operation_id"], vault_root=self.root)
                return _error("recovery_pending", status="recovery_pending")
            for path in staged:
                io_path(path).unlink(missing_ok=True)
            raise

    def recover(self) -> dict[str, Any]:
        try:
            with vault_lock(self.root, self.lock_timeout):
                pending = read(Privacy.path(self.root, PENDING))
                if pending is None:
                    for directory in ("wiki", "raw", "archives", STATE):
                        for orphan in scan(self.root, directory, ".llm-wiki-*.tmp"):
                            if STAGED.fullmatch(orphan.name):
                                io_path(orphan).unlink()
                    return {"ok": True, "status": "noop"}
                return self._resume(json.loads(pending))
        except OSError:
            return _error("recovery_pending", status="recovery_pending")
        except (ValueError, KeyError, TypeError, RuntimeError, yaml.YAMLError) as exc:
            code = getattr(exc, "code", "invalid_commit_manifest")
            return _error(code, status="failed" if code == "vault_busy" else "recovery_pending")

    def _resume(self, record: dict[str, Any]) -> dict[str, Any]:
        self._validate_record(record)
        sync = record["entry"] == "raw_sync"
        if sync:
            raw_sync.verify(self.root, record)
        else:
            raw_sync.guard(self.root, [item["path"] for item in record["files"]])
        remaining = []
        for item in record["files"]:
            path = Privacy.path(self.root, item["path"])
            actual = digest(read(path))
            if actual == item["intended_hash"]:
                continue
            if actual != item["base_hash"]:
                return _pending_error(
                    record, EngineError("recovery_hash_conflict"), stage="file_recovery"
                )
            temporary = Privacy.path(self.root, item["staged"]) if item["staged"] else None
            if temporary is not None and digest(read(temporary)) != item["intended_hash"]:
                return _pending_error(
                    record, EngineError("staged_hash_conflict"), stage="file_recovery"
                )
            remaining.append((item, path, temporary))
        manifests = [
            item["path"] for item in record["files"]
            if item["intended_hash"] is not None
            and item["path"].startswith("archives/bundles/") and item["path"].endswith("/manifest.yaml")
        ]
        verified = False
        for item, path, temporary in remaining:
            if digest(read(path)) != item["base_hash"]:
                return _error("recovery_hash_conflict", status="recovery_pending")
            if temporary is not None:
                replace(temporary, path)
            else:
                if not verified:
                    for manifest in manifests:
                        read_bundle(self.root, manifest)
                    verified = True
                io_path(path).unlink()
                check_directory(path.parent)
            self.fault("after_replace")
        stage_name = "index_projection"
        try:
            scopes = tuple(scope for scope in SCOPES if scope in record["affected_scopes"])
            self.index.publish(scopes, operation_id=record["operation_id"], fault=self.fault, force=sync)
            if sync:
                stage_name = "raw_projection_verification"
                staged, current, expected = raw_sync.verify(self.root, record, finished=True)
                if scopes:
                    self.index.verify_raw(expected, operation_id=record["operation_id"])
                stage_name = "baseline_publication"
                self.fault("before_baseline")
                stage_name = "backup_publication"
                raw_sync.publish_backup(self.root, record)
                if digest(read(current)) != record["sync"]["hash"]:
                    replace(staged, current)
                io_path(current.with_name("registered")).touch(exist_ok=True)
                raw_sync.cleanup_backups(self.root, record["sync"]["target"])
            stage_name = "audit"
            self.fault("before_audit")
            self._audit(record)
            self.fault("after_audit")
            pending = Privacy.path(self.root, PENDING)
            io_path(pending).unlink()
            check_directory(pending.parent)
        except (OSError, sqlite3.Error, ValueError, RuntimeError, yaml.YAMLError) as exc:
            result = _pending_error(record, exc, stage=stage_name)
            emit_diagnostic("store.resume", str(result["code"]), exc,
                            operation_id=record["operation_id"], vault_root=self.root)
            return result
        self.fault("before_return")
        return self._receipt(record)

    def _validate_record(self, record: dict[str, Any]) -> None:
        if (
            record.get("schema_version") != 1
            or not _ID.fullmatch(record["operation_id"]) or not isinstance(record["files"], list)
            or not _HASH.fullmatch(record["intent"])
            or record["request_id"] is not None and not _HASH.fullmatch(record["request_id"])
            or record["plan_id"] is not None and not _ID.fullmatch(record["plan_id"])
            or record["entry"] not in ENTRIES | {"raw_sync"}
            or not isinstance(record["created_at"], (int, float))
            or not isinstance(record["results"], list)
            or any(value not in {"noop", "noop_duplicate", "committed"} for value in record["results"])
            or not isinstance(record.get("link_suggestions", []), list)
            or len(record.get("link_suggestions", [])) > 5
            or any(not isinstance(path, str) or normalize_vault_relative(path) != path
                   or not path.startswith("wiki/") for path in record.get("link_suggestions", []))
            or not isinstance(record.get("conflict_details", []), list)
            or any(not self._valid_conflict_detail(detail) for detail in record.get("conflict_details", []))
            or not isinstance(record.get("unresolved_spec_references", []), list)
            or any(not self._valid_spec_reference(item)
                   for item in record.get("unresolved_spec_references", []))
            or not isinstance(record.get("details", {}), dict)
        ):
            raise EngineError("invalid_commit_manifest")
        if record["entry"] == "raw_sync":
            raw_sync.validate_record(self.root, record)
        seen = set()
        for item in record["files"]:
            path = Privacy.path(self.root, item["path"])
            physical = path.relative_to(self.root).as_posix()
            staged = item["staged"]
            if (
                physical != item["path"] or physical.casefold() in seen
                or not (physical.startswith(("wiki/", "raw/", "archives/bundles/"))
                        or record["entry"] == "archive_purge" and physical.startswith("archives/purged/"))
                or item["expected_absent"] is not (item["base_hash"] is None)
                or any(item[key] is not None and not _HASH.fullmatch(item[key]) for key in ("base_hash", "intended_hash"))
                or (staged is None) != (item["intended_hash"] is None)
            ):
                raise EngineError("invalid_commit_manifest")
            if staged is not None:
                temporary = Privacy.path(self.root, staged)
                match = STAGED.fullmatch(temporary.name)
                if temporary.parent != path.parent or match is None or match[1] != record["operation_id"]:
                    raise EngineError("invalid_commit_manifest")
            seen.add(physical.casefold())
        if record["affected_scopes"] != _scopes(dict.fromkeys(seen)):
            raise EngineError("invalid_commit_manifest")

    @staticmethod
    def _valid_conflict_detail(detail: Any) -> bool:
        if not isinstance(detail, dict):
            return False
        if detail.get("kind") == "shrink":
            allowed = {"kind", "path", "scope", "old_length", "new_length"}
            keys = set(detail)
            has_heading = "heading" in keys
            if detail.get("scope") == "section" and has_heading:
                keys = keys - {"heading"}
            return (keys == allowed
                    and isinstance(detail["path"], str)
                    and normalize_vault_relative(detail["path"]) == detail["path"]
                    and detail["path"].startswith("wiki/")
                    and detail["scope"] in {"body", "section"}
                    and (not has_heading or (isinstance(detail["heading"], str) and bool(detail["heading"].strip())))
                    and type(detail["old_length"]) is int and detail["old_length"] > 0
                    and type(detail["new_length"]) is int and detail["new_length"] >= 0)
        if detail.get("kind") == "duplicate":
            return (set(detail) == {"kind", "candidate_path", "jaccard"}
                    and isinstance(detail["candidate_path"], str)
                    and normalize_vault_relative(detail["candidate_path"]) == detail["candidate_path"]
                    and detail["candidate_path"].startswith("wiki/")
                    and type(detail["jaccard"]) in {int, float} and 0.8 <= detail["jaccard"] <= 1)
        if detail.get("kind") == "new_entity_category":
            return (set(detail) == {"kind", "category", "existing_categories"}
                    and is_entity_category_slug(detail["category"])
                    and isinstance(detail["existing_categories"], list)
                    and all(is_entity_category_slug(value) for value in detail["existing_categories"])
                    and detail["existing_categories"] == sorted(set(detail["existing_categories"])))
        if detail.get("kind") == "cross_subdir_duplicate":
            return (set(detail) == {"kind", "candidate_path", "matched_name"}
                    and isinstance(detail["candidate_path"], str)
                    and normalize_vault_relative(detail["candidate_path"]) == detail["candidate_path"]
                    and detail["candidate_path"].startswith("wiki/entities/")
                    and isinstance(detail["matched_name"], str) and bool(detail["matched_name"].strip()))
        return False

    @staticmethod
    def _valid_spec_reference(item: Any) -> bool:
        if isinstance(item, str):
            path = item
        elif isinstance(item, dict) and set(item) == {"path", "target"}:
            path = item["path"]
            if not isinstance(item["target"], str) or not item["target"].strip() or len(item["target"]) > 2048:
                return False
        else:
            return False
        return (isinstance(path, str) and normalize_vault_relative(path) == path
                and path.startswith("wiki/") and spec_path(path))

    @staticmethod
    def _receipt(record: dict[str, Any]) -> dict[str, Any]:
        scopes = record["affected_scopes"]
        return {"ok": True, "status": "committed" if scopes or record["entry"] == "raw_sync" else "noop",
                "operation_id": record["operation_id"], "projection_state": "fresh",
                "affected_scopes": scopes, "results": record["results"],
                **({"conflict_details": record["conflict_details"]} if record.get("conflict_details") else {}),
                **({"link_suggestions": record["link_suggestions"]} if record.get("link_suggestions") else {}),
                **({"unresolved_spec_references": record["unresolved_spec_references"]}
                   if record.get("unresolved_spec_references") else {}),
                **record.get("details", {})}

    def _audit_rows(self):
        content = read(Privacy.path(self.root, f"{STATE}/ops.jsonl")) or b""
        for line in content.splitlines(keepends=True):
            if not line.endswith(b"\n"):
                continue
            try:
                row = json.loads(line)
            except (ValueError, UnicodeError):
                continue
            if isinstance(row, dict):
                yield row

    def _audit(self, record: dict[str, Any]) -> None:
        if any(row.get("operation_id") == record["operation_id"] and row.get("stage") == "committed"
               for row in self._audit_rows()):
            return
        safe = {key: record[key] for key in (
            "operation_id", "request_id", "intent", "plan_id", "entry", "created_at", "results", "affected_scopes",
        )}
        if record.get("details"):
            safe["details"] = record["details"]
        if record.get("link_suggestions"):
            safe["link_suggestions"] = record["link_suggestions"]
        if record.get("conflict_details"):
            safe["conflict_details"] = record["conflict_details"]
        if record.get("unresolved_spec_references"):
            safe["unresolved_spec_references"] = record["unresolved_spec_references"]
        path = Privacy.path(self.root, f"{STATE}/ops.jsonl")
        io_path(path).touch(exist_ok=True)
        with io_path(path).open("r+b") as handle:
            data = handle.read()
            if data and not data.endswith(b"\n"):
                handle.seek(data.rfind(b"\n") + 1)
                handle.truncate()
            handle.seek(0, os.SEEK_END)
            handle.write(_encode({**safe, "stage": "committed"}) + b"\n")
            handle.flush()
            os.fsync(handle.fileno())
        check_directory(path.parent)

    def _replay(
        self, key: str, intent: str, plan_id: str | None, entry: str, missing_ops: bool,
    ) -> dict[str, Any] | None:
        for row in self._audit_rows():
            if row.get("request_id") != key or time.time() - row["created_at"] >= REQUEST_TTL:
                continue
            if row["intent"] == intent or missing_ops and plan_id and row["plan_id"] == plan_id and row["entry"] == entry:
                return self._receipt(row)
            return _error("request_id_conflict")
        return None
