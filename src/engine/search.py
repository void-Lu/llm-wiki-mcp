"""Scope-aware Fact and passage recall with cooperative cancellation."""
from __future__ import annotations

import sqlite3
import json
import re
from collections import Counter, defaultdict
from collections.abc import Callable
from datetime import UTC, datetime
from hashlib import file_digest
from os import fstat
from pathlib import Path
from threading import BoundedSemaphore
from time import monotonic
from typing import TYPE_CHECKING, Any

import yaml

from archive.archive_models import ArchiveError
from common.privacy import Privacy, io_path
from engine.archive import read_bundle
from engine.files import EngineError, digest
from engine.index import RAW_TEXT, IndexStore, Scope, install_page_filter
from engine.markdown import parse
from retrieval.graph_edges import SOURCE, PageLink, decode_paths
from retrieval.graph_retrieval import QueryCandidate, apply_graph_expansion, build_graph
from retrieval.lexical_analyzer import fts_query, normalize, qualified_code_fts_query, relaxed_fts_query, tokens
from runtime.runtime_config import EmbeddingSettings, RrfWeights

if TYPE_CHECKING:
    from retrieval.vector_provider import VectorProvider

FTS_THRESHOLD = 0.65
HYBRID_THRESHOLD = 0.70
_RELATION_QUERY = re.compile(
    r"\b(?:affect\w*|appl\w*|behind|caus\w*|connect\w*|consum\w*|constrain\w*|"
    r"depend\w*|deriv\w*|downstream|feed\w*|govern\w*|own\w*|rel\w*|upstream)\b"
)


