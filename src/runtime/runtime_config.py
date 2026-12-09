from __future__ import annotations

import ntpath
import re
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Any, Literal, Mapping

import yaml

from common.entity_layout import DEFAULT_ENTITY_CATEGORIES, is_entity_category_slug
from common.vault_names import safe_logical_vault_name, vault_path_error_message
from runtime.platform_paths import global_config_path
CONFIG_SCHEMA_VERSION = 1
QUALITY_GATE_MODES = ("off", "shadow", "enforce")
DEFAULT_QUALITY_POLICY_VERSION = "query-quality-policy-v0"

class RuntimeConfigError(RuntimeError):
    def __init__(
        self, message: str, *, code: str = "missing_vault_root", config_path: Path | None = None,
        logical_vault: str | None = None,
    ):
        super().__init__(message)
        self.code = code
        self.config_path = config_path
        self.logical_vault = logical_vault


RRF_WEIGHT_SOURCES = ("fts", "title")
RRF_WEIGHT_BOUNDS = (0.0, 10.0)


@dataclass(frozen=True)
class RrfWeights:
    """Per-source multipliers of the primary reciprocal-rank fusion terms.

    The defaults (all ``1.0``) reproduce the unweighted fusion exactly.
    """

    fts: float = 1.0
    title: float = 1.0


@dataclass(frozen=True)
class RankingSettings:
    rrf_weights: RrfWeights = RrfWeights()
    # Sources whose weight was set explicitly in the config file; used only to
    # report where each effective weight comes from.
    configured_sources: frozenset[str] = frozenset()


@dataclass(frozen=True)
class ContextSettings:
    response_mode: Literal["context_pack", "legacy"] = "context_pack"
    hard_budget_tokens: int = 16_000


@dataclass(frozen=True)
class QueryExecutionSettings:
    """Trusted, non-public bounds for cooperative query workers."""

    max_concurrency: int = 4
    cancel_grace_seconds: float = 0.25


@dataclass(frozen=True)
class QualityGateSettings:
    """Typed, immutable rollout settings for the query quality gate."""

    mode: Literal["off", "shadow", "enforce"] = "off"
    policy_version: str = DEFAULT_QUALITY_POLICY_VERSION
    artifact_path: str | None = None


@dataclass(frozen=True)
class RetrievalSettings:
    lexical_enabled: bool = True
    graph_expansion: bool = True
    freshness_mode: Literal["content_hash", "metadata_fast", "data_version"] = "content_hash"
    freshness_mode_explicit: bool = False
    query_version: Literal["v2"] = "v2"
    context: ContextSettings = ContextSettings()
    execution: QueryExecutionSettings = QueryExecutionSettings()
    ranking: RankingSettings = RankingSettings()


@dataclass(frozen=True)
class PrivacySettings:
    credential_redaction_enabled: bool = True
    redaction_rule_version: str = "v1"
    pii_policy: Literal["preserve", "redact"] = "preserve"


@dataclass(frozen=True)
class TelemetrySettings:
    enabled: bool = True
    retention_days: int = 90
    store_query_body: bool = False


@dataclass(frozen=True)
class ArchiveSettings:
    archive_index_enabled: bool = True
    index_snapshot_ttl_days: int = 7
    automatic_purge: bool = False
    purge_after_days: int | None = None


@dataclass(frozen=True)
class LayoutSettings:
    entity_categories: tuple[str, ...] = DEFAULT_ENTITY_CATEGORIES


@dataclass(frozen=True)
class VaultSettings:
    name: str
    root: Path
    retrieval: RetrievalSettings = RetrievalSettings()
    privacy: PrivacySettings = PrivacySettings()
    telemetry: TelemetrySettings = TelemetrySettings()
    archive: ArchiveSettings = ArchiveSettings()
    quality_gate: QualityGateSettings = QualityGateSettings()
    layout: LayoutSettings = LayoutSettings()


@dataclass(frozen=True)
class GlobalConfig:
    schema_version: int
    default_vault: str | None
    tool_profile: Literal["core", "worker"]
    vaults: Mapping[str, VaultSettings]


@dataclass(frozen=True)
class ResolvedVault:
    name: str
    root: Path
    settings: VaultSettings
    resolution_source: Literal["config", "default"]


def _resolved_path(value: str | Path) -> Path:
    return Path(value).expanduser().resolve()


