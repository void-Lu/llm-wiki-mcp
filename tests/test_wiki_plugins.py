from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
import importlib.util
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tomllib
from types import SimpleNamespace
import zipfile
from pathlib import Path
from typing import Any

import pytest
from mcp import ClientSession, StdioServerParameters, stdio_client
from app.instructions import SERVER_INSTRUCTIONS


ROOT = Path(__file__).resolve().parents[1]
BUILDER_PATH = ROOT / "scripts" / "build_wiki_plugins.py"
RUN_CLI_PATH = ROOT / "skills" / "llm-wiki" / "scripts" / "run_cli.py"
HOOK_FILES = {
    "claude": Path("hooks/hooks.json"),
    "copilot": Path("com.github.copilot/hooks/hooks.json"),
    "codex": Path("hooks/hooks.json"),
    "antigravity": Path("hooks.json"),
}
HOSTS = ("codex", "claude", "copilot", "antigravity", "dsh")
MCP_FILENAMES = {
    "codex": "mcp.json",
    "claude": ".mcp.json",
    "copilot": "mcp.json",
    "antigravity": "mcp_config.json",
    "dsh": "mcp.json",
}
MANIFEST_PATHS = {
    "codex": Path(".codex-plugin") / "plugin.json",
    "claude": Path(".claude-plugin") / "plugin.json",
    "copilot": Path("plugin.json"),
    "antigravity": Path("plugin.json"),
    "dsh": Path("package.json"),
}
HOST_ROOT_VARS = {
    "claude": "${CLAUDE_PLUGIN_ROOT}",
    "copilot": "${PLUGIN_ROOT}",
    "antigravity": "${PLUGIN_ROOT}",
    "dsh": "${PLUGIN_ROOT}",
}
SYNTHETIC_VERSION = "2.3.4"
SYNTHETIC_WHEEL = f"llm_wiki_mcp-{SYNTHETIC_VERSION}-py3-none-any.whl"
SYNTHETIC_PACKAGES = ("app", "archive", "common", "engine", "eval", "retrieval", "runtime", "wiki")


def _load_builder() -> Any:
    spec = importlib.util.spec_from_file_location("build_wiki_plugins", BUILDER_PATH)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


BUILDER = _load_builder()
RUN_CLI_SPEC = importlib.util.spec_from_file_location("wiki_run_cli", RUN_CLI_PATH)
assert RUN_CLI_SPEC and RUN_CLI_SPEC.loader
RUN_CLI = importlib.util.module_from_spec(RUN_CLI_SPEC)
RUN_CLI_SPEC.loader.exec_module(RUN_CLI)


def _create_synthetic_wheel(
    dest_dir: Path,
    *,
    version: str = SYNTHETIC_VERSION,
    packages: tuple[str, ...] = SYNTHETIC_PACKAGES,
    extra_entries: dict[str, str] | None = None,
) -> Path:
    dest_dir.mkdir(parents=True, exist_ok=True)
    wheel = dest_dir / f"llm_wiki_mcp-{version}-py3-none-any.whl"
    dist_info = f"llm_wiki_mcp-{version}.dist-info"
    with zipfile.ZipFile(wheel, "w") as archive:
        for pkg in packages:
            archive.writestr(f"{pkg}/__init__.py", "")
        archive.writestr("_build_info.py", 'SCHEMA_VERSION = 1\nREVISION = "a"*40\nDIRTY = False\n')
        archive.writestr(
            f"{dist_info}/METADATA",
            f"Metadata-Version: 2.1\nName: llm-wiki-mcp\nVersion: {version}\n",
        )
        archive.writestr(
            f"{dist_info}/entry_points.txt",
            "[console_scripts]\nllm-wiki-mcp = app.cli:main\nllm-wiki-mcp-server = app.server:main\n",
        )
        for name, content in (extra_entries or {}).items():
            archive.writestr(name, content)
    return wheel


@pytest.fixture
def fixture_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    repo = tmp_path / "repo"
    for pkg in SYNTHETIC_PACKAGES:
        pkg_dir = repo / "src" / pkg
        pkg_dir.mkdir(parents=True)
        (pkg_dir / "__init__.py").write_text("", encoding="utf-8")

    (repo / "src" / "app" / "instructions.py").write_bytes(
        (ROOT / "src" / "app" / "instructions.py").read_bytes()
    )
    skill = repo / "skills" / "llm-wiki"
    shutil.copytree(ROOT / "skills" / "llm-wiki", skill)
    (skill / "__pycache__").mkdir()
    (skill / "__pycache__" / "stale.pyc").write_bytes(b"cache")

    plugins = repo / "plugins"
    plugins.mkdir()
    (plugins / "README.md").write_bytes((ROOT / "plugins" / "README.md").read_bytes())

    for host in HOSTS:
        host_root = repo / "plugins" / "hosts" / host
        host_root.mkdir(parents=True)
        (host_root / "node_modules" / "local-package").mkdir(parents=True)
        (host_root / "node_modules" / "local-package" / "index.js").write_text(
            "local dependency cache", encoding="utf-8"
        )
        (host_root / "__pycache__").mkdir()
        (host_root / "__pycache__" / "stale.pyc").write_bytes(b"cache")
        (host_root / ".ruff_cache").mkdir()
        (host_root / ".ruff_cache" / "stale").write_text("cache", encoding="utf-8")
        (host_root / ".cache").mkdir()
        (host_root / ".cache" / "stale").write_text("cache", encoding="utf-8")
        (host_root / "tests").mkdir()
        (host_root / "tests" / "adapter.test.mjs").write_text("test only", encoding="utf-8")

        manifest_path = host_root / MANIFEST_PATHS[host]
        manifest_path.parent.mkdir(parents=True, exist_ok=True)
        manifest_path.write_text(
            json.dumps(
                {
                    "name": "dsh-llm-wiki" if host == "dsh" else "llm-wiki",
                    "version": "0.0.1",
                    "command": "llm-wiki-mcp-server",
                }
            ),
            encoding="utf-8",
        )
        if host == "dsh":
            (host_root / "README.md").write_text(
                "# DSH v{{VERSION}}\nwheel: {{WHEEL_NAME}}\n", encoding="utf-8"
            )
        if host in HOOK_FILES:
            target = host_root / HOOK_FILES[host]
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(ROOT / "plugins" / "hosts" / host / HOOK_FILES[host], target)
        (host_root / "unrelated.json").write_text(
            '{"command":"llm-wiki-mcp-server","args":["leave-me"]}\n',
            encoding="utf-8",
        )
        stdio_server: dict[str, Any] = {"command": "llm-wiki-mcp-server", "args": []}
        if host in {"codex", "copilot"}:
            stdio_server["type"] = "stdio"
        if host == "codex":
            stdio_server.update(cwd=".")
        (host_root / MCP_FILENAMES[host]).write_text(
            json.dumps(
                {
                    "mcpServers": {
                        "llm-wiki": stdio_server,
                        "remote": {
                            "type": "http",
                            "command": "llm-wiki-mcp-server",
                            "url": "https://example.invalid/mcp",
                        },
                    }
                }
            ),
            encoding="utf-8",
        )

    def _fake_build_wheel(root: Path, work_dir: Path, *, uv_exe: str) -> Path:
        return _create_synthetic_wheel(work_dir)

    def _fake_export_constraints(root: Path, destination: Path, *, uv_exe: str) -> None:
        destination.write_text("mcp==2.0.0\npyyaml==6.0.3\n", encoding="utf-8")

    monkeypatch.setattr(BUILDER, "_build_server_wheel", _fake_build_wheel)
    monkeypatch.setattr(BUILDER, "_export_constraints", _fake_export_constraints)
    return repo


def _build(fixture_repo: Path, output: Path, **kwargs: Any) -> Path:
    return BUILDER.build_plugins(fixture_repo, output, **kwargs)