class SearchEngine:
    def __init__(
        self, root: str | Path, *, max_concurrency: int = 4, timeout_seconds: float = 10.0,
        embedding: EmbeddingSettings | None = None, provider: VectorProvider | None = None,
        rrf_weights: RrfWeights = RrfWeights(), graph: bool = True,
    ) -> None:
        self.index = IndexStore(root, embedding=embedding, provider=provider)
        self.capacity = BoundedSemaphore(max_concurrency)
        self.timeout_seconds = timeout_seconds
        self.rrf_weights = rrf_weights
        self.graph = graph

    def recall(
        self,
        query: str,
        *,
        scope: Scope = "active",
        raw_fallback: bool = False,
        limit: int = 5,
        budget: int = 2600,
        project: str | None = None,
        page_type: str | None = None,
        tags: tuple[str, ...] = (),
        path_prefix: str | None = None,
        deadline: float | None = None,
        cancel: Callable[[], bool] | None = None,
    ) -> dict[str, Any]:
        if not self.capacity.acquire(blocking=False):
            return {"ok": False, "code": "query_capacity_exhausted"}
        expires = monotonic() + self.timeout_seconds
        if deadline is not None:
            expires = min(expires, deadline)
        stage = "preflight"

        def check() -> None:
            if cancel is not None and cancel():
                raise EngineError("query_cancelled")
            if monotonic() >= expires:
                raise EngineError("query_timeout")

        def sqlite_check() -> int:
            return int(monotonic() >= expires or (cancel is not None and cancel()))

        try:
            check()
            text = Privacy.redact_for_index(query).text
            used_scope: Scope = scope
            limit = max(1, min(50, limit))
            stage = "active_recall" if scope == "active" else "scoped_recall"
            hits, rejected = self._recall(scope, text, limit, project, page_type, tags, path_prefix, check, sqlite_check)
            check()
            if not hits and not rejected and scope == "active" and raw_fallback:
                stage = "raw_fallback"
                used_scope = "raw"
                hits, rejected = self._recall("raw", text, limit, project, page_type, tags, path_prefix, check, sqlite_check)
                check()
            output: list[dict[str, Any]] = []
            remaining = max(0, budget)
            for hit in hits:
                # A UTF-8 byte may contribute at most one token in byte-based encodings.
                item = {key: value for key, value in hit.items() if key != "_seed_score"}
                item["scope"] = used_scope
                projected = Privacy.project_public_result(item, vault_root=self.index.root)
                if not isinstance(projected, dict):
                    continue
                body = str(projected.pop("text", ""))
                cost = len(json.dumps(projected, ensure_ascii=False).encode()) + 16
                if cost >= remaining:
                    break
                snippet = body.encode()[:remaining - cost].decode("utf-8", errors="ignore")
                projected["text"] = snippet
                output.append(projected)
                remaining -= cost + len(snippet.encode())
            check()
            code = "low_confidence" if rejected else "no_match" if not hits else None
            return {"ok": True, "scope": used_scope, "hits": output, "code": code}
        except sqlite3.Error:
            try:
                check()
            except EngineError as exc:
                return {"ok": False, "code": exc.code, "cancelled_stage": stage}
            return {"ok": False, "code": "index_unavailable"}
        except (OSError, ValueError, ArchiveError, yaml.YAMLError) as exc:
            return {"ok": False, "code": getattr(exc, "code", "index_unavailable"), "cancelled_stage": stage}
        except RuntimeError as exc:
            return {"ok": False, "code": getattr(exc, "code", "query_failed")}
        finally:
            self.capacity.release()

    def _recall(
        self, scope: Scope, query: str, limit: int, project: str | None, page_type: str | None,
        tags: tuple[str, ...], path_prefix: str | None,
        check: Callable[[], None], sqlite_check: Callable[[], int],
    ) -> tuple[list[dict[str, Any]], bool]:
        with self.index.snapshot(scope) as conn:
            conn.set_progress_handler(sqlite_check, 1000)
            if not self.index.fresh(scope, conn, check):
                raise EngineError("index_stale")
            check()
            archive = scope == "archive"
            page_key = "p.archive_id" if archive else "''"
            fact_key = "f.archive_id" if archive else "''"
            filters = install_page_filter(conn, scope, project=project, page_type=page_type,
                                          tags=tags, path_prefix=path_prefix)
            date = datetime.now(UTC).isoformat()
            flat = normalize(query)
            if not flat:
                return [], True
            columns = f"{page_key} AS archive_id,p.page_path AS path,p.page_id,p.title,p.content_hash"
            exact = conn.execute(
                f"""SELECT {columns},f.short_id,f.value AS text,0 AS level
                    FROM facts f JOIN pages p ON f.page_path=p.page_path AND {fact_key}={page_key}
                    WHERE f.status='active' AND (f.valid_until IS NULL OR f.valid_until>?)
                    AND (f.short_id=? OR f.fact_key=? OR f.entity || ' ' || f.fact_key=?)
                    {filters} ORDER BY f.short_id LIMIT ?""",
                (date, query.strip().upper(), flat, flat, limit),
            ).fetchall()
            if exact:
                return list(map(dict, exact)), False
            check()
            aliases = conn.execute(
                f"""SELECT {columns},a.body AS text,0 AS level
                    FROM entity_aliases e
                    JOIN pages p ON e.page_path=p.page_path AND e.archive_id={page_key}
                    JOIN passages a ON e.page_path=a.page_path AND a.archive_id=e.archive_id AND a.ordinal=0
                    WHERE e.alias=? {filters}
                    AND EXISTS(SELECT 1 FROM passages_fts x WHERE x.archive_id=a.archive_id
                               AND x.page_path=a.page_path AND x.ordinal=a.ordinal)
                    ORDER BY p.page_path LIMIT ?""",
                (flat, limit),
            ).fetchall()
            if aliases and self.rrf_weights.title:
                hits = list(map(dict, aliases))
                if self.graph and scope == "active":
                    hits = _expanded(conn, self.index.root, query, hits, limit, filters, check)
                return hits, False
            check()
            precise = qualified_code_fts_query(query) or fts_query(query)
            if precise:
                fact_hits = conn.execute(
                    f"""SELECT {columns},f.short_id,f.value AS text,1 AS level
                        FROM facts_fts x JOIN facts f ON x.short_id=f.short_id AND x.archive_id={fact_key}
                        JOIN pages p ON f.page_path=p.page_path AND {fact_key}={page_key}
                        WHERE facts_fts MATCH ? AND f.status='active'
                        AND (f.valid_until IS NULL OR f.valid_until>?) {filters}
                        ORDER BY bm25(facts_fts),f.short_id LIMIT ?""",
                    (precise, date, limit),
                ).fetchall()
                if fact_hits:
                    return list(map(dict, fact_hits)), False
            check()
            query_tokens = tokens(query)
            terms = set(query_tokens)
            if not terms:
                return [], True
            rejected = False
            model = self.index.embeddings()
            expand = self.graph and scope == "active"
            anchor_width = 2 if _RELATION_QUERY.search(query.casefold()) else 3
            lexical_hits: list[dict[str, Any]] = []
            for level, expression in ((1, precise), (2, relaxed_fts_query(query))):
                if not expression:
                    continue
                check()
                passages = conn.execute(
                    f"""SELECT {columns},a.heading,a.ordinal,a.body AS text,? AS level,x.terms
                        FROM passages_fts x JOIN passages a USING(archive_id,page_path,ordinal)
                        JOIN pages p ON a.page_path=p.page_path AND a.archive_id={page_key}
                        WHERE passages_fts MATCH ? {filters}
                        ORDER BY bm25(passages_fts),p.page_path,a.ordinal LIMIT ?""",
                    (level, expression, limit * 3),
                )
                ranked_lexical: dict[tuple[str, str], tuple[float, dict[str, Any]]] = {}
                for row in passages:
                    hit = dict(row)
                    found = set(hit.pop("terms").split())
                    coverage = len(terms & found) / len(terms)
                    cutoff = HYBRID_THRESHOLD if level == 2 and model is not None else FTS_THRESHOLD
                    anchor = _anchor_score(query_tokens, hit, anchor_width) if expand else 0
                    if coverage < cutoff and not anchor:
                        rejected = True
                        continue
                    key = (hit["archive_id"], hit["path"])
                    score = coverage + anchor
                    if key not in ranked_lexical or score > ranked_lexical[key][0]:
                        ranked_lexical[key] = (score, hit)
                hits = [{**hit, "_seed_score": score} for score, hit in
                        sorted(ranked_lexical.values(), key=lambda entry: -entry[0])[:limit]]
                if hits and (level == 1 or model is None):
                    if expand:
                        if level == 1:
                            lexical_hits = hits
                            continue
                        hits = _expanded(conn, self.index.root, query, hits, limit, filters, check)
                    return hits, False
                if level == 2:
                    lexical_hits = hits
            if model is None:
                return (_expanded(conn, self.index.root, query, lexical_hits, limit, filters, check), False
                        ) if lexical_hits else ([], rejected)
            check()
            vectors = conn.execute(
                f"""SELECT {columns},a.heading,a.ordinal,a.body AS text,2 AS level,v.embedding
                    FROM vectors v JOIN passages a USING(archive_id,page_path,ordinal)
                    JOIN pages p ON a.page_path=p.page_path AND a.archive_id={page_key}
                    WHERE 1 {filters}""",
            )
            semantic = model.search(conn, query, vectors, check)
            check()
            groups = ((lexical_hits, self.rrf_weights.fts), (semantic, self.rrf_weights.vector))
            ranks: dict[tuple[str, str, int], float] = {}
            candidates: dict[tuple[str, str, int], dict[str, Any]] = {}
            for group, weight in groups:
                for rank, hit in enumerate(group, 1):
                    if not weight or hit.get("vector_score", 1.0) < HYBRID_THRESHOLD:
                        rejected = True
                        continue
                    fusion_key = (str(hit["archive_id"]), str(hit["path"]), int(hit["ordinal"]))
                    ranks[fusion_key] = ranks.get(fusion_key, 0.0) + weight / (model.settings.rrf_k + rank)
                    candidates[fusion_key] = hit
            hits = [candidates[fusion_key] for fusion_key in sorted(ranks, key=lambda fusion_key: (-ranks[fusion_key], fusion_key))[:limit]]
            if self.graph and hits and scope == "active":
                hits = _expanded(conn, self.index.root, query, hits, limit, filters, check)
            return hits, rejected and not hits

    def get(
        self, target: str, *, scope: Scope = "active", archive_id: str | None = None,
    ) -> dict[str, Any]:
        if scope == "raw" and target.startswith("raw/") and Path(target).suffix.lower() not in RAW_TEXT:
            self.index._check_pending(scope)
            path = Privacy.path(self.index.root, target)
            if not path.is_file():
                raise EngineError("content_not_found")
            with io_path(path).open("rb") as stream:
                before = fstat(stream.fileno())
                content_hash = file_digest(stream, "sha256").hexdigest()
                after = fstat(stream.fileno())
            if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
                raise EngineError("content_hash_mismatch")
            self.index._check_pending(scope)
            return {"ok": True, "code": "content_binary_body_unsupported", "scope": scope,
                    "path": target, "content_hash": content_hash, "size_bytes": before.st_size}
        with self.index.snapshot(scope) as conn:
            archive = scope == "archive"
            select = "p.archive_id" if archive else "''"
            rows = conn.execute(
                f"""SELECT p.*,{select} AS bundle FROM pages p
                    WHERE (p.page_path=? OR p.page_id=?)
                    AND (? IS NULL OR {select}=?) LIMIT 2""",
                (target, target, archive_id, archive_id),
            ).fetchall()
            fact = None
            if not rows:
                fact_scope = "f.archive_id" if archive else "''"
                date = datetime.now(UTC).isoformat()
                rows = conn.execute(
                    f"""SELECT p.*,{select} AS bundle,f.value AS fact_value,f.short_id AS fact_id
                        FROM facts f JOIN pages p ON f.page_path=p.page_path AND {fact_scope}={select}
                        WHERE f.short_id=? AND f.status='active' AND (f.valid_until IS NULL OR f.valid_until>?)
                        AND (? IS NULL OR {select}=?) LIMIT 2""",
                    (target, date, archive_id, archive_id),
                ).fetchall()
                if rows:
                    fact = rows[0]["fact_value"]
            if len(rows) != 1:
                raise EngineError("content_not_found" if not rows else "ambiguous_content")
            row = rows[0]
            relative = row["page_path"]
            if archive:
                manifest = conn.execute(
                    "SELECT manifest_path FROM archive_bundles WHERE archive_id=?", (row["bundle"],)
                ).fetchone()[0]
                data = read_bundle(self.index.root, manifest).members[relative]
            else:
                data = io_path(Privacy.path(self.index.root, relative)).read_bytes()
            if digest(data) != row["content_hash"]:
                raise EngineError("content_hash_mismatch")
            page = parse(data.decode())
            body = fact if fact is not None else page.visible_body()
            return {
                "ok": True, "scope": scope, "path": relative, "page_id": row["page_id"],
                "short_id": target if fact is not None else None, "archive_id": row["bundle"] or None,
                "text": Privacy.redact_for_index(body).text, "content_hash": row["content_hash"],
            }


