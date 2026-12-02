# 架构整改跨层执行合同

本文件记录 2026-08-12 架构整改后，写入、查询、评测、索引投影和路径生成之间必须保持的可执行边界。

## 1. 范围 / 触发条件

- 修改页面事实写入、chat raw source、日志/导航/overview、Query V2、retrieval evaluation、
  RetrievalIndexStore 或 Wiki 路径生成时，必须先读取本合同。
- 目标是保持每类策略只有一个 owner；本合同不把多个文件投影伪装成跨文件事务，也不允许读取真实 vault 正文作为测试捷径。

## 2. 签名

```python
atomic_write_text(target: str | Path, text: str) -> AtomicWriteResult

PageMutationCoordinator.write_and_project(...) -> MutationResult
QueryCorpusSnapshot.capture(store, cancellation) -> QueryCorpusSnapshot
QueryExecutionContext.execute(request_view) -> QueryExecutionView
QueryExecutionContext.outcome() -> QueryExecutionView
assemble_public_projection(execution_view, request_view, ...) -> PublicQueryProjection
assemble_recovery(...) -> RecoveryAssembly

EvaluationRuntimeSnapshot.lexical_only(root) -> EvaluationRuntimeSnapshot
EvaluationQueryService(runtime).run(case) -> dict[str, Any]
McpEntryAdapter(resolve, snapshot, query)
default_mcp_entry_adapter() -> McpEntryAdapter
pack_context(passages, *, hard_limit, intent, budget_scale=None) -> dict[str, object]

refresh_navigation(vault_root, changed_path=None) -> dict[str, Any]
refresh_overview(vault_root, changed_path=None, *, created=None) -> dict[str, Any]
rebuild_retrieval_index(vault_root) -> dict[str, Any]
safe_segment(value: str) -> str
slug(value: str, *, lowercase=True, fallback="page", ascii_punctuation=False) -> str
```

## 3. 合同（请求 / 响应 / 状态）

- 范围内 durable Wiki 文本写入必须经过 `atomic_file.atomic_write_text`；同目录临时文件、
  flush/fsync、replace、故障清理和稳定错误分类由该原语拥有。多文件日志轮转不宣称跨文件事务。
- 页面事实成功后，投影阶段可返回 `state=repair_pending`；journal 只保存稳定的
  `operation/state/stage/code/operation/affected_count/batch` 摘要，不保存正文、绝对路径或展示 metadata。
- Query V2 一次调用对每个实际 retrieval store 捕获一次不可变 `QueryCorpusSnapshot`；标题、metadata、
  graph、vector allowlist、fallback 和 recovery 都消费同一 snapshot，并在扫描循环中检查 cancellation。
- `QueryRequestView` 是 pipeline 到 execution context 的冻结请求值对象；context 的公开 `execute()`
  单点封装 fallback → discovery → batch 顺序。`assemble_public_projection` 必须在 `outcome()` 封存前完成
  quality-gate admission、context pack、discovery/batch 有界 JSON 投影和 public envelope 装配，封存后不得
  通过 thaw 或反向修补改变公共状态。
- entity-batch 必须接收与主查询相同的 active snapshot；raw store 只有在 fresh 状态下才捕获并复用
  本次调用的 memoized raw snapshot，不得在每个 entity 或 store spec 中重新读取 page metadata。
- query invocation 计算一次 `effective_rrf_k`：hybrid/vector 使用 immutable embedding settings，
  lexical-only 保持默认 60；主 RRF 与 coverage fusion 必须消费该值。response token 与 passage
  chunk token 属于不同业务尺度，但分别通过明确命名的 token-unit owner 计数。
- graph relationship evidence 是 score 与 debug reasons 的共同纯计算 owner；debug 只控制
  reason projection，不得改变 graph contribution、hop decay、cap 或候选资格。
- Query fallback 只通过 `assemble_recovery` 组装 `level/reasons/hit_stats/pool_by_page/context_items/fallback`。
  `FallbackDecision` 仅作为 assembler 的结果值对象；`fallback_policy` 不再提供 `decide_fallback`，
  fallback level 只允许 `none/raw`，不得恢复已退役的 `capsule` level 或平行 envelope。
- Engine/MCP/gold 评测通过 `EvaluationRuntimeSnapshot` 和 `EvaluationQueryService` 传递 runtime；
  MCP 入口可临时使用 ContextVar snapshot，但不得替换或永久修改 `server.CONFIG_REGISTRY`。
- `McpEntryAdapter` 与 `default_mcp_entry_adapter` 是 retrieval evaluation 的唯一 MCP seam，
  必须定义在 `retrieval_eval.py`；只有默认工厂函数可以延迟导入 `app.server`，导入
  `retrieval_eval` 本身不得加载 server。默认 adapter 必须指向公开的 server resolver、
  snapshot 和 query 实现；注入 adapter 仍可用于隔离测试。
