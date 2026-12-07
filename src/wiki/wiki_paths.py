"""Own Wiki path policy and the templates used to initialize a vault.

This module centralizes logical path validation, per-surface path-error
translation, and physical vault-escape checks.  ``DEFAULT_FILES`` and
``create_wiki_root`` remain here as the owner of the vault initialization
template.  Frontmatter schema specifications live in the plugin repository
under ``docs/schemas/`` and are not copied into the vault.
"""

from __future__ import annotations

import os
import re
import string
from pathlib import Path

WINDOWS_RESERVED_CHARS = set('<>:"|?*')
WINDOWS_RESERVED_DEVICE_NAMES = {"CON", "PRN", "AUX", "NUL"}
WINDOWS_RESERVED_DEVICE_PREFIXES = ("COM", "LPT")
WINDOWS_RESERVED_DEVICE_SUFFIXES = set("123456789¹²³")


def filesystem_path(path: str | Path) -> Path:
    """Return a Windows long-path-safe representation at filesystem boundaries.

    Vault source trees can legitimately exceed ``MAX_PATH`` because their raw
    provenance preserves the source hierarchy.  Keep relative logical paths in
    index/metadata, but use the extended-length form for OS access.
    """
    resolved = Path(path).expanduser().resolve()
    if os.name != "nt":
        return resolved
    value = str(resolved)
    if value.startswith("\\\\?\\"):
        return resolved
    if value.startswith("\\\\"):
        return Path("\\\\?\\UNC\\" + value[2:])
    return Path("\\\\?\\" + value)


ARCHIVES_DIR = Path("archives")
ARCHIVES_LOG_DIR = ARCHIVES_DIR / "log"
ARCHIVES_LOG_PATH = ARCHIVES_DIR / "log.md"

STATE_DB = Path(".llm-wiki/state.sqlite3")
PAGE_STATE_DB = Path(".llm-wiki/page-state.sqlite3")
KNOWLEDGE_DEPENDENCIES_DB = Path(".llm-wiki/knowledge-dependencies.sqlite3")
RETRIEVAL_DB_BY_SCOPE = {
    "active": Path(".llm-wiki/retrieval.sqlite3"),
    "archive": Path(".llm-wiki/archive-index.sqlite3"),
    "raw": Path(".llm-wiki/raw-retrieval.sqlite3"),
}
CITATION_TRACE_DIR = Path(".llm-wiki/citation-traces")
VECTOR_INDEX = Path(".llm-wiki/vector-index")
VECTOR_INDEX_BY_CORPUS = {
    "active": VECTOR_INDEX,
    "archive": VECTOR_INDEX.with_name("archive-vector-index"),
}
SHARED_SPEC_DIR = Path("wiki/entities/shared-specs")
SHARED_SPEC_SCOPES = frozenset({"general", "netsuite"})
SHARED_SPEC_TIERS = frozenset({"common", "scenarios"})
SHARED_SCRIPT_SUFFIXES = frozenset({".py", ".js", ".mjs", ".sh", ".ps1", ".json"})
ADMIN_PLANS_DIR = Path(".llm-wiki/admin-plans")
PRIVACY_AUDIT_DIR = Path(".llm-wiki/privacy-audit")
MIGRATIONS_DIR = Path(".llm-wiki/migrations")
LOG_OPERATION_INDEX = Path(".llm-wiki/log-operation-index.json")
LEGACY_ARCHIVE_MARKER = Path(".llm-wiki/legacy-archive-migration-v2.json")


TOP_LEVEL_DIRS = (
    Path("raw/sources"),
    Path("raw/sources/projects"),
    Path("raw/sources/file"),
    Path("raw/sources/references"),
    Path("raw/sources/chat"),
    Path("raw/assets"),
    Path("wiki/projects"),
    Path("wiki/concepts"),
    Path("wiki/entities"),
    Path("wiki/memories"),
    Path("archives/bundles"),
    Path("archives/.staging"),
    Path("archives/.pending"),
    Path(".obsidian"),
    Path(".llm-wiki/ingest-cache"),
    Path(".llm-wiki/graph-index"),
    Path(".llm-wiki/relation-candidates"),
)

INITIALIZED_PROJECTION_FILES = (
    Path("wiki/index.md"),
    Path("wiki/overview.md"),
    Path("wiki/log.md"),
)


