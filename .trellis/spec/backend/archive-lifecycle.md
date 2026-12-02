# 归档生命周期契约

## 场景：可恢复的归档、恢复与清理

### 1. Scope / Trigger

- 触发：修改 `archive_*.py`、`wiki_archive`、`wiki_restore`、archive scope
  检索、归档 CLI 或 legacy lifecycle migration。
- 归档 bundle 是不可变事实来源；SQLite 只保存操作 journal、plan 与可重建投影。
  文件系统与 SQLite 不构成单个 ACID 事务，因此所有写入必须可恢复。

### 2. Signatures

```python
class ArchiveService:
    def plan_archive(self, targets: str | list[str], *, reason: str = "manual", cascade: bool = False) -> dict[str, Any]: ...
    def plan_restore(self, archive_id: str, *, targets: list[str] | None = None) -> dict[str, Any]: ...
    def apply(self, plan_id: str) -> dict[str, Any]: ...

class ArchivePlanner:
    def archive_plan(self, targets, *, reason: ArchiveReason = "manual", cascade: bool = False, explicit: bool = True) -> ArchivePlan: ...
    def restore_plan(self, archive_id: str, *, targets=None) -> ArchivePlan: ...
```

- Bundle 路径固定为 `archives/bundles/<yyyy>/<mm>/<archive-id>/`；写入期间只能使用
  `archives/.staging/<operation-id>` 与 `archives/.pending/<operation-id>`。
- 归档日志固定使用根目录 `archives/log.md`，轮转明细与索引位于
  `archives/log/<yyyy>/<mm>/`；新运行时不得创建或写入 `wiki/archives/**`，该路径只允许作为
  legacy migration 的待清理输入。
- `.llm-wiki/state.sqlite3` 中的 `archive_plans`、`archive_operations`、
  `archive_operation_items`、`archive_events`、`tombstones` 是唯一 journal schema。
- 页面写入不得复用 archive journal：页面事实和投影阶段只能写入独立的
  `.llm-wiki/page-state.sqlite3`；archive service 不得读取或迁移 page operation state。

### 3. Contracts

- MCP core 只公开 `wiki_archive` 和 `wiki_restore`，且只支持 `plan|apply`；apply 必须
  提供未过期且未使用的 `plan_id`，并在写入前重新检查目标内容 hash。
- 合法状态转换只由一个 reducer 管理：
  `planned → staged → pending → detaching → committed`；故障分支只能进入
  `rolling_back → rolled_back` 或 `failed_recoverable`。不得在调用点直接改写状态。
- `scope=archive` 只读取 `.llm-wiki/archive-index.sqlite3`，普通 query 不得打开该库；
  未提交或 manifest/hash 无效的 bundle 永远不能进入 catalog。
- `purge`、`recover`、`migrate` 仅由 CLI/admin 调用。Purge 需要显式授权或启用的
  retention policy，并以不含正文的 tombstone 收尾；`forget=true` 不得保留可识别路径。

### 4. Validation & Error Matrix

| 条件 | 稳定结果 |
| --- | --- |
| 不带 plan ID、plan 已使用或过期 | `archive_plan_required` / `archive_plan_used` / `archive_plan_expired` |
| apply 前目标 hash 改变 | `archive_plan_drift` |
| raw 仍被活动页引用 | `archive_dependency_blocked` |
| stale/review_required、无 replacement 的 superseded 页 | `archive_lifecycle_ineligible` / `replaced_by_required` |
| 恢复路径已有不同内容 | `restore_target_conflict` |
| 非法路径、结构页或 bundle 不存在 | `invalid_archive_target` / `structural_page_protected` / `archive_not_found` |
| legacy queries 含非结构内容 | `legacy_queries_not_empty` |

### 5. Good / Base / Bad Cases

- Good：先 `wiki_archive(mode="plan")`，审阅依赖与 hash 后使用同一 `plan_id` apply；
  crash 后由 operation journal 恢复，而不是猜测文件是否存在。
- Base：archive index 更新失败时 bundle 仍已提交，只把 index 标记为 stale 并由 maintenance
  rebuild；普通活动 query 保持可用。
- Bad：普通 MCP wrapper 暴露 purge/force；restore 覆盖不同内容；直接移动活动文件而不经过
  staging、pending 与 reducer；让 archive records 写进 active retrieval store。

### 6. Tests Required

- stable manifest：字段顺序、hash、同一路径多版本和 bundle 不可变性。
- planner：生命周期/人工页保护、raw 反向引用、cascade 与 hash drift。
- service：每个可观察状态的故障恢复、未提交 bundle 隔离、restore 冲突、purge tombstone。
- migration：dry-run、非结构 query 阻止、chatlog 脱敏投影、目标冲突与重复执行。
- 日志路径：初始化、日志轮转、归档索引和顶层导航共同断言只使用根目录 `archives/`，且不创建
  `wiki/archives/`。
