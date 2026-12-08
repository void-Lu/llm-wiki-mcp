"""Rebuildable SQLite projections of active, raw and immutable archive files."""
from __future__ import annotations

import json
import os
import sqlite3
from stat import S_ISDIR
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal
from urllib.parse import quote

from common.privacy import Privacy, io_path
from common.privacy_policy import LocatorError, normalize_vault_relative, redact_storage_value
from engine.archive import Bundle, bundles
from engine.files import PENDING, STATE, EngineError, digest, read, scan, vault_lock
from engine.markdown import Page, parse
from retrieval.graph_edges import PAGE_TARGET_RELATION_KINDS, SOURCE, WIKILINK, encode_paths, extract_page_links
from retrieval.lexical_analyzer import normalize
from retrieval.metadata_filters import page_matches_filters
from runtime.runtime_config import EmbeddingSettings

if TYPE_CHECKING:
    from engine.vector import Embeddings
    from retrieval.vector_provider import VectorProvider

Scope = Literal["active", "raw", "archive"]
SCOPES: tuple[Scope, ...] = ("active", "raw", "archive")
RAW_TEXT = {".md", ".txt", ".json", ".yaml", ".yml", ".csv"}
_PAGE = """
page_path TEXT NOT NULL, page_id TEXT, title TEXT NOT NULL, page_type TEXT NOT NULL,
asset_kind TEXT NOT NULL DEFAULT 'doc', project TEXT NOT NULL DEFAULT '', entity TEXT NOT NULL DEFAULT '',
tags_json TEXT NOT NULL DEFAULT '[]', aliases_json TEXT NOT NULL DEFAULT '[]',
questions_json TEXT NOT NULL DEFAULT '[]', applies_to_json TEXT NOT NULL DEFAULT '{}',
conditions TEXT NOT NULL DEFAULT '', lifecycle TEXT NOT NULL, size_bytes INTEGER NOT NULL DEFAULT 0,
mtime_ns INTEGER NOT NULL DEFAULT 0, updated_at TEXT NOT NULL DEFAULT '', content_hash TEXT NOT NULL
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
        CREATE INDEX IF NOT EXISTS idx_facts_page ON facts({joint}page_path);
        CREATE TABLE IF NOT EXISTS passages (
            archive_id TEXT NOT NULL, page_path TEXT NOT NULL, ordinal INTEGER NOT NULL,
            heading TEXT NOT NULL, body TEXT NOT NULL, PRIMARY KEY(archive_id,page_path,ordinal)
        );
        CREATE VIRTUAL TABLE IF NOT EXISTS passages_fts USING fts5(
            archive_id UNINDEXED,page_path UNINDEXED,ordinal UNINDEXED,terms
        );
        CREATE VIRTUAL TABLE IF NOT EXISTS facts_fts USING fts5(
            archive_id UNINDEXED,short_id UNINDEXED,terms
        );
        CREATE TABLE IF NOT EXISTS entity_aliases(
            archive_id TEXT NOT NULL,page_path TEXT NOT NULL,alias TEXT NOT NULL,
            PRIMARY KEY(archive_id,page_path,alias)
        );
        CREATE TABLE IF NOT EXISTS graph_edges(
            archive_id TEXT NOT NULL,page_path TEXT NOT NULL,kind TEXT NOT NULL,target TEXT NOT NULL,
            paths TEXT NOT NULL,stem TEXT NOT NULL,PRIMARY KEY(archive_id,page_path,kind,target)
        );
        CREATE TABLE IF NOT EXISTS vectors(
            archive_id TEXT NOT NULL,page_path TEXT NOT NULL,ordinal INTEGER NOT NULL,embedding BLOB NOT NULL,
            PRIMARY KEY(archive_id,page_path,ordinal)
        );
    """


