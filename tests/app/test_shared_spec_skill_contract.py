from __future__ import annotations

from pathlib import Path

import pytest
from runtime.runtime_config import ConfigRegistry, write_global_config
import app.server as server


def test_shared_spec_skill_matches_service_contract(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    contract = Path("skills/shared-spec-vault/references/sync-contract.md").read_text(
        encoding="utf-8"
    )
    assert "空列表 fail-closed，返回 `source_required`" in contract
    assert "脚本请求省略 `title`、`applies_to`、`conditions` 和 `sources`" in contract
    assert "不含 BOM 或 NUL（`\\x00`）" in contract and "最多 200,000 字节" in contract

    vault = tmp_path / "vault"
    vault.mkdir()
    config_path = tmp_path / "config" / "config.yaml"
    write_global_config(config_path, vault_name="test", vault_root=vault)
    monkeypatch.setattr(server, "CONFIG_REGISTRY", ConfigRegistry.from_file(config_path))
    origin = vault / "wiki/projects/demo/specs/example.md"
    origin.parent.mkdir(parents=True)
    origin.write_text("# Example\n", encoding="utf-8")

    spec_result = server.wiki_manage_shared_spec(
        operation="upsert",
        page_path="wiki/entities/shared-specs/general/specs/common/example.md",
        title="Example",
        body="Example spec.",
        sources=[],
        derived_from=[{"project": "demo", "path": "wiki/projects/demo/specs/example.md", "rule": "Example"}],
    )
    assert spec_result["code"] == "source_required"

    script_path = "wiki/entities/shared-specs/general/scripts/example.py"
    for body, code in (
        ("\ufeffprint('bom')", "invalid_shared_script"),
        ("print('nul')\x00", "invalid_shared_script"),
        ("x" * 200_001, "shared_script_too_large"),
    ):
        result = server.wiki_manage_shared_spec(
            operation="upsert", page_path=script_path, asset_kind="script", body=body
        )
        assert result["code"] == code

    omitted_script_fields = server.wiki_manage_shared_spec(
        operation="upsert",
        page_path=script_path,
        asset_kind="script",
        body="print('valid')\n",
    )
    assert omitted_script_fields["ok"] is True, omitted_script_fields


@pytest.mark.parametrize(
    "fields",
    [
        {"title": "Unexpected title"},
        {"applies_to": {"record": ["invoice"]}},
        {"conditions": "unexpected condition"},
        {"sources": ["raw/sources/source.txt"]},
    ],
)
def test_shared_script_rejects_spec_only_fields(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, fields: dict[str, object]
) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    config_path = tmp_path / "config" / "config.yaml"
    write_global_config(config_path, vault_name="test", vault_root=vault)
    monkeypatch.setattr(server, "CONFIG_REGISTRY", ConfigRegistry.from_file(config_path))

    result = server.wiki_manage_shared_spec(
        operation="upsert",
        page_path="wiki/entities/shared-specs/general/scripts/example.py",
        asset_kind="script",
        body="print('valid')\n",
        **fields,
    )

    assert result["code"] == "invalid_shared_script"
