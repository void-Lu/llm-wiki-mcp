# Quality Guidelines

> Code quality standards for backend development.

---

## Overview

后端变更以可执行合同为准：先读取目标层 spec，使用代码搜索/现有 owner 定位实现，保持单一数据流和明确副作用边界。公共工具必须有 schema、错误、隐私、文件树/mtime 和回归测试 anchor；不把 `.netsuite-mcp/` 纳入上下文或提交。

---

## Forbidden Patterns

禁止重复实现同一 policy/过滤器/SQLite owner；禁止普通 read/status 创建目录或迁移数据库；禁止公共结果返回绝对路径、秘密、traceback 或原始异常；禁止通过通用 regex 改写 locator/hash；禁止以“兼容”为由恢复退役字段。

---

## Required Patterns

跨层改动必须保持 domain → projection → MCP boundary 的单向流。新增工具通过统一 registry helper 注册，明确 annotations 和 structured output；所有变更使用类型标注、参数化 SQL、原子写/可恢复边界，并补 implementation/test anchors。


## Scenario Contracts

| Scenario | Contract |
|---|---|
| Retired CodeGraph artifact cleanup | [Legacy Artifact Cleanup](./legacy-artifact-cleanup.md) (historical; do not implement) |
| Related pages and provenance | [Related Pages and Raw Provenance](./related-page-and-provenance.md) |
| Page H1 injection | [Page H1 Injection](./page-h1-injection.md) |
| Wiki repair and bounded logs | [Wiki Repair and Bounded Log Contracts](./wiki-repair-and-bounded-logs.md) |


## Testing Requirements

每个切片至少运行相关聚焦测试、协议/schema 测试、`ruff check src tests` 和 `mypy src`；涉及 SQLite/文件写入时比较文件树、内容和 mtime。失败测试必须区分代码失败与 Windows runner/依赖环境问题，不能以跳过代替验收。

- SQLite 测试准备旧索引后，先提交并关闭连接，再验证索引文件替换。`sqlite3.Connection` 的事务上下文在退出时仍会保留连接，Windows 会拒绝替换仍打开的文件。
- 历史 Wiki Markdown envelope 的快照由 Git 保持 LF。旧检出可能保留 CRLF，测试只转换参考快照的 CRLF，生成文本以原始 UTF-8 字节参与比较。
- wheel 隔离导入测试从被构建的 `pyproject.toml` 读取预期包版本，并单独断言构建 revision 和 dirty 状态。
- raw provenance 变更必须覆盖具体文件、hash mismatch、缺失来源和退役字段拒绝。
- 一次性 source namespace 归档必须覆盖 dry-run、唯一模糊映射、多候选/缺失标记、
  不可恢复 bundle 和页面回滚。
- 大型来源树重建后必须运行实际 wiki lint，并确认目标子树不存在
  `source_missing` 与 `oversized_page`。

---

## Code Review Checklist

评审确认：任务范围和依赖未漂移；所有公共输出通过 projector；locator/hash 未被破坏；read-only 路径零写入；错误安全且带 correlation；变更只触及任务范围文件；测试覆盖成功、业务错误、未知异常和回滚边界。

内容目录发布前还必须确认：list 的 source/passages/body 访问 guard、active/raw/archive
物理 store 隔离、opaque ref/cursor 的 schema 与 hash 绑定、UTF-8 budget、archive
manifest/hash、binary asset 禁止正文，以及 `wiki_list`/`wiki_get` 的 required schema
和 read-only annotations。模型选择 A/B 的 holdout 原始结果不存在时，只能标记
`unclaimed`，不得以临时 profile 或合成通过记录冒充 release gate。

---


## Page fact commit and projection repair gate

- 页面 write/update 必须有同目录原子替换、字节级 base/intended/third hash 分类，以及
  独立 page-state journal；不要把 archive state 当作页面写入事务。
- `update_plan` 必须是 opaque、短 TTL、单次 claim/consume；body-only 更新至少需要
  `expected_hash`，frontmatter/related/source 等结构变化必须同时提供 plan 和 expected hash。
- commit 后投影严格分阶段。投影异常只能形成可重放的 `repair_pending`，repair 只执行
  未成功 stage；审计 stage 必须按 operation ID exactly-once 去重。
- 质量门必须验证：原子写入故障的 old/new bytes、base/intended/third 恢复分类、plan
  过期/复用、projection 部分失败、CLI admin repair、MCP 无 repair tool 暴露，以及
  page-state 与 archive-state 文件树隔离。

### Implementation / Test Anchors

- `src/wiki/atomic_file.py`
- `src/wiki/page_operation_store.py`
- `src/wiki/page_mutation.py`
- `src/wiki/page_repair.py`
- `src/app/cli.py:_run_repair`
- `tests/wiki/test_atomic_file.py`、`tests/wiki/test_page_mutation.py`、
  `tests/wiki/test_page_repair.py`、`tests/app/test_cli_repair.py`