def _promote_relation_title(
    query: str, seeds: list[dict[str, Any]], hits: list[dict[str, Any]], limit: int,
) -> list[dict[str, Any]]:
    """Put the relation target ahead of an anchor whose title misses the question."""
    if not seeds or not hits or _RELATION_QUERY.search(query.casefold()) is None:
        return hits
    terms = {term for term in tokens(query) if len(term) > 1}

    def overlap(hit: dict[str, Any]) -> int:
        return len(terms & set(tokens(str(hit.get("title") or ""))))
    if overlap(seeds[0]):
        return hits
    seed_paths = {hit["path"] for hit in seeds}
    best: dict[str, Any] | None = None
    best_key: tuple[int, str] | None = None
    for hit in hits:
        if hit["path"] in seed_paths or not overlap(hit):
            continue
        key = (-overlap(hit), hit["path"])
        if best_key is None or key < best_key:
            best, best_key = hit, key
    if best is None:
        return hits
    return [best, *[hit for hit in hits if hit["path"] != best["path"]]][:limit]


def _expanded(
    conn: sqlite3.Connection, root: Path, query: str, seeds: list[dict[str, Any]], limit: int,
    filters: str, check: Callable[[], None],
) -> list[dict[str, Any]]:
    return _promote_relation_title(query, seeds, _expand_graph(conn, root, seeds, limit, filters, check), limit)


