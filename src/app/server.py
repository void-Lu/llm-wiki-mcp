"""Strict five-tool stdio boundary for the Vault engine."""
from __future__ import annotations

import json
import argparse
import re
import sqlite3
from collections.abc import Callable
from contextvars import ContextVar
from functools import lru_cache
from pathlib import Path
from stat import S_ISREG
from threading import Event, Lock
from time import monotonic
from typing import Annotated, Any, Literal

import anyio
import yaml
from mcp.server import MCPServer
from mcp.types import CallToolResult, TextContent, Tool, ToolAnnotations
from pydantic import Field, ValidationError

from app.instructions import SERVER_INSTRUCTIONS
from app.public_contracts import (
    PublicError, conflicting_arguments_error, emit_diagnostic, project_public_result,
    empty_query_error, invalid_operation_fields_error, public_error, raw_fallback_scope_error, unknown_arguments_error,
)
from archive.archive_models import ArchiveError
from common.entity_layout import is_entity_category_slug
from common.privacy import Privacy, io_path
from common.conflict_groups import conflict_groups, conflict_marker_prefix
from common.privacy_policy import LocatorError, normalize_vault_relative
from engine.files import EngineError
from engine.index import Scope
from engine.markdown import parse, timestamp
from engine.search import RAW_PROMOTION_HINT, SearchEngine
from engine.store import Store
from retrieval.lexical_analyzer import warmup
from runtime.config import EngineConfig
from runtime.runtime_config import ConfigRegistry, RetrievalSettings, RrfWeights, RuntimeConfigError
from runtime.runtime_provenance import RUNTIME_PROVENANCE

DEFAULT_BUDGET = 2600
DEFAULT_RECALL_BUDGET = 1800
DEFAULT_LIMIT = 10
MIN_COMPACT_SNIPPET_BYTES = 80
Budget = Annotated[int, Field(ge=512, le=16_000)]
Offset = Annotated[int, Field(ge=0, le=2**53 - 1)]
Identifier = Annotated[str, Field(pattern=r"^[a-f0-9]{32}$")]
ContentHash = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
RequestID = Annotated[str, Field(min_length=1, max_length=128)]
Vault = Annotated[str | None, Field(description="Logical Vault name only. Leave blank or pass null to use the default vault; whitespace-only values also select the default. Filesystem paths are not accepted.")]
Mode = Literal["sync", "shared"]
_READ = ToolAnnotations(read_only_hint=True, destructive_hint=False, open_world_hint=False)
_ID = re.compile(r"[PM]-[0-9]+")
_request: ContextVar[tuple[float, Event, EngineConfig] | None] = ContextVar("wiki_request", default=None)
_engine_lock = Lock()
_config_lock = Lock()
_config_snapshot: ConfigRegistry | None = None
_ALIASES: dict[str, dict[str, tuple[str, ...]]] = {
    "wiki_recall": {"query": ("q", "queries", "keyword"), "limit": ("top_k", "max_results"),
                    "project": ("scope_project",), "budget": ("max_bytes",)},
    "wiki_upsert": {"confirm_plan_id": ("plan_id",)},
    "wiki_get": {"target": ("path", "id")},
    "wiki_list": {"page_size": ("limit",), "path_prefix": ("prefix",)},
}


