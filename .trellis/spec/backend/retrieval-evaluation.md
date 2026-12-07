# Retrieval Evaluation and Query Candidate Limit

## Query V2 补充契约

- Query V2 报告必须记录 `scope`、实际 corpus、authority/lifecycle gate、fallback level/reasons、packed token 使用量，以及 cold/warm 与 ranking/packing 分离的延迟样本；缺少真实冻结数据或基线时报告必须标为 **unproven**，不得把 CI fixture 当作性能通过证据。
- 每个 ablation 应只切换一个信号（FTS/vector/hybrid、graph、fallback、legacy/compact），并保留 dataset revision、retrieval fingerprint 和 runtime provenance。
- CI fixture 至少覆盖 compact 正文不重复、scope=archive 物理隔离、history/formal authority、过滤不被 graph 绕过、raw fallback 只返回相关 chunk，以及凭据不进入 response/telemetry。

## Shared page filter predicate

```python
def page_matches_filters(
    frontmatter: Mapping[str, Any],
    source_kind: str,
    *,
    project: str | None = None,
    page_type: str | None = None,
    tags: Sequence[str] = (),
    path_prefix: str | None = None,
    page_path: str = "",
) -> bool: ...
```

- Query V2 and retrieval evaluation must call this production predicate rather
  than maintain separate metadata-filter implementations. `filter_type` and
  `filter_tags` are normalized to the public `type`/`tags` vocabulary before
  evaluation.
- Project comparison case-folds frontmatter values. Pages with no project
  metadata remain eligible, while an explicit conflicting project is rejected.
- Type matching uses frontmatter `type`, falling back to `source_kind`. Requested
  tags must be a subset of list/tuple metadata; scalar tag values never match.
- `path_prefix` normalizes both sides to POSIX vault-relative form and matches
  only the exact path or a descendant directory. `wiki/concepts` therefore does
  not match `wiki/concept-extras/`.
- `path_matches_prefix` is the shared boundary helper used by evaluator
  diagnostics; it must not be replaced by raw string-prefix checks.

### Implementation / Test Anchors

- `src/retrieval/metadata_filters.py:page_matches_filters`、`path_matches_prefix`
- `src/retrieval/query_shared.py:matches_request`、`snapshot_page_eligible`
- `src/retrieval/retrieval_eval.py:_results_match_filters`
- `tests/retrieval/test_query_candidate_eligibility.py`、`tests/retrieval/test_query_pipeline.py`、`tests/retrieval/test_retrieval_eval.py`

### Evaluation filter contract

- `normalize_evaluation_filter_contract` is the single pure evaluator boundary
  for public/legacy alias pairing. It returns the historical internal dataset
  projection, the public MCP projection, the `QueryFilters` projection, and
  the production `page_matches_filters` input together.
- `parse_evaluation_filters` remains the public compatibility facade and
  returns the historical internal shape; `_parse_filters` is only a legacy
  forwarding alias. Engine queries, MCP calls, and result diagnostics must
  consume the same contract rather than pairing aliases locally.
- The evaluator's MCP entrypoint uses a context-local immutable server
  resolution. It must never replace or restore the process-wide
  `CONFIG_REGISTRY`.

## 1. Scope / Trigger

- Trigger: changing `wiki_query` candidate defaults, adding an evaluation dataset,
  or extending the `retrieval-eval` CLI command.
- The evaluator establishes an observable baseline only. It must not change
  keyword, graph, or vector scoring, build indexes, or write to a vault.

## 2. Signatures

```python
DEFAULT_TOP_K = 10

def load_retrieval_dataset(
    dataset_path: str | Path,
    manifest_path: str | Path | None = None,
) -> RetrievalEvalDataset: ...

def run_retrieval_evaluation(
    vault_root: str | Path,
    dataset: RetrievalEvalDataset,
    *,
    top_k: int = DEFAULT_TOP_K,
    repeats: int = 1,
    measure_context_budget: bool = True,
    context_budget_case_limit: int | None = None,
    retrieval_mode: str = "lexical",
    vector_config: Mapping[str, Any] | None = None,
) -> dict[str, Any]: ...
```

```text
llm-wiki-mcp retrieval-eval
  --vault <vault-root> --dataset <cases.jsonl> --output-dir <directory>
  [--manifest <manifest.json>] [--top-k 10] [--repeats 1]
  [--context-budget-case-limit 1] [--no-context-budget]
```

## 3. Contracts

- `DEFAULT_TOP_K` is the only default source for the core query, debug query,
  MCP wrapper/decorated tool, and evaluation CLI. Explicit legal `top_k`
  values remain overrides.
- Case JSONL records use `schema_version=1`, `id`, `query`, `relevant`,
  `filters`, `answerable`, `language`, `tags`, and `notes`. Relevance grades
  are integers from 1 through 3; paths are normalized vault-relative POSIX
  paths.
- The sibling manifest records `schema_version`, `dataset_id`, `revision`,
  and a frozen non-negative `abstention_threshold`. `answerable=false` has no
  relevant paths.
- The runner calls public `wiki_query` with `include_content=false`, fixed
  dataset order, and `top_k=10`. Context-budget measurement is a separate
  optional query pass, so P95 query latency is not contaminated by packing.
  The CLI samples its leading case by default; `context_budget_case_limit`
  expands that sample and `None` measures every case.
- JSON and Markdown reports contain ranking metrics, filter correctness, P95,
  context-budget status, dataset revision, runtime provenance, and a hash made
  from relative wiki paths plus content hashes. Reports must not contain vault
  absolute paths or raw page bodies.
