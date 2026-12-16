"""Stable public MCP result and error contracts."""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import re
import sys
from pathlib import Path
from collections.abc import Iterable, Mapping
from typing import Any, TypeGuard
from uuid import uuid4

from common.privacy_policy import PrivacyPolicy, project_public_result as _project_public_result
from common.redaction import redact_sensitive_text
from common.vault_names import VAULT_PATH_ERROR, vault_path_error_message


_SAFE_CODE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_SAFE_ARGUMENT_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
_MAX_PUBLIC_UNKNOWN_ARGUMENTS = 10
_RAW_FALLBACK_SCOPE_MESSAGE = "raw_fallback=true is only valid when scope='active'"
_QUERY_TEXT_MESSAGE = "query entries must contain non-whitespace text"
_SAFE_VALIDATION_MESSAGES = frozenset({_RAW_FALLBACK_SCOPE_MESSAGE, _QUERY_TEXT_MESSAGE})
_ERROR_MESSAGES: dict[str, str] = {
    "ambiguous_content": "multiple content records match the request",
    "ambiguous_vault_selector": "vault selectors are ambiguous",
    "archive_ambiguous": "the archive identifier matches multiple bundles",
    "archive_not_found": "the requested archive bundle was not found",
    "archive_state_incompatible": "archive state is incompatible",
    "archive_state_unavailable": "archive state is unavailable",
    "invalid_config": "runtime configuration is invalid",
    "invalid_status_detail": "detail must be summary, indexes, generation, or archive",
    "verify_content_requires_indexes": "verify_content requires detail=indexes",
    "missing_default_vault": "no default vault is configured",
    "query_timeout": "query exceeded its execution limit",
    "query_cancelled": "query was cancelled",
    "query_capacity_exhausted": "query capacity is exhausted",
    "unknown_vault": "the requested vault is not configured",
    "vault_path_not_name": VAULT_PATH_ERROR,
    "validation_error": "the request is invalid",
    "internal_error": "the operation could not be completed",
    "invalid_action": "the requested action is invalid",
    "invalid_measurement": "the measurement mode is invalid",
    "invalid_archive_reason": "the archive reason is invalid",
    "invalid_expansion_terms": "the expansion terms are invalid",
    "invalid_filters": "the query filters are invalid",
    "invalid_content_ref": "the content reference is invalid",
    "invalid_scope": "the query scope is invalid",
    "invalid_top_k": "the query limit is invalid",
    "missing_question": "question is required",
    "missing_note_type": "note_type is required",
    "missing_project": "project is required",
    "missing_page_path": "page_path is required",
    "missing_vault_root": "vault_root is required",
    "path_escape": "the requested path is outside the allowed scope",
    "invalid_wiki_path": "the Wiki page path is invalid",
    "navigation_index_forbidden": "generated navigation indexes are managed separately",
    "invalid_path_component": "the path component is invalid",
    "empty_segment": "the path segment is required",
    "sensitive_locator": "the locator violates the privacy policy",
    "unsafe_locator": "the locator violates the privacy policy",
    "source_capsules_removed": "legacy source capsule fields are retired",
    "source_hashes_server_owned": "source hashes are server-owned",
    "source_required": "at least one source is required",
    "sources_required": "at least one source is required",
    "source_path_not_allowed": "the source path is outside the allowed raw scope",
    "source_path_escape": "the source path escapes the vault",
    "source_not_found": "the source file was not found",
    "source_not_file": "the source must be a regular file",
    "source_read_failed": "the source could not be read",
    "source_changed_during_read": "the source changed during reading",
    "source_changed": "the source changed before the page was committed",
    "target_changed": "the target changed after the preview was created",
    "source_tree_invalid": "the project spec directory is invalid",
    "target_tree_invalid": "the mirrored spec directory is invalid",
    "source_symlink": "the project spec tree contains a symlink",
    "target_symlink": "the mirrored spec tree contains a symlink",
    "source_file_invalid": "the project spec tree contains a non-Markdown file",
    "invalid_exclude_paths": "exclude_paths must contain safe project-relative directory prefixes",
    "exclude_paths_preview_only": "exclude_paths can only be supplied when previewing a mirror",
    "target_file_invalid": "the mirrored spec tree contains a non-Markdown file",
    "target_read_failed": "the mirrored spec could not be read",
    "plan_not_found": "the requested maintenance plan was not found",
    "plan_invalid": "the maintenance plan is invalid",
    "plan_write_failed": "the maintenance plan could not be saved",
    "invalid_plan_id": "the maintenance plan identifier is invalid",
    "missing_plan_id": "plan_id is required for this action",
    "invalid_operation": "the requested shared-spec operation is invalid",
    "shared_spec_path_required": "the page must be under shared-specs",
    "invalid_asset_kind": "asset_kind must be spec or script",
    "shared_script_path_required": "the script must be under shared-specs/<scope>/scripts/",
    "invalid_shared_script": "the shared-script payload is invalid",
    "shared_script_too_large": "the shared script exceeds the maximum allowed size",
    "page_not_found": "the requested shared-spec page was not found",
    "invalid_shared_spec": "the shared-spec fields are invalid",
    "invalid_applies_to": "the shared-spec applicability labels are invalid",
    "invalid_derived_from": "the shared-spec origins are invalid",
    "spec_write_failed": "the project spec mirror could not be written",
    "shared_spec_write_failed": "the shared-spec page could not be written",
    "atomic_write_failed": "the durable file write could not be completed",
    "plan_progress_persist_failed": "the maintenance plan could not record progress",
    "plan_discard_failed": "the maintenance plan could not be removed",
    "source_not_utf8": "the project spec is not UTF-8 without BOM",
    "target_not_utf8": "the mirrored spec is not UTF-8 without BOM",
    "source_write_failed": "the source snapshot could not be committed",
    "source_provenance_invalid": "source provenance could not be verified",
    "invalid_sources": "the sources value is invalid",
    "dependency_update_failed": "the dependency projection is stale",
    "expected_hash_required": "the current page hash is required",
    "expected_hash_mismatch": "the page changed before the update was committed",
    "update_plan_required": "a fresh update plan is required for this change",
    "plan_unknown": "the update plan is unknown",
    "plan_expired": "the update plan has expired",
    "plan_claimed": "the update plan has already been claimed",
    "plan_used": "the update plan has already been used",
    "plan_base_mismatch": "the update plan does not match the current page",
    "plan_intent_drift": "the update intent no longer matches the plan",
    "operation_conflict": "the page changed during the operation",
    "operation_not_found": "the page operation was not found",
    "operation_not_committed": "the page operation has not committed its page fact",
    "write_failed_precommit": "the page fact was not committed",
    "projection_repair_required": "the page was committed and projections need repair",
    "projection_stage_missing": "the configured projection stage is unavailable",
    "plan_consume_pending": "the page was committed and the update plan needs repair",
    "page_state_busy": "the page state store is busy",
    "page_state_incompatible": "the page state store is incompatible",
    "index_missing": "the requested catalog index is missing",
    "index_unavailable": "the requested catalog index is unavailable",
    "index_incompatible": "the requested catalog index is incompatible",
    "index_corrupt": "the requested catalog index cannot be read",
    "catalog_page_size_invalid": "the catalog page size is invalid",
    "catalog_cursor_invalid": "the catalog cursor is invalid",
    "catalog_cursor_stale": "the catalog cursor is stale",
    "content_ref_scope_mismatch": "the content reference is outside the requested scope",
    "content_not_found": "the requested content was not found",
    "content_hash_mismatch": "the content changed before it was read",
    "content_read_failed": "the requested content could not be read",
    "content_budget_exceeded": "the requested body budget exceeds the server limit",
    "content_budget_too_small": "the requested body budget is too small for the next character",
    "content_binary_body_unsupported": "binary asset bodies are not available",
    "archive_manifest_invalid": "the archive manifest is invalid",
    "archive_payload_missing": "an archive payload is missing",
    "archive_hash_mismatch": "an archive payload hash does not match",
    "provenance_migration_cas_mismatch": "the page changed after the provenance plan was created",
    "provenance_source_drift": "a raw source changed after the provenance plan was created",
    "provenance_migration_rolled_back": "the provenance migration was rolled back",
    "provenance_migration_rollback_failed": "the provenance migration needs manual recovery",
    "privacy_audit_cas_mismatch": "the page changed after the privacy plan was created",
    "privacy_locator_review_required": "locator changes require explicit administrative approval",
    "privacy_locator_rename_collision": "the privacy rename target already exists",
    "privacy_audit_rolled_back": "the privacy audit was rolled back",
    "privacy_audit_rollback_failed": "the privacy audit needs manual recovery",
    "archive_already_purged": "the archive bundle was already purged",
    "archive_not_restorable": "the archive bundle cannot be restored",
    "duplicate_id": "the request contains a duplicate identifier",
    "fact_not_found": "the requested fact was not found",
    "fact_value_conflict": "the fact conflicts with existing evidence",
    "immutable_bundle": "the archive bundle is immutable",
    "index_stale": "the catalog index is stale and must be rebuilt via llm-wiki-mcp index update (or Skill scripts/run_cli.py index update)",
    "invalid_archive_attachment": "the archive attachment is invalid",
    "invalid_archive_request": "the archive request is invalid",
    "invalid_archive_target": "the archive target is invalid",
    "invalid_bullet": "the bullet content is invalid",
    "invalid_commit_manifest": "the pending commit record is invalid",
    "invalid_entry": "the operation entry is invalid",
    "invalid_fact": "the fact fields are invalid",
    "invalid_operations": "the operation list is invalid",
    "merge_self_target": "a source page cannot also be the merge target",
    "invalid_page_path": "the page path is invalid",
    "invalid_path": "the path is invalid",
    "invalid_output_path": "the output path must be outside the Vault",
    "managed_raw_path": "the path belongs to a registered mirror",
    "invalid_mirror": "invalid mirror or recovery state",
    "incomplete_snapshot": "the source snapshot is incomplete",
    "mirror_path_collision": "conflicting mirror paths",
    "adoption_required": "existing files require explicit adoption",
    "mirror_drift": "mirror contents changed outside synchronization",
    "mirror_conflict": "resolve mirror ownership or references before synchronization",
    "raw_index_mismatch": "the Raw projection does not match disk",
    "invalid_raw_path": "the raw path is invalid",
    "invalid_import_job": "the import job identifier is invalid",
    "import_staging_not_found": "the import staging file was not found",
    "invalid_replaces_id": "the replacement identifier is invalid",
    "invalid_request_id": "the request identifier is invalid",
    "invalid_spec_encoding": "the project spec encoding is invalid",
    "invalid_spec_mode": "the spec mode is invalid",
    "invalid_spec_request": "the spec request is invalid",
    "locked_field_violation": "a locked page field cannot be changed",
    "plan_unknown_or_expired": "the plan is unknown, expired, or already used",
    "purge_active_reference": "the archive bundle is still referenced",
    "recovery_hash_conflict": "a file changed during commit recovery",
    "recovery_pending": "commit recovery must finish before this operation",
    "request_id_conflict": "the request identifier was used for a different operation",
    "restore_target_conflict": "a restore target conflicts with existing content",
    "section_not_unique": "the requested section is not unique",
    "source_removal": "an existing fact or source cannot be removed by this operation",
    "spec_script_too_large": "the shared spec script exceeds the size limit",
    "spec_source_missing": "the project spec source was not found",
    "staged_hash_conflict": "a staged commit file does not match the pending commit",
    "target_already_exists": "the target already exists",
    "vault_busy": "the vault is busy; retry the operation",
    "conflicting_arguments": "the request contains conflicting arguments",
    "invalid_offset": "the result offset is invalid",
    "invalid_operation_fields": "the operation fields are invalid",
    "invalid_tune_options": "the selected retrieval tuning options are invalid",
    "unknown_arguments": "the request contains unknown arguments",
    "unknown_tool": "the requested tool is not available",
    "absolute_path_forbidden": "absolute paths are not allowed",
    "baseline_incomparable": "the benchmark baseline is not comparable",
    "benchmark_failed": "the benchmark could not be completed",
    "invalid_repeats": "the benchmark repeat count is invalid",
    "invalid_vault_root": "the vault root is invalid",
    "non_deterministic_ranking": "the benchmark ranking was not deterministic",
    "purge_not_authorized": "archive purge is not authorized",
    "relevant_path_missing": "a relevant benchmark path is missing",
    "report_inside_vault": "the benchmark report cannot be inside the vault",
    "unexpected_tool_response": "a tool returned an unexpected response",
    "tune_recall_failed": "retrieval tuning could not complete a recall",
    "vault_root_mismatch": "the configured vault root does not match",
    "write_benchmark_index_failed": "the benchmark index could not be written",
    "unknown_config_field": "the runtime configuration contains an unknown field",
    "unsupported_config_schema": "the runtime configuration schema is unsupported",
    "missing_sources_config": "the sources configuration file is missing",
    "invalid_command": "the command is invalid",
}
_RETRYABLE_CODES = frozenset({
    "archive_state_unavailable", "index_unavailable", "query_timeout", "query_cancelled",
    "query_capacity_exhausted", "write_failed", "page_state_busy", "projection_repair_required",
    "plan_consume_pending", "catalog_cursor_stale", "content_hash_mismatch", "plan_discard_failed",
    "vault_busy", "index_stale", "expected_hash_mismatch",
})


