"""Scope-aware Fact and passage recall with cooperative cancellation."""
from __future__ import annotations

import sqlite3
import json
import copy
import re
from collections import Counter, OrderedDict, defaultdict
from collections.abc import Callable
from datetime import UTC, datetime
from hashlib import file_digest
from os import fstat
from pathlib import Path
from threading import BoundedSemaphore, Lock
from time import monotonic
from typing import Any, Literal

import yaml

from archive.archive_models import ArchiveError
from common.privacy import Privacy, io_path
from engine.archive import read_bundle
from engine.files import EngineError, digest
from engine.index import RAW_TEXT, IndexStore, Scope, install_page_filter
from engine.markdown import parse
from retrieval.graph_edges import SOURCE, PageLink, decode_paths, resolve_wikilink
from retrieval.graph_retrieval import QueryCandidate, apply_graph_expansion, build_graph
from retrieval.lexical_analyzer import (
    code_tokens, content_tokens, fts_query, normalize, qualified_code_fts_query, relaxed_fts_query, tokens,
)
from runtime.runtime_config import RrfWeights

DEFAULT_ADAPTIVE_THRESHOLDS = (0.80, 0.55, 0.35)
DEFAULT_BM25_WEIGHTS = (10.0, 6.0, 3.0, 2.0)
_RELATION_QUERY = re.compile(
    r"\b(?:affect\w*|appl\w*|behind|caus\w*|connect\w*|consum\w*|constrain\w*|"
    r"depend\w*|deriv\w*|downstream|extend\w*|feed\w*|govern\w*|own\w*|rel\w*|upstream)\b"
)
_CODE_SYMBOL = re.compile(r"(?<![A-Za-z0-9_])[A-Za-z][A-Za-z0-9]*(?:[._/-][A-Za-z0-9]+)*(?![A-Za-z0-9_])")
_CAMEL_BOUNDARY = re.compile(r"[a-z0-9][A-Z]|[A-Z]{2,}[A-Z][a-z]")


def _code_symbols(query: str) -> list[str]:
    symbol = query.strip()
    if _CODE_SYMBOL.fullmatch(symbol) and (re.search(r"[._/-]", symbol) or _CAMEL_BOUNDARY.search(symbol)):
        return [symbol]
    return []


def _exact_code_expression(symbol: str) -> str:
    parts = code_tokens(symbol)
    phrases = list(dict.fromkeys(part for part in (parts[0], " ".join(parts[1:])) if part)) if parts else []
    return " OR ".join(f'code_tokens : "{phrase}"' for phrase in phrases if phrase)