def _normalize_arguments(name: str, arguments: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    normalized = dict(arguments)
    conflicts: list[str] = []
    for canonical, aliases in _ALIASES.get(name, {}).items():
        supplied = [(key, normalized[key]) for key in (canonical, *aliases) if key in normalized]
        if len(supplied) > 1 and any(value != supplied[0][1] for _, value in supplied[1:]):
            conflicts.extend(key for key, _ in supplied)
            continue
        if supplied:
            normalized[canonical] = supplied[0][1]
        for alias in aliases:
            normalized.pop(alias, None)
    if name == "wiki_upsert" and isinstance(normalized.get("ops"), dict):
        normalized["ops"] = [normalized["ops"]]
    return normalized, sorted(set(conflicts))

# Routes are persisted by the SDK in the same order as the public tool list.
_handlers: dict[str, Callable[..., CallToolResult]] = {}


def _json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def _project(value: object, root: Path | None = None) -> dict[str, Any]:
    if isinstance(value, PublicError):
        value = value.to_payload()
    elif isinstance(value, dict) and value.get("ok") is False:
        value = {**value, **PublicError.from_payload(value).to_payload()}
    if not isinstance(value, dict):
        raise TypeError("public result must be an object")
    projected = project_public_result(value, vault_root=root)
    assert isinstance(projected, dict)
    return projected


def _result(value: object, root: Path | None = None, *, text: str = "") -> CallToolResult:
    if text and isinstance(value, dict) and "text" not in value:
        value = {**value, "text": text}
    payload = _project(value, root)
    rendered = payload["text"] if text and isinstance(payload.get("text"), str) else text
    rendered = rendered or _json(payload)
    return CallToolResult(
        content=[TextContent(type="text", text=rendered)],
        structured_content=payload,
        is_error=payload.get("ok") is False,
    )


def _bytes(result: CallToolResult) -> int:
    return len(result.model_dump_json(by_alias=True, exclude_none=True).encode("utf-8"))


class StrictMCPServer(MCPServer):  # type: ignore[type-arg]
    async def list_tools(self) -> list[Tool]:
        tools = await super().list_tools()
        for tool in tools:
            tool.input_schema["additionalProperties"] = False
            for field in tool.input_schema.get("properties", {}).values():
                field.pop("title", None)
        return tools

    async def call_tool(self, name: str, arguments: dict[str, Any], context: Any = None) -> CallToolResult:
        tool = self._tool_manager.get_tool(name)
        if tool is None:
            return _result(public_error("unknown_tool"))
        started = monotonic()
        try:
            arguments, conflicts = _normalize_arguments(name, arguments)
            if conflicts:
                return _result(conflicting_arguments_error(conflicts))
            model = tool.fn_metadata.arg_model
            unknown = set(arguments) - model.model_fields.keys()
            if unknown:
                return _result(unknown_arguments_error(unknown, model.model_fields.keys()))
            if name == "wiki_spec":
                action = arguments.get("action")
                allowed = {"vault", "mode", "action"}
                if action == "preview":
                    allowed |= {"source_root", "exclude_paths"}
                    allowed.add("skip_placeholders")
                    if arguments.get("mode") == "sync":
                        allowed.add("project")
                else:
                    allowed.add("confirm_plan_id")
                    if action == "apply":
                        allowed.add("request_id")
                if set(arguments) - allowed:
                    raise EngineError("invalid_spec_request")
            values = model.model_validate(arguments, strict=True)
            kwargs = {field: getattr(values, field) for field in model.model_fields}
            config = _engine_config(kwargs.get("vault"))
            cancel = Event()
            token = _request.set((started, cancel, config))
            try:
                if name == "wiki_recall":
                    with anyio.move_on_after(max(0.0, config.timeout_seconds - (monotonic() - started))):
                        return await anyio.to_thread.run_sync(lambda: _handlers[name](**kwargs), abandon_on_cancel=True)
                    return _result({"ok": False, "code": "query_timeout", "worker_state": "cancellation_pending"})
                return await anyio.to_thread.run_sync(lambda: _handlers[name](**kwargs))
            finally:
                cancel.set()
                _request.reset(token)
        except RuntimeConfigError as exc:
            return _result(PublicError.from_exception(exc))
        except (EngineError, ArchiveError, LocatorError) as exc:
            return _result(public_error(exc.code))
        except (ValidationError, ValueError, RecursionError):
            return _result(public_error("validation_error"))
        except (OSError, sqlite3.Error, yaml.YAMLError, RuntimeError, TypeError, LookupError) as exc:
            err = public_error("internal_error")
            emit_diagnostic("mcp.call_tool", "internal_error", exc, correlation_id=str(err["correlation_id"]))
            return _result(err)


mcp = StrictMCPServer("llm-wiki-mcp", instructions=SERVER_INSTRUCTIONS,
                      version=RUNTIME_PROVENANCE.server_version)


@lru_cache
def _engine(
    root: Path, logical_vault: str, retrieval: RetrievalSettings, weights: RrfWeights, timeout: float,
    entity_categories: tuple[str, ...],
) -> tuple[SearchEngine, Store]:
    return (
        SearchEngine(root, timeout_seconds=timeout, max_concurrency=retrieval.execution.max_concurrency,
                     rrf_weights=weights,
                     graph=retrieval.graph_expansion,
                     freshness_mode=retrieval.freshness_mode),
        Store(root, entity_categories=entity_categories),
    )


def _initialize_config() -> ConfigRegistry:
    global _config_snapshot
    with _config_lock:
        if _config_snapshot is None:
            _config_snapshot = ConfigRegistry.from_file()
        return _config_snapshot


def _engine_config(vault: str | None) -> EngineConfig:
    return EngineConfig.from_registry(_initialize_config(), vault)


def _engines(vault: str | None) -> tuple[SearchEngine, Store]:
    request = _request.get()
    config = request[2] if request is not None else _engine_config(vault)
    with _engine_lock:
        return _engine(config.vault.root, config.vault.name, config.vault.settings.retrieval,
                       config.rrf_weights, config.timeout_seconds, config.vault.settings.layout.entity_categories)


@lru_cache(maxsize=64)
def _cached_brief(search: SearchEngine, root: Path, inode: int, mtime_ns: int, size: int) -> str:
    return str(search.get("wiki/memories/brief.md").get("text", ""))


def _split_text(value: str, width: int) -> str:
    return value.encode("utf-8")[:width].decode("utf-8", errors="ignore")


def _split_conflict_text(value: str, width: int) -> str:
    prefix = conflict_marker_prefix(value)
    if not prefix:
        return _split_text(value, width)
    return prefix + _split_text(value[len(prefix):], max(0, width - len(prefix.encode())))


def _budget_removal_indices(hits: list[dict[str, Any]]) -> list[int]:
    if not hits:
        return []
    groups = conflict_groups(hits)
    removable = [group for group in groups if len(group) == 1]
    selected = max(removable, key=lambda group: group[0]) if removable else max(groups, key=max)
    return sorted(selected, reverse=True)


@mcp.tool(
    description=(
        "Recall indexed memory and evidence. Call proactively before answering questions about "
        "project history, environment settings, user preferences, past decisions, or recurring errors. "
        "Unmatched active recalls automatically search raw sources."
    ),
    annotations=_READ,
)
def wiki_recall(
    query: Annotated[str, Field(min_length=1, max_length=8000)] | Annotated[
        list[Annotated[str, Field(min_length=1, max_length=8000)]], Field(min_length=1, max_length=3)
    ],
    vault: Vault = None,
    scope: Scope = "active",
    project: str | None = None,
    type: str | None = None,
    tags: Annotated[list[str], Field(max_length=20)] | None = None,
    path_prefix: str | None = None,
    limit: Annotated[int, Field(ge=1, le=50)] = DEFAULT_LIMIT,
    budget: Budget | None = None,
    format: Literal["compact", "json"] = "compact",
    raw_fallback: Annotated[bool | Literal["auto"], Field(
        description="Active scope only; omit or pass false when scope is raw or archive."
    )] = "auto",
    include_brief: bool = False,
) -> CallToolResult:
    budget = budget if budget is not None else DEFAULT_BUDGET if format == "json" else DEFAULT_RECALL_BUDGET
    queries = [query] if isinstance(query, str) else query
    if raw_fallback is True and scope != "active":
        return _result(raw_fallback_scope_error())
    if any(not value.strip() for value in queries):
        return _result(empty_query_error())
    if not isinstance(raw_fallback, bool) and raw_fallback != "auto":
        raise EngineError("validation_error")
    prefix = normalize_vault_relative(path_prefix.rstrip("/\\")) if path_prefix is not None else None
    search, _ = _engines(vault)
    req = _request.get()
    result = search.recall(
        query, scope=scope, project=project, page_type=type, tags=tuple(tags or ()),
        path_prefix=prefix, raw_fallback=raw_fallback, limit=limit, budget=budget * limit,
        deadline=req[0] + req[2].timeout_seconds if req else None,
        cancel=req[1].is_set if req else None,
    )
    root = search.index.root
    if not result.get("ok"):
        return _result(result, root)
    hits = [dict(hit) for hit in result["hits"]]
    briefs = ""
    if include_brief and hits and scope == "active":
        try:
            brief_path = Privacy.path(root, "wiki/memories/brief.md")
            brief_stat = io_path(brief_path).lstat()
            Privacy.check_link(brief_stat)
            if S_ISREG(brief_stat.st_mode):
                briefs = _split_text(_cached_brief(
                    search, root, brief_stat.st_ino, brief_stat.st_mtime_ns, brief_stat.st_size), 250)
        except FileNotFoundError:
            pass
        except EngineError as exc:
            if exc.code != "content_not_found":
                raise
    if result.get("code") in {"low_confidence", "no_match"}:
        result["outcome"] = "NO_MEMORY_FOUND"
    elif not hits:
        return _result(public_error("content_budget_too_small"), root)
    internal = {"_seed_score", "_query_index", "_query_indices", "_query_ranks", "alias_norms", "code_terms",
                "indexed_terms", "bm25_score", "level", "ordinal", "updated_at"}
    public_result = {key: value for key, value in result.items() if key != "hits"}
    public_result["hits"] = hits
    projected_result = _project(public_result, root)
    projected_hits = projected_result["hits"]
    body = []
    for hit in projected_hits:
        text = str(hit.get("text") or "")
        hint = hit.get("promote_hint")
        suffix = f"\n\n{hint}" if isinstance(hint, str) and hint else ""
        body.append(text.removesuffix(suffix) if suffix else text)
    full_body = body.copy()
    safe_brief = _project({"brief": briefs}, root).get("brief") if briefs else None

    def _public_responses() -> tuple[dict[str, Any], dict[str, Any]]:
        json_hits, compact_hits = [], []
        for hit in projected_hits:
            metadata = {key: value for key, value in hit.items() if key not in internal | {"text"}}
            json_hits.append(metadata)
            compact_hits.append({key: metadata[key] for key in (
                "path", "scope", "content_hash", "page_id", "short_id", "archive_id",
                "conflicts_with", "promote_hint",
            ) if metadata.get(key) not in (None, "", [])})

        compact_payload: dict[str, Any] = {"ok": True, "scope": result.get("scope"), "hits": compact_hits}
        if result.get("outcome"):
            compact_payload["outcome"] = result["outcome"]
        compact = _project(compact_payload, root)
        if safe_brief:
            compact["brief"] = safe_brief

        json_payload = {key: value for key, value in projected_result.items() if key != "hits"}
        json_payload["hits"] = json_hits
        if safe_brief:
            json_payload["brief"] = safe_brief
        return compact, json_payload

    public_responses = _public_responses()

    def _recall_response(*, reserve_promotions: bool = False) -> CallToolResult:
        compact_public, json_public = public_responses

        def _budget_hit(hit: dict[str, Any]) -> dict[str, Any]:
            return ({**hit, "promote_hint": RAW_PROMOTION_HINT}
                    if reserve_promotions and hit.get("scope") == "raw" and not hit.get("promote_hint") else hit)

        if format == "compact":
            rows = []
            for projected, snippet in zip(projected_hits, body):
                tier, date = str(projected.get("tier") or ""), str(projected.get("updated") or "")[:10]
                short_id, page_id = str(projected.get("short_id") or ""), str(projected.get("page_id") or "")
                hint = _budget_hit(projected).get("promote_hint")
                if short_id:
                    labels = [short_id, page_id, tier, date]
                    label = "|".join(value for value in labels if value)
                    subject = "/".join(value for value in (projected.get("project"), projected.get("entity")) if value)
                    key = str(projected.get("fact_key") or "")
                    subject = f"{subject}.{key}" if subject and key else subject or key
                    row = f"[{label}] {subject}: {projected.get('value') or snippet}"
                    evidence = projected.get("evidence")
                    if evidence:
                        row += f" (src: {evidence})"
                else:
                    label = "|".join(value for value in (page_id, tier, date) if value)
                    snippet = snippet[len(conflict_marker_prefix(snippet)):]
                    row = f"[{label}] {projected.get('path') or ''}: {snippet}" if label else f"{projected.get('path') or ''}: {snippet}"
                rows.append(row)
                conflicts = projected.get("conflicts_with")
                if conflicts:
                    rows.append(f"[CONFLICT: {', '.join(conflicts)}]")
                if hint:
                    rows.append(str(hint) if str(hint).startswith("PROMOTE_HINT:") else f"PROMOTE_HINT: {hint}")
            body_text = "\n".join(rows)
            byte_count = len(body_text.encode("utf-8"))
            header = f"STATUS: {'NO_MEMORY_FOUND' if result.get('outcome') else f'OK ({len(hits)} hits, {byte_count}B)'}"
            brief = compact_public.get("brief")
            text = "\n".join(part for part in (header, f"BRIEF: {brief}" if brief else "", body_text) if part)
        else:
            if not json_public["hits"]:
                text = _json(json_public)
            else:
                content_payload = {key: value for key, value in compact_public.items() if key != "hits"}
                content_payload["hits"] = []
                for metadata, part in zip(compact_public["hits"], body):
                    content_payload["hits"].append({**_budget_hit(metadata), **({"text": part} if part else {})})
                text = _json(content_payload)
        public = compact_public if format == "compact" else json_public
        if reserve_promotions and format == "json":
            public = {**public, "hits": [_budget_hit(hit) for hit in public["hits"]]}
        return CallToolResult(
            content=[TextContent(type="text", text=text)],
            structured_content=public if format == "json" else None,
            is_error=False,
        )

    while True:
        response = _recall_response()
        if _bytes(_recall_response(reserve_promotions=True)) <= budget:
            return response
        if briefs:
            briefs = ""
            for payload in public_responses:
                payload.pop("brief", None)
            continue
        original = body.copy()
        if any(original):
            body[:] = [""] * len(body)
            empty_size = _bytes(_recall_response(reserve_promotions=True))
            if empty_size <= budget:
                lo, hi = 0, max(map(lambda item: len(item.encode()), original), default=0)
                best_body = body.copy()
                while lo <= hi:
                    mid = (lo + hi) // 2
                    body[:] = [_split_conflict_text(part, mid) for part in original]
                    candidate = _recall_response(reserve_promotions=True)
                    candidate_size = _bytes(candidate)
                    if candidate_size <= budget:
                        best_body = body.copy()
                        lo = mid + 1
                    else:
                        hi = mid - 1
                body[:] = best_body
                if (len(hits) == 1 or not any(len(part.encode()) >= MIN_COMPACT_SNIPPET_BYTES for part in original)
                        or not any(MIN_COMPACT_SNIPPET_BYTES > len(shown.encode())
                                   and len(source.encode()) >= MIN_COMPACT_SNIPPET_BYTES
                                   for source, shown in zip(original, best_body))):
                    return _recall_response()
        if len(hits) > 1:
            for index in _budget_removal_indices(projected_hits):
                hits.pop(index)
                projected_hits.pop(index)
                body.pop(index)
                full_body.pop(index)
                for payload in public_responses:
                    payload["hits"].pop(index)
            body[:] = full_body
            if not hits:
                return _result(public_error("content_budget_too_small"), root)
        else:
            return _result(public_error("content_budget_too_small"), root)


@mcp.tool(description="Read a vault path or persistent P-/M- ID. Resume at next_offset with content_hash.", annotations=_READ)
def wiki_get(
    target: Annotated[str, Field(min_length=1, max_length=4096)],
    vault: Vault = None,
    scope: Scope | None = None,
    archive_id: str | None = None,
    content_hash: ContentHash | None = None,
    offset: Offset = 0,
    budget: Budget = DEFAULT_BUDGET,
) -> CallToolResult:
    if not _ID.fullmatch(target):
        target = normalize_vault_relative(target)
        if not target.startswith(("wiki/", "raw/")):
            raise EngineError("invalid_path")
    selected = scope or ("archive" if archive_id is not None else "raw" if target.startswith("raw/") else "active")
    if (archive_id is not None and selected != "archive") or (offset and content_hash is None):
        raise EngineError("validation_error")
    search, _ = _engines(vault)
    root = search.index.root
    payload = _project(search.get(target, scope=selected, archive_id=archive_id, content_hash=content_hash), root)
    data = payload.pop("text", "").encode()
    if offset > len(data) or (offset < len(data) and (data[offset] & 0xC0) == 0x80):
        raise EngineError("invalid_offset")
    remaining = data[offset:]
    payload["offset"] = offset
    if not remaining:
        payload.pop("next_offset", None)
        if payload.get("code") != "content_binary_body_unsupported":
            payload["text"] = ""
        response = _result(payload, root)
        if _bytes(response) <= budget:
            return response
        raise EngineError("content_budget_too_small")

    def _page_response(width: int) -> tuple[int, CallToolResult] | None:
        page = remaining[:width].decode("utf-8", errors="ignore")
        consumed = len(page.encode())
        if not consumed:
            return None
        if consumed < len(remaining):
            payload["next_offset"] = offset + consumed
        else:
            payload.pop("next_offset", None)
        return consumed, _result(payload, root, text=page)

    limit_width = min(len(remaining), budget)
    initial = _page_response(limit_width)
    if initial is not None and _bytes(initial[1]) <= budget:
        return initial[1]
    lo, hi = 1, limit_width
    best: CallToolResult | None = None
    while lo <= hi:
        mid = (lo + hi) // 2
        built = _page_response(mid)
        if built is None:
            lo = mid + 1
            continue
        if _bytes(built[1]) <= budget:
            best = built[1]
            lo = mid + 1
        else:
            hi = mid - 1
    if best is None:
        raise EngineError("content_budget_too_small")
    return best


_TARGET = {"path", "page_id"}
_NEW = {"title", "slug", "project", "type", "entity_category", "concept_domain"}
_CAS = {"expected_hash", "expected_absent"}
_FACT = {"entity", "fact_key", "value", "evidence", "valid_until", "project"}
_OPS = {
    "upsert_page": ({"content"}, _TARGET | _NEW | _CAS | {"frontmatter_patch", "aliases", "description",
                                                              "tier", "status", "superseded_by", "supersedes",
                                                              "contradicts", "extends"}),
    "append_bullet": ({"section", "content"}, _TARGET),
    "replace_section": ({"section", "content"}, _TARGET | {"expected_hash"}),
    "upsert_fact": ({"entity", "fact_key", "value"}, _TARGET | _NEW | _FACT | {"replaces_id", "aliases"}),
    "supersede_fact": ({"short_id", "value"}, _TARGET | {"evidence", "valid_until"}),
    "deprecate_fact": ({"short_id"}, _TARGET),
    "move_page": ({"target_path"}, _TARGET | {"expected_hash", "project", "update_links"}),
    "merge_pages": ({"from_pages", "content"}, _TARGET | {"expected_hash", "expected_source_hashes",
                        "update_links", "absorb_aliases", "frontmatter_patch", "aliases", "description", "tier",
                        "supersedes", "superseded_by", "contradicts", "extends", "related_objects"}),
    "ingest_raw": ({"path", "content"}, set()),
    "archive": ({"paths"}, {"reason", "attachments"}),
    "restore": ({"archive_id"}, set()),
}


def _string_list(value: Any) -> bool:
    return isinstance(value, list) and all(isinstance(item, str) and item.strip() for item in value)


class _OperationValidationError(EngineError):
    def __init__(self, payload: dict[str, object]) -> None:
        super().__init__(str(payload["code"]))
        self.payload = payload


def _validate_ops(ops: list[dict[str, Any]]) -> None:
    if len(_json(ops).encode()) > 2_000_000:
        raise EngineError("invalid_operations")
    for op in ops:
        kind = op.get("op")
        if not isinstance(kind, str) or kind not in _OPS:
            raise EngineError("invalid_operation")
        required, optional = _OPS[kind]
        fields = op.keys() - {"op"}
        allowed = required | optional
        if not required <= fields <= allowed:
            raise _OperationValidationError(invalid_operation_fields_error(
                kind, allowed=allowed, missing=required - fields, unknown=fields - allowed))
        for left, right, conflict in (
            ("path", "page_id", _TARGET <= fields),
            ("expected_absent", "expected_hash", _CAS <= fields),
            ("concept_domain", "entity_category", {"concept_domain", "entity_category"} <= fields),
            ("concept_domain", "type", "concept_domain" in fields and op.get("type") == "entity"),
            ("entity_category", "type", "entity_category" in fields and op.get("type") in ("concept", "knowledge")),
        ):
            if conflict:
                raise _OperationValidationError(conflicting_arguments_error((left, right)))
        if kind in {"archive", "restore", "move_page", "merge_pages"} and len(ops) != 1:
            raise EngineError("invalid_operations")
        if kind in {"move_page", "merge_pages", "append_bullet", "replace_section"} and not (_TARGET & fields):
            raise _OperationValidationError(invalid_operation_fields_error(kind, allowed=allowed, missing=_TARGET))
        invalid = set()
        for key in fields:
            value = op[key]
            if key == "paths":
                valid = bool(value) and _string_list(value)
            elif key == "frontmatter_patch":
                valid = isinstance(value, dict) and all(_valid_cognitive_field(name, item)
                                                        for name, item in value.items())
            elif key == "content" and kind in {"upsert_page", "merge_pages"}:
                try:
                    metadata = parse(value).metadata
                    valid = all(_valid_cognitive_field(name, item) for name, item in metadata.items())
                except (ValueError, yaml.YAMLError):
                    valid = False
            elif key == "from_pages":
                valid = (isinstance(value, list) and 1 <= len(value) <= 10
                         and all(isinstance(item, str) and item.strip()
                                 and (not item.startswith("P-") or bool(re.fullmatch(r"P-[0-9]+", item)))
                                 for item in value))
            elif key == "expected_source_hashes":
                valid = (isinstance(value, dict) and all(isinstance(name, str) and name.strip()
                         and (not name.startswith("P-") or bool(re.fullmatch(r"P-[0-9]+", name)))
                         and isinstance(item, str) and bool(re.fullmatch(r"[a-f0-9]{64}", item))
                         for name, item in value.items()))
            elif key in {"update_links", "absorb_aliases"}:
                valid = type(value) is bool
            elif key == "target_path":
                valid = isinstance(value, str) and bool(value.strip())
            elif key == "project" and kind == "move_page":
                valid = isinstance(value, str)
            elif key in {"supersedes", "contradicts", "extends", "related_objects"}:
                valid = _string_list(value)
            elif key == "tier":
                valid = isinstance(value, str) and value in {"model", "observation", "fact"}
            elif key == "status":
                valid = isinstance(value, str) and value in {"active", "superseded", "deprecated"}
            elif key in {"description", "superseded_by"}:
                valid = isinstance(value, str) and (key == "description" or bool(value.strip()))
            elif key == "aliases":
                valid = isinstance(value, list) and len(value) <= 50 and all(
                    isinstance(item, str) and item.strip() and len(item) <= 200 for item in value
                )
            elif key in {"entity_category", "concept_domain"}:
                valid = is_entity_category_slug(value)
            elif key == "attachments":
                valid = isinstance(value, dict) and all(isinstance(item, str) for item in value.values())
            elif key == "expected_absent":
                valid = value is True
            elif key == "expected_hash":
                valid = isinstance(value, str) and bool(re.fullmatch(r"[a-f0-9]{64}", value))
            elif key in {"page_id", "short_id", "replaces_id"}:
                prefix = "P" if key == "page_id" else "M"
                valid = isinstance(value, str) and bool(re.fullmatch(prefix + r"-[0-9]+", value))
            else:
                valid = isinstance(value, str) and (key == "content" or bool(value.strip()))
            if not valid:
                invalid.add(key)
        if invalid:
            raise _OperationValidationError(invalid_operation_fields_error(kind, allowed=allowed, invalid=invalid))


def _valid_cognitive_field(name: str, value: Any) -> bool:
    if name in {"supersedes", "contradicts", "extends", "related_objects"}:
        return _string_list(value)
    if name == "tier":
        return isinstance(value, str) and value in {"model", "observation", "fact"}
    if name == "status":
        return isinstance(value, str) and value in {"active", "superseded", "deprecated"}
    if name in {"description", "superseded_by"}:
        return value is None or isinstance(value, str) and (name == "description" or bool(value.strip()))
    if name in {"updated", "updated_at"}:
        if not isinstance(value, str):
            return False
        try:
            timestamp(value)
        except ValueError:
            return False
    return True


def _write_result(result: dict[str, Any], root: Path) -> CallToolResult:
    if result.get("status") == "confirmation_required":
        result["status"] = "needs_confirmation"
    return _result(result, root)


@mcp.tool(description=(
    "Proactively save durable decisions, environment conventions, or root causes. "
    "Atomic ops. upsert_page(content); append_bullet/replace_section(section,content); "
    "upsert_fact(entity,fact_key,value); move_page(target_path); merge_pages(from_pages,content); "
    "supersede_fact(short_id,value); deprecate_fact(short_id); ingest_raw(path,content); "
    "archive(paths); restore(archive_id). Existing pages use path or page_id. "
    "New pages use title/slug. Default paths use wiki/projects/<project>/ with project, "
    "wiki/entities/<category>/ with type=entity or entity_category (default systems), "
    "and wiki/concepts/ with an optional concept_domain otherwise. "
    "Use expected_hash or expected_absent for write preconditions. "
    "Optional page metadata includes aliases, tier and frontmatter_patch. "
    'Example move_page: {"op":"move_page","path":"wiki/global/old.md",'
    '"target_path":"wiki/concepts/old.md","update_links":true}. '
    'Example merge_pages: {"op":"merge_pages","path":"wiki/concepts/canonical.md",'
    '"from_pages":["wiki/global/source.md"],"content":"# Canonical with merged details."}. '
    "merge_pages content is the complete keeper page; from_pages accepts 1–10 paths or P-IDs. "
    "Lifecycle ops run alone and return plans requiring confirmation."
))
def wiki_upsert(
    ops: Annotated[list[dict[str, Any]], Field(min_length=1, max_length=20)] | None = None,
    vault: Vault = None,
    request_id: RequestID | None = None,
    confirm_plan_id: Identifier | None = None,
) -> CallToolResult:
    if ops is None and confirm_plan_id is None or request_id is not None and not request_id.strip():
        raise EngineError("validation_error")
    if ops is not None:
        try:
            _validate_ops(ops)
        except _OperationValidationError as exc:
            return _result(exc.payload)
    _, store = _engines(vault)
    return _write_result(store.execute(ops, request_id=request_id, confirm_plan_id=confirm_plan_id), store.root)


def _server_provenance() -> dict[str, object]:
    return {
        "version": RUNTIME_PROVENANCE.server_version,
        "revision": RUNTIME_PROVENANCE.revision or "unknown",
        "dirty": RUNTIME_PROVENANCE.dirty,
        "revision_source": RUNTIME_PROVENANCE.revision_source,
    }


@mcp.tool(
    description=(
        "List metadata in stable path order. Concurrent edits can shift offsets. "
        "Filter by path_prefix, project or type and use compact format for large inventories. "
        "To list projects, filter with path_prefix='wiki/projects' and type='project_index'."
    ),
    annotations=_READ,
)
def wiki_list(
    vault: Vault = None,
    scope: Scope = "active",
    path_prefix: str | None = None,
    project: str | None = None,
    type: str | None = None,
    tags: Annotated[list[str], Field(max_length=20)] | None = None,
    offset: Offset = 0,
    page_size: Annotated[int, Field(ge=1, le=200)] = 50,
    include_status: bool = False,
    format: Literal["compact", "json"] = "json",
) -> CallToolResult:
    _, store = _engines(vault)
    prefix = normalize_vault_relative(path_prefix.rstrip("/\\")) if path_prefix is not None else None
    payload = store.index.list_pages(scope, path_prefix=prefix, project=project, page_type=type,
                                     tags=tuple(tags or ()), offset=offset, page_size=page_size,
                                     include_status=include_status)
    if include_status and isinstance(payload.get("status"), dict):
        payload["status"]["server"] = _server_provenance()
        payload["status"]["entity_categories"] = list(store.entity_categories)
    if format == "json":
        return _result(payload, store.root)
    payload = _project(payload, store.root)
    items = payload["items"]
    next_offset = f", next_offset={payload['next_offset']}" if "next_offset" in payload else ""
    lines = [f"STATUS: OK ({len(items)} items, scope={payload['scope']}, offset={payload['offset']}{next_offset})"]
    if status := payload.get("status"):
        categories = ",".join(status["entity_categories"])
        lines.append(f"META: page_count={status['page_count']} index_fresh={status['index_fresh']} "
                     f"version={status['server']['version']} entity_categories={categories}")
    for item in items:
        page_type = " ".join(re.sub(r"[\x00-\x1f\x7f-\x9f]", " ", item.get("type") or "").split())
        labels = (item.get("archive_id") or item.get("page_id"), page_type,
                  (item.get("updated") or "")[:10])
        label = "|".join(value for value in labels if value)
        title = " ".join((item.get("title") or "").split())
        lines.append(f"[{label}] {item['path']} — {title}")
    return CallToolResult(content=[TextContent(type="text", text="\n".join(lines))])


@mcp.tool(description="Preview a spec mirror (sync needs project), apply an authorized plan, or discard it.")
def wiki_spec(
    mode: Mode,
    action: Literal["preview", "apply", "discard"],
    vault: Vault = None,
    source_root: str | None = None,
    project: str | None = None,
    exclude_paths: Annotated[list[str], Field(max_length=200)] | None = None,
    skip_placeholders: Annotated[
        bool | None,
        Field(description="Preview only. Skip empty and placeholder-only Markdown specs; defaults to false."),
    ] = None,
    confirm_plan_id: Identifier | None = None,
    request_id: RequestID | None = None,
) -> CallToolResult:
    present = {key for key, value in locals().items() if value is not None}
    if action == "preview":
        if present & {"confirm_plan_id", "request_id"} or not source_root or not Path(source_root).expanduser().is_absolute():
            raise EngineError("invalid_spec_request")
        if (mode == "sync" and not project) or (mode == "shared" and "project" in present):
            raise EngineError("invalid_spec_request")
        ops = [{"op": "spec", "mode": mode, "source_root": source_root,
                "exclude_paths": [path.rstrip("/\\") for path in exclude_paths or []],
                "skip_placeholders": bool(skip_placeholders),
                **({"project": project} if project else {})}]
        if len(_json(ops).encode()) > 2_000_000:
            raise EngineError("invalid_operations")
    else:
        if (present & {"source_root", "project", "exclude_paths", "skip_placeholders"} or confirm_plan_id is None
                or (action == "discard" and "request_id" in present)):
            raise EngineError("invalid_spec_request")
        ops = None
    _, store = _engines(vault)
    response = store.execute(
        ops, entry=f"wiki_spec:{mode}", preview=action == "preview", discard=action == "discard",
        confirm_plan_id=confirm_plan_id, request_id=request_id,
    )
    return _write_result(response, store.root)


_handlers.update((tool.__name__, tool) for tool in (wiki_recall, wiki_get, wiki_upsert, wiki_list, wiki_spec))


def main(*, parse_cli: bool = True) -> None:
    if parse_cli:
        argparse.ArgumentParser(prog="llm-wiki-mcp-server").parse_args()
    warmup()
    _initialize_config()
    mcp.run()


if __name__ == "__main__":
    main()