- `pack_context(...)` 只投影 `passages` 与 `budget`。citation、source provenance、trace
  metadata 等诊断信息不属于 context pack 的 passage 或顶层响应；公开结果的 citations
  由 query result owner 单独生成。
- 页面提交使用 `update_page`/删除/重命名等增量投影；formal page adapter 将同一
  `operation.page_path` 传给 navigation/overview durable stages。带 `changed_path` 时只刷新
  受影响的 project/domain/entity 范围和 overview 聚合；缺目录或结构异常必须稳定失败进入
  `repair_pending`，不得静默转为全量扫描。省略 hint 的 `refresh_navigation`/`refresh_overview`
  保留显式维护调用的全量行为；CLI/admin `repair page-operation` 重放可只对
  `incremental_navigation_index_missing` 和 `incremental_overview_structure_missing` 显式
  携带升级语境，调用无 hint 的对应全量投影并把升级原因写入安全 journal。普通页面写入不得
  携带该语境；`rebuild_retrieval_index` 仍仅用于显式初始化、reconcile 或 admin repair。
- 增量 navigation 只接受 `validate_wiki_page_path(..., allow_navigation_index=False)` 解析出的
  `wiki/projects/**`、`wiki/concepts/**` 或 `wiki/entities/**` 页面路径；索引缺失返回
  `incremental_navigation_index_missing`，非法 hint 返回 `changed_path_invalid`，错误中的
  `path` 必须是 vault-relative。增量 overview 只读取目标页、已有 overview 计数、project 目录
  和有界日志投影；overview 缺失/计数损坏返回 `incremental_overview_structure_missing`，页面
  缺失返回 `changed_path_missing`，不得用全库扫描修复结构。创建仅通过 `created=True` 更新聚合计数；
  普通更新保持既有计数并与全量输出逐字节一致，archive 删除不进入该增量通道，计数漂移由 G1 的
  repair 全量通道兜底。
- `refresh_navigation` 先 render 完整候选，再按 UTF-8 bytes diff；内容相同的 generated
  index 不调用 atomic writer，内容变化、首次生成和缺失修复才写入。返回中的 `written`
  保留候选路径语义，实际发生写入的路径放在 `changed`，不得用 diff 优化破坏 manual
  page、fault barrier 或 `repair_pending` 语义。
- `wiki_paths.safe_segment` 是 Windows 安全单段校验 owner；`wiki_paths.slug` 是 canonical owner。
  `lowercase=False`、`fallback=""`、`ascii_punctuation=True` 仅是 note writer 旧文件名的显式兼容模式，
  不得据此新增第二套算法或批量迁移既有文件。
- `wiki_paths.validate_wiki_page_path` 是普通 Wiki 页面 prefix、Windows segment、vault-relative
  与 generated navigation index policy 的唯一 owner。普通 `wiki_io`/`wiki_update`/note
  writer 必须拒绝 `wiki/index.md`、project/concept/entity index；navigation/admin 边界
  必须显式声明可写，不得在调用方复制 index 判断。
- `PageOperationStore.database_path`、`connection()`、`normalize_page_path()` 和
  `safe_stage_record()` 是 page-state 的跨模块公开边界；`UpdatePlanStore` 不得依赖
  store 的私有 connection/path helper。repair summary 以 `PageOperation.to_dict()` 为
  字段来源，再只保留 safe-stage whitelist。
- `wiki_log` 的 operation-id 去重在有 `PageOperationStore` 的写入路径上先读取
  `audit_log` 阶段；阶段未成功或没有 operation journal 时，才使用 vault-local
  `.llm-wiki/log-operation-index.json` 作为跨进程/历史兜底。manifest 缺失/损坏时只在加载阶段
  扫描 active 与 archive 并返回 rebuild 标记，正常 append 不遍历 archive。日志及轮转文件成功
  写入后才更新 manifest；manifest 更新失败时下一次加载必须 rebuild，不能把跨文件写入宣称为事务。
- wiki log、architecture and navigation 的可识别链接必须通过
  `wikilinks.format_wikilink()` 生成，目标、label、表格转义和导航箭头由 helper 统一维护。

## Scenario: Admin repair escalation for structural projections

### 1. Scope / Trigger

- 触发：修改 formal page mutation 的 navigation/overview 投影失败、page-operation repair
  重放或结构缺口的运维恢复路径。
- 目标：保留首次写入的 fail-loud 边界，同时为 CLI/admin repair 提供一次可观测、可终止的
  全量导航/overview 恢复出口。

### 2. Signatures

```python
PageMutationCoordinator.repair(
    operation_id: str,
    projections: Mapping[str, Projection] | None = None,
) -> MutationResult

ProjectionContext(
    root: Path,
    log_store: WikiLogStore,
    allow_projection_escalation: bool = False,
)
```

### 3. Contracts