class SearchEngine:
    def __init__(
        self, root: str | Path, *, max_concurrency: int = 4, timeout_seconds: float = 10.0,
        rrf_weights: RrfWeights = RrfWeights(), graph: bool = True,
        adaptive_thresholds: tuple[float, float, float] = DEFAULT_ADAPTIVE_THRESHOLDS,
        bm25_weights: tuple[float, float, float, float] = DEFAULT_BM25_WEIGHTS,
        rrf_k: int = 60, decay_days: int = 365,
        freshness_mode: Literal["content_hash", "metadata_fast", "data_version"] = "content_hash",
    ) -> None:
        if (len(adaptive_thresholds) != 3 or any(not 0 <= value <= 1 for value in adaptive_thresholds)
                or len(bm25_weights) != 4 or any(not 0 < value <= 100 for value in bm25_weights)
                or rrf_k <= 0 or decay_days <= 0):
            raise ValueError("invalid retrieval tuning parameters")
        if freshness_mode not in {"content_hash", "metadata_fast", "data_version"}:
            raise ValueError("invalid freshness mode")
        self.index = IndexStore(root)
        self.freshness_mode = freshness_mode
        self.capacity = BoundedSemaphore(max_concurrency)
        self.timeout_seconds = timeout_seconds
        self.rrf_weights = rrf_weights
        self.graph = graph
        self.adaptive_thresholds = adaptive_thresholds
        self.bm25_weights = bm25_weights
        self.rrf_k = rrf_k
        self.decay_days = decay_days
        self._raw_hits_lock = Lock()
        self._raw_hits: OrderedDict[tuple[str, str], int] = OrderedDict()
        self._recall_cache_lock = Lock()
        self._recall_cache: OrderedDict[tuple[Any, ...], tuple[list[dict[str, Any]], bool]] = OrderedDict()

    def recall(
        self,
        query: str | list[str],
        *,
        scope: Scope = "active",
        raw_fallback: bool | Literal["auto"] = "auto",
        limit: int = 5,
        budget: int = 2600,
        project: str | None = None,
        page_type: str | None = None,
        tags: tuple[str, ...] = (),
        path_prefix: str | None = None,
        deadline: float | None = None,
        cancel: Callable[[], bool] | None = None,
    ) -> dict[str, Any]:
        if ((not isinstance(raw_fallback, bool) and raw_fallback != "auto")
                or (raw_fallback is True and scope != "active")):
            return {"ok": False, "code": "validation_error"}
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
            queries = [query] if isinstance(query, str) else query
            queries = [Privacy.redact_for_index(value).text for value in queries]
            if not queries or len(queries) > 3 or any(
                not isinstance(value, str) or not value.strip() or len(value) > 8000 for value in queries
            ):
                raise EngineError("validation_error")
            used_scope: Scope = scope
            limit = max(1, min(50, limit))
            stage = "active_recall" if scope == "active" else "scoped_recall"
            hits, rejected = self._recall(scope, queries, limit, project, page_type, tags, path_prefix, check, sqlite_check)
            check()
            if (not hits and scope == "active" and raw_fallback in {True, "auto"}
                    and io_path(self.index.path("raw")).is_file()):
                stage = "raw_fallback"
                used_scope = "raw"
                hits, raw_rejected = self._recall("raw", queries, limit, project, page_type, tags, path_prefix, check, sqlite_check)
                hits = [dict(hit) for hit in hits]
                for hit in hits:
                    hit["tier"] = "raw_fallback"
                rejected = False if hits else rejected or raw_rejected
                check()
            output: list[dict[str, Any]] = []
            remaining = max(0, budget)
            for hit in hits:
                item = {key: value for key, value in hit.items() if key != "_seed_score"}
                item["scope"] = used_scope
                if used_scope == "raw" and not item.pop("distilled", 0):
                    key = (str(self.index.root), str(item.get("path", "")))
                    with self._raw_hits_lock:
                        count = self._raw_hits.pop(key, 0) + 1
                        self._raw_hits[key] = count
                        if len(self._raw_hits) > 4096:
                            self._raw_hits.popitem(last=False)
                    if count >= 2:
                        item["promote_hint"] = "PROMOTE_HINT: hit >=2x; distill key facts via wiki_upsert"
                        item["text"] = f"{item.get('text', '')}\n\n{item['promote_hint']}"
                projected = Privacy.project_public_result(item, vault_root=self.index.root)
                if not isinstance(projected, dict):
                    continue
                body = str(projected.pop("text", ""))
                hint = str(projected.get("promote_hint") or "")
                suffix = f"\n\n{hint}" if hint else ""
                if suffix and body.endswith(suffix):
                    body = body[:-len(suffix)]
                lo, hi = 0, len(body.encode())
                best: dict[str, Any] | None = None
                best_cost = 0
                while lo <= hi:
                    mid = (lo + hi) // 2
                    snippet = body.encode()[:mid].decode("utf-8", errors="ignore")
                    candidate = {**projected, "text": snippet + suffix}
                    candidate_cost = len(json.dumps(candidate, ensure_ascii=False).encode()) + 16
                    if candidate_cost <= remaining:
                        best, best_cost = candidate, candidate_cost
                        lo = mid + 1
                    else:
                        hi = mid - 1
                if best is None:
                    break
                output.append(best)
                remaining -= best_cost
            check()
            code = "low_confidence" if rejected and not hits else "no_match" if not hits else None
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
        self, scope: Scope, queries: list[str], limit: int, project: str | None, page_type: str | None,
        tags: tuple[str, ...], path_prefix: str | None,
        check: Callable[[], None], sqlite_check: Callable[[], int],
    ) -> tuple[list[dict[str, Any]], bool]:
        with self.index.snapshot(scope) as conn:
            conn.set_progress_handler(sqlite_check, 1000)
            fresh, fingerprint_value = self.index.freshness_fingerprint(
                scope, conn, check,
                freshness_mode="metadata_fast" if scope == "raw" and self.freshness_mode == "content_hash"
                else self.freshness_mode)
            if not fresh:
                raise EngineError("index_stale")
            check()
            data_version = int(conn.execute("PRAGMA data_version").fetchone()[0])
            cache_key = (scope, data_version, fingerprint_value, tuple(queries), project, page_type, tags,
                         path_prefix, limit, self.graph)
            with self._recall_cache_lock:
                cached = self._recall_cache.get(cache_key)
                if cached is not None:
                    self._recall_cache.move_to_end(cache_key)
                    return copy.deepcopy(cached)
            projection = self.index.projection(scope, conn)
            archive = scope == "archive"
            page_key = "p.archive_id" if archive else "''"
            fact_key = "f.archive_id" if archive else "''"
            filters, filter_params = install_page_filter(
                conn, scope, project=project, page_type=page_type, tags=tags, path_prefix=path_prefix)
            filters += " AND p.status NOT IN ('superseded','deprecated')"
            if scope == "active" and projection["superseded_page_ids"]:
                filters += """ AND p.page_path NOT IN (
                    SELECT target.page_path FROM graph_edges e
                    JOIN pages source ON source.page_path=e.page_path
                        AND source.status NOT IN ('superseded','deprecated')
                    JOIN pages target ON target.page_id=e.target OR target.page_path=e.target
                        OR instr(char(31)||e.paths||char(31),char(31)||target.page_path||char(31))>0
                    WHERE e.rel_type='supersedes')"""
            date = datetime.now(UTC).isoformat()
            distilled_column = "p.distilled" if scope == "raw" else "0"
            columns = (f"{page_key} AS archive_id,p.page_path AS path,p.page_id,p.title,p.content_hash,"
                       f"p.tier,p.status,p.updated_at AS updated,{distilled_column} AS distilled")
            for query in queries:
                flat = normalize(query)
                query_id = query.strip().upper()
                exact_keys = (query.casefold(), flat)
                archive_join = "p.archive_id" if scope == "archive" else "''"
                exact_page = conn.execute(
                    f"SELECT {columns},NULL AS short_id,coalesce(a.body,'') AS text,0 AS level FROM pages p "
                    f"LEFT JOIN passages a ON a.archive_id={archive_join} AND a.page_path=p.page_path AND a.ordinal=0 "
                    f"WHERE p.page_id=? {filters} LIMIT ?", (query_id, *filter_params, limit),
                ).fetchall()
                if exact_page:
                    result = (_prepare_hits(conn, list(map(dict, exact_page)), filters, filter_params, check, scope, projection), False)
                    return _cache_recall(self, cache_key, result)
                exact_fact = conn.execute(
                    f"""SELECT {columns},f.short_id,f.value AS text,0 AS level
                        FROM facts f JOIN pages p ON f.page_path=p.page_path AND {fact_key}={page_key}
                        WHERE f.status='active' AND (f.valid_until IS NULL OR f.valid_until>?)
                        AND (f.short_id=? OR f.fact_key IN (?,?) OR f.entity || ' ' || f.fact_key IN (?,?))
                        {filters} ORDER BY f.short_id LIMIT ?""",
                    (date, query_id, *exact_keys, *exact_keys, *filter_params, limit),
                ).fetchall()
                if exact_fact:
                    result = (_prepare_hits(conn, list(map(dict, exact_fact)), filters, filter_params, check, scope, projection), False)
                    return _cache_recall(self, cache_key, result)
                if flat in projection["aliases"]:
                    aliases = conn.execute(
                        f"""SELECT {columns},a.body AS text,0 AS level
                            FROM entity_aliases e JOIN pages p ON e.page_path=p.page_path AND e.archive_id={page_key}
                            JOIN passages a ON e.page_path=a.page_path AND a.archive_id=e.archive_id AND a.ordinal=0
                            WHERE e.alias_norm=? {filters}
                            ORDER BY CASE WHEN e.project=? THEN 0 ELSE 1 END,p.page_path LIMIT ?""",
                        (flat, *filter_params, (project or "").casefold(), limit),
                    ).fetchall()
                    if aliases:
                        hits = list(map(dict, aliases))
                        if self.graph and scope == "active":
                            hits = _expanded(conn, self.index.root, query, hits, limit, filters, filter_params, check, projection)
                        result = (_prepare_hits(conn, hits, filters, filter_params, check, scope, projection), False)
                        return _cache_recall(self, cache_key, result)
                for symbol in _code_symbols(query):
                    expression = _exact_code_expression(symbol)
                    if not expression:
                        continue
                    rows = conn.execute(
                        f"""SELECT {columns},a.heading,a.ordinal,a.body AS text,0 AS level
                            FROM passages_fts x JOIN passages a USING(archive_id,page_path,ordinal)
                            JOIN pages p ON a.page_path=p.page_path AND a.archive_id={page_key}
                            WHERE passages_fts MATCH ? {filters}
                            ORDER BY bm25(passages_fts,10.0,6.0,3.0,2.0),p.page_path,a.ordinal LIMIT ?""",
                        (expression, *filter_params, limit * 3),
                    )
                    pattern = re.compile(rf"(?<![A-Za-z0-9_]){re.escape(symbol)}(?![A-Za-z0-9_])", re.IGNORECASE)
                    exact_code = [dict(row) for row in rows if pattern.search(
                        f"{row['title']}\n{row['heading']}\n{row['text']}"
                    )]
                    if exact_code:
                        result = (_prepare_hits(conn, exact_code[:limit], filters, filter_params, check, scope, projection), False)
                        return _cache_recall(self, cache_key, result)

            fused: dict[tuple[str, str, int, str], float] = defaultdict(float)
            candidates: dict[tuple[str, str, int, str], dict[str, Any]] = {}
            rejected = False
            expand = self.graph and scope == "active"
            precise_sufficient = True
            bm25 = "bm25(passages_fts," + ",".join(str(value) for value in self.bm25_weights) + ")"
            for query in queries:
                query_tokens = content_tokens(query)
                terms = set(query_tokens)
                for token in tuple(terms):
                    if re.search(r"[-_./]", token):
                        terms.difference_update(part for part in re.split(r"[-_./]+", token) if len(part) > 1)
                if not terms:
                    continue
                query_precise_sufficient = False
                precise = qualified_code_fts_query(query) or fts_query(query)

                def expressions():
                    if precise:
                        yield precise
                    relaxed = relaxed_fts_query(query)
                    if relaxed and relaxed != precise:
                        yield relaxed

                per_query: dict[tuple[str, str, int, str], tuple[int, dict[str, Any]]] = {}
                threshold = self.adaptive_thresholds[0 if len(terms) <= 2 else 1 if len(terms) <= 5 else 2]
                minimum_matches = min(len(terms), 2 if len(terms) >= 3 else 1)
                for level, expression in enumerate(expressions(), 1):
                    check()
                    high_confidence: set[tuple[str, str]] = set()
                    rows = conn.execute(
                        f"""SELECT {columns},a.heading,a.ordinal,a.body AS text,? AS level,
                                   (SELECT group_concat(e.alias_norm,char(31)) FROM entity_aliases e
                                    WHERE e.archive_id={page_key} AND e.page_path=p.page_path) AS alias_norms,
                                   x.code_tokens AS code_terms,
                                   coalesce(x.entity_aliases,'') || ' ' || coalesce(x.title_desc_key,'') || ' ' ||
                                   coalesce(x.code_tokens,'') || ' ' || coalesce(x.cjk_tokens,'') AS indexed_terms,
                                   {bm25} AS bm25_score
                            FROM passages_fts x JOIN passages a USING(archive_id,page_path,ordinal)
                            JOIN pages p ON a.page_path=p.page_path AND a.archive_id={page_key}
                            WHERE passages_fts MATCH ? {filters}
                            ORDER BY {bm25},p.page_path,a.ordinal LIMIT ?""",
                        (level, expression, *filter_params, limit * 5),
                    )
                    fact_rows = conn.execute(
                        f"""SELECT {columns},f.short_id,f.entity,f.fact_key,f.evidence,f.value AS text,
                                   -1 AS ordinal,? AS level,bm25(facts_fts) AS bm25_score
                            FROM facts_fts JOIN facts f ON facts_fts.short_id=f.short_id
                                AND facts_fts.archive_id={fact_key}
                            JOIN pages p ON f.page_path=p.page_path AND {fact_key}={page_key}
                            WHERE facts_fts MATCH ? AND f.status='active'
                                AND (f.valid_until IS NULL OR f.valid_until>?) {filters}
                            ORDER BY bm25(facts_fts),p.page_path,f.short_id LIMIT ?""",
                        (level, expression, date, *filter_params, limit * 5),
                    )
                    for rank, row in enumerate(rows, 1):
                        hit = dict(row)
                        indexed = set(hit.pop("indexed_terms").split())
                        score = hit.pop("bm25_score")
                        coverage = len(terms & indexed) / len(terms)
                        anchor = _anchor_score(query, hit)
                        if ((len(terms & indexed) < minimum_matches or coverage < threshold) and not anchor) or score >= -1e-9:
                            rejected = True
                            continue
                        hit["_seed_score"] = coverage + anchor
                        if coverage >= 0.85:
                            high_confidence.add((str(hit["archive_id"]), str(hit["path"])))
                        key = (str(hit["archive_id"]), str(hit["path"]), int(hit["ordinal"]), "")
                        if key not in per_query or rank < per_query[key][0]:
                            per_query[key] = (rank, hit)
                    for rank, row in enumerate(fact_rows, 1):
                        hit = dict(row)
                        score = hit.pop("bm25_score")
                        fact_terms = set(content_tokens(" ".join(
                            (str(hit.get("entity") or ""), str(hit.get("fact_key") or ""), str(hit.get("text") or ""),
                             str(hit.get("evidence") or ""))
                        )))
                        coverage = len(terms & fact_terms) / len(terms)
                        if (len(terms & fact_terms) < minimum_matches or coverage < threshold) or score >= -1e-9:
                            rejected = True
                            continue
                        hit["_seed_score"] = coverage
                        if coverage >= 0.85:
                            high_confidence.add((str(hit["archive_id"]), str(hit["path"])))
                        key = (str(hit["archive_id"]), str(hit["path"]), -1, str(hit["short_id"]))
                        if key not in per_query or rank < per_query[key][0]:
                            per_query[key] = (rank, hit)
                    if scope == "active" and precise and level == 1 and len(high_confidence) >= limit:
                        query_precise_sufficient = True
                        break
                precise_sufficient = precise_sufficient and query_precise_sufficient
                for rank, (key, (_, hit)) in enumerate(sorted(per_query.items(), key=lambda item: item[1][0]), 1):
                    updated = hit.get("updated")
                    try:
                        age_days = max(0.0, (datetime.now(UTC) - datetime.fromisoformat(updated)).total_seconds() / 86400) if isinstance(updated, str) and updated else 0.0
                    except (TypeError, ValueError):
                        age_days = 0.0
                    decay = 1 / (1 + age_days / self.decay_days)
                    boost = 1.25 if hit.get("short_id") else 1.0
                    fused[key] += self.rrf_weights.fts * boost * decay / (self.rrf_k + rank)
                    candidates[key] = hit
            ordered = [candidates[key] for key in sorted(fused, key=lambda key: (-fused[key], key))[:limit]]
            relation_query = _RELATION_QUERY.search(" ".join(queries).casefold()) is not None
            has_hit_conflict = any(projection["contradicts"].get((str(hit.get("archive_id") or ""),
                                                                  str(hit.get("path") or "")))
                                   for hit in ordered)
            if ordered and expand and (not precise_sufficient or relation_query or has_hit_conflict):
                ordered = _expanded(conn, self.index.root, " ".join(queries), ordered, limit,
                                    filters, filter_params, check, projection)
            result = (_prepare_hits(conn, ordered, filters, filter_params, check, scope, projection), rejected and not ordered)
            return _cache_recall(self, cache_key, result)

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
            page = parse(data.decode(), strict_frontmatter=scope != "raw" and not relative.startswith("raw/"))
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


