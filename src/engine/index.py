"""Rebuildable SQLite projections of active, raw and immutable archive files."""
from __future__ import annotations

import json
import os
import sqlite3
import stat
import threading
import weakref
from types import SimpleNamespace
from hashlib import sha256
from stat import S_ISDIR
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal
from urllib.parse import quote
from time import monotonic

from common.privacy import Privacy, io_path
from common.privacy_policy import LocatorError, normalize_vault_relative, redact_storage_value
from common.redaction import REDACTION_PATTERNS
from engine.archive import Bundle, bundles
from engine.files import PENDING, STATE, EngineError, digest, read, scan, vault_lock
from engine.markdown import Page, parse
from retrieval.graph_edges import (
    PAGE_TARGET_RELATION_KINDS, SOURCE, WIKILINK, PageLink, decode_paths, encode_paths, extract_page_links,
    resolve_wikilink,
)
from retrieval.lexical_analyzer import code_tokens, cjk_tokens, normalize
Scope = Literal["active", "raw", "archive"]
SCOPES: tuple[Scope, ...] = ("active", "raw", "archive")
INDEX_SCHEMA_VERSION = 4
RAW_TEXT = {".md", ".txt", ".json", ".yaml", ".yml", ".csv"}
_RAW_SUFFIXES = tuple(RAW_TEXT)
_RAW_NOISE = {".git", ".obsidian", "node_modules", "__pycache__", ".venv"}


def _close_snapshot_connections(
    connections: dict[tuple[int, Scope], tuple[sqlite3.Connection, int]], lock: threading.RLock,
) -> None:
    with lock:
        for conn, _ in connections.values():
            conn.close()
        connections.clear()
_PAGE = """
page_path TEXT NOT NULL, page_id TEXT, title TEXT NOT NULL, page_type TEXT NOT NULL,
asset_kind TEXT NOT NULL DEFAULT 'doc', project TEXT NOT NULL DEFAULT '', entity TEXT NOT NULL DEFAULT '',
tags_json TEXT NOT NULL DEFAULT '[]', aliases_json TEXT NOT NULL DEFAULT '[]',
questions_json TEXT NOT NULL DEFAULT '[]', applies_to_json TEXT NOT NULL DEFAULT '{}',
conditions TEXT NOT NULL DEFAULT '', lifecycle TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'active', size_bytes INTEGER NOT NULL DEFAULT 0,
mtime_ns INTEGER NOT NULL DEFAULT 0, updated_at TEXT NOT NULL DEFAULT '',
 content_hash TEXT NOT NULL,description TEXT NOT NULL DEFAULT '',tier TEXT NOT NULL DEFAULT 'fact',
 superseded_by TEXT NOT NULL DEFAULT '',
 simhash64 INTEGER,distilled INTEGER NOT NULL DEFAULT 0
"""
_FACT = """
short_id TEXT NOT NULL, page_path TEXT NOT NULL, project TEXT NOT NULL DEFAULT '',
entity TEXT NOT NULL, fact_key TEXT NOT NULL, value TEXT NOT NULL, evidence TEXT NOT NULL DEFAULT '',
status TEXT NOT NULL, superseded_by TEXT, valid_until TEXT, updated_at TEXT NOT NULL DEFAULT '',
content_hash TEXT NOT NULL
"""


def _schema(scope: Scope) -> str:
    archive = scope == "archive"
    prefix = "archive_id TEXT NOT NULL, " if archive else ""
    joint = "archive_id, " if archive else ""
    index = """CREATE UNIQUE INDEX IF NOT EXISTS idx_pages_page_id_unique
                  ON pages(page_id) WHERE page_id IS NOT NULL;
               CREATE UNIQUE INDEX IF NOT EXISTS idx_facts_active_key_unique
                  ON facts(project, entity, fact_key) WHERE status = 'active';""" if not archive else ""
    return f"""
        CREATE TABLE IF NOT EXISTS meta_state (key TEXT PRIMARY KEY, val TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS archive_bundles (
            archive_id TEXT PRIMARY KEY, manifest_path TEXT NOT NULL, archived_at TEXT NOT NULL,
            reason TEXT NOT NULL, restorable INTEGER NOT NULL, replaced_by TEXT
        );
        CREATE TABLE IF NOT EXISTS pages (
            {prefix}{_PAGE}, PRIMARY KEY ({joint}page_path)
            {", FOREIGN KEY(archive_id) REFERENCES archive_bundles(archive_id) ON DELETE CASCADE" if archive else ""}
        );
        CREATE TABLE IF NOT EXISTS facts (
            {prefix}{_FACT}, PRIMARY KEY ({joint}short_id),
            FOREIGN KEY({joint}page_path) REFERENCES pages({joint}page_path) ON DELETE CASCADE
        );
        {index}
        CREATE INDEX IF NOT EXISTS idx_pages_project_type ON pages(project,page_type,lifecycle);
        {"CREATE INDEX IF NOT EXISTS idx_pages_distilled ON pages(distilled);" if scope == "raw" else ""}
        CREATE INDEX IF NOT EXISTS idx_facts_page ON facts({joint}page_path);
        CREATE TABLE IF NOT EXISTS passages (
            archive_id TEXT NOT NULL, page_path TEXT NOT NULL, ordinal INTEGER NOT NULL,
            heading TEXT NOT NULL, body TEXT NOT NULL, PRIMARY KEY(archive_id,page_path,ordinal)
        );
        CREATE VIRTUAL TABLE IF NOT EXISTS passages_fts USING fts5(
            archive_id UNINDEXED,page_path UNINDEXED,ordinal UNINDEXED,
            entity_aliases,title_desc_key,code_tokens,cjk_tokens
        );
        CREATE VIRTUAL TABLE IF NOT EXISTS facts_fts USING fts5(
            archive_id UNINDEXED,short_id UNINDEXED,terms
        );
        CREATE TABLE IF NOT EXISTS entity_aliases(
            archive_id TEXT NOT NULL,alias_norm TEXT NOT NULL,page_path TEXT NOT NULL,
            project TEXT NOT NULL DEFAULT '',entity TEXT NOT NULL DEFAULT '',page_id TEXT,
            PRIMARY KEY(archive_id,alias_norm,page_path)
        );
        CREATE INDEX IF NOT EXISTS idx_entity_aliases_lookup ON entity_aliases(archive_id,alias_norm,project);
        CREATE TABLE IF NOT EXISTS graph_edges(
            archive_id TEXT NOT NULL,page_path TEXT NOT NULL,kind TEXT NOT NULL,target TEXT NOT NULL,
            paths TEXT NOT NULL,stem TEXT NOT NULL,rel_type TEXT NOT NULL DEFAULT 'links_to',
            PRIMARY KEY(archive_id,page_path,kind,target)
        );
    """


