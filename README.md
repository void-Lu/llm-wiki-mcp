# LLM Wiki MCP

本地 MCP 知识库服务，以 Markdown 文件为事实源，用 `.llm-wiki/active.sqlite3`、`.llm-wiki/raw.sqlite3` 和 `.llm-wiki/archive.sqlite3` 三个 SQLite 投影库支持活动知识、Raw 来源与归档检索。检索使用本地词法与图索引，无模型依赖。

升级到 2.1 前，请从全局 `config.yaml` 删除 `retrieval.embedding` 和 `retrieval.ranking.rrf_weights.vector`。含旧字段的配置会按未知字段拒绝；当前索引使用 `PRAGMA user_version=4`，旧投影会从 Markdown 重建。2.1 移除全部向量/ML 依赖和配置，并新增只读离线 `lint`；批量 Markdown 导入使用 `bulk-import`。2.2 增加 `layout.entity_categories`、实体目录确认与跨目录别名去重，并提供只读 `lint --emit-repair-plan`。存量嵌套页面仍可读写，Vault 不会自动生成 `wiki/_index.md`。

2.0.0 是破坏性升级：MCP 默认面收敛为五个工具，旧写入/查询/生命周期工具需迁移到 `wiki_upsert`、`wiki_recall` 与 `wiki_spec`。v2 不迁移或删除 Vault 中的旧 Markdown 路径；旧页面可读，更新时保留原路径。

## 安装与启动

```bash
uv sync --extra dev
uv run llm-wiki-mcp-server
```

五宿主自包含插件、预热、验证和升级步骤见[插件安装说明](docs/wiki-plugin-installation.md)。

## MCP 工具

| 工具 | 用途 |
| --- | --- |
| `wiki_recall` | 有界检索、过滤、拒答与可定位命中；`raw_fallback` 默认 `auto`。 |
| `wiki_get` | 按 Vault 相对路径或持久页面 ID 精确读取，并支持绑定内容 hash 的 UTF-8 续读。 |
| `wiki_upsert` | 统一创建、更新、摄入、归档、恢复、页面迁移与合并；迁移/合并先预览，再用 `confirm_plan_id` 提交。 |
| `wiki_list` | 按 active、raw、archive 物理范围列举并分页；`include_status=true` 查看现有索引状态。 |
| `wiki_spec` | 预览、应用或丢弃项目规范镜像和共享规范变更；preview 可选 `skip_placeholders=true`（默认 false），以 `skip_placeholder` 标注并双向跳过空白或纯占位 Markdown；shared 模式始终豁免 `scripts/`。 |

正常无冲突变更可在一次 `wiki_upsert` 调用内提交。硬冲突、来源移除、受保护字段变更、破坏性缩减或重复页风险会阻断写入；需要确认的操作先返回计划，再用 `confirm_plan_id` 确认。MCP Server 不调用 LLM。工具 schema 与冲突细节见 [后端规范](.trellis/spec/backend/index.md) 和 [ADR-0019](docs/adr/0019-v2-engine-and-mcp-contract.md)。

`wiki_recall` 的 `raw_fallback` 默认值为 `auto`；调用方可显式传 `false` 禁用 Raw 回退，或传 `true` 请求回退。

### v1 工具迁移

| v1 工具 | v2 接替 |
| --- | --- |
| `wiki_status` | `wiki_list(include_status=true)` |
| `wiki_list`、`wiki_get` | 同名工具；使用 v2 的物理 scope、路径/ID 与 body offset 参数 |
| `wiki_query` | `wiki_recall` |
| `wiki_write_note`、`wiki_ingest`、`wiki_update` | `wiki_upsert` 的对应操作 |
| `wiki_archive`、`wiki_restore` | `wiki_upsert` 生命周期操作 |
| `wiki_sync_specs`、`wiki_manage_shared_spec` | `wiki_spec(mode="sync"|"shared")` |

### 退役的 CLI 与 Raw 替换

| 旧命令/能力 | v2 处理 |
| --- | --- |
| `bench`、`retrieval-eval` | 使用 `eval --root ... --dataset ... --manifest ... --output-dir ...`；先在隔离副本显式运行 `index build`。 |
| `raw-replace plan/apply/recover` | 已退役，旧 `raw-replace` 不再整树覆盖或重绑旧来源。v2.5.1 的目录镜像同步仅作用于显式登记并经预览确认的 `raw/sources/file/<目录>`。 |
| 旧 repair、rebuild、migration 内部命令 | 使用 `recover` 处理 pending commit，使用 `index build|update|status` 管理派生索引；无 v2 对应语义的旧批量内部维护命令已删除。 |

