---
name: shared-spec-vault
description: 审核公共规范与共用校验脚本的准入、维护和项目采用，并将项目规范单向镜像到 Wiki vault。
---

# Shared Spec Vault

这是一个用户显式触发的 skill。按阶段选择 `extract`（提取或维护公共规范和脚本）、`import`（规范导入、项目适配或脚本分发）、`sync`（把项目规范镜像到知识库）。按各阶段获授权的读写范围执行。知识库改动回写项目走 `import`。

## 准入与最小化

进入 `wiki/entities/shared-specs/` 遵循最小化：默认留在项目内，作为独立踩坑记录或项目特有规范、方案。只有多个项目都必须遵守的平台、工具或工程契约，才准入公共规范。

以下情况不进入公共规范：

- 某一项目的独立踩坑记录、历史事故或排查清单
- 某次业务或需求开发中的规格、方案或实现选择
- 仅某一项目采用的策略，或尚不确定是否跨项目成立的规则

多项目曾导入、标题相似、含可复用案例，或「以后可能用到」，都不足以作为准入理由。拿不准时先作为项目页提出，经用户确认后再提升；不默认保留或提升现有公共页。维护已有公共规范时，若不再满足准入条件，按降级处理，而不是默认留在 `shared-specs/`。

只有多个项目共用、零第三方依赖且执行确定性机械检查的校验脚本才进入 `scripts/`。将项目差异（如 `Remarks` 与 `Remark`、路径前缀、排除目录和规则级别）放入项目本地配置，如 `.trellis/scripts/check_suitescript.config.json`，项目间共用同一份脚本。由项目质量规范登记命令，Executor 交审前和 Reviewer 验收前各自显式执行。导入时禁止安装 Git `pre-commit` 钩子。

降级时：把正文迁到所属项目的踩坑记录或项目规范（已有项目正文则不覆盖、不新建重复页），再归档公共页；只改仍应指向新位置的链接。过期或已清理的项目规范被移除后，指南和索引删除对应条目即可，不要改链到其他项目或替代页。公共规范发生合并时，项目中的对应导入或副本按同样方式合并，再清理被吸收的旧页。细节见[文档迁移](references/document-migration.md)和[项目采用与适配](references/project-adoption.md)。

## 项目与工具入口

