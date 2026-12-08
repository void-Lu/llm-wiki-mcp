# LLM Wiki 宿主插件

插件在宿主会话开始时加载知识库工作流，并内置 `llm-wiki-mcp` 服务端 wheel。助手按任务价值自主读取和执行常规无冲突写入；用户显式指令优先，实质冲突先自分析再交由用户裁定。会话结束不自动写入 `raw/`。`shared-spec-vault` 仍通过显式 skill 调用维护公共规范和项目镜像。

## 前提与范围

- 本机 `PATH` 上已安装 [`uv`](https://docs.astral.sh/uv/)。
- 首次启动可联网下载锁定版本的 Python 运行时依赖（如本机缺少 Python 3.11+，`uvx` 会自动下载）。
- 插件内置服务默认只含关键词与 wikilink 检索，不包含可选 `vector`（`sentence-transformers`）依赖；离线依赖打包不在当前范围。

## 构建插件包

- MCP 工具描述来自服务端 docstring。五种宿主包共用同一份服务端 wheel。[MCP 服务端注册](../src/app/server.py) · [构建脚本](../scripts/build_wiki_plugins.py)
- SessionStart hook 内嵌精简指引，DSH 注入完整指引。[精简指引](../plugins/session-guidance-digest.md) · [完整指引](../plugins/session-guidance.md)

构建脚本默认要求 Git 工作区干净，从源码先构建 sdist 再生成 wheel，导出 `uv.lock` 对应的 `constraints.txt`，校验 wheel 顶层白名单，并同步各宿主 manifest 与本地市场版本号：

```powershell
uv run python scripts/build_wiki_plugins.py --output-dir dist/wiki-plugins
$wikiPluginBundle = (Resolve-Path dist/wiki-plugins).Path
```

如需在未提交改动时做本地开发构建，可显式传入 `--allow-dirty`；如需原地原子覆盖已有输出目录（推荐固定使用 `dist/wiki-plugins` 以便各宿主复用同一本地路径），可传入 `--force`。

输出包含 `codex`、`claude`、`copilot`、`antigravity`、`dsh` 五个自包含安装目录以及本地市场清单。每个宿主目录自带 `server/llm_wiki_mcp-<version>-py3-none-any.whl`、`server/constraints.txt` 与简短的 `README.md`。Codex 通过 `cwd: "."` 将 `uvx` 的相对参数定位到已安装的插件目录。Claude 展开 `${CLAUDE_PLUGIN_ROOT}`，Copilot 和 Antigravity 展开 `${PLUGIN_ROOT}`，DSH 由适配器根据安装目录展开同一变量。升级新版本时可用 `--force` 覆盖同一输出目录，完成后重开宿主会话。建议在宿主中只保留一个 `llm-wiki` MCP 注册，避免插件与原手工配置同时暴露同一套工具。

## 零配置 Vault、自定义初始化与重命名

- **全新环境免 `init` 自动启动**：若本机既未配置 `config.yaml`（`default_vault`）也未设置 `LLM_WIKI_VAULT_ROOT`，首次拉起内置 MCP 服务会自动创建默认目录 `%USERPROFILE%\Documents\llm-wiki-vault`（macOS/Linux 为 `~/Documents/llm-wiki-vault`），写入用户级 `config.yaml`，并在 Windows 上同步设置用户级环境变量 `LLM_WIKI_VAULT_ROOT`。
- **尊重已有用户配置**：如果本机已存在 `config.yaml` 的 `default_vault` 或已设置 `LLM_WIKI_VAULT_ROOT`，服务端直接沿用用户配置，不会覆盖或新建默认目录。
- **运行数据与缓存落在 Vault 内**：所有 SQLite 状态库、检索索引、缓存和归档都位于 `<vault>/.llm-wiki/` 与 `<vault>/archives/`，不写入插件目录。

如需预先温热 `uv` 缓存（避免宿主首次启动下载依赖超时）、自定义 vault 路径，或重命名本地 vault：

```powershell
$hostDir = Join-Path $wikiPluginBundle "codex"
$wheel = (Get-ChildItem (Join-Path $hostDir "server") -Filter "*.whl").FullName
$req = Join-Path $hostDir "server\constraints.txt"

# 无参一键初始化（自动 mkdir 默认目录，兼预热缓存）；也可传 --vault / --root
uvx --python ">=3.11" --with-requirements $req --from $wheel llm-wiki-mcp init

# 修改本地 vault 名称（默认同步重命名本地目录、config.yaml 与 LLM_WIKI_VAULT_ROOT；仅改逻辑名可加 --keep-dir）
uvx --python ">=3.11" --with-requirements $req --from $wheel llm-wiki-mcp config rename-vault --to my-wiki
```

## 与 `cc-switch` 共存（推荐）

- 各宿主通过原生插件入口安装本插件包，获得完整的内置 MCP 服务、`SessionStart` 工作流 hook 与 `shared-spec-vault` skill。
- `cc-switch` 仅用于切换模型与 API Provider；**不要**在 `cc-switch` 的 MCP 面板中重复注册 `llm-wiki`，以免同一宿主暴露两套同名工具。

## 安装入口

| 入口 | 状态 | 安装或载入 | 启用和检查 |
| --- | --- | --- | --- |
| Codex 桌面 / CLI | 支持 | 从输出根目录注册本地市场：`codex plugin marketplace add "$wikiPluginBundle"` 与 `codex plugin add llm-wiki@llm-wiki-local`。重新打开桌面端后进入本地市场。 | `codex mcp get llm-wiki --json` 应显示安装缓存内的 `cwd` 和相对的 `./server/...` 参数。在桌面端或 `/hooks` 中审核并信任 hook 后重开新会话。Codex 包用 `.codex-plugin/plugin.json` 的顶层 `hooks` 字段。[原生 MCP 路径解析](https://github.com/openai/codex/blob/rust-v0.173.0/codex-rs/codex-mcp/src/plugin_config.rs#L323-L331) |
| Claude Code CLI | 支持 | 使用支持 hook 参数数组的 Claude Code 2.1.139 或以上版本。临时试用：`claude --plugin-dir "$wikiPluginBundle/claude"`。持久安装：先运行 `claude plugin marketplace add "$wikiPluginBundle"`，再运行 `claude plugin install llm-wiki@llm-wiki-local`。 | 通过 `claude plugin validate` 或 `/plugin` 查看插件，使用插件命名空间中的 `shared-spec-vault` skill。[Claude Code 插件](https://code.claude.com/docs/en/plugins/overview) |
| GitHub Copilot CLI | 支持 | `copilot --plugin-dir "$wikiPluginBundle/copilot"` 临时载入；支持本地路径安装的版本可执行 `copilot plugin install "$wikiPluginBundle/copilot"`。 | 在同一 CLI 会话确认插件和 MCP。[Copilot CLI 插件参考](https://docs.github.com/en/copilot/reference/copilot-cli-reference/cli-plugin-reference) |
| VS Code Copilot | 支持 | 选 Copilot harness。运行 **Chat: Install Plugin from Source**，选择输出目录中的 `copilot`。 | 在 Agent Customizations 查看插件和捆绑组件，在实际 Copilot 会话验证 hooks。[VS Code 插件安装](https://code.visualstudio.com/docs/agent-customization/agent-plugins#install-a-plugin-from-source) |
| Google Antigravity CLI | 支持 | `agy plugin install "$wikiPluginBundle/antigravity"`。 | 用 `agy plugin validate --strict`、`agy plugin list` 和新会话的 `/hooks` 查看已载入配置。[Antigravity 插件](https://antigravity.google/docs/plugins) |
| Google Antigravity for VS Code | 暂缓支持 | — | 扩展 1.13.0 实测虽能加载 hook 与 skill，但未向模型暴露插件内置 MCP 工具；本方案不采用写死绝对路径的用户级配置兜底，该入口交由后续流程跟进。 |
| DeepSeek Harness | 支持 | 新建 profile 时，先用 `dsh --profile wiki --from-default-profile web --dump-config` 从 Web 模板初始化，再执行 `dsh plugin --profile wiki add "file:$wikiPluginBundle/dsh"` 和 `dsh --profile wiki`。已有 `mcpManager` 与 `skills` 的应用 profile 可直接添加。 | 用 `dsh --profile wiki --dump-config` 核对配置层。版本范围与 `dsh.cmd` 路径见生成包中的 `dsh/README.md`。[DSH profile bundle](https://github.com/deepseek-ai/deepseek-harness/blob/master/docs/user/develop/basic/publish.md) |

## 验证一次实际会话

`uv run pytest -q tests/test_wiki_plugins.py -k installed_codex_plugin` 使用独立 Codex 配置安装构建产物，通过 app-server 核对插件注册的五个工具，需要本机安装 Codex CLI。`--verify-stdio` 验证内置服务握手及精确的五工具清单。

1. 构建并按对应宿主入口更新插件。记录分发包和宿主实际加载的 `server/*.whl` 的 SHA-256，确认两者一致。若宿主直接从构建目录加载，记录实际加载路径与哈希。
2. 在各入口开新会话，确认 MCP 工具列表恰有 `wiki_recall`、`wiki_get`、`wiki_upsert`、`wiki_list`、`wiki_spec`。用 `wiki_list(include_status=true)` 核对状态，用已知问题通过 `wiki_recall(query=...)` 验证检索。
3. 显式调用 `shared-spec-vault`，确认加载该 skill 和参考资料；公共规范准入、降级、范围扩大和同步仍遵循该 skill 的显式规则。
4. 用临时 vault 验证自主维护：完成一个能产出稳定、可复用结论的示例任务，核对对应页面、引用和回复末尾的变更路径。更新既有页先检查 preview，再应用无冲突修改；存在实质冲突时核对双方证据和推荐判断，并等待用户裁定。归档用有明确替代依据的页面验证 plan/apply 及恢复。
5. 仅在完整、角色标记的可见会话有长期追溯价值或用户要求时，通过 `wiki_upsert` 保存完整会话；选段不是完整会话。普通原始文件可按需用 `wiki_upsert` 的 `ingest_raw` 操作摄入单个文件。会话结束不自动写入 `raw/`。

## 分级子代理委派

插件指引会建议主代理将多轮/分页检索、读取多篇或长篇正文、大文件来源摄入、外部资料整理及既有长页更新委派给能访问 `llm-wiki` MCP 的轻量子代理。健康检查、单次简报或精确查询、完整 chat snapshot、高影响归档/恢复决策及实质冲突裁定留在主代理。宿主不支持 MCP 可访问的轻量子代理时，直接调用现有 MCP 工具。

写入任务由主代理提供事实要点、适用范围和精确来源。子代理只应用无冲突的 preview；遇到实质冲突、`removed_sources`、`locked_field_violations`、高置信 `duplicate_warnings` 或 `operation_conflict` 时停止并回传路径和证据。子代理直接使用 MCP，不再递归派生。五宿主清单不绑定模型 ID。

## 故障排查与卸载

- 若宿主启动 MCP 失败或超时，先确认 `uv` / `uvx` 在宿主进程的 `PATH` 中可见，再按上方命令用内置 wheel 执行一次 `llm-wiki-mcp status` 预热缓存并核对 vault 配置。
- 若 hook 未加载，检查插件启用状态、宿主信任确认以及是否已重开新会话。
- 各宿主均可通过原生插件管理界面停用或卸载；卸载只移除插件文件，用户 vault 数据与平台用户配置目录中的 `config.yaml` 会完整保留。