- Report writers apply a second output-boundary whitelist to every case
  `pipeline`, including legacy/external report mappings. They may retain only
  retrieval state, numeric counters, fallback reason codes, and counts; never
  persist `excerpt`, `source_pages`, `passage_id`, `evidence_fragments`,
  `confirmation_token`, raw body, or other evidence-bearing fields.
- Gold finalization must validate the case `schema_version` and normalize
  `filters` through the evaluator's public/legacy alias parser before writing
  `gold.jsonl`; a template that the evaluator loader would reject must not be
  materialized.
- Gold CLI commands return artifact filenames and summary metadata only. They
  must not echo absolute template, manifest, dataset, or vault paths.

## 4. Validation & Error Matrix

| Condition | Required result |
|---|---|
| Unsupported schema, empty dataset, invalid JSON | `unsupported_schema`, `dataset_empty`, or `case_invalid_json` |
| Grade outside 1–3, duplicate case ID, or invalid filter key | `invalid_grade`, `duplicate_case_id`, or `invalid_filters` |
| Relevant path escapes or is absent from the vault | `invalid_relevant_path` or `relevant_path_missing` |
| `answerable=false` has labels, or answerable case has none | `invalid_no_answer_case` or `missing_relevant_path` |
| A repeat produces a different ordered path list | `non_deterministic_ranking` |
| Empty no-answer result | Never count it as a false positive, including threshold `0` |
| Negative context-budget case limit | `invalid_context_budget_case_limit` |

## 5. Good / Base / Bad Cases

- Good: a CI fixture covers concept, project, entity, source index, Chinese,
  filters, and no-answer queries; repeats have identical rankings and all
  budget passes remain within the allocated total.
- Base: a real vault is unavailable. Run and verify the CI fixture, then keep
  the real 30–50-query dataset and baseline report explicitly unclaimed until
  a reviewed vault is supplied.
- Bad: copying raw documentation into the dataset, changing ranking weights to
  improve a metric, letting the evaluator refresh an index, or hard-coding a
  second `top_k` default.

## 6. Tests Required

- Hand-calculate Recall@10, MRR@10, and nDCG@10 against a small ranked list.
- Reject invalid grades, duplicate IDs, unsupported filters, and missing
  labeled paths.
- Run the fixture at least twice and assert stable rankings, filter correctness,
  no-answer false-positive behavior, provenance/fingerprint report fields, and
  no vault writes.
- Assert default queries return at most ten results, explicit `top_k=8`
  preserves the first eight paths and score breakdowns, and the context budget
  stays within its total.
- Assert core, debug, and decorated MCP tool signatures all default to ten;
  assert the CLI writes both report formats.

## 7. Wrong vs Correct

```python
# Wrong: reimplement the retrieval pipeline or mix context packing into latency.
result = local_keyword_score(vault, case.query)
elapsed = time_query_with_context_pack(result)

# Correct: exercise the public contract and measure packing separately.
result = wiki_query(vault, case.query, top_k=DEFAULT_TOP_K,
                    include_content=False, include_context_pack=False)
context_result = wiki_query(vault, case.query, top_k=DEFAULT_TOP_K,
                            include_content=False, include_context_pack=True)
```

## Scenario: Lexical-only quality evaluation and MCP contract gate

### 1. Scope / Trigger

- Trigger: adding or changing the non-vector retrieval-evaluation task, its JSONL
  filters, the MCP public adapter, or its frozen baseline gate.
- The evaluation path must remain read-only and must not create, update, or call
  an embedding provider/vector index. Existing vector evaluation compatibility
  is outside this new path and must remain unchanged.

### 2. Signatures

```python
def run_retrieval_evaluation(
    vault_root: str | Path,
    dataset: RetrievalEvalDataset,
    *,
    entrypoint: Literal["engine", "mcp"] = "engine",
    retrieval_mode: Literal["lexical", "vector", "hybrid"] = "lexical",
    ...,
) -> dict[str, Any]: ...

def evaluate_retrieval_gate(
    candidate: Mapping[str, Any],
    baseline: Mapping[str, Any],
    *,
    max_metric_regression: float = 0.02,
    max_latency_growth: float = 0.10,
    max_no_answer_false_positive_rate: float = 0.05,
) -> dict[str, Any]: ...
```

```text
llm-wiki-mcp retrieval-eval ...
  [--entrypoint engine|mcp] [--baseline-report <retrieval-eval.json>]
```

### 3. Contracts

- `entrypoint="mcp"` accepts only `retrieval_mode="lexical"`; it calls the
  public `server.wiki_query` boundary and records `entrypoint`,
  `retrieval_mode`, `vector_enabled=false`, and `telemetry_enabled=false`.
- Dataset filters accept the public vocabulary `project`, `type`, `tags`,
  `path_prefix`/`pathPrefix`; legacy `filter_type`/`filter_tags` are normalized
  to the same internal representation. A path prefix matches only the exact
  path or descendants, never a string-prefix sibling such as `foo-bar`.
- Ranking reports include page-deduplicated Recall/Precision/MRR/nDCG at
  `@1/@3/@5/@10` (or the requested `K`), macro and micro Recall/Precision,
  per-case metrics, and language/tag/scope slices.
- MCP public results must report lexical pipeline state and zero vector hits;
  empty successful results remain an explicit public no-result outcome. The
  adapter uses an in-memory configuration snapshot with telemetry disabled for
  the call and restores the process snapshot before returning; it must not
  create `state.sqlite3` in the evaluated vault.
