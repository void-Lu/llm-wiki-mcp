"""Scope-aware Fact and passage recall with cooperative cancellation."""
from __future__ import annotations

import sqlite3
import json
import copy
import math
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
from common.conflict_groups import conflict_groups, conflict_marker_prefix
from common.privacy import Privacy, io_path
from engine.archive import read_bundle
from engine.files import EngineError, digest
from engine.index import RAW_TEXT, IndexStore, Scope, install_page_filter, is_shared_script
from engine.markdown import PAGE_ID, parse
from retrieval.graph_edges import SOURCE, PageLink, decode_paths
from retrieval.graph_retrieval import QueryCandidate, apply_graph_expansion, build_graph
from retrieval.lexical_analyzer import (
    code_tokens, content_tokens, extract_qualified_identifiers, fts_query, normalize,
    qualified_code_fts_query, relaxed_fts_query, tokens,
)
from runtime.runtime_config import RrfWeights

DEFAULT_ADAPTIVE_THRESHOLDS = (0.75, 0.50, 0.30)
DEFAULT_RAW_ADAPTIVE_THRESHOLDS = (0.95, 0.95, 0.80)
DEFAULT_BM25_WEIGHTS = (10.0, 6.0, 3.0, 2.0)
RAW_PROMOTION_HINT = "PROMOTE_HINT: hit >=2x; distill key facts via wiki_upsert"
_RELATION_QUERY = re.compile(
    r"\b(?:affect\w*|appl\w*|behind|caus\w*|connect\w*|consum\w*|constrain\w*|"
    r"depend\w*|deriv\w*|downstream|extend\w*|feed\w*|govern\w*|own\w*|rel\w*|upstream)\b|"
    r"配合|一起|合看|对照|关系|联合|结合|依赖|影响|差别"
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
    query = " OR ".join(f'code_tokens : "{phrase}"' for phrase in phrases if phrase)
    letters = [part for part in parts if part.isalpha()]
    digits = [part for part in parts if part.isdigit()]
    if letters and digits:
        query += " OR (" + " AND ".join((
            f'code_tokens : "{max(letters, key=len)}"',
            *(f'code_tokens : "{part}"' for part in digits),
        )) + ")"
    return query


def _structured_query_symbols(query: str) -> list[str]:
    return [
        match.group() for match in _CODE_SYMBOL.finditer(query)
        if _is_structured_identifier(match.group())
    ]


def _is_structured_identifier(symbol: str) -> bool:
    return bool(
        re.search(r"[._/]|\d", symbol) or symbol.count("-") >= 2
        or len(_CAMEL_BOUNDARY.findall(symbol)) >= 2
    )


def _is_structured_member(symbol: str) -> bool:
    segments = re.split(r"[./]", symbol)
    if len(segments) < 2:
        return False
    members = segments[1:]
    return any(
        _CAMEL_BOUNDARY.search(part) or "_" in part or re.search(r"\d", part)
        for part in members
    )


def _requires_exact_member_evidence(query: str) -> bool:
    return any(
        _is_structured_member(symbol) or _CAMEL_BOUNDARY.search(symbol) or "_" in symbol or re.search(r"\d", symbol)
        for symbol in _structured_query_symbols(query)
    )


def _has_exact_identifier_member_evidence(symbol: str, code_terms: str) -> bool:
    indexed = set(code_terms.split())
    if symbol.casefold() in indexed:
        return True
    segments = re.split(r"[./]", symbol)
    member = ".".join(segments[1:]) if len(segments) > 1 else ""
    return bool(member) and member.casefold() in indexed


def _is_navigation_page(page_type: object, path: object) -> bool:
    return page_type in {"index", "project_index"} or Path(str(path or "")).name.casefold() == "index.md"


def _qualified_query_parts(query: str) -> tuple[str, set[str], bool]:
    qualified = qualified_code_fts_query(query)
    remainder = query
    identifiers = extract_qualified_identifiers(query)
    for identifier in identifiers:
        remainder = re.sub(re.escape(identifier.raw_forms[0]), " ", remainder, count=1, flags=re.I)
    mixed = bool(qualified and len(content_tokens(remainder)) > 1 and any(
        "/" in identifier.raw_forms[0]
        or len(identifier.prefix_segments) == 1 and len(identifier.prefix_segments[0]) == 1
        for identifier in identifiers
    ))
    remainder_terms = set(content_tokens(remainder)) if mixed else set()
    if mixed:
        qualified = f"({qualified}) AND ({fts_query(remainder)})"
    return qualified, remainder_terms, mixed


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
        self.freshness_mode = "content_hash" if freshness_mode == "data_version" else freshness_mode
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
            for group in _hit_groups(hits):
                group_output: list[dict[str, Any]] = []
                group_cost = 0
                for hit in group:
                    item = {key: value for key, value in hit.items() if not key.startswith("_")}
                    item["scope"] = used_scope
                    if used_scope == "raw" and not item.pop("distilled", 0):
                        key = (str(self.index.root), str(item.get("path", "")))
                        with self._raw_hits_lock:
                            count = self._raw_hits.pop(key, 0) + 1
                            self._raw_hits[key] = count
                            if len(self._raw_hits) > 4096:
                                self._raw_hits.popitem(last=False)
                        if count >= 2:
                            item["promote_hint"] = RAW_PROMOTION_HINT
                            item["text"] = f"{item.get('text', '')}\n\n{item['promote_hint']}"
                    projected = Privacy.project_public_result(item, vault_root=self.index.root)
                    if not isinstance(projected, dict):
                        group_output = []
                        break
                    body = str(projected.pop("text", ""))
                    hint = str(projected.get("promote_hint") or "")
                    suffix = f"\n\n{hint}" if hint else ""
                    if suffix and body.endswith(suffix):
                        body = body[:-len(suffix)]
                    prefix = conflict_marker_prefix(body)
                    rest = body[len(prefix):]
                    lo, hi = 0, len(body.encode())
                    best: dict[str, Any] | None = None
                    best_cost = 0
                    while lo <= hi:
                        mid = (lo + hi) // 2
                        width = max(0, mid - len(prefix.encode()))
                        snippet = prefix + rest.encode()[:width].decode("utf-8", errors="ignore")
                        candidate = {**projected, "text": snippet + suffix}
                        candidate_cost = len(json.dumps(candidate, ensure_ascii=False).encode()) + 16
                        if candidate_cost <= remaining - group_cost:
                            best, best_cost = candidate, candidate_cost
                            lo = mid + 1
                        else:
                            hi = mid - 1
                    if best is None:
                        group_output = []
                        break
                    group_output.append(best)
                    group_cost += best_cost
                if not group_output:
                    continue
                output.extend(group_output)
                remaining -= group_cost
            check()
            code = ("content_budget_too_small" if hits and not output
                    else "low_confidence" if rejected and not output
                    else "no_match" if not output else None)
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
            if scope == "active" and projection["superseded_paths"]:
                hidden = sorted(projection["superseded_paths"])
                filters += " AND p.page_path NOT IN (" + ",".join("?" for _ in hidden) + ")"
                filter_params += tuple(hidden)
            date = datetime.now(UTC).isoformat()
            distilled_column = "p.distilled" if scope == "raw" else "0"
            columns = (f"{page_key} AS archive_id,p.page_path AS path,p.page_id,p.title,p.page_type AS _page_type,p.content_hash,"
                       f"p.tier,p.status,p.updated_at AS updated,{distilled_column} AS distilled")
            exact_hits: list[dict[str, Any]] = []
            contextual_code_queries: set[int] = set()
            for query_index, query in enumerate(queries):
                _, exact_remainder_terms, mixed_qualified = _qualified_query_parts(query)
                flat = normalize(query)
                query_id = query.strip().upper()
                requires_exact_member = _requires_exact_member_evidence(query)
                exact_keys = (query.casefold(), flat)
                archive_join = "p.archive_id" if scope == "archive" else "''"
                exact_page = conn.execute(
                    f"SELECT {columns},NULL AS short_id,coalesce(a.body,'') AS text,0 AS level FROM pages p "
                    f"LEFT JOIN passages a ON a.archive_id={archive_join} AND a.page_path=p.page_path AND a.ordinal=0 "
                    f"WHERE p.page_id=? {filters} LIMIT ?", (query_id, *filter_params, limit),
                ).fetchall()
                if exact_page:
                    hits = list(map(dict, exact_page))
                    for hit in hits:
                        hit["_graph_seed_score"] = 1.0
                    if len(queries) == 1:
                        result = (_prepare_hits(conn, hits, filters, filter_params, check, scope, projection), False)
                        return _cache_recall(self, cache_key, result)
                    exact_hits.extend({**hit, "_query_index": query_index} for hit in hits)
                exact_fact = conn.execute(
                    f"""SELECT {columns},f.short_id,f.value AS text,0 AS level
                        FROM facts f JOIN pages p ON f.page_path=p.page_path AND {fact_key}={page_key}
                        WHERE f.status='active' AND (f.valid_until IS NULL OR f.valid_until>?)
                        AND (f.short_id=? OR f.fact_key IN (?,?) OR f.entity || ' ' || f.fact_key IN (?,?))
                        {filters} ORDER BY f.short_id LIMIT ?""",
                    (date, query_id, *exact_keys, *exact_keys, *filter_params, limit),
                ).fetchall()
                if exact_fact:
                    hits = list(map(dict, exact_fact))
                    for hit in hits:
                        hit["_graph_seed_score"] = 1.0
                    if len(queries) == 1:
                        result = (_prepare_hits(conn, hits, filters, filter_params, check, scope, projection), False)
                        return _cache_recall(self, cache_key, result)
                    exact_hits.extend({**hit, "_query_index": query_index} for hit in hits)
                if flat in projection["aliases"] and not requires_exact_member:
                    aliases = conn.execute(
                        f"""SELECT {columns},coalesce(a.body,'') AS text,0 AS level
                            FROM entity_aliases e JOIN pages p ON e.page_path=p.page_path AND e.archive_id={page_key}
                            LEFT JOIN passages a ON e.page_path=a.page_path AND a.archive_id=e.archive_id AND a.ordinal=0
                            WHERE e.alias_norm=? {filters}
                            ORDER BY CASE WHEN e.project=? THEN 0 ELSE 1 END,p.page_path LIMIT ?""",
                        (flat, *filter_params, (project or "").casefold(), limit),
                    ).fetchall()
                    if aliases:
                        hits = list(map(dict, aliases))
                        for hit in hits:
                            hit["_graph_seed_score"] = 1.0
                        if self.graph and scope == "active":
                            seeds = hits
                            hits = _expanded(conn, self.index.root, query, seeds, limit, filters, filter_params, check, projection)
                            hits = _promote_relation_title(query, seeds, hits, limit)
                        if len(queries) == 1:
                            result = (_prepare_hits(conn, hits, filters, filter_params, check, scope, projection), False)
                            return _cache_recall(self, cache_key, result)
                        exact_hits.extend({**hit, "_query_index": query_index} for hit in hits)
                code_symbols = list(dict.fromkeys((
                    *_code_symbols(query),
                    *(symbol for symbol in _structured_query_symbols(query) if re.search(r"[._/-]|\d", symbol)),
                )))
                context_terms = set(content_tokens(query))
                for symbol in code_symbols:
                    context_terms.difference_update(content_tokens(symbol))
                contextual_code_query = bool(context_terms) and not requires_exact_member
                if contextual_code_query:
                    contextual_code_queries.add(query_index)
                for symbol in code_symbols:
                    if contextual_code_query or (requires_exact_member and context_terms):
                        continue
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
                    if mixed_qualified:
                        exact_code = [hit for hit in exact_code if exact_remainder_terms & set(content_tokens(
                            f"{hit['title']} {hit['heading']} {hit['text']}"
                        ))]
                    if exact_code:
                        title_terms = content_tokens(query)
                        exact_code.sort(key=lambda hit: (
                            requires_exact_member or not _has_title_phrase(
                                title_terms, content_tokens(str(hit.get("title") or "")),
                            ),
                            _structured_code_rank([symbol], hit),
                        ))
                        if len(queries) == 1 and not contextual_code_query:
                            result = (_prepare_hits(conn, exact_code[:limit], filters, filter_params, check, scope, projection), False)
                            return _cache_recall(self, cache_key, result)
                        if not contextual_code_query:
                            exact_hits.extend({**hit, "_query_index": query_index} for hit in exact_code[:limit])

            fused: dict[tuple[str, str, int, str], float] = defaultdict(float)
            candidates: dict[tuple[str, str, int, str], dict[str, Any]] = {}
            rejected = False
            expand = self.graph and scope == "active"
            precise_sufficient = True
            for position, hit in enumerate(exact_hits):
                key = (str(hit.get("archive_id") or ""), str(hit.get("path") or ""),
                       -1 if hit.get("short_id") else int(hit.get("ordinal", -2)),
                       str(hit.get("short_id") or ""))
                fused[key] += 1_000_000 - position
                existing = candidates.get(key)
                if existing is not None:
                    existing["_query_indices"].add(hit["_query_index"])
                    existing["_query_ranks"][hit["_query_index"]] = position + 1
                else:
                    hit["_query_indices"] = {hit["_query_index"]}
                    hit["_query_ranks"] = {hit["_query_index"]: position + 1}
                    candidates[key] = hit
            bm25 = "bm25(passages_fts," + ",".join(str(value) for value in self.bm25_weights) + ")"
            for query_index, query in enumerate(queries):
                query_tokens = content_tokens(query)
                terms = set(query_tokens)
                for token in tuple(terms):
                    if re.search(r"[-_./]", token):
                        terms.difference_update(part for part in re.split(r"[-_./]+", token) if len(part) > 1)
                if not terms:
                    continue
                term_df = projection["term_df"]
                if scope == "raw" and not projection["term_df_cached"]:
                    term_df = _query_term_df(conn, terms, check)
                query_precise_sufficient = False
                qualified, remainder_terms, mixed_qualified = _qualified_query_parts(query)
                structured_symbols = _structured_query_symbols(query)
                requires_exact_member = _requires_exact_member_evidence(query)
                oov_symbols = {
                    match.group().casefold() for match in _CODE_SYMBOL.finditer(query)
                    if _is_oov_identifier(match.group())
                }
                code_queries = [
                    expression for symbol in structured_symbols
                    if (expression := _exact_code_expression(symbol))
                ]
                precise = (qualified if mixed_qualified else
                           " OR ".join(filter(None, (qualified, *code_queries))) or fts_query(query))
                fact_expression = qualified or fts_query(query)

                def expressions():
                    if precise:
                        yield precise
                    relaxed = relaxed_fts_query(query)
                    if relaxed and relaxed != precise:
                        yield relaxed

                per_query: dict[tuple[str, str, int, str], tuple[int, dict[str, Any]]] = {}
                thresholds = DEFAULT_RAW_ADAPTIVE_THRESHOLDS if scope == "raw" else self.adaptive_thresholds
                threshold = thresholds[0 if len(terms) <= 2 else 1 if len(terms) <= 5 else 2]
                minimum_matches = min(len(terms), 2)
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
                        (level, fact_expression, date, *filter_params, limit * 5),
                    )
                    for rank, row in enumerate(rows, 1):
                        hit = dict(row)
                        indexed = set(hit.pop("indexed_terms").split())
                        score = hit.pop("bm25_score")
                        coverage = len(terms & indexed) / len(terms)
                        anchor = _anchor_score(query, hit, term_df, projection["page_count"])
                        code_terms = str(hit.get("code_terms") or "")
                        strict_code_terms = code_terms if requires_exact_member else None
                        strong_identifier_match = _has_strong_query_identifier_match(query, indexed, strict_code_terms)
                        if not anchor and strong_identifier_match:
                            anchor = 0.5
                        idf_coverage = _idf_coverage(terms, indexed, term_df, projection["page_count"])
                        if not _candidate_passes_gate(
                            query, terms, indexed, term_df, projection["page_count"], threshold, minimum_matches,
                            score, strict_code_terms, mixed_qualified, remainder_terms, oov_symbols,
                        ):
                            rejected = True
                            continue
                        hit["_seed_score"] = idf_coverage + anchor
                        hit["_graph_seed_score"] = min(1.0, idf_coverage + anchor)
                        hit["_title_query_coverage"] = _idf_coverage(
                            terms, set(content_tokens(str(hit.get("title") or ""))),
                            term_df, projection["page_count"],
                        )
                        hit["_query_index"] = query_index
                        if idf_coverage >= 0.85:
                            high_confidence.add((str(hit["archive_id"]), str(hit["path"])))
                        key = (str(hit["archive_id"]), str(hit["path"]), int(hit["ordinal"]), "")
                        if key not in per_query or rank < per_query[key][0]:
                            per_query[key] = (rank, hit)
                    for rank, row in enumerate(fact_rows, 1):
                        hit = dict(row)
                        score = hit.pop("bm25_score")
                        fact_code_terms = " ".join(code_tokens(" ".join(
                            str(hit.get(field) or "") for field in ("entity", "fact_key", "text", "evidence")
                        )))
                        fact_terms = set(content_tokens(" ".join(
                            (str(hit.get("entity") or ""), str(hit.get("fact_key") or ""), str(hit.get("text") or ""),
                             str(hit.get("evidence") or ""))
                        )))
                        coverage = len(terms & fact_terms) / len(terms)
                        fact_strict_code_terms = fact_code_terms if requires_exact_member else None
                        if not _candidate_passes_gate(
                            query, terms, fact_terms, term_df, projection["page_count"], threshold, minimum_matches,
                            score, fact_strict_code_terms, mixed_qualified, remainder_terms, oov_symbols,
                        ):
                            rejected = True
                            continue
                        hit["_seed_score"] = coverage
                        hit["_graph_seed_score"] = _idf_coverage(
                            terms, fact_terms, term_df, projection["page_count"],
                        )
                        hit["_query_index"] = query_index
                        if coverage >= 0.85:
                            high_confidence.add((str(hit["archive_id"]), str(hit["path"])))
                        key = (str(hit["archive_id"]), str(hit["path"]), -1, str(hit["short_id"]))
                        if key not in per_query or rank < per_query[key][0]:
                            per_query[key] = (rank, hit)
                    raw_precise_sufficient = (
                        scope == "raw" and not mixed_qualified
                    )
                    if (precise and level == 1 and len(high_confidence) >= limit
                            and (scope == "active" or raw_precise_sufficient)):
                        query_precise_sufficient = True
                        break
                precise_sufficient = precise_sufficient and query_precise_sufficient
                query_symbols = _structured_query_symbols(query)
                contextual_code_query = query_index in contextual_code_queries
                context_terms = set(query_tokens)
                for symbol in query_symbols:
                    context_terms.difference_update(content_tokens(symbol))
                contextual_rank_query = bool(context_terms)
                for rank, (key, (_, hit)) in enumerate(sorted(
                    per_query.items(),
                    key=lambda item: (
                        (False, (0, 0, "")) if contextual_rank_query or contextual_code_query
                        else _structured_code_rank(query_symbols, item[1][1]),
                        -item[1][1].get("_title_query_coverage", 0.0),
                        item[1][0],
                    ),
                ), 1):
                    hit.pop("_title_query_coverage", None)
                    updated = hit.get("updated")
                    try:
                        age_days = max(0.0, (datetime.now(UTC) - datetime.fromisoformat(updated)).total_seconds() / 86400) if isinstance(updated, str) and updated else 0.0
                    except (TypeError, ValueError):
                        age_days = 0.0
                    decay = 1 / (1 + age_days / self.decay_days)
                    boost = 1.25 if hit.get("short_id") else 1.0
                    fused[key] += self.rrf_weights.fts * boost * decay / (self.rrf_k + rank)
                    if key in candidates and "_query_indices" in candidates[key]:
                        hit["_query_indices"] = candidates[key]["_query_indices"] | {query_index}
                    else:
                        hit["_query_indices"] = {query_index}
                    query_ranks = dict(candidates.get(key, {}).get("_query_ranks", {}))
                    query_ranks[query_index] = rank
                    hit["_query_ranks"] = query_ranks
                    candidates[key] = hit
            if re.search(r"\b(?:index|overview)\b|目录|总览|索引|列表", " ".join(queries), re.I) is None:
                for key, hit in candidates.items():
                    if _is_navigation_page(hit.get("_page_type"), hit.get("path")):
                        fused[key] *= 0.65
            ranked = [candidates[key] for key in sorted(fused, key=lambda key: (-fused[key], key))]
            structured_symbols = [symbol for query in queries for symbol in _structured_query_symbols(query)]
            if structured_symbols and not (
                contextual_code_queries and not any(_requires_exact_member_evidence(query) for query in queries)
            ):
                ranked.sort(key=lambda hit: (
                    _structured_code_rank(structured_symbols, hit),
                    -fused[(str(hit.get("archive_id") or ""), str(hit.get("path") or ""),
                            -1 if hit.get("short_id") else int(hit.get("ordinal", -2)),
                            str(hit.get("short_id") or ""))],
                ))
            ordered = _deduplicate_hits(ranked, limit, len(queries))
            best_fusion = max(fused.values(), default=1.0)
            for hit in ordered:
                key = (str(hit.get("archive_id") or ""), str(hit.get("path") or ""),
                       -1 if hit.get("short_id") else int(hit.get("ordinal", -2)), str(hit.get("short_id") or ""))
                hit["_seed_score"] = fused.get(key, 0.0) / best_fusion
            relation_query = _RELATION_QUERY.search(" ".join(queries).casefold()) is not None
            has_hit_conflict = any(projection["contradicts"].get((str(hit.get("archive_id") or ""),
                                                                  str(hit.get("path") or "")))
                                   for hit in ordered)
            if relation_query and not expand and ordered:
                relation_terms = set(content_tokens(" ".join(
                    match.group() for match in _RELATION_QUERY.finditer(" ".join(queries).casefold())
                )))
                supported = [hit for hit in ordered if relation_terms & set(content_tokens(
                    f"{hit.get('title', '')} {hit.get('text', '')}"
                ))]
                rejected = rejected or len(supported) < len(ordered)
                ordered = supported
            expansion_seeds = [hit for hit in ordered if float(hit.get("_graph_seed_score", 0.0)) >= 0.85]
            exact_member_query = any(_requires_exact_member_evidence(query) for query in queries)
            if (expansion_seeds and expand and not exact_member_query
                    and (not precise_sufficient or relation_query or has_hit_conflict)):
                expanded = _expanded(conn, self.index.root, " ".join(queries), expansion_seeds, limit,
                                     filters, filter_params, check, projection)
                if structured_symbols:
                    expanded.sort(key=lambda hit: _structured_code_rank(structured_symbols, hit))
                ordered = _deduplicate_hits([*expanded, *ordered], limit, len(queries))
                ordered = _promote_relation_title(" ".join(queries), expansion_seeds, ordered, limit)
            result = (_prepare_hits(conn, ordered, filters, filter_params, check, scope, projection), rejected and not ordered)
            return _cache_recall(self, cache_key, result)

    def get(
        self,
        target: str,
        *,
        scope: Scope = "active",
        archive_id: str | None = None,
        content_hash: str | None = None,
    ) -> dict[str, Any]:
        if scope == "raw" and target.startswith("raw/") and Path(target).suffix.lower() not in RAW_TEXT:
            self.index._check_pending(scope)
            path = Privacy.path(self.index.root, target)
            if not path.is_file():
                raise EngineError("content_not_found")
            try:
                with io_path(path).open("rb") as stream:
                    before = fstat(stream.fileno())
                    digest_value = file_digest(stream, "sha256").hexdigest()
                    after = fstat(stream.fileno())
            except FileNotFoundError as exc:
                raise EngineError("content_not_found") from exc
            if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
                raise EngineError("content_hash_mismatch")
            if content_hash is not None and content_hash != digest_value:
                raise EngineError("content_hash_mismatch")
            self.index._check_pending(scope)
            return {"ok": True, "code": "content_binary_body_unsupported", "scope": scope,
                    "path": target, "content_hash": digest_value, "size_bytes": before.st_size}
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
            fact_id: str | None = None
            if not rows:
                fact_scope = "f.archive_id" if archive else "''"
                now = datetime.now(UTC)
                rows = conn.execute(
                    f"""SELECT p.*,{select} AS bundle,f.value AS fact_value,f.short_id AS fact_id
                        FROM facts f JOIN pages p ON f.page_path=p.page_path AND {fact_scope}={select}
                        WHERE f.short_id=? AND f.status='active' AND (f.valid_until IS NULL OR f.valid_until>?)
                        AND (? IS NULL OR {select}=?) LIMIT 2""",
                    (target, now.isoformat(), archive_id, archive_id),
                ).fetchall()
                if rows:
                    fact = rows[0]["fact_value"]
                    fact_id = rows[0]["fact_id"]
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
                file_path = Privacy.path(self.index.root, relative)
                try:
                    with io_path(file_path).open("rb") as stream:
                        before = fstat(stream.fileno())
                        data = stream.read()
                        after = io_path(file_path).lstat()
                except FileNotFoundError as exc:
                    raise EngineError("content_not_found") from exc
                Privacy.check_link(after)
                if (before.st_ino, before.st_mtime_ns, before.st_size) != (
                    after.st_ino, after.st_mtime_ns, after.st_size
                ):
                    raise EngineError("content_hash_mismatch")
            actual_hash = digest(data)
            fresh = actual_hash == row["content_hash"]
            if archive and not fresh:
                raise EngineError("content_hash_mismatch")
            if content_hash is not None and content_hash != actual_hash:
                raise EngineError("content_hash_mismatch")
            page_id = row["page_id"]
            if is_shared_script(relative):
                try:
                    body = data.decode()
                except UnicodeDecodeError as exc:
                    raise EngineError("content_read_failed") from exc
            else:
                try:
                    page = parse(
                        data.decode(),
                        strict_frontmatter=scope != "raw" and not relative.startswith("raw/"),
                    )
                except (UnicodeDecodeError, ValueError, yaml.YAMLError) as exc:
                    raise EngineError("content_read_failed") from exc
                if not archive and not fresh:
                    if scope == "active":
                        page_id = page.page_id
                        if fact_id is None and PAGE_ID.fullmatch(target) and page_id != target:
                            raise EngineError("content_not_found")
                    if fact_id is not None:
                        now = datetime.now(UTC)
                        live_fact = next(
                            (item for item in page.facts if item.short_id == target and item.visible(now)),
                            None,
                        )
                        if live_fact is None:
                            raise EngineError("content_not_found")
                        fact = live_fact.data["value"]
                body = fact if fact is not None else page.visible_body()
            result: dict[str, Any] = {
                "ok": True, "scope": scope, "path": relative, "page_id": page_id,
                "short_id": target if fact is not None else None, "archive_id": row["bundle"] or None,
                "text": Privacy.redact_for_index(body).text, "content_hash": actual_hash,
            }
            if result["text"] != body:
                result["redacted"] = True
            if not archive and not fresh:
                result["index_fresh"] = False
            return result