@dataclass(frozen=True)
class Document:
    path: str
    data: bytes
    mtime_ns: int
    archive_id: str = ""

    def page(self) -> Page:
        return parse(self.data.decode("utf-8"))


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
            if scope == "raw" and file.suffix.lower() not in RAW_TEXT:
                continue
            if scope == "active" and file.suffix.lower() != ".md" and not is_shared_script(relative):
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
        if (path.lower().endswith(".md") or is_shared_script(path)
                or path.startswith("raw/") and Path(path).suffix.lower() in RAW_TEXT):
            yield Document(path, data, 0, bundle.manifest.archive_id)


def is_shared_script(relative: str) -> bool:
    parts = relative.casefold().split("/")
    return parts[:3] == ["wiki", "entities", "shared-specs"] and "scripts" in parts[3:-1]


def fingerprint(docs: list[Document], archive_rows: list[tuple[Any, ...]]) -> str:
    items = sorted((doc.archive_id, doc.path, doc.mtime_ns, digest(doc.data)) for doc in docs)
    return str(digest(json.dumps([items, sorted(archive_rows)]).encode()))



def tree_fingerprint(root: Path, scope: Scope, check: Callable[[], None] | None = None) -> str:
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
            suffix = Path(entry.name).suffix.lower()
            if scope == "raw" and suffix not in RAW_TEXT:
                continue
            if scope == "active" and suffix != ".md" and not is_shared_script(relative):
                continue
            try:
                normalize_vault_relative(relative)
            except LocatorError as exc:
                if exc.code != "sensitive_locator":
                    raise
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


def install_page_filter(
    conn: sqlite3.Connection, scope: Scope, *, project: str | None, page_type: str | None,
    tags: tuple[str, ...], path_prefix: str | None,
) -> str:
    if not (project or page_type or tags or path_prefix):
        return ""

    def matches(path: str, row_project: str, row_type: str, row_tags: str) -> bool:
        return page_matches_filters(
            {"project": row_project, "type": row_type, "tags": json.loads(row_tags) if tags else []}, scope,
            project=project, page_type=page_type, tags=tags, path_prefix=path_prefix, page_path=path,
        )

    conn.create_function("matches_page", 4, matches, deterministic=True)
    return "AND matches_page(p.page_path,p.project,p.page_type,p.tags_json)"