def _schema_complete(conn: sqlite3.Connection, scope: Scope) -> bool:
    archive = {"archive_id"} if scope == "archive" else set()
    required = {
        "meta_state": {"key", "val"},
        "pages": archive | set("page_path page_id title page_type asset_kind project entity tags_json aliases_json "
                               "questions_json applies_to_json conditions lifecycle status size_bytes mtime_ns "
                               "updated_at content_hash description tier superseded_by simhash64 distilled".split()),
        "facts": archive | set("short_id page_path project entity fact_key value evidence status superseded_by "
                               "valid_until updated_at content_hash".split()),
        "passages": {"archive_id", "page_path", "ordinal", "heading", "body"},
        "passages_fts": {"archive_id", "page_path", "ordinal", "entity_aliases", "title_desc_key", "code_tokens", "cjk_tokens"},
        "facts_fts": {"archive_id", "short_id", "terms"},
        "entity_aliases": {"archive_id", "alias_norm", "page_path", "project", "entity", "page_id"},
        "graph_edges": {"archive_id", "page_path", "kind", "target", "paths", "stem", "rel_type"},
        "archive_bundles": {"archive_id", "manifest_path", "archived_at", "reason", "restorable", "replaced_by"},
    }
    return all(
        columns <= {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
        for table, columns in required.items()
    )


def _decode_raw_term_df(value: str | None) -> dict[str, int] | None:
    if value is None:
        return None
    try:
        decoded = json.loads(value)
    except (TypeError, ValueError):
        return None
    if not isinstance(decoded, dict) or any(
        not isinstance(term, str) or not term or type(page_count) is not int or page_count < 1
        for term, page_count in decoded.items()
    ):
        return None
    return decoded


def _path_set_hash(paths: set[str]) -> str:
    encoded = json.dumps(sorted(paths), ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return sha256(encoded).hexdigest()


def _load_raw_term_df(conn: sqlite3.Connection) -> dict[str, int] | None:
    row = conn.execute("SELECT val FROM meta_state WHERE key='raw_term_df'").fetchone()
    return _decode_raw_term_df(str(row[0])) if row is not None else None


def _page_term_df(conn: sqlite3.Connection) -> dict[str, int]:
    term_df: dict[str, int] = {}
    current_identity: tuple[str, str] | None = None
    page_terms: set[str] = set()

    def add_page_terms() -> None:
        for term in page_terms:
            term_df[term] = term_df.get(term, 0) + 1

    for row in conn.execute(
        "SELECT archive_id,page_path,entity_aliases,title_desc_key,code_tokens,cjk_tokens "
        "FROM passages_fts ORDER BY archive_id,page_path,ordinal"
    ):
        identity = (str(row[0] or ""), str(row[1]))
        if current_identity is not None and identity != current_identity:
            add_page_terms()
            page_terms.clear()
        current_identity = identity
        page_terms.update(" ".join(str(value or "") for value in row[2:]).split())
    if current_identity is not None:
        add_page_terms()
    return term_df


@dataclass(frozen=True)
class Document:
    path: str
    data: bytes
    mtime_ns: int
    archive_id: str = ""

    def page(self, *, strict_frontmatter: bool = True) -> Page:
        if is_shared_script(self.path):
            return Page({}, self.data.decode(), (), ())
        return parse(self.data.decode("utf-8"), strict_frontmatter=strict_frontmatter)


def documents(root: Path, scope: Scope, check: Callable[[], None] | None = None) -> Iterator[Document]:
    if scope == "archive":
        for _, bundle in bundles(root):
            yield from archive_documents(bundle)
    else:
        directory = "wiki" if scope == "active" else "raw"
        root_prefix = root.as_posix().rstrip("/") + "/"
        for file in scan(root, directory, "*"):
            if check is not None:
                check()
            relative = file.as_posix().removeprefix(root_prefix)
            if scope == "raw" and _raw_ignored(relative):
                continue
            if scope == "raw" and file.suffix.lower() not in RAW_TEXT:
                continue
            if scope == "active" and not _active_document(relative):
                continue
            try:
                normalize_vault_relative(relative)
            except LocatorError as exc:
                if exc.code != "sensitive_locator":
                    raise
                continue
            with io_path(file).open("rb") as stream:
                before = os.fstat(stream.fileno())
                data = stream.read()
                after = io_path(file).lstat()
            Privacy.check_link(after)
            if (before.st_ino, before.st_mtime_ns, before.st_size) != (after.st_ino, after.st_mtime_ns, after.st_size):
                raise EngineError("source_changed_during_read")
            yield Document(relative, data, after.st_mtime_ns)


def archive_documents(bundle: Bundle) -> Iterator[Document]:
    for path, data in bundle.members.items():
        if (_active_document(path)
                or path.startswith("raw/") and Path(path).suffix.lower() in RAW_TEXT):
            yield Document(path, data, 0, bundle.manifest.archive_id)


def is_shared_script(relative: str) -> bool:
    parts = relative.casefold().split("/")
    return parts[:3] == ["wiki", "entities", "shared-specs"] and "scripts" in parts[3:-1]


def is_script_cache(relative: str) -> bool:
    path = relative.casefold()
    return (path.endswith((".pyc", ".pyo")) or "/__pycache__/" in path) and is_shared_script(relative)


def _active_document(relative: str) -> bool:
    return (relative.lower().endswith(".md") or is_shared_script(relative)) and not is_script_cache(relative)


def _raw_ignored(relative: str) -> bool:
    return any(part.startswith(".") or part.casefold() in _RAW_NOISE for part in relative.split("/"))


@lru_cache(maxsize=16_384)
def _check_fingerprint_segment(part: str) -> None:
    Privacy.check_segment(part)


@lru_cache(maxsize=16_384)
def _fingerprint_path_is_safe(relative: str) -> bool:
    for part in relative.split("/"):
        _check_fingerprint_segment(part)
    normalize_vault_relative(relative, check_sensitive=False)
    return not any(pattern.search(relative) for pattern, _ in REDACTION_PATTERNS)


def fingerprint(docs: list[Document], archive_rows: list[tuple[Any, ...]]) -> str:
    items = sorted((doc.archive_id, doc.path, doc.mtime_ns, digest(doc.data)) for doc in docs)
    return str(digest(json.dumps([items, sorted(archive_rows)]).encode()))


def _metadata_fingerprint(items: Iterable[tuple[str, int, int]]) -> str:
    ordered = items if isinstance(items, list) else list(items)
    ordered.sort()
    hasher = sha256()
    hasher.update(b"[")
    for offset in range(0, len(ordered), 256):
        encoded = json.dumps(ordered[offset : offset + 256], separators=(",", ":")).encode()
        if offset:
            hasher.update(b",")
        hasher.update(encoded[1:-1])
    hasher.update(b"]")
    return hasher.hexdigest()



def tree_fingerprint(
    root: Path, scope: Scope, check: Callable[[], None] | None = None,
    known_docs: dict[str, Document] | None = None,
) -> str:
    # Same bytes and relative paths as fingerprint(list(documents(...))).
    directory = "wiki" if scope == "active" else "raw"
    root_prefix = root.as_posix().rstrip("/") + "/"
    base = Privacy.path(root, directory)
    items: list[tuple[str, str, int, str | None]] = []
    pending = [base]
    while pending:
        folder = pending.pop()
        try:
            with os.scandir(io_path(folder)) as entries:
                children = sorted(entries, key=lambda item: item.name)
        except FileNotFoundError:
            if folder == base:
                break
            raise
        subdirs: list[Path] = []
        for entry in children:
            info = entry.stat(follow_symlinks=False)
            Privacy.check_link(info)
            Privacy.check_segment(entry.name)
            if S_ISDIR(info.st_mode):
                subdirs.append(folder / entry.name)
                continue
            if check is not None:
                check()
            entry_path = folder / entry.name
            relative = entry_path.as_posix().removeprefix(root_prefix)
            if scope == "raw" and _raw_ignored(relative):
                continue
            suffix = Path(entry.name).suffix.lower()
            if scope == "raw" and suffix not in RAW_TEXT:
                continue
            if scope == "active" and not _active_document(relative):
                continue
            try:
                normalize_vault_relative(relative)
            except LocatorError as exc:
                if exc.code != "sensitive_locator":
                    raise
                continue
            known = (known_docs or {}).get(relative)
            if known is not None and known.mtime_ns == info.st_mtime_ns and len(known.data) == info.st_size:
                items.append(("", relative, info.st_mtime_ns, digest(known.data)))
                continue
            flags = os.O_RDONLY | getattr(os, "O_BINARY", 0)
            fd = os.open(io_path(entry_path), flags)
            try:
                before = os.fstat(fd)
                data = bytearray()
                while len(data) < before.st_size:
                    chunk = os.read(fd, before.st_size - len(data))
                    if not chunk:
                        break
                    data += chunk
            finally:
                os.close(fd)
            after = io_path(entry_path).lstat()
            Privacy.check_link(after)
            if (before.st_ino, before.st_mtime_ns, before.st_size) != (after.st_ino, after.st_mtime_ns, after.st_size):
                raise EngineError("source_changed_during_read")
            items.append(("", relative, after.st_mtime_ns, digest(bytes(data))))
        pending.extend(reversed(subdirs))
    return str(digest(json.dumps([sorted(items), []]).encode()))


def tree_meta_fingerprint(root: Path, scope: Scope, check: Callable[[], None] | None = None) -> str:
    directory = "wiki" if scope == "active" else "raw"
    base = os.fspath(io_path(Privacy.path(root, directory)))
    items: list[tuple[str, int, int]] = []
    pending = [(base, directory)]
    while pending:
        folder, relative_folder = pending.pop()
        subdirs: list[tuple[str, str]] = []
        try:
            with os.scandir(folder) as entries:
                for entry in entries:
                    name = entry.name
                    folded = name.casefold()
                    if scope == "raw" and (name.startswith(".") or folded in _RAW_NOISE):
                        continue
                    info = entry.stat(follow_symlinks=False)
                    Privacy.check_link(info)
                    relative = f"{relative_folder}/{name}"
                    if stat.S_ISDIR(info.st_mode):
                        _check_fingerprint_segment(name)
                        subdirs.append((os.path.join(folder, name), relative))
                        continue
                    if check is not None:
                        check()
                    has_suffix = name.rfind(".") > 0
                    if scope == "raw" and (not has_suffix or not folded.endswith(_RAW_SUFFIXES)):
                        continue
                    if scope == "active" and not _active_document(relative):
                        continue
                    if not _fingerprint_path_is_safe(relative):
                        continue
                    items.append((relative, info.st_size, info.st_mtime_ns))
        except FileNotFoundError:
            if folder == base:
                break
            raise
        pending.extend(subdirs)
    return _metadata_fingerprint(items)


def install_page_filter(
    conn: sqlite3.Connection, scope: Scope, *, project: str | None = None, page_type: str | None = None,
    status: str | None = None, tier: str | None = None, tags: tuple[str, ...] = (),
    path_prefix: str | None = None,
) -> tuple[str, tuple[Any, ...]]:
    clauses: list[str] = []
    params: list[Any] = []
    if project:
        if project.isascii():
            clauses.append("(p.project='' OR lower(p.project)=?)")
        else:
            conn.create_function(
                "casefold_project", 1, lambda value: str(value or "").casefold(), deterministic=True,
            )
            clauses.append("(p.project='' OR casefold_project(p.project)=?)")
        params.append(project.casefold())
    if page_type:
        clauses.append("(p.page_type=? OR p.page_type='')" if page_type == scope else "p.page_type=?")
        params.append(page_type)
    if status:
        clauses.append("p.status=?")
        params.append(status)
    if tier:
        clauses.append("p.tier=?")
        params.append(tier)
    if path_prefix:
        prefix = str(path_prefix).replace("\\", "/").strip(" /").rstrip("/")
        if prefix:
            clauses.append("(p.page_path=? OR (p.page_path>=? AND p.page_path<?))")
            params.extend((prefix, f"{prefix}/", f"{prefix}0"))
    if tags:
        requested = frozenset(tags)

        def matches(row_tags: str) -> int:
            try:
                raw_tags = json.loads(row_tags)
            except (TypeError, ValueError):
                return 0
            return int(isinstance(raw_tags, list) and requested <= {str(tag) for tag in raw_tags})

        conn.create_function("matches_page", 1, matches, deterministic=True)
        clauses.append("matches_page(p.tags_json)")
    return ("AND " + " AND ".join(clauses) if clauses else "", tuple(params))


class IndexStore:
    def __init__(self, root: str | Path, *, lock_timeout: float = 2.0) -> None:
        self.root = Path(root).resolve()
        self.lock_timeout = lock_timeout
        self._snapshot_lock = threading.RLock()
        self._snapshot_connections: dict[tuple[int, Scope], tuple[sqlite3.Connection, int]] = {}
        self._schema_cache: set[tuple[str, int, int]] = set()
        self._projection_cache: dict[Scope, tuple[tuple[str, int, int], dict[str, Any]]] = {}
        self._freshness_cache: dict[tuple[Scope, str, int, int, str, str], tuple[str, float]] = {}
        self._finalizer = weakref.finalize(self, _close_snapshot_connections, self._snapshot_connections,
                                           self._snapshot_lock)

    def path(self, scope: Scope) -> Path:
        if scope not in SCOPES:
            raise EngineError("invalid_scope")
        return Privacy.path(self.root, f"{STATE}/{scope}.sqlite3")

    def _check_pending(self, scope: Scope) -> None:
        pending = read(Privacy.path(self.root, PENDING))
        if pending is None:
            return
        try:
            scopes = json.loads(pending)["affected_scopes"]
        except (ValueError, TypeError, KeyError) as exc:
            raise EngineError("recovery_pending") from exc
        if not isinstance(scopes, list) or scope in scopes or any(item not in SCOPES for item in scopes):
            raise EngineError("recovery_pending")

    @contextmanager
    def snapshot(self, scope: Scope) -> Iterator[sqlite3.Connection]:
        path = self.path(scope)
        pending_path = Privacy.path(self.root, PENDING)
        if io_path(pending_path).exists():
            self._discard_snapshot(scope)
        self._check_pending(scope)
        if not io_path(path).is_file():
            raise EngineError("index_missing")
        wal = path.with_name(path.name + "-wal")
        shm = path.with_name(path.name + "-shm")
        if io_path(wal).exists() and not io_path(shm).exists():
            raise EngineError("index_unavailable")
        stat_result = io_path(path).stat()
        inode = stat_result.st_ino
        key = (threading.get_ident(), scope)
        db_path = os.fspath(io_path(path))

        def open_snapshot() -> sqlite3.Connection:
            uri_path = quote(db_path, safe="")
            connection = sqlite3.connect(f"file:{uri_path}?mode=ro", uri=True, timeout=min(self.lock_timeout, 0.1),
                                         check_same_thread=False)
            connection.row_factory = sqlite3.Row
            return connection

        with self._snapshot_lock:
            current = self._snapshot_connections.get(key)
            if current is not None and current[1] != inode:
                current[0].close()
                del self._snapshot_connections[key]
                current = None
            reused = current is not None
            conn = current[0] if current is not None else open_snapshot()
        persistent = reused
        try:
            conn.execute("BEGIN")
            journal_mode = str(conn.execute("PRAGMA journal_mode").fetchone()[0]).casefold()
            if journal_mode != "wal" and persistent:
                conn.rollback()
                with self._snapshot_lock:
                    if self._snapshot_connections.get(key, (None, 0))[0] is conn:
                        del self._snapshot_connections[key]
                persistent = False
                conn.close()
                conn = open_snapshot()
                conn.execute("BEGIN")
                journal_mode = str(conn.execute("PRAGMA journal_mode").fetchone()[0]).casefold()
            if journal_mode == "wal" and not persistent:
                with self._snapshot_lock:
                    self._snapshot_connections[key] = (conn, inode)
                persistent = True
            elif journal_mode != "wal":
                with self._snapshot_lock:
                    self._schema_cache = {item for item in self._schema_cache if item[0] != db_path}
                    self._projection_cache.pop(scope, None)
                    self._freshness_cache = {
                        item: value for item, value in self._freshness_cache.items() if item[0] != scope
                    }
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            data_version = int(conn.execute("PRAGMA data_version").fetchone()[0])
            schema_key = (db_path, inode, data_version)
            if version != INDEX_SCHEMA_VERSION:
                raise EngineError("index_incompatible")
            with self._snapshot_lock:
                valid_schema = schema_key in self._schema_cache
            if not valid_schema:
                if not _schema_complete(conn, scope):
                    raise EngineError("index_incompatible")
                if journal_mode == "wal":
                    with self._snapshot_lock:
                        self._schema_cache = {item for item in self._schema_cache if item[0] != db_path}
                        self._schema_cache.add(schema_key)
            yield conn
            self._check_pending(scope)
        except sqlite3.OperationalError as exc:
            if getattr(exc, "sqlite_errorcode", 0) & 0xFF in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                raise EngineError("index_unavailable") from exc
            raise
        finally:
            try:
                conn.set_progress_handler(None, 0)
                if conn.in_transaction:
                    conn.rollback()
            finally:
                if not persistent:
                    conn.close()

    def close(self) -> None:
        """Release idle read handles before index replacement or object teardown."""
        with self._snapshot_lock:
            for conn, _ in self._snapshot_connections.values():
                conn.close()
            self._snapshot_connections.clear()
            self._schema_cache.clear()
            self._projection_cache.clear()
            self._freshness_cache.clear()

    def _discard_snapshot(self, scope: Scope) -> None:
        with self._snapshot_lock:
            for key, (conn, _) in list(self._snapshot_connections.items()):
                if key[1] == scope:
                    conn.close()
                    del self._snapshot_connections[key]
            self._schema_cache.clear()
            self._projection_cache.pop(scope, None)
            self._freshness_cache = {key: value for key, value in self._freshness_cache.items() if key[0] != scope}

    def projection(self, scope: Scope, conn: sqlite3.Connection) -> dict[str, Any]:
        path = self.path(scope)
        inode = io_path(path).stat().st_ino
        key = (os.fspath(io_path(path)), inode, int(conn.execute("PRAGMA data_version").fetchone()[0]))
        with self._snapshot_lock:
            cached = self._projection_cache.get(scope)
            if cached is not None and cached[0] == key:
                return cached[1]

        if scope == "raw":
            raw_aliases = frozenset(row[0] for row in conn.execute(
                "SELECT DISTINCT alias_norm FROM entity_aliases WHERE archive_id=''"
            ))
            page_count = int(conn.execute("SELECT count(*) FROM pages").fetchone()[0])
            raw_term_frequencies = _load_raw_term_df(conn)
            if raw_term_frequencies is not None and any(
                value > page_count for value in raw_term_frequencies.values()
            ):
                raw_term_frequencies = None
            projection = {
                "aliases": raw_aliases,
                "pages": {},
                "graph_edges": {},
                "superseded_page_ids": frozenset(),
                "superseded_paths": frozenset(),
                "page_count": page_count,
                "term_df": raw_term_frequencies or {},
                "term_df_cached": raw_term_frequencies is not None,
                "contradicts": {},
            }
            with self._snapshot_lock:
                self._projection_cache[scope] = (key, projection)
            return projection

        aliases_by_name: dict[str, list[tuple[str, str, str, str]]] = {}
        for row in conn.execute("SELECT archive_id,alias_norm,page_path,project,page_id FROM entity_aliases"):
            aliases_by_name.setdefault(row[1], []).append((row[0], row[2], row[3], row[4]))
        pages: dict[str, dict[str, dict[str, Any]]] = {}
        stems: dict[str, dict[str, list[str]]] = {}
        candidates: dict[str, dict[str, Any]] = {}
        page_archive = "archive_id" if scope == "archive" else "''"
        for row in conn.execute(f"SELECT {page_archive} AS archive_id,page_path,page_id,title,tier,status,superseded_by FROM pages"):
            archive_id, page_path = str(row[0] or ""), row[1]
            pages.setdefault(archive_id, {})[page_path] = dict(row)
            stems.setdefault(archive_id, {}).setdefault(Path(page_path).stem.casefold(), []).append(page_path)
            candidates.setdefault(archive_id, {})[page_path] = SimpleNamespace(
                rel=page_path, frontmatter={"id": row[2]})
        graph_edges: dict[tuple[str, str], list[tuple[str, str, str, str, str]]] = {}
        superseded_page_ids: set[str] = set()
        superseded_paths: set[tuple[str, str]] = set()
        supersede_seeds: set[tuple[str, str]] = set()
        supersedes: dict[tuple[str, str], set[str]] = {}
        contradicts: dict[tuple[str, str], set[str]] = {}
        page_count = sum(len(rows) for rows in pages.values())
        term_frequencies = _page_term_df(conn)
        term_df_cached = True
        for archive_id, rows in pages.items():
            for page_path, page in rows.items():
                if str(page.get("status") or "").casefold() in {"superseded", "deprecated"} or str(page.get("superseded_by") or "").strip():
                    superseded_paths.add((archive_id, page_path))
        for row in conn.execute("SELECT archive_id,page_path,kind,target,paths,stem,rel_type FROM graph_edges"):
            archive_id, source = str(row[0] or ""), row[1]
            edge = (row[2], row[3], row[4], row[5], row[6])
            graph_edges.setdefault((archive_id, source), []).append(edge)
            if row[6] in {"supersedes", "contradicts"}:
                link = PageLink(str(row[6]), row[3], decode_paths(row[4]), row[5])
                target_path = resolve_wikilink(link, candidates.get(archive_id, {}), stems.get(archive_id, {}))
            else:
                target_path = None
            if row[6] == "supersedes":
                superseded_page_ids.add(str(row[3]))
                source_status = str(pages.get(archive_id, {}).get(source, {}).get("status") or "").casefold()
                if target_path and target_path != source:
                    supersedes.setdefault((archive_id, source), set()).add(target_path)
                    if source_status not in {"superseded", "deprecated"}:
                        superseded_paths.add((archive_id, target_path))
                        supersede_seeds.add((archive_id, target_path))
            if row[6] == "contradicts" and target_path and target_path != source:
                contradicts.setdefault((archive_id, source), set()).add(target_path)
                contradicts.setdefault((archive_id, target_path), set()).add(source)
        for archive_id, rows in pages.items():
            pending = [path for scope_id, path in supersede_seeds if scope_id == archive_id]
            while pending:
                current = pending.pop()
                for older in supersedes.get((archive_id, current), ()):
                    identity = (archive_id, older)
                    if identity not in superseded_paths:
                        superseded_paths.add(identity)
                        pending.append(older)
        contradicts = {key: {path for path in values if (key[0], key[1]) not in superseded_paths
                             and (key[0], path) not in superseded_paths}
                       for key, values in contradicts.items()}
        contradicts = {key: values for key, values in contradicts.items() if values}
        projection = {
            "aliases": {name: tuple(rows) for name, rows in aliases_by_name.items()},
            "pages": pages,
            "graph_edges": {name: tuple(rows) for name, rows in graph_edges.items()},
            "superseded_page_ids": frozenset(superseded_page_ids),
            "superseded_paths": frozenset(path for _, path in superseded_paths),
            "page_count": page_count,
            "term_df": term_frequencies,
            "term_df_cached": term_df_cached,
            "contradicts": {name: frozenset(paths) for name, paths in contradicts.items()},
        }
        with self._snapshot_lock:
            self._projection_cache[scope] = (key, projection)
        return projection

    def status(self, scope: Scope) -> dict[str, Any]:
        with self.snapshot(scope) as conn:
            return self._status(conn, scope)

    @staticmethod
    def _status(conn: sqlite3.Connection, scope: Scope) -> dict[str, Any]:
        result = {
            "scope": scope,
            "page_count": conn.execute("SELECT count(*) FROM pages").fetchone()[0],
            "write_epoch": int(conn.execute("SELECT val FROM meta_state WHERE key='write_epoch'").fetchone()[0]),
        }
        if scope == "archive":
            result["bundle_count"] = conn.execute("SELECT count(*) FROM archive_bundles").fetchone()[0]
        return result

    def list_pages(
        self, scope: Scope, *, project: str | None = None, page_type: str | None = None,
        tags: tuple[str, ...] = (), path_prefix: str | None = None, offset: int = 0,
        page_size: int = 50, include_status: bool = False,
    ) -> dict[str, Any]:
        with self.snapshot(scope) as conn:
            filters, filter_params = install_page_filter(
                conn, scope, project=project, page_type=page_type, tags=tags, path_prefix=path_prefix)
            bundle = ",p.archive_id" if scope == "archive" else ""
            rows = conn.execute(
                f"""SELECT p.page_path AS path,p.page_id,p.title,p.page_type AS type,p.project,
                           p.tags_json,p.content_hash,p.asset_kind,p.applies_to_json,p.conditions,
                           p.description,p.tier,p.updated_at AS updated,p.status{bundle}
                      FROM pages p WHERE 1 {filters}
                      ORDER BY p.page_path{bundle} LIMIT ? OFFSET ?""",
                (*filter_params, page_size + 1, offset),
            ).fetchall()
            items = []
            for row in rows[:page_size]:
                item = dict(row)
                item["tags"] = json.loads(item.pop("tags_json"))
                applies_to = item.pop("applies_to_json")
                if item["path"].startswith("wiki/entities/shared-specs/"):
                    item["applies_to"] = json.loads(applies_to)
                else:
                    item.pop("conditions")
                items.append(item)
            result: dict[str, Any] = {"ok": True, "scope": scope, "items": items, "offset": offset}
            if len(rows) > page_size:
                result["next_offset"] = offset + page_size
            if include_status:
                result["status"] = self._status(conn, scope)
                freshness_mode: Literal["metadata_fast", "content_hash"] = (
                    "metadata_fast" if scope == "raw" else "content_hash"
                )
                result["status"]["index_fresh"] = self.freshness_fingerprint(
                    scope, conn, lambda: None, freshness_mode=freshness_mode
                )[0]
            return result

    def rebuild(
        self, *scopes: Scope, force: bool = True, fault: Callable[[str], None] | None = None,
    ) -> None:
        with vault_lock(self.root, self.lock_timeout):
            if io_path(Privacy.path(self.root, PENDING)).exists():
                raise EngineError("recovery_pending")
            self.publish(scopes or SCOPES, force=force, fault=fault)

    def _inputs(
        self, scope: Scope, check: Callable[[], None] | None = None,
    ) -> tuple[list[Document], list[tuple[Any, ...]]]:
        if scope != "archive":
            return list(documents(self.root, scope, check)), []
        docs: list[Document] = []
        rows = []
        for path, bundle in bundles(self.root):
            if check is not None:
                check()
            item = bundle.manifest
            docs.extend(archive_documents(bundle))
            rows.append((item.archive_id, path, item.archived_at, Privacy.redact_for_index(bundle.reason).text,
                         item.restorable, item.replaced_by))
        return docs, rows

    def fresh(
        self, scope: Scope, conn: sqlite3.Connection, check: Callable[[], None], *, metadata_only: bool = False,
    ) -> bool:
        return self.freshness_fingerprint(scope, conn, check, metadata_only=metadata_only)[0]

    def freshness_fingerprint(
        self, scope: Scope, conn: sqlite3.Connection, check: Callable[[], None], *, metadata_only: bool = False,
        freshness_mode: Literal["content_hash", "metadata_fast"] | None = None,
    ) -> tuple[bool, str]:
        mode = freshness_mode or ("metadata_fast" if metadata_only else "content_hash")
        if mode not in {"content_hash", "metadata_fast"}:
            raise ValueError("invalid freshness mode")
        metadata_only = metadata_only or mode == "metadata_fast"
        key = "meta_fingerprint" if metadata_only else "fingerprint"
        stored = conn.execute("SELECT val FROM meta_state WHERE key=?", (key,)).fetchone()
        if scope == "archive":
            docs, rows = self._inputs(scope, check)
            current = fingerprint(docs, rows)
        else:
            db_path = os.fspath(io_path(self.path(scope)))
            inode = io_path(self.path(scope)).stat().st_ino
            data_version = int(conn.execute("PRAGMA data_version").fetchone()[0])
            now = monotonic()
            cacheable = mode == "metadata_fast"
            epoch = conn.execute("SELECT val FROM meta_state WHERE key='write_epoch'").fetchone() if cacheable else None
            persistent_state = stored is not None and epoch is not None
            cache_key = (
                scope, db_path, inode, data_version,
                str(stored[0]) if stored is not None else "",
                str(epoch[0]) if epoch is not None else "",
            )
            with self._snapshot_lock:
                cached = self._freshness_cache.get(cache_key) if cacheable and persistent_state else None
                if cached is not None and now - cached[1] < 5.0:
                    return True, cached[0]
                if cacheable:
                    self._freshness_cache = {
                        key: value for key, value in self._freshness_cache.items()
                        if key[:2] != cache_key[:2]
                    }
            current = (tree_meta_fingerprint(self.root, scope, check) if metadata_only
                       else tree_fingerprint(self.root, scope, check))
            fresh = stored is not None and stored[0] == current
            fingerprint_value = current
            if fresh and cacheable and stored is not None and epoch is not None:
                fingerprint_value = f"{current}:{epoch[0]}"
                with self._snapshot_lock:
                    self._freshness_cache[cache_key] = (fingerprint_value, now)
            return fresh, fingerprint_value
        return stored is not None and stored[0] == current, current

    def raw_index_contents(self) -> dict[str, str]:
        with self.snapshot("raw") as conn:
            return dict(conn.execute("SELECT page_path,content_hash FROM pages"))

    def verify_raw(self, expected: dict[str, str]) -> None:
        conn = sqlite3.connect(io_path(self.path("raw")))
        try:
            if dict(conn.execute("SELECT page_path,content_hash FROM pages")) != expected:
                raise EngineError("raw_index_mismatch")
        finally:
            conn.close()

    def publish(
        self,
        scopes: tuple[Scope, ...],
        *,
        operation_id: str = "",
        force: bool = False,
        fault: Callable[[str], None] | None = None,
        raw_simhashes: dict[str, int] | None = None,
        raw_documents: list[Document] | None = None,
    ) -> None:
        """Project files while the caller holds the shared Vault writer lock."""
        self.close()
        now = datetime.now(UTC)
        active_sources: set[str] | None = None
        for scope in scopes:
            docs, bundles_rows = (
                (raw_documents, []) if scope == "raw" and raw_documents is not None else self._inputs(scope)
            )
            path = self.path(scope)
            io_path(path.parent).mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(io_path(path), timeout=self.lock_timeout)
            try:
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute("PRAGMA foreign_keys=ON")
                version = conn.execute("PRAGMA user_version").fetchone()[0]
                if version not in range(6):
                    raise EngineError("index_incompatible")
                previous_meta: dict[str, str] = {}
                try:
                    previous_meta = dict(conn.execute("SELECT key,val FROM meta_state"))
                except sqlite3.Error:
                    pass
                rebuild_schema = version != INDEX_SCHEMA_VERSION or not _schema_complete(conn, scope)
                upgrade = """DROP TABLE IF EXISTS facts_fts;
                    DROP TABLE IF EXISTS facts;
                    DROP TABLE IF EXISTS passages_fts;
                    DROP TABLE IF EXISTS passages;
                    DROP TABLE IF EXISTS entity_aliases;
                    DROP TABLE IF EXISTS graph_edges;
                    DROP TABLE IF EXISTS pages;
                    DROP TABLE IF EXISTS archive_bundles;
                    DROP TABLE IF EXISTS meta_state;
                    DROP TABLE IF EXISTS vectors;""" if rebuild_schema else ""
                conn.executescript("BEGIN IMMEDIATE;\n" + upgrade + _schema(scope))
                meta = previous_meta if rebuild_schema else dict(conn.execute("SELECT key,val FROM meta_state"))
                current = fingerprint(docs, bundles_rows)
                meta_current = (
                    _metadata_fingerprint((doc.path, len(doc.data), doc.mtime_ns) for doc in docs)
                    if scope != "archive" else current
                )
                decoded_raw_term_df = _decode_raw_term_df(meta.get("raw_term_df")) if scope == "raw" else None
                raw_term_df_missing = scope == "raw" and (
                    decoded_raw_term_df is None or any(value > len(docs) for value in decoded_raw_term_df.values())
                )
                scope_force = force or rebuild_schema
                if (version == INDEX_SCHEMA_VERSION and not rebuild_schema and (not force or bool(operation_id)) and not raw_term_df_missing
                        and current == meta.get("fingerprint")
                        and (not operation_id or operation_id == meta.get("operation_id"))):
                    continue
                self._project(conn, scope, docs, bundles_rows, now, scope_force, self.root,
                              raw_simhashes)
                if scope == "active":
                    active_sources = {
                        row[0] for row in conn.execute(
                            """SELECT DISTINCT e.target FROM graph_edges e JOIN pages p ON p.page_path=e.page_path
                               WHERE e.archive_id='' AND e.kind='source'
                               AND p.status NOT IN ('superseded','deprecated')"""
                        )
                    }
                if scope == "raw":
                    distilled = self._active_sources()
                    current_distilled = {
                        row[0] for row in conn.execute("SELECT page_path FROM pages WHERE distilled=1")
                    }
                    conn.executemany("UPDATE pages SET distilled=0 WHERE page_path=?",
                                     ((path,) for path in current_distilled - distilled))
                    conn.executemany("UPDATE pages SET distilled=1 WHERE page_path=?",
                                     ((path,) for path in distilled - current_distilled))
                metadata = [
                    ("fingerprint", current), ("operation_id", operation_id),
                    ("meta_fingerprint", meta_current),
                    ("write_epoch", str(int(meta.get("write_epoch", "0")) + 1)),
                ]
                if scope == "raw":
                    metadata.append(("distilled_sources_hash", _path_set_hash(distilled)))
                conn.executemany("INSERT OR REPLACE INTO meta_state VALUES(?,?)", metadata)
                conn.execute(f"PRAGMA user_version={INDEX_SCHEMA_VERSION}")
                if fault is not None:
                    fault(f"before_commit:{scope}")
                conn.commit()
            finally:
                conn.close()
        if "active" in scopes and "raw" not in scopes:
            self._sync_raw_distilled(active_sources)

    def _active_sources(self) -> set[str]:
        path = self.path("active")
        if not io_path(path).is_file():
            return set()
        conn = sqlite3.connect(io_path(path), timeout=self.lock_timeout)
        try:
            return {row[0] for row in conn.execute(
                """SELECT DISTINCT e.target FROM graph_edges e JOIN pages p ON p.page_path=e.page_path
                   WHERE e.archive_id='' AND e.kind='source'
                   AND p.status NOT IN ('superseded','deprecated')"""
            )}
        finally:
            conn.close()

    def _sync_raw_distilled(self, distilled: set[str] | None = None) -> None:
        path = self.path("raw")
        if not io_path(path).is_file():
            return
        if distilled is None:
            distilled = self._active_sources()
        conn = sqlite3.connect(io_path(path), timeout=self.lock_timeout)
        try:
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            if version != INDEX_SCHEMA_VERSION:
                return
            source_hash = _path_set_hash(distilled)
            try:
                recorded_hash = conn.execute(
                    "SELECT val FROM meta_state WHERE key='distilled_sources_hash'",
                ).fetchone()
            except sqlite3.Error:
                return
            if recorded_hash is not None and recorded_hash[0] == source_hash:
                return
            if not _schema_complete(conn, "raw"):
                return
            conn.execute("PRAGMA foreign_keys=ON")
            indexes = {row[1] for row in conn.execute("PRAGMA index_list(pages)")}
            if "idx_pages_distilled" not in indexes:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute("CREATE INDEX idx_pages_distilled ON pages(distilled)")
                conn.commit()
            current = {row[0] for row in conn.execute("SELECT page_path FROM pages WHERE distilled=1")}
            conn.execute("BEGIN IMMEDIATE")
            before = conn.total_changes
            if current != distilled:
                conn.executemany("UPDATE pages SET distilled=0 WHERE page_path=?", ((item,) for item in current - distilled))
                conn.executemany("UPDATE pages SET distilled=1 WHERE page_path=?", ((item,) for item in distilled - current))
            conn.execute("INSERT OR REPLACE INTO meta_state VALUES('distilled_sources_hash',?)", (source_hash,))
            if conn.total_changes > before:
                conn.execute("UPDATE meta_state SET val=CAST(val AS INTEGER)+1 WHERE key='write_epoch'")
            conn.commit()
        finally:
            conn.close()

    @staticmethod
    def _project(
        conn: sqlite3.Connection,
        scope: Scope,
        docs: list[Document],
        bundles_rows: list[tuple[Any, ...]],
        now: datetime,
        force: bool,
        root: Path,
        raw_simhashes: dict[str, int] | None = None,
    ) -> None:
        archive = scope == "archive"
        key = "archive_id" if archive else "''"
        old = {(row[0], row[1]): row[2:] for row in conn.execute(
            f"SELECT {key},page_path,content_hash,mtime_ns FROM pages"
        )}
        new = {(doc.archive_id, doc.path): (digest(doc.data), doc.mtime_ns) for doc in docs}
        changed = {item for item in old.keys() | new.keys() if force or old.get(item) != new.get(item)}
        raw_term_df = _load_raw_term_df(conn) if scope == "raw" else None
        if scope == "raw" and raw_term_df is None:
            raw_term_df = _page_term_df(conn)
        if archive:
            conn.executemany(
                """INSERT INTO archive_bundles VALUES(?,?,?,?,?,?)
                   ON CONFLICT(archive_id) DO UPDATE SET
                   manifest_path=excluded.manifest_path,archived_at=excluded.archived_at,
                   reason=excluded.reason,restorable=excluded.restorable,replaced_by=excluded.replaced_by""",
                bundles_rows,
            )
        if force and scope == "raw":
            # Avoid one full FTS scan per file during a complete Raw rebuild.
            for table in ("passages", "passages_fts", "entity_aliases", "graph_edges", "facts_fts", "facts", "pages"):
                conn.execute(f"DELETE FROM {table}")
            raw_term_df = {}
            old.clear()
        for archive_id, page_path in changed & old.keys():
            if scope == "raw" and raw_term_df:
                old_terms = {
                    term
                    for row in conn.execute(
                        "SELECT entity_aliases,title_desc_key,code_tokens,cjk_tokens FROM passages_fts "
                        "WHERE archive_id='' AND page_path=?", (page_path,),
                    )
                    for term in " ".join(str(value or "") for value in row).split()
                }
                for term in old_terms:
                    page_count = raw_term_df.get(term, 0) - 1
                    if page_count > 0:
                        raw_term_df[term] = page_count
                    else:
                        raw_term_df.pop(term, None)
            fact_ids = conn.execute(f"SELECT short_id FROM facts WHERE {key}=? AND page_path=?",
                                    (archive_id, page_path)).fetchall()
            conn.executemany("DELETE FROM facts_fts WHERE archive_id=? AND short_id=?",
                             ((archive_id, short_id) for (short_id,) in fact_ids))
            for table in ("passages", "passages_fts", "entity_aliases", "graph_edges"):
                conn.execute(f"DELETE FROM {table} WHERE archive_id=? AND page_path=?", (archive_id, page_path))
            conn.execute(f"DELETE FROM pages WHERE {key}=? AND page_path=?", (archive_id, page_path))
        if archive:
            gone = {row[0] for row in conn.execute("SELECT archive_id FROM archive_bundles")}
            gone.difference_update(row[0] for row in bundles_rows)
            conn.executemany("DELETE FROM archive_bundles WHERE archive_id=?", ((item,) for item in gone))
        for doc in docs:
            if (doc.archive_id, doc.path) in changed:
                page_terms = _insert(conn, scope, doc, root, raw_simhashes)
                if scope == "raw" and raw_term_df is not None:
                    for term in page_terms:
                        raw_term_df[term] = raw_term_df.get(term, 0) + 1
        if scope == "raw" and raw_term_df is not None:
            conn.execute("INSERT OR REPLACE INTO meta_state VALUES('raw_term_df',?)", (
                json.dumps(raw_term_df, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
            ))
        # Expiry is a read-time visibility rule as well as a projection rule.
        conn.execute("DELETE FROM facts_fts")
        conn.executemany("INSERT INTO facts_fts VALUES(?,?,?)", (
            (archive_id, short_id, normalize(f"{entity} {fact_key} {value} {evidence}"))
            for archive_id, short_id, entity, fact_key, value, evidence, until in conn.execute(
                f"SELECT {key},short_id,entity,fact_key,value,evidence,valid_until FROM facts WHERE status='active'"
            )
            if until is None or datetime.fromisoformat(until) > now
        ))


def _insert(
    conn: sqlite3.Connection, scope: Scope, doc: Document, root: Path,
    raw_simhashes: dict[str, int] | None = None,
) -> set[str]:
    from engine.markdown import timestamp

    is_raw_page = scope == "raw" or (scope == "archive" and doc.path.startswith("raw/"))
    page = doc.page(strict_frontmatter=not is_raw_page)
    metadata_values = page.metadata
    if is_raw_page:
        # Raw citations are external URLs and the v2 index stores only Vault-relative locators.
        metadata_values = {
            key: value for key, value in metadata_values.items()
            if not (str(key).casefold() == "source" and isinstance(value, str)
                    and value.casefold().startswith(("http://", "https://")))
        }
    metadata = redact_storage_value(metadata_values)
    assert isinstance(metadata, dict)
    title = str(metadata.get("title") or next((s.title for s in page.sections if s.level == 1), Path(doc.path).stem))
    title = Privacy.redact_for_index(title).text
    project = str(metadata.get("project") or "")
    entity = str(metadata.get("entity") or "")
    prefix = (doc.archive_id,) if scope == "archive" else ()
    page_hash = digest(doc.data)
    script = is_shared_script(doc.path)
    simhash = None
    if scope == "raw":
        simhash = (raw_simhashes or {}).get(doc.path)
        if simhash is None:
            from engine.bulk import simhash64

            simhash = simhash64(Privacy.redact_for_index(doc.data.decode("utf-8-sig")).text)
    columns = (
        *prefix, doc.path, None if script else page.page_id, title, str(metadata.get("type") or scope),
        "script" if script else str(metadata.get("asset_kind") or "doc"), project, entity,
        json.dumps(metadata.get("tags") or [], ensure_ascii=False),
        json.dumps(metadata.get("aliases") or [], ensure_ascii=False),
        json.dumps(metadata.get("questions") or [], ensure_ascii=False),
        json.dumps(metadata.get("applies_to") or {}, ensure_ascii=False),
        str(metadata.get("conditions") or ""), "archived" if prefix else "active",
        str(metadata.get("status") or "active"),
        len(doc.data), doc.mtime_ns, str(metadata.get("updated") or metadata.get("updated_at") or ""), page_hash,
        str(metadata.get("description") or ""),
        str(metadata.get("tier") or ("model" if doc.path == "wiki/memories/brief.md" else "fact")),
        str(metadata.get("superseded_by") or "").strip(),
        simhash, 0,
    )
    page_columns = (["archive_id"] if prefix else []) + [
        "page_path", "page_id", "title", "page_type", "asset_kind", "project", "entity", "tags_json",
        "aliases_json", "questions_json", "applies_to_json", "conditions", "lifecycle", "status", "size_bytes",
        "mtime_ns", "updated_at", "content_hash", "description", "tier", "superseded_by", "simhash64", "distilled",
    ]
    conn.execute("INSERT INTO pages (" + ",".join(page_columns) + ") VALUES (" + ",".join("?" for _ in columns) + ")", columns)
    for fact in () if script else page.facts:
        data = redact_storage_value(fact.data)
        assert isinstance(data, dict)
        until = data.get("valid_until")
        fact_project = data.get("project", project)
        values = (
            *prefix, fact.short_id, doc.path, str(fact_project or "").casefold(),
            str(data["entity"]).casefold(), str(data["fact_key"]).casefold(), data["value"],
            data.get("evidence", ""), fact.status, data.get("superseded_by"),
            timestamp(until).astimezone(UTC).isoformat() if isinstance(until, str) else None,
            data.get("updated_at", ""), page_hash,
        )
        conn.execute("INSERT INTO facts VALUES(" + ",".join("?" for _ in values) + ")", values)
    raw_aliases = metadata.get("aliases")
    aliases: list[Any] = raw_aliases if isinstance(raw_aliases, list) else []
    visible_facts = [fact for fact in page.facts if fact.visible(datetime.now(UTC))]
    names = {str(metadata.get("entity") or ""), *(str(alias) for alias in aliases),
             *(str(fact.data.get("entity") or "") for fact in visible_facts)}
    alias_rows = {
        (doc.archive_id, alias_norm, doc.path, project.casefold(), entity.casefold(), page.page_id)
        for name in names if (alias_norm := normalize(name))
        for entity in [str(metadata.get("entity") or name)]
    }
    conn.executemany("INSERT OR IGNORE INTO entity_aliases VALUES(?,?,?,?,?,?)", alias_rows)
    entity_text = " ".join(names)
    entity_terms = " ".join(dict.fromkeys((
        *code_tokens(entity_text), *cjk_tokens(entity_text),
    )))
    page_terms: set[str] = set()
    for ordinal, (heading, body) in enumerate(page.passages()):
        conn.execute("INSERT INTO passages VALUES(?,?,?,?,?)", (doc.archive_id, doc.path, ordinal, heading, body))
        if not script:
            fact_keys = " ".join(str(fact.data.get("fact_key") or "") for fact in visible_facts)
            tags = " ".join(str(tag) for tag in metadata.get("tags") or [])
            title_desc_text = f"{title} {metadata.get('description', '')} {heading} {fact_keys} {project} {tags} {doc.path}"
            title_desc_key = " ".join(dict.fromkeys((
                *code_tokens(title_desc_text), *cjk_tokens(title_desc_text),
            )))
            code = " ".join(code_tokens(f"{title} {heading} {body} {project} {doc.path}"))
            cjk = " ".join(cjk_tokens(f"{title} {metadata.get('description', '')} {heading} {body}"))
            conn.execute("INSERT INTO passages_fts VALUES(?,?,?,?,?,?,?)",
                         (doc.archive_id, doc.path, ordinal, entity_terms, title_desc_key, code, cjk))
            if scope == "raw":
                page_terms.update(" ".join((entity_terms, title_desc_key, code, cjk)).split())
    if scope == "active" and not script:
        body = Privacy.redact_for_index(page.visible_body()).text
        conn.executemany("INSERT OR IGNORE INTO graph_edges VALUES(?,?,?,?,?,?,?)", (
            (doc.archive_id, doc.path, link.kind, link.dst, encode_paths(link.dst_paths), link.dst_stem,
             "links_to" if link.kind == WIKILINK else link.kind)
            for link in extract_page_links(doc.path, body, metadata, root=root)
            if link.kind in (WIKILINK, SOURCE, *PAGE_TARGET_RELATION_KINDS)
        ))
    return page_terms
