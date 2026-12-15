from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml

from runtime.runtime_config import (
    ConfigRegistry,
    DEFAULT_ENTITY_CATEGORIES,
    QualityGateSettings,
    RuntimeConfigError,
    rename_global_config_vault,
    write_global_config,
)
from runtime.platform_paths import global_config_path


def _make_vault(path: Path) -> Path:
    (path / "rag").mkdir(parents=True)
    (path / "rag" / "sources.yaml").write_text(
        "\n".join(
            [
                "schema_version: 2",
                "workspace_root: .",
                "sources:",
                "  - source_name: obsidian",
                "    source_kind: note",
                "    root: .",
                "    include: [knowledge]",
                "    exclude: [.git, .obsidian]",
                "    file_types: [md]",
                "    parser: markdown_frontmatter_h2",
                "    collection: netsuite_knowledge",
                "    authority: curated_note_source",
            ]
        ),
        encoding="utf-8",
    )
    return path


def test_registry_rejects_filesystem_path_in_vault_argument(tmp_path: Path) -> None:
    vault = tmp_path / "registered-vault"
    config_path = tmp_path / "config.yaml"
    write_global_config(config_path, vault_name="primary", vault_root=vault)
    registry = ConfigRegistry.from_file(config_path)

    with pytest.raises(RuntimeConfigError) as exc_info:
        registry.resolve_vault(str(vault))

    assert exc_info.value.code == "vault_path_not_name"
    assert "logical name only" in str(exc_info.value)
    assert "primary" in str(exc_info.value)
    assert str(vault) not in str(exc_info.value)

    assert registry.resolve_vault("").name == "primary"
    assert registry.resolve_vault("   ").name == "primary"

    with pytest.raises(RuntimeConfigError) as exc_info:
        registry.resolve_vault(r"Z:\unregistered-vault")
    assert exc_info.value.code == "vault_path_not_name"
    assert "omit it" in str(exc_info.value)
    assert r"Z:\unregistered-vault" not in str(exc_info.value)


def test_layout_entity_categories_default_validate_and_show(tmp_path: Path) -> None:
    config_path = tmp_path / "config.yaml"
    write_global_config(config_path, vault_name="primary", vault_root=tmp_path / "vault")
    registry = ConfigRegistry.from_file(config_path)
    resolved = registry.resolve_vault()
    assert resolved.settings.layout.entity_categories == DEFAULT_ENTITY_CATEGORIES
    assert registry.public_status(resolved)["layout"] == {"entity_categories": list(DEFAULT_ENTITY_CATEGORIES)}

    raw = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    raw["vaults"]["primary"]["layout"] = {"entity_categories": ["devices", "shared-specs"]}
    config_path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    registry = ConfigRegistry.from_file(config_path)
    assert registry.resolve_vault().settings.layout.entity_categories == ("devices", "shared-specs")

    raw["vaults"]["primary"]["layout"]["entity_categories"] = ["../outside"]
    config_path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    with pytest.raises(RuntimeConfigError) as exc_info:
        ConfigRegistry.from_file(config_path)
    assert exc_info.value.code == "invalid_config"


def test_registry_resolves_short_path_vault_values(tmp_path: Path) -> None:
    for value, root in ((".", Path.cwd()), ("..", Path.cwd().parent), ("~", Path.home())):
        config_path = tmp_path / value.replace(".", "dot") / "config.yaml"
        write_global_config(config_path, vault_name="location", vault_root=root)
        registry = ConfigRegistry.from_file(config_path)

        with pytest.raises(RuntimeConfigError) as exc_info:
            registry.resolve_vault(value)

        assert exc_info.value.code == "vault_path_not_name"
        assert exc_info.value.logical_vault == "location"