- A baseline gate first requires equal dataset ID/revision, vault fingerprint,
  and ranking version. It then enforces Recall/nDCG regression <= 0.02,
  filter correctness = 1, no-answer false-positive rate <= 0.05, P95 growth
  <= 10%, lexical-only status, and measured context-budget compliance. Missing
  identity/metric evidence returns `status="unproven"`, not a pass.

### 4. Validation & Error Matrix

| Condition | Required result |
|---|---|
| MCP entrypoint with vector or hybrid mode | `mcp_requires_lexical` |
| MCP configuration enables embedding or disables lexical retrieval | `mcp_not_lexical`; do not call `wiki_query` |
| MCP response omits `retrieval_mode`, uses a non-lexical mode, omits `counters.vector_hits`, or reports non-zero vector hits | `mcp_not_lexical` |
| Dataset filter has unsupported/ambiguous alias or unsafe prefix | `invalid_filters` |
| Baseline JSON is unreadable or not an object | `baseline_invalid` |
| Baseline identity or required metric is absent/mismatched | Gate `status="unproven"` or failed identity check; never claim pass |
| Repeated ordered paths differ | `non_deterministic_ranking` |

### 5. Good / Base / Bad Cases

- Good: run lexical engine evaluation against an existing passage index, then
  run the same frozen cases through `server.wiki_query`; compare JSON reports
  with a same-corpus baseline and keep the fixture claim separate from a real
  vault claim.
- Base: use `--no-context-budget` only for exploratory reports; a baseline
  release gate must measure context budget for the engine entrypoint. MCP
  reports mark the public budget as not exposed rather than inventing a pack.
- Bad: pass a vector config through the MCP adapter, mutate the registry
  permanently, scan vault正文 to fill missing results, or treat a CI fixture as
  production quality evidence.

### 6. Tests Required

- Pure metric tests assert Precision, Recall, MRR, nDCG, page deduplication,
  multi-K output, macro/micro aggregates, and slice keys.
- Loader tests assert public filter aliases, path-prefix boundaries, invalid
  aliases, grade/path/answerability validation, and no raw正文 in reports.
- Engine tests assert lexical mode, no vector provider/index creation, stable
  repeated rankings, no telemetry state write, and separate context-budget
  sampling.
- MCP tests assert public vault resolution, scope/project/type/tags/path_prefix,
  empty/error responses, lexical pipeline state, zero vector hits, and registry
  restoration after the call; malformed or incomplete lexical pipeline state
  must be rejected.
- Gate tests assert identity mismatch/unproven, metric/latency threshold
  failures, filter/no-answer/context failures, and a passing frozen report.
- Report tests assert both the normal runner and direct legacy report mappings
  cannot persist evidence-bearing pipeline fields.

### 7. Wrong vs Correct

```python
# Wrong: mutate global settings permanently or bypass the public boundary.
server.CONFIG_REGISTRY = enable_embeddings_for(vault)
result = run_query_v2(vault, case.query)

# Correct: keep the MCP call public, use a temporary lexical/read-only snapshot,
# restore it in finally, and reject any non-lexical pipeline evidence.
previous = server.CONFIG_REGISTRY
try:
    server.CONFIG_REGISTRY = lexical_snapshot_without_telemetry(previous, vault)
    result = server.wiki_query(question=case.query, vault_root=str(vault))
finally:
    server.CONFIG_REGISTRY = previous
assert result["pipeline"]["retrieval_mode"] == "lexical"
```

## 8. Lexical and Graph Ranking Experiments

> Passage retrieval maintenance is outside evaluator ownership. The evaluator
> may read an existing `RetrievalIndexStore`, but must never call its build,
> update, reconcile, or vector lifecycle methods; record its returned
> fingerprint in comparison evidence.

### 1. Scope / Trigger

- Trigger: changing lexical scoring, graph expansion, fusion, or debug ranking output.
- Keep one frozen dataset revision, vault fingerprint, `top_k`, and evaluator parameters for baseline, candidate, and every ablation.

### 2. Signatures

```python
def wiki_query_debug(..., top_k: int = DEFAULT_TOP_K, max_graph_hops: int = 2) -> dict[str, Any]: ...
```

### 3. Contracts

- Ordinary `wiki_query` retains its result schema; detailed scoring is returned only by `wiki_query_debug` under `ranking_debug`.
- Each debug result records lexical fields/exact matches, graph contribution/reasons, fusion total, and final rank.
- Rank with `(-rounded_total_score, normalized_relative_path)`. Graph expansion must retain the filtered candidate set and cap hops, per-seed fan-out, and cumulative contribution.
- Score-driven adaptive expansion keeps the requested base `top_k`, but every additional page must satisfy both the boundary-relative score threshold (`ADAPTIVE_SCORE_RATIO`) and the global score floor (`MAX_ADAPTIVE_SCORE_RATIO`) relative to the highest-ranked page. A candidate below the global floor must not be added even when it is close to the `top_k` boundary.

### 4. Validation & Error Matrix

| Condition | Required result |
|---|---|
| Candidate fingerprint or dataset revision differs from baseline | Preserve the report, but do not claim a passing comparison |
| Ranking is tied after fixed-precision rounding | Sort by normalized relative path |
| Normal query builds debug traces | Invalid: restrict trace construction to `wiki_query_debug` |

### 5. Good / Base / Bad Cases

- Good: one isolated signal improves Recall@10 without lowering MRR/nDCG, filter correctness, no-answer behavior, or P95; an ablation proves the contribution.
- Base: an ablation leaves quality unchanged; document it and do not retain an unused scoring knob.
- Bad: combine weights before measuring them, let graph expansion bypass filters, or discard a slow-run report instead of retaining it beside final rerun evidence.