def new_correlation_id() -> str:
    """Return a non-sensitive request identifier suitable for public errors."""

    return uuid4().hex


def _safe_code(value: object, fallback: str = "internal_error") -> str:
    text = str(value) if value is not None else fallback
    return text if _SAFE_CODE.fullmatch(text) else fallback


def _message_for(code: str) -> str:
    if code in _ERROR_MESSAGES:
        return _ERROR_MESSAGES[code]
    return _ERROR_MESSAGES["internal_error"]


@dataclass(frozen=True)
class PublicError:
    code: str
    message: str
    retryable: bool = False
    correlation_id: str = field(default_factory=new_correlation_id)

    def to_dict(self) -> dict[str, object]:
        return {
            "code": self.code,
            "message": self.message,
            "retryable": self.retryable,
            "correlation_id": self.correlation_id,
        }

    def to_payload(self) -> dict[str, object]:
        """Serialize as the existing flat MCP envelope plus the new fields."""

        return {"ok": False, **self.to_dict(), "error": self.message}

    @classmethod
    def from_exception(
        cls,
        exc: BaseException,
        *,
        fallback_code: str = "internal_error",
        correlation: str | None = None,
    ) -> "PublicError":
        code = _safe_code(getattr(exc, "code", None), fallback_code)
        if not getattr(exc, "code", None):
            code = fallback_code
        message = vault_path_error_message(getattr(exc, "logical_vault", None)) if code == "vault_path_not_name" else _message_for(code)
        return cls(code, message, code in _RETRYABLE_CODES, correlation or new_correlation_id())

    @classmethod
    def from_payload(cls, payload: Mapping[str, Any], *, fallback_code: str = "internal_error") -> "PublicError":
        code = _safe_code(payload.get("code"), fallback_code)
        correlation = payload.get("correlation_id")
        correlation_value = str(correlation) if isinstance(correlation, str) and correlation else new_correlation_id()
        message = payload.get("message")
        if _is_safe_validation_message(code, message) or (
            code == "invalid_operation_fields" and _is_safe_operation_fields_message(message)
        ):
            assert isinstance(message, str)
            return cls(code, message, code in _RETRYABLE_CODES, correlation_value)
        return cls(code, _message_for(code), code in _RETRYABLE_CODES, correlation_value)


