# 运行配置与 MCP 工具契约

## Scope / Trigger

- 触发：修改 `runtime_config.py`、普通 MCP tool wrapper、配置 CLI、`wiki_status`
  或向量查询配置边界。
- 目标：用户 YAML 只在 `ConfigRegistry.from_file()` 边界被解码为不可变类型化快照；
  普通 MCP 请求只消费快照，不能读写或覆盖运行配置。`server.main()` 启动进程时可调用
  `ensure_default_vault()`：仅当既无 `default_vault` 也无 `LLM_WIKI_VAULT_ROOT` 时自动创建
  默认目录（`~/Documents/llm-wiki-vault`）、写入初始 `config.yaml` 并在 Windows 上持久化
  用户级 `LLM_WIKI_VAULT_ROOT`，再加载不可变快照；已有用户配置时原样沿用，绝不覆盖。
  CLI 额外提供 `init`（支持无参一键创建与自动 `mkdir`）和 `config rename-vault`（重命名
  vault、默认重命名本地目录并同步 `LLM_WIKI_VAULT_ROOT`）。

## Configuration contract

- 顶层只接受 `schema_version`、`default_vault`、`tool_profile`、`vaults`。
- 每个 vault 必须有绝对 `root`；profile 由 `retrieval`、`privacy`、`telemetry` 和
  `archive` 组成。未知字段、错误类型、越界数值、非本地 embedding provider、凭据
  字段和启用时不存在的本地模型必须在解码时拒绝。
- telemetry 永远不得存 query 正文（`store_query_body=false`）；默认 retention 是 90
  天。archive 默认不开启 automatic purge，snapshot TTL 默认 7 天。
- 隐私状态只公开凭据脱敏开关、规则版本标识和 PII policy；规则正文、凭据、模型
  路径、vault/archive 绝对路径均不得出现在公共 status。

## Vault resolver and warnings

```python
def resolve_tool_vault(
    *, vault: str | None = None, vault_root: str | None = None,
    vaultRoot: str | None = None,
) -> ToolVaultResolution: ...
```

- 所有注册的、需要 vault 的 MCP 工具都必须调用此 resolver；领域函数继续接收已
  解析的绝对 root。
- 优先级是 legacy absolute root（仅兼容）→ 显式逻辑 `vault` → `default_vault` →
  开发/自动化环境变量。逻辑 vault 与 legacy root 同时出现、或 snake/camel root
  值不一致时返回 `ambiguous_vault_selector`。
- `vault_root` 和 `vaultRoot` 成功解析时一律附加稳定 warning
  `deprecated_vault_root`；新客户端只传逻辑 `vault`。

## Declarative tool registration boundary

- `_register` 是普通 MCP 工具的唯一公共边界编排器。工具声明通过参数化注册器
  提供别名、`content_ref` 参数、filter 参数和 budget 参数；wrapper 函数体只接收
  已归一化的业务参数与当前解析快照。
- Filter 参数在注册边界只做一次 alias/value normalization；字段 allowlist
  必须引用 `retrieval.metadata_filters` 的共享常量。需要兼容“规范参数优先、旧
  别名仅作 fallback”的工具，应通过注册器策略声明，不能按函数名写特例。
- 注册顺序固定为 validate → resolve vault → invoke → project errors → attach
  warnings。早期业务校验仍可在 resolver 前返回稳定错误码；vault 解析失败必须
  经过统一的 `RuntimeConfigError` 投影，不能在各工具内重复 try/except。
- 参数别名在调用前归一化且从 kwargs 移除；`noteType`、`contentRef`、`includeBody`、
  `maxBytes`、`storeScope`、`pageSize` 和 `topK` 的既有行为由声明保持。声明
  `content_ref` 的工具在缺少 vault selector 时从 opaque reference 推断逻辑 vault。
- `maxBytes` 等 body budget 由注册器做宽容上限 clamp，并只在成功结果上附加
  `body_budget_clamped`。resolver warning 无论成功或结构化错误都必须保持原有形状。
- 当前工具上下文通过 ContextVar 传递给 timeout worker；`copy_context()` 保证
  `wiki_query` 的 registry、vault resolution 和 warning 语义在线程执行中不丢失，
  请求结束后必须 reset。

## MCP profile contract