### 6. Tests Required

- Assert stable ties, graph caps, filter preservation, and `wiki_query_debug` contribution fields.
- Assert adaptive expansion rejects candidates below the global score floor when they still pass the boundary-relative threshold, while retaining candidates above both thresholds.
- Run frozen baseline/candidate plus isolated ablations; retain per-case comparisons, P95, context budget, and fingerprint evidence.

### 7. Wrong vs Correct

```python
# Wrong: normal traffic pays for full debug traces.
graph_reasons = build_reasons_for_every_candidate(scored)

# Correct: only the debug entry point exposes scoring traces.
if debug:
    graph_reasons = build_reasons_for_selected_results(selected)
```

## Scenario: Strict Lexical Recovery for Multilingual Questions

### 1. Scope / Trigger

- Trigger: modifying lexical normalization, `RetrievalIndexStore.search_fts`, or Query V2's zero-result recovery.
- This applies to a natural-language question in any language, where strict AND matching would otherwise require every question term to exist in the source document.

### 2. Signatures

```python
def fts_query(text: str) -> str: ...
def relaxed_fts_query(text: str) -> str: ...
def qualified_code_fts_query(text: str) -> str: ...

def search_fts(
    query: str, *, mode: Literal["strict", "relaxed", "qualified_code", "identifier_phrase", "raw_prefix"] = "strict",
    limit: int = 10, project: str | None = None, page_type: str | None = None,
    tags: list[str] | None = None,
) -> list[PassageHit]: ...
```

### 3. Contracts

- `strict` remains the default AND query for every ordinary FTS call; no normal successful query is widened.
- Stage one queries the active corpus in strict/vector/title/graph order, then performs bounded active `relaxed` recovery when strict recall is empty. Its authority order is `formal > project > raw_chat`; reference/raw source files are not active candidates. Any eligible Wiki result from this complete stage stops raw recovery: the raw store is not opened, queried, or mixed into the response.
- Only when the complete active Wiki stage has no eligible result and the effective scope is `knowledge` or `all` may Query V2 open the dedicated raw FTS store. A fresh raw projection tries strict matching first, then `qualified_code`, `identifier_phrase`, bounded `raw_prefix`, and finally raw `relaxed` recovery. Every raw attempt applies project/type/tag filters and never scans raw files at query time.
- `raw_prefix` may append `*` only to normalized Latin/code tokens whose length is at least three (`"term"*`). CJK and shorter Latin tokens remain exact; arbitrary substring forms such as `*term*` are forbidden.
- Recovery ranking combines the FTS score with bounded raw title, heading/anchor, and complete short-phrase signals. Raw candidate passages are page-deduplicated before final `top_k` selection, and raw paths remain unique even when multiple passages match one source file.
- The response records `pipeline.lexical.mode` (`strict`, `qualified_code`, `identifier_phrase`, `raw_prefix`, or `relaxed`) and keeps strict, relaxed, and raw hit counts separate. Raw passages use `raw_evidence` and raw results use `source_kind="raw"`.

### 4. Validation & Error Matrix

| Condition | Required result |
|---|---|
| FTS mode is not one of the internal supported values | `invalid_fts_mode` |
| Strict raw query misses a qualified identifier | Retry only the extracted code segments with AND semantics |
| Active strict/vector/title/graph matching selects nothing | Run active relaxed FTS, then reapply all eligibility gates before opening raw |
| Active Wiki recovery selects nothing and scope is `knowledge` or `all` | Check raw status; query raw only when the projection is `fresh` |
| Raw index is missing, corrupt, or stale | Preserve `ok`/`no_results`, add `raw_index_missing`/`raw_index_corrupt`/`raw_index_stale`, and do not scan `raw/` |
| Relaxed FTS returns multiple passages from one file | Return the highest matching passage once per path |
| A compact identifier is split by spaces in the query | Prefer the title containing its concatenated form over body-only candidates |

### 5. Good / Base / Bad Cases

- Good: `N/record模块有哪些方法？` returns the official `N/record Module` raw source in `qualified_code` mode when the active Wiki stage is empty; a Wiki relaxed hit for the same question blocks raw access and remains the only result.
- Base: a fully matched English query remains in `strict` mode and preserves its existing rank and response shape.
- Bad: applying OR matching before strict retrieval, treating every Latin term as a raw-code identifier, leaking source-index pages through recovery, or returning duplicate raw document paths.

### 6. Tests Required

- Cover Chinese questions containing both `N/record` and `N/search`, asserting raw fallback, `qualified_code` mode, and the expected official path.
- Cover Chinese and English questions whose strict query misses but whose raw reference page is recovered through raw `qualified_code`, `identifier_phrase`, `raw_prefix`, or `relaxed` mode only after active Wiki recovery is empty.
- Assert a Wiki relaxed result prevents raw store access, strict and relaxed counters remain distinguishable, raw project/type filters still hold, raw sources are never read from the filesystem during query, and multi-passage raw files appear once.

### 7. Wrong vs Correct

```python
# Wrong: widen every query and allow generic question words to dominate ranking.
hits = store.search_fts(question, mode="relaxed")

# Correct: finish active Wiki recovery before opening the isolated raw store.
active_hits = store.search_fts(question)
if not active_hits:
    active_hits = store.search_fts(question, mode="relaxed")
raw_hits = []
if not active_hits:
    raw_hits = raw_store.search_fts(question)
    if not raw_hits:
        raw_hits = raw_store.search_fts(question, mode="raw_prefix")
    if not raw_hits:
        raw_hits = raw_store.search_fts(question, mode="relaxed")
```