def _resolve_required_absolute_path(value: str | Path, *, description: str) -> Path:
    path = Path(value).expanduser()
    if not path.is_absolute():
        raise RuntimeConfigError(f"{description} must be an absolute path; got {value}.", code="invalid_path")
    return path.resolve()


def _mapping(value: object, name: str, path: Path) -> Mapping[str, Any]:
    if not isinstance(value, dict):
        raise RuntimeConfigError(f"{name} must be an object", code="invalid_config", config_path=path)
    return value


def _merge_mapping(existing: object, updates: Mapping[str, Any]) -> dict[str, Any]:
    """Merge nested profile updates without discarding sibling settings."""
    merged = dict(existing) if isinstance(existing, Mapping) else {}
    for key, value in updates.items():
        merged[key] = _merge_mapping(merged.get(key), value) if isinstance(value, Mapping) else value
    return merged


def _unknown_keys(values: Mapping[str, Any], allowed: set[str], name: str, path: Path) -> None:
    unknown = sorted(set(values) - allowed)
    if unknown:
        raise RuntimeConfigError(f"unknown {name} field(s): {', '.join(unknown)}", code="unknown_config_field", config_path=path)


def _bool(value: object, default: bool, name: str, path: Path) -> bool:
    if value is None:
        return default
    if type(value) is not bool:
        raise RuntimeConfigError(f"{name} must be a boolean", code="invalid_config", config_path=path)
    return value


def _integer(
    value: object,
    default: int | float,
    minimum: int | float,
    maximum: int | float,
    name: str,
    path: Path,
) -> int:
    if value is None:
        return int(default)
    if type(value) is not int or not minimum <= value <= maximum:
        raise RuntimeConfigError(f"{name} must be an integer between {minimum} and {maximum}", code="invalid_config", config_path=path)
    return value


def _number(
    value: object,
    default: int | float,
    minimum: int | float,
    maximum: int | float,
    name: str,
    path: Path,
) -> float:
    if value is None:
        return float(default)
    if not isinstance(value, (int, float)) or isinstance(value, bool) or not minimum <= float(value) <= maximum:
        raise RuntimeConfigError(f"{name} must be a number between {minimum} and {maximum}", code="invalid_config", config_path=path)
    return float(value)


def _safe_version(value: object, default: str, name: str, path: Path) -> str:
    if value is None:
        return default
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9._-]{1,64}", value):
        raise RuntimeConfigError(f"{name} must be a safe version identifier", code="invalid_config", config_path=path)
    return value


def _decode_ranking(value: object, path: Path) -> RankingSettings:
    raw = _mapping(value or {}, "retrieval.ranking", path)
    _unknown_keys(raw, {"rrf_weights"}, "retrieval.ranking", path)
    weights = _mapping(raw.get("rrf_weights") or {}, "retrieval.ranking.rrf_weights", path)
    _unknown_keys(weights, set(RRF_WEIGHT_SOURCES), "retrieval.ranking.rrf_weights", path)
    return RankingSettings(
        rrf_weights=RrfWeights(
            **{
                source: _number(weights.get(source), 1.0, *RRF_WEIGHT_BOUNDS, f"retrieval.ranking.rrf_weights.{source}", path)
                for source in RRF_WEIGHT_SOURCES
            }
        ),
        configured_sources=frozenset(source for source in RRF_WEIGHT_SOURCES if weights.get(source) is not None),
    )


def ranking_public_status(ranking: RankingSettings) -> dict[str, object]:
    """Describe the effective RRF weights and where each one comes from.

    Reports each effective weight and whether it was configured or defaulted.
    """

    sources = {
        source: "config" if source in ranking.configured_sources else "default"
        for source in RRF_WEIGHT_SOURCES
    }
    return {
        "rrf_weights": {source: getattr(ranking.rrf_weights, source) for source in RRF_WEIGHT_SOURCES},
        "rrf_weight_sources": sources,
    }


