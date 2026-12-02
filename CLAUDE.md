# CLAUDE.md

本仓库是本地 MCP server：把明确文件、人工笔记和受控更新写入外部 Obsidian Markdown Wiki，Query V2 返回可引用结果。安装、MCP 客户端配置、工具清单和用户向 CLI 以 [README.md](README.md) 为准。这里只留开发命令和跨文件约定。

## 常用命令

- 开发依赖：`uv sync --extra dev`
- 宿主插件包：`uv run python scripts/build_wiki_plugins.py --output-dir dist/wiki-plugins`（脏工作区加 `--allow-dirty`，覆盖已有输出加 `--force`）。源在 `plugins/`。Codex 包只保留 `.codex-plugin/plugin.json`，不要根级 `plugin.json`。安装步骤以 [docs/wiki-plugin-installation.md](docs/wiki-plugin-installation.md) 为准。
- 本机 `uv run pytest` 若报 `uv trampoline failed to canonicalize script path`，改用 `uv run python -m pytest`。
- 完成前跑相关 `uv run pytest`；较大改动再跑全量 `uv run pytest` 和 `uv run ruff check src/`。

## 架构总览

Python 3.11+，`src/` layout。运行依赖只有 `mcp` 和 `PyYAML`；向量是可选 extra `vector`。入口：`llm-wiki-mcp` → [cli.py](src/app/cli.py)，`llm-wiki-mcp-server` → [server.py](src/app/server.py)。

### MCP 工具

公开工具是 [server.py](src/app/server.py) 里带 `@_register` 的函数（内部调用 `mcp.tool()`，函数上没有 `@mcp.tool()`），现为 11 个。新增工具同时改业务纯函数、`@_register`、行为变化时的 [README.md](README.md)、[tests/app/test_server_tools.py](tests/app/test_server_tools.py)。

init/config、retrieval-eval、vector/index 生命周期、archive admin、repair/privacy admin 和 migration 只在 CLI。规范写入只有 `wiki_sync_specs` 与 `wiki_manage_shared_spec`（[spec_reuse.py](src/wiki/spec_reuse.py)，preview → apply/discard）。

公开结果走 [public_contracts.py](src/app/public_contracts.py)。`_register` 入参 schema 为 `extra="forbid"`。`note_type`/`noteType` 保持 canonical 优先，不能并进通用 aliases。

### Vault 与路径

- 请求用 `vault` 逻辑名，或单独用绝对路径 `vault_root`/`vaultRoot`（二者互斥；`vault_root` 已废弃）。都没传时用 `config.yaml` 的 `default_vault`，否则用 `LLM_WIKI_VAULT_ROOT`。
- server 启动时若 config 没有 `default_vault`，且进程与 Windows 用户环境都没有 `LLM_WIKI_VAULT_ROOT`，`ensure_default_vault()` 会创建 `~/Documents/llm-wiki-vault`（`LLM_WIKI_DEFAULT_VAULT_ROOT` 可覆盖）并写入配置；Windows 上同时写入用户环境变量。已有配置不覆盖。
- 配置目录在 [platform_paths.py](src/runtime/platform_paths.py)。测试由 [tests/conftest.py](tests/conftest.py) 隔离这些环境变量。
- 路径规则只在 [wiki_paths.py](src/wiki/wiki_paths.py)。人工笔记文件名用 `lowercase=False`、`fallback=""`、`ascii_punctuation=True`，现有文件不迁移。
- `raw/sources/` 是来源事实；`wiki/` 是可读层。活动页溯源只接受具体 raw 文件的 `sources` 与 `source_hashes`。
- 页面准备只走 [wiki_io.py](src/wiki/wiki_io.py) 的 `prepare_wiki_page`。读写剥离已退役的 `generated` 和 `maintenance: auto|manual`。`note_writer` 不自己算脱敏计数。

### 写入

页面事实只经 [page_mutation.py](src/wiki/page_mutation.py) 的 `PageMutationCoordinator`。