- MCP/CLI：仅 archive/restore 在 core schema 中；plan 缺失、过期、复用与 scope=archive
  隔离均有回归测试。

### 页面状态隔离补充

- page-state journal 的 operation/hash/stage 不属于 archive bundle、archive index 或
  archive status；archive status/query 只能观察自身 `state.sqlite3`。
- 页面 commit 后的 dependencies、retrieval、navigation、overview、audit_log 失败只能
  进入 `repair_pending`，由 `repair page-operation plan/apply` 维护，不得调用 archive
  purge、rollback 或删除页面事实。

Wiki log 的 operation-id manifest 是 vault-local、可重建的文本投影，不是 archive journal；
它只能在日志与轮转文件成功写入后更新。若 manifest 更新位于 crash window 内失败，下一次
append 必须扫描 active/archive 发现既有 operation ID 并去重；不得为此引入第二套 SQLite
或跨文件 ACID 假设。

### 7. Wrong vs Correct

```python
# 错误：跨介质失败时只依赖文件存在性，或允许普通工具不可逆删除。
shutil.move(active_page, final_bundle)
delete_source(force=True)

# 正确：journal 驱动状态转换；最终 rename 后才可见，恢复按状态重放或回滚。
service._transition(operation_id, "pending")
os.replace(staging, pending)
service._transition(operation_id, "detaching")
```

原因：文件系统与 SQLite 的提交顺序会在进程中断时留下半完成状态；持久 journal 和
hash 校验才能将该状态收敛到 committed 或 rolled_back，而不丢失活动内容。

## 场景：Legacy 会话迁移必须归档而非转存为活动 Raw

### 1. Scope / Trigger

- 触发：修改 `archive_migration.py`、legacy migration marker、旧会话目录，或活动/raw eligibility 规则。
- 适用于历史 `wiki/chatlog/**`、早期 migration 留下的 `raw/sources/chat/legacy/**`，以及旧 `wiki/archives/**` 内容。

### 2. Signatures

```python
def plan_legacy_migration(root: Path) -> dict[str, Any]: ...
def apply_legacy_migration(root: Path) -> dict[str, Any]: ...

class ArchiveService:
    def plan_archive(self, targets: str | list[str], *, reason: str = "migration", cascade: bool = False) -> dict[str, Any]: ...
    def apply(self, plan_id: str) -> dict[str, Any]: ...
```

### 3. Contracts

- Legacy migration 必须经 `ArchiveService.plan_archive(..., reason="migration")` 和 `apply(plan_id)` 写入不可变 bundle；不得把 chatlog 转写到 `raw/sources/chat/legacy/**` 作为活动 history。
- migration 发现早期 `raw/sources/chat/legacy/**` 时，必须将其当作待归档源一并归档，而不是保留或重新索引。
- 所有 archive plan/apply 成功后，才可移除旧目录；任何 plan/apply 错误必须保留源文件，并原样传播稳定错误结果。
- v2 marker `.llm-wiki/legacy-archive-migration-v2.json` 必须记录已归档源和 archive ID；同一完成状态重复执行是幂等的。
- `wiki/queries/**` 仍含非结构性用户查询时，迁移必须以 `legacy_queries_not_empty` 停止，且不得移动其他 legacy 文件。

### 4. Validation & Error Matrix

| 条件 | 稳定结果 |
| --- | --- |
| legacy queries 含非结构内容 | `legacy_queries_not_empty`，不创建 bundle、不删除源 |
| archive plan 失败或 apply 失败 | 返回 ArchiveService 错误，源目录保持可恢复 |
| `wiki/chatlog/**` 或旧 raw legacy 存在 | 写入 migration archive bundle，随后移除活动副本 |
| v2 marker 已存在且无待迁移源 | 返回已迁移状态，不新建 bundle |
| archive 目标中含结构页或非法路径 | 由 ArchiveService 返回既有验证错误 |

### 5. Good / Base / Bad Cases

- Good：旧 chatlog 被归档至 `archives/bundles/<yyyy>/<mm>/<archive-id>/wiki/chatlog/...`，并可通过 archive scope 生命周期工具恢复。
- Base：一次历史迁移已生成 raw legacy snapshot；下一次 v2 migration 将该 snapshot 归档并清理，而不依赖人工删除。
- Bad：直接 `shutil.move` 到 active raw、只写 marker 不创建 bundle，或 archive apply 失败后仍删除源目录。

### 6. Tests Required