`bench` 和 `retrieval-eval` 在 2.0.0 已删除，不是 CLI 别名。旧 `raw-replace` 计划不能继续执行。切换前先停止 v1 写入方并核对所有旧 pending 操作；不要把生产 Vault 作为试运行目录。

## 配置

CLI 的 `--vault <name>` 选择用户配置中的逻辑 Vault，`--root <absolute-path>` 可显式指定本地目录。未配置默认 Vault 时，服务使用 `~/Documents/llm-wiki-vault`（Windows 为 `%USERPROFILE%\Documents\llm-wiki-vault`）；运行 `llm-wiki-mcp init` 可自定义路径或注册多个 Vault。设置写入用户级 `config.yaml`。

## CLI

`raw sync` 默认跳过归档依赖检查并在报告中标记 `archive_references_skipped: true`；活动 Wiki 引用仍会阻止未重绑的来源变更。传 `--check-archive-references` 可启用严格归档检查，旧参数 `--ignore-archive-references` 作为兼容别名保留。恢复操作不能与重绑或归档检查开关组合；恢复时若引用的旧 Raw 路径缺失，页面会自动标记 `review_required: true` 并返回断链清单。

v2.5.1 提供登记目录镜像。预览后必须提交返回的摘要。首次接管已有目录需显式传入 `--adopt`。输入可为完整 Markdown 目录，或通过 `--profile manifest` 验证的 `manifest_schema: 1` 爬虫导出。该模式接受任意 HTTP(S) 文档域名并校验清单完整性与 URL 移动。若从 v2.5.0 升级且旧 profile 已登记状态，需先移除对应 `.llm-wiki/raw-sync/<hash>/` 目录，再用 `--profile manifest --adopt` 重新接管。撤销最近一次同步也先预览，再确认。示例均需指向隔离或已批准的 Vault。


```text
llm-wiki-mcp init --vault <name> --root <absolute-path> [--default]
llm-wiki-mcp status [--vault <name> | --root <absolute-path>]
llm-wiki-mcp recover [--vault <name> | --root <absolute-path>]
llm-wiki-mcp --version
llm-wiki-mcp doctor [--vault <name> | --root <absolute-path>]
llm-wiki-mcp verify [--vault <name> | --root <absolute-path>]
llm-wiki-mcp index build|update|status [--scope active|raw|archive|all]
llm-wiki-mcp bulk-import <dir> --mode index-first [--project <slug>] [--no-copy]
llm-wiki-mcp raw verify [--target raw/sources/file/<directory>]
llm-wiki-mcp raw sync --root <vault> --source <directory> --target raw/sources/file/<directory> [--profile markdown|manifest] [--adopt] [--rebind <file>] [--emit-rebind-suggestions <file>] [--emit-review-list <file>] [--check-archive-references] --dry-run
llm-wiki-mcp raw sync --root <vault> --source <directory> --target raw/sources/file/<directory> [--profile markdown|manifest] [--adopt] [--rebind <file>] [--check-archive-references] --apply <plan_hash>
llm-wiki-mcp raw sync --root <vault> --target raw/sources/file/<directory> --restore <operation_id> --dry-run
llm-wiki-mcp raw sync --root <vault> --target raw/sources/file/<directory> --restore <operation_id> --apply <plan_hash>
llm-wiki-mcp lint [--contradictions] [--emit-repair-plan] [--out <path>] [--vault <name> | --root <absolute-path>]
llm-wiki-mcp eval --root <copy> --dataset <cases.jsonl> --manifest <manifest.json> [--output-dir <reports>]
llm-wiki-mcp archive verify|purge ...
llm-wiki-mcp spec export --root <vault> [--mode shared|sync] [--project <slug>] [--scope <scope>] [--target-path <path>] --out <Vault外绝对目录>
llm-wiki-mcp config show|validate|rename-vault
```

当 `raw sync` 报告活跃 Wiki 引用冲突时，先审阅原页与新来源，再把决定保存到 Vault 外的 UTF-8 JSON 文件。示例中三个决定分别接受更新、迁移和解绑。路径区分大小写，`page` 相对 Vault，`path` 和 `to` 相对目标镜像目录。