def test_assembles_five_self_contained_roots_with_bundled_wheel_and_matrix(
    fixture_repo: Path, tmp_path: Path
) -> None:
    output = _build(fixture_repo, tmp_path / "bundle")
    skill_source = ROOT / "skills" / "llm-wiki"

    assert {child.name for child in output.iterdir() if child.is_dir()} == {
        *HOSTS,
        ".agents",
        ".claude-plugin",
    }

    for host in HOSTS:
        host_root = output / host
        packaged_skill = host_root / "skills" / "llm-wiki"
        assert (packaged_skill / "SKILL.md").read_bytes() == (skill_source / "SKILL.md").read_bytes()
        assert {p.name for p in (packaged_skill / "references").glob("*.md")} == {
            "recall-and-read.md", "write-and-organize.md", "shared-spec-vault.md",
            "cli-and-recovery.md", "sync-contract.md", "project-adoption.md",
            "document-migration.md",
        }
        assert not (packaged_skill / "__pycache__").exists()
        assert (packaged_skill / "scripts" / "run_cli.py").is_file()

        openai_yaml = packaged_skill / "agents" / "openai.yaml"
        if host == "codex":
            assert openai_yaml.is_file()
        else:
            assert not openai_yaml.exists()
            assert not (packaged_skill / "agents").exists()
        assert not (host_root / "skills" / "shared-spec-vault").exists()

        assert not (host_root / "node_modules").exists()
        assert not (host_root / "__pycache__").exists()
        assert not (host_root / ".ruff_cache").exists()
        assert not (host_root / ".cache").exists()
        assert not (host_root / "tests").exists()
        assert not (host_root / "CHANGELOG.md").exists()

        assert not (host_root / "session_hook.py").exists()
        assert not list(host_root.rglob("session-guidance.md"))
        assert not list(host_root.rglob("session-guidance-digest.md"))
        assert (host_root / "skills/llm-wiki/scripts/write_policy.json").is_file()
        assert bool(list(host_root.rglob("write_hook.py"))) == (host in HOOK_FILES)
        if host in HOOK_FILES:
            hooks_file = host_root / HOOK_FILES[host]
            assert hooks_file.is_file()
            hook_doc = json.loads(hooks_file.read_text(encoding="utf-8"))
            events = hook_doc["llm-wiki" if host == "antigravity" else "hooks"]
            assert set(events) == {"claude": {"Stop", "SessionEnd"},
                                   "copilot": {"agentStop", "sessionEnd"}}.get(host, {"PostToolUse", "Stop"})
            assert "write_hook.py" in hooks_file.read_text(encoding="utf-8")
        else:
            assert not list(host_root.rglob("hooks.json"))
            assert not list(host_root.rglob("hooks"))
        if host == "dsh":
            assert (host_root / "instructions.txt").read_text(encoding="utf-8") == SERVER_INSTRUCTIONS

        readme = (host_root / "README.md").read_text(encoding="utf-8")
        assert SYNTHETIC_VERSION in readme
        assert SYNTHETIC_WHEEL in readme
        assert "{{VERSION}}" not in readme
        assert "{{WHEEL_NAME}}" not in readme

        assert (host_root / "server" / SYNTHETIC_WHEEL).is_file()
        constraints_text = (host_root / "server" / "constraints.txt").read_text(encoding="utf-8")
        assert "mcp==2.0.0" in constraints_text

        mcp_raw = (host_root / MCP_FILENAMES[host]).read_text(encoding="utf-8")
        assert "C:\\" not in mcp_raw and "C:/" not in mcp_raw
        mcp_config = json.loads(mcp_raw)
        root_var = HOST_ROOT_VARS.get(host, ".")
        expected_args = [
            "--python",
            ">=3.11",
            "--with-requirements",
            f"{root_var}/server/constraints.txt",
            "--from",
            f"{root_var}/server/{SYNTHETIC_WHEEL}",
            "llm-wiki-mcp-server",
        ]
        server = mcp_config["mcpServers"]["llm-wiki"]
        assert server["command"] == "uvx"
        assert server["args"] == expected_args
        assert "--no-python-downloads" not in server["args"]
        if host in {"codex", "copilot"}:
            assert server["type"] == "stdio"
        if host == "codex":
            assert server["cwd"] == "."

        assert mcp_config["mcpServers"]["remote"]["command"] == "llm-wiki-mcp-server"
        assert (host_root / "unrelated.json").read_text(encoding="utf-8") == (
            '{"command":"llm-wiki-mcp-server","args":["leave-me"]}\n'
        )
        manifest = json.loads((host_root / MANIFEST_PATHS[host]).read_text(encoding="utf-8"))
        assert manifest["version"] == SYNTHETIC_VERSION
        assert manifest["command"] == "llm-wiki-mcp-server"

    codex_marketplace = json.loads(
        (output / ".agents" / "plugins" / "marketplace.json").read_text(encoding="utf-8")
    )
    assert codex_marketplace == {
        "name": "llm-wiki-local",
        "plugins": [
            {
                "name": "llm-wiki",
                "version": SYNTHETIC_VERSION,
                "source": {"source": "local", "path": "./codex"},
            }
        ],
    }
    claude_marketplace = json.loads(
        (output / ".claude-plugin" / "marketplace.json").read_text(encoding="utf-8")
    )
    assert claude_marketplace == {
        "name": "llm-wiki-local",
        "owner": {"name": "LLM Wiki MCP"},
        "plugins": [
            {
                "name": "llm-wiki",
                "version": SYNTHETIC_VERSION,
                "source": "./claude",
            }
        ],
    }