## Scenario: Active、Raw 与 Legacy 语料边界

### 1. Scope / Trigger

- Trigger：修改 `RetrievalIndexStore.eligible_path`、Query V2 的跨 store fallback，或 legacy migration 的产物路径。
- 本场景定义活动检索、raw 恢复和归档检索的物理 corpus 边界；它不改变各 store 内既有的排序算法。

### 2. Signatures

```python
def eligible_path(self, relative_path: str, scope: str) -> bool: ...
def run_query_v2(...) -> dict[str, Any]: ...
```

### 3. Contracts

- `scope=active` 只包含正式 Wiki、project/entity 页面以及当前 `raw/sources/chat/**`；
  `wiki/sources/**`、`wiki/archives/**` 和 `raw/sources/chat/legacy/**` 必须被排除。
  其他 `raw/sources/**` 只能由 raw store 在第二阶段检索。
- `scope=raw` 只包含非 chat 的 `raw/sources/**`。`scope=archive` 只包含已提交的
  `archives/bundles/**`，不得以残留的 raw 或 active 文件作为归档替代。
- Query V2 必须在 pipeline 中记录
  `active:formal>project>raw_chat;fallback:wiki_relaxed>raw`，使
  响应中的权威顺序与实际 store 调用顺序一致。
- legacy 会话是归档迁移对象，不是 `history` 的常规活动语料；即使旧路径因中断暂留，也不得穿透 active 或 raw eligibility gate。

### 4. Validation & Error Matrix

| 条件 | 稳定结果 |
| --- | --- |
| 当前 raw chat 路径 | 可作为 active 的最低权威活动候选 |
| 非 chat raw reference 路径 | 仅能在第二阶段 raw store 出现 |
| `wiki/sources/**` 残留 | active、raw 和默认 all 查询均不返回；等待一次性 archive utility 处理 |
| `raw/sources/chat/legacy/**` 残留 | active/raw 查询均不返回；等待归档迁移处理 |
| archive scope 查询 | 仅从已提交的 archive bundle projection 返回 |

### 5. Good / Base / Bad Cases

- Good：active Wiki 完整阶段为空时，第二阶段可从英文 raw reference 找到 `Location` 的 `-103`；若 Wiki relaxed 已有可接受结果，则不启动 raw fallback。
- Base：阶段一命中正式文档时，保持现有结果，不启动 raw fallback。
- Bad：把 `raw/sources/references/**` 加入 active index，或把 legacy snapshot 视为普通 `raw_chat`。

### 6. Tests Required

- 覆盖 active relaxed 命中阻止 raw、以及 active 完整为空后 raw reference 的 exact/qualified/prefix/relaxed recovery。
- 覆盖当前 raw chat 可被 active 检索，而 `raw/sources/chat/legacy/**` 在 `scope=all` 下也不可见。
- 断言 pipeline authority 文本、各阶段 hit count 和返回路径与实际调用顺序一致。

### 7. Wrong vs Correct

```python
# 错误：所有 raw 路径都成为活动历史，legacy 也重新进入常规召回。
return path.startswith("raw/sources/")

# 正确：活动 formal/project/chat、第二阶段 raw/reference 与 archive 明确分离。
if scope == "raw":
    return path.startswith("raw/sources/") and not path.startswith("raw/sources/chat/")
return (
    path.startswith("raw/sources/chat/")
    and not path.startswith("raw/sources/chat/legacy/")
    and not path.startswith("wiki/sources/")
)
```

## Scenario: Explicit No-Result Tool Boundary

### 1. Scope / Trigger

- Trigger: changing Query V2 result serialization, the legacy query adapter, or the public `wiki_query` MCP wrapper.
- The caller must receive an explicit indexed-retrieval outcome. It must not compensate for an empty result by fetching the web or scanning Wiki/raw source files.

### 2. Signatures

```python
def run_query_v2(...) -> dict[str, Any]: ...
def wiki_query(...) -> dict[str, Any]: ...
```

### 3. Contracts

- Query-time evidence comes only from existing active/archive/raw SQLite projections and an already-built local vector index. Query code must never walk `wiki/` or `raw/` source files, refresh an index, or make a network request.
- A completed query with no eligible indexed evidence returns `ok: true`, `code: "no_results"`, `message: "No indexed documentation matched the query."`, and `results: []`.
- An unavailable active index is not a semantic no-result. Return the concrete index status code (for example, `index_missing`), an explanation that the query was not executed, an empty result list, and the existing structured pipeline warning.
- The public MCP wrapper applies the explicit no-result payload to the Query V2 output. The canonical non-empty response places each returned page body directly in `results`; adaptive expansion beyond `top_k` is exposed as metadata-only `additional_results`. The packing budget is top-level under `budget`, and `context_pack`/legacy response formatting are not part of the public contract.
- `pipeline.discovery` and `pipeline.batch` are emitted only when discovery is requested or produces an outcome; ordinary queries do not carry empty discovery payloads.

### 4. Validation & Error Matrix

| Condition | Required result |
|---|---|
| All eligible indexed retrieval stages return no evidence | `ok=true`, `code=no_results`, empty `results`; perform no external or source-file fallback |
| Active index is missing, stale, or incompatible | Concrete index code and `index_unavailable` pipeline reason; do not label it `no_results` |
| At least one eligible document is selected | Omit the no-result code/message and return the normal result schema |
| A caller needs information after `no_results` | Report the no-result outcome; do not browse or bypass the retrieval boundary |