```json
[
  {"page":"wiki/global/a.md","path":"root/a.md","to":"root/a.md"},
  {"page":"wiki/global/a.md","path":"root/old.md","to":"root/new.md"},
  {"page":"wiki/global/b.md","path":"root/retired.md","to":null}
]
```

在同一条同步命令上加 `--rebind review.json --dry-run`，核对 `rebindings` 的每页决定、新旧页哈希、目标来源哈希及 `changes`。确认后保留文件与其他选项，将 `--dry-run` 换成 `--apply <plan_hash>`。页面与镜像共用一次可恢复提交。支持规范路径的 sources、source_hashes 和 References 独立条目。解绑会标记 review_required。请另行核对 Wiki 结论。事实、可恢复归档依赖、未解决的引用仍可阻断整批操作。锁定页和规范页不支持此操作。`--restore` 仅恢复镜像，仍检查引用，不能与 `--rebind` 合用。

`raw sync` 仅将 `raw/sources/file/<directory>` 下已登记的专用目录作为托管镜像层级；登记目录按预览确认原地同步，并拒绝其他受控写入重叠，未登记子目录仍是只读追加快照。常规参考原件及无 `--project` 的 `bulk-import` 使用 `raw/sources/references/`；项目原件及带 `--project` 的 `bulk-import` 使用 `raw/sources/projects/<project>/`，两者都保持不可变追加快照语义。

`wiki_spec(mode="shared", action="preview", target_path=..., content=...)` 以单页事务增量更新共享规范页，保留未显式覆盖或删除的原 frontmatter 字段与同目录旁页。`wiki_spec(mode="shared", action="export")` 可返回单页完整内容，或用 `output_root` 将规范、旁页和脚本资产导出到 Vault 外；CLI 对应入口为 `spec export`。`wiki_get` 默认预算为 12,000 字节，`wiki_recall` 默认 compact/JSON 预算为 1,800/4,000 字节，单次请求上限为 64,000 字节。

`eval` 只读已构建索引并输出 Recall、MRR、nDCG、过滤准确率、误命中和 P95；比较基线须保证相同语料、数据集版本与图配置。仓库 fixture 只用于验证运行链路，不代表真实 reviewed 语料质量。

`lint` 直接只读扫描 Markdown，报告事实冲突、未解决矛盾边、近重复页、断裂 wikilink 与悬空替代；`--contradictions` 只输出事实冲突和矛盾边。`--emit-repair-plan` 增加布局警告和可审阅的 `wiki_upsert` 草案；`--out` 只能写到 Vault 之外。事实冲突与矛盾边需要人工裁定。五段 SimHash 桶无漏检地召回 Hamming 距离不超过 4 的候选，再精确筛选。

## Vault 布局与切换/回滚

新建无 project 的普通页默认使用 `wiki/entities/systems/<slug>.md`；`layout.entity_categories` 默认包含 `shared-specs`、`systems`、`tools`、`vendors`、`people`。新的未注册实体目录需要确认，跨分类重复实体会生成冲突计划。`wiki_list(include_status=true)` 与 `config show` 显示允许的分类。存量 `wiki/concepts/<domain>/`、`wiki/projects/<project>/<subdir>/` 与 `wiki/global/` 页面保持原地读写；普通页也支持 `wiki/` 下安全的 3–8 段路径。`wiki/` 根目录、`wiki/entities/shared-specs/` 与项目 `specs/` 是隔离范围。`init` 不自动生成 `wiki/_index.md`。用 `move_page` 和 `merge_pages` 整理页面时先查看计划，再确认提交。

生产切换前先停 v1 写者，排空或明确记录 pending/claimed 操作，再备份 Vault 和配置；先在副本运行 v2 `init`、建索引、核对 active/raw/archive 页面和附件 hash，再验证五工具与写入回读。

回退时先停止 v2 写者，备份切换后新增页面、Facts 和 `.llm-wiki/ops.jsonl`，按操作 ID、页面 ID、路径及内容 hash 逐笔对账；恢复 v1 基线后，将确认的增量合并回 v1 可识别的页面并重新建索引。只有在内容、归档附件和新增事实均核对后才恢复写入。单独降级 wheel 或恢复旧快照会丢失切换后新增知识。

## 开发与验收

```bash
uv run pytest
uv run ruff check src tests
uv run mypy src
python .trellis/scripts/spec_lint.py
```

项目级契约见 [Trellis Backend Specs](.trellis/spec/backend/index.md)。Stage 0 基线和每阶段验收报告保存在 `.tmp/`（被 Git 忽略），不会包含生产正文。
