import json
from pathlib import Path


def test_readme_documents_v2_tools_migration_and_rollback():
    text = Path("README.md").read_text(encoding="utf-8")

    for tool in ("wiki_recall", "wiki_get", "wiki_upsert", "wiki_list", "wiki_spec"):
        assert tool in text
    for old, new in (("wiki_status", "wiki_list(include_status=true)"),
                     ("wiki_query", "wiki_recall"), ("wiki_ingest", "wiki_upsert"),
                     ("wiki_archive", "wiki_upsert")):
        assert old in text and new in text
    assert "raw-replace" in text and "不再整树覆盖" in text
    assert "wiki/global/" in text and "wiki/projects/<project>/" in text
    assert "active.sqlite3" in text and "raw.sqlite3" in text and "archive.sqlite3" in text
    assert "先停止 v2 写者" in text and "逐笔对账" in text
    assert "unproven" not in text
    assert "raw/sources/file/" in text
    assert "raw/sources/references/" in text
    assert "raw/sources/projects/" in text


def test_v22_layout_and_repair_plan_contracts_are_documented():
    readme = Path("README.md").read_text(encoding="utf-8")
    glossary = Path("GLOSSARY.md").read_text(encoding="utf-8")
    adr = Path("docs/adr/0021-v22-retrieval-compact-protocol-and-layout-guardrails.md")

    assert readme.startswith("# LLM Wiki MCP\n")
    assert all("wiki/concepts/" in doc and "wiki/entities/systems/" in doc for doc in (readme, glossary))
    assert "layout.entity_categories" in readme
    assert "--emit-repair-plan" in readme and "Vault 之外" in readme
    assert "wiki/_index.md" in readme and "wiki/entities/systems/" in glossary
    assert adr.is_file()


def test_repository_mcp_config_has_no_absolute_paths():
    mcp_json = Path(".vscode/mcp.json")
    if not mcp_json.exists():
        return

    text = mcp_json.read_text(encoding="utf-8")
    config = json.loads(text)
    servers = config.get("servers")
    # .vscode/ is ignored and some local workspaces keep an empty placeholder;
    # README.md is the tracked source of truth for the copyable example.
    if not isinstance(servers, dict) or not servers:
        return
    assert "C:\\" not in text and "D:\\" not in text and "F:\\" not in text
    # server 安装目录通过环境变量引用传入，不硬编码绝对路径
    assert "${env:LLM_WIKI_MCP_DIR}" in text


def test_repository_does_not_ship_vault_sources_yaml():
    assert not Path("rag/sources.yaml").exists()


def test_local_artifact_and_planning_paths_are_ignored():
    text = Path(".gitignore").read_text(encoding="utf-8")

    for pattern in [
        "rag/",
        "docs/plan/",
        "docs/superpowers/",
        ".vscode/",
        ".pytest_cache/",
        ".venv/",
        "*.egg-info/",
    ]:
        assert pattern in text


def test_readme_avoids_machine_specific_python_paths_and_history_notes():
    text = Path("README.md").read_text(encoding="utf-8")

    assert "C:\\Python" not in text
    assert "python.exe -m pip install" not in text
    assert "python -m pip install -e" not in text
    assert "字段名变更" not in text
    assert "related_script_ids" not in text
    assert "related_records" not in text


def test_installation_docs_prefer_uv_commands():
    readme = Path("README.md").read_text(encoding="utf-8")
    claude = Path("CLAUDE.md").read_text(encoding="utf-8")

    combined = readme + "\n" + claude

    assert "uv sync --extra dev" in readme
    assert "uv run pytest" in readme
    assert "LLM_WIKI_VAULT_ROOT" not in readme
    assert "LLM_WIKI_CONFIG_DIR" not in readme

    assert "uv sync --extra dev" in claude
    assert "命令为 `uv run pytest tests/<package>/test_<module>.py`" in claude
    assert "python -m pip install -e" not in combined


def test_readme_documents_supported_v2_cli_and_retires_old_bench():
    readme = Path("README.md").read_text(encoding="utf-8")

    assert "llm-wiki-mcp eval" in readme
    assert "llm-wiki-mcp index build" in readme
    assert "bench" in readme and "不是 CLI 别名" in readme
    assert "raw-replace" in readme