_WIKI_PAGE_PREFIXES = (
    Path("wiki/projects"),
    Path("wiki/concepts"),
    Path("wiki/entities"),
    Path("wiki/memories"),
)
_WIKI_FORBIDDEN_PARTS = {"objects"}
_WIKI_FORBIDDEN_PREFIXES = (
    Path("wiki/code"),
    Path("wiki/decisions"),
    Path("wiki/troubleshooting"),
    Path("wiki/requirements"),
    Path("wiki/knowledge"),
    Path("wiki/synthesis"),
    Path("wiki/comparisons"),
    Path("wiki/maintenance"),
    Path("projects"),
)
_WIKI_PROJECT_SUBDIRS = {
    "specs",
    "plans",
    "troubleshooting",
    "researches",
}
_WIKI_RESERVED_STRUCTURE_PARTS = {
    "wiki",
    "projects",
    "concepts",
    "entities",
    "memories",
    "archives",
    *_WIKI_PROJECT_SUBDIRS,
}


DEFAULT_MEMORY_BRIEF_TEXT = """---
type: memory
title: Core / 简报
---

# Core / 简报

本页是跨任务常驻的短记忆，供新会话开场阅读。只写仍然成立、且检索时容易被任务词挤掉的内容。

适合写入：

- 偏好
- 硬性约束
- 当前在用的项目
- 常踩的坑

不要写入：项目规格、会话原文、整库目录或冗长流水账。保持简短。由 AI 按已证实的稳定事实自主维护；不要把未确认的猜测写成既成事实，若新旧偏好或约束存在冲突，先分析差异并交由人裁定。
"""


DEFAULT_FILES = {
    Path("purpose.md"): "# Purpose\n\n描述这个知识库的目标、关键问题和研究范围。\n",
    Path("wiki/index.md"): "---\ntype: index\n---\n\n# Index\n\n",
    Path("wiki/log.md"): "# Log\n\n",
    Path("wiki/overview.md"): "---\ntype: overview\n---\n\n# Overview\n\n",
    Path("wiki/concepts/index.md"): "---\ntype: index\n---\n\n# Concepts\n\n",
    Path("wiki/entities/index.md"): "---\ntype: index\n---\n\n# Entities\n\n",
    Path("wiki/memories/index.md"): "---\ntype: index\n---\n\n# Memories\n\n",
    Path("wiki/memories/brief.md"): DEFAULT_MEMORY_BRIEF_TEXT,
    ARCHIVES_LOG_PATH: "# Archives Log\n\n",
}


