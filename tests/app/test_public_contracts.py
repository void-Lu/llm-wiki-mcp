from __future__ import annotations

import ast
from pathlib import Path

import pytest

from app.public_contracts import (
    PublicError,
    _ERROR_MESSAGES,
    _RETRYABLE_CODES,
    emit_diagnostic,
    project_public_result,
    public_error,
    public_error_from_exception,
    raw_fallback_scope_error,
    conflicting_arguments_error,
    invalid_operation_fields_error,
    empty_query_error,
    unknown_arguments_error,
)


_PUBLIC_ERRORS = {"EngineError", "ArchiveError", "LocatorError", "RuntimeConfigError", "VectorProviderError"}


def _known_engine_error_passthrough(node: ast.IfExp) -> bool:
    test = node.test
    return (
        isinstance(test, ast.Call)
        and isinstance(test.func, ast.Name) and test.func.id == "isinstance"
        and len(test.args) == 2
        and isinstance(test.args[0], ast.Name) and test.args[0].id == "cause"
        and isinstance(test.args[1], ast.Name) and test.args[1].id == "EngineError"
        and isinstance(node.body, ast.Attribute) and node.body.attr == "code"
        and isinstance(node.body.value, ast.Name) and node.body.value.id == "cause"
        and isinstance(node.orelse, ast.Constant) and isinstance(node.orelse.value, str)
    )


def _literal_codes(node: ast.expr) -> set[str]:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return {node.value}
    if isinstance(node, ast.IfExp):
        if _known_engine_error_passthrough(node):
            return _literal_codes(node.orelse)
        return _literal_codes(node.body) | _literal_codes(node.orelse)
    raise AssertionError(f"unsupported non-literal error code: {ast.dump(node)}")


def _runtime_config_default_code(src_root: Path) -> str:
    source = src_root / "runtime" / "runtime_config.py"
    tree = ast.parse(source.read_text(encoding="utf-8"), filename=str(source))
    config_error = next(
        node for node in tree.body
        if isinstance(node, ast.ClassDef) and node.name == "RuntimeConfigError"
    )
    constructor = next(node for node in config_error.body if isinstance(node, ast.FunctionDef) and node.name == "__init__")
    code_index = next(i for i, arg in enumerate(constructor.args.kwonlyargs) if arg.arg == "code")
    default = constructor.args.kw_defaults[code_index]
    assert isinstance(default, ast.Constant) and isinstance(default.value, str)
    return default.value


def _public_exception_codes() -> set[str]:
    codes = set()
    src_root = Path(__file__).parents[2] / "src"
    runtime_default = _runtime_config_default_code(src_root)
    codes.add(runtime_default)
    for source in src_root.rglob("*.py"):
        tree = ast.parse(source.read_text(encoding="utf-8"), filename=str(source))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Name):
                continue
            if node.func.id == "public_error" and node.args:
                code = node.args[0]
                if isinstance(code, ast.Constant) and isinstance(code.value, str):
                    codes.add(code.value)
                elif (isinstance(code, ast.Call) and isinstance(code.func, ast.Name)
                      and code.func.id == "getattr" and len(code.args) >= 3):
                    codes.update(_literal_codes(code.args[2]))
                continue
            if node.func.id not in _PUBLIC_ERRORS:
                continue
            code_keyword = next((kw.value for kw in node.keywords if kw.arg == "code"), None)
            if code_keyword is not None:
                codes.update(_literal_codes(code_keyword))
            elif node.func.id == "RuntimeConfigError":
                codes.add(runtime_default)
            else:
                assert node.args, f"missing error code at {source}:{node.lineno}"
                codes.update(_literal_codes(node.args[0]))
    return codes


def test_public_exception_codes_have_safe_canonical_contracts() -> None:
    codes = _public_exception_codes()
    assert codes <= _ERROR_MESSAGES.keys(), codes - _ERROR_MESSAGES.keys()
    for code in codes:
        payload = public_error(code, message="C:/private/vault/secret.md", correlation="corr-fixed")
        assert payload["code"] == code
        assert payload["message"] == _ERROR_MESSAGES[code]
        assert payload["error"] == _ERROR_MESSAGES[code]
        assert payload["retryable"] is (code in _RETRYABLE_CODES)
        assert payload["correlation_id"] == "corr-fixed"
        assert "private" not in str(payload)


