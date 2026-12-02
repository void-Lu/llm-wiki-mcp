"""Rebuildable passage-level SQLite retrieval stores.

The active and archive stores intentionally have different physical files.  This
keeps archive data out of ordinary query traffic by construction rather than by
an easy-to-miss SQL filter.
"""

from __future__ import annotations

import json
import os
import sqlite3
import stat
import tempfile
from collections.abc import Mapping
from contextlib import contextmanager
from datetime import datetime, timezone
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from typing import Any, Iterable, Literal

from common.content_redaction import REDACTION_POLICY_VERSION
from common.privacy_policy import LocatorError, PrivacyPolicy, normalize_vault_relative, project_public_value
from retrieval.graph_edges import (
    GRAPH_EDGE_KINDS,
    PageLink,
    decode_paths,
    encode_paths,
    extract_page_links,
    graph_body,
)
from retrieval.lexical_analyzer import (
    expanded_identifier_phrase_fts_query,
    expanded_relaxed_fts_query,
    fts_query,
    identifier_phrase_fts_query,
    normalize,
    QualifiedIdentifier,
    qualified_code_fts_query,
    raw_prefix_fts_query,
    relaxed_fts_query,
)
from retrieval.passage_chunker import CHUNK_SCHEMA_VERSION, PassageChunk, chunk_markdown
from retrieval.metadata_filters import normalize_metadata_filters
from wiki.wiki_io import split_frontmatter
from wiki.wiki_paths import (
    RETRIEVAL_DB_BY_SCOPE,
    SHARED_SPEC_DIR,
    WikiPathError,
    filesystem_path,
    is_shared_spec_script_path,
    resolve_shared_asset_path,
)

RETRIEVAL_SCHEMA_VERSION = 4
StoreScope = Literal["active", "archive", "raw"]
RAW_AUXILIARY_SEGMENTS = frozenset({"manifest", "_deprecated_archive"})