def _promote_relation_title(
    query: str, seeds: list[dict[str, Any]], hits: list[dict[str, Any]], limit: int,
) -> list[dict[str, Any]]:
    """Put the relation target ahead of an anchor whose title misses the question."""
    if not seeds or not hits or _RELATION_QUERY.search(query.casefold()) is None:
        return hits
    terms = {term for term in tokens(query) if len(term) > 1}

    def overlap(hit: dict[str, Any]) -> int:
        return len(terms & set(tokens(str(hit.get("title") or ""))))
    best: dict[str, Any] | None = None
    seed_overlap = overlap(seeds[0])
    best_key: tuple[int, str] | None = None
    for hit in hits:
        hit_overlap = overlap(hit)
        if hit["path"] == seeds[0]["path"] or hit_overlap <= seed_overlap:
            continue
        key = (-hit_overlap, hit["path"])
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
    return _expand_graph(conn, root, query, seeds, limit, filters, filter_params, check, projection)


def _idf(term: str, term_df: dict[str, int], page_count: int) -> float:
    return math.log((page_count + 1) / (term_df.get(term, 0) + 1)) + 1.0


def _has_inflectional_evidence(term: str, indexed: set[str]) -> bool:
    stems = {term}
    if len(term) > 4 and term.endswith("ies"):
        stems.add(term[:-3] + "y")
    for suffix in ("s", "es", "ed", "ing"):
        if len(term) > len(suffix) + 2 and term.endswith(suffix):
            stems.add(term[:-len(suffix)])
    return any(
        candidate in indexed
        or any(candidate + suffix in indexed for suffix in ("s", "es", "ed", "ing"))
        for candidate in stems
    )