- 覆盖 chatlog migration 的 plan、apply、bundle 路径、source 删除、marker 及重复执行。
- 覆盖已存在 `raw/sources/chat/legacy/**` 的 v2 升级归档与活动检索隔离。
- 覆盖非结构 legacy query 阻止、archive plan/apply 失败不删源，以及迁移产物可由 archive projection 检索。

### 7. Wrong vs Correct

```python
# 错误：把旧会话伪装成当前 history，使其进入活动优先级。
target = root / "raw/sources/chat/legacy" / source.name
shutil.move(source, target)

# 正确：通过可恢复 archive journal 迁移，成功提交后才清理原始路径。
plan = ArchiveService(root, actor="legacy-migration").plan_archive(
    sources, reason="migration"
)
result = service.apply(plan["plan_id"])
```

## 场景：归档状态只读路径与 schema 单一契约

### 1. Scope / Trigger

- 触发：修改 `archive_schema.py`、`ArchiveStatusReader`、归档状态 CLI、MCP
  `wiki_status(detail="archive")`，或 archive index stale 投影标记。
- 适用于所有只读状态检查；状态检查不得为了获得 schema 或空结果而初始化 vault。

### 2. Signatures

```python
class ArchiveStatusReader:
    def __init__(self, vault_root: str | Path) -> None: ...
    def status(self) -> dict[str, Any]: ...

ARCHIVE_TABLE_DDL: str
ARCHIVE_REQUIRED_TABLES: frozenset[str]
ARCHIVE_REQUIRED_COLUMNS: dict[str, frozenset[str]]
ARCHIVE_OPERATIONS_STATUS_COLUMNS: tuple[str, ...]
```

CLI 命令 `llm-wiki-mcp archive status --vault <vault-root>` 只调用
`ArchiveStatusReader.status()`；`recover`、`rebuild-index` 和 `purge` 才构造
`ArchiveService`。

### 3. Contracts

- `archive_schema.py` 是 archive journal schema 的唯一 owner：同一文件维护 5 表
  DDL、5 表完整列契约和 `archive_operations` 状态投影列清单。变更 DDL 必须同步
  `ARCHIVE_REQUIRED_COLUMNS`。
- `ArchiveStatusReader` 不得构造 `ArchiveService`；已有 state DB 必须以
  `mode=ro` 打开并设置 `PRAGMA query_only=ON`，缺失或不兼容状态不得创建、迁移或
  修改 `.llm-wiki/`。
- reader 对所有 4 态都返回 `state`、`code`、`operations`、`tombstone_count` 和
  `archive_index`：`missing` (`archive_state_missing`)、`ready` (`ready`)、
  `incompatible` (`archive_state_incompatible`) 或 `unavailable`
  (`archive_state_unavailable`)。缺失表和缺失列分别通过 `missing_tables` 与
  `missing_columns` 透传。
- `wiki_status(detail="archive")` 直接读取 reader 保证存在的 `state`/`code` 键；
  `operations` 位于顶层 `archive_operations`，`archive_index` 必须合并配置的
  `enabled` 字段，不能恢复静默的 `unknown` 兜底。
- archive index 失败只调用公开的 `RetrievalIndexStore.mark_stale()`；查询继续可用，
  并由查询侧产出 `index_stale` warning。

### 4. Validation & Error Matrix

| 条件 | 稳定结果 |
| --- | --- |
| state DB 不存在 | `ok=true`、`state=missing`、`code=archive_state_missing`，文件树不变 |
| 5 张 required 表任一缺失 | `ok=false`、`state=incompatible`、`missing_tables` |
| 5 张表任一 required 列缺失 | `ok=false`、`state=incompatible`、`missing_columns` |
| DB 无法只读打开或损坏 | `unavailable` 或 `incompatible`，不得修复原库 |
| CLI status 返回 `ok=true` | 退出码 `0`；`ok=false` 时退出码 `2` |

### 5. Good / Base / Bad Cases

- Good：CLI 在新 vault 上返回 `missing` 且不创建 `.llm-wiki/`；已有完整 DB 返回
  `ready` 和状态投影列；MCP archive detail 保留 operations 顶层与 archive index enabled。
- Base：外部工具删掉 `archive_plans.payload`、`archive_operation_items.kind` 或
  `archive_events.payload` 时返回精确的 `missing_columns`，不尝试补列。
- Bad：为 status 构造 `ArchiveService`、复制 DDL/SELECT 列清单，或在 server 中用
  `get("state", "unknown")` 把 reader 合同漂移静默成健康状态。

### 6. Tests Required

- `tests/archive/test_archive_status_reader.py`：缺失库树快照、只读连接、缺失表、5 表
  三类缺列和损坏库；断言 state/code、missing 字段及文件树/mtime 不变。