- 摄入在 [ingest_service.py](src/wiki/ingest_service.py)。项目证据用 `source_type=projects`；目标项目已存在时，传入 `file` 也写入 `projects`。内容变化只标 stale，不编译知识页。
- 笔记类型与路径见必守约定。
- 投影名单在 [projection_profile.py](src/wiki/projection_profile.py)，执行器不在那里。formal/chat 的路径和投影入口在 [page_mutation_adapters.py](src/wiki/page_mutation_adapters.py)。
- 派生策略只在 [page_policy.py](src/wiki/page_policy.py)。`generated`/`maintenance` 只存在内部列，不写回 frontmatter。非法 `lifecycle` 归一为 `review_required`。
- 日志条目在 [wiki_log.py](src/wiki/wiki_log.py)，分卷轮转在 [log_volume.py](src/wiki/log_volume.py)。
- 故障注入只用 [atomic_file.py](src/wiki/atomic_file.py) 的 `fault_context`。
- `wiki_update` 先 preview 再 apply。正文开头与标题不同的 H1 会被丢掉，warning 为 `title_heading_ignored`。`link_suggestions` 和 `duplicate_warnings` 只读、不改页面，失败不影响写入。
- 导航或概览的结构缺口在 repair 重放时升级为全量重建，并写入 operation journal。
- `wiki_sync_specs` 将调用方的 `source_root` 单向精确镜像到 `wiki/projects/<project>/specs/`，源目录已删的页面同步删除。仅 preview 接受 `exclude_paths`（如 `["frontend/"]`），在源与目标两侧排除目录，apply 沿用计划。项目脚本及其本地配置由 skill 的 `import` 分发。
- `wiki_manage_shared_spec(asset_kind="spec", ...)` 写 `wiki/entities/shared-specs/<scope>/specs/<tier>/<file>.md`。`scope` 为 `general|netsuite`，`tier` 为 `common|scenarios`。`derived_from` 非空并指向已有项目镜像页。显式 `sources` 由服务校验并计算 `source_hashes`，更新时省略则保留现有溯源。旧扁平公共页支持 `operation="delete"`。
- `wiki_manage_shared_spec(asset_kind="script", ...)` 写 `wiki/entities/shared-specs/<scope>/scripts/<file>`，保存 LF 行尾的 UTF-8 文本，由 `SharedScriptAdapter` 投影到目录和审计日志。`wiki_list` 和 `wiki_get` 可读取脚本，`wiki_query` 排除脚本正文。两种资产都通过 coordinator 应用计划。
- `wiki_archive`/`wiki_restore` 只公开 `plan|apply`。purge、recover、rebuild-index、migration 在 CLI。
- provenance/privacy 的 admin 维修走 [repair_plan.py](src/wiki/repair_plan.py)，不进 `PageMutationCoordinator`。`privacy-audit` 默认阻断未审批的 filename/wikilink 变更。

### 查询

唯一查询入口是 [query_pipeline.py](src/retrieval/query_pipeline.py)。