### 5. Good / Base / Bad Cases

- Good: an unmatched query returns `no_results`, allowing the caller to ask for a different query or an explicit indexing action.
- Base: a raw index is unavailable after active retrieval misses; return the raw index warning and, if the active relaxed stage is also empty, `no_results` without reading raw files.
- Bad: treating `results: []` as authorization to use a web search, invoke a different information tool, or call `Path.read_text()` on the vault.

### 6. Tests Required

- Assert an indexed-but-unmatched Query V2 call returns `ok=true`, `code=no_results`, the stable message, and an empty list while a `Path.read_text` guard proves no source scan occurred.
- Assert an unavailable active index returns its concrete status code and does not claim semantic no-results.
- Assert a protocol-level `wiki_query` call receives the same explicit no-result outcome when the underlying query adapter returns an empty successful result.

### 7. Wrong vs Correct

```python
# Wrong: use an empty Wiki response as permission to leave the tool boundary.
if not result["results"]:
    return browse_web_or_scan_vault(question)

# Correct: preserve the evidence boundary and make absence explicit.
if not result["results"]:
    return {**result, "code": "no_results", "message": "No indexed documentation matched the query."}
```

## Scenario: Qualified Identifier Batch Retrieval

### 1. Scope / Trigger

- Trigger: changing Query V2 discovery of same-page entity enumerations,
  qualified-identifier parsing, or per-entity batch retrieval.
- The feature is a query-time projection over existing SQLite indexes. It must
  not scan raw files, refresh an index, recurse into another query stage, or
  change the ordinary single-entity result path.

Entity batch 的 active/raw metadata 必须来自本次 `run_query_v2` 已捕获的不可变
`QueryCorpusSnapshot`；每个物理 store 在一次调用中最多 capture 一次。候选 FTS 仍由
`RetrievalIndexStore` 提供，snapshot 只负责 metadata/eligibility 视图，不替代搜索或读取正文。

### 2. Signatures

```python
def parse_qualified_identifier(value: str) -> QualifiedIdentifier | None: ...
def extract_qualified_identifiers(text: str) -> list[QualifiedIdentifier]: ...
def search_qualified_identifier(
    identifier: QualifiedIdentifier,
    *,
    limit: int = 80,
    project: str | None = None,
    page_type: str | None = None,
    tags: list[str] | None = None,
) -> list[PassageHit]: ...
def run_query_v2(..., confirmation_token: str | None = None) -> dict[str, Any]: ...
```

### 3. Contracts

- `N/auth`, `N auth`, `Nauth`, `N-auth`, `N_auth` and case variants resolve to
  one canonical identifier (`n/auth`); the same parser is used for other
  `prefix/name` identifiers and preserves separators inside the name.
- Discovery only accepts at least two candidates from structured evidence on
  one page/group: a list, table, same-level heading set, or numbered section.
  Prose mentions, examples, and scattered names are not batch triggers.
- Stage-one evidence is returned under `pipeline.discovery`; discovered pages
  remain evidence and do not displace entity results. Batch output is separate
  under `pipeline.batch` and follows discovery order.
- Each entity owns an independent bounded candidate pool. The selector uses
  local normalized scores, score plateaus/drops, and a minimum relevance
  threshold; it must not reuse the global raw fallback cap as a batch-wide
  quota. Results expose `primary`, `alternatives`, `evidence`,
  `selection_confidence`, `needs_review`, and `shared_source`.
- Scope, project, filters, budget, and retrieval mode are inherited by every
  entity query. `scope=raw` uses the qualified/alias FTS path directly, while
  raw query-time behavior remains read-only and source-file-free.
- Batches are finite: at most 40 entities execute per request, with bounded
  concurrency and deterministic output order. More entities return
  `confirmation_required` before any batch query; a valid request-bound token
  continues at the next offset in a later batch.

### 4. Validation & Error Matrix

| Condition | Required result |
|---|---|
| Fewer than two structured same-page candidates | `batch.status=not_triggered`; preserve ordinary results |
| More than 40 entities without a valid token | `batch.status=confirmation_required`; execute no entity query |
| One entity has no eligible candidate | Per-entity `unresolved`; other entities continue |
| One entity query raises | Per-entity `error`; overall status is `partial` when applicable |
| Close scores or conflicting source kinds | Return candidates with `needs_review=true` and lower confidence |
| Raw projection missing/stale | Preserve existing raw warning/status; never read source files |
| Repeated/invalid continuation token | `confirmation_required` or `invalid_confirmation_token`; do not broaden the request |

### 5. Good / Base / Bad Cases

- Good: a structured catalog enumerates `N/auth`, `N/record`, and `N/search`;
  each entity receives its own local search and the catalog page is retained
  in discovery evidence.
- Base: a normal question or a prose page names two APIs without a structured
  enumeration; no batch is triggered and the existing response is unchanged.
- Bad: build one global FTS expression for all entities, let the first 160 raw
  passages starve later entities, scan the raw tree, or recursively trigger a
  third retrieval stage.

### 6. Tests Required

- Assert all identifier spellings canonicalize identically and that generic
  prefixes/names do not split ordinary prose into false identifiers.
- Assert structured list/table/heading discovery, prose non-trigger behavior,
  discovery evidence separation, deterministic entity order, and inherited
  scope/project/filter/mode values.
- Assert local adaptive selection for plateaus, drops, low relevance,
  ambiguity, shared sources, partial failures, and the 40-entity confirmation
  boundary; assert confirmation occurs before any entity search.
