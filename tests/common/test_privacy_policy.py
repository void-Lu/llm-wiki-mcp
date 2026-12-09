from __future__ import annotations

import os
from pathlib import Path

import pytest

from common.privacy_policy import (
    LocatorError,
    field_class,
    normalize_vault_relative,
    project_public_result,
    redact_storage_value,
)
from common.privacy import io_path


def test_field_taxonomy_keeps_locator_and_integrity_identity() -> None:
    assert field_class("title") == "display"
    assert field_class("sources") == "locator"
    assert field_class("unresolved_spec_references") == "locator"
    assert field_class("source_hash") == "integrity"
    assert field_class("absolute_path") == "internal"

    value = {
        "title": "Contact a@example.com",
        "sources": ["raw\\sources\\reference.txt"],
        "source_hash": "api_abc1234567890",
    }
    projected = redact_storage_value(value)

    assert projected == {
        "title": "Contact [REDACTED_EMAIL]",
        "sources": ["raw/sources/reference.txt"],
        "source_hash": "api_abc1234567890",
    }


def test_sensitive_or_absolute_locators_are_rejected_not_rewritten() -> None:
    with pytest.raises(LocatorError) as sensitive:
        normalize_vault_relative("raw/sources/token-api_abc1234567890.md")
    assert sensitive.value.code == "sensitive_locator"

    with pytest.raises(LocatorError) as absolute:
        normalize_vault_relative(r"C:\Users\alice\vault\page.md")
    assert absolute.value.code == "absolute_path_forbidden"


def test_english_slug_locators_are_preserved_and_credentials_are_rejected() -> None:
    slugs = (
        "wiki/sources/secret-key-samples/index.md",
        "wiki/sources/Secret-Key-Samples/index.md",
        "wiki/sources/api-introduction/index.md",
        "wiki/sources/api-records-catalog/index.md",
        "wiki/sources/token-based-authentication-connect/index.md",
        "wiki/sources/token-based-authentication-updates-developer-tools/index.md",
        "wiki/sources/api-documentation/index.md",
        "wiki/sources/secret-management-guide/index.md",
    )
    for path in slugs:
        assert normalize_vault_relative(path) == path
        assert project_public_result({"path": path})["path"] == path

    credentials = (
        "raw/sources/token-api_abc1234567890.md",
        "wiki/global/sk-abcdefghijklmno.md",
        "wiki/global/secret_abcdefghijk.md",
        "wiki/global/secret-a1b2c3d4e5f6.md",
        "wiki/global/token-AbCdEfGhIjKl.md",
        "wiki/global/my-sk-abcdefghijklmno.md",
        "wiki/global/prod-secret_abcdefghijk.md",
    )
    for path in credentials:
        with pytest.raises(LocatorError) as sensitive:
            normalize_vault_relative(path)
        assert sensitive.value.code == "sensitive_locator"


def test_vault_relative_rejects_colon_segments_even_without_sensitive_checks() -> None:
    with pytest.raises(LocatorError) as escaped:
        normalize_vault_relative("wiki/page:stream.md", check_sensitive=False)
    assert escaped.value.code == "path_escape"

    assert normalize_vault_relative("raw/sources/token-api_abc1234567890.md", check_sensitive=False) == "raw/sources/token-api_abc1234567890.md"


def test_public_projection_removes_internal_fields_and_preserves_integrity(tmp_path: Path) -> None:
    root = tmp_path / "vault"
    page = root / "wiki" / "concepts" / "page.md"
    payload = {
        "ok": True,
        "vault_root": str(root),
        "path": str(page),
        "title": "Call 13800138000",
        "source_hash": "api_abc1234567890",
        "config_path": str(tmp_path / "config.yaml"),
        "traceback": "secret traceback",
    }

    result = project_public_result(payload, logical_vault="primary", vault_root=root)

    assert result["ok"] is True
    assert result["vault"] == "primary"
    assert result["path"] == "wiki/concepts/page.md"
    assert result["path_scope"] == "vault_relative"
    assert result["source_hash"] == "api_abc1234567890"
    assert result["title"] == "Call [REDACTED_PHONE]"
    assert "absolute_path" not in result
    assert "vault_root" not in result
    assert "config_path" not in result
    assert "traceback" not in result
    assert "absolute_path_removed" in result["warnings"]

    leaked_vault = project_public_result({"ok": True, "vault": str(root)})
    assert str(root) not in str(leaked_vault)


def test_public_projection_preserves_structured_spec_reference_locators() -> None:
    payload = {"ok": True, "unresolved_spec_references": [
        {"path": "wiki/projects/demo/specs/ref.md", "target": "P-001"},
        {"path": "wiki/entities/shared-specs/ref.md", "target": "[[wiki/global/page|alias]]"},
        {"path": "wiki/projects/demo/specs/ref.md", "target": "../../../global/page.md"},
    ]}
    projected = project_public_result(payload)
    assert projected["unresolved_spec_references"] == payload["unresolved_spec_references"]
    assert projected["path_scope"] == "vault_relative"


def test_io_path_preserves_native_short_absolute_path(tmp_path: Path) -> None:
    path = tmp_path / "vault" / "wiki" / "page.md"
    assert path.is_absolute() and len(str(path)) < 240
    assert io_path(path) is path


@pytest.mark.skipif(os.name != "nt", reason="Windows path length uses UTF-16 code units")
def test_io_path_uses_windows_utf16_length_for_non_bmp_paths() -> None:
    path = Path("C:/v") / ("📦" * 100)
    assert len(str(path)) + 64 < 260
    assert io_path(path) != path