def _decode_vault(name: str, value: object, path: Path) -> VaultSettings:
    raw = _mapping(value, f"vaults.{name}", path)
    _unknown_keys(raw, {"root", "retrieval", "privacy", "telemetry", "archive", "quality_gate", "layout"}, f"vaults.{name}", path)
    root = raw.get("root")
    if not isinstance(root, str) or not root:
        raise RuntimeConfigError(f"vaults.{name}.root is required", code="invalid_config", config_path=path)
    retrieval_raw = _mapping(raw.get("retrieval", {}), "retrieval", path)
    _unknown_keys(retrieval_raw, {"lexical_enabled", "graph_expansion", "freshness_mode", "query_version", "context", "execution", "ranking"}, "retrieval", path)
    query_version = retrieval_raw.get("query_version", "v2")
    if query_version != "v2":
        raise RuntimeConfigError("retrieval.query_version only supports v2", code="invalid_config", config_path=path)
    lexical_enabled = _bool(retrieval_raw.get("lexical_enabled"), True, "retrieval.lexical_enabled", path)
    graph_expansion = _bool(retrieval_raw.get("graph_expansion"), True, "retrieval.graph_expansion", path)
    freshness_mode = retrieval_raw.get("freshness_mode", "content_hash")
    if freshness_mode not in {"content_hash", "metadata_fast", "data_version"}:
        raise RuntimeConfigError("retrieval.freshness_mode must be content_hash, metadata_fast, or data_version",
                                 code="invalid_config", config_path=path)
    if not lexical_enabled:
        raise RuntimeConfigError("retrieval.lexical_enabled must remain true", code="invalid_config", config_path=path)
    context_raw = _mapping(retrieval_raw.get("context", {}), "retrieval.context", path)
    _unknown_keys(context_raw, {"response_mode", "hard_budget_tokens"}, "retrieval.context", path)
    response_mode = context_raw.get("response_mode", "context_pack")
    if response_mode not in {"context_pack", "legacy"}:
        raise RuntimeConfigError("retrieval.context.response_mode is invalid", code="invalid_config", config_path=path)
    execution_raw = _mapping(retrieval_raw.get("execution", {}), "retrieval.execution", path)
    _unknown_keys(execution_raw, {"max_concurrency", "cancel_grace_seconds"}, "retrieval.execution", path)
    privacy_raw = _mapping(raw.get("privacy", {}), "privacy", path)
    _unknown_keys(privacy_raw, {"credential_redaction_enabled", "redaction_rule_version", "pii_policy"}, "privacy", path)
    pii_policy = privacy_raw.get("pii_policy", "preserve")
    if pii_policy not in {"preserve", "redact"}:
        raise RuntimeConfigError("privacy.pii_policy is invalid", code="invalid_config", config_path=path)
    redaction_rule_version = privacy_raw.get("redaction_rule_version", "v1")
    if not isinstance(redaction_rule_version, str) or not re.fullmatch(r"[A-Za-z0-9._-]{1,64}", redaction_rule_version):
        raise RuntimeConfigError("privacy.redaction_rule_version must be a safe version identifier", code="invalid_config", config_path=path)
    telemetry_raw = _mapping(raw.get("telemetry", {}), "telemetry", path)
    _unknown_keys(telemetry_raw, {"enabled", "retention_days", "store_query_body"}, "telemetry", path)
    archive_raw = _mapping(raw.get("archive", {}), "archive", path)
    _unknown_keys(archive_raw, {"archive_index_enabled", "index_snapshot_ttl_days", "automatic_purge", "purge_after_days"}, "archive", path)
    quality_gate_raw = _mapping(raw.get("quality_gate", {}), "quality_gate", path)
    _unknown_keys(quality_gate_raw, {"mode", "policy_version", "artifact_path"}, "quality_gate", path)
    quality_gate_mode = quality_gate_raw.get("mode", "off")
    if quality_gate_mode not in QUALITY_GATE_MODES:
        raise RuntimeConfigError("quality_gate.mode is invalid", code="invalid_config", config_path=path)
    quality_gate_policy_version = _safe_version(
        quality_gate_raw.get("policy_version"),
        DEFAULT_QUALITY_POLICY_VERSION,
        "quality_gate.policy_version",
        path,
    )
    quality_gate_artifact_path = quality_gate_raw.get("artifact_path")
    if quality_gate_artifact_path is not None and (
        not isinstance(quality_gate_artifact_path, str) or not quality_gate_artifact_path.strip()
    ):
        raise RuntimeConfigError("quality_gate.artifact_path must be a non-empty string", code="invalid_config", config_path=path)
    purge_after = archive_raw.get("purge_after_days")
    if purge_after is not None:
        purge_after = _integer(purge_after, 1, 1, 36_500, "archive.purge_after_days", path)
    store_query_body = _bool(telemetry_raw.get("store_query_body"), False, "telemetry.store_query_body", path)
    if store_query_body:
        raise RuntimeConfigError("telemetry.store_query_body must remain false", code="invalid_config", config_path=path)
    layout_raw = _mapping(raw.get("layout", {}), "layout", path)
    _unknown_keys(layout_raw, {"entity_categories"}, "layout", path)
    categories_raw = layout_raw.get("entity_categories", DEFAULT_ENTITY_CATEGORIES)
    if (not isinstance(categories_raw, (list, tuple)) or not categories_raw
            or any(not is_entity_category_slug(item) for item in categories_raw)
            or len(categories_raw) != len(set(categories_raw))):
        raise RuntimeConfigError("layout.entity_categories must be unique safe slugs", code="invalid_config", config_path=path)
    categories = tuple(categories_raw)
    if "shared-specs" not in categories:
        categories = ("shared-specs", *categories)
    return VaultSettings(
        name=name,
        root=_resolve_required_absolute_path(root, description=f"global config {path} value vaults.{name}.root"),
        retrieval=RetrievalSettings(
            lexical_enabled=lexical_enabled,
            graph_expansion=graph_expansion,
            freshness_mode=freshness_mode,
            freshness_mode_explicit="freshness_mode" in retrieval_raw,
            query_version=query_version,
            context=ContextSettings(response_mode=response_mode, hard_budget_tokens=_integer(context_raw.get("hard_budget_tokens"), 16_000, 512, 200_000, "retrieval.context.hard_budget_tokens", path)),
            execution=QueryExecutionSettings(
                max_concurrency=_integer(execution_raw.get("max_concurrency"), 4, 1, 32, "retrieval.execution.max_concurrency", path),
                cancel_grace_seconds=_number(execution_raw.get("cancel_grace_seconds"), 0.25, 0.01, 5.0, "retrieval.execution.cancel_grace_seconds", path),
            ),
            ranking=_decode_ranking(retrieval_raw.get("ranking", {}), path),
        ),
        privacy=PrivacySettings(
            credential_redaction_enabled=_bool(privacy_raw.get("credential_redaction_enabled"), True, "privacy.credential_redaction_enabled", path),
            redaction_rule_version=redaction_rule_version,
            pii_policy=pii_policy,
        ),
        telemetry=TelemetrySettings(
            enabled=_bool(telemetry_raw.get("enabled"), True, "telemetry.enabled", path),
            retention_days=_integer(telemetry_raw.get("retention_days"), 90, 1, 3_650, "telemetry.retention_days", path),
            store_query_body=store_query_body,
        ),
        archive=ArchiveSettings(
            archive_index_enabled=_bool(archive_raw.get("archive_index_enabled"), True, "archive.archive_index_enabled", path),
            index_snapshot_ttl_days=_integer(archive_raw.get("index_snapshot_ttl_days"), 7, 0, 365, "archive.index_snapshot_ttl_days", path),
            automatic_purge=_bool(archive_raw.get("automatic_purge"), False, "archive.automatic_purge", path),
            purge_after_days=purge_after,
        ),
        quality_gate=QualityGateSettings(
            mode=quality_gate_mode,
            policy_version=quality_gate_policy_version,
            artifact_path=quality_gate_artifact_path,
        ),
        layout=LayoutSettings(entity_categories=categories),
    )


