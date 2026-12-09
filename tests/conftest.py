from __future__ import annotations

from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def isolated_runtime_dirs(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("LLM_WIKI_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setenv("LLM_WIKI_DEFAULT_VAULT_ROOT", str(tmp_path / "default-vault"))