def _cache_recall(
    engine: SearchEngine, key: tuple[Any, ...], result: tuple[list[dict[str, Any]], bool],
) -> tuple[list[dict[str, Any]], bool]:
    with engine._recall_cache_lock:
        engine._recall_cache[key] = copy.deepcopy(result)
        engine._recall_cache.move_to_end(key)
        while len(engine._recall_cache) > 256:
            engine._recall_cache.popitem(last=False)
    return result


def _expanded(
    conn: sqlite3.Connection, root: Path, query: str, seeds: list[dict[str, Any]], limit: int,
    filters: str, filter_params: tuple[Any, ...], check: Callable[[], None], projection: dict[str, Any],
) -> list[dict[str, Any]]:
    return _promote_relation_title(
        query, seeds, _expand_graph(conn, root, seeds, limit, filters, filter_params, check, projection), limit)


def _anchor_score(query: str, hit: dict[str, Any]) -> float:
    """Allow complete entity aliases, strong code identifiers, or meaningful title phrases."""
    query_terms = content_tokens(query)
    aliases = str(hit.get("alias_norms") or "").split(chr(31))
    for alias in aliases:
        alias_terms = content_tokens(alias)
        if len(alias_terms) >= 2 and any(
            query_terms[index:index + len(alias_terms)] == alias_terms
            for index in range(len(query_terms) - len(alias_terms) + 1)
        ):
            return 1.0
    indexed_code = set(str(hit.get("code_terms") or "").split())
    for match in _CODE_SYMBOL.finditer(query):
        symbol = match.group()
        if (len(symbol) >= 10 and symbol.isalnum() and symbol.islower()
                and content_tokens(symbol) == [symbol.casefold()] and symbol.casefold() in indexed_code):
            return 1.0
        if not (_CAMEL_BOUNDARY.search(symbol) or re.search(r"[._/]", symbol) or symbol.count("-") >= 2):
            continue
        symbol_terms = set(code_tokens(symbol))
        if len(symbol_terms) >= 2 and symbol_terms <= indexed_code:
            return 1.0
    title = content_tokens(hit["title"])
    if len(title) >= 2 and any(query_terms[i:i + len(title)] == title for i in range(len(query_terms) - len(title) + 1)):
        return 1.0
    return 0.0


