# Raw Provenance and Knowledge Compilation Contract

- `raw/sources/**` 是证据和溯源层。raw snapshot 按字节保存，raw retrieval index 是
  可重建投影；活动 Wiki 页面只能通过 `sources` / `source_hashes` 指向具体 raw 文件。
- v1 的 `wiki/sources/**`、source index、source capsule 和 capsule worker 已退役。
  活动初始化、目录规范、导航、状态 required paths 和检索候选中不得再声明或生成该命名空间。
- `source_capsules` 与 `source_capsule` 是活动 Wiki 禁止字段。历史副本可以存在于
  immutable archive bundle 中，但 archive scope 之外不可见。
- `wiki_ingest` 只负责 raw snapshot、raw hash 和检索投影；它不调用 LLM、不生成 Wiki
  页面、不创建 capsule job。模型可按任务价值自主摄入单个已存在文件；摄入不自动生成
  formal 页面，正式知识页通过 `wiki_write_note` / `wiki_update` 维护。
- 项目证据的 raw 路径是 `raw/sources/projects/<project>/<source_name>/<file>`。
  `source_type=file` 只表示非项目文件语料。若 `project` 已是
  `wiki/projects/<project>` 或 `raw/sources/projects/<project>` 目录，`file`
  摄入必须改存到 `projects`，不能落在 `raw/sources/file/<project>/`。
- `knowledge_compiler.py`、`GenerationQueue` 与遗留 generation 登记表均已退役。运行时
  不再读取、迁移或更新旧 generation rows；raw 来源变化只通过
  `KnowledgeDependencies` 标记依赖页面 stale，不创建或处理 capsule job。
- `wiki_status` 不再暴露 generation queue 视图，也不会为历史登记创建目录、建表或触发
  迁移。`wiki_ingest` 保留 `stale_pages` 与信息性 `generation` 声明，不返回旧登记字段。
- `wiki_update` 是活动 Wiki 的受控更新入口，必须保留页面 hash、类型、ID、创建时间和
  raw provenance；写入前拒绝已退役的 capsule 字段。

## 场景：Chat raw snapshot 与自主知识页维护

重度或分页 Wiki 读取、大文件摄入、外部资料整理及既有长页更新可由主会话优先委派给
可访问 `llm-wiki` MCP 的轻量子代理。主代理提供精炼事实、范围和精确来源；轻量调用、完整
chat snapshot、高影响归档/恢复决定与实质冲突仲裁仍由主代理负责。子代理发现冲突或 preview
风险字段时必须停止 apply 并回传精确路径和证据；子代理内直接调用 MCP，不递归派生。

### 1. 范围 / 触发条件

- 修改 `ChatMemoryService`、`wiki_ingest`、`wiki_write_note`、`wiki_update` 或 raw
  retrieval index 时，必须遵守本契约。
- chat 是低权威 raw 证据；模型仅在完整、角色标记的可见会话有长期追溯价值或用户要求时保存。
  它不会因保存或 raw ingest 自动提升为 concept/entity，也不会通过隐藏 worker 生成 Wiki 页面。
  会话结束时不得自动保存 chat 或写入 `raw/`。

### 2. 契约

- chat 只接受完整、角色标记的可见 `user` / `assistant` Markdown；先对正文和 metadata
  做确定性脱敏，再写入不可变修订：
  `raw/sources/chat/YYYY/MM/DD/<session_id>/revision-NNNNNN.md`。
- 相同脱敏 canonical payload 重试返回原 revision；正文严格追加记录为 incremental，
  其他修订记录为 full。每次成功保存都刷新 raw/index projection。
- formal Wiki 页面使用具体 raw 路径和当前 hash：
  `sources: [raw/sources/.../document.md]` 与 `source_hashes`。不得以目录、source
  index 或 capsule 作为活动溯源。
- 模型按任务价值自主维护 formal Wiki 页面，用户显式读写指令优先；页面正文不因 raw ingest
  自动生成。更新已有页先 preview 并检查差异、来源删减、锁定字段和重复警告；无冲突时用
  `plan_id` 与 `current_hash` 应用。遇到相互矛盾的知识、与代码/实测/用户陈述相悖、推翻
  既有结论、争议来源删减或高置信度重复合并时，暂停并先自分析证据，再请用户裁定。
  普通增量补充、笔误和格式修正不构成冲突。

### 3. 稳定错误结果

| 条件 | 稳定结果 |
| --- | --- |
| 缺少或错误 chat metadata | `invalid_chat_metadata` / `invalid_chat_session_id` |
| 非可见角色或无角色标记正文 | `invalid_chat_content` |
| active Wiki 写入带 `source_capsules` / `source_capsule` | `source_capsules_removed` |
| 旧 capsule job 需要处理 | 活动运行时不再处理旧 job；raw 变化只标记依赖页面 stale |
| raw 发生变化 | 标记依赖 stale，刷新 raw projection，不生成 capsule |

### 4. Good / Base / Bad Cases