- Assert the 24-short-entity versus 160+-sample-page raw fixture keeps each
  official entity page in its own candidate pool and records raw hit counters.

### 7. Wrong vs Correct

```python
# Wrong: one global pool lets common sample pages consume the entity quota.
hits = raw_store.search_fts("N/auth N/record N/search", limit=160)
results = select_first_entities_from_global_pool(hits)

# Correct: enumerate first, then search and select independently per entity.
entities = discover_structured_entities(stage_one_hits)
results = run_entity_batch(entities, inherited_scope, inherited_filters)
```

### 8. Enumeration discovery and multilingual recovery

- `prefix/*` is a query-time namespace discovery directive, not an ordinary FTS
  prefix token and not a business-specific module list. Its entity expansion
  must come from existing indexed catalog/overview evidence.
- A mixed CJK/Latin question may use a Latin-only discovery pass after strict
  AND misses; CJK bigrams must not be required in the English raw passage. The
  pass still inherits scope, project, type, tag, lifecycle and source-index
  gates.
- Automatic compact extraction is conservative. A complete compact token such
  as `Nauth` may resolve to `n/auth`, but ordinary CamelCase/prose such as
  `NetSuite` must not become `net/suite`. Explicit slash, space, hyphen and
  underscore forms remain authoritative.
- Qualified entity names may contain nested slash segments, for example
  `N/crypto/certificate`, `N/ui/serverWidget`, or
  `N/task/accounting/recognition`. Canonicalization preserves the full path,
  and the FTS recovery query treats each segment as an independent lexical
  signal. Slash matching is kept separate from space/hyphen/underscore alias
  matching so a connector such as `and N/search` cannot swallow the next
  entity.
- Relaxed OR hits are recall input only. They cannot become a discovery seed
  until title/path/heading or same-page structured enumeration evidence
  validates the catalog candidate. Path/graph expansion must not use a broad
  unrelated passage as its seed, and the existing Wiki graph must not be
  assumed to contain raw projection pages.
- When metadata scoring produces a bounded catalog/overview candidate set, that
  set is authoritative for discovery source pages; the original broad FTS page
  pool is only a fallback when metadata produces no candidate. Re-merging the
  unfiltered FTS pool after metadata filtering can reintroduce unrelated raw
  pages and must not be used.
- Raw Markdown tables may be flattened and split at arbitrary passage
  boundaries. Discovery parsing may skip a leading continuation fragment and
  should prefer a multi-row table group over same-page explanatory bullets,
  samples, or entry-point prose. A page with no multi-row table may still use
  a structured list or heading group as its fallback enumeration evidence.
- `expansion_suggestions` remains a lexical vocabulary hint. Discovered
  entities, evidence and batch status belong under `pipeline.discovery` and
  `pipeline.batch` so an upper agent can distinguish a missing term from a
  pending entity query.
- Discovery entities remain outside the ordinary `results` ranking pool. If
  `results` is empty but discovery found entities or batch produced a state,
  Query V2 returns `code: "discovery_only"`; `code: "no_results"` is reserved
  for an empty indexed outcome with no discovery/batch evidence. The public
  MCP adapter must preserve this distinction.

#### Required regressions

- Public discovery projection removes passage_id, evidence excerpt and
  evidence_fragments from candidate summaries while retaining the internal
  evidence needed by batch/confirmation. The public candidate list is capped
  at 40 items and the complete discovery JSON is capped at 128 KiB measured
  as UTF-8 bytes; total_count, returned_count and truncated are required.
- A single explicit qualified target is a member/target query boundary and
  must not upgrade into unbounded discovery merely because generic listing
  words appear. Namespace wildcard/list/catalog queries remain discovery;
  explanatory wildcard questions remain ordinary retrieval.
- English and Chinese listing queries find a catalog/overview page and then
  execute per-entity batch retrieval without adding raw files or index data.
- `N/*`, the five supported boundary spellings and case variants normalize as
  expected; `NetSuite` and ordinary script-type prose do not generate a false
  multi-token qualified-code query.
- Nested slash identifiers are extracted, canonicalized, discovered from
  structured catalogs, and resolved through independent per-entity queries.
- A generic high-score relaxed result without structured same-page evidence does
  not trigger discovery or graph expansion.

## Scenario: Content Catalog Read Surface and Tool-Selection Gate

### 1. Scope / Trigger

- Trigger: adding or changing `ContentCatalogService`, `wiki_list`, `wiki_get`,
  `ContentRefV1`, or their pagination/error contract.
- This scenario does not change `wiki_query` relevance; catalog enumeration and
  exact reads are evaluated as a separate public surface.

### 2. Contracts

- Public query hits that are readable through the catalog carry canonical
  content_ref values. The server maps active/history/knowledge to active,
  raw to raw, and archive to archive, using the catalog kind rules; it never
  guesses a reference from an unrelated path or canonical identifier.
- wiki_get remains metadata/single-page compatible when no total budget is
  supplied. With max_total_bytes it automatically consumes body cursors,
  preserves the 16 KiB page cap, uses a 64 KiB recommended total and a
  256 KiB hard total, and reports explicit truncation.
- `wiki_list` reads one existing read-only SQLite scope and only `pages` metadata;
  it never opens source files, joins `passages`, calls `page_candidates()`, or
  builds a missing index.
- `wiki_get` accepts only a versioned opaque content reference. Metadata is the
  default; body reads require a server-bounded UTF-8 budget. Body cursors bind
  the content hash, and archive reads must pass manifest/payload verification.