- 普通 `write_and_project` 构造的 `ProjectionContext` 必须保持
  `allow_projection_escalation=False`；结构缺口返回稳定错误并进入 `repair_pending`，不得
  静默全量扫描。
- `PageRepairService.apply` 通过不传显式 projections 的 `repair` 入口启用升级语境；只有
  两个稳定结构错误码允许升级，且升级调用必须省略 `changed_path`。
- 升级后的 stage result 可持久化 `escalated_to_full_rebuild=true` 与
  `escalated_from_code`；`_safe_stage_result` 仍只允许有界标量，不得写入正文、绝对路径或
  原始异常文本。
- 该机制只覆盖 navigation/overview，不改变 RetrievalIndexStore 的增量/显式 full-build
  边界，也不新增普通 MCP 全量重建命令。

### 4. Validation & Error Matrix

| 条件 | 必须结果 |
|---|---|
| 首次写入遇到 `incremental_navigation_index_missing` 或 `incremental_overview_structure_missing` | 保持 `ok=true,state=repair_pending`，不带升级标记 |
| admin repair 重放上述结构错误 | 调用对应无 hint 全量投影，最终可到 `completed`，记录升级标记与原始 code |
| repair 遇到其他错误码 | 保持原错误和重放语义，不扩大为全量扫描 |
| stage journal 持久化升级结果 | 只保留稳定 code、布尔标记及既有安全摘要字段 |

### 5. Good / Base / Bad Cases

- Good：首次写入缺少 `wiki/concepts/index.md` 后进入 `repair_pending`，一次 `repair page-operation`
  重放生成全量导航并完成 operation。
- Base：overview 结构损坏时只由 repair 入口升级；正常 mutation 仍让调用方看到结构错误。
- Bad：在 formal adapter 的默认 context 中打开升级开关，或遇到任意 projection error 都调用全量刷新。

### 6. Tests Required

- `tests/wiki/test_page_mutation.py`：导航和 overview 缺口的首次 fail-loud、一次 repair 闭环、
  journal 升级字段及全量输出字节一致性。
- `tests/wiki/test_page_operation_store.py`：升级标记进入 bounded stage summary，且不放宽敏感字段。
- `tests/wiki/test_wiki_index.py`、`test_wiki_overview.py`：错误消息指向真实的
  `repair page-operation` 命令；交付门运行定向 pytest、全量主体 pytest、ruff 和 diff check。

### 7. Wrong vs Correct

```python
# Wrong: ordinary page submit silently repairs a missing projection by scanning the vault.
refresh_navigation(root)

# Correct: ordinary submit fails durably; only admin repair opts into the no-hint rebuild.
context = ProjectionContext(root, log_store, allow_projection_escalation=True)
refresh_navigation(root, changed_path=None)
```

## Scenario: Query fallback decision and primitive ownership

### 1. Scope / Trigger

当修改 Query V2 的 fallback 分支、FTS 搜索阶梯、每页候选选择或组合打分时，必须复用
`query_recovery.py` 的唯一 owner；`query_pipeline.py` 只保留编排、候选执行和 public payload
投影，不得重新定义决策条件、envelope 或同类算法。

### 2. Signatures

```python
fallback_envelope(level, reasons=(), allowed_source_paths=()) -> dict[str, object]
plan_fallback(...) -> FallbackPlan | None
search_ladder(store, *, steps, merge, limit, swallow_index_errors, counts=None) -> tuple[list[PassageHit], str]
select_best_per_page(items) -> list[dict[str, Any]]
compose_score(hit, question, intent, effective_scope, metadata, *, base=0.0, rrf=None, exact=0.0, freshness=False, step_bonus=0.0) -> float
```

### 3. Contracts

- `fallback_envelope` 只产生 `level/reasons/allowed_source_paths` 三个字段；早退和
  `assemble_recovery` 必须调用同一个构造器，禁止在 pipeline 中手工重建 envelope。
- `plan_fallback` 是纯决策表，按 `coverage/all_coverage/wiki_relaxed/raw_zero/main` 输出
  `FallbackPlan`；执行体只消费 `condition`、`lexical_mode` 和候选类型，不复制分支判断。
- `search_ladder` 的 `merge_by_passage`、`replace_if_nonempty`、`descend_if_empty` 是显式策略；
  index error 是否吞掉、是否继续下一步由 step/参数声明，调用方只配置 steps。
- `select_best_per_page` 使用显式 score 最大值和 `passage_id` 字典序 tie-break；调用方负责
  保持既有排序和截断位置。`compose_score` 只收敛 authority/title/step/freshness 共同配方，
  raw 专属 bonus 仍由 raw recovery 自己拥有。
- 一次 `run_query_v2` 通过懒 holder 最多创建一个 raw store；fallback、discovery、entity batch
  和 raw snapshot capture 复用该 holder，fresh raw snapshot 在查询内只捕获一次。
- `added_token_usage` 与已退役的 `fallback_policy` 模块不得恢复兼容读取或平行 owner。