def decode_global_config(raw: object, config_path: str | Path | None = None) -> GlobalConfig:
    path = _resolved_path(config_path) if config_path is not None else global_config_path()
    if raw is None:
        raw = {}
    root = _mapping(raw, "config", path)
    _unknown_keys(root, {"schema_version", "default_vault", "tool_profile", "vaults"}, "config", path)
    schema_version = root.get("schema_version", CONFIG_SCHEMA_VERSION)
    if schema_version != CONFIG_SCHEMA_VERSION:
        raise RuntimeConfigError("unsupported config schema_version", code="unsupported_config_schema", config_path=path)
    default_vault = root.get("default_vault")
    if default_vault is not None and (not isinstance(default_vault, str) or not default_vault):
        raise RuntimeConfigError("default_vault must be a non-empty string", code="invalid_config", config_path=path)
    profile = root.get("tool_profile", "core")
    if profile not in {"core", "worker"}:
        raise RuntimeConfigError("tool_profile must be core or worker", code="invalid_config", config_path=path)
    vaults_raw = _mapping(root.get("vaults", {}), "vaults", path)
    vaults = {name: _decode_vault(name, value, path) for name, value in vaults_raw.items() if isinstance(name, str) and name}
    if len(vaults) != len(vaults_raw):
        raise RuntimeConfigError("vault names must be non-empty strings", code="invalid_config", config_path=path)
    if default_vault is not None and default_vault not in vaults:
        raise RuntimeConfigError("default_vault is not configured", code="missing_default_vault", config_path=path)
    return GlobalConfig(CONFIG_SCHEMA_VERSION, default_vault, profile, MappingProxyType(vaults))


