# 项目采用与适配

在公共规范回写项目、核对项目是否需要跟随公共规范调整时读取。

## 适用性

核对项目语言、平台、框架、版本、实际运行环境及架构前提。每个非空 `applies_to` 维度内的值为可选项，与项目至少匹配一项；非空维度之间同时满足，空维度不限制。解释 `conditions` 的匹配依据，尤其是公司策略、个人偏好及项目是否采用该策略。示例语言和来源项目名称不能代替适用性判断。

项目未实现该公共规范所描述的能力，或该规范按最小化原则应留在其他项目时，不导入、不在本项目指南中改链到替代页。

按项目事实先排除明显不适用的候选。未显式采用时，跳过 Git 严格暂存、主数据统一用 `N/query`、事件重放与投影、强制 `hc_`、将 `--excludefiles` 设为必选及批量改 `@NApiVersion` 的正文。

用 `wiki_list(filters={"path_prefix": "wiki/entities/shared-specs/<scope>/specs/<tier>/"}, page_size=50)` 分页。一般项目核对 `general/specs/common/`，按需筛选 `general/specs/scenarios/`；NetSuite 项目另外核对 `netsuite/specs/common/`、`netsuite/specs/scenarios/`，分发时枚举适用 scope 的 `scripts/`。用标题、路径、适用性字段和项目事实筛选。

批量取正文前先用第一页的第一个待评估 `content_ref` 做一次探针。若第一页没有待评估项，用首个有候选的分页做探针。候选规范先调 `wiki_get(include_body=true, max_bytes=1500)`，复用探针结果；确认要写入后，将 `next_body_cursor` 作为 `cursor` 续读。遇到 `content_hash_mismatch` 就停止剩余 `wiki_get` 并报告索引漂移；`wiki_status` 的 `fresh` 不证明哈希一致。适用条件缺少证据时，先保留为待核实。

路径或项目存在性检查用窄 `wiki_list`。检查单项目时用 `filters.project` 或 `filters.path_prefix="wiki/projects/<slug>/"`，`page_size=5`。语义检索用 `wiki_query`，项目检查不枚举整个 `wiki/projects/`。

## 选择写入方式

- **原文导入**：用户要求直接采用公共页原文时，保留正文，在明确目标写入；知识库专属 frontmatter 不随正文带入项目。
- **项目适配**：用户要求检查、更新、整合项目规范时，把适用规则融入现有章节；保留仍有效的本地规则、项目策略和案例。逐条核对触发条件、适用范围、例外及证据强度，避免把案例推广为通则，或把公司、个人偏好提升为平台要求。

一次适配可以涉及多个公共页和项目文件。以规则语义为单位建立对应关系，不假定一个公共页必须生成一个项目文件。只有发现确实需要调整的内容才提出修改。公共规范已合并、降级或归档时，项目中的对应导入或副本做同样处理：合并则吸收后清理旧导入；降级或清理则删除仅作为公共页镜像的副本，已有项目正文不覆盖。

## 目标与审核

NetSuite 项目适配采用项目文件中的事实。落笔前只核对一遍，公共规范导入与根目录指引维护复用结果：`project.json`、`suitecloud.config.js`、`src/manifest.xml`、`src/deploy.xml`；根目录有无 `package.json`；两到三个现役脚本头部；现有 `tools/common_api.js`、`env_params` 或 `account_params` 的签名和返回类型；根目录 `.gitignore`。目录名、前缀、表头列名、账户 ID、`scriptid` 和工具函数行为须有这批项目证据。省略其他项目名、示例列名、个人目录偏好和其他仓库的 `scriptid`。

1. 先读取项目现有 spec 索引和相关规则。`derived_from` 是来源线索；只有对应当前项目且结构仍适用时才用它推导目标，其他项目的来源路径不直接决定本项目位置。
2. 能从现有结构判断时，提出目标文件或章节，并遵循该仓库已有目录惯例；仅在目录归属或规则含义存在实质歧义时向用户确认。不要为写入而发明新的目录布局。
3. 逐条分类：新建、重复/unchanged、冲突、相关可合并、应跟随公共侧合并或降级、不适用故不导入；展示依据和最终文件 diff。冲突需要给出具体处置方案，不能用公共页全文替换来隐含决定。
4. 将适用且获授权的规则逐条落实到目标，必要时去重并更新项目现有索引。额外发现的规则调整另列，不能夹带写入。无前端项目保留本地 `frontend/` 模板。

## 校验脚本分发与项目差异配置

1. 用 `wiki_list(filters={"path_prefix": "wiki/entities/shared-specs/<scope>/scripts/"})` 分页获取候选脚本的 `content_ref`。按上文探针流程先验证首个候选。用 `wiki_get(content_ref=..., include_body=true, max_total_bytes=200000)` 获取脚本，每段须满足 `round_trip_safe == true`，按 `next_body_cursor` 续读直至正文完整。将正文直接编码为 UTF-8，核对字节的 SHA-256 与响应 `content_hash` 一致。脱敏、哈希不符或正文无法读全时暂停该分发并报告原因。
2. 对比 `.trellis/scripts/<file>` 的现有文件字节与共用脚本的 SHA-256。目标缺失时预览新建，哈希一致时记为 `unchanged`。漂移时展示 diff 并确认恢复为共用版，把当前项目仍需的差异迁到配置。应用前重查源和目标哈希，在授权后原样写入共用脚本字节，保留服务返回的 LF 行尾及文件末尾。
3. 根据项目事实写入或更新 `.trellis/scripts/<stem>.config.json`。按脚本支持的配置键，从 `project.json`、现役脚本头部及表头、日期格式、SuiteScripts 路径、第三方库目录和 `common_api.js` 扩展中核实实际取值。配置与脚本分别预览和验收。
4. 在 `.trellis/spec/backend/quality-guidelines.md` 的 Testing Requirements 和 Code Review Checklist 登记实际执行命令。安装 Git `pre-commit` 钩子不属于分发流程。Executor 交审前、Reviewer 验收前各自显式执行命令并记录退出状态。回读并核对已分发脚本的 SHA-256。

## 写入与验收

写入前重新核对公共页和项目目标版本；漂移时按主文件的授权规则重新预览。单文件使用临时文件原子替换，多文件按完成预览核对且处于授权范围的变更集合执行，并记录当前任务的完成进度。

写入项目文档和配置时保持原有换行风格。项目文档省略知识库策略字段（如 `freshness`、`provenance_unverified`）。`.trellis/`、`docs/`、`CLAUDE.md` 和 `AGENTS.md` 常被 `.gitignore` 忽略，查占位符时直接读取已知路径，或用 `rg --no-ignore <pattern> .trellis/spec` 检索。用户未要求时不 git commit。

回读每个修改后的文件，核对采用规则的条件、动作、例外及保留的项目差异；检查索引指向最终位置，且未把已清理条目改链到替代页。重组涉及拆合、移动、删除或降级时按[文档迁移](document-migration.md)执行。用户要求把最终项目状态镜像回知识库时，先完成本地最终状态，再进入主文件的 `sync` 阶段。