### 4. Validation & Error Matrix

| 条件 | 必须结果 |
| --- | --- |
| primary 有未覆盖拉丁词且 scope 为 knowledge/all | `plan_fallback(...).branch == "coverage"` |
| all scope 的 relaxed wiki 已回答但仍有未覆盖词 | `branch == "all_coverage"`，raw condition 为 `wiki_primary_missing_latin_coverage` |
| 无 primary、scope 为 knowledge/all 且 relaxed 可用 | `branch == "wiki_relaxed"` |
| 无 primary、relaxed 未回答且 raw 可用 | `branch == "raw_zero"`，lexical mode 由 raw ladder 迁移 |
| 无可用分支 | `plan_fallback(...) is None` |
| raw store 尚未使用 | 不创建 raw store，也不捕获 raw snapshot |
| index-unavailable early return | fallback envelope 与 assembler 具有完全相同的三字段形状 |

### 5. Good / Base / Bad Cases

- Good：pipeline 配置 `LadderStep` 并调用 `search_ladder`，用 `select_best_per_page` 做最终页级
  选择，用 `compose_score` 组合共同打分项。
- Base：coverage 和 raw-zero 只由 `FallbackPlan.condition` 传给 `assemble_recovery`，公共响应
  仍只暴露 `none/raw` fallback level。
- Bad：在 `run_query_v2` 中新增 `if not has_primary_recall ...`、第二个 raw store、第二个
  envelope 字典，或重新实现按页 `max` 循环。

### 6. Tests Required

- `plan_fallback` 覆盖完整布尔/范围决策矩阵及五个分支；`fallback_envelope` 覆盖早退与 assembler
  的完整字段一致性。
- `search_ladder` 覆盖三种 merge 策略、step counts 与 index error 策略；
  `select_best_per_page` 覆盖 passage-id tie-break；`compose_score` 覆盖共享配方。
- Query V2 断言一次 raw fallback 查询只初始化一个 raw store，并确认 discovery/batch 复用 holder；
  retrieval pipeline 回归除退役死字段断言外保持原行为。
- 交付门：`python -m pytest`、`ruff check src/`、`git diff --check`，并静态确认旧字段、旧模块
  和 query pipeline 内重复决策/实现均无残留。

### 7. Wrong vs Correct

```python
# Wrong: pipeline owns a second decision/envelope and opens raw repeatedly.
if not ranked and scope == "all":
    raw = RetrievalIndexStore(root, scope="raw")
    fallback = {"level": "raw", "reasons": ["..."], "allowed_source_paths": paths}

# Correct: query_recovery owns the decision and the query owns one lazy holder.
plan = plan_fallback(...)
raw_store = get_raw_store() if plan is not None else None
recovery = assemble_recovery(selected, condition=plan.condition, ...)
```

## Scenario: Secondary adapters reuse canonical page-path validation

### 1. Scope / Trigger

当页面变更协调器或 related-page 引用适配器需要把用户提供的 vault-relative 路径解析为
文件时，必须复用现有路径 owner；本合同不允许因适配器是“只读引用”或“内部投影”而复制
一套 traversal、Windows segment 或 navigation-index 规则。

### 2. Signatures

```python
validate_wiki_page_path(value: str | Path, *, allow_navigation_index: bool = False) -> Path
PageMutationCoordinator._target(page_path: str, *, allow_raw_source: bool = False) -> Path
build_reference_section(root, body, related_pages) -> tuple[str, list[dict[str, str]]]
```

### 3. Contracts

- 普通 formal Wiki page operation 必须调用 `validate_wiki_page_path(...,
  allow_navigation_index=False)`；`WikiPathError` 只在调用方转换为其既有稳定错误码。
- `PageMutationCoordinator` 仅对 `operation_kind == "chat_source"` 开放 raw revision 路径；
  该分支仍必须使用 vault-relative 规范化和 root containment 检查，不能扩大为普通页面写入。
- related-page 的 Wiki 路径使用同一 owner；目标文件存在性、Markdown 后缀和
  `path_not_allowed`/`not_found` 等引用层 skip 语义仍由 reference adapter 拥有。
- related-page 输入命中 `raw/sources/**` 时，必须在 Markdown 后缀判断之前分类为
  `raw_source_use_sources`，因为 raw source 可以是非 Markdown 文件。
- raw source 辅助校验使用 `SourceProvenanceResolver`；正式 provenance writer 仍负责
  fail-closed hash/identity 验证，reference section 只负责把异常映射成 skip 结果。

### 4. Validation & Error Matrix

| 条件 | 必须结果 |
| --- | --- |
| 普通页面路径穿越/非法 segment | 由 `validate_wiki_page_path` 判定，调用方保留既有错误 envelope |
| 普通页面命中生成 navigation index | 拒绝，不在调用方复制 index 判断 |
| related page 是非 Markdown Wiki 路径 | `not_markdown` |
| related page 是 raw/sources 非 Markdown 文件 | `raw_source_use_sources` |
| related page 合法但文件不存在 | `not_found` |
| chat source revision 位于 raw/sources | 仅 chat-source operation 可访问，普通 page operation 拒绝 |

