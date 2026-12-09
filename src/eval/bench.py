"""Comparable, read-only stdio runs against prebuilt corpus copies."""
from __future__ import annotations

import argparse
import gc
import hashlib
import itertools
import json
import os
import sys
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from dataclasses import asdict
from pathlib import Path
from statistics import mean
from tempfile import TemporaryDirectory
from time import perf_counter
from typing import Any

import anyio
from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client
from mcp.types import CallToolResult

from app.server import DEFAULT_BUDGET, DEFAULT_LIMIT
from common.privacy import Privacy
from engine.files import EngineError, scan
from engine.index import Scope
from engine.markdown import parse
from engine.search import DEFAULT_ADAPTIVE_THRESHOLDS, DEFAULT_BM25_WEIGHTS, SearchEngine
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
                            telemetry={"enabled": False}, tool_profile="core")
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


def _arguments(case: RetrievalEvalCase, legacy: bool) -> tuple[str, dict[str, Any]]:
    filters = dict(normalize_evaluation_filter_contract(case.filters).query)
    project = filters.pop("project", None)
    query = list(case.query) if isinstance(case.query, tuple) else case.query
    if legacy:
        question = " ".join(query) if isinstance(query, list) else query
        return "wiki_query", {"question": question, "scope": case.scope, "top_k": DEFAULT_LIMIT,
                              "filters": filters, **({"project": project} if project else {})}
    scope = case.scope if case.scope in {"raw", "archive"} else "active"
    return "wiki_recall", {"query": query, "scope": scope, "limit": DEFAULT_LIMIT,
                           "budget": DEFAULT_BUDGET, "format": "json", **filters,
                           **({"project": project} if project else {})}


def _superseded_paths(root: Path) -> set[str]:
    return {
        file.relative_to(root).as_posix()
        for file in scan(root, "wiki", "*.md")
        if parse(file.read_text(encoding="utf-8")).metadata.get("status") == "superseded"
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
        "contradicts_paired_rate": _mean([row["contradicts_paired"] for row in rows
                                            if row["contradicts_paired"] is not None]),
        "tier_order_ok": _mean([row["tier_order_ok"] for row in rows if row["tier_order_ok"] is not None]),
        "false_stop_rate": _mean([row["abstained"] for row in answered]),
        "abstention_rate": _mean([row["abstained"] for row in rows]),
        "execution_errors": sum(not row["ok"] for row in rows),
        "budget_violations": sum(not row["budget_ok"] for row in rows),
    }