class WikiPathError(ValueError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


_SURFACE_CODE_MAPS: dict[str, dict[str, str]] = {
    "update": {
        "navigation_index_forbidden": "update_path_not_allowed",
        "invalid_wiki_path": "update_path_not_allowed",
    },
    "note_filename": {
        "invalid_path_component": "invalid_filename",
        "empty_segment": "invalid_filename",
    },
    "note_segment": {
        "invalid_path_component": "invalid_path_component",
        "empty_segment": "invalid_path_component",
    },
    "reference": {
        "invalid_wiki_path": "path_not_allowed",
        "navigation_index_forbidden": "path_not_allowed",
    },
    "io": {"navigation_index_forbidden": "invalid_wiki_path"},
    "ingest": {},
    "mutation": {},
    "provenance": {},
}


def translate_path_error(code: str, surface: str) -> str:
    """Translate a path code for one public surface.

    Unknown surfaces and codes pass through unchanged, as do surfaces with an
    explicitly empty mapping.
    """

    return _SURFACE_CODE_MAPS.get(surface, {}).get(code, code)


def projection_files_initialized(root: Path) -> bool:
    """判断固定投影集是否已完成初始化。

    裸 vault 的修复顺序是 navigation 先引导并生成 ``wiki/index.md``，
    overview 随后才生成 ``wiki/overview.md``，日志投影再补齐
    ``wiki/log.md``。因此只有固定投影集中的三个文件全部存在时，才算
    全量初始化完成；overview 调用方必须把只生成了 index 的中间态视为
    仍可 bootstrap 的状态，而不能把它误判成结构损坏。
    """

    return all((root / relative).is_file() for relative in INITIALIZED_PROJECTION_FILES)


def resolve_within_root(root: Path, relative: Path) -> Path:
    """Resolve *relative* below *root* or raise ``path_escape``."""

    path = (root / relative).resolve()
    if not path.is_relative_to(root):
        raise WikiPathError("path_escape", f"resolved path escapes vault root: {relative}")
    return path


def is_navigation_index_path(value: str | Path) -> bool:
    """Return whether *value* is an index owned by navigation projection."""

    path = _logical_path(value)
    parts = path.parts
    if path.name.casefold() != "index.md" or not parts or parts[0].casefold() != "wiki":
        return False
    if path == Path("wiki/index.md"):
        return True
    if path == Path("wiki/memories/index.md"):
        return True
    if len(parts) >= 3 and parts[1].casefold() in {"concepts", "entities"}:
        return True
    return len(parts) == 4 and parts[1].casefold() == "projects"


def validate_wiki_page_path(
    value: str | Path,
    *,
    allow_navigation_index: bool = False,
) -> Path:
    """Validate one vault-relative Wiki page path.

    This is the sole owner of page-prefix, path-segment, Windows-safety and
    generated-navigation-index policy. Callers translate ``WikiPathError``
    into their own stable public error envelope.
    """

    normalized = _logical_path(value)
    if normalized.is_absolute() or any(part in {"", ".", ".."} for part in normalized.parts):
        raise WikiPathError("path_escape", "page path must stay inside wiki root")
    if normalized.suffix.casefold() != ".md":
        raise WikiPathError("invalid_wiki_path", "wiki page must be a markdown file")

    navigation_index = is_navigation_index_path(normalized)
    if navigation_index and not allow_navigation_index:
        raise WikiPathError(
            "navigation_index_forbidden",
            "generated navigation indexes are writable only by navigation or admin boundaries",
        )
    if any(_starts_with(normalized, prefix) for prefix in _WIKI_FORBIDDEN_PREFIXES):
        raise WikiPathError("invalid_wiki_path", f"page path is outside the confirmed wiki structure: {normalized.as_posix()}")
    if any(part.casefold() in _WIKI_FORBIDDEN_PARTS for part in normalized.parts):
        raise WikiPathError("invalid_wiki_path", f"objects directories are not part of the confirmed wiki structure: {normalized.as_posix()}")
    if not navigation_index and not any(_starts_with(normalized, prefix) for prefix in _WIKI_PAGE_PREFIXES):
        raise WikiPathError("invalid_wiki_path", f"page path is outside the confirmed wiki structure: {normalized.as_posix()}")
    if _starts_with(normalized, Path("wiki/projects")) and not _is_valid_project_path(normalized):
        raise WikiPathError("invalid_wiki_path", f"project page path is outside the confirmed project structure: {normalized.as_posix()}")

    for part in normalized.parts:
        if part.casefold() in _WIKI_RESERVED_STRUCTURE_PARTS:
            continue
        stem = Path(part).stem if part.casefold().endswith(".md") else part
        try:
            safe_segment(stem)
        except WikiPathError:
            raise
        except ValueError as exc:
            raise WikiPathError("invalid_path_component", str(exc)) from exc
    return normalized


def _shared_asset_relative(value: str | Path) -> Path:
    parts = str(value).replace("\\", "/").split("/")
    if any(part in {"", ".", ".."} for part in parts) or (len(parts[0]) >= 2 and parts[0][1] == ":"):
        raise WikiPathError("path_escape", "shared asset path must be vault-relative")
    for part in parts:
        safe_segment(part)
    return Path(*parts)


def validate_shared_spec_page_path(value: str | Path, *, allow_legacy_flat: bool = False) -> Path:
    path = validate_wiki_page_path(_shared_asset_relative(value), allow_navigation_index=False)
    parts = path.parts
    if _starts_with(path, SHARED_SPEC_DIR) and (
        (allow_legacy_flat and len(parts) == 4)
        or (len(parts) == 7 and parts[3] in SHARED_SPEC_SCOPES and parts[4] == "specs" and parts[5] in SHARED_SPEC_TIERS)
    ):
        return path
    raise WikiPathError("shared_spec_path_required", "invalid shared spec path")


def is_shared_spec_page_path(value: str | Path, *, allow_legacy_flat: bool = False) -> bool:
    try:
        validate_shared_spec_page_path(value, allow_legacy_flat=allow_legacy_flat)
    except WikiPathError:
        return False
    return True


def validate_shared_spec_script_path(value: str | Path) -> Path:
    path = _shared_asset_relative(value)
    parts = path.parts
    if (
        _starts_with(path, SHARED_SPEC_DIR)
        and len(parts) == 6
        and parts[3] in SHARED_SPEC_SCOPES
        and parts[4] == "scripts"
        and path.suffix.casefold() in SHARED_SCRIPT_SUFFIXES
    ):
        safe_segment(path.stem)
        return path
    raise WikiPathError("shared_script_path_required", "invalid shared script path")


def is_shared_spec_script_path(value: str | Path) -> bool:
    try:
        validate_shared_spec_script_path(value)
    except WikiPathError:
        return False
    return True


def resolve_shared_asset_path(root: Path, relative: Path) -> Path:
    candidate = root / relative
    for path in (candidate, *candidate.parents):
        if path == root:
            break
        is_junction = getattr(path, "is_junction", None)
        if path.is_symlink() or (is_junction and is_junction()):
            raise WikiPathError("path_escape", "shared asset path cannot contain a link")
    target = resolve_within_root(root, relative)
    if target != candidate:
        raise WikiPathError("path_escape", "shared asset path cannot contain a link")
    return target


def admin_wiki_page_file(
    vault_root: str | Path,
    value: str | Path,
    *,
    allow_missing: bool = False,
) -> Path:
    """Resolve one admin Wiki page while preserving only physical boundaries.

    This is intentionally different from :func:`validate_wiki_page_path`:
    admin maintenance may inspect or repair legacy/maintenance prefixes and
    generated navigation indexes, so it does not apply the ordinary writer's
    forbidden-prefix or navigation-index policy.  It still requires a
    vault-relative ``wiki/`` Markdown path, validates every Windows-safe path
    segment, and rejects symlink/logical escapes from ``vault_root``.
    """

    root = Path(vault_root).expanduser().resolve()
    normalized = _logical_path(value)
    if normalized.is_absolute() or any(part in {"", ".", ".."} for part in normalized.parts):
        raise WikiPathError("path_escape", "admin page path must stay inside wiki root")
    if not normalized.parts or normalized.parts[0].casefold() != "wiki":
        raise WikiPathError("invalid_wiki_path", "admin page path must be under wiki/")
    if normalized.suffix.casefold() != ".md":
        raise WikiPathError("invalid_wiki_path", "admin page must be a markdown file")
    for part in normalized.parts[1:]:
        stem = Path(part).stem if part.casefold().endswith(".md") else part
        safe_segment(stem)
    candidate = resolve_within_root(root, normalized)
    if not allow_missing and not candidate.is_file():
        raise WikiPathError("page_not_found", "admin page does not exist")
    return candidate


def _logical_path(value: str | Path) -> Path:
    if isinstance(value, Path):
        return Path(*value.parts)
    return Path(str(value).replace("\\", "/"))


def _starts_with(path: Path, prefix: Path) -> bool:
    return path.parts[: len(prefix.parts)] == prefix.parts


def _is_valid_project_path(path: Path) -> bool:
    parts = path.parts
    if len(parts) == 4 and parts[3].casefold() == "index.md":
        return True
    return len(parts) >= 5 and parts[3] in _WIKI_PROJECT_SUBDIRS


def safe_segment(value: str) -> str:
    if not value:
        raise WikiPathError("empty_segment", "path segment is required")
    path = Path(value)
    if (
        "/" in value
        or "\\" in value
        or path.is_absolute()
        or any(part in {"", ".", ".."} for part in path.parts)
        or len(path.parts) != 1
    ):
        raise WikiPathError("path_escape", "value must be a single safe path segment")
    if _has_windows_reserved_character(value) or value.endswith((".", " ")) or _is_windows_reserved_device_name(value):
        raise WikiPathError("invalid_path_component", "value contains a Windows-invalid path component")
    return value


def create_wiki_root(vault_root: str | Path) -> None:
    root = Path(vault_root).expanduser().resolve()
    root.mkdir(parents=True, exist_ok=True)
    for relative_dir in TOP_LEVEL_DIRS:
        (root / relative_dir).mkdir(parents=True, exist_ok=True)
    for relative_file, default_text in DEFAULT_FILES.items():
        target = root / relative_file
        target.parent.mkdir(parents=True, exist_ok=True)
        if not target.exists():
            target.write_text(default_text, encoding="utf-8")


def slug(
    value: str,
    *,
    lowercase: bool = True,
    fallback: str = "page",
    ascii_punctuation: bool = False,
) -> str:
    """Return the canonical filename/wikilink slug.

    The default mode is used for new canonical references: Unicode word
    characters are preserved, separators collapse to ``-``, and the result
    is lower-case with a deterministic ``page`` fallback.  ``lowercase``,
    ``fallback`` and ``ascii_punctuation`` are explicit compatibility knobs
    for legacy note filenames; they reuse this owner instead of introducing
    another slug policy.
    """
    text = value.strip()
    if ascii_punctuation:
        punctuation = re.escape(string.punctuation)
        text = re.sub(rf"[\s{punctuation}]+", "-", text)
    else:
        text = re.sub(r"[\s\W]+", "-", text, flags=re.UNICODE)
    text = re.sub(r"-+", "-", text).strip("-")
    if lowercase:
        text = text.lower()
    return text[:80].rstrip("-") or fallback


def _has_windows_reserved_character(value: str) -> bool:
    return any(char in WINDOWS_RESERVED_CHARS or ord(char) < 32 for char in value)


def _is_windows_reserved_device_name(value: str) -> bool:
    base = value.split(".", 1)[0].upper()
    if base in WINDOWS_RESERVED_DEVICE_NAMES:
        return True
    return len(base) == 4 and base[:3] in WINDOWS_RESERVED_DEVICE_PREFIXES and base[3] in WINDOWS_RESERVED_DEVICE_SUFFIXES