- A frozen gold/calibration/holdout set records intended tool, required fields,
  schema-valid status, severe read/write or scope mistakes, tool-call count and
  tool-token count. Baseline and candidate use identical prompts and holdout
  revision; no temporary profile may hide a failing candidate.

### 3. Release Gate

- Holdout correct selection is at least 95%, is no worse than the action-style
  baseline by 2 percentage points, has zero severe mistakes, and schema-valid
  rate is not below baseline. The raw per-case result and aggregate are kept
  beside the claim; absent real model evidence the gate is explicitly unclaimed.

## Scenario: Query-to-read references and bounded body paging

### 1. Scope / Trigger

- Trigger: changing public Query V2 hit projection, discovery candidate
  serialization, `ContentRefV1`, or `wiki_get` body pagination.
- The server owns the cross-layer projection; `run_query_v2` remains independent
  of logical vault configuration and must not synthesize read references.

### 2. Signatures

```python
def content_ref_for_query_hit(
    logical_vault: str,
    *,
    path: str,
    source_kind: str | None = None,
    corpus: str | None = None,
) -> str | None: ...

def wiki_get(
    content_ref: str | None = None,
    *,
    max_total_bytes: int | None = None,
    maxTotalBytes: int | None = None,
    cursor: str | None = None,
) -> dict[str, object]: ...
```

### 3. Contracts

- `results`, `additional_results`, batch `primary` and `alternatives` carry a
  canonical `content_ref` when their hit has a safe vault-relative readable
  identity. Discovery summaries never fabricate one.
- Discovery summaries contain only `canonical_id`, `aliases`, and evidence
  `path`/`heading`; internal evidence remains available to batch/confirmation.
  The public list is at most 40 candidates and the compact UTF-8 JSON projection
  is at most 128 KiB with deterministic `total_count`, `returned_count`, and
  `truncated`.
- `max_total_bytes`/`maxTotalBytes` opts into ordered body-cursor consumption;
  omission keeps legacy metadata/single-page behavior. Each page is at most
  16 KiB, the recommended total is 64 KiB, and the hard total is 256 KiB.

### 4. Validation & Error Matrix

| Condition | Required result |
|---|---|
| unsafe or absolute query-hit path | omit `content_ref`; never guess another identity |
| `max_total_bytes` above 256 KiB at the MCP boundary | clamp and warn with `total_body_budget_clamped` |
| body cursor/hash/scope/vault mismatch | stable catalog error; no partial mixed-version body |
| valid total budget with remaining body | concatenate ordered pages and return `next_body_cursor` only when truncated |
| explanatory wildcard or one explicit member target | ordinary retrieval; do not enumerate unbounded discovery |

### 5. Good / Base / Bad Cases

- Good: a query result passes its canonical reference directly to `wiki_get`
  with `max_total_bytes`, and the server reads stable body pages in order.
- Base: an old caller omits the total budget and receives the existing single
  page response; a truncated discovery list remains `discovery_only` when its
  internal candidate set is non-empty.
- Bad: derive a reference from `canonical_id`, put a body cursor in
  `content_ref`, or return all internal excerpts in the default discovery payload.

### 6. Tests Required

- Assert discovery candidate count/UTF-8 size/fields and preservation of
  internal evidence; include a sanitized 673 KiB-class JSON fixture and a
  path/heading/canonical-id small projection.
- Assert active/history/knowledge, raw, and archive hit mapping, batch
  primary/alternatives, unsafe-path omission, and direct `wiki_get` acceptance.
- Assert legacy single-page reads, automatic paging, resume, 64 KiB/256 KiB
  budgets, camelCase alias, clamp warning, and stale/hash/scope error behavior.

### 7. Wrong vs Correct

```python
# Wrong: infer a catalog identity from a business identifier or cursor.
content_ref = encode_ref(vault, "active", "page", canonical_id)
content_ref = cursor

# Correct: use the actual safe hit identity, then let the catalog validate it.
content_ref = content_ref_for_query_hit(vault, path=hit["path"], corpus=hit.get("corpus"))
page = wiki_get(content_ref=content_ref, max_total_bytes=64 * 1024)
```

## Scenario: Cooperative query cancellation and capacity

### 1. Scope / Trigger

- Trigger: changing query timeout, provider execution, query telemetry, or
  runtime capacity settings.

### 2. Contracts

- A query has one monotonic deadline and one cancellation context shared across
  all stages. Once a checkpoint raises, later stages must not run.
- Capacity is bounded by trusted runtime settings. A timeout sets the cancel
  event, waits only the configured grace period, and returns `query_timeout`
  with `cancelled_stage` and `worker_state`; an ignored event reports
  `cancellation_pending` and retains the slot until the worker exits.
- Completion/timeout/cancel races have one terminal telemetry row. Timeout and
  cancellation rows have no query body and no successful passage IDs.

### 3. Tests Required

- Use a fake monotonic clock, barriers and cooperative/non-cooperative fake
  providers to prove stage boundaries, capacity exhaustion, slot recovery and
  finish-once telemetry. The test must assert that no non-daemon executor or
  forced thread termination is introduced.

### 4. Implementation / Test Anchors

- `src/retrieval/query_cancellation.py:QueryCancellationContext`、
  `QueryExecutionRegistry`
- `src/retrieval/query_pipeline.py:run_query_v2`
- `src/retrieval/query_telemetry.py:QueryTelemetry.finish_once`
- `tests/retrieval/test_query_cancellation.py`、
  `tests/retrieval/test_query_execution_registry.py`、
  `tests/retrieval/test_query_telemetry.py`
