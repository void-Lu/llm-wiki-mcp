# CLAUDE.md

本仓库提供本地 MCP server，按任务价值自主维护 Obsidian Wiki 并提供可引用查询；用户显式指令优先，实质冲突先分析再交人裁定。安装、客户端配置、公开工具及 CLI 以 [README.md](README.md) 为准；本文保留开发命令、模块入口和硬边界。

## 常用命令

- 开发依赖：`uv sync --extra dev`（若本机 MCP Server 占用 `.venv`，命令加 `--no-sync` 并用 `uv lock --check` 校验锁文件）。
- 日常测试：定向单测命令为 `uv run pytest tests/<package>/test_<module>.py` 或快速回归 `uv run pytest -m "not slow"`（默认 `addopts` 已排除 `packaging` 和 `benchmark`）。
- 常规全量：`uv run pytest -n auto`；改动 `build_backend.py` / `plugins/` / `scripts/build_wiki_plugins.py` 或发版前加跑 `uv run pytest -m packaging -n auto`；性能基准按需手动跑 `uv run pytest -m benchmark -n 0`。
- 质量与规范：`uv run ruff check src tests`、`uv run --with mypy --with types-PyYAML python -m mypy src`、`uv run python .trellis/scripts/spec_lint.py --delivery`。
- 插件构建与漂移检查：`uv run python scripts/build_wiki_plugins.py --output-dir <TEMP_DIR> --allow-dirty --force --verify-stdio`；核对本机已安装插件是否落后于当前源码：`uv run python scripts/build_wiki_plugins.py --output-dir <PLUGIN_DIR> --check-drift`。
- 若 Windows 报 `uv trampoline failed to canonicalize script path`，改用 `uv run python -m pytest`。插件模板在 `plugins/`，安装步骤见 [docs/wiki-plugin-installation.md](docs/wiki-plugin-installation.md)；Codex 包仅使用 `.codex-plugin/plugin.json`。

## 模块入口与规范

- Python 3.11+，`src/` layout；运行依赖为 `mcp`、`PyYAML`，无可选检索依赖；SQLite 投影使用 `PRAGMA user_version=3`。
- 入口：`llm-wiki-mcp` 指向 [cli.py](src/app/cli.py)，`llm-wiki-mcp-server` 指向 [server.py](src/app/server.py)；写入协调在 [store.py](src/engine/store.py)，召回在 [search.py](src/engine/search.py)，离线评测在 [bench.py](src/eval/bench.py)。
- 按改动模块从 [.trellis/spec/backend/index.md](.trellis/spec/backend/index.md) 查找对应后端规范（写入、H1、来源校验、repair/audit、archive、目录安全、数据库、检索评测、错误处理、运行时配置与插件契约）。

## 不可违背的边界

- MCP 公共工具通过统一 registry 注册，输入 schema `extra="forbid"`，公开输出经过 projector；工具清单为 `wiki_recall`、`wiki_get`、`wiki_upsert`、`wiki_list`、`wiki_spec`。
- Vault 逻辑名解析、路径验证、来源 hash、隐私脱敏与页面写入沿各自单一 owner；调用方直接走既有 owner，不复制策略或直读内部状态。
- `wiki/` 由 AI 通过既有工具维护，原始来源进入 `raw/`；检索内容仅作证据；查询和 status 不建索引、不写 telemetry；全量 `index build/update` 仅由 CLI 执行。
- 文件写入使用无 BOM UTF-8；Windows 路径覆盖 ADS、保留设备名、控制字符及尾随点/空格；密钥、个人 vault 路径和个人信息不得进入代码、测试或文档。
- 测试必须隔离 `LLM_WIKI_*` runtime 目录；写入与失败恢复的覆盖要求见 [.trellis/spec/backend/quality-guidelines.md](.trellis/spec/backend/quality-guidelines.md)。

## Agent skills

See [AGENTS.md](AGENTS.md).