- 正文词元预算只在 [body_budget.py](src/retrieval/body_budget.py)。`wiki_get` 字节预算在 `content_catalog`，两套常量不共享。
- 一次查询一个 `QueryCorpusSnapshot`（[query_snapshot.py](src/retrieval/query_snapshot.py)）。资格判定走 [query_shared.py](src/retrieval/query_shared.py) 的 `snapshot_page_eligible`。回退和 context pack 只走 [query_recovery.py](src/retrieval/query_recovery.py) 的 `assemble_recovery`。超 `PAGE_TOKEN_BUDGET` 的页面只补页首加命中窗口。
- 召回启发式只在 [query_recall_policy.py](src/retrieval/query_recall_policy.py)。执行状态只在 [query_execution_context.py](src/retrieval/query_execution_context.py)。candidate 形状只在 [candidate_items.py](src/retrieval/candidate_items.py)。
- 质量门禁在 [query_quality_policy.py](src/retrieval/query_quality_policy.py)，位于 recovery 和 page dedup 之后、公开投影之前。`QualityGateSettings` 默认 `off`，不是 `wiki_query` 参数。`enforce` 在非空 baseline 被全部拒绝时 fail-open。校准 artifact 缺失或版本不符时 fail-open。缺兼容 identity 或最小 holdout 时结论是 `unproven`，保持 `off`/`shadow`。
- 图边在写入时由 [graph_edges.py](src/retrieval/graph_edges.py) 落入 retrieval store 的 `links` 表；查询时按已过滤候选集解析。`applies_to` 只存不计分。`source_hash` 与快照不一致时解析快照正文。
- wikilink 只走 [wikilinks.py](src/wiki/wikilinks.py)，不内嵌正则。
- frontmatter `questions` 只进第一个 passage 的 FTS `aliases` 列，不进正文或向量。
- RRF 权重默认 1.0。`LLM_WIKI_RRF_WEIGHTS` 在每次查询叠加；非法值只报告 `env_error`，不抛出。
- 评测只读：用 `EvaluationRuntimeSnapshot`/`EvaluationQueryService`。`app.server` 只允许在 `default_mcp_entry_adapter()` 内惰性导入。不得改 `server.CONFIG_REGISTRY`，不得写 telemetry 或检索库，不得 monkeypatch 全局 runtime registry。
- `wiki_list`/`wiki_get` 走 [content_catalog.py](src/wiki/content_catalog.py)，catalog 不读正文。`wiki_get` 的分页输入是 `cursor`（`body_cursor`/`bodyCursor` 是别名）；`next_body_cursor` 是响应字段。
- chat source 走 [chat_memory.py](src/wiki/chat_memory.py)，经 `wiki_write_note` 的 `chat_metadata`/`chat_derived`/`chat_sources`。
- `wiki_status` 只读已存在的执行 registry。首次查询前 `active/pending=0`，不要为了 status 把 registry 物化出来。

## 必守约定

- 项目页目录是 `wiki/projects/<project>/{index.md,specs/,plans/,troubleshooting/,researches/}`。`wiki_write_note` 写这些项目类型，以及 `knowledge`（`wiki/concepts/<domain>/`，不带 `project`）、`entity`（`wiki/entities/`）、`memory`（`wiki/memories/`，不带 `project`/`domain`）。代码分析写入 `specs/`、`plans/` 或 `researches/`。标准目录没有 `architecture/` 或 `pipelines/`。Frontmatter schema 在 `docs/schemas/`，不写进 vault。
- `wiki/` 由工具维护，授权后可以覆盖已有 wiki 页。人工只引入 raw。公开笔记入口是 `wiki_write_note`。已删除的 v1 工具和 `save_obsidian_note` 保持删除。
- durable Markdown 写入走 `atomic_file` + `PageMutationCoordinator`。投影失败时修已有 operation，不靠重试创建页面。
- 普通写入只做 RetrievalIndexStore 增量投影。全量 `index build|update` 是显式 CLI/admin。MCP 查询和写入不建库。
- fault 测试在顶层用 `fault_context` 注入。未注入请求保持 no-op。不把 `fault`/`fault_at` 加回生产签名，不建全局可变 fault registry。嵌套 context 退出后恢复外层；进线程前复制调用方 context。归档阶段词保持 `staged`/`pending`/`detaching`/`committed`/`rollback`。
- Windows 路径覆盖非法字符、冒号 ADS、保留设备名、控制字符、尾随点/空格。
- 写入 `encoding="utf-8"` 且无 BOM。读 Obsidian 可用 `utf-8-sig`。不用 PowerShell `Set-Content` 改项目文件。
- 密钥、个人 vault 路径、邮箱、手机号不进代码、测试和文档。脱敏在 [redaction.py](src/common/redaction.py)。

## 测试定位

测试在 `tests/<package>/test_<module>.py`。单测命令为 `uv run pytest tests/<package>/test_<module>.py`。

## Agent skills

See [AGENTS.md](AGENTS.md).