def test_wheel_whitelist_rejects_unexpected_top_level_package(
    fixture_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _dirty_wheel(root: Path, work_dir: Path, *, uv_exe: str) -> Path:
        return _create_synthetic_wheel(
            work_dir,
            extra_entries={"codegraph/__init__.py": "# stale deleted package\n"},
        )

    monkeypatch.setattr(BUILDER, "_build_server_wheel", _dirty_wheel)
    with pytest.raises(BUILDER.BuildError, match="codegraph"):
        _build(fixture_repo, tmp_path / "bad-wheel")
    assert not (tmp_path / "bad-wheel").exists()


@pytest.mark.slow
def test_builder_rejects_dirty_git_tree_by_default_and_allows_override(
    fixture_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("LLM_WIKI_BUILD_DIRTY", raising=False)
    subprocess.run(["git", "init", "-q"], cwd=fixture_repo, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.invalid"], cwd=fixture_repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=fixture_repo, check=True)
    subprocess.run(["git", "add", "."], cwd=fixture_repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=fixture_repo, check=True)

    # Clean tree succeeds by default
    clean_out = _build(fixture_repo, tmp_path / "clean")
    assert clean_out.is_dir()

    # Dirty tree is rejected by default
    (fixture_repo / "plugins" / "README.md").write_text("# modified {{VERSION}} {{WHEEL_NAME}}\n", encoding="utf-8")
    with pytest.raises(BUILDER.BuildError, match="uncommitted changes"):
        _build(fixture_repo, tmp_path / "dirty-blocked")
    assert not (tmp_path / "dirty-blocked").exists()

    # Explicit --allow-dirty succeeds
    dirty_out = _build(fixture_repo, tmp_path / "dirty-allowed", allow_dirty=True)
    assert dirty_out.is_dir()

    # Environment dirty flag is also honored
    monkeypatch.setenv("LLM_WIKI_BUILD_DIRTY", "true")
    with pytest.raises(BUILDER.BuildError, match="LLM_WIKI_BUILD_DIRTY"):
        _build(fixture_repo, tmp_path / "env-dirty-blocked")


def test_all_host_manifests_match_package_version() -> None:
    package = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    version = tomllib.loads(package)["project"]["version"]
    assert version == "2.5.4"
    for host in HOSTS:
        manifest = json.loads((ROOT / "plugins" / "hosts" / host / MANIFEST_PATHS[host])
                              .read_text(encoding="utf-8"))
        assert manifest["version"] == version, host


def test_skill_router_links_all_references_and_uses_one_2_3_0_entrypoint() -> None:
    skill_root = ROOT / "skills" / "llm-wiki"
    skill = (skill_root / "SKILL.md").read_text(encoding="utf-8")
    assert len(skill.splitlines()) <= 25
    links = re.findall(r"\[[^]]+\]\(([^)]+)\)", skill)
    assert len(links) == 4
    assert all((skill_root / link).is_file() for link in links)
    assert {path.name for path in (skill_root / "references").glob("*.md")} == {
        "recall-and-read.md", "write-and-organize.md", "shared-spec-vault.md",
        "cli-and-recovery.md", "sync-contract.md", "project-adoption.md",
        "document-migration.md",
    }
    assert not (ROOT / "skills" / "shared-spec-vault").exists()
    assert "2.2.1" not in (ROOT / "README.md").read_text(encoding="utf-8").splitlines()[0]
    assert len(SERVER_INSTRUCTIONS.split()) <= 60
    recall = (skill_root / "references" / "recall-and-read.md").read_text(encoding="utf-8")
    assert "`raw_fallback` defaults to `auto`" in recall
    assert '`scope="active"`' in recall and '`scope="raw"`' in recall and '`scope="archive"`' in recall
    shared = (skill_root / "references" / "shared-spec-vault.md").read_text(encoding="utf-8")
    assert "bot:Manager" not in shared and "dev-project-doc-steward" not in shared


def test_run_cli_resolves_bundled_wheel_and_falls_back_to_path(tmp_path: Path) -> None:
    plugin = tmp_path / "plugin"
    script = plugin / "skills" / "llm-wiki" / "scripts" / "run_cli.py"
    server = plugin / "server"
    server.mkdir(parents=True)
    wheel = server / "llm_wiki_mcp-2.5.1-py3-none-any.whl"
    wheel.touch()
    constraints = server / "constraints.txt"
    constraints.touch()
    command, error = RUN_CLI.resolve_command(
        ["status", "--vault", "docs"],
        script_path=script,
        which=lambda name: f"/bin/{name}",
    )
    assert error is None
    assert command == [
        "/bin/uvx", "--python", ">=3.11", "--with-requirements", str(constraints),
        "--from", str(wheel), "llm-wiki-mcp", "status", "--vault", "docs",
    ]
    fallback, error = RUN_CLI.resolve_command(
        ["status"], script_path=tmp_path / "run_cli.py",
        which=lambda name: "/bin/llm-wiki-mcp" if name == "llm-wiki-mcp" else None,
    )
    assert error is None and fallback == ["/bin/llm-wiki-mcp", "status"]


def test_run_cli_rejects_missing_launcher_and_unsafe_commands() -> None:
    for args in ([], ["server"], ["unknown"]):
        result, error = RUN_CLI.validate_gate(args)
        assert result is None and error
    result, error = RUN_CLI.validate_gate(["archive", "purge", "--archive-id", "old"])
    assert result is None and "irreversible" in error
    result, error = RUN_CLI.validate_gate(
        ["archive", "purge", "--archive-id", "old", "--confirm-destructive"]
    )
    assert error is None
    assert result == ["archive", "purge", "--archive-id", "old", "--authorize"]


def test_run_cli_lint_checks_configured_vault_path_without_marker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    vault = tmp_path / "configured-vault"
    (config_dir / "config.yaml").write_text(
        f"default_vault: docs\nvaults:\n  docs:\n    root: {vault}\n", encoding="utf-8"
    )
    monkeypatch.setenv("LLM_WIKI_CONFIG_DIR", str(config_dir))
    monkeypatch.delenv("LLM_WIKI_DEFAULT_VAULT_ROOT", raising=False)
    result, error = RUN_CLI.validate_gate(["lint", "--out", str(vault / "report.json")])
    assert result is None and "outside the target Vault" in error


@pytest.mark.parametrize("option", ["--out", "--out="])
def test_run_cli_lint_output_forms_block_paths_inside_vault(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, option: str
) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    monkeypatch.setenv("LLM_WIKI_DEFAULT_VAULT_ROOT", str(vault))
    out = str(vault / "report.json")
    args = ["lint", "--emit-repair-plan", option, out] if option == "--out" else ["lint", "--emit-repair-plan", f"--out={out}"]
    result, error = RUN_CLI.validate_gate(args)
    assert result is None
    assert error == "lint --out must be outside the target Vault"


@pytest.mark.parametrize(
    "args",
    [
        ["lint", "--out", "outside-a.json", "--out", "outside-b.json"],
        ["lint", "--out=outside-a.json", "--out", "outside-b.json"],
        ["lint", "--out=outside-a.json", "--out=outside-b.json"],
    ],
)
def test_run_cli_rejects_duplicate_lint_output_paths(args: list[str]) -> None:
    result, error = RUN_CLI.validate_gate(args)
    assert result is None
    assert error == "lint accepts only one --out path"


def test_run_cli_rejects_missing_lint_output_value() -> None:
    for args in (["lint", "--out"], ["lint", "--out="]):
        result, error = RUN_CLI.validate_gate(args)
        assert result is None
        assert error == "lint --out requires a path"


@pytest.mark.skipif(os.name != "nt", reason="Windows extended path syntax")
def test_run_cli_rejects_extended_path_inside_explicit_vault(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    extended_root = "\\\\?\\" + str(vault.resolve())
    extended_output = "\\\\?\\" + str((vault / "report.json").resolve())

    result, error = RUN_CLI.validate_gate([
        "spec", "export", "--root", extended_root, "--out", extended_output,
    ])

    assert result is None
    assert error == "spec export --out must be outside the target Vault"


def test_run_cli_falls_back_when_script_path_is_too_shallow() -> None:
    command, error = RUN_CLI.resolve_command(
        ["status"],
        script_path=Path("C:/run_cli.py"),
        which=lambda name: "llm-wiki-mcp.exe" if name == "llm-wiki-mcp" else None,
    )
    assert error is None
    assert command == ["llm-wiki-mcp.exe", "status"]


def test_run_cli_uses_platform_config_fallback_when_config_dir_is_empty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    if os.name == "nt":
        config_dir = tmp_path / "appdata"
        monkeypatch.setenv("APPDATA", str(config_dir))
    elif sys.platform == "darwin":
        monkeypatch.setattr(RUN_CLI.Path, "home", lambda: home)
        config_dir = home / "Library" / "Application Support"
    else:
        config_dir = tmp_path / "xdg"
        monkeypatch.setenv("XDG_CONFIG_HOME", str(config_dir))
    config = config_dir / "llm-wiki-mcp" / "config.yaml"
    config.parent.mkdir(parents=True)
    vault = tmp_path / "configured-vault"
    config.write_text(f"vaults:\n  docs:\n    root: {vault}\n", encoding="utf-8")
    monkeypatch.delenv("LLM_WIKI_DEFAULT_VAULT_ROOT", raising=False)
    monkeypatch.setenv("LLM_WIKI_CONFIG_DIR", "")
    assert RUN_CLI._configured_vault_roots() == [vault.resolve()]


@pytest.mark.parametrize(
    ("os_name", "platform", "environment", "fallback"),
    [
        ("nt", "win32", "APPDATA", Path("AppData/Roaming")),
        ("posix", "linux", "XDG_CONFIG_HOME", Path(".config")),
        ("posix", "darwin", None, Path("Library/Application Support")),
    ],
)
def test_run_cli_empty_platform_config_environment_uses_home_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, os_name: str, platform: str,
    environment: str | None, fallback: Path,
) -> None:
    home = tmp_path / "home"
    config = home / fallback / "llm-wiki-mcp" / "config.yaml"
    config.parent.mkdir(parents=True)
    vault = tmp_path / "configured-vault"
    config.write_text(f"vaults:\n  docs:\n    root: {vault}\n", encoding="utf-8")
    monkeypatch.setattr(RUN_CLI, "os", SimpleNamespace(name=os_name, environ=os.environ))
    monkeypatch.setattr(RUN_CLI, "sys", SimpleNamespace(platform=platform))
    monkeypatch.setattr(RUN_CLI.Path, "home", lambda: home)
    if environment:
        monkeypatch.setenv(environment, "")
    monkeypatch.setenv("LLM_WIKI_CONFIG_DIR", "")
    monkeypatch.delenv("LLM_WIKI_DEFAULT_VAULT_ROOT", raising=False)

    assert RUN_CLI._configured_vault_roots() == [vault.resolve()]


def test_run_cli_resolves_default_vault_and_ignores_yaml_comments(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "not-canonical" / ".."
    monkeypatch.setattr(RUN_CLI.Path, "home", lambda: home)
    monkeypatch.delenv("LLM_WIKI_CONFIG_DIR", raising=False)
    monkeypatch.delenv("LLM_WIKI_DEFAULT_VAULT_ROOT", raising=False)
    if os.name == "nt":
        monkeypatch.setenv("APPDATA", str(tmp_path / "missing-appdata"))
    else:
        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "missing-config"))
    assert RUN_CLI._configured_vault_roots() == [(home / "Documents" / "llm-wiki-vault").resolve()]

    config_dir = tmp_path / "yaml-config"
    config_dir.mkdir()
    vault = tmp_path / "real-vault"
    comment_vault = tmp_path / "comment-vault"
    (config_dir / "config.yaml").write_text(
        f"# root: {comment_vault}\nvaults:\n  docs:\n    root: {vault} # configured root\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("LLM_WIKI_CONFIG_DIR", str(config_dir))
    assert RUN_CLI._configured_vault_roots() == [vault.resolve()]


@pytest.mark.parametrize(
    ("relative", "asset"),
    [
        (Path("skills/llm-wiki"), "directory"),
        (Path("nested/session-guidance-digest.md"), "file"),
        (Path("nested/hooks"), "directory"),
        (Path("nested/hooks/hooks.json"), "file"),
        (Path("nested/session_hook.py"), "file"),
    ],
)
def test_builder_rejects_colliding_skill_and_nested_hook_assets(
    fixture_repo: Path, tmp_path: Path, relative: Path, asset: str
) -> None:
    template = fixture_repo / "plugins" / "hosts" / "copilot" / relative
    if asset == "directory":
        template.mkdir(parents=True)
    else:
        template.parent.mkdir(parents=True, exist_ok=True)
        template.write_text("old hook", encoding="utf-8")
    with pytest.raises(BUILDER.BuildError, match="reserved shared output|forbidden hook asset"):
        _build(fixture_repo, tmp_path / "rejected")
    assert not (tmp_path / "rejected").exists()


@pytest.mark.parametrize("output_exists", [False, True])
def test_builder_preserves_existing_output_directory(
    fixture_repo: Path, tmp_path: Path, output_exists: bool
) -> None:
    output = tmp_path / "existing"
    if output_exists:
        output.mkdir()
        sentinel = output / "keep.txt"
        sentinel.write_text("keep", encoding="utf-8")
    else:
        output.mkdir()

    with pytest.raises(BUILDER.BuildError, match="output directory already exists"):
        _build(fixture_repo, output)
    if output_exists:
        assert (output / "keep.txt").read_text(encoding="utf-8") == "keep"
        assert sorted(path.name for path in output.iterdir()) == ["keep.txt"]
    else:
        assert list(output.iterdir()) == []


def test_builder_removes_only_its_staging_tree_after_failure(
    fixture_repo: Path, tmp_path: Path
) -> None:
    bad_config = fixture_repo / "plugins" / "hosts" / "dsh" / MCP_FILENAMES["dsh"]
    bad_config.write_text("not json", encoding="utf-8")
    output = tmp_path / "failed-bundle"

    with pytest.raises(BUILDER.BuildError, match="invalid MCP config"):
        _build(fixture_repo, output)

    assert not output.exists()
    assert list(tmp_path.glob(".failed-bundle.stage-*")) == []


def test_builder_force_replaces_existing_directory_atomically_and_preserves_on_failure(
    fixture_repo: Path, tmp_path: Path
) -> None:
    output = tmp_path / "fixed-bundle"
    output.mkdir()
    (output / "stale.txt").write_text("old", encoding="utf-8")

    # --force replaces existing directory cleanly
    rebuilt = _build(fixture_repo, output, force=True)
    assert rebuilt == output
    assert not (output / "stale.txt").exists()
    assert (output / "codex" / ".codex-plugin" / "plugin.json").is_file()
    assert list(tmp_path.glob(".fixed-bundle.old-*")) == []

    # Failed build with --force leaves previous output intact
    (fixture_repo / "plugins" / "hosts" / "dsh" / MCP_FILENAMES["dsh"]).write_text(
        "not json", encoding="utf-8"
    )
    with pytest.raises(BUILDER.BuildError, match="invalid MCP config"):
        _build(fixture_repo, output, force=True)
    assert (output / "codex" / ".codex-plugin" / "plugin.json").is_file()
    assert list(tmp_path.glob(".fixed-bundle.stage-*")) == []


def test_cli_accepts_output_dir_allow_dirty_force_and_stdio_verification() -> None:
    default = BUILDER.parse_args(["--output-dir", "out"])
    assert default.output_dir == Path("out")
    assert default.allow_dirty is False
    assert default.force is False
    assert default.verify_stdio is False

    allowed = BUILDER.parse_args(["--output-dir", "out", "--allow-dirty", "--force"])
    assert allowed.allow_dirty is True
    assert allowed.force is True
    verified = BUILDER.parse_args(["--output-dir", "out", "--verify-stdio"])
    assert verified.verify_stdio is True

    with pytest.raises(SystemExit):
        BUILDER.parse_args(["--output-dir", "out", "--server-command", "custom-server"])
    with pytest.raises(SystemExit):
        BUILDER.parse_args(["--output-dir", "out", "--server-arg", "--flag"])


def test_builder_runs_stdio_verification_before_publishing(
    fixture_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[Path] = []

    def verify(bundle_root: Path) -> None:
        assert (bundle_root / "codex" / "server").is_dir()
        seen.append(bundle_root)

    monkeypatch.setattr(BUILDER, "_verify_stdio", verify)
    output = _build(fixture_repo, tmp_path / "verified-bundle", verify_stdio=True)

    assert len(seen) == 1
    assert output.is_dir()


def test_stdio_server_invocation_uses_relative_args_and_plugin_cwd(
    tmp_path: Path,
) -> None:
    bundle = tmp_path / "bundle with spaces"
    config = bundle / "codex" / "mcp.json"
    config.parent.mkdir(parents=True)
    config.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "llm-wiki": {
                        "command": "uvx",
                        "args": ["--from", "./server/app.whl", "server"],
                        "cwd": ".",
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    command, args, cwd = BUILDER._stdio_server_invocation(bundle)

    assert command == "uvx"
    assert args == ["--from", "./server/app.whl", "server"]
    assert cwd == config.parent


def test_stdio_server_invocation_rejects_invalid_mcp_config(tmp_path: Path) -> None:
    config = tmp_path / "codex" / "mcp.json"
    config.parent.mkdir()
    config.write_text("not json", encoding="utf-8")

    with pytest.raises(BUILDER.BuildError, match="invalid bundled Codex MCP config"):
        BUILDER._stdio_server_invocation(tmp_path)


def _patch_stdio_sdk(
    monkeypatch: pytest.MonkeyPatch,
    *,
    server_info: object,
    tool_names: list[str],
    instructions: str = SERVER_INSTRUCTIONS,
    initialize_error: Exception | None = None,
) -> None:
    import mcp

    @asynccontextmanager
    async def fake_stdio_client(_params):
        yield object(), object()

    class FakeSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def initialize(self):
            if initialize_error:
                raise initialize_error
            return SimpleNamespace(server_info=server_info, instructions=instructions)

        async def list_tools(self):
            return SimpleNamespace(tools=[SimpleNamespace(name=name) for name in tool_names])

    monkeypatch.setattr(mcp, "StdioServerParameters", lambda **kwargs: SimpleNamespace(**kwargs))
    monkeypatch.setattr(mcp, "stdio_client", fake_stdio_client)
    monkeypatch.setattr(mcp, "ClientSession", lambda *_args: FakeSession())


def test_verify_stdio_rejects_missing_server_info_and_tool_list_mismatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bundle = tmp_path / "bundle"
    config = bundle / "codex" / "mcp.json"
    config.parent.mkdir(parents=True)
    config.write_text(
        json.dumps({"mcpServers": {"llm-wiki": {"command": "uvx", "args": [], "cwd": "."}}}),
        encoding="utf-8",
    )
    dsh_dir = bundle / "dsh"
    dsh_dir.mkdir()
    (dsh_dir / "instructions.txt").write_text(SERVER_INSTRUCTIONS, encoding="utf-8")
    tool_names = sorted(BUILDER.CORE_TOOLS)

    _patch_stdio_sdk(monkeypatch, server_info=None, tool_names=tool_names)
    with pytest.raises(BUILDER.BuildError, match="no server_info.name"):
        BUILDER._verify_stdio(bundle)

    _patch_stdio_sdk(
        monkeypatch,
        server_info=SimpleNamespace(name="llm-wiki-mcp"),
        tool_names=[*tool_names, "wiki_extra"],
    )
    with pytest.raises(BUILDER.BuildError, match="tools/list mismatch"):
        BUILDER._verify_stdio(bundle)

    _patch_stdio_sdk(
        monkeypatch,
        server_info=SimpleNamespace(name="llm-wiki-mcp"),
        tool_names=tool_names,
        instructions="stale host instructions",
    )
    with pytest.raises(BUILDER.BuildError, match="instructions differ"):
        BUILDER._verify_stdio(bundle)


def test_verify_stdio_wraps_unexpected_sdk_errors(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = tmp_path / "codex" / "mcp.json"
    config.parent.mkdir()
    config.write_text(
        json.dumps({"mcpServers": {"llm-wiki": {"command": "uvx", "args": [], "cwd": "."}}}),
        encoding="utf-8",
    )
    _patch_stdio_sdk(
        monkeypatch,
        server_info=None,
        tool_names=[],
        initialize_error=RuntimeError("transport failed"),
    )

    with pytest.raises(BUILDER.BuildError, match="stdio verification failed: transport failed"):
        BUILDER._verify_stdio(tmp_path)


def test_stdio_verification_failure_preserves_old_output_and_cleans_stage(
    fixture_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    output = tmp_path / "existing-bundle"
    output.mkdir()
    sentinel = output / "keep.txt"
    sentinel.write_text("old", encoding="utf-8")

    def fail(_bundle_root: Path) -> None:
        raise BUILDER.BuildError("stdio verification failed")

    monkeypatch.setattr(BUILDER, "_verify_stdio", fail)
    with pytest.raises(BUILDER.BuildError, match="stdio verification failed"):
        _build(fixture_repo, output, force=True, verify_stdio=True)

    assert sentinel.read_text(encoding="utf-8") == "old"
    assert sorted(path.name for path in output.iterdir()) == ["keep.txt"]
    assert list(tmp_path.glob(".existing-bundle.stage-*")) == []
    assert list(tmp_path.glob(".existing-bundle.old-*")) == []


@pytest.fixture(scope="module")
def real_bundle(tmp_path_factory: pytest.TempPathFactory) -> Path:
    base = tmp_path_factory.mktemp("real plugin bundle with spaces")
    return BUILDER.build_plugins(ROOT, base / "wiki plugins", allow_dirty=True)


@pytest.mark.slow
@pytest.mark.packaging
def test_real_repo_bundle_wheel_and_constraints_are_clean(real_bundle: Path) -> None:
    project_version = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))[
        "project"
    ]["version"]
    expected_wheel = f"llm_wiki_mcp-{project_version}-py3-none-any.whl"
    expected_packages = {
        child.name
        for child in (ROOT / "src").iterdir()
        if child.is_dir() and (child / "__init__.py").is_file()
    }

    for host in HOSTS:
        host_root = real_bundle / host
        wheel = host_root / "server" / expected_wheel
        assert wheel.is_file()
        constraints = (host_root / "server" / "constraints.txt").read_text(encoding="utf-8")
        assert "mcp==" in constraints
        assert "pyyaml==" in constraints
        assert "sentence-transformers" not in constraints
        assert "numpy" not in constraints
        assert "onnxruntime" not in constraints
        assert "pytest==" not in constraints
        assert "ruff==" not in constraints

        manifest = json.loads((host_root / MANIFEST_PATHS[host]).read_text(encoding="utf-8"))
        assert manifest["version"] == project_version

    codex_root = real_bundle / "codex"
    codex_manifest = json.loads(
        (codex_root / ".codex-plugin" / "plugin.json").read_text(encoding="utf-8")
    )
    assert codex_manifest["mcpServers"] == "./mcp.json"
    assert not (codex_root / "plugin.json").exists()
    assert "hooks" not in codex_manifest
    for host in HOSTS:
        host_root = real_bundle / host
        assert not list(host_root.rglob("session_hook.py"))
        assert not list(host_root.rglob("session-guidance.md"))
        assert not list(host_root.rglob("session-guidance-digest.md"))
        assert (host_root / "skills/llm-wiki/scripts/write_policy.json").is_file()
        assert bool(list(host_root.rglob("write_hook.py"))) == (host in HOOK_FILES)
        if host in HOOK_FILES:
            hooks_file = host_root / HOOK_FILES[host]
            assert hooks_file.is_file()
            hook_doc = json.loads(hooks_file.read_text(encoding="utf-8"))
            events = hook_doc["llm-wiki" if host == "antigravity" else "hooks"]
            assert set(events) == {"claude": {"Stop", "SessionEnd"},
                                   "copilot": {"agentStop", "sessionEnd"}}.get(host, {"PostToolUse", "Stop"})
        else:
            assert not list(host_root.rglob("hooks.json"))
            assert not list(host_root.rglob("hooks"))
        assert (host_root / "skills" / "llm-wiki" / "SKILL.md").is_file()
        assert not (host_root / "skills" / "shared-spec-vault").exists()
    assert (real_bundle / "dsh" / "instructions.txt").read_text(encoding="utf-8") == SERVER_INSTRUCTIONS

    wheel_path = real_bundle / "codex" / "server" / expected_wheel
    with zipfile.ZipFile(wheel_path) as archive:
        top_level = {name.split("/", 1)[0] for name in archive.namelist() if name}
    assert top_level == expected_packages | {
        "_build_info.py",
        f"llm_wiki_mcp-{project_version}.dist-info",
    }
    assert "codegraph" not in top_level
    assert "tests" not in top_level


def test_source_host_manifests_match_project_version() -> None:
    project_version = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))[
        "project"
    ]["version"]
    for host in HOSTS:
        manifest = json.loads((ROOT / "plugins" / "hosts" / host / MANIFEST_PATHS[host]).read_text(
            encoding="utf-8"
        ))
        assert manifest["version"] == project_version
    for path in (ROOT / "plugins" / "hosts").rglob("*"):
        assert path.name != "session_hook.py"
        rel = path.relative_to(ROOT / "plugins" / "hosts")
        host = rel.parts[0]
        if path.name == "hooks.json":
            assert host in HOOK_FILES and rel == Path(host) / HOOK_FILES[host]
            hook_doc = json.loads(path.read_text(encoding="utf-8"))
            events = hook_doc["llm-wiki" if host == "antigravity" else "hooks"]
            assert set(events) == {"claude": {"Stop", "SessionEnd"},
                                   "copilot": {"agentStop", "sessionEnd"}}.get(host, {"PostToolUse", "Stop"})
        if path.name == "hooks" and path.is_dir():
            assert host in HOOK_FILES and rel == Path(host) / HOOK_FILES[host].parent


@pytest.mark.slow
@pytest.mark.packaging
def test_bundled_wheel_imports_isolated_with_five_tools_and_no_vector_stack(
    real_bundle: Path, tmp_path: Path
) -> None:
    probe = tmp_path / "wheel_probe.py"
    probe.write_text(
        "import sys\n"
        "wheel = sys.argv[1]\n"
        "sys.path.insert(0, wheel)\n"
        "import app, app.server\n"
        "assert str(app.__file__).startswith(wheel + '/') or str(app.__file__).startswith(wheel + '\\\\')\n"
        "assert set(app.server._handlers) == {'wiki_recall', 'wiki_get', 'wiki_upsert', 'wiki_list', 'wiki_spec'}\n"
        "assert not any(name.startswith(('sentence_transformers', 'onnxruntime', 'numpy')) for name in sys.modules)\n",
        encoding="utf-8",
    )
    for host in HOSTS:
        wheel = next((real_bundle / host / "server").glob("*.whl"))
        result = subprocess.run(
            [sys.executable, "-I", str(probe), str(wheel)],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert result.returncode == 0, f"{host}: {result.stderr or result.stdout}"


@pytest.mark.slow
@pytest.mark.packaging
def test_installed_codex_plugin_discovers_exact_five_tools(real_bundle: Path, tmp_path: Path) -> None:
    codex = shutil.which("codex")
    if codex is None:
        pytest.skip("Codex CLI is required for native plugin verification")

    codex_config = tmp_path / "codex home"
    codex_config.mkdir()
    env = os.environ | {"CODEX_HOME": str(codex_config)}
    for args in (
        ["plugin", "marketplace", "add", str(real_bundle)],
        ["plugin", "add", "llm-wiki@llm-wiki-local"],
    ):
        result = subprocess.run(
            [codex, *args], cwd=tmp_path, env=env, capture_output=True, text=True, timeout=30
        )
        assert result.returncode == 0, result.stderr

    async def exercise() -> None:
        process = await asyncio.create_subprocess_exec(
            codex, "app-server", "--listen", "stdio://", cwd=tmp_path, env=env,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        assert process.stdin is not None and process.stdout is not None

        async def request(method: str, params: dict[str, Any] | None = None) -> Any:
            # Requests are sequential, so the same ID can be reused after each reply.
            message: dict[str, Any] = {"method": method}
            if params is not None:
                message.update(id=1, params=params)
            process.stdin.write(json.dumps(message).encode() + b"\n")
            await process.stdin.drain()
            if params is None:
                return None
            while line := await process.stdout.readline():
                reply = json.loads(line)
                if reply.get("id") == 1:
                    assert "error" not in reply, reply
                    return reply["result"]
            pytest.fail(f"Codex app-server closed before answering {method}")

        try:
            await request("initialize", {
                "clientInfo": {"name": "llm-wiki-plugin-test", "version": "1"},
                "capabilities": {"experimentalApi": True},
            })
            await request("initialized")
            thread = await request("thread/start", {"cwd": str(tmp_path), "ephemeral": True})
            thread_id = thread["thread"]["id"]
            status = await request("mcpServerStatus/list", {
                "threadId": thread_id, "serverName": "llm-wiki", "detail": "toolsAndAuthOnly",
            })
            assert len(status["data"]) == 1, status
            assert set(status["data"][0]["tools"]) == BUILDER.CORE_TOOLS
        finally:
            process.stdin.close()
            try:
                await asyncio.wait_for(process.wait(), timeout=5)
            except TimeoutError:
                process.kill()
                await process.wait()

    asyncio.run(asyncio.wait_for(exercise(), timeout=45))


def _expand_host_mcp(host_root: Path, host: str) -> tuple[str, list[str]]:
    mcp_config = json.loads((host_root / MCP_FILENAMES[host]).read_text(encoding="utf-8"))
    server = mcp_config["mcpServers"]["llm-wiki"]
    if host == "codex":
        return server["command"], server["args"]
    root_var = HOST_ROOT_VARS[host]
    root_str = str(host_root)
    command = server["command"].replace(root_var, root_str)
    args = [arg.replace(root_var, root_str) for arg in server["args"]]
    return command, args


@pytest.mark.slow
@pytest.mark.packaging
def test_bundled_stdio_server_handshake_and_concurrent_writes(
    real_bundle: Path, tmp_path: Path
) -> None:
    vault = tmp_path / "vault with spaces"
    vault.mkdir()
    isolated_env = os.environ | {
        "LLM_WIKI_CONFIG_DIR": str(tmp_path / "config dir"),
    }

    # Initialize vault via bundled wheel CLI (also warms uvx cache)
    codex_root = real_bundle / "codex"
    wheel = next((codex_root / "server").glob("*.whl"))
    constraints = codex_root / "server" / "constraints.txt"
    uvx = shutil.which("uvx") or "uvx"
    init_res = subprocess.run(
        [
            uvx,
            "--python",
            ">=3.11",
            "--with-requirements",
            str(constraints),
            "--from",
            str(wheel),
            "llm-wiki-mcp",
            "init",
            "--vault",
            "bundled-smoke",
            "--root",
            str(vault),
            "--default",
        ],
        cwd=tmp_path,
        env=isolated_env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert init_res.returncode == 0, init_res.stderr or init_res.stdout
    index_res = subprocess.run(
        [uvx, "--python", ">=3.11", "--with-requirements", str(constraints), "--from", str(wheel),
         "llm-wiki-mcp", "index", "build", "--root", str(vault)],
        cwd=tmp_path, env=isolated_env, capture_output=True, text=True, timeout=120, check=False,
    )
    assert index_res.returncode == 0, index_res.stderr or index_res.stdout

    async def _exercise() -> None:
        # 1. Verify every host's expanded MCP command completes stdio handshake and lists five tools.
        for host in HOSTS:
            command, args = _expand_host_mcp(real_bundle / host, host)
            params = StdioServerParameters(
                command=command,
                args=args,
                env=isolated_env,
                cwd=real_bundle / host if host == "codex" else tmp_path,
            )
            async with stdio_client(params) as (read, write), ClientSession(
                read, write
            ) as session:
                init = await session.initialize()
                assert init.server_info.name
                assert {tool.name for tool in (await session.list_tools()).tools} == BUILDER.CORE_TOOLS
                res = await session.call_tool("wiki_list", {"vault": "bundled-smoke", "include_status": True})
                assert not res.is_error, res.content
                data = res.structured_content or json.loads(res.content[0].text)
                assert data["ok"] is True
                assert data["status"]["page_count"] >= 1

        # 2. Verify two concurrent bundled server processes can write to the same vault
        cmd_a, args_a = _expand_host_mcp(real_bundle / "claude", "claude")
        cmd_b, args_b = _expand_host_mcp(real_bundle / "copilot", "copilot")
        params_a = StdioServerParameters(command=cmd_a, args=args_a, env=isolated_env, cwd=tmp_path)
        params_b = StdioServerParameters(command=cmd_b, args=args_b, env=isolated_env, cwd=tmp_path)

        async with (
            stdio_client(params_a) as (ra, wa),
            ClientSession(ra, wa) as session_a,
            stdio_client(params_b) as (rb, wb),
            ClientSession(rb, wb) as session_b,
        ):
            await asyncio.gather(session_a.initialize(), session_b.initialize())
            res_a, res_b = await asyncio.gather(
                session_a.call_tool(
                    "wiki_upsert",
                    {"vault": "bundled-smoke", "ops": [{"op": "upsert_page", "title": "Concurrent Write A",
                     "slug": "proc-a-note", "type": "knowledge", "expected_absent": True,
                     "content": "Written by host process A."}]},
                ),
                session_b.call_tool(
                    "wiki_upsert",
                    {"vault": "bundled-smoke", "ops": [{"op": "upsert_page", "title": "Concurrent Write B",
                     "slug": "proc-b-note", "type": "knowledge", "expected_absent": True,
                     "content": "Written by host process B."}]},
                ),
            )
            assert not res_a.is_error, res_a.content
            assert not res_b.is_error, res_b.content
            data_a = res_a.structured_content or json.loads(res_a.content[0].text)
            data_b = res_b.structured_content or json.loads(res_b.content[0].text)
            assert data_a["ok"] is True, data_a
            assert data_b["ok"] is True, data_b
            assert (vault / "wiki/concepts/proc-a-note.md").is_file()
            assert (vault / "wiki/concepts/proc-b-note.md").is_file()

    asyncio.run(asyncio.wait_for(_exercise(), timeout=180))


@pytest.mark.slow
@pytest.mark.packaging
def test_bundled_server_zero_config_auto_creates_default_vault(
    real_bundle: Path, tmp_path: Path
) -> None:
    """Fresh environment with no init auto-bootstraps the default vault."""

    default_vault = tmp_path / "Documents" / "llm-wiki-vault"
    config_dir = tmp_path / "fresh config"
    isolated_env = os.environ | {
        "LLM_WIKI_CONFIG_DIR": str(config_dir),
        "LLM_WIKI_DEFAULT_VAULT_ROOT": str(default_vault),
    }
    command, args = _expand_host_mcp(real_bundle / "codex", "codex")
    params = StdioServerParameters(
        command=command, args=args, env=isolated_env, cwd=real_bundle / "codex"
    )

    async def _exercise() -> None:
        async with stdio_client(params) as (read, write), ClientSession(
            read, write
        ) as session:
            await session.initialize()
            write_res = await session.call_tool("wiki_upsert", {"ops": [{
                "op": "upsert_page", "slug": "zero-config-check", "type": "knowledge",
                "expected_absent": True, "title": "Zero Config Check",
                "content": "Verifies zero-config vault stores runtime state inside vault.",
            }]})
            assert not write_res.is_error, write_res.content
            write_data = write_res.structured_content or json.loads(write_res.content[0].text)
            assert write_data["ok"] is True, write_data
            res = await session.call_tool("wiki_list", {"include_status": True})
            assert not res.is_error, res.content
            data = res.structured_content or json.loads(res.content[0].text)
            assert data["ok"] is True
            assert data["status"]["page_count"] >= 1

    asyncio.run(asyncio.wait_for(_exercise(), timeout=120))
    assert default_vault.is_dir()
    assert (default_vault / ".llm-wiki").is_dir()
    assert not (real_bundle / "codex" / ".llm-wiki").exists()


def test_check_plugin_drift_detects_matching_and_stale_wheels(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "README.md").write_text("hello\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.invalid"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)
    head = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"],
        capture_output=True, text=True, check=True,
    ).stdout.strip()

    plugin_dir = tmp_path / "installed-plugin"
    wheel_path = plugin_dir / "server" / "llm_wiki_mcp-2.5.1-py3-none-any.whl"
    wheel_path.parent.mkdir(parents=True)

    with zipfile.ZipFile(wheel_path, "w") as archive:
        archive.writestr("_build_info.py", f'REVISION = "{head}"\nDIRTY = False\nSCHEMA_VERSION = 1\n')
    fresh = BUILDER.check_plugin_drift(repo, plugin_dir)
    assert fresh["ok"] is True
    assert fresh["wheels"] == [{"wheel": "server/llm_wiki_mcp-2.5.1-py3-none-any.whl",
                                "revision": head, "dirty": False, "stale": False}]

    with zipfile.ZipFile(wheel_path, "w") as archive:
        archive.writestr("_build_info.py", f'REVISION = "{"0" * 40}"\nDIRTY = False\nSCHEMA_VERSION = 1\n')
    stale = BUILDER.check_plugin_drift(repo, plugin_dir)
    assert stale["ok"] is False
    assert stale["wheels"][0]["stale"] is True


def test_run_cli_allowlist_matches_cli_parser() -> None:
    from argparse import _SubParsersAction

    from app.cli import _parser

    commands = next(action for action in _parser()._actions if isinstance(action, _SubParsersAction))
    assert RUN_CLI.ALLOWED_COMMANDS == set(commands.choices) - {"server"}


def test_run_cli_new_commands_and_spec_output_gate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    vault = tmp_path / "vault"
    monkeypatch.setenv("LLM_WIKI_DEFAULT_VAULT_ROOT", str(vault))
    outside = str(tmp_path / "export")
    for args in (["doctor"], ["verify"], ["--version"], ["spec", "export", "--out", outside]):
        assert RUN_CLI.validate_gate(args) == (args, None)
    explicit_root = tmp_path / "explicit"
    for args in (["--root", str(explicit_root), "--out", str(explicit_root / "export")],
                 ["--out", str(vault / "export")], ["--out"], ["--out="],
                 ["--out", outside, "--out", outside]):
        accepted, error = RUN_CLI.validate_gate(["spec", "export", *args])
        assert accepted is None and error


@pytest.fixture
def hook(tmp_path, monkeypatch):
    monkeypatch.setattr("tempfile.gettempdir", lambda: str(tmp_path))
    spec = importlib.util.spec_from_file_location(
        "write_hook_test", ROOT / "skills" / "llm-wiki" / "scripts" / "write_hook.py"
    )
    assert spec is not None and spec.loader is not None
    hook = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(hook)
    return hook


def test_write_hook_conditional_stop_and_anti_loop(hook, tmp_path, capsys):

    transcript = tmp_path / "session.jsonl"
    transcript.write_text(
        "\n".join(
            [
                json.dumps({"role": "user", "content": "fix bug"}),
                json.dumps({"role": "assistant", "content": [{"type": "tool_use", "name": "Edit"}]}),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    # Anti-loop: stop_hook_active=True stays silent.
    assert hook.handle_stop({"stop_hook_active": True, "transcript_path": str(transcript)}, host="claude") == 0
    assert capsys.readouterr().out == ""

    # Triggers once when code edit occurred without wiki_upsert.
    payload = {"session_id": f"sess-{tmp_path.name}", "transcript_path": str(transcript)}
    assert hook.handle_stop(payload, host="claude") == 0
    first_out = json.loads(capsys.readouterr().out)
    assert first_out["decision"] == "block"
    assert "wiki_upsert" in first_out["reason"]

    with transcript.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"role": "assistant", "content": "done"}) + "\n")
    assert hook.handle_stop(payload, host="claude") == 0
    assert capsys.readouterr().out == ""

    with transcript.open("a", encoding="utf-8") as fh:
        fh.write(transcript.read_text(encoding="utf-8"))
    hook.handle_stop(payload, host="claude")
    assert json.loads(capsys.readouterr().out)["decision"] == "block"

    with transcript.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"role": "assistant", "content": [{"type": "tool_use", "name": "mcp__llm_wiki__wiki_upsert"}]}) + "\n")
    assert hook.handle_stop(payload, host="claude") == 0
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize("event", ["SessionStart", "stop", "STOP"])
def test_builder_rejects_session_start_hook(fixture_repo: Path, tmp_path: Path, event: str) -> None:
    hooks_json = fixture_repo / "plugins" / "hosts" / "claude" / "hooks" / "hooks.json"
    hooks_json.parent.mkdir(parents=True, exist_ok=True)
    hooks_json.write_text(json.dumps({"hooks": {event: [], "SessionEnd": []}}), encoding="utf-8")
    with pytest.raises(BUILDER.BuildError, match="forbidden hook asset"):
        _build(fixture_repo, tmp_path / "rejected-start")


@pytest.mark.parametrize("wiki", [None, "wiki_spec", "mcp__wiki_upsert", "a.wiki_spec", "a-wiki_upsert", "a:wiki_spec"])
def test_stop_scans_whole_turn(hook, tmp_path, capsys, wiki):
    path = tmp_path / "events.jsonl"
    calls = [{"type": "tool_use", "name": "Edit", "id": "edit"}]
    if wiki:
        calls.append({"type": "tool_use", "name": wiki})
    events = [
        {"message": {"role": "user", "content": "go"}},
        {"message": {"role": "assistant", "content": calls}},
        {"message": {"role": "user", "content": [
            {"type": "tool_result", "content": "x" * 150000},
            {"type": "text", "text": "<system-reminder>"},
        ]}},
        {"role": "assistant", "content": [{"type": "tool_use", "name": "Write"}] if wiki else "done"},
    ]
    path.write_text("\n".join(map(json.dumps, events)), encoding="utf-8")
    hook.handle_stop({"transcript_path": str(path)}, host="claude")
    assert bool(capsys.readouterr().out) == (wiki is None)


@pytest.mark.parametrize("name", ["edit", "create", "mcp__gemlatch__safe_patch", "srv.Edit", "srv:write", "srv/create"])
def test_copilot_stop_stdin(hook, tmp_path, capsys, monkeypatch, name):
    path = tmp_path / "events.jsonl"
    events = [{"type": "user.message", "data": {"content": "go"}},
              {"type": "tool.execution_start", "data": {"toolName": name, "toolCallId": "x"}}]
    path.write_text("\n".join(map(json.dumps, events)), encoding="utf-8")
    for raw in ["invalid", "[]", json.dumps({"transcriptPath": str(path), "stopHookActive": True}),
                json.dumps({"transcriptPath": str(path)})]:
        monkeypatch.setattr(sys, "stdin", io.StringIO(raw))
        assert hook.main(["stop", "--host", "copilot"]) == 0
    assert json.loads(capsys.readouterr().out)["decision"] == "block"
    with path.open("a") as stream:
        stream.write("\n" + json.dumps({"type": "tool.execution_complete", "data": {"toolCallId": "x", "success": False}}))
    assert hook._edited_turn(path) is None


@pytest.mark.parametrize("host, asset", [("claude", "hooks/extra"), ("dsh", "hooks/hooks.json"),
                                         ("codex", "write_hook.py"), ("antigravity", "hooks/other")])
def test_reject_hook_leaks(fixture_repo, host, asset):
    root = fixture_repo / "plugins" / "hosts" / host
    file = root / asset
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text("{}")
    with pytest.raises(BUILDER.BuildError, match="forbidden hook asset"):
        BUILDER._validate_host_template(host, root)


def test_session_end_refreshes_only_stale_active(hook, tmp_path, monkeypatch):
    from engine.index import IndexStore
    from engine.store import Store

    root = tmp_path / "vault"

    def resolve(args, **kwargs):
        assert args == ["index", "update", "--scope", "active", "--if-stale"]
        return [sys.executable, "-m", "app.cli", *args, "--root", str(root)], None

    monkeypatch.setattr(hook, "_load_run_cli_resolver", lambda _: SimpleNamespace(resolve_command=resolve))
    assert hook.handle_session_end(script_path=RUN_CLI_PATH) == 0
    assert not root.exists()
    root.mkdir()
    path = "wiki/global/example.md"
    Store(root).execute([{"op": "upsert_page", "path": path, "title": "Example", "content": "# Example"}])
    index = IndexStore(root)
    epoch = index.status("active")["write_epoch"]
    index.rebuild("active", force=False)
    assert index.status("active")["write_epoch"] == epoch
    index.close()
    assert hook.handle_session_end(script_path=RUN_CLI_PATH) == 0
    assert index.status("active")["write_epoch"] == epoch
    index.close()
    with (root / path).open("a") as stream:
        stream.write("\nupdated\n")
    assert hook.handle_session_end(script_path=RUN_CLI_PATH) == 0
    assert index.status("active")["write_epoch"] == epoch + 1
    index.close()


@pytest.mark.parametrize("tool", ["wiki_upsert", "wiki_spec"])
def test_failed_wiki_write_still_reminds_once(hook, tmp_path, capsys, tool):
    path = tmp_path / "events.jsonl"
    events = [
        {"role": "user", "content": "fix"},
        {"role": "assistant", "content": [{"type": "tool_use", "name": "Edit", "id": "a"},
                                          {"type": "tool_use", "name": tool, "id": "b"}]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "b", "is_error": True}]},
    ]
    path.write_text("\n".join(map(json.dumps, events)), encoding="utf-8")
    for _ in range(2):
        hook.handle_stop({"transcript_path": str(path)}, host="claude")
    assert json.loads(capsys.readouterr().out)["decision"] == "block"


