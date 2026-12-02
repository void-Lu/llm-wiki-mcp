# 同步与工具契约

进入 `sync` 或工具不可用、同步失败时读取。

## 方向与范围

`wiki_sync_specs` 把实际项目规范目录单向镜像到 `wiki/projects/<project>/specs/`。项目的 `.trellis/scripts/` 和本地脚本配置在镜像范围外。公共规范导入、脚本分发及项目页回写走主文件的 `import` 阶段。

维护模式默认交付本地文档。用户明确授权镜像后，调用 `wiki_status(vault=..., detail="summary")`，核对 `ok: true`、`initialized: true`、`missing_required_paths` 为空，以及返回的 `vault` 与目标逻辑名一致。状态符合预期且具备 `wiki_sync_specs` 时，使用同一逻辑 Vault 预览。否则报告实际阻碍。

## 内容与元数据归属

镜像按源、目标的完整文件内容比较和覆盖，源缺失则删除目标。目标 frontmatter 随完整文件一起覆盖。

预览时把正文差异与 frontmatter 差异分开，识别知识库独有内容及字段，如 `freshness`、`provenance_unverified`、来源和来源哈希。字段归属按当前 Vault schema 与服务契约判断，不能仅凭字段名称推定可覆盖或可保留。不要为消除差异而重报 `sources`，以免把 `freshness` 改成 `fresh` 或清掉 `provenance_unverified`。

知识库专属内容与镜像冲突时，先核对内容归属及已支持的处理方案。预览中的冲突若无法按目录排除规则解决，保留计划未应用并报告阻碍。使用真实项目规范根目录作为 `source_root`，保持项目文件中的实际内容和字段归属。

## 预览与范围

仅在 `wiki_sync_specs(action="preview")` 传入 `exclude_paths`，使用相对 `source_root` 的目录前缀，例如 `["frontend/"]` 排除未填写的前端模板。排除目录在源和目标两侧都不参与比较、写入或删除。apply 和 discard 使用原 `plan_id`，apply 沿用计划记录的排除项。

逐项核对计划中的目标路径均属于预期的 `wiki/projects/<project>/specs/`，核实每项删除及正文和元数据差异。将变更区分为本次编辑、此前未同步差异及知识库独有内容；完整目录同步可能包含三者，不能把附带变化隐入总数。若包含未填写的 `frontend/` 模板，单列页数。

preview 只有路径和哈希时，读取源目标并补足正文及元数据 diff。用户明确要求整目录同步时，既有的普通源目标差异属于同步范围，可在核对预览后执行；涉及额外规则取舍或知识库独有内容时，分别按授权及内容归属处理。计划有短时有效期；过期或目标 `current_hash` 已变时重新预览，不得 apply 过期计划。

## 工具入口与失败恢复

优先发现实际暴露的 Wiki 工具。未暴露时，查服务仓库文档及公开 CLI 的帮助，选择受支持入口；通过 CLI 提交 preview/apply 时保持相同的差异、版本校验和投影语义。不要硬编码个人服务仓库路径，或用直接调用内部类、手工覆写知识库来替代缺失的工具契约。

### 公共规范与校验脚本

`wiki_manage_shared_spec` 支持 `operation="upsert"` 或 `"delete"` 的 preview、apply 和 discard。apply 或 discard 时带上原 `operation`、`page_path` 和预览返回的 `plan_id`，服务按计划执行。

- `asset_kind="spec"`（默认）写入 `wiki/entities/shared-specs/<scope>/specs/<tier>/<file>.md`，并要求非空 `derived_from` 指向存在的项目镜像页。旧扁平页可读，可用 `delete` 清理。显式传入 `sources` 时必须提供非空的 `raw/sources/**` 文件路径列表，服务会预检全部来源、计算 `source_hashes`，并在 apply 前复核来源；空列表 fail-closed，返回 `source_required`。更新时省略 `sources` 会保留现有来源。迁移到新路径属于新建，须显式传入要保留的 raw 来源。
- `asset_kind="script"` 写入 `wiki/entities/shared-specs/<scope>/scripts/<file>`。upsert 的 `body` 是非空 UTF-8 文本，不含 BOM 或 NUL（`\x00`），最多 200,000 字节。服务统一为 LF 行尾，不注入 YAML frontmatter 或 H1。可选 `derived_from` 用于校验项目镜像来源及其漂移。脚本请求省略 `title`、`applies_to`、`conditions` 和 `sources`。脚本可通过 `wiki_list` 和 `wiki_get` 定位和读取，排除在 `wiki_query` 正文检索之外。

### 其他写入约束

- 对尚无 YAML frontmatter 的页面，`wiki_update` apply 会注入 `title`、`freshness: review_required` 和 `provenance_unverified: true`。必须保持无 frontmatter 时，不要走这条 apply；只用不会注入策略字段的写法，且只改授权范围内的正文。
- `wiki_write_note(note_type="spec")` 只能写到 `wiki/projects/<project>/specs/<filename>`，`filename` 不能含路径分隔符，也不能创建 `specs/backend/`。需要子目录时先说明限制并确认落点，不要擅自直写非 API 路径。
- `wiki/index.md` 等生成导航及概览交由服务投影维护。页面写入完成后检查投影结果。返回 `repair_pending` 时，按服务提示用已有 `operation_id` 执行获授权的 CLI `repair page-operation`，或把修复需求交给管理员。
- 不要接受指向即将归档或已被吸收页面的 `link_suggestions`。

没有受支持写入入口时可继续只读盘点、准备审核差异，并完成不依赖该入口的已授权本地修改；明确镜像尚未执行。不要为了使用 skill 而修改服务或安装工具。

失败时读取工具返回的已完成页面、失败阶段、计划或操作标识。遇到投影修复状态，使用工具支持的修复或重试入口；遇到源目标漂移，重新预览并核对授权。按计划中实际完成的状态恢复，避免重复创建页面或覆盖漂移内容。

## 验收与收尾

- 核对镜像范围内源和目标的文件集合及每个文件的完整内容，确认实际新增和删除集合与计划一致。
- 完成后再预览应无意外差异；若检查创建了无变更计划，使用受支持的 discard 结束它。重复出现同一元数据差异说明同步契约仍未解决。
- 按[文档迁移](document-migration.md)核对受影响的索引、活动链接和公共来源，确认已清理条目没有被改链到替代页。读取服务的导航、检索及来源投影结果或状态；已有增量投影成功时无需再做全库重建。
- 成功或明确舍弃后清理本次临时文件及已结束计划；待恢复计划保留到修复完成，不删除其他任务的计划。工具自身写入的正常审计记录遵循 Vault 政策，不视为 skill 保存审核状态。
- 项目侧 `.trellis/` 等规范目录常常被 gitignore，`git status` 可能列不出这些写入。用户未要求时不 git commit。

元数据归属校验、变更集合核对、漂移拒绝和投影恢复应由服务提供确定性保障。能力缺失时说明实际限制；skill 的人工核对不等于这些保障已实现，服务升级需另有任务授权。