class IndexStore:
    def __init__(
        self, root: str | Path, *, lock_timeout: float = 2.0, embedding: EmbeddingSettings | None = None,
        provider: VectorProvider | None = None,
    ) -> None:
        self.root = Path(root).resolve()
        self.lock_timeout = lock_timeout
        self.embedding = embedding
        self.provider = provider

    def embeddings(self) -> Embeddings | None:
        if self.embedding is None or not self.embedding.enabled:
            return None
        from engine.vector import Embeddings

        return Embeddings(self.embedding, self.provider)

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
        self._check_pending(scope)
        path = self.path(scope)
        if not io_path(path).is_file():
            raise EngineError("index_missing")
        wal = path.with_name(path.name + "-wal")
        shm = path.with_name(path.name + "-shm")
        if io_path(wal).exists() and not io_path(shm).exists():
            raise EngineError("index_unavailable")
        query = "?mode=ro" if io_path(wal).exists() else "?mode=ro&immutable=1"
        uri_path = quote(os.fspath(io_path(path)), safe="")
        conn = sqlite3.connect(f"file:{uri_path}{query}", uri=True, timeout=0)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("BEGIN")
            if conn.execute("PRAGMA user_version").fetchone()[0] != 2:
                raise EngineError("index_incompatible")
            yield conn
            self._check_pending(scope)
        finally:
            conn.close()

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
            filters = install_page_filter(conn, scope, project=project, page_type=page_type,
                                          tags=tags, path_prefix=path_prefix)
            bundle = ",p.archive_id" if scope == "archive" else ""
            rows = conn.execute(
                f"""SELECT p.page_path AS path,p.page_id,p.title,p.page_type AS type,p.project,
                           p.tags_json,p.content_hash,p.asset_kind,p.applies_to_json,p.conditions{bundle}
                      FROM pages p WHERE 1 {filters}
                      ORDER BY p.page_path{bundle} LIMIT ? OFFSET ?""",
                (page_size + 1, offset),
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

    def fresh(self, scope: Scope, conn: sqlite3.Connection, check: Callable[[], None]) -> bool:
        stored = conn.execute("SELECT val FROM meta_state WHERE key='fingerprint'").fetchone()
        if scope == "archive":
            docs, rows = self._inputs(scope, check)
            current = fingerprint(docs, rows)
        else:
            current = tree_fingerprint(self.root, scope, check)
        return stored is not None and stored[0] == current

    def publish(
        self,
        scopes: tuple[Scope, ...],
        *,
        operation_id: str = "",
        force: bool = False,
        fault: Callable[[str], None] | None = None,
    ) -> None:
        """Project files while the caller holds the shared Vault writer lock."""
        now = datetime.now(UTC)
        model = self.embeddings()
        signature = model.signature() if model is not None else ""
        for scope in scopes:
            docs, bundles_rows = self._inputs(scope)
            path = self.path(scope)
            io_path(path.parent).mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(io_path(path), timeout=self.lock_timeout)
            try:
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute("PRAGMA foreign_keys=ON")
                version = conn.execute("PRAGMA user_version").fetchone()[0]
                if version not in {0, 1, 2}:
                    raise EngineError("index_incompatible")
                upgrade = "DROP TABLE IF EXISTS graph_edges;\n" if version == 1 else ""
                conn.executescript("BEGIN IMMEDIATE;\n" + upgrade + _schema(scope))
                meta = dict(conn.execute("SELECT key,val FROM meta_state"))
                current = fingerprint(docs, bundles_rows)
                if (version == 2 and not force and current == meta.get("fingerprint") and operation_id == meta.get("operation_id")
                        and signature == meta.get("vector_signature")):
                    continue
                self._project(conn, scope, docs, bundles_rows, now, force or version == 1, self.root)
                if model is not None:
                    model.refresh(conn, signature, meta.get("vector_signature"))
                elif meta.get("vector_signature"):
                    conn.execute("DELETE FROM vectors")
                conn.executemany("INSERT OR REPLACE INTO meta_state VALUES(?,?)", (
                    ("fingerprint", current), ("operation_id", operation_id),
                    ("vector_signature", signature),
                    ("write_epoch", str(int(meta.get("write_epoch", "0")) + 1)),
                ))
                conn.execute("PRAGMA user_version=2")
                if fault is not None:
                    fault(f"before_commit:{scope}")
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
    ) -> None:
        archive = scope == "archive"
        key = "archive_id" if archive else "''"
        old = {(row[0], row[1]): row[2:] for row in conn.execute(
            f"SELECT {key},page_path,content_hash,mtime_ns FROM pages"
        )}
        new = {(doc.archive_id, doc.path): (digest(doc.data), doc.mtime_ns) for doc in docs}
        changed = {item for item in old.keys() | new.keys() if force or old.get(item) != new.get(item)}
        if archive:
            conn.executemany(
                """INSERT INTO archive_bundles VALUES(?,?,?,?,?,?)
                   ON CONFLICT(archive_id) DO UPDATE SET
                   manifest_path=excluded.manifest_path,archived_at=excluded.archived_at,
                   reason=excluded.reason,restorable=excluded.restorable,replaced_by=excluded.replaced_by""",
                bundles_rows,
            )
        for archive_id, page_path in changed:
            fact_ids = conn.execute(f"SELECT short_id FROM facts WHERE {key}=? AND page_path=?",
                                    (archive_id, page_path)).fetchall()
            conn.executemany("DELETE FROM facts_fts WHERE archive_id=? AND short_id=?",
                             ((archive_id, short_id) for (short_id,) in fact_ids))
            for table in ("passages", "passages_fts", "entity_aliases", "graph_edges", "vectors"):
                conn.execute(f"DELETE FROM {table} WHERE archive_id=? AND page_path=?", (archive_id, page_path))
            conn.execute(f"DELETE FROM pages WHERE {key}=? AND page_path=?", (archive_id, page_path))
        if archive:
            gone = {row[0] for row in conn.execute("SELECT archive_id FROM archive_bundles")}
            gone.difference_update(row[0] for row in bundles_rows)
            conn.executemany("DELETE FROM archive_bundles WHERE archive_id=?", ((item,) for item in gone))
        for doc in docs:
            if (doc.archive_id, doc.path) in changed:
                _insert(conn, scope, doc, root)
        # Expiry is a read-time visibility rule as well as a projection rule.
        conn.execute("DELETE FROM facts_fts")
        conn.executemany("INSERT INTO facts_fts VALUES(?,?,?)", (
            (archive_id, short_id, normalize(f"{entity} {fact_key} {value} {evidence}"))
            for archive_id, short_id, entity, fact_key, value, evidence, until in conn.execute(
                f"SELECT {key},short_id,entity,fact_key,value,evidence,valid_until FROM facts WHERE status='active'"
            )
            if until is None or datetime.fromisoformat(until) > now
        ))


