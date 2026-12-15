"""Comparable, read-only stdio runs against prebuilt corpus copies."""
from __future__ import annotations

import argparse
import gc
import hashlib
import itertools
import json
import os
import re
import sys
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from dataclasses import asdict
from pathlib import Path
from statistics import mean
from tempfile import TemporaryDirectory
from time import perf_counter
from typing import Any
from types import SimpleNamespace

import anyio
from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client
from mcp.types import CallToolResult, TextContent

from app.server import DEFAULT_LIMIT
from common.privacy import Privacy
from engine.files import EngineError, scan
from engine.index import Scope
from engine.markdown import parse
from engine.search import DEFAULT_ADAPTIVE_THRESHOLDS, DEFAULT_BM25_WEIGHTS, SearchEngine
from retrieval.graph_edges import extract_page_links, resolve_wikilink
from retrieval.metadata_filters import page_matches_filters
from retrieval.retrieval_eval_dataset import (
    RetrievalEvalCase, RetrievalEvalDataset, load_retrieval_dataset, normalize_evaluation_filter_contract,
)
from retrieval.retrieval_eval_report import calculate_ranking_metrics, percentile_95
from runtime.runtime_config import write_global_config

K_VALUES = (1, 3, 5, 10)
MEASUREMENTS = {
    "cold-first-pass": "stdio-sequential-cold-first-pass-v1",
    "stdio-warm-steady-state": "stdio-warm-steady-state-v1",
}
BUDGET_UNIT = "serialized_call_result_utf8_bytes"
EVAL_RECALL_COMPACT_BUDGET = 1800
EVAL_RECALL_JSON_BUDGET = 2600
CANDIDATE_SRC = Path(__file__).resolve().parents[1]