def _anchor_score(query: list[str], hit: dict[str, Any], width: int) -> float:
    """Recognize exact topics embedded in a longer question."""
    title = tokens(hit["title"])
    phrase = " " + " ".join(query) + " "
    if len(title) >= 2 and " " + " ".join(title) + " " in phrase:
        return 1.0
    body = " " + normalize(hit["text"]) + " "
    if any(" " + " ".join(query[i:i + width]) + " " in body for i in range(len(query) - width + 1)):
        return 0.5
    return 0.0


def _expand_graph(
    conn: sqlite3.Connection, root: Path, hits: list[dict[str, Any]], limit: int,
    filters: str, check: Callable[[], None],
) -> list[dict[str, Any]]:
    links: dict[str, list[PageLink]] = defaultdict(list)
    sources: dict[str, list[str]] = defaultdict(list)
    for path, kind, target, paths, stem in conn.execute(
        "SELECT page_path,kind,target,paths,stem FROM graph_edges WHERE archive_id=''"
    ):
        check()
        if kind == SOURCE:
            sources[path].append(target)
        else:
            links[path].append(PageLink(kind, target, decode_paths(paths), stem))
    if not links and max(Counter(source for paths in sources.values() for source in paths).values(), default=0) < 2:
        return hits[:limit]
    by_path: dict[str, dict[str, Any]] = {}
    candidates = []
    for row in conn.execute(
        f"""SELECT '' AS archive_id,p.page_path AS path,p.page_id,p.title,p.content_hash,p.page_type,
                   a.heading,a.ordinal,a.body AS text,2 AS level
            FROM pages p JOIN passages a ON a.archive_id='' AND a.page_path=p.page_path AND a.ordinal=0
            WHERE p.asset_kind<>'script' {filters} ORDER BY p.page_path"""
    ):
        check()
        item = dict(row)
        path = item["path"]
        metadata = {"type": item.pop("page_type"), "sources": sources.get(path, [])}
        by_path[path] = item
        candidates.append(QueryCandidate(root / path, path, item["title"], "", metadata))
        links.setdefault(path, [])
    seeds = {hit["path"]: hit for hit in hits}
    scored = {}
    for candidate in candidates:
        if candidate.rel in seeds:
            seed = seeds[candidate.rel]
            candidate.fusion_score = seed.get("_seed_score", 1.0)
            scored[candidate.rel] = candidate
    graph = build_graph(root, candidates, edges=links, connect_sources=True)
    check()
    apply_graph_expansion(scored, candidates, graph, max_graph_hops=2, collect_reasons=False)
    check()
    ordered = sorted(scored.values(), key=lambda candidate: (-candidate.total_score, candidate.rel))
    return [seeds.get(candidate.rel, by_path[candidate.rel]) for candidate in ordered[:limit]]