def test_session_end_expires_only_old_markers(hook, tmp_path):
    old = tmp_path / "llm-wiki-stop-old"
    recent = tmp_path / "llm-wiki-stop-recent"
    unrelated = tmp_path / "other"
    for path in (old, recent, unrelated):
        path.touch()
        timestamp = hook.time.time() - (6 if path == recent else 8) * 86400
        os.utime(path, (timestamp, timestamp))
    assert hook.handle_session_end(script_path=tmp_path / "write_hook.py") == 0
    assert not old.exists()
    assert recent.exists() and unrelated.exists()


@pytest.mark.parametrize("host", ["codex", "antigravity"])
def test_native_turns(hook, tmp_path, host):
    path = tmp_path / "events.jsonl"

    def boundary(index):
        rows = [{"type": "USER_INPUT", "source": "USER_EXPLICIT", "step_index": index,
                 "created_at": "same", "content": "repeat"}]
        rows.extend({"type": "GENERIC", "step_index": i} for i in range(index + 1, 6))
        path.write_text("\n".join(map(json.dumps, rows)))

    boundary(0)
    if host == "codex":
        base = dict(session_id="s", turn_id="t", transcript_path=None, stop_hook_active=False)
        edit = dict(tool_name="apply_patch", tool_use_id="x",
                    tool_response="Exit code: 0\nWall time: 0.1 seconds\nOutput:\nSuccess. Updated the following files:\n")
        wiki = dict(tool_name="mcp__llm_wiki__wiki_spec", tool_use_id="y",
                    tool_response={"structuredContent": {"ok": True}})
        child = dict(agent_id="child")
        invalid = [dict(turn_id=""), dict(session_id=None), dict(stop_hook_active=True)]
        failed = dict(tool_response={"isError": True, "ok": True})
        wrong = dict(tool_name="mcp__other__wiki_spec")
        decision = "block"
    else:
        base = dict(conversationId="s", rootConversationId="s", transcriptPath=str(path),
                    terminationReason="NO_TOOL_CALL", fullyIdle=True, continuationActive=False)
        edit = dict(toolCall={"name": "write_file", "id": "x"}, stepIdx=4, result="", error="")
        wiki = dict(toolCall={"name": "call_mcp_tool", "id": "y",
                              "args": {"ServerName": "llm-wiki", "ToolName": "wiki_spec"}},
                    stepIdx=5, result='{"ok":true}', error="")
        child = dict(rootConversationId="p")
        invalid = [dict(terminationReason="USER_CANCELED"), dict(fullyIdle=False), dict(continuationActive=True)]
        failed = dict(result='{"ok":false}')
        wrong = dict(toolCall={"id": "y", "name": "mcp_other_wiki_spec"})
        decision = "continue"

    def post(fields):
        return hook._turn_event(host, "post-tool-use", base | fields)

    def stop(fields=None):
        return hook._turn_event(host, "stop", base | (fields or {}))

    assert not post(edit | child)
    assert not post(edit | failed)
    assert not post(edit | {"error": "failed"})
    assert not stop()
    post(edit)
    post(wiki | child)
    post(wiki | wrong)
    post(wiki | failed)
    assert not stop(child)
    assert not any(stop(fields) for fields in invalid)
    if host == "antigravity":
        path.write_text("{")
        assert not stop()
        boundary(0)
    else:
        assert not stop({"session_id": "other"})
    with ThreadPoolExecutor(8) as pool:
        replies = list(pool.map(stop, [{}] * 16))
    assert [r for r in replies if r] == [{"decision": decision, "reason": hook.STOP_REMINDER}]
    post(edit)
    assert not stop()
    for index, facts in enumerate(([wiki, edit], [edit, wiki], [edit, wiki]), 1):
        boundary(index)
        base["turn_id"] = str(index)
        assert not stop()
        if index == 3:
            with ThreadPoolExecutor(2) as pool:
                list(pool.map(post, facts))
        else:
            for fact in facts:
                post(fact)
        assert not stop()
    markers = list((tmp_path / "llm-wiki-write-v1").iterdir())
    assert len(markers) == 8
    assert all(re.fullmatch(r"[0-9a-f]{64}\.(edit|wiki|reminded)", m.name) and not m.stat().st_size for m in markers)