def test_registry_continues_after_unresolvable_registered_root(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    config_path = tmp_path / "config.yaml"
    bad_root, good_root = (tmp_path / "bad"), (tmp_path / "good")
    write_global_config(config_path, vault_name="bad", vault_root=bad_root, make_default=False)
    write_global_config(config_path, vault_name="good", vault_root=good_root, make_default=False)
    registry = ConfigRegistry.from_file(config_path)
    bad_resolved = registry.config.vaults["bad"].root
    original_resolve = Path.resolve

    def resolve(path: Path, *args: Any, **kwargs: Any) -> Path:
        if path == bad_resolved:
            raise OSError("unavailable root")
        return original_resolve(path, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", resolve)
    with pytest.raises(RuntimeConfigError) as exc_info:
        registry.resolve_vault(str(good_root))

    assert exc_info.value.code == "vault_path_not_name"
    assert exc_info.value.logical_vault == "good"


def test_relative_global_config_vault_root_is_rejected(tmp_path: Path):
    config_path = tmp_path / "config" / "config.yaml"
    config_path.parent.mkdir(parents=True)
    config_path.write_text(
        yaml.safe_dump(
            {
                "default_vault": "saved",
                "vaults": {
                    "saved": {
                        "root": "relative-vault",
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(RuntimeConfigError) as exc_info:
        ConfigRegistry.from_file(config_path)

    message = str(exc_info.value)
    assert "global config" in message
    assert "vaults.saved.root" in message
    assert "absolute path" in message


def test_relative_config_dir_env_override_is_rejected(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    monkeypatch.setenv("LLM_WIKI_CONFIG_DIR", "relative-config")
    with pytest.raises(ValueError) as exc_info:
        global_config_path()

    message = str(exc_info.value)
    assert "LLM_WIKI_CONFIG_DIR" in message
    assert "absolute path" in message


def test_missing_config_does_not_use_current_working_directory(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    cwd_vault = tmp_path / "cwd-vault"
    cwd_vault.mkdir()
    monkeypatch.chdir(cwd_vault)
    monkeypatch.setenv("LLM_WIKI_VAULT_ROOT", str(cwd_vault))
    with pytest.raises(RuntimeConfigError) as exc_info:
        ConfigRegistry.from_file(tmp_path / "missing" / "config.yaml").resolve_vault()

    message = str(exc_info.value)
    assert "llm-wiki-mcp init --vault" in message
    assert "LLM_WIKI_VAULT_ROOT" not in message
    assert str(cwd_vault) not in message


def test_write_global_config_creates_expected_schema(tmp_path: Path):
    vault = _make_vault(tmp_path / "Homework Vault")
    config_path = tmp_path / "config" / "config.yaml"

    write_global_config(config_path, vault_name="homework", vault_root=vault, make_default=True)

    raw = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    assert raw == {
        "schema_version": 1,
        "default_vault": "homework",
        "vaults": {
            "homework": {
                "root": str(vault.resolve()),
            }
        },
    }


def test_registry_decodes_profiles_and_redacts_public_status(tmp_path: Path) -> None:
    vault = _make_vault(tmp_path / "vault")
    config_path = tmp_path / "config" / "config.yaml"
    write_global_config(
        config_path,
        vault_name="primary",
        vault_root=vault,
        telemetry={"retention_days": 30},
        archive={"index_snapshot_ttl_days": 14},
    )
    registry = ConfigRegistry.from_file(config_path)
    resolved = registry.resolve_vault()
    status: dict[str, Any] = registry.public_status(resolved)

    assert resolved.settings.retrieval.lexical_enabled is True
    assert "tool_profile" not in status
    assert status["telemetry"]["retention_days"] == 30
    assert "embedding" not in status["retrieval"]
    assert resolved.settings.retrieval.execution.max_concurrency == 4
    assert "execution" not in status["retrieval"]
    assert status["archive"]["automatic_purge"] is False
    assert status["quality_gate"] == {
        "mode": "off",
        "policy_version": "query-quality-policy-v0",
    }


def test_removed_tool_profile_is_rejected_with_migration_guidance(tmp_path: Path) -> None:
    vault = _make_vault(tmp_path / "vault")
    config_path = tmp_path / "config.yaml"
    config_path.write_text(yaml.safe_dump({
        "schema_version": 1,
        "default_vault": "primary",
        "tool_profile": "core",
        "vaults": {"primary": {"root": str(vault)}},
    }), encoding="utf-8")

    with pytest.raises(RuntimeConfigError) as exc_info:
        ConfigRegistry.from_file(config_path)

    assert exc_info.value.code == "invalid_config"
    assert "remove it" in str(exc_info.value)
    assert "all five public MCP tools" in str(exc_info.value)
    assert "--profile" not in str(exc_info.value)
    assert "LLM_WIKI_PROFILE" not in str(exc_info.value)
    assert str(config_path) not in str(exc_info.value)


def test_registry_decodes_quality_gate_into_immutable_snapshot(tmp_path: Path) -> None:
    vault = _make_vault(tmp_path / "vault")
    config_path = tmp_path / "config.yaml"
    write_global_config(
        config_path,
        vault_name="primary",
        vault_root=vault,
        quality_gate={"mode": "shadow", "policy_version": "policy-v1"},
    )

    registry = ConfigRegistry.from_file(config_path)
    resolved = registry.resolve_vault()

    assert resolved.settings.quality_gate == QualityGateSettings(mode="shadow", policy_version="policy-v1")
    assert registry.public_status(resolved)["quality_gate"] == {
        "mode": "shadow",
        "policy_version": "policy-v1",
    }
    with pytest.raises((AttributeError, TypeError)):
        resolved.settings.quality_gate.mode = "off"  # type: ignore[misc]
    with pytest.raises(TypeError):
        registry.config.vaults["other"] = resolved.settings  # type: ignore[index]


def test_quality_gate_artifact_path_round_trips_and_public_status_keeps_configured_value(tmp_path: Path) -> None:
    vault = _make_vault(tmp_path / "vault")
    config_path = tmp_path / "config.yaml"
    write_global_config(
        config_path,
        vault_name="primary",
        vault_root=vault,
        quality_gate={"mode": "enforce", "artifact_path": "reports/calibration.json"},
    )

    registry = ConfigRegistry.from_file(config_path)
    resolved = registry.resolve_vault()

    assert resolved.settings.quality_gate.artifact_path == "reports/calibration.json"
    assert registry.public_status(resolved)["quality_gate"] == {
        "mode": "enforce",
        "policy_version": "query-quality-policy-v0",
        "artifact_path": "reports/calibration.json",
    }
    raw = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    assert raw["vaults"]["primary"]["quality_gate"]["artifact_path"] == "reports/calibration.json"


def test_registry_decodes_trusted_query_execution_bounds_without_public_exposure(tmp_path: Path) -> None:
    vault = _make_vault(tmp_path / "vault")
    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        yaml.safe_dump(
            {
                "schema_version": 1,
                "default_vault": "primary",
                "vaults": {
                    "primary": {
                        "root": str(vault),
                        "retrieval": {"execution": {"max_concurrency": 7, "cancel_grace_seconds": 0.5}},
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    registry = ConfigRegistry.from_file(config_path)
    resolved = registry.resolve_vault()
    assert resolved.settings.retrieval.execution.max_concurrency == 7
    assert resolved.settings.retrieval.execution.cancel_grace_seconds == pytest.approx(0.5)
    retrieval_status = registry.public_status(resolved)["retrieval"]
    assert isinstance(retrieval_status, dict)
    assert "execution" not in retrieval_status


@pytest.mark.parametrize(
    ("patch", "code"),
    [
        ({"unknown": True}, "unknown_config_field"),
        ({"retrieval": {"embedding": {"provider": "remote"}}}, "unknown_config_field"),
        ({"retrieval": {"ranking": {"rrf_weights": {"vector": 1}}}}, "unknown_config_field"),
        ({"retrieval": {"query_version": "v1"}}, "invalid_config"),
        ({"retrieval": {"lexical_enabled": False}}, "invalid_config"),
        ({"privacy": {"redaction_rule_version": "token=secret"}}, "invalid_config"),
        ({"telemetry": {"retention_days": 0}}, "invalid_config"),
        ({"telemetry": {"store_query_body": True}}, "invalid_config"),
        ({"quality_gate": {"unknown": True}}, "unknown_config_field"),
        ({"quality_gate": {"mode": "on"}}, "invalid_config"),
        ({"quality_gate": {"policy_version": "token=secret"}}, "invalid_config"),
        ({"quality_gate": {"artifact_path": ""}}, "invalid_config"),
        ({"quality_gate": {"artifact_path": 42}}, "invalid_config"),
        ({"retrieval": {"ranking": {"unknown": 1}}}, "unknown_config_field"),
        ({"retrieval": {"ranking": {"rrf_weights": {"graph": 1.0}}}}, "unknown_config_field"),
        ({"retrieval": {"ranking": {"rrf_weights": {"fts": -0.5}}}}, "invalid_config"),
        ({"retrieval": {"ranking": {"rrf_weights": {"title": True}}}}, "invalid_config"),
    ],
)
def test_registry_rejects_unknown_unsafe_and_out_of_range_profile_fields(tmp_path: Path, patch: dict[str, object], code: str) -> None:
    vault = _make_vault(tmp_path / "vault")
    config_path = tmp_path / "config.yaml"
    config_path.write_text(yaml.safe_dump({"schema_version": 1, "default_vault": "primary", "vaults": {"primary": {"root": str(vault), **patch}}}), encoding="utf-8")
    with pytest.raises(RuntimeConfigError) as exc_info:
        ConfigRegistry.from_file(config_path)
    assert exc_info.value.code == code


def test_write_global_config_recursively_merges_nested_retrieval_profile(tmp_path: Path) -> None:
    vault = _make_vault(tmp_path / "vault")
    config_path = tmp_path / "config.yaml"
    write_global_config(
        config_path,
        vault_name="primary",
        vault_root=vault,
        retrieval={
            "lexical_enabled": True,
            "query_version": "v2",
            "context": {"response_mode": "legacy", "hard_budget_tokens": 2048},
        },
    )

    write_global_config(
        config_path,
        vault_name="primary",
        vault_root=vault,
        make_default=False,
        retrieval={"context": {"hard_budget_tokens": 4096}},
    )

    registry = ConfigRegistry.from_file(config_path)
    settings = registry.resolve_vault().settings.retrieval
    assert settings.lexical_enabled is True
    assert settings.query_version == "v2"
    assert settings.context.response_mode == "legacy"
    assert settings.context.hard_budget_tokens == 4096


def test_registry_snapshot_vaults_cannot_be_mutated(tmp_path: Path) -> None:
    vault = _make_vault(tmp_path / "vault")
    config_path = tmp_path / "config.yaml"
    write_global_config(config_path, vault_name="primary", vault_root=vault)

    registry = ConfigRegistry.from_file(config_path)
    with pytest.raises(TypeError):
        registry.config.vaults["other"] = registry.config.vaults["primary"]  # type: ignore[index]


def test_registry_decodes_rrf_weights_with_exact_defaults(tmp_path: Path) -> None:
    from runtime.runtime_config import RrfWeights

    vault = _make_vault(tmp_path / "vault")
    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        yaml.safe_dump(
            {
                "schema_version": 1,
                "default_vault": "primary",
                "vaults": {
                    "primary": {"root": str(vault), "retrieval": {"ranking": {"rrf_weights": {"fts": 1.5}}}},
                    "plain": {"root": str(vault)},
                },
            }
        ),
        encoding="utf-8",
    )

    registry = ConfigRegistry.from_file(config_path)
    assert registry.resolve_vault().settings.retrieval.ranking.rrf_weights == RrfWeights(fts=1.5, title=1.0)
    assert registry.resolve_vault("plain").settings.retrieval.ranking.rrf_weights == RrfWeights(1.0, 1.0)
    assert registry.resolve_vault().settings.retrieval.ranking.configured_sources == frozenset({"fts"})


def test_public_status_reports_configured_rrf_weights_and_sources(tmp_path: Path) -> None:
    vault = _make_vault(tmp_path / "vault")
    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        yaml.safe_dump(
            {
                "schema_version": 1,
                "default_vault": "primary",
                "vaults": {
                    "primary": {"root": str(vault), "retrieval": {"ranking": {"rrf_weights": {"fts": 1.5, "title": 1.0}}}},
                    "plain": {"root": str(vault)},
                },
            }
        ),
        encoding="utf-8",
    )
    registry = ConfigRegistry.from_file(config_path)
    assert registry.public_status(registry.resolve_vault("plain"))["retrieval"]["ranking"] == {
        "rrf_weights": {"fts": 1.0, "title": 1.0},
        "rrf_weight_sources": {"fts": "default", "title": "default"},
    }
    assert registry.public_status(registry.resolve_vault())["retrieval"]["ranking"] == {
        "rrf_weights": {"fts": 1.5, "title": 1.0},
        "rrf_weight_sources": {"fts": "config", "title": "config"},
    }

    assert "env_error" not in registry.public_status(registry.resolve_vault())["retrieval"]["ranking"]


def test_graph_expansion_defaults_to_true_and_is_exposed(tmp_path: Path) -> None:
    vault = _make_vault(tmp_path / "vault")
    config_path = tmp_path / "config.yaml"
    write_global_config(config_path, vault_name="primary", vault_root=vault)
    registry = ConfigRegistry.from_file(config_path)
    resolved = registry.resolve_vault()
    assert resolved.settings.retrieval.graph_expansion is True
    assert registry.public_status(resolved)["retrieval"]["graph_expansion"] is True


def test_graph_expansion_can_be_disabled_and_rejects_non_boolean(tmp_path: Path) -> None:
    vault = _make_vault(tmp_path / "vault")
    config_path = tmp_path / "config.yaml"
    write_global_config(config_path, vault_name="primary", vault_root=vault,
                        retrieval={"graph_expansion": False})
    registry = ConfigRegistry.from_file(config_path)
    resolved = registry.resolve_vault()
    assert resolved.settings.retrieval.graph_expansion is False
    assert registry.public_status(resolved)["retrieval"]["graph_expansion"] is False

    config_path.write_text(yaml.safe_dump({
        "schema_version": 1, "default_vault": "primary",
        "vaults": {"primary": {"root": str(vault), "retrieval": {"graph_expansion": "false"}}},
    }), encoding="utf-8")
    with pytest.raises(RuntimeConfigError) as exc_info:
        ConfigRegistry.from_file(config_path)
    assert exc_info.value.code == "invalid_config"


def test_freshness_mode_defaults_to_content_hash_and_is_validated(tmp_path: Path) -> None:
    vault = _make_vault(tmp_path / "vault")
    config_path = tmp_path / "config.yaml"
    write_global_config(config_path, vault_name="primary", vault_root=vault)
    registry = ConfigRegistry.from_file(config_path)
    resolved = registry.resolve_vault()
    assert resolved.settings.retrieval.freshness_mode == "content_hash"
    assert registry.public_status(resolved)["retrieval"]["freshness_mode"] == "content_hash"

    write_global_config(config_path, vault_name="primary", vault_root=vault,
                        retrieval={"freshness_mode": "metadata_fast"})
    assert ConfigRegistry.from_file(config_path).resolve_vault().settings.retrieval.freshness_mode == "metadata_fast"

    config_path.write_text(yaml.safe_dump({
        "schema_version": 1, "default_vault": "primary",
        "vaults": {"primary": {"root": str(vault), "retrieval": {"freshness_mode": "data_version"}}},
    }), encoding="utf-8")
    legacy = ConfigRegistry.from_file(config_path).resolve_vault()
    assert legacy.settings.retrieval.freshness_mode == "content_hash"
    assert ConfigRegistry.from_file(config_path).public_status(legacy)["retrieval"]["freshness_mode"] == "content_hash"

    config_path.write_text(yaml.safe_dump({
        "schema_version": 1, "default_vault": "primary",
        "vaults": {"primary": {"root": str(vault), "retrieval": {"freshness_mode": "fast"}}},
    }), encoding="utf-8")
    with pytest.raises(RuntimeConfigError) as exc_info:
        ConfigRegistry.from_file(config_path)
    assert exc_info.value.code == "invalid_config"


def test_rename_global_config_vault_preserves_settings_and_validates_conflicts(
    tmp_path: Path,
) -> None:
    vault = tmp_path / "vaults" / "llm-wiki-vault"
    vault.mkdir(parents=True)
    cfg = tmp_path / "config.yaml"
    write_global_config(
        cfg,
        vault_name="llm-wiki-vault",
        vault_root=vault,
        make_default=True,
        telemetry={"retention_days": 45},
    )

    _, old_name, old_root, new_root, renamed = rename_global_config_vault(
        cfg, old_name=None, new_name="acme-project", rename_directory=True
    )
    assert old_name == "llm-wiki-vault"
    assert old_root == vault.resolve()
    assert new_root == (tmp_path / "vaults" / "acme-project").resolve()
    assert renamed is True
    assert not vault.exists()
    assert new_root.is_dir()

    reg = ConfigRegistry.from_file(cfg)
    resolved = reg.resolve_vault()
    assert resolved.name == "acme-project"
    assert resolved.root == new_root
    assert resolved.settings.telemetry.retention_days == 45

    with pytest.raises(RuntimeConfigError) as bad:
        rename_global_config_vault(cfg, old_name="acme-project", new_name="../escape")
    assert bad.value.code == "invalid_config"
