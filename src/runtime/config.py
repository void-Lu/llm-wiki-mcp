"""Runtime snapshot for the core engine."""
from dataclasses import dataclass
from math import isfinite
from pathlib import Path

from runtime.platform_paths import default_vault_root
from runtime.runtime_provenance import RUNTIME_PROVENANCE
from runtime.runtime_config import (
    ConfigRegistry,
    ResolvedVault,
    RrfWeights,
    RuntimeConfigError,
    VaultSettings,
    ranking_public_status,
    rrf_weights_with_env,
)

DEFAULT_TIMEOUT_SECONDS = 300.0


@dataclass(frozen=True)
class EngineConfig:
    vault: ResolvedVault
    rrf_weights: RrfWeights
    provenance: dict[str, object]
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS

    @property
    def max_concurrency(self) -> int:
        return self.vault.settings.retrieval.execution.max_concurrency

    @classmethod
    def from_registry(
        cls, registry: ConfigRegistry, vault: str | None = None, *,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    ) -> "EngineConfig":
        if not isfinite(timeout_seconds) or timeout_seconds <= 0:
            raise RuntimeConfigError("query timeout must be finite and positive", code="invalid_config")
        try:
            selected = registry.resolve_vault(vault)
        except RuntimeConfigError as exc:
            if exc.code != "missing_default_vault":
                raise
            root = default_vault_root()
            selected = ResolvedVault(root.name, root, VaultSettings(root.name, root), "default")
        ranking = selected.settings.retrieval.ranking
        return cls(selected, rrf_weights_with_env(ranking.rrf_weights), {
            "resolution_source": selected.resolution_source,
            "ranking": ranking_public_status(ranking),
            "runtime": RUNTIME_PROVENANCE.to_public_dict(),
        }, timeout_seconds)

    @classmethod
    def load(
        cls, vault: str | None = None, config_path: Path | None = None, *, timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    ) -> "EngineConfig":
        registry = ConfigRegistry.from_file(config_path)
        return cls.from_registry(registry, vault, timeout_seconds=timeout_seconds)