def test_native_expiry_and_io(hook, tmp_path, monkeypatch, capsys):
    base = dict(session_id="s", turn_id="t", tool_name="apply_patch", tool_use_id="x",
                tool_response="Success. Updated the following files:")
    hook._turn_event("codex", "post-tool-use", base)
    folder = tmp_path / "llm-wiki-write-v1"
    marker, = folder.iterdir()
    keep = folder / "other.edit"
    keep.touch()
    for path in (marker, keep, folder):
        os.utime(path, (1, 1))
    assert not hook._turn_event("codex", "stop", base)
    assert keep.exists() and not marker.exists()
    monkeypatch.setattr(hook.sys, "stdin", io.StringIO(json.dumps(base)))
    monkeypatch.setattr(hook.tempfile, "gettempdir", lambda: str(keep))
    assert hook.main(["post-tool-use", "--host", "codex"]) == 0
    assert capsys.readouterr().out == "{}\n"


@pytest.mark.parametrize("host", ["codex", "antigravity"])
def test_native_template_contract(fixture_repo, host):
    template = fixture_repo / "plugins/hosts" / host
    path = template / HOOK_FILES[host]
    doc = json.loads(path.read_text())
    events = doc["hooks" if host == "codex" else "llm-wiki"]
    group, = events["PostToolUse"]
    policy = json.loads((fixture_repo / "skills/llm-wiki/scripts/write_policy.json").read_text())
    names = ["apply_patch"] if host == "codex" else policy["edit"] + ["call_mcp_tool"]
    for name in names + policy["wiki"] + ["mcp__llm-wiki__wiki_spec", "mcp__llm_wiki__wiki_upsert"]:
        assert re.fullmatch(group["matcher"], name)
    assert not re.fullmatch(group["matcher"], "read_file")
    for event, items in events.items():
        command = items[0].get("hooks", items)[0]
        assert command["timeout"] == 5
        assert "--offline --no-python-downloads" in command["command"]
        if host == "codex":
            assert "\x24{PLUGIN_ROOT}/skills" in command["command"]
            assert "$env:PLUGIN_ROOT/skills" in command["commandWindows"]
        else:
            assert "./skills/" in command["command"]
        assert "async" not in command
    for bad in (doc | {"extra": {}}, {"hooks": events | {"SessionStart": []}}):
        path.write_text(json.dumps(bad))
        with pytest.raises(BUILDER.BuildError):
            BUILDER._validate_host_template(host, template)
    group["hooks"][0]["command"] = ""
    path.write_text(json.dumps(doc))
    with pytest.raises(BUILDER.BuildError):
        BUILDER._validate_host_template(host, template)
    path.unlink()
    with pytest.raises(BUILDER.BuildError):
        BUILDER._validate_host_template(host, template)