@dataclass(frozen=True)
class PublicResult:
    """Small typed owner for the public result envelope.

    Domain dictionaries remain accepted at the MCP edge for compatibility;
    this class is the single place for adapters that need a typed success or
    failure result.
    """

    payload: Mapping[str, Any]

    @classmethod
    def success(cls, payload: Mapping[str, Any] | None = None, **fields: Any) -> "PublicResult":
        result = dict(payload or {})
        result.update(fields)
        result.setdefault("ok", True)
        return cls(result)

    @classmethod
    def failure(cls, error: PublicError | str, *, code: str = "internal_error", **fields: Any) -> "PublicResult":
        public_error = error if isinstance(error, PublicError) else PublicError(code, str(error))
        result = public_error.to_payload()
        result.update(fields)
        return cls(result)

    def to_dict(self) -> dict[str, Any]:
        return dict(self.payload)


def _safe_unknown_argument_message(message: str | None) -> bool:
    if not message or not message.startswith("unknown arguments: ") or any(char in message for char in "\\/\r\n"):
        return False
    names, separator, allowed = message.removeprefix("unknown arguments: ").partition("; allowed: ")
    safe = lambda name: name == "..." or (
        bool(_SAFE_ARGUMENT_NAME.fullmatch(name)) and redact_sensitive_text(name) == name
    )
    return bool(names) and all(safe(name) for name in names.split(", ")) and (
        not separator or bool(allowed) and all(safe(name) for name in allowed.split(", "))
    )