async def _measure(
    root: Path, src: Path, dataset: RetrievalEvalDataset, repeats: int, graph: bool, *, legacy: bool = False,
    measurement: str = "cold-first-pass",
) -> dict[str, Any]:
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
        if measurement == "stdio-warm-steady-state":
            for case in dataset.cases:
                tool, arguments = _arguments(case, legacy)
                response, _ = await _call(session, tool, arguments)
                if not isinstance(response.structured_content, dict):
                    raise EngineError("unexpected_tool_response")
        for repeat in range(repeats):
            for case in dataset.cases:
                tool, arguments = _arguments(case, legacy)
                response, elapsed = await _call(session, tool, arguments)
                payload = response.structured_content
                if not isinstance(payload, dict):
                    raise EngineError("unexpected_tool_response")
                hits = [hit for hit in payload.get("results" if legacy else "hits", []) if hit.get("path")]
                if not legacy:
                    locators.update((hit.get("short_id") or hit["path"], hit["scope"], hit.get("archive_id") or "",
                                     hit["content_hash"]) for hit in hits)
                paths = list(dict.fromkeys(hit["path"] for hit in hits))
                encoded = response.model_dump_json(by_alias=True, exclude_none=True)
                size = len(encoded.encode())
                if repeat:
                    row = rows[case.id]
                    if row["ranked_paths"] != paths or row["code"] != payload.get("code"):
                        raise EngineError("non_deterministic_ranking")
                    row["latency_ms"].append(elapsed)
                    row["max_output_bytes"] = max(row["max_output_bytes"], size)
                    row["budget_ok"] &= legacy or size <= DEFAULT_BUDGET
                    continue
                ok = payload.get("ok", True) and not response.is_error
                rows[case.id] = {
                    "id": case.id, "tags": case.tags, "scope": case.scope, "answerable": case.answerable,
                    "code": payload.get("code"), "ok": bool(ok), "ranked_paths": paths,
                    "abstained": bool(ok and not hits), "filters_ok": _filters_ok(root, case, hits),
                    "retrieved_count": len(paths),
                    "superseded_hits": sum(path in superseded_paths for path in paths),
                    "contradicts_paired": (
                        float(len(case.relevant) >= 2 and all(item.path in paths for item in case.relevant))
                        if "contradicts-paired" in case.tags else None
                    ),
                    "tier_order_ok": (
                        float([next((item.grade for item in case.relevant if item.path == path), 0) for path in paths
                               if path in {item.path for item in case.relevant}]
                              == sorted((item.grade for item in case.relevant), reverse=True))
                        if "tier-order" in case.tags else None
                    ),
                    "ranking": {str(k): calculate_ranking_metrics(paths, case.relevant, top_k=k) for k in K_VALUES},
                    "latency_ms": [elapsed], "max_output_bytes": size, "output_tokens": _tokens(encoded),
                    "budget_ok": legacy or size <= DEFAULT_BUDGET,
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
    slices = sorted({tag for case in dataset.cases for tag in case.tags} |
                    {f"scope:{case.scope}" for case in dataset.cases})
    return {
        "measurement": MEASUREMENTS[measurement],
        "identity": {"dataset": asdict(dataset.manifest), "dataset_sha256": _sha(asdict(dataset)),
                     "vault_fingerprint": _sha(corp), "graph": graph, "repeats": repeats,
                     "measurement": MEASUREMENTS[measurement], "limit": DEFAULT_LIMIT},
        "handshake": handshake, "metrics": _stats(cases), "cases": cases,
        "zero_writes": before == _tree(root),
        "readback": {"distinct_hits": len(locators), "failed": readback_failures} if not legacy else None,
        "scenarios": {tag: _stats([row for row in cases if tag in row["tags"] or tag == f"scope:{row['scope']}"])
                      for tag in slices},
        "budget": {"limit": None if legacy else DEFAULT_BUDGET, "unit": BUDGET_UNIT},
    }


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
    current = await _measure(root, CANDIDATE_SRC, dataset, args.repeats, graph, measurement=measurement)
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
              and (baseline is None or "checks" in gate),
              "candidate": current, "baseline": baseline, "gate": gate}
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
    thresholds = (DEFAULT_ADAPTIVE_THRESHOLDS, (0.75, 0.50, 0.30))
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
             f"Release evidence **{gate.get('release_evidence', 'unproven')}**", "",
             "| Metric | Baseline | Candidate |", "|---|---:|---:|"]
    candidate = report["candidate"]["metrics"]
    baseline = (report["baseline"] or {}).get("metrics", {})
    for key in ("cases", "sample_count", "p95_ms", "first_pass_p95_ms", "warm_p95_ms", "filter_accuracy",
                "false_positive_rate", "superseded_false_recall_rate", "contradicts_paired_rate", "tier_order_ok",
                "false_stop_rate", "abstention_rate", "execution_errors", "budget_violations"):
        lines.append(f"| {key} | {baseline.get(key, '')} | {candidate[key]} |")
    for k in K_VALUES:
        for key in ("recall", "mrr", "ndcg"):
            previous = baseline.get("ranking", {}).get(str(k), {}).get(key, "")
            lines.append(f"| {key}@{k} | {previous} | {candidate['ranking'][str(k)][key]} |")
    if writes := report.get("write_benchmark"):
        old = writes["baseline"] or {}
        lines.append(f"| Write P95 ms | {old.get('p95_ms', '')} | {writes['candidate']['p95_ms']} |")
    return "\n".join(lines) + "\n"


def run(args: argparse.Namespace, root: Path) -> dict[str, Any]:
    if args.tune:
        if (args.baseline_pythonpath or args.baseline_root or args.baseline_report or args.write_samples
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