- 每个项目使用一个真实的规范来源目录。解析顺序：用户本次明确指定的路径、项目 `AGENTS.md` / `CLAUDE.md` 声明、已有项目配置、探测 `.trellis/spec/`。确认绝对路径位于对应项目内；确实无法确定时才询问。
- 优先使用 `wiki_sync_specs`、`wiki_manage_shared_spec` 及 `wiki_list` / `wiki_get`。写操作的 preview 显式绑定 `project`、适用的 `source_root` 或公共页路径；apply 使用该计划的 `plan_id`。`wiki_sync_specs` 只支持项目到知识库，不能把知识库改动推回项目。
- 工具未暴露、需要备用入口，或写入会碰到已知限制时，读取[同步与工具契约](references/sync-contract.md#工具入口与失败恢复)。

## 共同约束与授权

- 公共正文位于 `wiki/entities/shared-specs/<scope>/specs/<tier>/<file>.md`。`scope` 为 `general` 或 `netsuite`，`tier` 为 `common` 或 `scenarios`。用 `applies_to.languages`、`applies_to.platforms`、`applies_to.frameworks` 和 `conditions` 表达细粒度适用范围。
- 校验脚本位于 `wiki/entities/shared-specs/<scope>/scripts/<file>`，后缀限 `.py`、`.js`、`.mjs`、`.sh`、`.ps1`、`.json`。
- 初次提取可追溯到项目规则。已确认的公共正文可独立修订、去重、拆分或合并；区分来源原文、平台契约、工程原则及公司或项目策略，编辑后的正文标明其性质。
- 按 Vault schema 记录真实 raw 来源与内容哈希，分别标明镜像、用户确认、官方依据的证据性质。文档核对不等于账号实测。不要为了「补齐」来源而重报 `sources`，以免把 `freshness` 或 `provenance_unverified` 带偏。
- 写入前准备完整 diff、目标、适用条件、来源及删除或引用影响。按用户要求的审核粒度执行：只要求分析或逐项确认时先呈现候选；已明确要求检查修订、合并或同步时，该范围内的可逆文档变更可在预览核对后落实，包括必要的新文件、索引、引用迁移及被替代旧页清理，无需为这些步骤重复确认。准入、降级或扩大影响范围时，仍须先确认。
- 新任务重新审核适用性与差异，不沿用旧选择作为新授权。授权按任务目标、项目、规则语义及影响判断；超出范围、未决的规则取舍或影响扩大时，展示具体变化并确认。遇到 `source_changed` / `target_changed` 保留现场、重新预览；结果仍在既有授权内时可继续，等结果修复和重试同理。计划有短时有效期，过期或 `current_hash` 已变时重新出 preview，不得 apply 过期计划。
- 审核选择只用于当前任务，不创建 Trellis task，也不将选择、旧正文或审核状态写成项目或知识库历史。失败恢复所需的工具计划按其生命周期处理。
- 保留手写历史日志。知识库的生成导航和概览交由服务投影维护，应用后核对投影结果。修复入口见[同步与工具契约](references/sync-contract.md#工具入口与失败恢复)。用户未要求时不 git commit。

## `extract`：提取和维护公共资产

1. 按 heading 或规则边界读取项目规范并拆分候选，先用「准入与最小化」判断是否应留在项目内。维护现有公共正文时读取其完整内容、范围和来源，并同样复核准入条件；不再满足的列入降级，而不是直接更新后保留。
2. 用 `wiki_list` 完整枚举公共页，结合稳定路径、`derived_from`、标题及正文判断对应关系。相似标题不足以合并或提升；已有独立正文先比较语义，保留有效来源集合。
3. 为符合准入条件的正文选择 `scope` 和 `tier`，列明适用范围、`conditions` 和 `derived_from`（各项含 `project`、`path`、`rule`）。新增或调整溯源时传入完整的 `sources` 集合，更新且保留现有溯源时省略 `sources`。其余候选给出项目落点（踩坑记录或项目规范）及理由。
4. 用 `wiki_manage_shared_spec(operation="upsert" 或 "delete", action="preview", ...)` 逐项预览。正文用默认的 `asset_kind="spec"`，审核正文、适用范围及来源差异。脚本用 `asset_kind="script"`，审核文本 diff 及可选的 `derived_from`。新建或更新脚本时传入 UTF-8 文本 `body`。
5. 核对准入结论和来源版本后 apply 获授权的计划，其余用 `action="discard"` 舍弃。拆分、合并、移动或降级按[文档迁移](references/document-migration.md)执行。迁移旧扁平页时，先写入并验证新页及受影响引用，再通过 `operation="delete"` 清理旧页。

## `import`：公共规范回写项目

执行前读取[项目采用与适配](references/project-adoption.md)。

1. 确定项目环境和采用策略，按参考中的项目事实与探针步骤核对适用 scope 的 `specs/common/`，按需筛选 `specs/scenarios/`。项目未实现该能力，或该页按最小化应留在其他项目时，不导入、不改链到替代页。
2. 按请求选择原文导入或项目适配，结合现有目录、索引和规则语义提出目标位置及完整差异。公共规范已合并、降级或归档的，项目副本做同样处理。
3. 按[项目采用与适配](references/project-adoption.md#校验脚本分发与项目差异配置)将获授权的脚本原样写到 `.trellis/scripts/<file>`，外置项目配置并登记校验命令。回读核对脚本哈希、配置、规则语义及项目索引。涉及整合、移动、删除或降级时读取[文档迁移](references/document-migration.md)。
4. 维护模式默认交付本地文档。仅当用户明确要求把项目规范镜像回知识库时，才进入 `sync`。项目回写不会反向删除公共页。

## `sync`：项目镜像到知识库

执行前读取[同步与工具契约](references/sync-contract.md)。`wiki_sync_specs` 单向镜像项目规范目录到 `wiki/projects/<project>/specs/`，项目的 `.trellis/scripts/` 和本地配置在镜像范围外。涉及源页删除、移动、拆分、合并或降级时同时读取[文档迁移](references/document-migration.md)。

1. 确认用户明确要求镜像，用 `wiki_status(vault=..., detail="summary")` 核实目标逻辑 Vault 和服务就绪。通过后用同一 `vault` 和真实 `source_root` 调 `wiki_sync_specs` preview。经授权排除子目录时，仅在 preview 提交 `exclude_paths`，如 `["frontend/"]`。
2. 展示 create、update、delete、unchanged 计数。逐项核对计划的目标路径、删除项、正文及元数据差异，明确知识库独有内容的处置。核对服务投影对导航和概览的影响，确认全部实际变更处于授权范围。
3. 解决预览中发现的阻碍后，在同一逻辑 Vault 使用原 `plan_id` apply。源目录删除会删除对应镜像页；公共实体独立维护，其引用按迁移流程复核。
4. 按同步契约验收文件、引用和投影状态；失败报告已完成部分与恢复入口。

## 完成标准

所有获授权的变更均已落地，其他页面保持不动；回读结果与审核内容相符，手工索引和活动引用有效，且不把已清理的项目规范改链到替代页。同步后源与镜像符合明确的内容及元数据契约，相关导航与检索投影成功；未完成的投影、来源迁移或同步分别明确报告，不能仅凭文件已写入宣称完成。
