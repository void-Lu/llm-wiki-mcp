#!/usr/bin/env python3
"""Assemble self-contained local Wiki plugin bundles with a bundled MCP server wheel."""

from __future__ import annotations

import ast
import asyncio
import argparse
from email.parser import Parser
import json
import os
import shutil
import subprocess
import sys
import tempfile
import uuid
import zipfile
from pathlib import Path
from typing import Any, Sequence

HOSTS = ("codex", "claude", "copilot", "antigravity", "dsh")
OPENAI_AGENT_META_HOSTS = frozenset({"codex"})
HOOK_FILES = {
    "claude": Path("hooks/hooks.json"),
    "copilot": Path("com.github.copilot/hooks/hooks.json"),
    "codex": Path("hooks/hooks.json"),
    "antigravity": Path("hooks.json"),
}
HOOK_EVENTS = {
    "claude": {"Stop", "SessionEnd"},
    "copilot": {"agentStop", "sessionEnd"},
    "codex": {"PostToolUse", "Stop"},
    "antigravity": {"PostToolUse", "Stop"},
}
SHARED_README_HOSTS = frozenset({"codex", "claude", "copilot", "antigravity"})
HOST_PLUGIN_ROOT_VARS = {
    "claude": "${CLAUDE_PLUGIN_ROOT}",
    "copilot": "${PLUGIN_ROOT}",
    "antigravity": "${PLUGIN_ROOT}",
    "dsh": "${PLUGIN_ROOT}",
}
# Keep Codex on its native .codex-plugin manifest, alongside mcp.json.
HOST_MANIFEST_PATHS = {
    "codex": Path(".codex-plugin") / "plugin.json",
    "claude": Path(".claude-plugin") / "plugin.json",
    "copilot": Path("plugin.json"),
    "antigravity": Path("plugin.json"),
    "dsh": Path("package.json"),
}
DEFAULT_SERVER_COMMAND = "llm-wiki-mcp-server"
CORE_TOOLS = frozenset({"wiki_recall", "wiki_get", "wiki_upsert", "wiki_list", "wiki_spec"})
DIST_NAME = "llm_wiki_mcp"
MCP_CONFIG_NAMES = {".mcp.json", "mcp.json", "mcp_config.json"}
SERVER_DIR_NAME = "server"
CONSTRAINTS_FILENAME = "constraints.txt"
PYTHON_SPEC = ">=3.11"
UVX_COMMAND = "uvx"
BUILD_DIRTY_ENV = "LLM_WIKI_BUILD_DIRTY"
CACHE_IGNORE_PATTERNS = (
    "__pycache__",
    "*.pyc",
    "*.pyo",
    "node_modules",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".cache",
    ".parcel-cache",
    ".vite",
    ".turbo",
    ".venv",
    "venv",
    "coverage",
    ".coverage",
    ".npm",
    ".pnpm-store",
)
PACKAGE_IGNORE_PATTERNS = (
    *CACHE_IGNORE_PATTERNS,
    ".git",
    ".hg",
    ".svn",
    "test",
    "tests",
    "__tests__",
    "test_*.py",
    "*.test.*",
    "*.spec.*",
)


class BuildError(ValueError):
    """A bundle cannot be built cleanly."""


def _is_within(path: Path, parent: Path) -> bool:
    try:
        path.relative_to(parent)
    except ValueError:
        return False
    return True


def _require_uv() -> str:
    uv_exe = shutil.which("uv")
    if not uv_exe:
        raise BuildError("uv executable not found on PATH")
    return uv_exe