def load_global_config(config_path: str | Path | None = None) -> dict[str, Any]:
    path = _resolved_path(config_path) if config_path is not None else global_config_path()
    if not path.exists():
        return {}
    try:
        loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise RuntimeConfigError("unable to read config.yaml", code="invalid_config", config_path=path) from exc
    if loaded is not None and not isinstance(loaded, dict):
        raise RuntimeConfigError("config.yaml must contain an object", code="invalid_config", config_path=path)
    return loaded or {}


@dataclass(frozen=True)
class ConfigRegistry:
    """Immutable process snapshot. Raw YAML is decoded only in this boundary."""

    config: GlobalConfig
    config_path: Path

    @classmethod
    def from_file(cls, config_path: str | Path | None = None) -> "ConfigRegistry":
        path = _resolved_path(config_path) if config_path is not None else global_config_path()
        return cls(decode_global_config(load_global_config(path), path), path)

    def resolve_vault(self, name: str | None = None) -> ResolvedVault:
        name = name if name is not None and name.strip() else None
        selected_name = name or self.config.default_vault
        if name is not None and name not in self.config.vaults:
            if name in {".", "..", "~"} or "/" in name or "\\" in name or ntpath.splitdrive(name)[0]:
                matched: str | None = None
                try:
                    path = Path(name).expanduser().resolve()
                    for vault_name, settings in self.config.vaults.items():
                        try:
                            root = settings.root.resolve()
                        except (OSError, RuntimeError, ValueError):
                            continue
                        if root == path:
                            matched = vault_name
                            break
                except (OSError, RuntimeError, ValueError):
                    pass
                safe_match = safe_logical_vault_name(matched)
                raise RuntimeConfigError(
                    vault_path_error_message(safe_match),
                    code="vault_path_not_name",
                    config_path=self.config_path,
                    logical_vault=safe_match,
                )
            raise RuntimeConfigError(f"unknown vault: {name}", code="unknown_vault", config_path=self.config_path)
        if selected_name is not None:
            settings = self.config.vaults[selected_name]
            return ResolvedVault(selected_name, settings.root, settings, "config" if name else "default")
        raise RuntimeConfigError(
            "No Obsidian vault root is configured. Run `llm-wiki-mcp init --vault <name> --root <vault-path> --default` "
            f"to write {self.config_path}.",
            code="missing_default_vault",
            config_path=self.config_path,
        )

    def public_status(self, vault: ResolvedVault) -> dict[str, object]:
        settings = vault.settings
        quality_gate_status: dict[str, object] = {
            "mode": settings.quality_gate.mode,
            "policy_version": settings.quality_gate.policy_version,
        }
        if settings.quality_gate.artifact_path is not None:
            # Keep the configured value for operator visibility; never expose
            # the vault-resolved path used by the query consumer.
            quality_gate_status["artifact_path"] = settings.quality_gate.artifact_path
        return {
            "schema_version": self.config.schema_version,
            "logical_vault": vault.name,
            "resolution_source": vault.resolution_source,
            "tool_profile": self.config.tool_profile,
            "retrieval": {
                "lexical_enabled": settings.retrieval.lexical_enabled,
                "graph_expansion": settings.retrieval.graph_expansion,
                "freshness_mode": settings.retrieval.freshness_mode,
                "query_version": settings.retrieval.query_version,
                "context": {"response_mode": settings.retrieval.context.response_mode, "hard_budget_tokens": settings.retrieval.context.hard_budget_tokens},
                "ranking": ranking_public_status(settings.retrieval.ranking),
            },
            "privacy": {"credential_redaction_enabled": settings.privacy.credential_redaction_enabled, "redaction_rule_version": settings.privacy.redaction_rule_version, "pii_policy": settings.privacy.pii_policy},
            "telemetry": {"enabled": settings.telemetry.enabled, "retention_days": settings.telemetry.retention_days, "store_query_body": settings.telemetry.store_query_body},
            "archive": {"archive_index_enabled": settings.archive.archive_index_enabled, "index_snapshot_ttl_days": settings.archive.index_snapshot_ttl_days, "automatic_purge": settings.archive.automatic_purge, "purge_configured": settings.archive.purge_after_days is not None},
            "quality_gate": quality_gate_status,
            "layout": {"entity_categories": list(settings.layout.entity_categories)},
            "restart_required_for_changes": True,
        }