- wiki_get keeps its legacy single-page behavior when max_total_bytes is absent.
  Supplying max_total_bytes or maxTotalBytes opts into ordered body-cursor
  consumption. Each page remains capped at 16 KiB; the recommended total
  budget is 64 KiB and the hard total budget is 256 KiB.
- The registration boundary clamps an oversized max_total_bytes and appends
  total_body_budget_clamped only to successful results, alongside the existing
  body_budget_clamped behavior for maxBytes.
- Public wiki_query results, additional_results, and readable entity-batch
  primary/alternative hits carry canonical content_ref values. Discovery
  candidate summaries do not fabricate content_ref values.
- core 工具集合必须精确等于：`wiki_status`、`wiki_ingest`、`wiki_write_note`、
  `wiki_update`、`wiki_query`、`wiki_list`、`wiki_get`、
  `wiki_archive`、`wiki_restore`。
- 不提供额外 worker MCP profile；purge、migration、index build、lint、verify、debug
  与历史 `wiki_generation` 都不得注册为 MCP schema，只保留 CLI/admin 边界。
- `wiki_query` 只接受业务语义参数（question/scope/project/filters/top_k 和 vault
  selector）。`vector_config` 仅为兼容期保留，必须返回
  `deprecated_vector_config`；新客户端不得借它传模型、索引或其它运行策略。
- `wiki_list` 只接受 `active|raw|archive` 三个显式 store scope，默认 `active`，不得
  注册或接受 `all`；`wiki_get` 的 required 输入是 opaque `content_ref`。两个工具
  都是 read-only、idempotent、closed-world，并各自拥有独立 input/output schema。

### Repository and Wiki project identity

- The repository checkout and canonical Wiki project slug are `llm-wiki-mcp`. The logical
  vault is `llm-wiki-vault`; these are separate identifiers. Existing records under
  `wiki/projects/llm-wiki-vault/` belong to the legacy namespace for this repository and must
  be preserved until explicitly migrated.
- For project-specific retrieval, use the existing Wiki project slug and constrain
  `wiki_query` with `project="llm-wiki-mcp"` and
  `filters.path_prefix="wiki/projects/llm-wiki-mcp/"`. The `project`
  argument alone is not a path boundary and may still return generic Wiki pages. Verify
  result paths before treating a hit as project-owned.
- To retrieve legacy records, query their old `wiki/projects/llm-wiki-vault/` path explicitly
  until those pages are migrated.
- A successful query with no indexed matches (`ok: true`, empty `results`, or
  “No indexed documentation matched the query”) is a retrieval miss, not an MCP execution
  failure. Report it separately from `isError: true` or a structured `ok: false` result.
- Renaming or consolidating Wiki project namespaces requires migrating existing pages and
  then updating the project slug and path prefix together. Verify the destination with
  `wiki_list`; do not rename the logical vault as a side effect.

## Validation & Error Matrix

| 条件 | 稳定结果 |
| --- | --- |
| 未提供 `default_vault` 且无 legacy root/env fallback | `missing_default_vault` |
| 指定的逻辑 `vault` 不存在 | `unknown_vault` |
| `vault` 与 `vault_root`/`vaultRoot` 同时出现，或两个 legacy 值不同 | `ambiguous_vault_selector` |
| YAML 含未知字段、错误类型、相对 root、越界值、凭据字段或外部 provider | 配置加载拒绝，并给出对应的稳定配置错误码 |
| `telemetry.store_query_body=true` | 配置加载拒绝；查询正文绝不可持久化 |
| 项目查询返回成功但无命中 | 按检索未命中报告；不得误报为 MCP 工具执行失败 |
| `detail` 不属于 `summary`、`indexes`、`generation`、`archive` | `invalid_status_detail` |

## Good / Base / Bad Cases

- Good：启动时解码一次 `config.yaml`，`wiki_query(vault="finance")` 只读取
  `ResolvedVault` 的不可变 retrieval/context 快照并调用 Query V2，响应附带不含路径的
  status/pipeline 信息。
- Base：旧客户端仅传 `vaultRoot`，服务器成功解析同一 vault 并返回
  `deprecated_vault_root` warning；新客户端迁移到逻辑 `vault`。
- Bad：某个 tool wrapper 直接接收 absolute root、在 query 时重读 YAML，或将模型路径、
  archive 路径、redaction pattern、query 正文返回/写入公共响应或遥测。

## Status and provenance