def _is_safe_validation_message(code: str, message: object) -> TypeGuard[str]:
    return code == "validation_error" and isinstance(message, str) and (
        message in _SAFE_VALIDATION_MESSAGES or _safe_unknown_argument_message(message)
    )


def _is_safe_operation_fields_message(message: object) -> TypeGuard[str]:
    if not isinstance(message, str) or not message.startswith("invalid operation fields for "):
        return False
    op, separator, fields = message.removeprefix("invalid operation fields for ").partition(": ")
    if not separator or not _SAFE_ARGUMENT_NAME.fullmatch(op) or redact_sensitive_text(op) != op:
        return False
    for group in fields.split("; "):
        label, separator, names = group.partition(": ")
        if not separator or label not in {"missing", "unknown", "invalid", "allowed"}:
            return False
        if not all(_SAFE_ARGUMENT_NAME.fullmatch(name) and redact_sensitive_text(name) == name
                   for name in names.split(", ")):
            return False
    return True


def public_error(
    code: str,
    *,
    message: str | None = None,
    correlation: str | None = None,
    logical_vault: str | None = None,
) -> dict[str, object]:
    normalized = _safe_code(code)
    error_message = _message_for(normalized)
    if _is_safe_validation_message(normalized, message):
        assert isinstance(message, str)
        error_message = message
    elif normalized == "vault_path_not_name":
        error_message = vault_path_error_message(logical_vault)
    error = PublicError(
        normalized,
        error_message,
        normalized in _RETRYABLE_CODES,
        correlation or new_correlation_id(),
    )
    return error.to_payload()