### 5. Good / Base / Bad Cases

- Good：Wiki related page 先过 canonical validator，再检查文件存在；raw `.txt` 输入先被
  识别为 provenance 引用并返回 `raw_source_use_sources`。
- Base：`wiki_update` 与 `wiki_io` 将 owner 的 `navigation_index_forbidden` 映射为各自
  既有公共错误码，不改变 MCP 契约。
- Bad：在 reference section 内重新实现 `safe_segment`/prefix/traversal 组合，或先检查
  `.md` 后缀导致 raw `.txt` 被错误标成 `not_markdown`。

### 6. Tests Required

- path owner：traversal、绝对路径、Windows-invalid segment、navigation index 和普通页面写入。
- reference adapter：Wiki valid/missing/non-Markdown、raw `.txt` 分类、重复 wikilink 和
  source resolver 错误映射。
- chat source：raw revision commit/recover/project-existing 与普通页面路径拒绝。

### 7. Wrong vs Correct

```python
# Wrong: duplicate path policy and check the suffix before raw-source classification.
if not value.endswith(".md"):
    return None, "not_markdown"
for part in value.split("/"):
    safe_segment(part)

# Correct: use the canonical page owner and preserve the raw-source boundary.
relative = validate_wiki_page_path(value, allow_navigation_index=False)
resolved = SourceProvenanceResolver(root).resolve(value)
```

## 4. 校验与错误矩阵

| 条件 | 必须结果 |
| --- | --- |
| 原子写入失败 | 旧目标保持可读，临时文件清理，返回稳定写入错误或进入 `repair_pending` |
| 页面投影索引缺失/不兼容 | 页面事实不回滚，返回 `state=rebuild_required` 与 `repair_action=rebuild_retrieval_index` |
| 查询 snapshot 已取消或超时 | 在当前 checkpoint 停止，不启动后续 fallback、graph 或 telemetry 工作 |
| raw/active index 缺失、损坏或过期 | 返回结构化 index 状态，不扫描 Markdown 正文补结果 |
| 评测 runtime 非 lexical-only 或修改全局 registry | 拒绝该评测；保持 registry identity 不变 |
| slug/path 为空、穿越、绝对路径、Windows 保留名或非法字符 | 使用现有 `empty_*`、`path_escape`、`invalid_*` 稳定 code |
| 新命名与历史文件不同 | 只创建显式目标，不移动、重命名或删除历史文件 |

## 5. Good / Base / Bad Cases

- Good：页面先提交事实，再由 coordinator 重放失败 projection；查询从一次 snapshot 完成所有候选扩展；
  MCP 评测在临时 runtime 下调用公开 `wiki_query`，返回后 registry 对象身份不变。
- Base：缺失 retrieval index 时明确提示 admin rebuild；旧 note filename 用显式 compatibility 参数保持大小写、
  下划线和空 slug 语义；全量测试只使用临时 fixture vault。
- Bad：writer 直接 `Path.write_text` 覆盖 durable 页面、查询阶段 `rglob` Markdown、评测 monkey-patch 全局 registry、
  普通页面提交调用 full build，或因 canonical slug 变化批量迁移既有文件。

## 6. 必需测试（含断言点）

- 原子写：故障注入后旧字节、临时文件清理、manual page 保护和 repair journal 状态。
- Chat/source：revision 幂等、append/full、source_changed、freshness/lifecycle、projection retry。
- Query：recovery assembler 的 fallback envelope、snapshot call count/immutability、scope/filter、budget、cancel。
- Query fallback vocabulary：直接覆盖 `FallbackDecision` 的 `none/raw` 序列化，静态确认 `decide_fallback`
  和 query `capsule` level 无残留；归档/知识编译的历史 `source capsule` 兼容边界仍保留。
- Evaluation：engine/MCP/gold 入口、公开 filter parser、safe report identity、并发调用和 registry identity。
- Index：增量 update/delete/rename、missing/incompatible 状态、navigation 不触发 full build、journal 安全摘要。
- Navigation：重复 refresh 不产生 atomic write；候选内容变化才写；UTF-8、manual index、
  atomic fault、普通 writer index 拒绝和显式 navigation 写入保持兼容。
- Path：Windows reserved/invalid、Unicode/大小写/dot/traversal、历史 wikilink、legacy filename 和 no-file-migration。
- 交付门：`python -m pytest`、`ruff check src/`、`git diff --check`、构建隔离 wheel import。

## 7. 错误 vs 正确