class RetrievalIndexError(RuntimeError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class IndexedPage:
    path: str
    title: str
    body: str
    frontmatter: dict[str, Any]
    corpus: str
    authority: str
    lifecycle_status: str
    source_kind: str
    original_content_hash: str
    redacted_content_hash: str
    mtime_ns: int = 0
    size_bytes: int = 0
    session_id: str = ""
    occurred_at: str = ""


@dataclass(frozen=True)
class PassageHit:
    passage_id: str
    page_path: str
    title: str
    heading_path: tuple[str, ...]
    text: str
    score: float
    corpus: str
    authority: str
    source_kind: str
    # Reading-order position of the passage within its page (``-1`` when
    # unknown, e.g. for synthetic hits).  Context packing uses it to stitch
    # adjacent chunks without repeating their overlap.
    ordinal: int = -1


def frontmatter_questions_text(frontmatter: dict[str, object]) -> str:
    """Return the optional ``questions:`` frontmatter as one indexable string.

    Accepts a list of strings or a single string; blank and non-string entries
    are ignored so a malformed field never breaks indexing.
    """
    value = frontmatter.get("questions")
    items = value if isinstance(value, list) else [value]
    return " ".join(item.strip() for item in items if isinstance(item, str) and item.strip())


class RetrievalIndexStore:
    def __init__(self, vault_root: str | Path, *, scope: StoreScope = "active", path: str | Path | None = None) -> None:
        if scope not in {"active", "archive", "raw"}:
            raise RetrievalIndexError("invalid_store_scope", "scope must be active, archive, or raw")
        self.root = Path(vault_root).expanduser().resolve()
        self.scope: StoreScope = scope
        default = self.root / RETRIEVAL_DB_BY_SCOPE[scope]
        self.path = Path(path).expanduser().resolve() if path is not None else default
        if not self.path.is_relative_to(self.root):
            raise RetrievalIndexError("invalid_index_path", "retrieval store must remain inside the vault")

    def status(self, *, verify_content: bool = False) -> dict[str, object]:
        if not self.path.exists():
            return {"ok": False, "state": "missing", "code": "index_missing", "scope": self.scope}
        try:
            with self._connection(readonly=True) as connection:
                if verify_content:
                    connection.execute("BEGIN")
                meta = dict(connection.execute("SELECT key, value FROM meta"))
                if int(meta.get("schema_version", "0")) != RETRIEVAL_SCHEMA_VERSION:
                    raise RetrievalIndexError("index_incompatible", "retrieval schema version differs")
                status: dict[str, object] = {
                    "ok": True,
                    "state": meta.get("state", "fresh"),
                    "code": "ready",
                    "scope": self.scope,
                    "page_count": connection.execute("SELECT count(*) FROM pages").fetchone()[0],
                    "passage_count": connection.execute("SELECT count(*) FROM passages").fetchone()[0],
                    "fingerprint": meta.get("fingerprint", ""),
                    "schema_version": RETRIEVAL_SCHEMA_VERSION,
                }
                rows = connection.execute(
                    "SELECT path, redacted_content_hash, original_content_hash FROM pages"
                ).fetchall() if verify_content else None
        except (sqlite3.Error, RetrievalIndexError) as exc:
            code = exc.code if isinstance(exc, RetrievalIndexError) else "index_corrupt"
            return {"ok": False, "state": "incompatible", "code": code, "scope": self.scope, "error": str(exc)}

        if rows is not None:
            status["content_consistency"] = self._verify_indexed_content(rows)
        return status

    def _verify_indexed_content(self, rows: list[tuple[str, str, str]]) -> dict[str, object]:
        root = filesystem_path(self.root)
        checked = mismatches = missing = unreadable = 0
        for relative, indexed_hash, indexed_original_hash in rows:
            try:
                candidate = root / normalize_vault_relative(relative)
                target = filesystem_path(candidate)
                if candidate.is_symlink() or not target.is_relative_to(root) or not stat.S_ISREG(target.stat().st_mode):
                    unreadable += 1
                    continue
                page_path = candidate if (
                    self.scope == "active" and candidate.suffix.casefold() != ".md" and is_shared_spec_script_path(relative)
                ) else target
                page = page_from_file(root, page_path, scope=self.scope)
                if page is None:
                    unreadable += 1
                    continue
            except (FileNotFoundError, NotADirectoryError):
                missing += 1
                continue
            except (LocatorError, OSError, RuntimeError):
                unreadable += 1
                continue
            checked += 1
            mismatches += page.redacted_content_hash != indexed_hash or (
                page.source_kind == "shared_script" and page.original_content_hash != indexed_original_hash
            )

        return {
            "state": "drift" if mismatches or missing else "incomplete" if unreadable else "verified",
            "scope": self.scope,
            "indexed_count": len(rows),
            "checked_count": checked,
            "mismatch_count": mismatches,
            "missing_count": missing,
            "unreadable_count": unreadable,
        }

    def build(self, pages: Iterable[IndexedPage]) -> dict[str, object]:
        """Stage a full build and only replace the existing DB after validation."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        handle, staged_name = tempfile.mkstemp(prefix=f"{self.scope}-retrieval-", suffix=".sqlite3", dir=self.path.parent)
        os.close(handle)
        staged = Path(staged_name)
        try:
            connection = self._connect(staged)
            try:
                self._create_schema(connection)
                for page in sorted(pages, key=lambda item: item.path):
                    self._upsert(connection, page)
                fingerprint = self._fingerprint(connection)
                self._set_meta(connection, {"schema_version": str(RETRIEVAL_SCHEMA_VERSION), "scope": self.scope, "chunk_schema_version": str(CHUNK_SCHEMA_VERSION), "redaction_policy_version": REDACTION_POLICY_VERSION, "fingerprint": fingerprint, "state": "fresh"})
                connection.commit()
                connection.execute("PRAGMA foreign_key_check").fetchall()
            finally:
                connection.close()
            os.replace(staged, self.path)
        except Exception:
            try:
                staged.unlink(missing_ok=True)
            except PermissionError:
                pass
            raise
        return {**self.status(), "operation": "build"}

    def update_page(self, page: IndexedPage) -> dict[str, object]:
        if not self.path.exists():
            return {**self.status(), "operation": "update"}
        try:
            with self._connection() as connection:
                self._ensure_schema(connection)
                existing = connection.execute(
                    "SELECT redacted_content_hash, source_kind, original_content_hash FROM pages WHERE path = ?", (page.path,)
                ).fetchone()
                if existing and existing[0] == page.redacted_content_hash and (
                    page.source_kind != "shared_script" or existing[1:] == (page.source_kind, page.original_content_hash)
                ):
                    return {**self.status(), "operation": "unchanged"}
                self._upsert(connection, page)
                self._set_meta(connection, {"fingerprint": self._fingerprint(connection), "state": "fresh"})
                connection.commit()
            return {**self.status(), "operation": "update"}
        except (sqlite3.Error, RetrievalIndexError) as exc:
            self.mark_stale()
            code = exc.code if isinstance(exc, RetrievalIndexError) else "index_update_failed"
            return {"ok": False, "code": code, "state": "stale", "error": str(exc)}

    def update_page_from_file(
        self,
        page_path: str | Path,
        *,
        allow_bootstrap: bool = False,
    ) -> dict[str, object]:
        """Project one eligible file without implicitly building the store.

        ``allow_bootstrap`` is reserved for first-ingest initialization.  A
        missing index may be built only when that opt-in is explicit; an
        incompatible or otherwise unavailable index remains an administrator
        repair boundary for every caller.
        """

        target = Path(page_path).expanduser()
        if not target.is_absolute():
            target = self.root / target
        indexed = page_from_file(filesystem_path(self.root), filesystem_path(target), scope=self.scope)
        if indexed is None:
            return {"ok": True, "state": "not_indexed", "code": "not_eligible", "operation": "skip"}

        status = self.status()
        if not status.get("ok"):
            code = str(status.get("code") or "index_missing")
            if allow_bootstrap and code == "index_missing":
                return self.build(self.iter_vault_pages())
            return {
                "ok": True,
                "state": "rebuild_required",
                "code": code,
                "operation": "update",
                "repair_action": "rebuild_retrieval_index",
            }

        result = self.update_page(indexed)
        if "operation" not in result:
            result = {**result, "operation": "update"}
        return result

    def delete_page(self, page_path: str) -> dict[str, object]:
        if not self.path.exists():
            return self.status()
        try:
            with self._connection() as connection:
                self._ensure_schema(connection)
                old_ids = [row[0] for row in connection.execute("SELECT passage_id FROM passages WHERE page_path = ?", (page_path,))]
                if old_ids:
                    marks = ",".join("?" for _ in old_ids)
                    connection.execute(f"DELETE FROM passages_fts WHERE passage_id IN ({marks})", old_ids)
                    connection.execute(f"DELETE FROM vector_dirty WHERE passage_id IN ({marks})", old_ids)
                connection.execute("DELETE FROM pages WHERE path = ?", (page_path,))
                self._set_meta(connection, {"fingerprint": self._fingerprint(connection), "state": "fresh"})
                connection.commit()
            return {**self.status(), "operation": "delete"}
        except sqlite3.Error as exc:
            self.mark_stale(); return {"ok": False, "code": "index_update_failed", "state": "stale", "error": str(exc)}

    def rename_page(self, old_page_path: str, page: IndexedPage) -> dict[str, object]:
        """Atomically replace one indexed path with its renamed projection."""

        if not self.path.exists():
            status = self.status()
            return {**status, "operation": "rename", "affected_count": 2}
        try:
            with self._connection() as connection:
                self._ensure_schema(connection)
                old_ids = [
                    row[0]
                    for row in connection.execute(
                        "SELECT passage_id FROM passages WHERE page_path = ?", (old_page_path,)
                    )
                ]
                if old_ids:
                    marks = ",".join("?" for _ in old_ids)
                    connection.execute(f"DELETE FROM passages_fts WHERE passage_id IN ({marks})", old_ids)
                    connection.execute(f"DELETE FROM vector_dirty WHERE passage_id IN ({marks})", old_ids)
                connection.execute("DELETE FROM pages WHERE path = ?", (old_page_path,))
                self._upsert(connection, page)
                self._set_meta(connection, {"fingerprint": self._fingerprint(connection), "state": "fresh"})
                connection.commit()
            return {**self.status(), "operation": "rename", "affected_count": 2}
        except (sqlite3.Error, RetrievalIndexError) as exc:
            self.mark_stale()
            code = exc.code if isinstance(exc, RetrievalIndexError) else "index_update_failed"
            return {"ok": False, "code": code, "state": "stale", "operation": "rename"}

    def reconcile(self) -> dict[str, object]:
        """Explicitly compare source stats and content hashes for eligible files."""
        if self.scope == "archive":
            return {"ok": False, "code": "reconcile_unsupported", "error": "archive stores are rebuilt from bundles"}
        if not self.path.exists():
            return self.status()
        known = self._page_stats()
        known_hashes = self._page_hashes()
        current = {page.path: page for page in self.iter_vault_pages()}
        changed = [
            page
            for path, page in current.items()
            if known.get(path) != (page.mtime_ns, page.size_bytes)
            or known_hashes.get(path) != page.redacted_content_hash
        ]
        for page in changed:
            update = self.update_page(page)
            if not update.get("ok"):
                return update
        for path in sorted(set(known) - set(current)):
            deleted = self.delete_page(path)
            if not deleted.get("ok"):
                return deleted
        return {**self.status(), "operation": "reconcile", "changed": len(changed), "deleted": len(set(known) - set(current))}

    def search_fts(
        self,
        query: str,
        *,
        limit: int = 10,
        project: str | None = None,
        page_type: str | None = None,
        tags: list[str] | None = None,
        include_navigation: bool = False,
        mode: Literal["strict", "relaxed", "qualified_code", "identifier_phrase", "raw_prefix"] = "strict",
        extra_terms: list[str] | None = None,
        term_variants: dict[str, list[str]] | None = None,
    ) -> list[PassageHit]:
        phrase_builder = {
            "strict": fts_query,
            "relaxed": relaxed_fts_query,
            "qualified_code": qualified_code_fts_query,
            "identifier_phrase": identifier_phrase_fts_query,
            "raw_prefix": raw_prefix_fts_query,
        }.get(mode)
        if phrase_builder is None:
            raise RetrievalIndexError("invalid_fts_mode", "FTS mode must be strict, relaxed, qualified_code, identifier_phrase, or raw_prefix")
        if mode == "relaxed" and extra_terms:
            phrase = expanded_relaxed_fts_query(query, extra_terms)
        elif mode == "identifier_phrase" and term_variants:
            phrase = expanded_identifier_phrase_fts_query(query, term_variants)
        else:
            phrase = phrase_builder(query)
        if not phrase or not self.path.exists():
            return []
        clauses = ["passages_fts MATCH ?"]
        params: list[object] = [phrase]
        if page_type:
            clauses.append("pages.page_type = ?"); params.append(page_type)
        if tags:
            for tag in tags:
                clauses.append("EXISTS (SELECT 1 FROM json_each(pages.frontmatter_json, '$.tags') WHERE json_each.value = ?)")
                params.append(tag)
        if not include_navigation:
            # Navigation pages can dominate an FTS prefix match while the
            # query pipeline intentionally excludes them from results. Exclude
            # them before applying the bounded candidate limit.
            clauses.append("pages.page_type NOT IN (?, ?, ?, ?)")
            params.extend(("source_index", "source-index", "index", "source_summary"))
        if self.scope != "archive":
            clauses.append("pages.path NOT LIKE ?")
            params.append("wiki/sources/%")
        page_project = "COALESCE(NULLIF(pages.project, ''), json_extract(pages.frontmatter_json, '$.project'), '')"
        if project:
            clauses.append(f"({page_project} = '' OR {page_project} = ?)")
            params.append(project)
        params.append(limit)
        sql = """
            SELECT passages.passage_id, passages.page_path, pages.title, passages.heading_path_json,
                   passages.text, -bm25(passages_fts, 8.0, 4.0, 3.0, 2.0, 1.0) AS score,
                   pages.corpus, pages.authority, pages.source_kind, passages.ordinal
            FROM passages_fts JOIN passages ON passages_fts.passage_id = passages.passage_id
            JOIN pages ON pages.path = passages.page_path
            WHERE """ + " AND ".join(clauses) + " ORDER BY score DESC, passages.page_path, passages.ordinal LIMIT ?"
        try:
            with self._connection(readonly=True) as connection:
                rows = connection.execute(sql, params).fetchall()
        except sqlite3.Error as exc:
            raise RetrievalIndexError("index_corrupt", "retrieval store could not be searched") from exc
        return [PassageHit(row[0], row[1], row[2], tuple(json.loads(row[3])), row[4], float(row[5]), row[6], row[7], row[8], int(row[9])) for row in rows]

    def search_qualified_identifier(
        self,
        identifier: QualifiedIdentifier | str,
        *,
        limit: int = 80,
        project: str | None = None,
        page_type: str | None = None,
        tags: list[str] | None = None,
    ) -> list[PassageHit]:
        """Search one qualified entity with its own bounded candidate quota.

        The query is deliberately scoped to one canonical identifier.  Batch
        orchestration calls this method once per discovered entity, so the
        global raw fallback limit cannot starve a short page for another entity.
        """

        query = identifier.canonical_id if isinstance(identifier, QualifiedIdentifier) else identifier
        return self.search_fts(
            query,
            limit=limit,
            project=project,
            page_type=page_type,
            tags=tags,
            mode="qualified_code",
        )

    def load_passages(self, ids: Iterable[str]) -> list[PassageHit]:
        values = sorted(set(ids))
        if not values or not self.path.exists():
            return []
        marks = ",".join("?" for _ in values)
        with self._connection(readonly=True) as connection:
            rows = connection.execute(f"SELECT passages.passage_id, passages.page_path, pages.title, passages.heading_path_json, passages.text, 0.0, pages.corpus, pages.authority, pages.source_kind, passages.ordinal FROM passages JOIN pages ON pages.path=passages.page_path WHERE passages.passage_id IN ({marks}) ORDER BY passages.page_path, passages.ordinal", values).fetchall()
        return [PassageHit(row[0], row[1], row[2], tuple(json.loads(row[3])), row[4], float(row[5]), row[6], row[7], row[8], int(row[9])) for row in rows]

    def passages_at_ordinals(self, page_path: str, ordinals: Iterable[int]) -> list[PassageHit]:
        """Load same-page passages by reading-order ordinals (no schema change).

        Missing ordinals are omitted. Used by Small-to-Big parent expansion so
        callers can fetch `ordinal ± window` neighbors without a full page scan.
        """
        values = sorted({int(item) for item in ordinals if int(item) >= 0})
        if not page_path or not values or not self.path.exists():
            return []
        marks = ",".join("?" for _ in values)
        sql = (
            "SELECT passages.passage_id, passages.page_path, pages.title, "
            "passages.heading_path_json, passages.text, 0.0, pages.corpus, "
            "pages.authority, pages.source_kind, passages.ordinal "
            "FROM passages JOIN pages ON pages.path = passages.page_path "
            f"WHERE passages.page_path = ? AND passages.ordinal IN ({marks}) "
            "ORDER BY passages.ordinal"
        )
        with self._connection(readonly=True) as connection:
            rows = connection.execute(sql, [page_path, *values]).fetchall()
        return [
            PassageHit(
                row[0],
                row[1],
                row[2],
                tuple(json.loads(row[3])),
                row[4],
                float(row[5]),
                row[6],
                row[7],
                row[8],
                int(row[9]),
            )
            for row in rows
        ]

    def passages_for_pages(self, page_paths: Iterable[str], *, limit_per_page: int = 1) -> list[PassageHit]:
        """Return bounded passage projections for already-selected pages.

        This is deliberately a read-only selection helper for graph and
        fallback stages; it never substitutes a whole Markdown page body.
        """
        paths = sorted(set(page_paths))
        if not paths or not self.path.exists() or limit_per_page <= 0:
            return []
        marks = ",".join("?" for _ in paths)
        sql = f"""
            SELECT passage_id, page_path, title, heading_path_json, text, corpus, authority, source_kind, ordinal
            FROM (
                SELECT passages.passage_id, passages.page_path, pages.title, passages.heading_path_json,
                       passages.text, passages.ordinal, pages.corpus, pages.authority, pages.source_kind,
                       ROW_NUMBER() OVER (PARTITION BY passages.page_path ORDER BY passages.ordinal) AS row_number
                FROM passages JOIN pages ON pages.path = passages.page_path
                WHERE passages.page_path IN ({marks})
            ) WHERE row_number <= ? ORDER BY page_path, row_number
        """
        with self._connection(readonly=True) as connection:
            rows = connection.execute(sql, [*paths, limit_per_page]).fetchall()
        return [PassageHit(row[0], row[1], row[2], tuple(json.loads(row[3])), row[4], 0.0, row[5], row[6], row[7], int(row[8])) for row in rows]

    def page_candidates(self) -> list[dict[str, object]]:
        """Load query projections from the DB without re-reading source files."""
        if not self.path.exists():
            return []
        with self._connection(readonly=True) as connection:
            rows = connection.execute("""
                SELECT pages.path, pages.title, pages.frontmatter_json, pages.source_kind,
                       pages.corpus, pages.project, pages.session_id, pages.occurred_at,
                       pages.redacted_content_hash,
                       group_concat(passages.text, char(10) || char(10))
                FROM pages JOIN passages ON passages.page_path = pages.path
                GROUP BY pages.path ORDER BY pages.path
            """).fetchall()
        return [
            {
                "path": row[0], "title": row[1], "frontmatter": json.loads(row[2]),
                "source_kind": row[3], "corpus": row[4], "project": row[5],
                "session_id": row[6], "occurred_at": row[7],
                "content_hash": row[8], "body": row[9],
            }
            for row in rows
        ]

    def graph_links(self, kinds: Iterable[str] = GRAPH_EDGE_KINDS) -> dict[str, tuple[str, tuple[PageLink, ...]]]:
        """Return persisted outgoing edges as ``page -> (source_hash, links)``.

        Every indexed ``wiki/`` page is present, including pages without
        edges.  ``source_hash`` is the ``redacted_content_hash`` the edges were
        extracted from, so a caller holding an older snapshot can detect a
        projection that changed after its capture and fall back to parsing
        its own snapshot body for that page.
        """
        selected = tuple(dict.fromkeys(kinds))
        if not self.path.exists():
            return {}
        marks = ",".join("?" for _ in selected) or "NULL"
        with self._connection(readonly=True) as connection:
            rows = connection.execute(
                f"""
                SELECT pages.path, pages.redacted_content_hash, links.source_hash,
                       links.kind, links.dst, links.dst_paths, links.dst_stem
                FROM pages LEFT JOIN links ON links.src = pages.path AND links.kind IN ({marks})
                WHERE pages.path >= 'wiki/' AND pages.path < 'wiki0'
                ORDER BY pages.path, links.kind, links.ordinal
                """,
                selected,
            ).fetchall()
        grouped: dict[str, tuple[str, list[PageLink]]] = {}
        for path, page_hash, source_hash, kind, dst, dst_paths, dst_stem in rows:
            entry = grouped.setdefault(path, (source_hash or page_hash, []))
            if kind is not None:
                entry[1].append(PageLink(kind, dst, decode_paths(dst_paths), dst_stem))
        return {path: (source_hash, tuple(links)) for path, (source_hash, links) in grouped.items()}

    def link_targets(self) -> list[dict[str, object]]:
        """Return active Wiki page titles and aliases for write-time hints.

        One read-only pages-only query; ``[]`` when the projection has not
        been built.  Callers treat a missing projection as "no hints", never
        as an error, and never build it.
        """
        if not self.path.exists():
            return []
        with self._connection(readonly=True) as connection:
            self._ensure_schema(connection)
            rows = connection.execute(
                "SELECT path, title, page_type, lifecycle_status, json_type(frontmatter_json, '$.aliases'), json_extract(frontmatter_json, '$.aliases') "
                "FROM pages WHERE path >= 'wiki/' AND path < 'wiki0' ORDER BY path"
            ).fetchall()
        targets: list[dict[str, object]] = []
        for path, title, page_type, lifecycle, alias_type, alias_value in rows:
            if alias_type == "array":
                try:
                    decoded = json.loads(alias_value)
                except json.JSONDecodeError:
                    decoded = []
            elif alias_type == "text":
                decoded = [alias_value]
            else:
                decoded = []
            aliases = [str(item) for item in decoded if isinstance(item, str) and item.strip()]
            targets.append({"path": str(path), "title": str(title or ""), "type": str(page_type or ""), "lifecycle": str(lifecycle or ""), "aliases": aliases})
        return targets

    def vector_records(self) -> list[dict[str, str]]:
        """Return only passage metadata/text required by explicit vector lifecycle."""
        if not self.path.exists():
            return []
        with self._connection(readonly=True) as connection:
            rows = connection.execute("SELECT passages.passage_id, passages.page_path, passages.content_hash, passages.text, pages.source_kind, pages.corpus, pages.title, passages.heading_path_json FROM passages JOIN pages ON pages.path=passages.page_path ORDER BY passages.page_path, passages.ordinal").fetchall()
        return [
            {
                "passage_id": row[0], "page_path": row[1], "content_hash": row[2], "text": row[3], "source_kind": row[4], "corpus": row[5],
                "title": row[6] or "", "heading_path": [str(item) for item in json.loads(row[7] or "[]")],
            }
            for row in rows
        ]

    def list_catalog_items(
        self,
        *,
        filters: Mapping[str, Any] | None = None,
        after: tuple[str, str] | None = None,
        limit: int = 20,
    ) -> dict[str, object]:
        """Read page metadata with one read-only connection.

        This method is intentionally pages-only.  Catalog callers must not
        accidentally inherit query semantics by joining passages or using the
        bounded ``page_candidates`` helper.
        """

        if limit < 1:
            raise RetrievalIndexError("catalog_page_size_invalid", "catalog page size must be positive")
        if not self.path.exists():
            raise RetrievalIndexError("index_missing", "retrieval index is missing")
        try:
            normalized = normalize_metadata_filters(filters)
        except ValueError as exc:
            raise RetrievalIndexError("invalid_filters", str(exc)) from exc
        clauses: list[str] = []
        params: list[object] = []
        if normalized.get("type"):
            clauses.append("pages.page_type = ?")
            params.append(normalized["type"])
        for tag in normalized.get("tags", ()):
            clauses.append("EXISTS (SELECT 1 FROM json_each(pages.frontmatter_json, '$.tags') WHERE json_each.value = ?)")
            params.append(tag)
        if normalized.get("path_prefix"):
            path_prefix = str(normalized["path_prefix"]).rstrip("/")
            clauses.append("(pages.path = ? OR pages.path LIKE ?)")
            params.extend((path_prefix, f"{path_prefix}/%"))
        for field, column in (("project", "project"), ("freshness", "freshness"), ("lifecycle", "lifecycle_status"), ("corpus", "corpus")):
            if normalized.get(field):
                clauses.append(f"pages.{column} = ?")
                params.append(normalized[field])
        if after is not None:
            if len(after) != 2 or not all(isinstance(value, str) for value in after):
                raise RetrievalIndexError("catalog_cursor_invalid", "catalog cursor key is invalid")
            clauses.append("(pages.path > ? OR (pages.path = ? AND pages.redacted_content_hash > ?))")
            params.extend((after[0], after[0], after[1]))
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = (
            "SELECT pages.path, pages.redacted_content_hash, pages.page_type, pages.title, "
            "pages.summary, pages.project, pages.corpus, pages.authority, pages.lifecycle_status, "
            "pages.source_kind, pages.frontmatter_json, pages.freshness, pages.original_content_hash, "
            "pages.mtime_ns, pages.size_bytes, pages.session_id, pages.occurred_at "
            f"FROM pages {where} ORDER BY pages.path ASC, pages.redacted_content_hash ASC LIMIT ?"
        )
        try:
            with self._connection(readonly=True) as connection:
                self._ensure_schema(connection)
                meta = dict(connection.execute("SELECT key, value FROM meta"))
                rows = connection.execute(sql, [*params, limit + 1]).fetchall()
        except (sqlite3.Error, RetrievalIndexError) as exc:
            if isinstance(exc, RetrievalIndexError):
                raise
            raise RetrievalIndexError("index_corrupt", "retrieval index cannot be read") from exc
        has_more = len(rows) > limit
        rows = rows[:limit]
        items: list[dict[str, object]] = []
        for row in rows:
            try:
                frontmatter = json.loads(row[10])
            except (TypeError, json.JSONDecodeError):
                frontmatter = {}
            items.append(
                {
                    "path": row[0],
                    "content_hash": row[1],
                    "page_type": row[2],
                    "title": row[3],
                    "summary": row[4],
                    "project": row[5],
                    "corpus": row[6],
                    "authority": row[7],
                    "lifecycle_status": row[8],
                    "source_kind": row[9],
                    "frontmatter": frontmatter if isinstance(frontmatter, dict) else {},
                    "freshness": row[11],
                    "original_content_hash": row[12],
                    "mtime_ns": row[13],
                    "size_bytes": row[14],
                    "session_id": row[15],
                    "occurred_at": row[16],
                }
            )
        return {
            "schema_version": RETRIEVAL_SCHEMA_VERSION,
            "fingerprint": str(meta.get("fingerprint", "")),
            "items": items,
            "has_more": has_more,
        }

    def get_catalog_item(self, page_path: str) -> dict[str, object] | None:
        """Return one metadata row without reading passages or page content."""

        if not self.path.exists():
            raise RetrievalIndexError("index_missing", "retrieval index is missing")
        if not isinstance(page_path, str) or not page_path or "\\" in page_path or ".." in page_path.split("/"):
            raise RetrievalIndexError("invalid_content_ref", "catalog identity is invalid")
        try:
            with self._connection(readonly=True) as connection:
                self._ensure_schema(connection)
                row = connection.execute(
                    "SELECT path, redacted_content_hash, page_type, title, summary, project, corpus, authority, "
                    "lifecycle_status, source_kind, frontmatter_json, freshness, original_content_hash, mtime_ns, "
                    "size_bytes, session_id, occurred_at FROM pages WHERE path = ?",
                    (page_path,),
                ).fetchone()
        except (sqlite3.Error, RetrievalIndexError) as exc:
            if isinstance(exc, RetrievalIndexError):
                raise
            raise RetrievalIndexError("index_corrupt", "retrieval index cannot be read") from exc
        if row is None:
            return None
        try:
            frontmatter = json.loads(row[10])
        except (TypeError, json.JSONDecodeError):
            frontmatter = {}
        return {
            "path": row[0],
            "content_hash": row[1],
            "page_type": row[2],
            "title": row[3],
            "summary": row[4],
            "project": row[5],
            "corpus": row[6],
            "authority": row[7],
            "lifecycle_status": row[8],
            "source_kind": row[9],
            "frontmatter": frontmatter if isinstance(frontmatter, dict) else {},
            "freshness": row[11],
            "original_content_hash": row[12],
            "mtime_ns": row[13],
            "size_bytes": row[14],
            "session_id": row[15],
            "occurred_at": row[16],
        }

    def iter_vault_pages(self) -> Iterable[IndexedPage]:
        # Windows paths over MAX_PATH are unreachable without the extended
        # ``\\?\`` prefix; traverse through it so long raw/source trees are
        # indexed instead of silently dropped.
        root = filesystem_path(self.root)
        candidates = (
            sorted([
                *root.glob("wiki/**/*.md"),
                *root.glob("raw/sources/chat/**/*"),
                *(
                    path for path in (root / SHARED_SPEC_DIR).glob("*/scripts/*")
                    if is_shared_spec_script_path(path.relative_to(root))
                ),
            ])
            if self.scope == "active"
            else (
                sorted(path for path in (root / "raw" / "sources").rglob("*") if not path.is_relative_to(root / "raw" / "sources" / "chat"))
                if self.scope == "raw"
                else sorted(filesystem_path(self.root / "archives" / "bundles").rglob("*.md"))
            )
        )
        return [page for path in candidates if path.is_file() for page in [page_from_file(root, path, scope=self.scope)] if page is not None]

    def _connect(self, path: Path | None = None, *, readonly: bool = False) -> sqlite3.Connection:
        target = path or self.path
        if readonly:
            # SQLite URI authorities do not accept Windows' ``\\?\\`` prefix.
            # The database itself is under the short state path, so remove
            # only that transport prefix while retaining the compiler's
            # long-path-safe root for vault traversal.
            uri_target = str(target)
            if uri_target.startswith("\\\\?\\UNC\\"):
                uri_target = "\\\\" + uri_target[len("\\\\?\\UNC\\"):]
            elif uri_target.startswith("\\\\?\\"):
                uri_target = uri_target[len("\\\\?\\"):]
            connection = sqlite3.connect(f"file:{Path(uri_target).as_posix()}?mode=ro", uri=True)
        else:
            connection = sqlite3.connect(target)
        connection.execute("PRAGMA foreign_keys=ON")
        return connection

    @contextmanager
    def _connection(self, path: Path | None = None, *, readonly: bool = False):
        connection = self._connect(path, readonly=readonly)
        try:
            yield connection
            if not readonly:
                connection.commit()
        finally:
            connection.close()

    def _create_schema(self, connection: sqlite3.Connection) -> None:
        connection.executescript("""
            CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE pages(path TEXT PRIMARY KEY, content_hash TEXT NOT NULL, page_type TEXT NOT NULL, title TEXT NOT NULL, summary TEXT NOT NULL, project TEXT NOT NULL, corpus TEXT NOT NULL, authority TEXT NOT NULL, lifecycle_status TEXT NOT NULL, source_kind TEXT NOT NULL, frontmatter_json TEXT NOT NULL, freshness TEXT NOT NULL, original_content_hash TEXT NOT NULL, redacted_content_hash TEXT NOT NULL, session_id TEXT NOT NULL, occurred_at TEXT NOT NULL, mtime_ns INTEGER NOT NULL, size_bytes INTEGER NOT NULL);
            CREATE TABLE passages(passage_id TEXT PRIMARY KEY, page_path TEXT NOT NULL REFERENCES pages(path) ON DELETE CASCADE, heading_path_json TEXT NOT NULL, heading_anchor TEXT NOT NULL, ordinal INTEGER NOT NULL, text TEXT NOT NULL, normalized_terms TEXT NOT NULL, token_count INTEGER NOT NULL, content_hash TEXT NOT NULL, chunk_schema_version INTEGER NOT NULL);
            CREATE VIRTUAL TABLE passages_fts USING fts5(passage_id UNINDEXED, title, aliases, keywords, heading, normalized_terms);
            CREATE TABLE vector_dirty(passage_id TEXT PRIMARY KEY, content_hash TEXT NOT NULL, reason TEXT NOT NULL);
            CREATE INDEX passages_page_ordinal ON passages(page_path, ordinal);
            CREATE TABLE links(src TEXT NOT NULL REFERENCES pages(path) ON DELETE CASCADE, kind TEXT NOT NULL, ordinal INTEGER NOT NULL, dst TEXT NOT NULL, dst_paths TEXT NOT NULL, dst_stem TEXT NOT NULL, source_hash TEXT NOT NULL, PRIMARY KEY(src, kind, ordinal));
            CREATE INDEX links_kind_dst ON links(kind, dst);
        """)

    def _ensure_schema(self, connection: sqlite3.Connection) -> None:
        try:
            schema = connection.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
        except sqlite3.Error as exc:
            raise RetrievalIndexError("index_incompatible", "retrieval store is missing metadata") from exc
        if not schema or int(schema[0]) != RETRIEVAL_SCHEMA_VERSION:
            raise RetrievalIndexError("index_incompatible", "retrieval store schema is incompatible; run a full build")

    def _upsert(self, connection: sqlite3.Connection, page: IndexedPage) -> None:
        old_ids = [row[0] for row in connection.execute("SELECT passage_id FROM passages WHERE page_path = ?", (page.path,))]
        if old_ids:
            marks = ",".join("?" for _ in old_ids)
            connection.execute(f"DELETE FROM passages_fts WHERE passage_id IN ({marks})", old_ids)
            connection.execute(f"DELETE FROM vector_dirty WHERE passage_id IN ({marks})", old_ids)
        connection.execute("DELETE FROM pages WHERE path = ?", (page.path,))
        connection.execute("INSERT INTO pages VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", (page.path, page.redacted_content_hash, str(page.frontmatter.get("type") or page.source_kind), page.title, str(page.frontmatter.get("summary") or ""), str(page.frontmatter.get("project") or ""), page.corpus, page.authority, page.lifecycle_status, page.source_kind, json.dumps(page.frontmatter, ensure_ascii=False, sort_keys=True, default=str), str(page.frontmatter.get("freshness") or ""), page.original_content_hash, page.redacted_content_hash, page.session_id, page.occurred_at, page.mtime_ns, page.size_bytes))
        if page.source_kind == "shared_script":
            return
        aliases = page.frontmatter.get("aliases", [])
        keywords = page.frontmatter.get("tags", [])
        aliases_text = " ".join(map(str, aliases if isinstance(aliases, list) else [aliases]))
        # Optional ``questions:`` (questions the page answers) are indexed in
        # the aliases column of the page's first passage only: question-style
        # queries can match them without a schema change, while the page's
        # other passages are not inflated.  Pages without the field index
        # exactly the same text as before.
        questions_text = frontmatter_questions_text(page.frontmatter)
        first_aliases_text = f"{aliases_text} {questions_text}".strip() if questions_text else aliases_text
        keywords_text = " ".join(map(str, keywords if isinstance(keywords, list) else [keywords]))
        chunks = chunk_markdown(page.path, page.body)
        for chunk in chunks:
            self._insert_chunk(connection, chunk, page.title, first_aliases_text if chunk is chunks[0] else aliases_text, keywords_text)
        if chunks:
            # Pages without passages never become query candidates, so they
            # carry no edges either.  Links are removed with the page row via
            # the ``ON DELETE CASCADE`` foreign key.
            self._insert_links(connection, page, extract_page_links(page.path, graph_body(chunk.text for chunk in chunks), page.frontmatter, root=self.root))

    @staticmethod
    def _insert_chunk(connection: sqlite3.Connection, chunk: PassageChunk, title: str, aliases: str, keywords: str) -> None:
        connection.execute("INSERT INTO passages VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", (chunk.passage_id, chunk.page_path, json.dumps(chunk.heading_path, ensure_ascii=False), chunk.heading_anchor, chunk.ordinal, chunk.text, normalize(chunk.text), chunk.token_count, chunk.content_hash, chunk.chunk_schema_version))
        connection.execute("INSERT INTO passages_fts VALUES (?, ?, ?, ?, ?, ?)", (chunk.passage_id, normalize(title), normalize(aliases), normalize(keywords), normalize(" ".join(chunk.heading_path)), normalize(chunk.text)))
        connection.execute("INSERT INTO vector_dirty VALUES (?, ?, ?)", (chunk.passage_id, chunk.content_hash, "page_updated"))

    @staticmethod
    def _insert_links(connection: sqlite3.Connection, page: IndexedPage, links: list[PageLink]) -> None:
        ordinals: dict[str, int] = {}
        rows = []
        for link in links:
            ordinal = ordinals.get(link.kind, 0)
            ordinals[link.kind] = ordinal + 1
            rows.append((page.path, link.kind, ordinal, link.dst, encode_paths(link.dst_paths), link.dst_stem, page.redacted_content_hash))
        connection.executemany("INSERT INTO links VALUES (?, ?, ?, ?, ?, ?, ?)", rows)

    def _page_stats(self) -> dict[str, tuple[int, int]]:
        with self._connection(readonly=True) as connection:
            return {str(path): (int(mtime), int(size)) for path, mtime, size in connection.execute("SELECT path, mtime_ns, size_bytes FROM pages")}

    def _page_hashes(self) -> dict[str, str]:
        with self._connection(readonly=True) as connection:
            return {str(path): str(content_hash) for path, content_hash in connection.execute("SELECT path, redacted_content_hash FROM pages")}

    def _fingerprint(self, connection: sqlite3.Connection) -> str:
        rows = connection.execute("SELECT path, redacted_content_hash FROM pages ORDER BY path").fetchall()
        return sha256(json.dumps(rows, ensure_ascii=False).encode("utf-8")).hexdigest()

    @staticmethod
    def _set_meta(connection: sqlite3.Connection, values: dict[str, str]) -> None:
        connection.executemany("INSERT INTO meta(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", values.items())

    def mark_stale(self) -> None:
        """Mark the index projection stale; queries keep working with an index_stale warning."""
        if not self.path.exists():
            return
        try:
            with self._connection() as connection:
                self._set_meta(connection, {"state": "stale"}); connection.commit()
        except sqlite3.Error:
            pass


def page_from_file(root: Path, path: Path, *, scope: StoreScope) -> IndexedPage | None:
    rel = path.relative_to(root).as_posix()
    if not eligible_path(rel, scope=scope):
        return None
    is_shared_script = scope == "active" and path.suffix.casefold() != ".md" and is_shared_spec_script_path(rel)
    if is_shared_script:
        try:
            path = resolve_shared_asset_path(root, Path(rel))
            raw = path.read_bytes().decode("utf-8")
        except (WikiPathError, UnicodeDecodeError):
            return None
    else:
        raw = path.read_text(encoding="utf-8", errors="ignore")
    policy = PrivacyPolicy()
    original_hash = sha256(raw.encode("utf-8")).hexdigest()
    if path.suffix.lower() == ".md":
        original_frontmatter, original_body = split_frontmatter(raw)
        projected_frontmatter = project_public_value(original_frontmatter, policy=policy)
        frontmatter = dict(projected_frontmatter) if isinstance(projected_frontmatter, dict) else {}
        redacted_body = policy.redact_display_text(original_body)
        redacted_projection = json.dumps(
            {"frontmatter": frontmatter, "body": redacted_body},
            ensure_ascii=False,
            sort_keys=True,
            default=str,
        )
    else:
        frontmatter = {"type": "shared_script", "domain": "shared-specs", "scope": Path(rel).parts[3]} if is_shared_script else {}
        redacted_body = policy.redact_display_text(raw)
        redacted_projection = redacted_body
    redacted_hash = sha256(redacted_projection.encode("utf-8")).hexdigest()
    stat = path.stat()
    is_chat = rel.startswith("raw/sources/chat/")
    is_raw = rel.startswith("raw/sources/") and not is_chat
    if is_chat:
        # Chat storage is date/session based, not project based.  Never label
        # a date segment as a project in public historical evidence.
        frontmatter.setdefault("project", "unknown")
    elif is_raw:
        parts = rel.split("/")
        # Vendor file trees (raw/sources/file/...) are shared docs — do not
        # treat the next path segment (e.g. "Vendor Help Docs") as project.
        # Ingest snapshots keep raw/sources/<type>/<project>/... inference.
        if len(parts) >= 5 and parts[2].casefold() != "file":
            frontmatter.setdefault("project", parts[3])
        frontmatter.setdefault("type", "raw")
    elif rel.startswith("wiki/projects/"):
        parts = rel.split("/")
        if len(parts) >= 3:
            frontmatter.setdefault("project", parts[2])
    occurred_at = str(frontmatter.get("occurred_at") or frontmatter.get("date") or datetime.fromtimestamp(stat.st_mtime, timezone.utc).isoformat())
    corpus = "history" if is_chat else "raw" if is_raw else "knowledge"
    authority = "low" if is_chat or is_raw else "high"
    lifecycle = "active" if scope != "archive" else "archived"
    source_kind = "raw_chat" if is_chat else "raw" if is_raw else str(frontmatter.get("type") or "wiki")
    title = path.name if is_shared_script else str(frontmatter.get("title") or path.stem)
    return IndexedPage(rel, title, redacted_body, frontmatter, corpus, authority, lifecycle, source_kind, original_hash, redacted_hash, stat.st_mtime_ns, stat.st_size, _chat_session(rel) if is_chat else "", occurred_at)


def eligible_path(relative_path: str, *, scope: StoreScope) -> bool:
    path = relative_path.replace("\\", "/")
    if scope == "archive":
        return path.startswith("archives/bundles/")
    if scope == "raw":
        lowered = path.casefold()
        return (
            lowered.startswith("raw/sources/")
            and not lowered.startswith("raw/sources/chat/")
            and not is_raw_auxiliary_path(lowered)
        )
    # Legacy chatlogs have completed their retention period.  They are moved
    # into immutable archive bundles by the legacy migration and must never
    # re-enter the active retrieval projection while a pre-migration file is
    # still present on disk.
    if path.startswith("raw/sources/chat/legacy/"):
        return False
    if path.startswith("raw/sources/chat/"):
        return True
    if not path.startswith("wiki/") or path.startswith("wiki/archives/") or path.startswith("wiki/sources/"):
        return False
    candidate = Path(path)
    if candidate.suffix.casefold() != ".md" and candidate.is_relative_to(SHARED_SPEC_DIR):
        return is_shared_spec_script_path(path)
    name = candidate.name.casefold()
    if name in {"index.md", "overview.md", "log.md"}:
        return False
    return any(path.startswith(prefix) for prefix in ("wiki/concepts/", "wiki/entities/", "wiki/projects/", "wiki/memories/"))


def is_raw_auxiliary_path(relative_path: str) -> bool:
    parts = relative_path.replace("\\", "/").casefold().split("/")
    return len(parts) > 2 and parts[0:2] == ["raw", "sources"] and any(
        part in RAW_AUXILIARY_SEGMENTS for part in parts[2:]
    )


def _chat_session(relative_path: str) -> str:
    parts = relative_path.split("/")
    # Preserve the complete date/session locator after ``.../chat/`` so the
    # citation can lead an operator back to one concrete chat session.
    return "/".join(parts[3:-1]) if len(parts) > 4 else ""