- `tests/app/test_cli.py`：缺失库 status 退出码 0 且不创建 `.llm-wiki/`；已有库断言
  `ready` 与 `operations` 投影。
- `tests/app/test_server_tools.py`：`detail="archive"` ready 形状、operations 顶层、
  archive index enabled 合并，以及 missing_tables/missing_columns 透传。
- `tests/retrieval/test_query_pipeline.py`：公开 `mark_stale()` 后仍返回检索结果并带
  `index_stale` warning；静态确认 `_mark_stale` 与 `SLF001` 残留为零。

### 7. Wrong vs Correct

```python
# Wrong: a read-only command constructs the write-side service.
payload = ArchiveService(vault, actor="cli-admin").status()

# Correct: status observes only an existing archive state database.
payload = ArchiveStatusReader(vault).status()
```

## 场景：归档写服务惰性状态初始化与 tombstone 命名列

### 1. Scope / Trigger

- 触发：修改 `ArchiveService` 构造函数、archive journal 初始化、purge tombstone
  写入或 legacy archive migration。
- 适用于所有 archive 写入口；构造服务本身不是写请求，不能创建 `.llm-wiki/` 状态目录。

### 2. Signatures

```python
class ArchiveService:
    def _ensure_state(self) -> None: ...
    def plan_archive(...): ...
    def plan_restore(...): ...
    def apply(...): ...
    def recover(...): ...
    def purge(...): ...
    def rebuild_archive_index(...): ...
```

Archive journal 的 tombstone 列契约固定为
`archive_id`、`purged_at`、`reason`、`payload`；payload 由 `Tombstone.to_dict()`
序列化，不能通过列位置或猜测列名读写。

### 3. Contracts

- `ArchiveService.__init__` 只保存路径、actor、fault 和未初始化的 planner；不得执行
  `mkdir`、DDL 或构造会初始化 `KnowledgeDependencies` 的 planner。
- `_ensure_state()` 是唯一 archive state 初始化 owner，幂等执行状态目录创建和
  `ARCHIVE_TABLE_DDL`；上述每个写入口在任何 journal 读取/写入前调用它。
- `ArchivePlanner` 只在 ensure 之后惰性创建；migration 通过 `plan_archive`/`apply`
  进入同一写边界。`ArchiveStatusReader` 继续使用 `mode=ro` 与
  `PRAGMA query_only=ON`，不调用 ensure。
- purge 必须使用显式列名
  `INSERT OR REPLACE INTO tombstones(archive_id,purged_at,reason,payload)`；状态读取
  使用命名结果列，不能依赖 `SELECT *` 或行位置。

### 4. Validation & Error Matrix

| 条件 | 必须结果 |
| --- | --- |
| 只构造 `ArchiveService(root)` | `.llm-wiki/state.sqlite3` 不存在，且 planner 依赖不创建状态目录 |
| 首个 plan/restore/apply/recover/purge/rebuild 写入口 | 幂等创建 state DB 和完整 5 表 schema |
| 既有完整 journal 被 Reader 读取 | 返回 ready/tombstone_count，文件树与 mtime 不变 |
| tombstone 列契约变化 | schema 对拍或 Reader 返回 incompatible，不以位置索引静默读取 |

### 5. Good / Base / Bad Cases

- Good：先 `_ensure_state()` 再创建 planner/连接；purge 用命名列写入 reason、时间和
  payload，Reader 只读既有库。
- Base：migration 没有待迁移源时只写 marker；有源时由 ArchiveService 的写入口负责
  初始化 journal。
- Bad：在构造函数中初始化 DDL、让 planner 间接创建依赖库，或使用
  `tombstones VALUES(...)` / `row[0]` 依赖列序。

### 6. Tests Required

- `tests/archive/test_archive_lifecycle.py`：构造零副作用、首个写入完整 schema、schema
  `PRAGMA table_info` 对拍、命名 tombstone 写入和 migration 首写初始化。
- `tests/archive/test_archive_status_reader.py`：既有 tombstone 形态只读兼容、状态计数和
  文件树不变。
- `tests/app/test_cli.py`：status 测试显式准备既有 schema，不再把服务构造当作建库 API。

### 7. Wrong vs Correct

```python
# Wrong: construction and positional tombstone access create hidden coupling.
service = ArchiveService(vault)  # creates state as a side effect
conn.execute("INSERT INTO tombstones VALUES(?,?,?,?)", values)

# Correct: initialize at the write boundary and bind the stable column contract.
service = ArchiveService(vault)  # no filesystem side effect
service._ensure_state()
conn.execute(
    "INSERT OR REPLACE INTO tombstones(archive_id,purged_at,reason,payload) VALUES(?,?,?,?)",
    values,
)
```