def _compact(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def _sha(value: object) -> str:
    return hashlib.sha256(_compact(value).encode()).hexdigest()


def _corpus(root: Path) -> dict[str, str]:
    return {
        file.relative_to(root).as_posix(): hashlib.sha256(file.read_bytes()).hexdigest()
        for directory in ("wiki", "raw", "archives") for file in scan(root, directory, "*")
    }


def _tree(root: Path) -> dict[str, tuple[int, str]]:
    return {
        file.relative_to(root).as_posix(): (file.stat().st_mtime_ns, hashlib.sha256(file.read_bytes()).hexdigest())
        for file in scan(root, ".", "*") if not file.name.endswith("-shm")
        and not (file.name.endswith("-wal") and file.stat().st_size == 0)
    }


def _tokens(text: str) -> dict[str, int | str]:
    counts: dict[str, int | str] = {"chars": len(text), "utf8_bytes": len(text.encode())}
    try:
        import tiktoken  # type: ignore[import-not-found]
    except ImportError:
        counts["cl100k_base"] = "unavailable"
    else:
        counts["cl100k_base"] = len(tiktoken.get_encoding("cl100k_base").encode_ordinary(text))
    return counts


@asynccontextmanager
async def stdio_session(
    root: Path, src: Path = CANDIDATE_SRC, *, graph: bool = True, legacy: bool = False,
) -> AsyncIterator[tuple[ClientSession, dict[str, Any]]]:
    with TemporaryDirectory(prefix="wiki-eval-config-") as config:
        write_global_config(Path(config) / "config.yaml", vault_name="fixture", vault_root=root,
                            retrieval=None if legacy else {"graph_expansion": graph},
                            telemetry={"enabled": False})
        params = StdioServerParameters(
            command=sys.executable, args=["-m", "app.cli", "server"],
            env={**os.environ, "PYTHONPATH": str(src), "LLM_WIKI_CONFIG_DIR": config,
                 "LLM_WIKI_DEFAULT_VAULT_ROOT": str(root),
                 **({"LLM_WIKI_VAULT_ROOT": str(root)} if legacy else {})},
            cwd=src.parent,
        )
        try:
            async with stdio_client(params) as (reader, writer), ClientSession(reader, writer) as session:
                initialized = await session.initialize()
                tools = await session.list_tools()
                init = initialized.model_dump(mode="json", by_alias=True, exclude_none=True)
                tool_list = tools.model_dump(mode="json", by_alias=True, exclude_none=True)
                yield session, {
                    "tool_count": len(tools.tools), "server": init["serverInfo"],
                    "tools_list": _tokens(_compact(tool_list)),
                    "initialize": _tokens(_compact(init)),
                    "instructions": _tokens(initialized.instructions or ""),
                    "combined": _tokens(_compact(tool_list) + _compact(init)),
                    "stage0_format": _tokens(
                        json.dumps([tool.model_dump(mode="json", exclude_none=True) for tool in tools.tools],
                                   ensure_ascii=False, separators=(",", ":")) + (initialized.instructions or "")
                    ),
                }
        finally:
            if os.name == "nt":
                # Drain Windows Proactor pipe transport callbacks before event-loop teardown.
                await anyio.sleep(0.05)
                gc.collect()


async def _call(session: ClientSession, tool: str, args: dict[str, Any]) -> tuple[CallToolResult, float]:
    started = perf_counter()
    result = await session.call_tool(tool, args, read_timeout_seconds=45)
    if not isinstance(result, CallToolResult):
        raise EngineError("unexpected_tool_response")
    return result, (perf_counter() - started) * 1000


def _arguments(
    case: RetrievalEvalCase, legacy: bool, compact: bool, *, raw_fallback: bool = False,
) -> tuple[str, dict[str, Any]]:
    filters = dict(normalize_evaluation_filter_contract(case.filters).query)
    project = filters.pop("project", None)
    query = list(case.query) if isinstance(case.query, tuple) else case.query
    if legacy:
        question = " ".join(query) if isinstance(query, list) else query
        return "wiki_query", {"question": question, "scope": case.scope, "top_k": DEFAULT_LIMIT,
                              "filters": filters, **({"project": project} if project else {})}
    scope = case.scope if case.scope in {"raw", "archive"} else "active"
    return "wiki_recall", {"query": query, "scope": scope, "limit": DEFAULT_LIMIT,
                           "raw_fallback": raw_fallback and scope == "active",
                           **({} if compact else {"budget": EVAL_RECALL_JSON_BUDGET, "format": "json"}), **filters,
                           **({"project": project} if project else {})}


def _compact_entries(response: CallToolResult) -> list[dict[str, Any]]:
    if len(response.content) != 1 or not isinstance(response.content[0], TextContent):
        raise EngineError("unexpected_tool_response")
    text = response.content[0].text
    if text == "STATUS: NO_MEMORY_FOUND":
        return []
    header, _, body = text.partition("\n")
    count = re.fullmatch(r"STATUS: OK \((\d+) hits, (\d+)B\)", header)
    if not count or len(body.encode()) != int(count[2]):
        raise EngineError("unexpected_tool_response")
    # Fact rows expose a short ID instead of a path. Snippets can span several lines.
    matches = list(re.finditer(
        r"^(?:\[(?P<fact>M-\d+)(?:\|[^\]\n]*)?\] |"
        r"(?:\[[^\]\n]*\] )?(?P<path>(?:wiki|raw)/[^\n]+?): )", body, re.MULTILINE,
    ))
    if not matches or len(matches) != int(count[1]):
        raise EngineError("unexpected_tool_response")
    entries = []
    for index, match in enumerate(matches):
        end = matches[index + 1].start() if index + 1 < len(matches) else len(body)
        entries.append({
            "target": match["fact"] or match["path"],
            "conflict_marker": bool(re.search(r"^\[CONFLICT(?:\s|:)", body[match.end():end], re.MULTILINE)),
        })
    return entries


def _compact_targets(response: CallToolResult) -> list[str]:
    return [entry["target"] for entry in _compact_entries(response)]


def _raw_promotion_transition(
    before_paths: list[str], after_paths: list[str], before_scope: str, after_scope: str,
    before_hint: bool, after_hint: bool,
) -> bool:
    return (
        before_scope == after_scope == "raw" and not before_hint and after_hint
        and (before_paths[:len(after_paths)] == after_paths or after_paths[:len(before_paths)] == before_paths)
    )


def _json_conflict_markers(response: CallToolResult, hits: Sequence[dict[str, Any]]) -> list[bool]:
    try:
        rendered = json.loads(response.content[0].text) if len(response.content) == 1 and isinstance(
            response.content[0], TextContent,
        ) else {}
    except json.JSONDecodeError:
        rendered = {}
    rendered_hits = rendered.get("hits", []) if isinstance(rendered, dict) else []
    text_by_path = {
        str(hit.get("path")): str(hit.get("text") or "") for hit in rendered_hits
        if isinstance(hit, dict) and hit.get("path")
    } if isinstance(rendered_hits, list) else {}
    return [
        bool(hit.get("conflicts_with") and "[CONFLICT" in text_by_path.get(str(hit.get("path")), ""))
        for hit in hits
    ]


def _superseded_paths(root: Path) -> set[str]:
    pages = {
        file.relative_to(root).as_posix(): parse(file.read_text(encoding="utf-8"))
        for file in scan(root, "wiki", "*.md")
    }
    candidates = {
        path: SimpleNamespace(rel=path, frontmatter={"id": page.page_id}) for path, page in pages.items()
    }
    stems: dict[str, list[str]] = {}
    for path in pages:
        stems.setdefault(Path(path).stem.casefold(), []).append(path)
    superseded = {
        path for path, page in pages.items()
        if str(page.metadata.get("status") or "").casefold() in {"superseded", "deprecated"}
        or str(page.metadata.get("superseded_by") or "").strip()
    }
    supersedes: dict[str, set[str]] = {}
    seeds: set[str] = set()
    for path, page in pages.items():
        for edge in extract_page_links(path, page.body, page.metadata, root=root):
            if edge.kind != "supersedes":
                continue
            target = resolve_wikilink(edge, candidates, stems)
            if target and target != path:
                supersedes.setdefault(path, set()).add(target)
                if str(page.metadata.get("status") or "").casefold() not in {"superseded", "deprecated"}:
                    superseded.add(target)
                    seeds.add(target)
    pending = list(seeds)
    while pending:
        current = pending.pop()
        for older in supersedes.get(current, ()):
            if older not in superseded:
                superseded.add(older)
                pending.append(older)
    return superseded


async def _compact_hit(session: ClientSession, target: str, scope: str, corpus: dict[str, str]) -> dict[str, Any]:
    response, _ = await _call(session, "wiki_get", {"target": target, "scope": scope})
    exact = response.structured_content or {}
    path = exact.get("path")
    # Compact exposes no content hash. Verify the visible locator against the frozen corpus.
    locator = exact.get("short_id") if target.startswith("M-") else path
    if (response.is_error or not path or locator != target or not exact.get("content_hash")
            or scope != "archive" and exact["content_hash"] != corpus.get(path)):
        raise EngineError("unexpected_tool_response")
    return {
        "path": path, "scope": scope, "archive_id": exact.get("archive_id"),
        "page_id": exact.get("page_id"), "short_id": exact.get("short_id"),
    }


def _filters_ok(root: Path, case: RetrievalEvalCase, hits: Sequence[dict[str, Any]]) -> bool:
    matcher = normalize_evaluation_filter_contract(case.filters).matcher
    for hit in hits:
        path = hit["path"]
        scope = case.scope
        if scope == "archive":
            if hit.get("scope", hit.get("corpus")) != "archive":
                return False
            if not matcher:
                continue
            from engine.archive import bundles

            candidates = [bundle.members[path] for _, bundle in bundles(root)
                          if path in bundle.members and (not hit.get("archive_id")
                          or hit["archive_id"] == bundle.manifest.archive_id)]
            if len(candidates) != 1:
                return False
            content = candidates[0]
        else:
            expected = "raw/" if scope == "raw" else "wiki/"
            if not path.startswith(expected):
                return False
            content = Privacy.path(root, path).read_bytes()
        if not page_matches_filters(
            parse(content.decode()).metadata, hit.get("source_kind") or ("wiki" if scope != "raw" else "raw"),
            page_path=path, project=matcher.get("project"), page_type=matcher.get("type"),
            tags=tuple(matcher.get("tags", ())), path_prefix=matcher.get("path_prefix"),
        ):
            return False
    return True


def _mean(items: Sequence[float | int | None]) -> float | None:
    values = [value for value in items if value is not None]
    return mean(values) if values else None


def _forbidden_hits(case: RetrievalEvalCase, hits: Sequence[dict[str, Any]]) -> list[str]:
    identifiers = {
        str(value).upper() for hit in hits for value in (hit.get("page_id"), hit.get("short_id")) if value
    }
    paths = {str(hit["path"]) for hit in hits if hit.get("path")}
    return [item for item in case.forbidden if (
        item.upper() in identifiers if re.fullmatch(r"[PM]-[0-9]+", item, re.IGNORECASE) else item in paths
    )]


def _stats(rows: list[dict[str, Any]]) -> dict[str, Any]:
    answered = [row for row in rows if row["answerable"]]
    negatives = [row for row in rows if not row["answerable"]]
    samples = [elapsed for row in rows for elapsed in row["latency_ms"]]
    return {
        "cases": len(rows), "sample_count": len(samples), "answerable": len(answered), "negatives": len(negatives),
        "p95_ms": percentile_95(samples), "first_pass_p95_ms": percentile_95([row["latency_ms"][0] for row in rows]),
        "warm_p95_ms": percentile_95([elapsed for row in rows for elapsed in row["latency_ms"][1:]]),
        "ranking": {
            str(k): {metric: _mean([row["ranking"][str(k)][metric] for row in answered])
                     for metric in ("recall", "mrr", "ndcg")}
            for k in K_VALUES
        },
        "filter_accuracy": _mean([row["filters_ok"] for row in rows]),
        "false_positive_rate": _mean([bool(row["ranked_paths"]) for row in negatives]),
        "superseded_false_recall_rate": (
            sum(row["superseded_hits"] for row in rows) / sum(row["retrieved_count"] for row in rows)
            if sum(row["retrieved_count"] for row in rows) else 0.0
        ),
        "forbidden_false_recall_rate": (
            sum(len(row["forbidden_hits"]) for row in rows) / sum(row["forbidden_count"] for row in rows)
            if sum(row["forbidden_count"] for row in rows) else 0.0
        ),
        "contradicts_paired_rate": _mean([row["contradicts_paired"] for row in rows
                                            if row["contradicts_paired"] is not None]),
        "tier_order_ok": _mean([row["tier_order_ok"] for row in rows if row["tier_order_ok"] is not None]),
        "false_stop_rate": _mean([row["abstained"] for row in answered]),
        "multi_hop_complete_at_3": _mean([row["ranking"]["3"]["recall"] == 1 for row in answered
                                         if "multi_hop_1hop" in row["tags"]]),
        "abstention_rate": _mean([row["abstained"] for row in rows]),
        "execution_errors": sum(not row["ok"] for row in rows),
        "budget_violations": sum(not row["budget_ok"] for row in rows),
    }


def _diagnostics(rows: list[dict[str, Any]]) -> dict[str, Any]:
    false_positives = [row for row in rows if not row["answerable"] and row["ranked_paths"]]
    missed = []
    for row in rows:
        if not row["answerable"]:
            continue
        absent = sorted(set(row["relevant_paths"]) - set(row["ranked_paths"]))
        if absent:
            missed.append({**row, "missing_relevant": absent})
    slowest = sorted(rows, key=lambda row: (-mean(row["latency_ms"]), row["id"]))[:5]
    return {
        "false_positives": {
            "case_count": len(false_positives),
            "retrieved_hit_count": sum(row["retrieved_count"] for row in false_positives),
            "top": [{"id": row["id"], "retrieved_count": row["retrieved_count"],
                     "ranked_paths": row["ranked_paths"]} for row in sorted(
                         false_positives, key=lambda row: (-row["retrieved_count"], row["id"]),
                     )[:5]],
        },
        "missed_positives": {
            "case_count": len(missed),
            "missing_relevant_count": sum(len(row["missing_relevant"]) for row in missed),
            "top": [{"id": row["id"], "missing_relevant": row["missing_relevant"],
                     "recall_at_5": row["ranking"]["5"]["recall"], "ranked_paths": row["ranked_paths"]}
                    for row in sorted(missed, key=lambda row: (-len(row["missing_relevant"]), row["id"]))[:5]],
        },
        "slowest": {
            "case_count": len(rows),
            "mean_case_latency_ms": _mean([mean(row["latency_ms"]) for row in rows]),
            "top": [{"id": row["id"], "mean_latency_ms": mean(row["latency_ms"]),
                     "max_latency_ms": max(row["latency_ms"]), "samples": len(row["latency_ms"])}
                    for row in slowest],
        },
    }


async def _measure(
    root: Path, src: Path, dataset: RetrievalEvalDataset, repeats: int, graph: bool, *, legacy: bool = False,
    measurement: str = "cold-first-pass", compact: bool = False, raw_fallback: bool = False,
    diagnostics: bool = False,
) -> dict[str, Any]:
    budget = EVAL_RECALL_COMPACT_BUDGET if compact else EVAL_RECALL_JSON_BUDGET
    before = _tree(root)
    corp = _corpus(root)
    superseded_paths = _superseded_paths(root)
    for case in dataset.cases:
        for item in case.relevant:
            if item.path not in corp and case.scope != "archive":
                raise EngineError("relevant_path_missing")
    async with stdio_session(root, src, graph=graph, legacy=legacy) as (session, handshake):
        rows: dict[str, dict[str, Any]] = {}
        locators: set[tuple[str, str, str, str]] = set()
        compact_reads: dict[tuple[str, str], dict[str, Any]] = {}
        if measurement == "stdio-warm-steady-state":
            for case in dataset.cases:
                tool, arguments = _arguments(case, legacy, compact, raw_fallback=raw_fallback)
                response, _ = await _call(session, tool, arguments)
                if compact and response.structured_content is None:
                    _compact_targets(response)
                elif not isinstance(response.structured_content, dict):
                    raise EngineError("unexpected_tool_response")
        for repeat in range(repeats):
            for case in dataset.cases:
                tool, arguments = _arguments(case, legacy, compact, raw_fallback=raw_fallback)
                response, elapsed = await _call(session, tool, arguments)
                payload = response.structured_content
                if compact and not response.is_error and payload is None:
                    entries = _compact_entries(response)
                    payload = {"ok": True, "code": None if entries else "NO_MEMORY_FOUND"}
                    hits = []
                    for entry in entries:
                        target = entry["target"]
                        scope = "archive" if case.scope == "archive" else (
                            "raw" if case.scope == "raw" or target.startswith("raw/") else "active")
                        key = (scope, target)
                        if key not in compact_reads:
                            compact_reads[key] = await _compact_hit(session, target, scope, corp)
                        hits.append({**compact_reads[key], "_conflict_marker": entry["conflict_marker"]})
                elif isinstance(payload, dict) and (not compact or response.is_error or payload.get("ok") is False):
                    hits = [hit for hit in payload.get("results" if legacy else "hits", []) if hit.get("path")]
                    markers = _json_conflict_markers(response, hits) if not legacy else [False] * len(hits)
                    hits = [{**hit, "_conflict_marker": markers[index]} for index, hit in enumerate(hits)]
                else:
                    raise EngineError("unexpected_tool_response")
                promotion_hint = any(hit.get("promote_hint") for hit in hits)
                if compact and len(response.content) == 1 and isinstance(response.content[0], TextContent):
                    promotion_hint = promotion_hint or "PROMOTE_HINT:" in response.content[0].text
                effective_scope = "raw" if any(
                    hit.get("scope") == "raw" or str(hit.get("path", "")).startswith("raw/")
                    for hit in hits
                ) else case.scope
                if not legacy and not compact:
                    locators.update((hit.get("short_id") or hit["path"], hit["scope"], hit.get("archive_id") or "",
                                     hit["content_hash"]) for hit in hits)
                paths = list(dict.fromkeys(hit["path"] for hit in hits))
                conflict_paths = {hit["path"] for hit in hits if hit.get("_conflict_marker")}
                encoded = response.model_dump_json(by_alias=True, exclude_none=True)
                size = len(encoded.encode())
                if repeat:
                    row = rows[case.id]
                    changed = row["ranked_paths"] != paths
                    allowed_hint_transition = _raw_promotion_transition(
                        row["ranked_paths"], paths, row["effective_scope"], effective_scope,
                        row["_promotion_hint"], promotion_hint,
                    )
                    if ((changed and not allowed_hint_transition) or row["code"] != payload.get("code")
                            or row["conflict_paths"] != sorted(conflict_paths)):
                        raise EngineError("non_deterministic_ranking")
                    row["_promotion_hint"] = row["_promotion_hint"] or promotion_hint
                    row["latency_ms"].append(elapsed)
                    row["max_output_bytes"] = max(row["max_output_bytes"], size)
                    row["budget_ok"] &= legacy or size <= budget
                    continue
                ok = payload.get("ok", True) and not response.is_error
                forbidden_hits = _forbidden_hits(case, hits)
                conflict_tags = {"contradicts-paired", "contradiction_pair"}
                rows[case.id] = {
                    "id": case.id, "tags": case.tags, "scope": case.scope, "answerable": case.answerable,
                    "effective_scope": effective_scope, "_promotion_hint": promotion_hint,
                    "code": payload.get("code"), "ok": bool(ok), "ranked_paths": paths,
                    "relevant_paths": [item.path for item in case.relevant],
                    "conflict_paths": sorted(conflict_paths),
                    "abstained": bool(ok and not hits), "filters_ok": _filters_ok(root, case, hits),
                    "retrieved_count": len(paths),
                    "superseded_hits": sum(path in superseded_paths for path in paths),
                    "forbidden_hits": forbidden_hits, "forbidden_count": len(case.forbidden),
                    "contradicts_paired": (
                        float(len(case.relevant) >= 2 and all(
                            item.path in paths and item.path in conflict_paths for item in case.relevant
                        )) if conflict_tags.intersection(case.tags) else None
                    ),
                    "tier_order_ok": (
                        float([next((item.grade for item in case.relevant if item.path == path), 0) for path in paths
                               if path in {item.path for item in case.relevant}]
                              == sorted((item.grade for item in case.relevant), reverse=True))
                        if "tier-order" in case.tags else None
                    ),
                    "ranking": {str(k): calculate_ranking_metrics(paths, case.relevant, top_k=k) for k in K_VALUES},
                    "latency_ms": [elapsed], "max_output_bytes": size, "output_tokens": _tokens(encoded),
                    "budget_ok": legacy or size <= budget,
                }
        readback_failures = 0
        for target, scope, archive_id, content_hash in sorted(locators):
            response, _ = await _call(session, "wiki_get", {
                "target": target, "scope": scope, "content_hash": content_hash,
                **({"archive_id": archive_id} if archive_id else {}),
            })
            readback_failures += bool(response.is_error or not isinstance(response.structured_content, dict)
                                      or response.structured_content.get("content_hash") != content_hash)
    cases = list(rows.values())
    for row in cases:
        row.pop("_promotion_hint", None)
    slices = sorted({tag for case in dataset.cases for tag in case.tags} |
                    {f"scope:{case.scope}" for case in dataset.cases})
    report = {
        "measurement": MEASUREMENTS[measurement],
        "identity": {"dataset": asdict(dataset.manifest), "dataset_sha256": _sha(asdict(dataset)),
                     "vault_fingerprint": _sha(corp), "graph": graph, "repeats": repeats,
                     "retrieval_scope": "active+raw" if raw_fallback else "active-only",
                     "measurement": MEASUREMENTS[measurement], "limit": DEFAULT_LIMIT,
                     **({"format": "compact", "budget": budget} if compact else {})},
        "handshake": handshake, "metrics": _stats(cases), "cases": cases,
        "zero_writes": before == _tree(root),
        "readback": {"distinct_hits": len(compact_reads) + len(locators), "failed": readback_failures}
                    if not legacy else None,
        "scenarios": {tag: _stats([row for row in cases if tag in row["tags"] or tag == f"scope:{row['scope']}"])
                      for tag in slices},
        "budget": {"limit": None if legacy else budget, "unit": BUDGET_UNIT},
    }
    if diagnostics:
        report["diagnostics"] = _diagnostics(cases)
    return report


def _gate(current: dict[str, Any], baseline: dict[str, Any] | None) -> dict[str, Any]:
    if baseline is None:
        return {"status": "unproven", "reason": "baseline_missing"}
    if baseline.get("identity") != current["identity"]:
        return {"status": "unproven", "reason": "baseline_incomparable"}
    now, old = current["metrics"], baseline["metrics"]
    if now["execution_errors"] or old["execution_errors"] or not old["p95_ms"]:
        return {"status": "unproven", "reason": "execution_errors"}
    old_cases = {case["id"]: case for case in baseline["cases"]}
    regressions = [
        case["id"] for case in current["cases"] if "critical-legacy" in case["tags"]
        and case["ranking"]["10"]["recall"] < old_cases[case["id"]]["ranking"]["10"]["recall"]
    ]
    checks = {
        metric: all(
            now["ranking"][str(k)][metric] is not None and old["ranking"][str(k)][metric] is not None
            and old["ranking"][str(k)][metric] - now["ranking"][str(k)][metric] <= 0.02 + 1e-12
            for k in K_VALUES
        ) for metric in ("recall", "ndcg")
    }
    latency_ratio = now["p95_ms"] / old["p95_ms"]
    checks.update(
        filter_accuracy=now["filter_accuracy"] == 1,
        false_positives=now["false_positive_rate"] is not None and now["false_positive_rate"] <= 0.05,
        p95=latency_ratio <= 1.10, critical_legacy=not regressions,
        budget=not now["budget_violations"], zero_writes=current["zero_writes"] and baseline["zero_writes"],
        readback=current["readback"]["failed"] == 0,
    )
    manifest = current["identity"]["dataset"]
    reviewed = manifest["status"] == "reviewed" and "fixture" not in manifest["dataset_id"].casefold()
    critical = any("critical-legacy" in case["tags"] for case in current["cases"])
    return {
        "status": "failed" if not all(checks.values()) else "passed" if reviewed and critical else "unproven",
        "release_evidence": "reviewed" if reviewed and critical else "unproven",
        "checks": checks, "p95_ratio": latency_ratio, "critical_regressions": regressions,
        "critical_cases": sum("critical-legacy" in case["tags"] for case in current["cases"]),
    }


async def _write_samples(src: Path, samples: int, *, legacy: bool = False) -> dict[str, Any]:
    # A fixed group of four clients measures time through lock wait and durable publication.
    with TemporaryDirectory(prefix="wiki-write-bench-") as directory:
        root = Path(directory) / "vault"
        root.mkdir()
        cli = await anyio.run_process(
            [sys.executable, "-m", "app.cli", "index", "build", "--scope", "active",
             "--vault" if legacy else "--root", str(root)],
            env={**os.environ, "PYTHONPATH": str(src), "LLM_WIKI_CONFIG_DIR": directory,
                 **({"LLM_WIKI_VAULT_ROOT": str(root)} if legacy else {})},
            cwd=src.parent, check=False,
        )
        if cli.returncode:
            raise EngineError("write_benchmark_index_failed")
        async with stdio_session(root, src, legacy=legacy) as (session, _):
            outcomes: dict[int, dict[str, Any]] = {}

            async def write(number: int) -> None:
                label = hashlib.sha256(str(number).encode()).hexdigest()[:12]
                title = f"Benchmark {label}"
                content = f"# {title}\n\n## Evidence\n\n" + " ".join(
                    hashlib.sha256(f"{label}/{item}".encode()).hexdigest()[:8] for item in range(30)
                )
                args: dict[str, Any]
                if legacy:
                    tool = "wiki_write_note"
                    args = {"title": title, "content": content, "note_type": "knowledge", "domain": "common-errors"}
                else:
                    tool = "wiki_upsert"
                    args = {"ops": [{"op": "upsert_page", "title": title, "content": content,
                                     "type": "knowledge", "expected_absent": True}]}
                response, elapsed = await _call(session, tool, args)
                payload = response.structured_content
                if not isinstance(payload, dict):
                    raise EngineError("unexpected_tool_response")
                outcomes[number] = {"ms": elapsed, "ok": payload.get("ok") and not response.is_error and
                                    (legacy or payload.get("projection_state") == "fresh"),
                                    "code": payload.get("code")}

            for start in range(0, samples, 4):
                async with anyio.create_task_group() as group:
                    for number in range(start, min(start + 4, samples)):
                        group.start_soon(write, number)
        rows = [outcomes[number] for number in range(samples)]
        return {"workload": "create_knowledge_page", "concurrency": 4, "samples": rows,
                "sample_count": samples, "p95_ms": percentile_95([row["ms"] for row in rows]),
                "errors": sum(not row["ok"] for row in rows)}


async def _run(args: argparse.Namespace, root: Path, dataset: RetrievalEvalDataset) -> dict[str, Any]:
    graph = not args.no_graph_expansion
    measurement = getattr(args, "measurement", "cold-first-pass")
    raw_fallback = getattr(args, "raw_fallback", False)
    diagnostics = getattr(args, "diagnostics", False)
    current = await _measure(root, CANDIDATE_SRC, dataset, args.repeats, graph, measurement=measurement,
                             raw_fallback=raw_fallback, diagnostics=diagnostics)
    compact = await _measure(root, CANDIDATE_SRC, dataset, args.repeats, graph, measurement=measurement,
                             compact=True, raw_fallback=raw_fallback, diagnostics=diagnostics)
    baseline = None
    if args.baseline_pythonpath:
        baseline = await _measure(args.baseline_root.resolve(), args.baseline_pythonpath.resolve(),
                                  dataset, args.repeats, graph, legacy=True, measurement=measurement)
    elif args.baseline_report:
        baseline = json.loads(args.baseline_report.read_text(encoding="utf-8"))
        if baseline.get("candidate"):
            baseline = baseline["candidate"]
    gate = _gate(current, baseline)
    result = {"ok": gate["status"] != "failed" and current["metrics"]["execution_errors"] == 0
              and current["readback"]["failed"] == 0 and current["zero_writes"]
              and not compact["metrics"]["execution_errors"] and not compact["metrics"]["budget_violations"]
              and not compact["readback"]["failed"] and compact["zero_writes"]
              and (baseline is None or "checks" in gate),
              "retrieval_scope": "active+raw" if getattr(args, "raw_fallback", False) else "active-only",
              "candidate": current, "compact": compact, "baseline": baseline, "gate": gate}
    if args.write_samples:
        candidate_write = await _write_samples(CANDIDATE_SRC, args.write_samples)
        legacy_write = (await _write_samples(args.baseline_pythonpath.resolve(), args.write_samples, legacy=True)
                        if args.baseline_pythonpath else None)
        comparison = None
        if legacy_write and not legacy_write["errors"] and legacy_write["p95_ms"] > 0:
            ratio = candidate_write["p95_ms"] / legacy_write["p95_ms"]
            comparison = {"p95_ratio": ratio, "p95_within_limit": ratio <= 1.10}
        result["write_benchmark"] = {"candidate": candidate_write, "baseline": legacy_write,
                                     "comparison": comparison}
        result["ok"] = (result["ok"] and not candidate_write["errors"] and
                        (legacy_write is None or comparison is not None and comparison["p95_within_limit"]))
    return result


def _tune(root: Path, dataset: RetrievalEvalDataset, *, graph: bool) -> dict[str, Any]:
    before = _tree(root)
    thresholds = (DEFAULT_ADAPTIVE_THRESHOLDS, (0.75, 0.45, 0.20), (0.80, 0.55, 0.35))
    bm25_weights = (DEFAULT_BM25_WEIGHTS, (10.0, 8.0, 3.0, 1.0))
    grid: list[dict[str, Any]] = []
    for adaptive, weights, rrf_k, decay_days in itertools.product(thresholds, bm25_weights, (30, 60), (90, 365)):
        engine = SearchEngine(root, graph=graph, adaptive_thresholds=adaptive, bm25_weights=weights,
                              rrf_k=rrf_k, decay_days=decay_days)
        rows = []
        for case in dataset.cases:
            filters = dict(normalize_evaluation_filter_contract(case.filters).query)
            project = filters.pop("project", None)
            query = list(case.query) if isinstance(case.query, tuple) else case.query
            scope: Scope = "active"
            if case.scope == "raw":
                scope = "raw"
            elif case.scope == "archive":
                scope = "archive"
            result = engine.recall(
                query, scope=scope, limit=5,
                project=project, page_type=filters.get("type"), tags=tuple(filters.get("tags", ())),
                path_prefix=filters.get("path_prefix"), raw_fallback=False,
            )
            if not result.get("ok"):
                raise EngineError("tune_recall_failed")
            paths = list(dict.fromkeys(hit["path"] for hit in result["hits"] if hit.get("path")))
            rows.append((case, paths))
        answerable = [(case, paths) for case, paths in rows if case.answerable]
        negatives = [(case, paths) for case, paths in rows if not case.answerable]
        recall = {
            str(k): sum(calculate_ranking_metrics(paths, case.relevant, top_k=k)["recall"] or 0
                        for case, paths in answerable) / max(1, len(answerable))
            for k in (1, 3, 5)
        }
        mrr = sum(calculate_ranking_metrics(paths, case.relevant, top_k=5)["mrr"] or 0
                  for case, paths in answerable) / max(1, len(answerable))
        false_positive_rate = sum(bool(paths) for _, paths in negatives) / max(1, len(negatives))
        grid.append({
            "parameters": {"adaptive_thresholds": adaptive, "bm25_weights": weights,
                           "rrf_k": rrf_k, "decay_days": decay_days},
            "recall_at_1_3_5": recall, "mrr": mrr, "false_positive_rate": false_positive_rate,
            "score": recall["1"] + recall["3"] + recall["5"] + mrr - false_positive_rate,
        })
    grid.sort(key=lambda row: (-row["score"], row["false_positive_rate"], row["parameters"]["rrf_k"]))
    return {"ok": True, "mode": "tune", "zero_writes": before == _tree(root),
            "best": grid[0] if grid else None, "evaluated": len(grid), "grid": grid}


def _markdown(report: dict[str, Any]) -> str:
    gate = report["gate"]
    lines = ["# Retrieval and stdio latency", "", f"Gate **{gate['status']}**", "",
             f"Retrieval scope **{report.get('retrieval_scope', 'active-only')}**", "",
             f"Release evidence **{gate.get('release_evidence', 'unproven')}**", "",
             f"| Metric | Baseline | JSON/{EVAL_RECALL_JSON_BUDGET} | compact/{EVAL_RECALL_COMPACT_BUDGET} |", "|---|---:|---:|---:|"]
    candidate = report["candidate"]["metrics"]
    compact = report["compact"]["metrics"]
    baseline = (report["baseline"] or {}).get("metrics", {})
    for key in ("cases", "sample_count", "p95_ms", "first_pass_p95_ms", "warm_p95_ms", "filter_accuracy",
                "false_positive_rate", "superseded_false_recall_rate", "forbidden_false_recall_rate",
                "contradicts_paired_rate", "tier_order_ok",
                "false_stop_rate", "abstention_rate", "multi_hop_complete_at_3", "execution_errors", "budget_violations"):
        lines.append(f"| {key} | {baseline.get(key, '')} | {candidate[key]} | {compact[key]} |")
    for k in K_VALUES:
        for key in ("recall", "mrr", "ndcg"):
            previous = baseline.get("ranking", {}).get(str(k), {}).get(key, "")
            lines.append(f"| {key}@{k} | {previous} | {candidate['ranking'][str(k)][key]} | {compact['ranking'][str(k)][key]} |")
    if writes := report.get("write_benchmark"):
        old = writes["baseline"] or {}
        lines.append(f"| Write P95 ms | {old.get('p95_ms', '')} | {writes['candidate']['p95_ms']} | |")
    for section_name, section in (("JSON/2600", report["candidate"]), ("compact/1800", report["compact"])):
        diagnostics = section.get("diagnostics")
        if diagnostics is None:
            continue
        lines.extend(("", f"## Diagnostics: {section_name}", ""))
        for label, key in (("False positives", "false_positives"), ("Missed positives", "missed_positives"),
                           ("Slowest cases", "slowest")):
            summary = diagnostics[key]
            lines.append(f"{label}: {summary['case_count']} cases")
            for case in summary["top"]:
                evidence = {name: value for name, value in case.items() if name != "id"}
                lines.append(f"- `{case['id']}`: `{json.dumps(evidence, ensure_ascii=False, sort_keys=True)}`")
    return "\n".join(lines) + "\n"


def run(args: argparse.Namespace, root: Path) -> dict[str, Any]:
    if args.tune:
        if (getattr(args, "diagnostics", False) or args.baseline_pythonpath or args.baseline_root or args.baseline_report or args.write_samples
                or args.output_dir):
            raise EngineError("invalid_tune_options")
        dataset = load_retrieval_dataset(args.dataset, args.manifest)
        return _tune(root, dataset, graph=not args.no_graph_expansion)
    if getattr(args, "measurement", "cold-first-pass") not in MEASUREMENTS:
        raise EngineError("invalid_measurement")
    if not 2 <= args.repeats <= 100 or not (args.write_samples == 0 or 4 <= args.write_samples <= 100):
        raise EngineError("invalid_repeats")
    if bool(args.baseline_pythonpath) != bool(args.baseline_root) or args.baseline_pythonpath and (
        args.baseline_report or args.no_graph_expansion or args.baseline_root.resolve() == root
    ):
        raise EngineError("baseline_incomparable")
    other = args.baseline_root.resolve() if args.baseline_root else None
    output = args.output_dir.resolve() if args.output_dir else None
    if output and (output.is_relative_to(root) or other and output.is_relative_to(other)):
        raise EngineError("report_inside_vault")
    dataset = load_retrieval_dataset(args.dataset, args.manifest)
    try:
        report = anyio.run(_run, args, root, dataset)
    except ExceptionGroup as exc:
        cause: BaseException = exc
        while isinstance(cause, ExceptionGroup) and len(cause.exceptions) == 1:
            cause = cause.exceptions[0]
        raise EngineError(cause.code if isinstance(cause, EngineError) else "benchmark_failed") from None
    if output:
        output.mkdir(parents=True, exist_ok=True)
        projected = Privacy.project_public_result(report)
        (output / "eval.json").write_text(json.dumps(projected, ensure_ascii=False, indent=2), encoding="utf-8")
        (output / "eval.md").write_text(_markdown(report), encoding="utf-8")
    return report