```python
# 错误：页面提交顺手全量重建检索库，并把查询时读 Markdown 当作恢复机制。
refresh_indexes(vault_root)
for path in vault_root.rglob("*.md"):
    recover_from_text(path)

# 正确：事实提交使用增量 projection；全量 rebuild 是显式 admin 边界；查询只读 snapshot/store。
refresh_navigation(vault_root)
RetrievalIndexStore(vault_root).update_page(page)
snapshot = QueryCorpusSnapshot.capture(store, cancellation)
result = assemble_recovery(selected, condition, store=store, snapshot=snapshot)
```

## Scenario: Plan-aware page-mutation facade

### 1. Scope / Trigger

当 writer 提交 durable page operation 并携带 `update_plan`，或需要读取操作阶段结果时，
必须使用本门面。`PageMutationCoordinator` 是 plan claim/consume/replay 组合不变量的唯一 owner；
调用方不得通过 operation store 手工重建状态机。

### 2. Signatures

```python
PageMutationCoordinator(
    vault_root,
    *,
    store: PageOperationStore | None = None,
    plan_store: UpdatePlanStore | None = None,
)

PageMutationCoordinator.write_and_project(
    *,
    request_key: str,
    operation_kind: str,
    page_path: str,
    base_hash: str | None,
    text: str,
    intended_hash: str | None = None,
    expected_hash: str | None = None,
    plan_id: str | None = None,
    intent_hash: str | None = None,
) -> MutationResult
```

`MutationResult` 的字段为 `ok/state/code/operation_id/page_hash/repair_action/failed_stage/`
`already_applied/stages`；`to_dict()` 只负责兼容性标量投影。

### 3. Contracts

- `store=` 保留为构造注入点，但 coordinator 内部使用 `_store` 与 `_plan_store`；生产调用方不得
  读取 `coordinator.store` 或自行解析 operation stages。
- `plan_id=None` 保持 body-only 流程；仅 `operation_kind == "chat_source"` 的重复 request key
  走 `project_existing`，其他 operation kind 保持 duplicate/conflict 语义。
- 有 plan 时，coordinator 统一负责 unknown/expired、claimed operation linkage、intent 校验、
  claim、commit、projection、consume、consumed replay 与失败修复状态。
- `intent_hash` 对 coordinator 保持 opaque。`wiki_update` 负责 digest，并在 consumed replay
  时使用计划原始 base hash 计算 intent，因为当前页面 hash 已是提交后的 hash。
- `MutationResult.stages` 必须使用 `PageOperationStore.safe_stage_record()`，不得泄漏正文、绝对
  路径或任意 projection metadata；MCP writer 从该视图投影历史返回形状。

### 4. Validation & Error Matrix

| Condition | Required result |
|---|---|
| plan 缺失 | `code == "plan_unknown"` |
| plan 过期或 expires_at 已过期 | `code == "plan_expired"` |
| claimed plan 无 operation | `code == "plan_claimed"` |
| claimed operation intent 不同 | `code == "plan_intent_drift"` |
| claim 失败 | operation 进入 `failed_precommit`，结果保留稳定错误码 |
| projection 失败 | `state == "repair_pending"`，带 failed stage 与 repair action |
| consume 失败 | `state == "repair_pending"`、`code == "plan_consume_pending"` |
| consumed replay | `state == "already_applied"`、`already_applied == true` |
| replay operation 未 completed | 增加 `repair_action == "repair_page_operation"` |

### 5. Good / Base / Bad Cases

- Good：`wiki_update` 做语义校验后只调用一次 `write_and_project`，从安全结果视图投影返回字段。
- Base：projection fault 之后页面事实保留，后续重放只执行未成功 stage，不创建第二个 operation。
- Bad：writer 调用 `coordinator.store.get_operation()`、手工 claim/consume，或从 unrestricted journal
  记录重建 stages。

### 6. Tests Required

- facade 覆盖 issued、claimed/prepared、consumed、expired、intent drift、claim failure、consume
  failure、body-only、consumed replay repair action 与 chat-source request-key 幂等。
- writer 回归比较 wiki_update、wiki_write_note、chat-memory 的 operation id、page hash、stage
  projection 与 repair 字段；静态确认无 `coordinator.store` 与 `_replay_consumed_plan`。

### 7. Wrong vs Correct

```python
# Wrong: caller owns plan transitions and reads unrestricted journal data.
operation = coordinator.store.get_operation(operation_id)
plan_store.consume(plan_id, operation_id=operation_id, committed_hash=page_hash)

# Correct: the coordinator owns the state machine and caller projects the view.
mutation = coordinator.write_and_project(..., plan_id=plan_id, intent_hash=opaque_intent)
dependency = mutation.stages.get("dependencies", {}).get("result")
```

## 场景：ContextVar 故障注入与跨线程传播

### 1. Scope / Trigger

- 触发：修改原子文件写入、页面投影、归档状态转换、查询执行 registry 或 fault 测试。
- 目标：fault 只在顶层测试/管理边界注入，生产签名不携带 `fault`/`fault_at`，并保持阶段词汇与稳定错误码不变。