def _check_working_tree(root: Path, *, allow_dirty: bool) -> None:
    if allow_dirty:
        return

    env_dirty = os.environ.get(BUILD_DIRTY_ENV)
    if env_dirty is not None:
        normalized = env_dirty.strip().lower()
        if normalized in {"1", "true"}:
            raise BuildError(
                f"{BUILD_DIRTY_ENV} is set to dirty; build from a clean commit or pass --allow-dirty"
            )
        if normalized in {"0", "false"}:
            return
        raise BuildError(f"invalid {BUILD_DIRTY_ENV} value: {env_dirty!r}")

    if not (root / ".git").exists():
        return

    try:
        result = subprocess.run(
            ["git", "-C", str(root), "status", "--porcelain"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise BuildError(f"failed to check git working tree status: {exc}") from exc

    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()
        raise BuildError(f"failed to check git working tree status: {detail}")

    if result.stdout.strip():
        raise BuildError(
            "working tree has uncommitted changes; commit or stash them, or pass --allow-dirty"
        )


def _expected_src_packages(root: Path) -> set[str]:
    src_dir = root / "src"
    if not src_dir.is_dir():
        raise BuildError(f"missing src/ directory: {src_dir}")
    packages = {
        child.name
        for child in src_dir.iterdir()
        if child.is_dir() and (child / "__init__.py").is_file()
    }
    if not packages:
        raise BuildError(f"no Python packages found under {src_dir}")
    return packages


def _build_server_wheel(root: Path, work_dir: Path, *, uv_exe: str) -> Path:
    """Build sdist then wheel from sdist so stale build/lib artifacts never leak in."""

    result = subprocess.run(
        [uv_exe, "build", "--out-dir", str(work_dir)],
        cwd=root,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=180,
        check=False,
    )
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()
        raise BuildError(f"uv build failed: {detail}")

    wheels = sorted(work_dir.glob("*.whl"))
    if len(wheels) != 1:
        raise BuildError(
            f"expected exactly 1 built wheel in {work_dir}, found {len(wheels)}"
        )
    return wheels[0]


def _validate_and_inspect_wheel(root: Path, wheel_path: Path) -> str:
    """Verify wheel top-level entries against src/ whitelist and return package version."""

    expected_packages = _expected_src_packages(root)
    try:
        with zipfile.ZipFile(wheel_path) as archive:
            names = [name for name in archive.namelist() if name]
            metadata_candidates = [
                name for name in names if name.endswith(".dist-info/METADATA")
            ]
            if len(metadata_candidates) != 1:
                raise BuildError(
                    f"wheel {wheel_path.name} must contain exactly one .dist-info/METADATA"
                )
            metadata_text = archive.read(metadata_candidates[0]).decode("utf-8")
            headers = Parser().parsestr(metadata_text)
            version = (headers.get("Version") or "").strip()
            if not version:
                raise BuildError(f"wheel {wheel_path.name} metadata missing Version")

            expected_prefix = f"{DIST_NAME}-{version}-"
            if not wheel_path.name.startswith(expected_prefix):
                raise BuildError(
                    f"wheel filename {wheel_path.name!r} does not match {expected_prefix!r}"
                )

            dist_info_dir = f"{DIST_NAME}-{version}.dist-info"
            expected_top_level = expected_packages | {"_build_info.py", dist_info_dir}
            actual_top_level = {name.split("/", 1)[0] for name in names}
            if actual_top_level != expected_top_level:
                unexpected = sorted(actual_top_level - expected_top_level)
                missing = sorted(expected_top_level - actual_top_level)
                raise BuildError(
                    f"wheel {wheel_path.name} top-level mismatch "
                    f"(unexpected={unexpected}, missing={missing})"
                )

            entry_points_path = f"{dist_info_dir}/entry_points.txt"
            if entry_points_path not in names:
                raise BuildError(f"wheel {wheel_path.name} missing {entry_points_path}")
            entry_points = archive.read(entry_points_path).decode("utf-8")
            if f"{DEFAULT_SERVER_COMMAND} = app.server:main" not in entry_points:
                raise BuildError(
                    f"wheel {wheel_path.name} missing {DEFAULT_SERVER_COMMAND} entry point"
                )
    except (OSError, UnicodeError, zipfile.BadZipFile) as exc:
        raise BuildError(f"invalid wheel {wheel_path.name}: {exc}") from exc

    return version


def _export_constraints(root: Path, destination: Path, *, uv_exe: str) -> None:
    result = subprocess.run(
        [
            uv_exe,
            "export",
            "--frozen",
            "--no-dev",
            "--no-emit-project",
            "--no-hashes",
            "--format",
            "requirements-txt",
            "-o",
            str(destination),
        ],
        cwd=root,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
        check=False,
    )
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()
        raise BuildError(f"uv export failed: {detail}")
    if not destination.is_file() or not destination.read_text(encoding="utf-8").strip():
        raise BuildError("uv export produced an empty constraints.txt")


def _bundled_server_invocation(host: str, wheel_name: str) -> tuple[str, list[str]]:
    # Native Codex resolves cwd against the plugin root and passes args verbatim.
    server_dir = f"{HOST_PLUGIN_ROOT_VARS.get(host, '.')}/{SERVER_DIR_NAME}"
    args = [
        "--python",
        PYTHON_SPEC,
        "--with-requirements",
        f"{server_dir}/{CONSTRAINTS_FILENAME}",
        "--from",
        f"{server_dir}/{wheel_name}",
        DEFAULT_SERVER_COMMAND,
    ]
    return UVX_COMMAND, args


def _stdio_server_invocation(bundle_root: Path) -> tuple[str, list[str], Path]:
    host_root = bundle_root / "codex"
    try:
        config = json.loads((host_root / "mcp.json").read_text(encoding="utf-8"))
        server = config["mcpServers"]["llm-wiki"]
        command, raw_args = server["command"], server["args"]
        if not isinstance(command, str) or not isinstance(raw_args, list) or not all(
            isinstance(arg, str) for arg in raw_args
        ):
            raise TypeError("expected a string command and string args")
        if server["cwd"] != ".":
            raise ValueError("expected the plugin root as cwd")
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise BuildError(f"invalid bundled Codex MCP config: {exc}") from exc

    return command, raw_args, host_root


def _verify_stdio(bundle_root: Path) -> None:
    """Handshake with the staged bundled server and verify its public tool list."""

    from mcp import ClientSession, StdioServerParameters, stdio_client

    command, args, plugin_cwd = _stdio_server_invocation(bundle_root)
    expected_tools = CORE_TOOLS

    async def exercise(cwd: Path) -> None:
        vault = cwd / "vault"
        vault.mkdir()
        env = os.environ | {
            "LLM_WIKI_CONFIG_DIR": str(cwd / "config"),
            "LLM_WIKI_DEFAULT_VAULT_ROOT": str(vault),
        }
        params = StdioServerParameters(command=command, args=args, env=env, cwd=plugin_cwd)
        async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
            initialized = await session.initialize()
            if not initialized.server_info or not initialized.server_info.name:
                raise BuildError("stdio initialize returned no server_info.name")
            listed = await session.list_tools()
            actual_tools = {tool.name for tool in listed.tools}
            expected_instructions = (bundle_root / "dsh" / "instructions.txt").read_text(
                encoding="utf-8"
            )
            if initialized.instructions != expected_instructions:
                raise BuildError("stdio initialize instructions differ from the shared plugin pointer")
            if actual_tools != expected_tools:
                raise BuildError(
                    "stdio tools/list mismatch "
                    f"(missing={sorted(expected_tools - actual_tools)}, "
                    f"unexpected={sorted(actual_tools - expected_tools)})"
                )

    try:
        with tempfile.TemporaryDirectory(
            prefix="llm-wiki-stdio-verify-", ignore_cleanup_errors=True
        ) as temp_dir:
            asyncio.run(asyncio.wait_for(exercise(Path(temp_dir)), timeout=180))
    except Exception as exc:
        if isinstance(exc, BuildError):
            raise
        raise BuildError(f"stdio verification failed: {exc}") from exc


def _replace_declared_server(
    value: Any, *, command: str, args: Sequence[str]
) -> int:
    """Replace matching stdio commands in an MCP configuration JSON tree."""

    if isinstance(value, dict):
        count = 0
        declared_command = value.get("command")
        transport = value.get("type")
        if declared_command == DEFAULT_SERVER_COMMAND and transport in (None, "stdio"):
            value["command"] = command
            value["args"] = list(args)
            count += 1
        for key, child in value.items():
            if key not in {"command", "args"}:
                count += _replace_declared_server(child, command=command, args=args)
        return count
    if isinstance(value, list):
        return sum(
            _replace_declared_server(item, command=command, args=args) for item in value
        )
    return 0


def _rewrite_mcp_configs(host_root: Path, *, command: str, args: Sequence[str]) -> int:
    rewritten = 0
    for path in host_root.rglob("*"):
        if not path.is_file() or path.name.lower() not in MCP_CONFIG_NAMES:
            continue
        try:
            raw = path.read_text(encoding="utf-8")
            config = json.loads(raw)
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise BuildError(
                f"invalid MCP config {path.relative_to(host_root)}: {exc}"
            ) from exc
        replacements = _replace_declared_server(config, command=command, args=args)
        if replacements:
            path.write_text(
                json.dumps(config, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            rewritten += replacements
    return rewritten


def _stamp_manifest_version(host_root: Path, host: str, version: str) -> None:
    manifest_rel = HOST_MANIFEST_PATHS[host]
    manifest_path = host_root / manifest_rel
    if not manifest_path.is_file():
        raise BuildError(f"{host} template missing manifest {manifest_rel}")
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise BuildError(f"invalid {host} manifest {manifest_rel}: {exc}") from exc
    if not isinstance(manifest, dict):
        raise BuildError(f"{host} manifest {manifest_rel} must be a JSON object")
    manifest["version"] = version
    manifest_path.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def _render_readme(template: str, *, version: str, wheel_name: str) -> str:
    return (
        template.replace("{{VERSION}}", version)
        .replace("{{WHEEL_NAME}}", wheel_name)
    )


def _server_instructions(root: Path) -> str:
    source = (root / "src" / "app" / "instructions.py").read_text(encoding="utf-8")
    tree = ast.parse(source, filename="instructions.py")
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id == "SERVER_INSTRUCTIONS"
            for target in node.targets
        ):
            value = ast.literal_eval(node.value)
            if isinstance(value, str) and value:
                return value
            break
    raise BuildError("src/app/instructions.py must define literal SERVER_INSTRUCTIONS")


def _prune_non_codex_skill_metadata(skill_dest: Path) -> None:
    openai_meta = skill_dest / "agents" / "openai.yaml"
    if openai_meta.exists():
        openai_meta.unlink()
    agents_dir = skill_dest / "agents"
    if agents_dir.is_dir() and not any(agents_dir.iterdir()):
        agents_dir.rmdir()


def _valid_hooks(host: str, doc: Any) -> bool:
    group = "llm-wiki" if host == "antigravity" else "hooks"
    keys = {group, "version"} if host == "copilot" else {group}
    if not isinstance(doc, dict) or set(doc) != keys:
        return False
    events = doc[group]
    if not isinstance(events, dict) or set(events) != HOOK_EVENTS[host]:
        return False
    for event, items in events.items():
        if not isinstance(items, list) or len(items) != 1 or not isinstance(items[0], dict):
            return False
        if host in ("claude", "codex") or event == "PostToolUse":
            group_keys = {"matcher", "hooks"} if event == "PostToolUse" else {"hooks"}
            if set(items[0]) != group_keys or not isinstance(items[0].get("matcher", ""), str):
                return False
            if event == "PostToolUse" and not items[0]["matcher"].strip():
                return False
            items = items[0]["hooks"]
            if not isinstance(items, list) or len(items) != 1 or not isinstance(items[0], dict):
                return False
        command = items[0]
        fields = {"bash", "powershell"} if host == "copilot" else {"command"}
        if host == "codex":
            fields.add("commandWindows")
        timeout = "timeoutSec" if host == "copilot" else "timeout"
        if set(command) != fields | {"type", timeout} or command["type"] != "command":
            return False
        if type(command[timeout]) is not int or command[timeout] <= 0:
            return False
        action = {"PostToolUse": "post-tool-use", "SessionEnd": "session-end",
                  "sessionEnd": "session-end"}.get(event, "stop")
        for field in fields:
            value = command[field]
            if not isinstance(value, str) or not value.endswith(f'write_hook.py" {action} --host {host}'):
                return False
    return True


def _validate_host_template(host: str, template: Path) -> None:
    reserved = (
        template / "session-guidance.md",
        template / "session-guidance-digest.md",
        template / "session_hook.py",
        template / "instructions.txt",
        template / "skills" / "shared-spec-vault",
        template / "skills" / "llm-wiki",
        template / SERVER_DIR_NAME,
    )
    for path in reserved:
        if path.exists():
            raise BuildError(
                f"host template {host} contains reserved shared output: {path.relative_to(template)}"
            )
    expected = HOOK_FILES.get(host)
    if expected and not (template / expected).is_file():
        raise BuildError(f"host template {host} missing required hook asset: {expected}")
    for path in template.rglob("*"):
        rel = path.relative_to(template)
        if rel.parent.name == "hooks" and rel != expected:
            raise BuildError(f"host template {host} contains forbidden hook asset: {rel}")
        if path.name in {"write_hook.py", "session_hook.py", "session-guidance.md", "session-guidance-digest.md"}:
            raise BuildError(f"host template {host} contains forbidden hook asset: {rel}")
        if path.name == "hooks" and path.is_dir():
            if not expected or rel != expected.parent:
                raise BuildError(f"host template {host} contains forbidden hook asset: {rel}")
            continue
        if path.name == "hooks.json":
            if rel != expected:
                raise BuildError(f"host template {host} contains forbidden hook asset: {rel}")
            try:
                hook_doc = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                raise BuildError(f"host template {host} has invalid hooks.json: {exc}") from exc
            if not _valid_hooks(host, hook_doc):
                raise BuildError(f"host template {host} contains forbidden hook asset: {rel}")


def _write_marketplaces(output_root: Path, *, version: str) -> None:
    codex_path = output_root / ".agents" / "plugins" / "marketplace.json"
    codex_path.parent.mkdir(parents=True)
    codex_path.write_text(
        json.dumps(
            {
                "name": "llm-wiki-local",
                "plugins": [
                    {
                        "name": "llm-wiki",
                        "version": version,
                        "source": {"source": "local", "path": "./codex"},
                    }
                ],
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )

    claude_path = output_root / ".claude-plugin" / "marketplace.json"
    claude_path.parent.mkdir(parents=True)
    claude_path.write_text(
        json.dumps(
            {
                "name": "llm-wiki-local",
                "owner": {"name": "LLM Wiki MCP"},
                "plugins": [
                    {
                        "name": "llm-wiki",
                        "version": version,
                        "source": "./claude",
                    }
                ],
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )


def build_plugins(
    repo_root: str | Path,
    output_dir: str | Path,
    *,
    allow_dirty: bool = False,
    force: bool = False,
    verify_stdio: bool = False,
) -> Path:
    """Build self-contained host plugin bundles into an output directory atomically."""

    root = Path(repo_root).expanduser().resolve()
    output = Path(output_dir).expanduser().resolve()
    if output.parent == output or output == root or _is_within(root, output):
        raise BuildError(f"refusing to write to unsafe output directory: {output}")
    if output.exists():
        if not force:
            raise BuildError(
                f"output directory already exists; choose a new path or pass --force: {output}"
            )
        if not output.is_dir():
            raise BuildError(f"output path exists and is not a directory: {output}")

    templates_root = (root / "plugins" / "hosts").resolve()
    reserved_roots = ((root / "plugins").resolve(), (root / "skills").resolve())
    if any(_is_within(output, reserved) for reserved in reserved_roots):
        raise BuildError("output directory must be outside plugins/ and skills/")

    templates = {host: templates_root / host for host in HOSTS}
    missing = [host for host, path in templates.items() if not path.is_dir()]
    if missing:
        raise BuildError(f"missing host templates: {', '.join(missing)}")

    skill_source = root / "skills" / "llm-wiki"
    shared_readme_source = root / "plugins" / "README.md"
    for source in (skill_source, shared_readme_source):
        if not source.exists():
            raise BuildError(f"missing shared package source: {source.relative_to(root)}")

    for host, template in templates.items():
        _validate_host_template(host, template)
        if host in SHARED_README_HOSTS and (template / "README.md").exists():
            raise BuildError(f"host template {host} contains reserved shared output: README.md")

    uv_exe = _require_uv()
    _check_working_tree(root, allow_dirty=allow_dirty)

    instructions = _server_instructions(root)
    shared_readme_template = shared_readme_source.read_text(encoding="utf-8")

    with tempfile.TemporaryDirectory(prefix="llm-wiki-plugin-build-") as build_tmp:
        tmp_path = Path(build_tmp)
        wheel_path = _build_server_wheel(root, tmp_path / "dist", uv_exe=uv_exe)
        version = _validate_and_inspect_wheel(root, wheel_path)
        constraints_path = tmp_path / CONSTRAINTS_FILENAME
        _export_constraints(root, constraints_path, uv_exe=uv_exe)
        wheel_name = wheel_path.name
        wheel_bytes = wheel_path.read_bytes()
        constraints_bytes = constraints_path.read_bytes()

    output.parent.mkdir(parents=True, exist_ok=True)
    staged_root = output.parent / f".{output.name}.stage-{uuid.uuid4().hex}"
    staged_root.mkdir()
    try:
        for host in HOSTS:
            host_output = staged_root / host
            shutil.copytree(
                templates[host],
                host_output,
                ignore=shutil.ignore_patterns(*PACKAGE_IGNORE_PATTERNS),
            )

            skill_dest = host_output / "skills" / "llm-wiki"
            shutil.copytree(
                skill_source,
                skill_dest,
                ignore=shutil.ignore_patterns(*CACHE_IGNORE_PATTERNS),
            )
            for asset in ("write_policy.json", "write_hook.py"):
                if not (skill_dest / "scripts" / asset).is_file():
                    raise BuildError(f"missing shared hook asset: {asset}")
            if host not in HOOK_FILES:
                (skill_dest / "scripts" / "write_hook.py").unlink(missing_ok=True)
            if host not in OPENAI_AGENT_META_HOSTS:
                _prune_non_codex_skill_metadata(skill_dest)

            if host == "dsh":
                (host_output / "instructions.txt").write_text(instructions, encoding="utf-8")

            readme_dest = host_output / "README.md"
            if host in SHARED_README_HOSTS:
                readme_dest.write_text(
                    _render_readme(
                        shared_readme_template,
                        version=version,
                        wheel_name=wheel_name,
                    ),
                    encoding="utf-8",
                )
            elif readme_dest.is_file():
                readme_dest.write_text(
                    _render_readme(
                        readme_dest.read_text(encoding="utf-8"),
                        version=version,
                        wheel_name=wheel_name,
                    ),
                    encoding="utf-8",
                )

            server_dir = host_output / SERVER_DIR_NAME
            server_dir.mkdir()
            (server_dir / wheel_name).write_bytes(wheel_bytes)
            (server_dir / CONSTRAINTS_FILENAME).write_bytes(constraints_bytes)

            command, args = _bundled_server_invocation(host, wheel_name)
            if not _rewrite_mcp_configs(host_output, command=command, args=args):
                raise BuildError(
                    f"{host} template has no MCP stdio command "
                    f"{DEFAULT_SERVER_COMMAND!r} to package"
                )
            _stamp_manifest_version(host_output, host, version)

        _write_marketplaces(staged_root, version=version)
        if verify_stdio:
            _verify_stdio(staged_root)
        if output.exists():
            backup_root = output.parent / f".{output.name}.old-{uuid.uuid4().hex}"
            output.rename(backup_root)
            try:
                staged_root.rename(output)
            except BaseException:
                if not output.exists() and backup_root.exists():
                    backup_root.rename(output)
                raise
            shutil.rmtree(backup_root, ignore_errors=True)
        else:
            staged_root.rename(output)
    except BaseException:
        if staged_root.exists():
            shutil.rmtree(staged_root, ignore_errors=True)
        raise
    return output


def _git_output(repo_root: Path, *args: str) -> str:
    try:
        result = subprocess.run(
            ["git", "-C", str(repo_root), *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise BuildError(f"git {' '.join(args)} failed: {exc}") from exc
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()
        raise BuildError(f"git {' '.join(args)} failed: {detail}")
    return result.stdout.strip()


def _read_wheel_build_info(wheel: Path) -> tuple[str | None, bool | None]:
    with zipfile.ZipFile(wheel) as archive:
        if "_build_info.py" not in archive.namelist():
            return None, None
        tree = ast.parse(archive.read("_build_info.py").decode("utf-8"), filename="_build_info.py")
    values: dict[str, object] = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            try:
                values[node.targets[0].id] = ast.literal_eval(node.value)
            except ValueError:
                pass
    revision = values.get("REVISION")
    dirty = values.get("DIRTY")
    return (revision if isinstance(revision, str) else None), (dirty if isinstance(dirty, bool) else None)


def check_plugin_drift(repo_root: Path, target_dir: Path) -> dict[str, object]:
    """Compare packaged wheel build metadata under target_dir against repo HEAD."""
    head_rev = _git_output(repo_root, "rev-parse", "HEAD")
    head_dirty = bool(_git_output(repo_root, "status", "--porcelain"))
    target = target_dir.resolve()
    candidates: list[Path] = []
    direct = target / "server"
    if direct.is_dir():
        candidates.extend(sorted(direct.glob("*.whl")))
    for host in HOSTS:
        host_server = target / host / "server"
        if host_server.is_dir():
            candidates.extend(sorted(host_server.glob("*.whl")))
    seen: set[Path] = set()
    wheels: list[dict[str, object]] = []
    for wheel in candidates:
        resolved = wheel.resolve()
        if resolved in seen:
            continue
        seen.add(resolved)
        rev, dirty = _read_wheel_build_info(resolved)
        stale = (rev != head_rev) or bool(dirty) or head_dirty
        wheels.append({
            "wheel": resolved.relative_to(target).as_posix(),
            "revision": rev or "unknown",
            "dirty": dirty,
            "stale": stale,
        })
    return {
        "ok": bool(wheels) and not any(item["stale"] for item in wheels),
        "head_revision": head_rev,
        "head_dirty": head_dirty,
        "wheels": wheels,
    }


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output-dir",
        required=True,
        type=Path,
        help="output root directory; must not already exist unless --force is passed",
    )
    parser.add_argument(
        "--allow-dirty",
        action="store_true",
        default=False,
        help="allow building when the Git working tree has uncommitted changes",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        default=False,
        help="atomically replace an existing output directory after staging succeeds",
    )
    parser.add_argument(
        "--verify-stdio",
        action="store_true",
        default=False,
        help="handshake with the bundled server and verify its MCP tools before publishing",
    )
    parser.add_argument(
        "--check-drift",
        action="store_true",
        default=False,
        help="check whether packaged wheel(s) under --output-dir match current git HEAD",
    )
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    options = parse_args(argv)
    repo_root = Path(__file__).resolve().parents[1]
    if options.check_drift:
        try:
            report = check_plugin_drift(repo_root, options.output_dir)
        except (BuildError, OSError, zipfile.BadZipFile) as exc:
            print(f"drift check failed: {exc}", file=sys.stderr)
            return 2
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0 if report["ok"] else 2
    try:
        output = build_plugins(
            repo_root,
            options.output_dir,
            allow_dirty=options.allow_dirty,
            force=options.force,
            verify_stdio=options.verify_stdio,
        )
    except (BuildError, OSError) as exc:
        print(f"build failed: {exc}", file=sys.stderr)
        return 2
    print(output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