- Good：按需保存有追溯价值的脱敏 chat revision，或摄入一个相关文件；模型将稳定结论自主
  写入 formal page 并用具体 raw 文件和 hash 建立 provenance。冲突时先提出证据分析和建议，
  等待用户裁定后更新。
- Base：同一 chat 内容重试保持幂等；raw index 失败时报告 projection 状态，原始 raw
  snapshot 不被覆盖。
- Bad：会话结束自动保存 chat/raw、直接从 ingest 生成 `wiki/sources/**`、把 capsule 当成
  context、静默覆盖实质冲突，或让 worker 绕过 `wiki_update` 写入 formal Wiki。

## 场景：一次性 wiki/sources archive bundle（历史）

真实 vault 已完成 `wiki/sources` 迁移；原一次性归档工具已完成使命并删除，仓库不再
提供该脚本或对应的清理入口。历史归档 bundle 仍遵循 immutable manifest、hash 校验和
显式 archive scope 隔离；活动页面只能通过具体 `raw/sources/**` 文件和 `source_hashes`
表达 provenance。该历史场景不定义新的迁移、恢复或替代机制。

## 摄入一致性与正式页面 provenance

- `IngestSnapshotter` 对来源只打开一次：同一句柄流式完成 UTF-8/二进制判型、size、SHA-256
  和临时副本；结束时复核句柄及路径 identity/size。替换、删除、identity 漂移返回
  `source_changed_during_read`，不得保留未经验证的临时快照。
- ingest 的 text/asset 目标使用同目录临时文件和原子替换；公共 `content_hash` 必须等于
  实际 raw/asset 目标字节。进程权限是普通文件读取边界，不引入 source allowlist、MCP
  roots 或请求级授权分支。
- `SourceProvenanceResolver` 是正式页面来源声明的唯一解析入口，只接受当前 logical
  vault 内 `raw/sources/**` 的普通文件。它输出 vault-relative POSIX `relative_path`、
  平台规范化 `path_key`、真实小写 SHA-256、size 和 file identity；absolute、traversal、
  目录、根外 link、非法组件和读期间变化使用稳定 code 拒绝。
- 新建或显式变更 `sources` 时必须先全量解析/hash；任一来源失败时，不创建页面目录、
  journal 或 dependency projection。页面保存 `sources` 与 server-owned
  `source_hashes`（相对路径到 hash），普通 metadata redactor 不得改写 hash。
- `KnowledgeDependencies` 内部保存平台规范化 `path_key`。`source_changed(path_key,
  new_hash)` 只标记旧 edge hash 与新 hash 不同的依赖页；省略新 hash 时才使用兼容性的
  保守全量失效。full rebuild 与增量 edge 使用同一规范化 key。
- 历史页面没有 `source_hashes` 时，纯正文更新可以继续，但必须写入
  `provenance_unverified: true` 与 `freshness: review_required`，不得伪造 fresh。

### 3. 必需测试

- dry-run 零页面写入；成功提交后 namespace 为空、raw hash tree 不变、active index 无
  `wiki/sources/**`、archive index 可在显式 archive scope 查询历史副本。
- 覆盖 exact frontmatter mapping、唯一 fuzzy mapping、多候选/缺失 unresolved、不可恢复
  restore rejection、attachment hash 验证和 apply 失败回滚；raw 变化只标记依赖页面 stale。
- 运行完整 pytest、`ruff check`（若项目环境提供）及 `git diff --check`。

## 页面事实、投影 journal 与 repair

- formal page 的事实文件必须先经过 `prepare_wiki_page`，再由
  `PageMutationCoordinator.commit` 使用同目录临时文件、flush/fsync 和 `os.replace`
  提交；CAS/hash 必须按文件字节计算，不能使用 Windows 文本换行规范化后的字符串 hash。
- `.llm-wiki/page-state.sqlite3` 是页面操作和固定投影阶段的唯一 owner，与 archive 的
  `.llm-wiki/state.sqlite3` 完全隔离。journal 只能保存 operation/hash/state/stage 和
  稳定结果 code，不得保存正文、标题展示值或其它 display metadata。
- 页面事实提交成功后，`dependencies → retrieval → navigation → overview → audit_log`
  是可重放、可跳过已成功阶段的投影序列；任何投影失败都返回
  `ok: true, state: repair_pending, repair_action: repair_page_operation`，不得回滚或
  把已提交事实降级为模糊 `write_failed`。
- `PageRepairService` 只修复投影，不重写页面事实；`wiki/log.md` 使用 operation ID
  去重，重放 repair 不得产生第二条审计记录。普通 MCP 只返回 repair action，repair
  plan/apply 仅由 admin CLI 执行。

### Implementation / Test Anchors

- `src/wiki/atomic_file.py:atomic_write_text`
- `src/wiki/page_operation_store.py:PageOperationStore`
- `src/wiki/page_mutation.py:PageMutationCoordinator`
- `src/wiki/page_operation_store.py:UpdatePlan`
- `src/wiki/page_repair.py:PageRepairService`
- `tests/wiki/test_atomic_file.py`、`tests/wiki/test_page_operation_store.py`、
  `tests/wiki/test_page_mutation.py`、`tests/wiki/test_page_repair.py`
