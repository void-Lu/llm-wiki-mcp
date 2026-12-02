# 可选本地混合向量检索契约

## 1. Scope / Trigger

- 触发：修改 Query V2 的向量阶段、`VectorIndexStore` 生命周期、local BGE-M3 provider、`vector` CLI 或评测参数。
- 目标：默认关键词/图检索零额外依赖、零写入；只有显式 build/update 才加载本地模型并写入可重建缓存。
- `raw/` 是不可变来源；`include_raw_sources=false` 时 raw 内容不得参与 embedding、manifest、向量候选或结果。

## 2. Signatures

```python
def run_query_v2(
    vault_root: str | Path,
    question: str,
    ..., lexical_enabled: bool = True,
    ..., retrieval_mode: Literal["lexical", "vector", "hybrid"] = "hybrid",
) -> dict[str, Any]: ...

class VectorIndexStore:
    def status(self, records: Sequence[VectorRecord] | None = None, *, include_raw_sources: bool | None = None) -> dict[str, object]: ...
    def build(self, records: Sequence[VectorRecord], provider: VectorProvider, *, include_raw_sources: bool) -> dict[str, object]: ...
    def update(self, records: Sequence[VectorRecord], provider: VectorProvider, *, include_raw_sources: bool) -> dict[str, object]: ...
```

```text
llm-wiki-mcp vector status --vault <vault> [--model-path <local-model>]
llm-wiki-mcp vector build|update --vault <vault> --model-path <local-bge-m3>
```

### Public MCP runtime boundary

- `server.wiki_query` is the public MCP wrapper. It accepts a logical `vault`
  (or the configured `default_vault`) plus query semantics such as `scope`,
  `project`, `filters`, and `top_k`; it must not expose model, budget, raw
  policy, index-path, privacy, retention, archive, or purge overrides.
- At process startup, `ConfigRegistry` decodes the user config once and passes
  the resolved vault's typed retrieval/embedding/context snapshot to the
  internal Query V2 domain function. Ordinary query traffic must neither
  re-read `config.yaml` nor construct a configuration from raw YAML.
- `vault_root` and `vaultRoot` are temporary compatibility selectors. They use
  the shared tool vault resolver and return `deprecated_vault_root`; combining
  either with `vault` is `ambiguous_vault_selector`.
- `vector_config` is a temporary legacy compatibility field only. Its use
  returns `deprecated_vector_config`; new MCP clients configure local models
  through CLI config commands, not query calls.

## 3. Contracts

- 唯一 provider 是 `local_bge_m3`。`sentence-transformers` 只能位于 `vector` optional extra，并在 `LocalBgeM3Provider` 内 lazy import。
- 必须传入本地模型目录；加载时同时使用 `local_files_only=True`、`HF_HUB_OFFLINE=1`、`TRANSFORMERS_OFFLINE=1` 和 `trust_remote_code=False`。不实现外部 provider 或 query-time 下载。
- 默认 BGE-M3 `max_sequence_length=256`，并写进 provider `model_version` 身份。改变模型、维度、版本、raw 策略、corpus 或 schema 后，`update` 必须返回 `index_incompatible` 并要求 full build。
- index 位于 `.llm-wiki/vector-index/`，包含 `manifest.json` 与 `documents.jsonl`；schema v2 使用 `passage_id`、`page_path`、content hash、source kind、corpus 和归一化向量，绝不保存正文、绝对路径或凭据。
- 普通查询先进行词法和向量独立召回，再使用本次 immutable embedding/runtime settings 的
  `effective_rrf_k`（缺省 60）进行 RRF 融合，最后进行有界图扩展；lexical-only 保持默认 60。
  RRF 贡献按 `(rrf_k+1)` 缩放至 0–2 区间后叠加到已有 `fusion_score`（保留词法信号），图上限
  基数为 `max(fusion_score, keyword_score, vector_score)`。coverage fusion 也必须使用同一
  invocation value。向量检索设 `min_vector_score=0.5` 过滤弱匹配以控制无答案误命中率。
  `wiki_query_debug` 必须显示 lexical/vector rank、RRF 贡献和图贡献；普通响应只增加附加
  `pipeline` 信息。
- `vector_config` 不得接收 `api_key`、token、password、secret、authorization 或 access key；只允许本地模型与索引参数，并且仅用于兼容期。

## 4. Validation & Error Matrix

| 条件 | 行为 |
|---|---|
| 未安装 `vector` extra | `dependency_missing`；查询降级 |
| 本地模型不存在或未传 | `model_missing`；查询降级 |
| index 缺失、损坏或过期 | `index_missing` / `index_incompatible` / `index_stale`；查询零写入降级 |
| query 向量维度与 manifest 不同 | `index_incompatible` |
| `include_raw_sources` 变化 | stale/incompatible，必须 full build |
| build/update 过程中异常 | 保留旧 index；临时目录不替换活动目录 |

## 5. Good / Base / Bad Cases

- Good：显式 `vector build` 完成后，零词面重合的相关页可由向量候选加入，hybrid 通过 RRF 和图增强稳定排序。
- Base：默认配置或缺 index 时，返回原有关键词/图结果与结构化告警，vault 零写入。
- Bad：在 `wiki_query` 里调用 build/update、安装依赖、下载模型，或将 raw 正文/模型路径/凭据写入 index。