def test_error_code_scan_rejects_dynamic_conditional_branch() -> None:
    expression = ast.parse('"known" if enabled else dynamic_code', mode="eval").body

    with pytest.raises(AssertionError, match="unsupported non-literal error code"):
        _literal_codes(expression)


def test_engine_error_retry_policy_marks_transient_state_and_hash_conflicts_retryable() -> None:
    assert public_error("vault_busy")["retryable"] is True
    assert public_error("index_stale")["retryable"] is True
    assert public_error("expected_hash_mismatch")["retryable"] is True
    stale = public_error("index_stale")
    assert "llm-wiki-mcp index update" in stale["message"]
    assert "C:\\" not in stale["message"]
    invalid_scope = raw_fallback_scope_error()
    assert invalid_scope["code"] == "validation_error"
    assert invalid_scope["message"] == "raw_fallback=true is only valid when scope='active'"
    blank_query = empty_query_error()
    assert blank_query["code"] == "validation_error"
    assert blank_query["message"] == "query entries must contain non-whitespace text"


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


def test_public_error_from_exception_uses_only_safe_vault_hints() -> None:
    from runtime.runtime_config import RuntimeConfigError

    safe = RuntimeConfigError("path supplied", code="vault_path_not_name", logical_vault="primary")
    sensitive = RuntimeConfigError("path supplied", code="vault_path_not_name", logical_vault="sk-1234567890ab")

    safe_message = PublicError.from_exception(safe).message
    sensitive_message = PublicError.from_exception(sensitive).message

    assert "primary" in safe_message
    assert "logical name only" in sensitive_message
    assert "sk-1234567890ab" not in sensitive_message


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


def test_unknown_arguments_error_includes_only_safe_allowed_names() -> None:
    result = unknown_arguments_error(["bad_option", "C:\\private"], ["query", "max_bytes"])

    assert result["message"] == "unknown arguments: bad_option; allowed: max_bytes, query"
    assert result["error"] == result["message"]
    assert "private" not in str(result)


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
    assert result["code"] == "conflicting_arguments"
    assert result["message"] == "the request contains conflicting arguments"
    assert result["error"] == result["message"]
    assert result["conflicting_arguments"] == ["body_cursor", "cursor"]
    assert "alice" not in str(result)


def test_invalid_operation_fields_error_filters_untrusted_names() -> None:
    result = invalid_operation_fields_error(
        "upsert_page\nsecret", allowed={"content", 7}, unknown={"extra", 9},
    )

    assert result["code"] == "invalid_operation_fields"
    assert "op" not in result
    assert result["allowed_fields"] == ["content"]
    assert result["unknown_fields"] == ["extra"]


def test_public_error_rejects_carriage_return_in_custom_message() -> None:
    result = public_error("validation_error", message="bad\rmessage")

    assert result["code"] == "validation_error"
    assert result["message"] == "the request is invalid"
    assert result["error"] == "the request is invalid"


def test_emit_diagnostic_writes_privacy_safe_stderr_line(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    import json

    emit_diagnostic(
        "store.resume",
        "projection_repair_required",
        RuntimeError(f"failed reading {tmp_path}/secret/token=abc1234567890"),
        correlation_id="corr-123",
        operation_id="a" * 32,
        path=str(tmp_path / "wiki/global/note.md"),
        vault_root=tmp_path,
    )
    captured = capsys.readouterr()
    assert not captured.out
    record = json.loads(captured.err.strip())
    assert record["event"] == "diagnostic"
    assert record["stage"] == "store.resume"
    assert record["code"] == "projection_repair_required"
    assert record["exception_type"] == "RuntimeError"
    assert record["correlation_id"] == "corr-123"
    assert record["operation_id"] == "a" * 32
    assert record["path"] == "wiki/global/note.md"
    assert "abc1234567890" not in captured.err
    assert str(tmp_path) not in captured.err