def _insert(conn: sqlite3.Connection, scope: Scope, doc: Document, root: Path) -> None:
    from engine.markdown import timestamp

    page = doc.page()
    metadata_values = page.metadata
    is_raw_page = scope == "raw" or (scope == "archive" and doc.path.startswith("raw/"))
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
    columns = (
        *prefix, doc.path, None if script else page.page_id, title, str(metadata.get("type") or scope),
        "script" if script else str(metadata.get("asset_kind") or "doc"), project, entity,
        json.dumps(metadata.get("tags") or [], ensure_ascii=False),
        json.dumps(metadata.get("aliases") or [], ensure_ascii=False),
        json.dumps(metadata.get("questions") or [], ensure_ascii=False),
        json.dumps(metadata.get("applies_to") or {}, ensure_ascii=False),
        str(metadata.get("conditions") or ""), "archived" if prefix else "active",
        len(doc.data), doc.mtime_ns, str(metadata.get("updated_at") or ""), page_hash,
    )
    conn.execute("INSERT INTO pages VALUES(" + ",".join("?" for _ in columns) + ")", columns)
    for fact in () if script else page.facts:
        data = redact_storage_value(fact.data)
        assert isinstance(data, dict)
        until = data.get("valid_until")
        values = (
            *prefix, fact.short_id, doc.path, str(data.get("project") or project).casefold(),
            str(data["entity"]).casefold(), str(data["fact_key"]).casefold(), data["value"],
            data.get("evidence", ""), fact.status, data.get("superseded_by"),
            timestamp(until).astimezone(UTC).isoformat() if isinstance(until, str) else None,
            data.get("updated_at", ""), page_hash,
        )
        conn.execute("INSERT INTO facts VALUES(" + ",".join("?" for _ in values) + ")", values)
    aliases = metadata.get("aliases")
    if not isinstance(aliases, list):
        aliases = []
    conn.executemany("INSERT OR IGNORE INTO entity_aliases VALUES(?,?,?)", (
        (doc.archive_id, doc.path, alias) for alias in {normalize(title), *(normalize(str(a)) for a in aliases)}
        if alias
    ))
    for ordinal, (heading, body) in enumerate(page.passages()):
        conn.execute("INSERT INTO passages VALUES(?,?,?,?,?)", (doc.archive_id, doc.path, ordinal, heading, body))
        if not script:
            terms = normalize(f"{title} {heading} {body}")
            conn.execute("INSERT INTO passages_fts VALUES(?,?,?,?)", (doc.archive_id, doc.path, ordinal, terms))
    if scope == "active" and not script:
        body = Privacy.redact_for_index(page.visible_body()).text
        conn.executemany("INSERT OR IGNORE INTO graph_edges VALUES(?,?,?,?,?,?)", (
            (doc.archive_id, doc.path, link.kind, link.dst, encode_paths(link.dst_paths), link.dst_stem)
            for link in extract_page_links(doc.path, body, metadata, root=root)
            if link.kind in (WIKILINK, SOURCE, *PAGE_TARGET_RELATION_KINDS)
        ))
