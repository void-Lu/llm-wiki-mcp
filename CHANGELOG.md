# 变更记录

## 2.5.4

- Guide recall and durable writes through MCP instructions and tool descriptions alone across all five hosts.
- Refresh the active index only when stale at session end in Claude Code and Copilot CLI. Skip unchanged incremental projections.
- Bump the package and all five host plugin manifests to 2.5.4.

## 2.5.3

- Allow initial `wiki_get` (`offset=0` without `content_hash`) on `active` and `raw` text/script entries to return current disk content, the latest disk `content_hash`, and `index_fresh: false` when the index hash lags behind disk, keeping reads strictly read-only.
- Keep strict `content_hash` validation against current disk bytes on explicit-hash reads and pagination continuations, keep strict index hash verification on immutable `archive` bundles, and map deleted/corrupt files to `content_not_found`/`content_read_failed` with TOCTOU checks and live `M-xxx`/`P-xxx` verification.
- Bump the package and all five host plugin manifests to `2.5.3`.

## 2.5.2

- Route new concept and entity pages to their respective directories.
- Add field-level upsert diagnostics, compact listing, and CLI launcher parity.

## 2026-12-15 — v2.5.1：Raw 目录镜像通用化与跨平台加固

- 将清单同步模块与 `--profile` 从 NetSuite 专用命名改为 `crawler_manifest.py` / `manifest`；移除 Oracle 域名和 `crawler_version` 固定值校验，仍要求 `manifest_schema: 1`。
- 跨平台解析 `_deprecated.json` 中的 Windows/POSIX 相对与绝对路径，并拒绝点段穿越。`netsuite-help` 无运行时别名；若旧登记状态存在，移除对应 `.llm-wiki/raw-sync/<hash>/` 后用 `--profile manifest --adopt` 重新接管。
- 包与五宿主插件统一升至 `2.5.1`。

## 2026-12-14 — v2.5.0：Raw 目录镜像

- 新增通用 Markdown 与 NetSuite Help 清单镜像同步，需预览并确认完整差异。
- 为登记目录提供引用保护、崩溃恢复、一代备份和预览撤销。
- 保持五个 MCP 工具不变，升级 CLI 与五个宿主插件版本。


## 2026-12-10 — v2.4.0：检索召回、取代门控与冲突保留

- 加入 jieba CJK 搜索词、扩展代码标识符切分，并升级 schema v4 索引以支持 IDF 门控、取代关系闭包和对称冲突投影。
- 改进多变体融合、图扩展与导航页排序；在预算截断时将冲突页作为一组保留，并在 compact/JSON 响应中展示 `[CONFLICT]` 标记。
- 扩展离线评测以断言 `forbidden_ids` / `forbidden_paths`，严格核对矛盾对的成对召回和双方冲突标记；新增取代与冲突专项夹具。
- 将包及五宿主插件清单统一升至 **2.4.0**。

## 2026-12-09 — v2.3.0：薄路由 Skill、移除 SessionStart Hooks 与 1-RTT 指令收口

- 重构插件 Skill 为薄封装路由入口（`skills/llm-wiki/SKILL.md`，21 行），拆分 7 份按需加载的 `references/*.md` 指南，并内置零外部依赖的 `scripts/run_cli.py` 安全启动器。
- 移除全部 5 个宿主插件（`antigravity`、`claude`、`codex`、`copilot`、`dsh`）的 `SessionStart` hooks 及旧会话引导文件，包与五宿主版本统一对齐 `2.3.0`。
- 移除 `--profile core` 与 `LLM_WIKI_PROFILE` 分支，始终暴露全部 5 个公开 MCP 工具；升级超精简 `SERVER_INSTRUCTIONS`，内置 1-RTT 多查询与别名/tier fast-path 指引并同步 DSH `instructions.txt`；澄清 `SKILL.md` 常规写入一步提交边界。
- 加固召回、运行时配置与 `run_cli.py` 跨平台配置目录回退逻辑，修复 Linux CI 下的路径回退测试失败。

## 2026-12-09 — v2.2.1：热态检索、MCP 输出兼容与 SQL 过滤修复

- 热态检索按 SQLite `data_version` 复用文件鲜度校验；修复空 MCP 响应、compact/json 输出契约，并将页过滤下推 SQLite SQL。
- 修复 `mypy src` 类型检查并同步包、五宿主插件版本。

## 2026-12-08 — v2.2.0：检索与布局优化

- 改进 CJK 召回与 SQLite 热路径，集中实体布局校验，并更新五宿主插件与 lint 修复计划。

## 2026-12-08 — v2.1.0：零向量检索与多查询召回

- 完全移除模型依赖、向量 CLI 和向量配置。升级前从 `config.yaml` 删除 `retrieval.embedding` 与 `retrieval.ranking.rrf_weights.vector`；遗留字段会被拒绝，索引统一为 `PRAGMA user_version=3`，索引更新会从 Markdown 重建已知旧版或不完整投影。
- 加入双通道代码/CJK 分词、别名精确索引、加权 FTS5、多查询 RRF 与 `NO_MEMORY_FOUND` 拒答。
- 新增五段 SimHash 近重复和矛盾/引用健康度离线 Lint、批量 `bulk-import`、多查询合成评测及别名/tier 指引；五宿主插件统一升至 2.1.0。

## 2026-12-08 — v2.0.0：单引擎、五工具 MCP 与扁平新页布局