### 2. Signatures

```python
@contextmanager
def fault_context(fault: FaultBarrier | None) -> Iterator[None]: ...

def current_fault() -> FaultBarrier: ...

def atomic_write_text(target: str | Path, text: str) -> AtomicWriteResult: ...
PageMutationCoordinator.write_and_project(..., intent_hash: str | None = None) -> MutationResult
QueryExecutionRegistry.run(function, *, timeout_seconds: float, request_id: str) -> dict[str, object]
```

### 3. Contracts

- `fault_context` 通过 `ContextVar` token 安装 barrier，退出时必须 reset；嵌套 context 只覆盖内层，外层值恢复。
- 未注入时 `current_fault()` 返回 no-op barrier；请求结束后 barrier 不得泄漏到下一请求。
- `atomic_file`、`PageMutationCoordinator` 和 `ArchiveService` 直接读取当前 context；生产函数不得重新增加 fault 参数或可变 profile registry。
- `QueryExecutionRegistry` 创建 worker 前使用 `copy_context()`，worker 在调用方 fault context 中执行，worker 结束后不污染调用线程。

### 4. Validation & Error Matrix

| 条件 | 必须行为 |
|---|---|
| 未注入 fault | 原有成功结果，阶段调用走 no-op barrier |
| 原子写入在 temp_write/flush/replace/post_replace 失败 | 保持既有 `atomic_write_failed` 与 old/new bytes 契约 |
| 页面投影阶段失败 | 已提交页面保留，结果为 `repair_pending`，带既有 `failed_stage` |
| 归档 staged/pending/detaching/committed/rollback 失败 | 保持既有恢复边界、稳定错误码和 operation journal |
| worker 中读取 fault context | 看到调用方 barrier；worker 返回后调用线程恢复 no-op/外层值 |

### 5. Good / Base / Bad Cases

- Good：测试在顶层 `with fault_context(fault):` 包住一次操作，断言嵌套恢复、worker 传播和请求间隔离。
- Base：未注入 context 的普通写入与查询行为完全不变。
- Bad：把 `fault=fault` 逐层传入生产函数、在 coordinator 上保存 `self.fault`，或用全局可变 registry 模拟 contextvar。

### 6. Tests Required

- `tests/wiki/test_atomic_file.py`：嵌套覆盖、退出恢复、no-op 和原子故障阶段。
- `tests/wiki/test_page_mutation.py`、`test_chat_memory.py`、`test_wiki_index.py`、
  `test_wiki_log.py`、`test_wiki_overview.py`：顶层注入、repair_pending、old/new bytes 和两类 projection。
- `tests/archive/test_archive_lifecycle.py`：归档状态阶段与恢复；
  `tests/retrieval/test_query_execution_registry.py`：copy_context 传播及泄漏隔离。

### 7. Wrong vs Correct

```python
# Wrong: fault 穿透每一层，或保存到可变全局/实例 registry。
coordinator.write_and_project(..., fault=fault)

# Correct: 只在边界安装 context，生产调用链读取 current_fault()。
with fault_context(fault):
    result = coordinator.write_and_project(...)
```

## 场景：页面策略单一 owner 与管理页面渲染

### 1. Scope / Trigger

- 触发：修改页面 frontmatter 的 `generated`、`maintenance`、`lifecycle`、
  `freshness`、`replaced_by` 派生，或修改 privacy/provenance admin 投影与正式页面
  projection 时。
- `wiki.page_policy.derive_page_policy` 是页面策略的唯一派生 owner；四个消费方不得
  重新实现同一组默认值、词汇校验或 coerce 规则。
- `wiki.page_policy.stamp_page_policy` 是 formal writer 的写侧派生 owner；它只输出
  `freshness` 与 `provenance_unverified`，`maintenance`/`replaced_by` 仍由调用方表达，
  但由 stamp 校验可持久化的字段形状。纯正文更新不得因保存动作提升 fresh。
- `wiki.wiki_io.render_page` 是 admin 页面 envelope 的唯一渲染 owner；策略模块保持
  纯函数、零 I/O，admin 模块只复用格式化函数。

### 2. Signatures

```python
@dataclass(frozen=True)
class PagePolicy:
    freshness: str
    maintenance: str
    lifecycle: str
    generated: bool
    replaced_by: str | None

def derive_page_policy(
    frontmatter: Mapping[str, object],
    source_hashes: Mapping[str, object] | None = None,
) -> PagePolicy: ...

def stamp_page_policy(
    source_facts: PagePolicySourceFacts | Mapping[str, object],
    source_hashes: Mapping[str, object] | None = None,
) -> Mapping[str, object]: ...

def update_page(
    path: str,
    page_hash: str,
    sources: Mapping[str, str] | Iterable[object],
    *,
    policy: PagePolicy,
) -> None: ...

def render_page(frontmatter: Mapping[str, object], body: str, *, title_heading: str | None = None) -> str: ...
```