def raw_fallback_scope_error() -> dict[str, object]:
    """Return the fixed, path-free validation message for an invalid scope combination."""
    return public_error("validation_error", message=_RAW_FALLBACK_SCOPE_MESSAGE)


def empty_query_error() -> dict[str, object]:
    """Return the fixed, path-free validation message for blank query text."""
    return public_error("validation_error", message=_QUERY_TEXT_MESSAGE)


def unknown_arguments_error(
    unknown_keys: Iterable[object], allowed_keys: Iterable[object] = (),
) -> dict[str, object]:
    """Build a privacy-safe validation_error payload for unknown top-level argument names."""

    safe_names = sorted(
        {
            key
            for key in unknown_keys
            if isinstance(key, str)
            and _SAFE_ARGUMENT_NAME.fullmatch(key)
            and redact_sensitive_text(key) == key
        }
    )
    if not safe_names:
        return public_error("validation_error")

    reported = safe_names[:_MAX_PUBLIC_UNKNOWN_ARGUMENTS]
    suffix = ", ..." if len(safe_names) > _MAX_PUBLIC_UNKNOWN_ARGUMENTS else ""
    allowed = sorted({
        key for key in allowed_keys
        if isinstance(key, str) and _SAFE_ARGUMENT_NAME.fullmatch(key) and redact_sensitive_text(key) == key
    })
    hint = f"; allowed: {', '.join(allowed)}" if allowed else ""
    message = f"unknown arguments: {', '.join(reported)}{suffix}{hint}"
    payload = public_error("validation_error", message=message)
    payload["unknown_arguments"] = reported
    return payload