## 6. Tests Required

- fake provider 覆盖 build/status/update、内容哈希增量、删除、provider/raw 策略不兼容、相对路径和正文零落盘。
- query 覆盖独立零关键词召回、RRF debug、filter/raw 零泄漏、缺 index 零写入降级。
- evaluation fixture 必须比较 lexical/vector/hybrid，断言 hybrid Recall@10 严格提升，MRR/nDCG 不下降。
- core 安装的完整测试不得导入 `sentence_transformers`；真实 BGE-M3 测试必须显式安装 extra 并提供本地目录。

## 7. Wrong vs Correct

```python
# Wrong: query traffic has hidden模型下载、建库和写 vault 副作用。
if enable_vector:
    build_index_if_missing(vault_root)
    provider = SentenceTransformer("remote/model")

# Correct: query 只读取已经存在且 fresh 的本地 index，否则明确降级。
status = store.status(records, include_raw_sources=False)
if not status["ok"] or status["state"] != "fresh":
    return lexical_graph_result_with_warning(status["code"])
provider = LocalBgeM3Provider(local_model_path)
```

## 8. Scenario: Passage V2 与 SQLite Retrieval Store

### 1. Scope / Trigger

- 触发：修改 passage chunking、FTS、`VectorIndexStore`、`wiki_ingest` 或索引 CLI。

### 2. Signatures

```python
RetrievalIndexStore(vault_root, scope="active" | "archive")
store.build(store.iter_vault_pages())
store.update_page(page)
store.reconcile()
store.search_fts(query, limit=10)
ingest_file(vault_root=..., source_path=..., source_name=..., project=..., source_type=...)
```

### 3. Contracts

- Active FTS 位于 `.llm-wiki/retrieval.sqlite3`；archive 使用独立的
  `.llm-wiki/archive-index.sqlite3`，普通 query 只能打开 active store。
- Passage ID 由 chunk schema、page path、heading anchor、ordinal 和内容 hash 稳定派生。
- `LocalBgeM3Provider` 优先调用 `encode_document()` / `encode_query()`；兼容模型才退回 `encode()`。
- 查询只能读取已有 SQLite/JSONL 投影；build、update、reconcile、模型加载均属于显式维护或写入边界。
- `ContentCatalogService` 是独立的只读 metadata owner：list/get 只能读取对应
  active/raw/archive SQLite projection；缺 index 返回 `index_missing`，不得触发
  retrieval/vector build、source scan 或目录初始化。catalog 不得调用
  `page_candidates()`，也不得把 passages/body 混入 list response。

### 4. Validation & Error Matrix

| 条件 | 行为 |
|---|---|
| v1 manifest 或 chunk/provider/corpus 不匹配 | `index_incompatible`，要求 full build |
| 单文件不是普通文件 | `source_not_file` |
| FTS 写入失败 | 原 store 保持可用；写入结果标记 `stale` |
| raw chat 出现凭据 | 只对投影脱敏，原始 raw 不改写 |

### 5. Good / Base / Bad Cases

- Good：维护命令 staged-build FTS；单文件 ingest 只更新受影响的 page，向量标记 dirty。
- Base：store 缺失时兼容旧 vault 的首次维护路径；正常 query 不隐式建库。
- Bad：按 page 存 whole-document vector、让 archive records 进入 active vector store，或在 query 中扫描 corpus。

### 6. Tests Required

- 覆盖重复 chunk、代码/表格/列表、中文 bigram、redaction 双 hash、active/archive 隔离、原子失败保留旧 store。
- 覆盖 v1 拒绝、同页多 passage vector、document/query encode，以及 ingest 的 new/unchanged/modified 三条路径。

### 7. Wrong vs Correct

```python
# Wrong: query 时重扫 Markdown 并顺便建库。
pages = list(vault.glob("wiki/**/*.md"))
build_if_missing(pages)

# Correct: query 只消费已构建投影；维护路径才枚举 sources。
hits = RetrievalIndexStore(vault).search_fts(question)
```

## 9. Query cancellation and bounded execution

- Query V2 receives one `QueryCancellationContext` containing a monotonic
  deadline, cancel event, current stage and remaining budget. It must check
  `status`、`metadata`、`fts`、`vector`、`graph`、`fallback`、`context` and
  `telemetry` boundaries, and long batches must checkpoint at a fixed cadence.
- `QueryExecutionRegistry` owns a trusted per-vault concurrency bound. It uses
  daemon workers only, waits a finite cancellation grace period, and keeps a
  non-cooperative provider's slot occupied until that real worker exits. It
  must never describe cooperative cancellation as thread killing or use a
  non-daemon executor.
- `VectorProvider` context is keyword-only and optional for compatibility;
  local BGE checks before/after model load and encode and forwards remaining
  budget only to a backend that explicitly advertises a timeout/context.

### Implementation / Test Anchors

- `src/retrieval/query_cancellation.py:QueryCancellationContext`、
  `QueryExecutionRegistry`
- `src/retrieval/query_pipeline.py:run_query_v2`
- `src/retrieval/vector_provider.py:VectorProvider`、`LocalBgeM3Provider`
- `tests/retrieval/test_query_cancellation.py`、
  `tests/retrieval/test_query_execution_registry.py`