`VALID_LIFECYCLE` 与 `VALID_FRESHNESS` 只定义在 `wiki.page_policy`；
`knowledge_dependencies` 通过 import 使用两者（并保留模块属性兼容外部读取）。

### 3. Contracts

- `generated` 使用 `bool(frontmatter.get("generated"))`；`maintenance` 显式值优先，
  缺省按 generated 取 `auto`/`manual`；未知 maintenance 不在 owner 内擅自发明词汇表。
- `lifecycle` 缺省为 `active`，不在 `VALID_LIFECYCLE` 的值统一 coerce 为
  `review_required`。这是 formal `page_mutation` 路径唯一允许的行为变化；
  `KnowledgeDependencies.update_page` 的生命周期约束仍保持 fail-closed。
- `freshness` 显式合法值直用，显式非法值为 `review_required`；缺省且
  `source_hashes is None` 时为 `fresh`，缺省且传入映射时按映射非空取
  `fresh`/`review_required`。admin privacy/provenance 必须省略该参数以保持旧语义；
  formal page projection 必须传入规范化后的 source hash 映射。
- `replaced_by` 缺省或空字符串为 `None`，非空值转为字符串透传；
  `superseded` 是否必须有 `replaced_by` 仍由 dependency projection owner 校验。
- `KnowledgeDependencies.update_page` 只接收 `policy: PagePolicy`，由依赖存储边界展开
  五个 SQL 列；非法 `lifecycle`/`freshness` 以及缺少 `superseded` replacement 必须
  fail-closed，调用方不得重新拆开策略字段。
- `privacy_audit`、`provenance_migration`、`page_mutation` 均直接消费
  `derive_page_policy`；`knowledge_dependencies` 不复制 lifecycle/freshness 词汇常量。
- `wiki_update` 与 `note_writer` 的落盘 freshness/provenance 必须合并
  `stamp_page_policy` 的结果；无已验证来源时必须写入
  `provenance_unverified: true` 与 `freshness: review_required`。
- `render_page` 使用 YAML frontmatter、`body.strip()` 和固定 `---` envelope；可选的
  `title_heading` 只由调用方显式启用，admin 模块不得保留私有 `_render_page`。

### 4. Validation & Error Matrix

| 条件 | 必须结果 |
|---|---|
| frontmatter 为空 | `manual/active/fresh/generated=False/replaced_by=None` |
| `generated` 为真且 maintenance 缺省 | `maintenance == "auto"` |
| lifecycle 缺省/合法 | `active`/原值 |
| lifecycle 非法 | `review_required`，不得抛出投影异常 |
| freshness 非法 | `review_required` |
| freshness 缺省、source_hashes 为 None | `fresh` |
| freshness 缺省、source_hashes 为空映射 | `review_required` |
| freshness 缺省、source_hashes 非空映射 | `fresh` |
| `KnowledgeDependencies.update_page` 收到非法生命周期 | 仍拒绝，不能把数据库 owner 的校验改为静默接受 |

### 5. Good / Base / Bad Cases

- Good：`page_mutation` 传入 `_source_hashes(frontmatter)`，得到
  `derive_page_policy(...).lifecycle == "review_required"` 后完成 dependencies projection。
- Base：privacy/provenance 调用 `derive_page_policy(frontmatter)`，不因 admin 只读路径
  的 source hash 缺省规则而改变 freshness。
- Bad：在任一消费方新增 `_lifecycle`/`_freshness`/`_maintenance`，或在 admin 模块中
  再写一份 YAML envelope；把 `source_changed` 的状态迁移决策误并入页面派生 owner 也属于错误。

### 6. Tests Required

- `tests/wiki/test_page_policy.py`：表驱动覆盖空 frontmatter、generated、maintenance
  显式/缺省/未知、lifecycle 合法/非法/缺省、freshness 合法/非法以及
  `source_hashes` 的 None/空/非空映射和 `replaced_by`。
- `tests/wiki/test_page_mutation.py`：非法 lifecycle coerce 为 `review_required`，
  dependencies projection 成功且数据库行保存该值。
- privacy/provenance/knowledge dependencies 回归必须保持绿；静态确认四个消费方
  import page policy、admin 没有私有 policy/render helper。
- 交付门：定向 pytest、全量 `python -m pytest`、`ruff check src/` 与 `git diff --check`。

### 7. Wrong vs Correct

```python
# Wrong：正式投影重新拼装策略，非法 lifecycle 会把 ValueError 推入 repair_pending。
lifecycle = str(page.frontmatter.get("lifecycle") or "active")

# Correct：owner 统一 coerce，调用方只投影值对象；SQL 展开和 fail-closed 校验留在存储边界。
policy = derive_page_policy(page.frontmatter, source_hashes)
dependency.update_page(..., policy=policy)
```