def write_global_config(config_path: str | Path | None, *, vault_name: str, vault_root: str | Path, make_default: bool = True, retrieval: Mapping[str, Any] | None = None, privacy: Mapping[str, Any] | None = None, telemetry: Mapping[str, Any] | None = None, archive: Mapping[str, Any] | None = None, quality_gate: Mapping[str, Any] | None = None, tool_profile: Literal["core", "worker"] | None = None) -> Path:
    path = _resolved_path(config_path) if config_path is not None else global_config_path()
    raw = load_global_config(path)
    # Validate existing state before extending it; this prevents a CLI write from preserving invalid YAML.
    if raw:
        decode_global_config(raw, path)
    vaults = raw.setdefault("vaults", {})
    if not isinstance(vaults, dict):
        raise RuntimeConfigError("vaults must be an object", code="invalid_config", config_path=path)
    entry: dict[str, Any] = dict(vaults.get(vault_name) or {})
    entry["root"] = str(_resolve_required_absolute_path(vault_root, description="vault root"))
    for key, value in (("retrieval", retrieval), ("privacy", privacy), ("telemetry", telemetry), ("archive", archive), ("quality_gate", quality_gate)):
        if value is not None:
            entry[key] = _merge_mapping(entry.get(key), value)
    vaults[vault_name] = entry
    raw["schema_version"] = CONFIG_SCHEMA_VERSION
    if tool_profile is not None:
        raw["tool_profile"] = tool_profile
    if make_default or not raw.get("default_vault"):
        raw["default_vault"] = vault_name
    decode_global_config(raw, path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(raw, allow_unicode=True, sort_keys=False), encoding="utf-8")
    return path


def _validate_vault_directory_name(name: str, config_path: Path) -> str:
    cleaned = name.strip()
    if (
        not cleaned
        or cleaned in {".", ".."}
        or "/" in cleaned
        or "\\" in cleaned
        or any(char in cleaned for char in '<>:"|?*')
    ):
        raise RuntimeConfigError(
            f"invalid vault name: {name!r}",
            code="invalid_config",
            config_path=config_path,
        )
    return cleaned


def rename_global_config_vault(
    config_path: str | Path | None,
    *,
    old_name: str | None,
    new_name: str,
    rename_directory: bool = True,
) -> tuple[Path, str, Path, Path, bool]:
    """Rename a registered vault in config.yaml and optionally its local folder."""

    path = _resolved_path(config_path) if config_path is not None else global_config_path()
    raw = load_global_config(path)
    if not raw:
        raise RuntimeConfigError(
            "No Obsidian vault root is configured.",
            code="missing_default_vault",
            config_path=path,
        )
    decoded = decode_global_config(raw, path)
    source_name = old_name or decoded.default_vault
    if not source_name or source_name not in decoded.vaults:
        raise RuntimeConfigError(
            f"unknown vault: {source_name or '(none)'}",
            code="unknown_vault",
            config_path=path,
        )

    target_name = _validate_vault_directory_name(new_name, path)
    if target_name != source_name and target_name in decoded.vaults:
        raise RuntimeConfigError(
            f"vault already exists: {target_name}",
            code="invalid_config",
            config_path=path,
        )

    old_root = decoded.vaults[source_name].root
    new_root = old_root
    directory_renamed = False
    if rename_directory:
        candidate_root = (old_root.parent / target_name).resolve()
        if candidate_root != old_root:
            if not old_root.exists() or not old_root.is_dir():
                raise RuntimeConfigError(
                    f"Vault root does not exist or is not a directory: {old_root}",
                    code="invalid_vault_root",
                    config_path=path,
                )
            if candidate_root.exists():
                raise RuntimeConfigError(
                    f"Target vault directory already exists: {candidate_root}",
                    code="invalid_vault_root",
                    config_path=path,
                )
            old_root.rename(candidate_root)
            new_root = candidate_root
            directory_renamed = True

    vaults = dict(raw.get("vaults") or {})
    entry = dict(vaults.pop(source_name))
    entry["root"] = str(new_root)
    vaults[target_name] = entry
    raw["vaults"] = vaults
    raw["schema_version"] = CONFIG_SCHEMA_VERSION
    if raw.get("default_vault") == source_name:
        raw["default_vault"] = target_name

    decode_global_config(raw, path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(raw, allow_unicode=True, sort_keys=False), encoding="utf-8")
    return path, source_name, old_root, new_root, directory_renamed