- **破坏性变更**：默认 MCP 工具从 11 个收敛为 `wiki_recall`、`wiki_get`、`wiki_upsert`、`wiki_list`、`wiki_spec`。旧工具映射、参数变化及退役命令见 [README 迁移表](README.md#v1-工具迁移)。
- 冲突自由的变更由一次 `wiki_upsert` 请求提交；CAS、幂等和五类硬冲突检查集中在统一 Store。风险操作先返回确认计划，硬冲突保持阻断。
- 索引统一为 active、raw、archive 三个 SQLite 库。新普通页写入 `wiki/global/` 或 `wiki/projects/<project>/`；旧深层页面和 v1 归档包保持可读，归档恢复由 v2 引擎验证。
- 退役 `bench`、旧 `retrieval-eval`、`raw-replace` 和 v1 页面维护胶水。评测改用 `eval`；Raw 来源变更追加新 snapshot，不替换整树或静默重绑旧来源。
- 插件和 wheel 版本升至 **2.0.0**。生产切换要求先停 v1 写入方并处理 pending；回退须先备份、逐笔对账并合并 v2 新增事实。真实 reviewed 语料质量仍为 **unproven**。

## 2026-12-07 — v1.2.1：分级子代理委派指引

- 为完整会话指引、SessionStart/MCP initialize 摘要及 DSH system prompt 加入分级读写委派、主代理决策边界、冲突必停回传、防递归与宿主能力不足时直接调用 MCP 的规则。
- 同步插件规范、知识编译规范、安装文档、README 与 ADR-0018；新增引导文本、握手摘要和 DSH 适配器契约断言。
- 保持 11 个公开 MCP 工具契约和服务端零 LLM 调用不变；包及五宿主 manifest 升至 **1.2.1**。

## 2026-12-07 — v1.2.0：自主读写与冲突人工裁定

- 知识库按任务价值自主渐进读取和执行常规无冲突写入；用户显式指令优先，冲突先基于来源和范围自分析，再请用户裁定。完成自主变更后在回复末尾列出路径。
- 保留 Wiki/raw 内容仅作证据的反注入边界；不在会话结束自动保存 chat 或写入 `raw/`，`shared-spec-vault` 继续遵循显式 skill 规则。
- 同步宿主会话指引、DSH 注入、MCP initialize `instructions`、工具描述、默认 memory 模板、ADR、词汇表、规范、安装文档和回归测试；11 个 MCP 核心工具契约不变。
- 包及宿主插件版本升至 **1.2.0**。

## 2026-12-02 — 长期记忆约定：项目目录收紧、schema 迁出 vault、SessionStart 短摘要

- 项目默认子目录只保留 `specs/`、`plans/`、`troubleshooting/`、`researches/`。`architecture/` 与 `pipelines/` 不再属于路径允许集、导航分组或标准写入类型；存量页面仍可读可检索，插件不会批量删除 vault 内容。
- 新增顶层内容树 `wiki/memories/`（如 `wiki/memories/brief.md`）存放 Core / 简报等跨任务短记忆；空 vault 会初始化该目录、索引和简报模板，不预填使用者偏好或项目列表。
- Frontmatter schema 规范改为只维护在插件仓库 `docs/schemas/`（通用 schema + 各目录类型分册）。新 vault 不再生成 `schema.md`。
- `SessionStart` hook 改为注入较短的 `plugins/session-guidance-digest.md`。完整用法仍是 `plugins/session-guidance.md`，随宿主插件包分发，由 hook 注入摘要；不要把该文件的绝对路径写进全局提示词，也不再建议用 `@` 引用。会话结束不会自动写入 `raw/`，必须由当前请求明确授权。
- `wiki/` 改为完全由 AI 维护：人工只引入新的 raw 文档，不再手改 wiki 知识。已移除 frontmatter 字段 `generated`，并停止写入伴随的 `maintenance: auto|manual`。`sources` / `source_hashes` 等其余溯源与锁定字段保留。`wiki/overview.md` 计数改为单一的 `Pages`。导航写入器会在顶层 `wiki/index.md` 列出 Memories 分组。
- 评测默认数据集标识改为中性的 `wiki-query-gold`；默认准轨路径不再指向 `codingwork`。未把私有 `.eval` 黄金集打成对外默认。
- 运行时示例与注释去掉 NetSuite 专用表述。经检索，不存在单独的 NetSuite 查询忽略表；`GENERIC_TITLE_TOKENS` 仍是通用文档词（api/docs/overview 等）。


## 2026-12-01 — Codex 插件改用原生 .codex-plugin 清单以加载 SessionStart hook

- Codex 专用插件包不再使用根目录 Agent Plugins `plugin.json`（`extensions.com.openai.hooks`）。Codex 0.170+ 的 hook 加载器会忽略该格式，且根目录 `plugin.json` 还可能掩盖 `.codex-plugin` 覆盖层中的 hooks。
- 改为在 `.codex-plugin/plugin.json` 中使用顶层 `hooks`（`./hooks/hooks.json`）与 `mcpServers`（`./mcp.json`），与 ponytail / oh-my-codex 等可被发现的插件布局一致。其他宿主插件包不受影响。

## 2026-11-26 — wiki_get 接受 body_cursor 作为 cursor 别名

- `wiki_get` 增加 `body_cursor` / `bodyCursor` 作为 canonical `cursor` 的别名，便于把上次返回的 `next_body_cursor` 值回传；`next_body_cursor` 仍只是输出字段，不是入参名。若同时传入 `cursor` 与别名且值冲突，返回 `validation_error`，并在 `conflicting_arguments` 中列出参数名，错误信息不回显游标值。

## 2026-11-25 — v1.1.0：自包含宿主插件内置 MCP 服务 wheel

- **版本升级**：包版本与各宿主插件模板统一升至 **1.1.0**。

- **插件自包含打包**：`scripts/build_wiki_plugins.py` 改为先构建 sdist 再由 sdist 构建纯 Python wheel，导出 `uv.lock` 锁定的运行时依赖 `server/constraints.txt`（不含 `dev` 与可选 `vector`），并随各宿主插件一起分发；同步对 wheel 顶层条目做 `src/` 白名单校验，防止残留构建产物混入。
- **统一可移植启动**：各宿主 MCP 配置改用 `uvx --python ">=3.11" --with-requirements "<ROOT>/server/constraints.txt" --from "<ROOT>/server/<wheel>" llm-wiki-mcp-server`（Claude 用 `${CLAUDE_PLUGIN_ROOT}`，其余宿主用 `${PLUGIN_ROOT}`，DSH 由 `adapter.mjs` / `index.mjs` 在加载时按插件目录展开），兼容含空格路径且不含本机绝对路径；移除 `--server-command` / `--server-arg` 外部安装模式。
- **构建门禁与目录精简**：默认拒绝脏 Git 工作区构建（显式传 `--allow-dirty` 放行）；同步版本号到各宿主 manifest 与本地市场清单；按宿主裁剪冗余文件（`session-guidance.md` 仅入 DSH，`session_hook.py` 不入 DSH，`agents/openai.yaml` 仅入 Codex），并附带面向插件用户的简短 `README.md`；`MANIFEST.in` 增加 `prune tests`。
- **零配置默认 Vault 与重命名**：全新环境首次启动 MCP 服务（无 `config.yaml` 且无 `LLM_WIKI_VAULT_ROOT`）时自动创建 `%USERPROFILE%\Documents\llm-wiki-vault`（macOS/Linux 为 `~/Documents/llm-wiki-vault`）、写入 `config.yaml` 并在 Windows 上持久化用户级 `LLM_WIKI_VAULT_ROOT`；已有用户配置优先沿用不被覆盖。`llm-wiki-mcp init` 支持无参一键初始化与自动 `mkdir`，新增 `llm-wiki-mcp config rename-vault` 同步修改本地 vault 名称（及目录）、`config.yaml` 与 `LLM_WIKI_VAULT_ROOT`。运行期状态与缓存保持在 `<vault>/.llm-wiki/` 内，不影响插件目录。
- **宿主范围与 `cc-switch` 共存**：Codex、Claude Code、GitHub Copilot、Antigravity CLI、DSH 已完成打包与验证；Google Antigravity for VS Code 因扩展未原生暴露插件内置 MCP 且不采用绝对路径兜底，暂缓支持。推荐各宿主原生安装本插件包、`cc-switch` 仅切模型 Provider，不在 `cc-switch` 重复注册 `llm-wiki` MCP。详见 `docs/adr/0016-bundle-mcp-server-wheel-in-host-plugins.md` 与 `docs/wiki-plugin-installation.md`。

## 2026-11-09 — v1.0.0：SAG2 hop 默认主路径

- 版本号升至 **1.0.0**。`wiki_query` / Query V2 **默认**主路径改为：BM25/FTS5 初召 → 本地 `EvidenceJudge` → `TermSelector` 抽词扩检 → `Sag2HopController`（`H≤2`，对齐 SAG2 Algorithm 1）；**不再**默认走 P2 ladder（coverage → wiki_relaxed → all_coverage → raw_zero）及 0008/0015/0018 补丁。
- **本地判证 only**：默认 `HeuristicEvidenceJudge`；禁止托管 JEV / 为判证外传 vault。本地 LLM 钩子预留，不可用时回退规则。
- **wikilink 图扩展**：仅在 hop（及证据分 soft-blend）**之后**对 top 证据跑一次；邻居不参与扩词。实现仍传 `max_graph_hops=2`（与既有 `apply_graph_expansion` 参数一致）；设计「一度」语义以种子出发的有界扩展为准，未另收紧为硬编码 1。
- **raw 兜底**：仅当 wiki+hop 为空或证据极弱（top 证据分 `< 0.15`）时 **单次** raw FTS（`strict`）；失败返回空结果 + `wiki_hop_empty` / `wiki_hop_weak`（可带 `raw_single_shot_empty`）。不重入旧 ladder。
- **兼容开关**：`enable_legacy_p2_ladder=True` 可显式打开旧 ladder 对照；默认 `False`。
- **MCP 稳定**：不改名 `results` / `additional_results` / `budget` / 顶层 ok 信封。新增 `pipeline.sag2_hop`：`hops_run`、`judge_calls`、`expansion_term_count`、`stop_reason`、`truncated`、`raw_single_shot`。
- **废弃（仍可读、默认惰性）**：`pipeline.coverage`（默认 `triggered: false`）、`counters.relaxed_fts_hits`（默认 0）及 ladder 相关 lexical mode 名；文档层标 deprecated，默认路径不应再触发。
- 向量检索仍为既有 opt-in / hybrid；查询时生效，**无需**为 hop 重建索引。详设见 `docs/specs/2026-11-09-sag2-hop-default-design.md`，实现计划 `docs/plans/2026-11-09-sag2-hop-default.md`。

## 2026-11-09 — v1.0.0：SAG2 召回回升（弱池 raw merge + Judge 加权）

- **弱池 raw：** wiki+hop 候选非空但 top 证据分 `< 0.15` 时，单次 raw FTS **merge** 并入（复用 `merge_weak_primary_raw`），**不再**整池 replace；**空池**仍 replace。
- **Judge 加权：** `HeuristicEvidenceJudge` 对标题/路径 token、CJK 连续片段、标识符式 token 增加有界 bonus，分数仍 clamp 到 `[0,1]`；hop 调用传入 `PassageHit.title` / `page_path`。
- **Telemetry：** `pipeline.sag2_hop.raw_fallback_mode` = `none` | `raw_merge` | `raw_replace`；`raw_single_shot` 在 merge/replace 时仍为 `true`。
- **不做：** 不恢复默认 P2 ladder；本轮不含 TermSelector 问句稀有专名保留（Approach C）。
- **验收（已跑，门禁未过）：** codingwork gold 同口径目标 **R@10 ≥ 0.80**。LU-C 实测（commit `493ba9e`，29 cases，丢 `codingwork-0029`）：**R@10 = 0.6428**（基线 hop-default 0.6655，Δ −0.0227）→ **FAIL_LOUD**；不得宣称召回回升成功。应用代码保持 Approach A 现状，后续可跟 Approach C / 阈值 / merge 排序；**不**静默恢复 P2 ladder。详设 `docs/specs/2026-11-09-sag2-recall-lift-merge-judge-design.md`；评测笔记见 plan Task 4 results。

## 2026-11-09 — v1.0.0：SAG2 召回第二刀（coverage raw merge + CJK wiki_relaxed）

- **刀 1 — 空洞 raw merge：** hop+图扩展后，若问句仍有未覆盖 Latin/标识符 token（复用 `uncovered_latin_terms`）且池非空，则 **一次** raw FTS，经 `merge_coverage_items` **merge** 进 wiki+hop（非整池 replace）；与第一刀弱池 merge **共用至多一次** raw。
- **刀 2 — 空池/CJK wiki_relaxed：** 池为空或弱（top 证据 `< 0.15`）**且**问句含 CJK 时，发 **单次** 有界 `wiki_relaxed`（`WIKI_RELAXED_SINGLE_SHOT_LIMIT=40`）；弱噪声弃权；仍空则走既有 empty→raw **replace**。
- **Telemetry：** `pipeline.sag2_hop.recovery_reasons` 可含 `coverage_raw_merge` / `wiki_relaxed_cjk` / `wiki_relaxed_empty`；`raw_fallback_mode` 仍为 `none` | `raw_merge` | `raw_replace`；`pipeline.coverage.triggered` 在刀 1 采纳 raw 时可为 `true`。
- **不做：** 不恢复默认 P2 ladder；本轮不含刀 3（图扩展/bonus 抖动）。
- **验收：** codingwork gold 同口径 **R@10 ≥ 0.75**；未达标须 FAIL_LOUD。详设 `docs/specs/2026-11-09-sag2-recall-knife-coverage-relaxed-design.md`。

## 2026-10-20 — 检索 P2：raw 池多词实体共现 / 短语召回（0008）

- 
aw_recovery_candidates：问句含多词拉丁实体（identifier_phrase_tokens ≥ 2）时，在 ladder 结果上**并入**一次 identifier_phrase FTS（按 passage_id 取高分），避免 plug-in 等误触发的 qualified_code 挤掉 mail+capture 共现页。
- 短语加分不再仅限 
aw_lexical_mode == identifier_phrase；ladder 上报 mode 不变。
- 二次检索空/失败 fail-open；不动 0015 page-union、0018 denylist / FTS-slice、刀2 公式、池内去重配额。

## 2026-10-20 — 检索 P2：coverage 未覆盖拉丁词改为页级并集（0015）

- `merge_coverage_items` 对 raw 是否盖住 uncovered latin：按同 `page_path` 全部候选 passage 的 token **并集**判定，不再只看 `select_best_per_page` 选中块。
- 展示/融合载体仍用 page-best；刀2 `authority = 0.35 × coverage_ratio` 公式不变（ratio 用页级 covered）。
- `raw_recovery_candidates` 向 coverage 传递多 ordinal FTS 命中（不再提前压成一页一条）；缺兄弟时行为与旧 passage 门一致。
- 本刀不修 0008 池召回、不做刀3、不动 denylist / FTS strong-slice。

## 2026-10-20 — 检索 P2：primary 强证据仅 FTS 切片（0018）

- `primary_fill_is_strong` 只看 `fts_rank is not None` 的 seed；title-candidate / 仅 graph 页不能单独把 `wiki_strong` 拉真挡住 `raw_zero`。
- 与 `has_primary_recall = bool(ranked)`（title merge 前）对齐；denylist / GENERIC / relaxed / 刀1 body 门不变。
- 结果里仍可保留 title/graph 页；本刀不加 `custom` 等泛化词。

## 2026-10-20 — 检索 P2：primary title-token 泛化 denylist（0018）

- primary「强」的 title-token / ED-1 臂：去掉泛化词后至少 1 个实词，或重叠 ≥2 个 token（含全泛化多词例外）；单点 `{record}` 不再挡住 `raw_zero`。
- **仅** `body_evidence=False`（primary）；relaxed 任意 title-token 重叠仍强。
- 名单不全时加词、不改公式；不动 coverage / qualified 短路 / 刀1 body 门。

## 2026-10-19 — 检索 P2：簇 C（primary 强信号收紧 / coverage 抬 raw）

- primary「强」不再把仅 body 的 phrase/identifier 命中当作已回答；无 title/path 证据且无 qualified 时走既有弱 primary → 有限额 `raw_zero`（`wiki_weak_primary`）。
- coverage 合并时：覆盖未覆盖拉丁词的 raw 页按覆盖比例获得与 wiki 同档的 authority 偏移（`0.35 × coverage_ratio`），便于 Help Docs 进入 top-k；wiki authority 公式不变。
- 本轮不加粘连模块名别名、不加向量、不处理无答案强噪声；查询时生效，**无需**为 P2 重建索引。

## 2026-10-19 — 检索 P1：弱 primary 探测 raw 升梯

- 弱 primary（无 qualified / title / identifier / phrase 强信号）时可探测有限额的 `raw_zero`，reason 为 `wiki_weak_primary`。
- **弱 primary 升 raw 时与现有 wiki 命中 RRF 合并**（`combined_active_raw`），不再整页 `raw_only` 替换，避免金标仍在 wiki 时被冲掉（如 0002）。真正 wiki 零结果仍 `raw_only`。
- 强 relaxed / 强 primary / 成功的 coverage merge 仍阻止 raw-only 替换。
- 本轮不加粘连模块名别名；查询时生效，**无需**为升梯重建索引。

## 2026-10-19 — 检索 P0：file 不推断 project / active 挂 qualified_code / 弱 relaxed 弃权

- `raw/sources/file/` 路径索引时不再把路径段写成 `project`（如 NetSuite Help Docs）；`wiki/projects/`、chat 与 frontmatter `project` 规则不变。`project=codingwork` 等过滤可命中共享 vendor Help。**已有 raw 索引需重建**（`llm-wiki-mcp index build --scope raw`）才会清掉旧的路径推断 project。
- Stage-one `qualified_code`（如 `N/workflow`）在 `active` / `auto` / `knowledge` / `all` 与 `raw` 一样启用，避免中文问法把限定符冲出 top-k。
- 仅有弱 `wiki_relaxed` 填充（strict 与 qualified 皆空、无 title/限定符强信号）时返回空结果（真弃权），不再把噪声当作已回答；带 title/限定符等强信号的 relaxed 行为不变。

## 2026-10-19 — 检索父块扩展

- Small-to-Big 父块扩展：`pack_context` 前按同页 `ordinal±window`（默认 1）拼接邻块正文（去 overlap、有字符预算）；公开 citation / `passage_id` 仍指向命中小块。新增 `retrieval.parent_expansion` 与 `RetrievalIndexStore.passages_at_ordinals`；无 schema / 向量变更。可通过 `expand_parents` / `parent_window` / `same_heading_only` 关闭或调整。

## 2026-10-15 — MCP 工具 schema 去掉 JSON Schema title 注解

- MCP 导出的工具 inputSchema/parameters 在注册时去掉 Pydantic 生成的 JSON Schema 注解字段 	itle（根级如 wiki_write_noteArguments、属性级如 Title），避免 SuiteCloud Developer Assistant 因 	ools[].function.parameters.title 返回 HTTP 204 空响应。
- 名为 	itle 的真实参数（如 wiki_write_note）保留在 properties 与 
equired 中；仅去掉其 schema 内部的注解 	itle。
- 新增 common.json_schema_sanitize.strip_json_schema_title_annotations；工具调用行为与参数校验不变。

## 2026-09-29 — 检索上下文

- 公开状态（`wiki_status` 的 `config.retrieval.ranking`、CLI `status`/`config show`）新增生效 RRF 权重 `rrf_weights` 与每项来源 `rrf_weight_sources`（`default`/`config`/`env`），环境变量非法时带 `env_error`。仅新增字段。
- `wiki_write_note`（`save_obsidian_note`）新增可选参数 `questions: list[str] | None`：与 `aliases` 同样校验（去空白、去空串、≤ 20 项 × 300 字符、脱敏、大小写不敏感去重），写入 frontmatter `questions`（在 `aliases` 或 `title` 之后）；非法输入返回 `invalid_questions` 且不写入，chat 类型拒绝。不传、`None`、`[]` 时页面逐字节不变。
- 可配置主融合 RRF 权重：`retrieval.ranking.rrf_weights`（`fts`/`title`/`vector`，默认 1.0）与环境变量 `LLM_WIKI_RRF_WEIGHTS`；默认排序逐位不变。`run_query_v2` 新增可选参数 `rrf_weights`，`fusion_score` 新增可选参数 `rrf_weights`。
- 超过页面正文预算（约 2400 token）的强相关长页面，不再只从页首补全：保留页首 passage 后，以命中 passage 为中心交替扩展前后相邻 passage。放得下预算的页面行为不变；排序不变，无需重建索引。
- 可选 frontmatter `questions`（本页能回答的问题）进入检索：并入页面第一个 passage 的 FTS `aliases` 列。无 schema 变更；没有该字段的页面索引不变，已有 `questions` 的 vault 需要一次增量/全量重建才会生效。
- 查询结果正文按阅读顺序拼接同页 passage，并去掉相邻 chunk 的重叠（按 passage 单位比较，8–128 个单位）；同一次响应中已出现过的长段落（字母数字 ≥ 48，汉字计 2）在后续页面省略，结果页至少保留第一段正文。`PassageHit` 新增 `ordinal`（默认 -1），`ContextPassage` 新增可选 `ordinal`。排序不变，无需重建索引。

## 2026-09-29 — 向量嵌入文本与写入提示

- 向量索引改为嵌入“页面标题 + 标题路径 + passage 正文”（`embedding_text`；与标题相同的 H1 不重复），存储的 passage 文本与词法检索不变。向量记录的 content hash 同时覆盖嵌入文本，改标题或改小节标题会让对应向量变为 stale。向量索引 schema 升为 3，旧索引报告 `index_incompatible`，需要执行一次 `llm-wiki-mcp vector build`。
- `wiki_update(action="preview")` 也返回可选的 `link_suggestions`：按 apply 将写入的页面渲染结果（frontmatter 合并、标题行、脱敏）计算，页面自身的索引行替换为新标题/别名；同一 plan 的 preview 与 apply 返回相同提示（期间其他页面未变化时）。
- `wiki_write_note` 与 `wiki_update(action="apply")` 保存成功后返回可选的 `link_suggestions`：正文中提到其他 Wiki 页面标题/别名/多词文件名却未链接的位置（每个目标只报第一次，含 `target`、`title`、`mention`、`line`、`link`）。跳过代码、已有链接、页面自身、已链接目标、过短或指向多页的词；拉丁词按词边界、单词须大小写一致，中文按子串且长词优先。只读取已构建的检索投影，不改写页面；无提示时不出现该字段。
- 修复：没有 frontmatter `title` 的旧页面（标题来自正文 H1）经 `wiki_update` 纯正文更新后，标题被改成文件名（如 “Legacy Heading Title” → “legacy”）。现在按 frontmatter `title` → 原页面第一个 H1 → 文件名的顺序确定标题，并把该标题写入 frontmatter。
- `wiki_update` preview/apply：`incoming_body` 开头的 `# H1` 与将保留的页面标题不同时（该行会按原有行为被 frontmatter 标题替换），在 `warnings` 中返回 `title_heading_ignored: ...`，提示改用 `incoming_frontmatter.title`。标题行为不变。
- 修正默认 `schema.md` 模板（`DEFAULT_SCHEMA_TEXT`）对受控更新的描述，使其与代码一致：锁定字段为 `type`、`created`、`concept_id`、`entity_id`、`entity_type`、`source_path`、`source_hash`，`title` 不锁定（改名通过 `incoming_frontmatter.title`）；`incoming_frontmatter` 字段整体替换原值，数组不做去重合并。行为不变；已有 vault 的 `schema.md` 不会被改写。
- `wiki_write_note` 新增可选参数 `aliases: list[str] | None`：去空白、脱敏、大小写不敏感去重、去掉与标题相同项，≤ 20 项且每项 ≤ 120 字符（否则 `invalid_aliases`）；写入 frontmatter `aliases` 并参与新建时的重复标题检查。不传或结果为空时输出与此前逐字节相同。
- `duplicate_warnings` 每条新增可选的 `confidence`（`high`/`related`）：拼写变体与相同标题为 `high`；只多出整词/字（`title_contains`，或词集合互为真子集的 `similar_title`）为 `related`；`wiki/projects/` 下的新页面对 concept/knowledge 页的非相同标题匹配为 `related`。`high` 排前。
- `wiki_update` preview/apply 在 `incoming_frontmatter` 改动 `title`/`aliases` 时、`wiki_manage_shared_spec` upsert preview 在新建或改名时，对页面新增的标题/别名返回可选的 `duplicate_warnings`（排除页面自身；纯正文更新不返回）。
- `wiki_write_note` 新建页面后返回可选的 `duplicate_warnings`（最多 5 条，页面照常创建）：标题经 `ConceptRegistry.resolve` 与已有标题/别名归一化后相同（`same_title_or_alias`），或字符 bigram Jaccard ≥ 0.6（`similar_title`），或一方包含另一方且较短一方 ≥ 3 字符、占比 ≥ 0.5（`title_contains`）。`ConceptRegistry` 新增可直接传入记录的构造方式与 `resolve(..., collect_evidence=False)`（跳过 FTS 与全库 wikilink 扫描）。

## 2026-09-29 — 图扩展排序修复

- 排名版本升为 `query-v2-passage-rrf-11`；质量门控校准产物需按新版本重新生成（旧版本身份不匹配时按既有规则 fail-open）。
- 自然语言关系问题走 `wiki_relaxed` 恢复分支时也执行有界图扩展（active scope、同一快照/过滤边界/上限），不再只在 strict 种子阶段生效；同一请求内复用已构建的候选边界与图。
- 纯图候选不再统一截断到 0.75 后按路径排序：累计原始关系证据并以 `0.75 × E / (E + 3)` 单调映射，证据更强的页面排在前面；有词法/向量信号的候选仍按自身分数 15% 截断。
- frontmatter 类型关系参与图证据：`derived_from`（取 origin 的 `path`）权重 3.0、`related_objects` 权重 2.0，目标与 wikilink 一样按当次候选集解析到页面，并作为可遍历的一跳边；`applies_to` 是适用标签（`languages`/`frameworks`），不指向页面，只以 `key:label` 存储、不计分。检索库 schema 升为 4（边表中类型关系的解析字段变化），旧库需 `llm-wiki-mcp index build`。
- 纯图候选的上限改为相对种子：`0.7 × 最强贡献种子的相关分 × E / (E + 3)`（相关分取种子自身的 fusion/keyword/vector 最大值，不含图分），strict 与 relaxed 阶段一致；纯图页面始终低于把它带进来的种子，强种子的邻居可以越过弱词法候选。graph_v1 MRR@10 0.5057 → 0.5351、nDCG@10 0.5873 → 0.6189，R@1、direct R@1/MRR、无答案误命中、v2_40 与 CI 冒烟不变（详见 `tests/fixtures/retrieval/graph-eval-baseline.md`）。

## 2026-09-29 — 检索图边持久化

- 检索 store 新增 `links` 表（schema version 3）：wikilink、`sources` 来源边以及 `related_objects`/`applies_to`/`derived_from` 类型关系在页面投影时抽取，随 build、单页 update、rename 与 delete 同事务维护；类型关系暂只存储、不参与图评分。
- Query V2 图扩展改读持久化边，不再每次查询解析全部页面正文；wikilink 仍按当次已过滤候选集解析，图分数与排序保持逐位不变，边的 `source_hash` 与查询快照不一致时回退解析快照正文。
- 修复图扩展 `shared_source` 证据：查询快照把 frontmatter `sources` 列表冻结为 tuple 后被当作单个值比较，多来源页面之间无法匹配、标量与单元素列表也互不匹配；现在逐项比较来源。
- 升级后旧检索库报告 `index_incompatible`，写路径返回 `rebuild_required`，需要运行一次 `llm-wiki-mcp index build`；不做隐式迁移。

## 2026-09-20 — 规范镜像与公共规范维护

- 新增 core MCP 工具 `wiki_sync_specs` 与 `wiki_manage_shared_spec`（均为 preview/apply/discard 两阶段），core profile 从 9 个业务工具变为 11 个；README、CLAUDE.md 与 `.trellis/scripts/spec_lint.py` 的冻结集合同步。
- `wiki_sync_specs` 把调用方 `source_root` 指定的项目规范目录精确镜像到 `wiki/projects/<project>/specs/`（不假设 `.trellis/spec`）：源目录已删除的页面同步删除，不保留历史副本；`wiki_manage_shared_spec` 管理 `wiki/entities/shared-specs/<file>.md` 单页 upsert/delete，公共页必须声明 `applies_to`、可选 `conditions` 以及非空 `derived_from`（指向具体项目镜像页），并保留规则正文原文。
- formal adapter 新增统一 `delete` operation：页面删除由 `PageMutationCoordinator` 提交（`DELETED_PAGE_HASH` 哨兵、commit 时 unlink），依赖、检索、导航、overview 和审计投影按 formal profile 执行；投影失败按同一 `operation_id` 走 `repair()`，不重写页面、不使用 `project_existing`。
- 规范维护的预览计划是短期快照，只保存当前树指纹、CAS 哈希和 `page_path -> operation_id`，不保存审核状态和旧正文；每次导入重新审核。镜像与公共页正文先做 UTF-8 无 BOM 校验，再以原子写落盘。
- 规范写入保持与普通写入相同的索引边界：检索索引缺失返回 `rebuild_required`，不在 MCP 路径全量重建；`overview` 增量接受删除提示（`created=False`）只重写概览页，计数漂移继续由 `repair page-operation` 全量通道兜底。
- 新增用户级 skill `shared-spec-vault`（`sync`/`extract`/`import` 三个模式，逐项审核、不写审核记录），生成在仓库 `skills/` 下，安装需手动复制到用户 skills 目录。

## 2026-08-20 — 架构深化 r5 G1 恢复通道

- `repair page-operation` 重放遇到导航/overview 的已知结构缺口时，显式升级为无 hint 的全量投影，修复 G6 fail-loud 后原有 repair 死循环；首次页面写入仍保持 fail-loud。
- operation journal 安全记录升级标记和原始稳定错误码，增量失败提示改指向真实的 `repair page-operation` admin 命令；不新增普通 MCP 写入中的隐式全量检索重建。
- Query V2 收拢执行视图、请求投影选项、seed 统计和召回切片，`QueryTelemetry` 在数据库被外部重置后自动重建 schema 并重试；公共响应保持逐位不变。
- 初始化投影集的三文件判定统一由 `wiki_paths.py` 持有，navigation-first 的裸 vault 引导顺序改为显式契约并由回归断言守护。
- G4 收敛写路径：`wiki_update` 与 `wiki_write_note` 共用 `page_mutation.explain_stage`，移除 note 响应的死字段 `indexed: null` 和 chat 检索死回退；导航/概览生成页统一使用 `wiki_io.render_page`，概览也只在 UTF-8 字节变化时写入，增量 API 仅保留 `created` 提示。

## 2026-08-19 — discovery 资格与摄入投影防御收敛

- discovery 快照页面资格统一复用 `snapshot_page_eligible`，并清扫零消费兼容转口与校准 loader memo；既有公共结果行为保持不变。
- 摄入 profile 缺失投影阶段返回稳定 `projection_stage_missing` 错误，不再暴露裸 `KeyError`。

## 2026-08-19 — note_writer 接口与脱敏 owner 收缩

- 删除 `save_obsidian_note` 的无效内部参数与 overwrite 分支；页面脱敏和 `redacted_count` 统一由 `prepare_wiki_page` 计算并由 writer 透传，`wiki_write_note` 公共 schema 与响应字段不变。

## 2026-08-19 — Query V2 死代码与只读状态边界清扫

- 删除质量门禁与日志 operation index 的无调用方私有包装、评测死转口，并让评测/server 从各自 owner 导入查询类型与常量；G1 已落地的公开 report seam 与 MCP lexical adapter 保持不变。
- 修正查询取消诊断的 ranking/fallback 阶段标签；`wiki_status` 在没有查询时不再创建 `QueryExecutionRegistry`，只返回未初始化的执行量摘要。

## 2026-08-19 — KnowledgeDependencies 页面策略接口收敛

- 依赖投影内部 `update_page` 改为接收冻结 `PagePolicy`，并由存储边界统一展开 SQL 列与保留策略校验；正式页面、隐私审计和 provenance migration 不再重复展开五个策略字段。MCP 公开接口和表结构不变。

## 2026-08-19 — wiki_update 准备校验顺序统一

- 合并 `wiki_update` preview/apply 的 incoming 准备流水线，统一执行 `REMOVED_FIELDS`、sources、参考段/wikilink 归一化与校验、lifecycle 校验；同一非法 sources + inactive 页面现在返回一致的来源错误优先级。

## 2026-08-19 — Query V2 规则质量门禁接线

- 接通 vault 级可选校准 `artifact_path`：相对路径按 vault root 解析，shadow/enforce 共用一次校准视图；artifact 缺失或 policy 版本不匹配时 fail-open 保留候选并记录有界诊断，评测 engine 与 MCP 入口共用门禁设置。

## 2026-08-18 — Query V2 规则质量门禁

- 新增 Query V2 page-level 规则质量门禁，支持 runtime snapshot 下的 `off`、`shadow`、`enforce` 三态；shadow 不改变公共结果，enforce 全拒绝时 fail-open 返回 baseline 并记录 `gate_would_suppress_all`。
- 新增按 score family/分桶校准、阈值 backoff、质量门禁评测指标、ranking/config identity 与 JSON/Markdown 安全投影；评测 identity 或样本证据不足时保持 `unproven`。
- 当前 holdout 不满足正式放行条件，生产默认保持 `off`/`shadow`；不新增 `insufficient_evidence` 公共结果码，不改变 no-results、discovery-only、index unavailable、取消/超时语义。

## 2026-08-14 — 退役清理工具完成

- `wiki_ingest` 删除 `superseded_jobs`，保留 `stale_pages` 与 `generation`；`wiki_status` 删除 `queue`。
- 移除 `SupersedeRegistry`、`repair codegraph-removal` 清理命令、`wiki/sources` 一次性归档脚本及孤立 JS；真实 vault 已完成迁移，无需再次运行清理工具。
- ADR-0012 记录删除前提、公共契约收缩和对 ADR-0011 清理条款/cleanup 任务 PRD 字段闸门的 supersede 关系。

## 2026-08-13 — 移除 CodeGraph 摄入

- 删除 `wiki_codegraph_import`、CodeGraph 摄入包及其 retrieval/write policy 消费点；core MCP 工具从 10 个变为 9 个，`wiki_status` 不再返回 CodeGraph 字段。
- 新增 `repair codegraph-removal plan|apply`，可清理带完整 CodeGraph 标记的 architecture/archive 页面和 `raw/sources/projects/*/codegraph/` 目录；`architecture/` 目录本身、手工页面和其他 raw 内容保留。
- 升级后未清理的旧 CodeGraph 页面按普通 generated 页面处理，查询不再施加 `project_code` 专属隔离；旧 raw 文件按既有 raw scope 索引边界处理。清理后如有显式 vector index，需按返回的 `rebuild_required` 提示重建。

## 2026-08-12 — 架构整改与检索/写入管线收敛

- 统一 durable Markdown 写入：`atomic_write_text`、CAS、`PageMutationCoordinator` 和 page-operation journal 现在共同负责页面事实提交、幂等重试和可恢复投影；页面已提交但派生投影失败时返回 `repair_pending`，不重复创建页面。
- `wiki_write_note`、`wiki_update` 与 chat source 统一接入页面变更协调器；普通页面变更改为 RetrievalIndexStore 单页增量投影，导航与 overview 分离维护；索引缺失或不兼容时明确返回 `rebuild_required`，全量 build/update 仅通过 CLI/admin 显式执行。
- Query V2 增加不可变 `QueryCorpusSnapshot`、统一 `assemble_recovery` 装配边界和协作式取消检查，避免 discovery、回退、向量、图扩展与 context pack 在一次查询内读取漂移状态。
- retrieval evaluation 增加 `EvaluationRuntimeSnapshot` 与 `EvaluationQueryService`，engine、MCP 和 gold 评测复用同一服务边界；MCP 评测不再修改全局配置注册表，也不创建索引或写入 telemetry。
- 统一 `wiki_paths.safe_segment`/`slug` 路径与文件名 owner，并保留人工笔记旧文件名的显式兼容参数；不自动迁移或改名既有文件。
- 补充检索索引状态/构建/更新 CLI 文档、故障恢复边界、评测基线声明和 agent 约定。确定性测试与静态检查通过；真实 vault 生产基线仍需冻结数据集和 manifest 后单独验证。

## 2026-08-10 — 本地工具优化发布候选

- core MCP 工具集合固定为 10 个；新增 metadata-only `wiki_list` 与 opaque-reference `wiki_get`。
- 页面 provenance 使用真实 raw hash、CAS 和可重建 dependency projection；历史迁移改为 CLI/admin plan/apply。
- 新增 privacy audit plan/apply，默认阻断未审批的文件名与 wikilink 变化，支持 fault/CAS rollback。
- 查询增加协作式取消、有界并发、容量状态和 finish-once telemetry；不提供线程强杀承诺。
- error/logging/database 三份 Trellis spec 改为可执行规则，并增加 anchor/registry spec lint。
- P2-1 批量与 P2-4 URL 摄入继续延期：不注册 MCP 工具、不增加队列或网络依赖。