def invalid_operation_fields_error(
    op: str, *, allowed: Iterable[object], missing: Iterable[object] = (),
    unknown: Iterable[object] = (), invalid: Iterable[object] = (),
) -> dict[str, object]:
    payload = public_error("invalid_operation_fields")
    safe_op = isinstance(op, str) and bool(_SAFE_ARGUMENT_NAME.fullmatch(op)) and redact_sensitive_text(op) == op
    if safe_op:
        payload["op"] = op
    details = []
    for label, keys in (("missing", missing), ("unknown", unknown),
                        ("invalid", invalid), ("allowed", allowed)):
        names = sorted(key for key in keys if isinstance(key, str)
                       and _SAFE_ARGUMENT_NAME.fullmatch(key) and redact_sensitive_text(key) == key)
        if names:
            if label == "unknown":
                names = names[:_MAX_PUBLIC_UNKNOWN_ARGUMENTS]
            payload[f"{label}_fields"] = names
            details.append(f"{label}: {', '.join(names)}")
    if details and safe_op:
        message = f"invalid operation fields for {op}: " + "; ".join(details)
        payload.update(message=message, error=message)
    return payload


def conflicting_arguments_error(names: Iterable[object]) -> dict[str, object]:
    """Build a privacy-safe validation_error for conflicting alias values.

    Only argument names are reported. Values are never included, and the public
    message stays on the catalog text because tool-result projection rewrites
    known error-code messages.
    """

    safe_names = sorted(
        {
            key
            for key in names
            if isinstance(key, str)
            and _SAFE_ARGUMENT_NAME.fullmatch(key)
            and redact_sensitive_text(key) == key
        }
    )
    payload = public_error("conflicting_arguments")
    if safe_names:
        payload["conflicting_arguments"] = safe_names[:_MAX_PUBLIC_UNKNOWN_ARGUMENTS]
    return payload


def public_error_from_exception(exc: BaseException, *, fallback_code: str = "internal_error") -> dict[str, object]:
    return PublicError.from_exception(exc, fallback_code=fallback_code).to_payload()


def project_public_result(
    payload: Mapping[str, Any],
    *,
    logical_vault: str | None = None,
    vault_root: str | Path | None = None,
    policy: PrivacyPolicy | None = None,
) -> dict[str, Any]:
    return _project_public_result(payload, logical_vault=logical_vault, vault_root=vault_root, policy=policy)


def emit_diagnostic(
    stage: str,
    code: str,
    exc: BaseException,
    *,
    correlation_id: str | None = None,
    operation_id: str | None = None,
    path: str | None = None,
    vault_root: str | Path | None = None,
) -> None:
    """Write one privacy-projected JSON diagnostic line to stderr without raw exception text."""
    record: dict[str, Any] = {
        "event": "diagnostic",
        "stage": stage,
        "code": _safe_code(code),
        "exception_type": type(exc).__name__,
    }
    if correlation_id:
        record["correlation_id"] = correlation_id
    if operation_id:
        record["operation_id"] = operation_id
    if path:
        record["path"] = path
    safe = _project_public_result(record, vault_root=vault_root)
    try:
        sys.stderr.write(json.dumps(safe, ensure_ascii=False, separators=(",", ":")) + "\n")
        sys.stderr.flush()
    except OSError:
        pass


__all__ = [
    "PublicError",
    "PublicResult",
    "emit_diagnostic",
    "new_correlation_id",
    "project_public_result",
    "public_error",
    "public_error_from_exception",
    "unknown_arguments_error",
    "invalid_operation_fields_error",
    "conflicting_arguments_error",
]
