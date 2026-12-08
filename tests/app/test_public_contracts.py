from __future__ import annotations

from app.public_contracts import (
    PublicError,
    _ERROR_MESSAGES,
    _RETRYABLE_CODES,
    project_public_result,
    public_error,
    public_error_from_exception,
    conflicting_arguments_error,
    unknown_arguments_error,
)


ENGINE_ARCHIVE_CODES = {
    "ambiguous_content", "archive_already_purged", "archive_ambiguous", "archive_hash_mismatch",
    "archive_manifest_invalid", "archive_not_found",
    "archive_not_restorable", "archive_payload_missing", "content_binary_body_unsupported",
    "content_hash_mismatch",
    "content_not_found", "duplicate_id", "expected_hash_mismatch", "fact_not_found",
    "fact_value_conflict", "immutable_bundle", "index_incompatible", "index_missing",
    "index_stale", "index_unavailable", "invalid_archive_attachment", "invalid_archive_request",
    "invalid_archive_target", "invalid_bullet", "invalid_commit_manifest", "invalid_embedding",
    "invalid_entry", "invalid_fact", "invalid_operation", "invalid_operations", "invalid_page_path",
    "invalid_path", "invalid_raw_path", "invalid_replaces_id", "invalid_request_id", "invalid_scope",
    "invalid_sources", "invalid_spec_encoding", "invalid_spec_mode", "invalid_spec_request",
    "locked_field_violation", "model_missing", "path_escape", "plan_base_mismatch",
    "plan_intent_drift", "plan_unknown_or_expired", "purge_active_reference", "query_cancelled",
    "query_capacity_exhausted",
    "query_timeout", "recovery_hash_conflict", "recovery_pending", "request_id_conflict",
    "restore_target_conflict", "section_not_unique", "source_changed_during_read", "source_not_found",
    "source_removal", "spec_script_too_large", "spec_source_missing", "staged_hash_conflict",
    "target_already_exists", "vault_busy",
    "conflicting_arguments", "invalid_offset", "invalid_operation_fields", "unknown_arguments", "unknown_tool",
}


def test_engine_and_archive_error_codes_have_safe_canonical_contracts() -> None:
    assert ENGINE_ARCHIVE_CODES <= _ERROR_MESSAGES.keys()
    for code in ENGINE_ARCHIVE_CODES:
        payload = public_error(code, message="C:/private/vault/secret.md", correlation="corr-fixed")
        assert payload["code"] == code
        assert payload["message"] == _ERROR_MESSAGES[code]
        assert payload["error"] == _ERROR_MESSAGES[code]
        assert payload["retryable"] is (code in _RETRYABLE_CODES)
        assert payload["correlation_id"] == "corr-fixed"
        assert "private" not in str(payload)


def test_engine_error_retry_policy_marks_transient_state_and_hash_conflicts_retryable() -> None:
    assert public_error("vault_busy")["retryable"] is True
    assert public_error("index_stale")["retryable"] is True
    assert public_error("expected_hash_mismatch")["retryable"] is True


def test_unknown_exception_maps_to_stable_safe_error() -> None:
    result = public_error_from_exception(RuntimeError("C:\\Users\\alice\\vault\\secret.md"))

    assert result["ok"] is False
    assert result["code"] == "internal_error"
    assert result["message"] == "the operation could not be completed"
    assert result["error"] == result["message"]
    assert "alice" not in str(result)
    assert isinstance(result["correlation_id"], str)


def test_unrecognized_error_code_uses_safe_fallback_message() -> None:
    result = public_error("future_domain_error", message="C:/private/vault/secret.md")

    assert result["code"] == "future_domain_error"
    assert result["message"] == "the operation could not be completed"
    assert result["error"] == result["message"]
    assert result["retryable"] is False
    assert "private" not in str(result)
    assert isinstance(result["correlation_id"], str)


def test_public_error_round_trip_keeps_correlation_id() -> None:
    original = PublicError("invalid_scope", "ignored", correlation_id="corr-123")
    payload = original.to_payload()

    restored = PublicError.from_payload(payload)

    assert restored.code == "invalid_scope"
    assert restored.correlation_id == "corr-123"
    assert restored.message == "the query scope is invalid"


def test_public_result_projection_is_the_single_safe_boundary() -> None:
    result = project_public_result(
        {
            "ok": True,
            "path": "wiki/concepts/example.md",
            "absolute_path": "C:/Users/alice/vault/wiki/concepts/example.md",
            "content_hash": "api_abc1234567890",
            "error": "C:/Users/alice/vault",
        },
        logical_vault="primary",
    )

    assert result["path"] == "wiki/concepts/example.md"
    assert result["content_hash"] == "api_abc1234567890"
    assert "absolute_path" not in result
    assert result["error"] == "The operation could not be completed."


def test_unknown_arguments_error_reports_sorted_safe_names_and_drops_malformed_keys() -> None:
    result = unknown_arguments_error(
        [
            "query",
            "pathPrefix",
            "path_prefix",
            "path_prefix",
            "C:\\Users\\alice\\secret",
            "../etc/passwd",
            "bad\nkey",
            "bad\rkey",
            "a" * 65,
            "has space",
            "1starts_digit",
            "api_key_1234567890",
            "secret_abcdefghijk",
            123,
        ]
    )

    assert result["ok"] is False
    assert result["code"] == "validation_error"
    assert result["retryable"] is False
    assert result["unknown_arguments"] == ["pathPrefix", "path_prefix", "query"]
    assert result["message"] == "unknown arguments: pathPrefix, path_prefix, query"
    assert result["error"] == result["message"]
    assert isinstance(result["correlation_id"], str)
    serialized = str(result)
    for forbidden in (
        "alice",
        "passwd",
        "bad",
        "a" * 65,
        "has space",
        "1starts_digit",
        "api_key_1234567890",
        "secret_abcdefghijk",
        "REDACTED_SECRET",
    ):
        assert forbidden not in serialized


def test_unknown_arguments_error_falls_back_when_no_key_is_safe() -> None:
    result = unknown_arguments_error(
        ["C:\\secret\\path", "../escape", "line1\nline2", "x" * 100, "api_key_1234567890"]
    )

    assert result["ok"] is False
    assert result["code"] == "validation_error"
    assert result["retryable"] is False
    assert result["message"] == "the request is invalid"
    assert result["error"] == "the request is invalid"
    assert "unknown_arguments" not in result
    assert "secret" not in str(result)
    assert "api_key" not in str(result)


def test_unknown_arguments_error_caps_reported_key_count() -> None:
    keys = [f"arg_{i:02d}" for i in range(15)]
    result = unknown_arguments_error(keys)

    expected_names = [f"arg_{i:02d}" for i in range(10)]
    assert result["unknown_arguments"] == expected_names
    assert result["message"] == f"unknown arguments: {', '.join(expected_names)}, ..."
    assert result["error"] == result["message"]


def test_conflicting_arguments_error_reports_sorted_safe_names() -> None:
    result = conflicting_arguments_error(["body_cursor", "cursor", "body_cursor", 123, "C:\\Users\\alice"])

    assert result["ok"] is False
    assert result["code"] == "validation_error"
    assert result["message"] == "the request is invalid"
    assert result["error"] == result["message"]
    assert result["conflicting_arguments"] == ["body_cursor", "cursor"]
    assert "alice" not in str(result)


def test_public_error_rejects_carriage_return_in_custom_message() -> None:
    result = public_error("validation_error", message="bad\rmessage")

    assert result["code"] == "validation_error"
    assert result["message"] == "the request is invalid"
    assert result["error"] == "the request is invalid"