def _query_term_df(conn: sqlite3.Connection, terms: set[str], check: Callable[[], None]) -> dict[str, int]:
    frequencies = {}
    for term in terms:
        check()
        expression = f'"{term.replace(chr(34), chr(34) * 2)}"'
        row = conn.execute(
            "SELECT count(DISTINCT page_path) FROM passages_fts WHERE passages_fts MATCH ?", (expression,),
        ).fetchone()
        frequencies[term] = int(row[0])
    return frequencies


def _idf_coverage(terms: set[str], matched: set[str], term_df: dict[str, int], page_count: int) -> float:
    evidence_terms = {term for term in terms if term_df.get(term, 0) > 0 or term in matched}
    total = sum(_idf(term, term_df, page_count) for term in evidence_terms)
    return sum(_idf(term, term_df, page_count) for term in evidence_terms & matched) / total if total else 0.0


def _candidate_passes_gate(
    query: str, terms: set[str], matched: set[str], term_df: dict[str, int], page_count: int,
    threshold: float, minimum_matches: int, score: float, code_terms: str | None,
    mixed_qualified: bool, remainder_terms: set[str], oov_symbols: set[str],
) -> bool:
    coverage = _idf_coverage(terms, matched, term_df, page_count)
    evidence_terms = {term for term in terms if term_df.get(term, 0) > 0 or term in matched}
    total_weight = sum(_idf(term, term_df, page_count) for term in evidence_terms)
    rare_terms = {
        term for term in evidence_terms if 0 < term_df.get(term, 0) <= max(3, page_count // 100)
    }
    rare_weight = sum(_idf(term, term_df, page_count) for term in rare_terms)
    matched_rare_weight = sum(_idf(term, term_df, page_count) for term in rare_terms if term in matched)
    rare_missing = bool(total_weight and rare_weight / total_weight >= 0.35
                        and matched_rare_weight < rare_weight * 0.55)
    structured_oov = any(
        term_df.get(symbol, 0) == 0 and not _has_structured_query_match(symbol, matched)
        for symbol in oov_symbols
    )
    unknown_latin = {
        term for term in terms
        if re.fullmatch(r"[a-z][a-z0-9]*", term)
        and term_df.get(term, 0) == 0
        and term not in matched
        and not _has_inflectional_evidence(term, matched)
    }
    oov = structured_oov or bool(unknown_latin) and len(terms & matched) < 3
    return (
        len(terms & matched) >= minimum_matches
        and coverage >= threshold
        and not oov
        and not rare_missing
        and _has_specific_query_match(query, matched, term_df, page_count, code_terms)
        and (not mixed_qualified or bool(remainder_terms & matched)
             and _has_structured_query_match(query, matched))
        and score < -1e-9
    )


def _identifier_parts(symbol: str) -> set[str]:
    parts: set[str] = set()
    for segment in re.split(r"[._/-]+", symbol):
        atoms = re.findall(r"[A-Z]?[a-z]+|[A-Z]+(?=[A-Z][a-z]|\d|$)|\d+", segment)
        if len(atoms) > 1 and len(atoms[0]) == 1 and atoms[0].isupper():
            atoms[1] = atoms[0] + atoms[1]
            atoms.pop(0)
        parts.update(atom.casefold() for atom in atoms if len(atom) > 1 or atom.isdigit())
    return parts


def _is_oov_identifier(symbol: str) -> bool:
    return _is_structured_identifier(symbol)


def _has_specific_query_match(
    query: str, indexed: set[str], term_df: dict[str, int], page_count: int, code_terms: str | None = None,
) -> bool:
    del term_df, page_count
    symbols = _structured_query_symbols(query)
    if not symbols:
        return True
    if code_terms is not None:
        return all(_has_exact_identifier_member_evidence(symbol, code_terms) for symbol in symbols)
    return all(_has_structured_query_match(symbol, indexed) for symbol in symbols)


def _has_structured_query_match(query: str, indexed: set[str]) -> bool:
    symbols = _structured_query_symbols(query)
    for symbol in symbols:
        if symbol.casefold() in indexed:
            return True
        if re.search(r"[._/-]|\d", symbol):
            parts = _identifier_parts(symbol)
            if parts and parts <= indexed:
                return True
    return False


def _has_strong_query_identifier_match(query: str, indexed: set[str], code_terms: str | None = None) -> bool:
    symbols = _structured_query_symbols(query)
    return bool(symbols) and _has_specific_query_match(query, indexed, {}, 0, code_terms)


def _structured_code_rank(symbols: list[str], hit: dict[str, Any]) -> tuple[bool, tuple[int, int, str]]:
    code_terms = str(hit.get("code_terms") or "")
    indexed_code = set(code_terms.split())
    ranks = []
    for symbol in symbols:
        rank = _exact_code_rank(symbol, hit)
        if rank[0] == 0:
            identifier_match = (_has_exact_identifier_member_evidence(symbol, code_terms)
                                if _is_structured_member(symbol)
                                else _has_structured_query_match(symbol, indexed_code))
            if identifier_match:
                rank = (-1, rank[1], rank[2])
        ranks.append(rank)
    best = min(ranks, default=(0, 0, ""))
    return (False, best) if best[0] < 0 else (True, (0, 0, ""))


def _deduplicate_hits(hits: list[dict[str, Any]], limit: int, query_count: int) -> list[dict[str, Any]]:
    unique: list[dict[str, Any]] = []
    positions: dict[tuple[str, str, str], int] = {}
    for hit in hits:
        identity = (str(hit.get("archive_id") or ""), str(hit.get("path") or ""),
                    str(hit.get("short_id") or ""))
        position = positions.get(identity)
        if position is None:
            positions[identity] = len(unique)
            unique.append(hit)
        else:
            previous = unique[position]
            previous_indices = set(previous.get("_query_indices", ()))
            current_indices = set(hit.get("_query_indices", ()))
            if previous.get("_query_index") is not None:
                previous_indices.add(previous["_query_index"])
            if hit.get("_query_index") is not None:
                current_indices.add(hit["_query_index"])
            if current_indices - previous_indices:
                previous["_query_indices"] = previous_indices | current_indices
            ranks = dict(previous.get("_query_ranks", {}))
            for query_index, rank in hit.get("_query_ranks", {}).items():
                ranks[query_index] = min(rank, ranks.get(query_index, rank))
            if ranks:
                previous["_query_ranks"] = ranks
    selected: list[dict[str, Any]] = []
    selected_ids: set[tuple[str, str, str]] = set()
    for query_index in range(query_count):
        candidates = []
        for position, hit in enumerate(unique):
            identity = (str(hit.get("archive_id") or ""), str(hit.get("path") or ""),
                        str(hit.get("short_id") or ""))
            if (identity not in selected_ids
                    and query_index in hit.get("_query_indices", {hit.get("_query_index")})):
                candidates.append((hit.get("_query_ranks", {}).get(query_index, math.inf), position, hit))
        if candidates:
            _, _, hit = min(candidates, key=lambda item: (item[0], item[1]))
            identity = (str(hit.get("archive_id") or ""), str(hit.get("path") or ""),
                        str(hit.get("short_id") or ""))
            selected.append(hit)
            selected_ids.add(identity)
    return (selected + [hit for hit in unique if (
        str(hit.get("archive_id") or ""), str(hit.get("path") or ""), str(hit.get("short_id") or "")
    ) not in selected_ids])[:limit]


def _exact_code_rank(symbol: str, hit: dict[str, Any]) -> tuple[int, int, str]:
    norm = symbol.casefold()
    stem = Path(str(hit.get("path") or "")).stem.casefold()
    path_exact = stem == norm or stem.replace("-", "/").replace("_", "/") == norm
    title_match = norm in code_tokens(str(hit.get("title") or ""))
    module = symbol.split(".", 1)[0].casefold() if "." in symbol else ""
    namespace_title_match = bool(module) and any(
        "/" in match.group() and match.group().rsplit("/", 1)[-1].casefold() == module
        for match in _CODE_SYMBOL.finditer(str(hit.get("title") or ""))
    )
    authoritative = max(int(path_exact) * 2 + int(title_match), 3 if namespace_title_match else 0)
    example = int(any(part in str(hit.get("path") or "").casefold().split("/")
                      for part in ("examples", "samples")))
    return -authoritative, example, str(hit.get("path") or "")


def _hit_groups(hits: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    return [[hits[index] for index in group] for group in conflict_groups(hits)]


def _anchor_score(query: str, hit: dict[str, Any], term_df: dict[str, int], page_count: int) -> float:
    """Score only complete aliases, title phrases, and corpus-rare code symbols."""
    query_terms = content_tokens(query)
    aliases = str(hit.get("alias_norms") or "").split(chr(31))
    for alias in aliases:
        alias_terms = content_tokens(alias)
        if len(alias_terms) >= 2 and any(
            query_terms[index:index + len(alias_terms)] == alias_terms
            for index in range(len(query_terms) - len(alias_terms) + 1)
        ):
            return 1.0
    code_terms = str(hit.get("code_terms") or "")
    indexed_code = set(code_terms.split())
    for match in _CODE_SYMBOL.finditer(query):
        symbol = match.group()
        if _is_structured_member(symbol):
            member = ".".join(re.split(r"[./]", symbol)[1:]) if re.search(r"[./]", symbol) else symbol
            frequency_term = symbol.casefold() if term_df.get(symbol.casefold(), 0) else member.casefold()
            if (_has_exact_identifier_member_evidence(symbol, code_terms)
                    and 0 < term_df.get(frequency_term, 0) / max(1, page_count) <= 0.12):
                return 0.5
            continue
        identifier_like = bool(
            _is_structured_identifier(symbol)
        )
        if (identifier_like and symbol.casefold() in indexed_code
                and 0 < term_df.get(symbol.casefold(), 0) / max(1, page_count) <= 0.12):
            return 0.5
        if not (_CAMEL_BOUNDARY.search(symbol) or re.search(r"[._/]", symbol) or symbol.count("-") >= 2):
            continue
        symbol_terms = set()
        for segment in re.split(r"[._/-]+", symbol):
            segment_tokens = code_tokens(segment)
            symbol_terms.update(segment_tokens[1:] if len(segment_tokens) > 1 else segment_tokens)
        known_terms = {term for term in symbol_terms if term_df.get(term, 0) > 0}
        if (symbol_terms and symbol_terms <= indexed_code and known_terms
                and all(term_df[term] / max(1, page_count) <= 0.12 for term in known_terms)):
            return 0.5
    title = content_tokens(hit["title"])
    if _has_title_phrase(query_terms, title):
        phrase_terms = set(query_terms) & set(title)
        body_terms = set(content_tokens(str(hit.get("text") or "")))
        if (set(query_terms) - phrase_terms) & body_terms:
            return 0.5
    return 0.0


def _has_title_phrase(query_terms: list[str], title_terms: list[str]) -> bool:
    return len(title_terms) >= 2 and any(
        query_terms[index:index + 2] == title_terms[position:position + 2]
        for index in range(len(query_terms) - 1)
        for position in range(len(title_terms) - 1)
    )


def _prepare_hits(
    conn: sqlite3.Connection, hits: list[dict[str, Any]], filters: str, filter_params: tuple[Any, ...],
    check: Callable[[], None], scope: Scope,
    projection: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    if not hits:
        return []
    for hit in hits:
        for field in ("alias_norms", "code_terms", "indexed_terms", "bm25_score"):
            hit.pop(field, None)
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
                       coalesce(a.body,'') AS text FROM pages p LEFT JOIN passages a
                       ON a.archive_id={archive_key} AND a.page_path=p.page_path AND a.ordinal=0
                WHERE p.asset_kind<>'script' AND {archive_filter} {filters} ORDER BY p.page_path""",
            (*(archive_ids if scope == "archive" else ()), *filter_params),
        )
    }
    conflicts: dict[tuple[str, str], set[str]] = defaultdict(set)
    for (archive_id, source), targets in projection["contradicts"].items():
        if (scope != "archive" or archive_id in archive_ids) and (archive_id, source) in page_rows:
            for target in targets:
                check()
                if (archive_id, target) in page_rows and source != target:
                    conflicts[(archive_id, source)].add(target)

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
    conn: sqlite3.Connection, root: Path, query: str, hits: list[dict[str, Any]], limit: int,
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
                   p.tier,p.status,coalesce(a.heading,'') AS heading,a.ordinal,coalesce(a.body,'') AS text,2 AS level
            FROM pages p LEFT JOIN passages a ON a.archive_id='' AND a.page_path=p.page_path AND a.ordinal=0
            WHERE p.asset_kind<>'script' {filters} ORDER BY p.page_path""", filter_params
    ):
        check()
        item = dict(row)
        path = item["path"]
        metadata = {"id": item["page_id"], "type": item.pop("page_type"), "sources": sources.get(path, [])}
        by_path[path] = item
        candidates.append(QueryCandidate(root / path, path, item["title"], item["text"], metadata))
        links.setdefault(path, [])
    seeds = {hit["path"]: hit for hit in hits}
    scored = {}
    for candidate in candidates:
        if candidate.rel in seeds:
            seed = seeds[candidate.rel]
            candidate.fusion_score = seed.get("_seed_score", 1.0)
            scored[candidate.rel] = candidate
    graph = build_graph(root, candidates, edges=links, connect_sources=True)
    query_terms = set(content_tokens(query))
    seed_terms = set().union(*(
        query_terms & set(content_tokens(f"{hit.get('title', '')} {hit.get('text', '')}")) for hit in hits
    )) if hits else set()
    seed_score = max((float(hit.get("_seed_score", 0.0)) for hit in hits), default=0.0)
    direct_neighbors = set().union(*(graph.adjacent(path) for path in seeds)) if seeds else set()
    for candidate in candidates:
        if candidate.rel in direct_neighbors and candidate.rel not in seeds:
            extra_terms = (query_terms & set(content_tokens(f"{candidate.title} {candidate.body}"))) - seed_terms
            if extra_terms:
                candidate.keyword_score = seed_score * min(0.3, 0.15 * len(extra_terms))
    check()
    apply_graph_expansion(scored, candidates, graph, max_graph_hops=2, collect_reasons=False)
    check()
    directory_query = re.search(r"\b(?:index|overview)\b|目录|总览|索引|列表", query, re.I) is not None
    ordered = sorted(scored.values(), key=lambda candidate: (
        -candidate.total_score * (0.65 if not directory_query and _is_navigation_page(
            candidate.frontmatter.get("type"), candidate.rel,
        ) else 1.0),
        candidate.rel,
    ))
    return [seeds.get(candidate.rel, by_path[candidate.rel]) for candidate in ordered[:limit]]