def _prepare_hits(
    conn: sqlite3.Connection, hits: list[dict[str, Any]], filters: str, filter_params: tuple[Any, ...],
    check: Callable[[], None], scope: Scope,
    projection: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    if not hits:
        return []
    if scope == "raw":
        for hit in hits:
            hit["tier"] = "raw"
            hit.pop("level", None)
            hit.pop("ordinal", None)
        return hits

    if projection is None:
        raise ValueError("projection required for active and archive hits")

    if not any(projection["contradicts"].get((str(hit.get("archive_id") or ""), str(hit.get("path") or "")))
               for hit in hits):
        ordered = [hit for _, hit in sorted(
            enumerate(hits), key=lambda item: (_tier_order(str(item[1].get("tier") or "fact")), item[0]))]
        for hit in ordered:
            hit.pop("level", None)
            hit.pop("ordinal", None)
            hit.pop("updated_at", None)
        return ordered

    archive_ids = sorted({str(hit.get("archive_id") or "") for hit in hits})
    archive_key = "p.archive_id" if scope == "archive" else "''"
    archive_filter = (
        "p.archive_id IN (" + ",".join("?" for _ in archive_ids) + ")"
        if scope == "archive" else "1")
    page_rows = {
        (str(row["archive_id"] or ""), row["path"]): dict(row)
        for row in conn.execute(
            f"""SELECT {archive_key} AS archive_id,p.page_path AS path,p.page_id,p.title,p.content_hash,p.tier,p.status,
                       a.body AS text FROM pages p JOIN passages a
                       ON a.archive_id={archive_key} AND a.page_path=p.page_path AND a.ordinal=0
                WHERE p.asset_kind<>'script' AND {archive_filter} {filters} ORDER BY p.page_path""",
            (*(archive_ids if scope == "archive" else ()), *filter_params),
        )
    }
    by_stem: dict[str, dict[str, list[str]]] = defaultdict(lambda: defaultdict(list))
    by_id: dict[tuple[str, str], str] = {}
    candidates: dict[str, list[QueryCandidate]] = defaultdict(list)
    for (archive_id, path), page in page_rows.items():
        check()
        by_stem[archive_id][Path(path).stem.casefold()].append(path)
        if page["page_id"]:
            by_id[(archive_id, page["page_id"])] = path
        candidates[archive_id].append(QueryCandidate(Path(path), path, page["title"], "", {"id": page["page_id"]}))
    by_rel = {archive_id: {candidate.rel: candidate for candidate in rows} for archive_id, rows in candidates.items()}
    conflicts: dict[tuple[str, str], set[str]] = defaultdict(set)
    for (archive_id, source), edges in projection["graph_edges"].items():
        if scope == "archive" and archive_id not in archive_ids:
            continue
        for _, target, paths, stem, relation in edges:
            if relation != "contradicts":
                continue
            check()
            target_path = by_id.get((archive_id, target), "")
            if not target_path:
                target_path = resolve_wikilink(
                    PageLink("contradicts", target, decode_paths(paths), stem),
                    by_rel.get(archive_id, {}), by_stem.get(archive_id, {}))
            source_key, target_key = (archive_id, source), (archive_id, target_path)
            if source_key in page_rows and target_key in page_rows and source != target_path:
                conflicts[source_key].add(target_path)
                conflicts[target_key].add(source)

    def identity(hit: dict[str, Any]) -> tuple[str, str, str, str]:
        return (str(hit.get("archive_id") or ""), str(hit.get("path") or ""),
                str(hit.get("short_id") or ""), str(hit.get("ordinal") or hit.get("level") or ""))

    original: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for hit in hits:
        original[(str(hit.get("archive_id") or ""), str(hit.get("path") or ""))].append(hit)
    grouped: list[tuple[int, list[dict[str, Any]]]] = []
    visited: set[tuple[str, str, str, str]] = set()
    for position, hit in enumerate(hits):
        check()
        hit_id = identity(hit)
        if hit_id in visited:
            continue
        archive_id, path = hit_id[:2]
        related = sorted(conflicts.get((archive_id, path), set()))
        members = [hit]
        visited.add(hit_id)
        member_paths = {path, *related}
        for target in related:
            related_hits = original.get((archive_id, target), [])
            for related_hit in related_hits:
                related_id = identity(related_hit)
                if related_id not in visited:
                    members.append(related_hit)
                    visited.add(related_id)
            if not related_hits:
                members.append(page_rows[(archive_id, target)])
        for member in members:
            member_archive = str(member.get("archive_id") or archive_id)
            member_path = str(member.get("path") or "")
            other_paths = sorted(conflicts.get((member_archive, member_path), set()) & member_paths)
            if other_paths:
                labels = [str(page_rows[(member_archive, item)].get("page_id") or item) for item in other_paths]
                member["conflicts_with"] = labels
                warning = f"[CONFLICT with {', '.join(labels)}]"
                member["text"] = f"{warning} {member.get('text') or ''}".rstrip()
        tier = min((_tier_order(str(member.get("tier") or "fact")) for member in members), default=2)
        grouped.append((tier * 1_000_000 + position, members))
    grouped.sort(key=lambda item: item[0])
    result = [member for _, group in grouped for member in group]
    for hit in result:
        hit.pop("level", None)
        hit.pop("ordinal", None)
        hit.pop("updated_at", None)
    return result

def _tier_order(tier: str) -> int:
    return {"model": 0, "observation": 1, "fact": 2, "raw": 3, "raw_fallback": 3}.get(tier, 2)


def _expand_graph(
    conn: sqlite3.Connection, root: Path, hits: list[dict[str, Any]], limit: int,
    filters: str, filter_params: tuple[Any, ...], check: Callable[[], None], projection: dict[str, Any],
) -> list[dict[str, Any]]:
    links: dict[str, list[PageLink]] = defaultdict(list)
    sources: dict[str, list[str]] = defaultdict(list)
    for (archive_id, path), edges in projection["graph_edges"].items():
        if archive_id:
            continue
        for kind, target, paths, stem, _ in edges:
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
                   p.tier,p.status,a.heading,a.ordinal,a.body AS text,2 AS level
            FROM pages p JOIN passages a ON a.archive_id='' AND a.page_path=p.page_path AND a.ordinal=0
            WHERE p.asset_kind<>'script' {filters} ORDER BY p.page_path""", filter_params
    ):
        check()
        item = dict(row)
        path = item["path"]
        metadata = {"id": item["page_id"], "type": item.pop("page_type"), "sources": sources.get(path, [])}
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

