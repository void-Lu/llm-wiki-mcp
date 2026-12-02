from __future__ import annotations

from pathlib import Path
from typing import Any

from runtime.runtime_provenance import RUNTIME_PROVENANCE
from retrieval.retrieval_index import RetrievalIndexStore
from retrieval.vector_index import VectorIndexStore
from wiki.wiki_paths import DEFAULT_FILES, TOP_LEVEL_DIRS


def wiki_status(vault_root: str | Path, *, verify_content: bool = False) -> dict[str, Any]:
    root = Path(vault_root).expanduser().resolve()
    missing = _missing_required_paths(root)
    active = RetrievalIndexStore(root).status(verify_content=verify_content)
    active.setdefault("content_consistency", {"state": "unavailable" if verify_content else "unchecked", "scope": "active"})
    return {
        "ok": True,
        "vault_root": str(root),
        "initialized": root.exists() and not missing,
        "missing_required_paths": missing,
        "vector": _vector_status(root),
        "retrieval": {
            "active": active,
            "archive": RetrievalIndexStore(root, scope="archive").status(),
            "raw": RetrievalIndexStore(root, scope="raw").status(),
        },
        "version": RUNTIME_PROVENANCE.package_version,
        "runtime": RUNTIME_PROVENANCE.to_public_dict(),
    }


def _missing_required_paths(root: Path) -> list[str]:
    required = list(TOP_LEVEL_DIRS) + list(DEFAULT_FILES)
    return [relative.as_posix() for relative in required if not (root / relative).exists()]


def _vector_status(root: Path) -> dict[str, object]:
    """Expose index state without loading models, dependencies, or page bodies."""

    return VectorIndexStore(root).status()