- `wiki_status` 保留 `version` 与 `runtime`，两者都来自同一进程的
  `RUNTIME_PROVENANCE`；MCP handshake 版本不得另行拼装。
- `retrieval.execution.max_concurrency` 与
  `retrieval.execution.cancel_grace_seconds` 是可信的内部配置，只能由
  runtime decoder 校验并注入 `QueryExecutionRegistry`，不得出现在任何
  MCP input schema 或普通 public status 字段中。status 如展示查询执行量，
  只读取已经创建的内存 registry 的 `active/pending` 摘要；若本次进程尚未发生查询，
  返回 `active/pending=0` 的未初始化摘要，不创建 registry 或 query journal。
- 公开 status 聚合 logical vault、配置来源、retrieval profile、模型
  configured/available、active/archive index、supersede registry、privacy、telemetry
  与 archive policy。`detail` 仅可为 `summary`、`indexes`、`generation`、`archive`。
- Status 只能暴露安全的相对路径或状态摘要；不得回显 vault root、model path、archive
  path、redaction pattern、外部 executable path 或任何凭据。

### CLI status projection

- `app.cli._runtime_payload(runtime)` 必须以 `ConfigRegistry.public_status(...)` 为公共状态
  的唯一来源，再补充 CLI 所需的本地诊断字段；不得重新拼装 retrieval、privacy、telemetry
  或 archive profile。
- CLI 只能额外暴露 `vault_root`（诊断字段）、逻辑 `vault`、`storage_id` 和
  `storage_paths`。`storage_paths` 的值必须是相对于 vault root 的实际 owner 路径：
  `state=.llm-wiki/state.sqlite3`、`page_state=.llm-wiki/page-state.sqlite3`、
  `retrieval_index=.llm-wiki/retrieval.sqlite3`、`vector_index=.llm-wiki/vector-index`、
  `archives=archives/`。
- `RuntimeConfig` 不得重新引入已退役的本地布局缓存字段或属性
  （`chroma_path`、`manifest_path`、`embedding_cache_path`、`vault_data_root`、
  `data_root`、`user_data_root`、`vault_storage_dir`）；CLI 也不得输出这些旧键。
- 计算状态和路径时只读取现有配置与注册表，不创建 vault、索引或 archive 目录；显式
  `vault_root` 覆盖仍必须解析到同一逻辑 vault 后再读取其 owner 路径。

## Ingest source boundary

- `wiki_ingest` 的来源读取边界就是当前进程权限；不新增 source allowlist、MCP roots、
  workspace 限制或请求级 confirmation token。目标目录和 formal page locator 仍必须
  经过独立的安全组件校验。
- 普通文件 ingest 由 `IngestSnapshotter` 单句柄流式判型、hash 和临时副本，并在原子
  target commit 前复核 identity/size；source replacement、delete 或漂移返回稳定错误。
- formal page 的 `SourceProvenanceResolver` 只接受当前 logical vault 内的
  `raw/sources/**` 普通文件；该范围是页面事实溯源合同，不是 OS 授权器。

## Required checks

- 配置 decoder 测试需覆盖 unknown 字段、类型、范围、provider/credential 拒绝、模型
  缺失、telemetry body storage 和 archive 默认值。
- resolver 测试需覆盖 default/logical/legacy/env、snake/camel warning、未知 vault 和
  歧义 selector；每个公开 vault 工具都应走该路径。
- tool registry 测试必须精确锁定 core 集合，并确认历史 `wiki_generation` 不存在。

### Implementation / Test Anchors

- `src/runtime/runtime_config.py:QueryExecutionSettings`
- `src/app/server.py:_register`、`_registered_resolution`、`_query_registry`、`_with_timeout`
- `tests/app/test_server_tools.py`、`tests/runtime/test_runtime_config.py`

## Wrong vs Correct

```python
# Wrong：每个 tool 自行猜测 vault，且普通查询能覆盖运行策略。
def wiki_query(vault_root: str, question: str, model_path: str) -> dict[str, object]:
    return query(Path(vault_root), question, vector_config={"model_path": model_path})

# Correct：MCP 边界统一解析逻辑 vault；领域函数只接收已解析 root 与类型化快照。
resolution = resolve_tool_vault(vault=vault, vault_root=vault_root, vaultRoot=vaultRoot)
return query(resolution.root, question, vector_settings=resolution.settings.retrieval.embedding)
```