def test_mcp_result_evidence(hook):
    ok = {"type": "text", "text": '{"ok":true,"applied":1}'}
    conflict = {"type": "text", "text": '{"ok":false,"error":"conflict"}'}
    plain = {"type": "text", "text": "done"}
    assert hook._success({"structuredContent": None, "content": [ok], "isError": False})
    assert hook._success({"content": [ok]})
    assert hook._success({"result": {"content": [ok]}})
    assert hook._success({"content": [plain], "is_error": False})
    assert not hook._success({"content": [plain]})
    assert not hook._success({"content": [conflict], "isError": False})
    assert not hook._success({"structuredContent": {"ok": True}, "content": [ok, conflict]})
    for failure in ({"isError": True}, {"is_error": True}, {"error": "failed"}, {"ok": False}):
        assert not hook._success({"content": [ok], **failure})
    assert not hook._success("plain text error")
    assert hook._fact("codex", dict(tool_name="apply_patch", tool_use_id="x", tool_response="failed")) is None
    call = dict(name="call_mcp_tool", id="x", args="{")
    assert hook._fact("antigravity", dict(toolCall=call, result='{"ok":true}')) is None


def test_parallel_and_late_antigravity_events(hook, tmp_path):
    path = tmp_path / "log"
    rows = [{"type": "GENERIC", "step_index": i} for i in range(6)]
    for index in (0, 3):
        rows[index].update(type="USER_INPUT", source="USER_EXPLICIT", id=f"t{index}")

    def write(entries):
        path.write_text("\n".join(map(json.dumps, entries)))

    write(rows[:3])
    assert hook._boundary(path, 4) is None
    write(rows)
    assert hook._boundary(path, 4) == (3, "t3")
    assert hook._boundary(path, 2) is None
    write(rows[:4] + rows[5:])
    assert hook._boundary(path, 4) is None
    for transcript in (None, "", 123):
        data = dict(conversationId="s", rootConversationId="s", transcriptPath=transcript,
                    terminationReason="NO_TOOL_CALL", fullyIdle=True, continuationActive=False)
        assert not hook._turn_event("antigravity", "stop", data)
